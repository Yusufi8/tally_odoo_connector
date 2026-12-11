from odoo import _, api, fields, models

from . import tally_xml as tx


class TiTallyLedger(models.Model):
    """Tally's vendor and customer ledgers and the Odoo partner each one is (the match list of step 0).
    Nothing is created from Tally names (problem 12): GSTIN first, then name; accounts confirm once."""
    _name = 'ti.tally.ledger'
    _description = 'Tally Ledger (Vendor or Customer)'
    _order = 'match_state desc, name'

    connection_id = fields.Many2one('ti.tally.connection', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='connection_id.company_id', store=True)
    name = fields.Char(string='Tally Ledger', required=True, index=True)
    guid = fields.Char(string='Tally ID', index=True)
    master_id = fields.Integer(string='Tally Master No.')
    alter_id = fields.Integer(string='Tally Alteration No.')
    parent = fields.Char(string='Tally Group')
    role = fields.Selection([('creditor', 'Vendor (Sundry Creditors)'), ('debtor', 'Customer (Sundry Debtors)')],
                            string='Role')
    gstin = fields.Char(string='GSTIN (Tally)')
    state_name = fields.Char(string='State (Tally)')
    pan = fields.Char(string='PAN (Tally)')
    email = fields.Char(string='E-mail (Tally)')
    phone = fields.Char(string='Phone (Tally)')
    partner_id = fields.Many2one('res.partner', string='Odoo Partner', index=True,
                                 domain="[('parent_id', '=', False), '|', ('company_id', '=', False), "
                                        "('company_id', '=', company_id)]")
    partner_vat = fields.Char(related='partner_id.vat', string='GSTIN (Odoo)')
    match_method = fields.Selection([('gstin', 'Same GSTIN'), ('name', 'Same name'), ('manual', 'Chosen by hand'),
                                     ('sent', 'Sent from Odoo')], string='Matched By')
    match_state = fields.Selection([('linked', 'Linked'), ('to_confirm', 'To confirm'), ('none', 'No match')],
                                   string='Match', default='none', required=True, index=True)
    differs = fields.Char(string='Differences', compute='_compute_differs')

    @api.depends('gstin', 'partner_id.vat', 'state_name', 'partner_id.state_id')
    def _compute_differs(self):
        for ledger in self:
            notes = []
            partner = ledger.partner_id
            if partner and ledger.gstin and partner.vat and ledger.gstin != partner.vat.upper().replace(' ', ''):
                notes.append(_('GSTIN'))
            if partner and ledger.state_name and partner.state_id and \
                    ledger.state_name.casefold() != partner.state_id.name.casefold():
                notes.append(_('State'))
            ledger.differs = ', '.join(notes)

    def action_confirm(self):
        for ledger in self.filtered('partner_id'):
            ledger.with_context(ti_tally_auto=True).write(
                {'match_state': 'linked', 'match_method': ledger.match_method or 'manual'})
        self._ti_record_waiting()
        return True

    def action_unlink_partner(self):
        self.write({'partner_id': False, 'match_state': 'none', 'match_method': False})
        return True

    def write(self, vals):
        manual = 'partner_id' in vals and not self.env.context.get('ti_tally_auto')
        if manual:
            vals = dict(vals, match_method='manual' if vals['partner_id'] else False,
                        match_state='linked' if vals['partner_id'] else 'none')
        result = super().write(vals)
        if manual and vals['partner_id']:
            self._ti_record_waiting()
        return result

    def _ti_record_waiting(self):
        """Once accounts link a vendor, its Tally bills and payments that waited are recorded again."""
        waiting = self.env['ti.tally.voucher'].sudo().search([('ledger_id', 'in', self.ids),
                                                              ('state', 'in', ('to_match', 'skipped'))])
        waiting._ti_reapply_after_link()

    # ------------------------------------------------------------------
    # Reading Tally's list
    # ------------------------------------------------------------------
    @api.model
    def _ti_partner_index(self, company):
        """Odoo's vendors and customers by GSTIN and by name, for the automatic match."""
        partners = self.env['res.partner'].with_context(active_test=True).search([
            ('parent_id', '=', False), '|', ('company_id', '=', False), ('company_id', '=', company.id)])
        by_vat, by_name = {}, {}
        for partner in partners:
            vat = (partner.vat or '').upper().replace(' ', '')
            if vat:
                by_vat.setdefault(vat, []).append(partner.id)
            key = tx.name_key(partner.name)
            if key:
                by_name.setdefault(key, []).append(partner.id)
        return by_vat, by_name

    @api.model
    def _ti_take(self, conn, rows):
        """Store Tally's ledgers; match the new or unmatched ones. Manual and confirmed links stay."""
        existing = self.search([('connection_id', '=', conn.id)])
        by_guid = {l.guid: l for l in existing if l.guid}
        by_name = {l.name: l for l in existing}
        by_vat, by_name = self._ti_partner_index(conn.company_id)
        created = matched = 0
        for row in rows:
            if not row['name']:
                continue
            ledger = by_guid.get(row['guid']) or by_name.get(row['name'])
            vals = {
                'name': row['name'], 'guid': row['guid'] or (ledger.guid if ledger else False),
                'master_id': row['master_id'], 'alter_id': row['alter_id'], 'parent': row['parent'],
                'role': row['role'] if row['role'] in ('creditor', 'debtor') else False,
                'gstin': row['gstin'], 'state_name': row['state'], 'pan': row['pan'], 'email': row['email'],
                'phone': row['phone'],
            }
            if ledger:
                ledger.with_context(ti_tally_auto=True).write(vals)
            else:
                ledger = self.create(dict(vals, connection_id=conn.id))
                created += 1
                by_name[ledger.name] = ledger
            if ledger.match_state != 'linked':        # a link, once made or confirmed, stays
                if ledger._ti_auto_match(by_vat, by_name):
                    matched += 1
        # vouchers read before their ledger: give them the ledger now
        orphans = self.env['ti.tally.voucher'].sudo().search([('connection_id', '=', conn.id),
                                                              ('ledger_id', '=', False),
                                                              ('party_name', 'in', list(by_name))])
        for voucher in orphans:
            voucher.ledger_id = by_name[voucher.party_name]
        orphans.filtered(lambda v: v.state in ('to_match', 'skipped'))._ti_reapply_after_link()
        return _('%(n)s vendors and customers read (%(new)s new); %(matched)s matched',
                 n=len(rows), new=created, matched=matched)

    def _ti_auto_match(self, by_vat, by_name):
        """GSTIN: one partner -> linked; several -> to confirm (34 GSTINs are shared on UAT). Else the same
        name -> to confirm. A manual choice is never changed."""
        self.ensure_one()
        if self.match_method == 'manual':
            return False
        found = by_vat.get(self.gstin) if self.gstin else None
        named = by_name.get(tx.name_key(self.name)) or []
        if found:
            same = [pid for pid in found if pid in named] or found
            vals = {'partner_id': same[0], 'match_method': 'gstin',
                    'match_state': 'linked' if len(found) == 1 else 'to_confirm'}
        else:
            if not named:
                if self.match_state != 'none' or self.partner_id:
                    self.with_context(ti_tally_auto=True).write(
                        {'partner_id': False, 'match_method': False, 'match_state': 'none'})
                return False
            vals = {'partner_id': named[0], 'match_method': 'name', 'match_state': 'to_confirm'}
        if self.partner_id.id == vals['partner_id'] and self.match_state == 'linked':
            return False
        self.with_context(ti_tally_auto=True).write(vals)
        return True

    @api.model
    def _ti_link_sent(self, conn, name, partner):
        """A ledger Odoo created in Tally: on the match list, linked to its partner."""
        ledger = self.search([('connection_id', '=', conn.id), ('name', '=', name)], limit=1)
        vals = {'partner_id': partner.id, 'match_method': 'sent', 'match_state': 'linked', 'role': 'creditor',
                'gstin': (partner.vat or '').upper().replace(' ', ''), 'state_name': partner.state_id.name or False}
        if ledger:
            ledger.with_context(ti_tally_auto=True).write(vals)
        else:
            self.with_context(ti_tally_auto=True).create(dict(vals, connection_id=conn.id, name=name))

    @api.model
    def _ti_find(self, conn, name):
        return self.search([('connection_id', '=', conn.id), ('name', '=', name)], limit=1)
