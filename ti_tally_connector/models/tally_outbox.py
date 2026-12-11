import logging
import uuid
from datetime import timedelta

from markupsafe import Markup

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from . import tally_xml as tx

_logger = logging.getLogger(__name__)

KINDS = [
    ('ledger', 'Vendor ledger'),
    ('unit', 'Unit'),
    ('stock_item', 'Stock item'),
    ('purchase_order', 'Purchase Order'),
    ('receipt_note', 'Receipt Note'),
]
MASTER_KINDS = ('ledger', 'unit', 'stock_item')
VOUCHER_TYPES = {'purchase_order': 'Purchase Order', 'receipt_note': 'Receipt Note'}
SEND_ORDER = {'unit': 0, 'ledger': 1, 'stock_item': 2, 'purchase_order': 3, 'receipt_note': 4}
STATES = [
    ('waiting', 'Waiting for accounts'),
    ('ready', 'Ready to send'),
    ('sent', 'With Tally'),
    ('done', 'In Tally'),
    ('refused', 'Refused by Tally'),
    ('cancelled', 'Not sent'),
]


class TiTallyLink(models.Model):
    """The link table: an Odoo record and what it is in Tally (a master's name, a voucher's ID and number), so
    nothing is sent twice and a change is sent as "Alter" (plan: "Link table")."""
    _name = 'ti.tally.link'
    _description = 'Odoo Record in Tally'
    _order = 'id desc'

    connection_id = fields.Many2one('ti.tally.connection', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='connection_id.company_id', store=True)
    kind = fields.Selection(KINDS, required=True, index=True)
    res_model = fields.Char(required=True, index=True)
    res_id = fields.Integer(required=True, index=True)
    tally_name = fields.Char(string='Name or No. in Tally')
    tally_order_no = fields.Char(string='Order No. in Tally',
                                 help='A Purchase Order\'s Order No. as sent (its TIPL number, else its P number): '
                                      'Tally numbers the voucher itself, and the Receipt Notes quote this number.')
    tally_guid = fields.Char(string='Tally ID')
    tally_master_id = fields.Integer(string='Tally Master No.')
    tally_date = fields.Date(string='Date in Tally')
    cancelled = fields.Boolean(string='Cancelled in Tally')

    _sql_constraints = [('record_uniq', 'unique(connection_id, kind, res_model, res_id)',
                         'An Odoo record is linked once per kind and connection.')]

    @api.model
    def _ti_get(self, conn, kind, record):
        return self.search([('connection_id', '=', conn.id), ('kind', '=', kind), ('res_model', '=', record._name),
                            ('res_id', '=', record.id)], limit=1)

    @api.model
    def _ti_set(self, conn, kind, record, **values):
        link = self._ti_get(conn, kind, record)
        if link:
            link.write(values)
            return link
        return self.create(dict(values, connection_id=conn.id, kind=kind, res_model=record._name, res_id=record.id))


class TiTallyOutbox(models.Model):
    """To Tally: what Odoo sends into Tally (plan steps 2 and 3, D4A). Masters (vendor ledgers, units, stock items)
    go the first time an order needs them; an approved purchase order goes as a Purchase Order, its receipt as a
    Receipt Note. While "Accounts approve before sending" is on, nothing goes before an accounts user approves it.
    A refusal keeps Tally's reason here and on the document."""
    _name = 'ti.tally.outbox'
    _description = 'To Tally'
    _order = 'id desc'

    connection_id = fields.Many2one('ti.tally.connection', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='connection_id.company_id', store=True, index=True)
    kind = fields.Selection(KINDS, required=True, index=True)
    action = fields.Selection([('create', 'Create'), ('alter', 'Change'), ('cancel', 'Cancel')], required=True,
                              default='create')
    res_model = fields.Char(required=True, index=True)
    res_id = fields.Integer(required=True, index=True)
    name = fields.Char(string='What', required=True)
    document = fields.Char(string='For', help='The order or receipt this was sent for.')
    purchase_id = fields.Many2one('purchase.order', string='Purchase Order', index=True)
    state = fields.Selection(STATES, default='ready', required=True, index=True)
    depends_on_ids = fields.Many2many('ti.tally.outbox', 'ti_tally_outbox_dep_rel', 'outbox_id', 'depends_id',
                                      string='Sent First')
    job_id = fields.Many2one('ti.tally.job', string='Request', readonly=True)
    error = fields.Text(string='Tally\'s Reason', readonly=True)
    hint = fields.Char(string='What to Do', readonly=True)
    attempts = fields.Integer(readonly=True)
    approved_by = fields.Many2one('res.users', string='Approved By', readonly=True)
    approved_on = fields.Datetime(string='Approved On', readonly=True)
    done_on = fields.Datetime(string='In Tally Since', readonly=True)
    tally_name = fields.Char(string='Name or No. in Tally', readonly=True)
    order_no = fields.Char(string='Order No. in Tally', readonly=True)
    request_xml = fields.Text(string='Sent', readonly=True)

    def _ti_record(self):
        self.ensure_one()
        return self.env[self.res_model].sudo().browse(self.res_id).exists()

    # ------------------------------------------------------------------
    # Queueing
    # ------------------------------------------------------------------
    @api.model
    def _ti_queue(self, conn, kind, record, action='create', name=None, document=None, purchase=None, depends=None):
        """One open entry per record and kind: a newer action replaces an unsent one."""
        open_entry = self.search([('connection_id', '=', conn.id), ('kind', '=', kind), ('res_model', '=', record._name),
                                  ('res_id', '=', record.id), ('state', 'in', ('waiting', 'ready', 'refused'))], limit=1)
        # vendors, units and items wait with the order they are for: accounts approve them together
        state = 'waiting' if conn.approve_before_send else 'ready'
        values = {'action': action, 'name': name or record.display_name, 'document': document,
                  'purchase_id': purchase.id if purchase else False}
        if open_entry:
            if open_entry.action == 'create' and action == 'alter':
                values['action'] = 'create'         # not in Tally yet: the change goes with the first sending
            open_entry.write(dict(values, state=state if open_entry.state == 'refused' else open_entry.state,
                                  error=False, hint=False))
            entry = open_entry
        else:
            entry = self.create(dict(values, connection_id=conn.id, kind=kind, res_model=record._name,
                                     res_id=record.id, state=state))
        if depends:
            entry.depends_on_ids = [(4, d.id) for d in depends]
        return entry

    # ------------------------------------------------------------------
    # Buttons (To Tally list)
    # ------------------------------------------------------------------
    def action_approve(self):
        """Approve and send: the entry and what it needs first."""
        if not self.env.user.has_group('ti_tally_connector.group_tally_user'):
            raise UserError(_('Only accounts (Tally users) approve what goes into Tally.'))
        entries = self.filtered(lambda o: o.state == 'waiting')
        entries |= entries.depends_on_ids.filtered(lambda o: o.state == 'waiting')
        entries.sudo().write({'state': 'ready', 'approved_by': self.env.uid, 'approved_on': fields.Datetime.now()})
        for conn in entries.connection_id:
            conn.sudo()._ti_dispatch_outbox()
            conn.sudo()._ti_run_direct()
        return True

    def action_send_again(self):
        self.filtered(lambda o: o.state == 'refused').sudo().write({'state': 'ready', 'error': False, 'hint': False})
        for conn in self.connection_id:
            conn.sudo()._ti_dispatch_outbox()
            conn.sudo()._ti_run_direct()
        return True

    def action_do_not_send(self):
        self.filtered(lambda o: o.state in ('waiting', 'ready', 'refused')).sudo().write({'state': 'cancelled'})
        return True

    # ------------------------------------------------------------------
    # Building what goes to Tally
    # ------------------------------------------------------------------
    def _ti_voucher_date(self, value):
        conn = self.connection_id
        day = fields.Date.to_date(value) if value else fields.Date.context_today(self)
        if conn.edu_first_day:      # TallyPrime Educational only takes the 1st, 2nd and 31st of a month
            day = day.replace(day=1)
        return day

    def _ti_due_date(self, value, default):
        """An order line's due date; Educational Tally refuses due dates on other days too (11 Dec 2026)."""
        day = fields.Date.to_date(value) or default
        if self.connection_id.edu_first_day:
            day = day.replace(day=1)
        return day

    def _ti_build(self):
        self.ensure_one()
        conn, record = self.connection_id, self._ti_record()
        if not record:
            raise UserError(_('The Odoo record is gone.'))
        if self.kind == 'unit':
            decimals = 0 if record.rounding >= 1 else 3
            return tx.import_envelope(conn.tally_company, 'All Masters',
                                      tx.unit_xml(conn._ti_unit_name(record), decimals))
        if self.kind == 'ledger':
            partner = record
            pending = self.env['ti.tally.ledger'].sudo().search([
                ('connection_id', '=', conn.id), ('partner_id', '=', partner.commercial_partner_id.id),
                ('match_state', '=', 'to_confirm')], limit=1)
            if pending:     # a "Create" would make a second ledger for the same vendor
                raise UserError(_('Tally may already have this vendor as "%s". Confirm it in Tally > Match Lists > '
                                  'Vendors and Customers (or mark it as another vendor), then press Send again.',
                                  pending.name))
            state = partner.state_id.name if partner.state_id else ''
            registration = {'regular': 'Regular', 'composition': 'Composition', 'unregistered': 'Unregistered',
                            'consumer': 'Consumer', 'overseas': 'Regular', 'special_economic_zone': 'Regular',
                            'deemed_export': 'Regular'}.get(partner.l10n_in_gst_treatment or '', '') \
                if 'l10n_in_gst_treatment' in partner._fields else ''
            pan = partner.vat[2:12] if partner.vat and len(partner.vat) == 15 else ''
            days = max(partner.property_supplier_payment_term_id.line_ids.mapped('days') or [0]) \
                if partner.property_supplier_payment_term_id else 0
            return tx.import_envelope(conn.tally_company, 'All Masters', tx.ledger_xml(
                conn._ti_ledger_name(partner), conn.vendor_group, gstin=partner.vat or '', state=state, pan=pan,
                address=[partner.street, partner.street2, partner.city], pincode=partner.zip or '',
                email=partner.email or '', phone=partner.phone or partner.mobile or '', registration=registration,
                credit_days=days, country=partner.country_id.name or 'India'))
        if self.kind == 'stock_item':
            product = record
            unit = conn._ti_unit_name(product.uom_po_id or product.uom_id)
            hsn = product.l10n_in_hsn_code if 'l10n_in_hsn_code' in product._fields else ''
            return tx.import_envelope(conn.tally_company, 'All Masters',
                                      tx.stock_item_xml(conn._ti_item_name(product), unit, hsn=hsn or ''))
        if self.kind == 'purchase_order':
            return self._ti_build_purchase_order(record)
        if self.kind == 'receipt_note':
            return self._ti_build_receipt_note(record)
        raise UserError(_('Nothing to send for %s.', self.kind))

    def _ti_build_purchase_order(self, po):
        conn = self.connection_id
        link = self.env['ti.tally.link']._ti_get(conn, 'purchase_order', po)
        date = self._ti_voucher_date(po.date_approve or po.date_order)
        lines = []
        for line in po.order_line.filtered(lambda l: not l.display_type and l.product_id and l.product_qty):
            lines.append({'item': conn._ti_item_name(line.product_id), 'unit': conn._ti_unit_name(line.product_uom),
                          'qty': line.product_qty, 'rate': round(line.price_subtotal / line.product_qty, 2),
                          'amount': round(line.price_subtotal, 2),
                          'due': self._ti_due_date(line.date_planned or po.date_planned, date)})
        # Tally numbers the voucher itself (it ignores an imported number unless numbering is manual); the order is
        # known by its Order No.: the TIPL number, else the P number, kept as first sent
        order_no = (link.tally_order_no if link else False) or po.partner_ref or po.name
        number = (link.tally_name if link else False) or po.partner_ref or ''
        self.order_no = order_no
        action = {'create': 'Create', 'alter': 'Alter', 'cancel': 'Cancel'}[self.action]
        if action != 'Create' and not link:
            raise UserError(_('%s is not in Tally yet.', po.name))
        return tx.import_envelope(conn.tally_company, 'Vouchers', tx.order_voucher_xml(
            'Purchase Order', date, number, conn._ti_ledger_name(po.partner_id.commercial_partner_id), lines,
            conn.purchase_ledger, conn.godown, order_no=order_no, narration=_('Odoo %s', po.name),
            due_date=date, action=action, tag_number=link.tally_name if link else None,
            tag_date=link.tally_date if link else None))

    def _ti_build_receipt_note(self, picking):
        conn = self.connection_id
        po = picking.purchase_id
        po_link = self.env['ti.tally.link']._ti_get(conn, 'purchase_order', po)
        if not po_link:
            raise UserError(_('%s is not in Tally yet.', po.name))
        date = self._ti_voucher_date(picking.date_done)
        lines = []
        for move in picking.move_ids.filtered(lambda m: m.state == 'done' and m.quantity_done and m.purchase_line_id):
            pol = move.purchase_line_id
            qty = move.product_uom._compute_quantity(move.quantity_done, pol.product_uom)
            rate = round(pol.price_subtotal / pol.product_qty, 2) if pol.product_qty else 0.0
            lines.append({'item': conn._ti_item_name(move.product_id), 'unit': conn._ti_unit_name(pol.product_uom),
                          'qty': qty, 'rate': rate, 'amount': round(rate * qty, 2),
                          'due': self._ti_due_date(pol.date_planned or po.date_planned, date)})
        order_no = po_link.tally_order_no or po_link.tally_name
        self.order_no = order_no
        return tx.import_envelope(conn.tally_company, 'Vouchers', tx.order_voucher_xml(
            'Receipt Note', date, picking.name, conn._ti_ledger_name(po.partner_id.commercial_partner_id), lines,
            conn.purchase_ledger, conn.godown, order_no=order_no, narration=_('Odoo %(r)s for %(po)s',
                                                                              r=picking.name, po=po.name),
            reference=picking.name, due_date=date, tracking=picking.name))

    # ------------------------------------------------------------------
    # Tally's answer
    # ------------------------------------------------------------------
    def _ti_refused(self, message):
        """Tally said no: the reason in plain words here and on the order."""
        for entry in self:
            hint = tx.hint_for(message)
            entry.write({'state': 'refused', 'error': message, 'hint': hint})
            po = entry.purchase_id
            if po:
                po.sudo().message_post(body=Markup(_('<b>Not taken by Tally</b> (%(what)s): %(why)s%(hint)s')) % {
                    'what': entry.name, 'why': message, 'hint': (' ' + hint) if hint else ''})

    def _ti_accepted(self, result):
        """Tally saved it: link the record; for a voucher ask Tally for its ID and number."""
        self.ensure_one()
        conn, record = self.connection_id, self._ti_record()
        Link = self.env['ti.tally.link'].sudo()
        values = {'state': 'done', 'done_on': fields.Datetime.now(), 'error': False, 'hint': False}
        if self.kind in MASTER_KINDS:
            name = {'ledger': conn._ti_ledger_name, 'unit': conn._ti_unit_name,
                    'stock_item': conn._ti_item_name}[self.kind](record)
            Link._ti_set(conn, self.kind, record, tally_name=name)
            values['tally_name'] = name
            if self.kind == 'ledger':
                self.env['ti.tally.ledger'].sudo()._ti_link_sent(conn, name, record)
        else:
            link = Link._ti_get(conn, self.kind, record)
            if self.action == 'cancel':
                link.cancelled = True
            elif result.get('last_vch_id') and self.action == 'create':
                date = self._ti_voucher_date(record.date_approve or record.date_order) if self.kind == 'purchase_order' \
                    else self._ti_voucher_date(record.date_done)
                conn._ti_queue('lookup', tx.voucher_by_master_id_request(conn.tally_company, result['last_vch_id'],
                                                                           date - timedelta(days=1), date + timedelta(days=1)),
                               _('Read the number Tally gave %s', record.display_name),
                               params={'outbox_id': self.id, 'master_id': result['last_vch_id']})
        self.write(values)
        po = self.purchase_id
        if po and self.kind in VOUCHER_TYPES:
            po.sudo().message_post(body=_('%(what)s is in Tally (%(action)s).', what=self.name,
                                          action=dict(self._fields['action'].selection)[self.action]))
