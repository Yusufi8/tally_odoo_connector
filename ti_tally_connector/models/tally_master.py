from odoo import _, api, fields, models

from . import tally_xml as tx

MASTER_KINDS = [
    ('unit', 'Units'),
    ('godown', 'Godowns'),
    ('voucher_type', 'Voucher types'),
    ('tax_ledger', 'Tax ledgers (Duties & Taxes)'),
    ('bank_ledger', 'Bank and cash ledgers'),
    ('stock_item', 'Stock items'),
]


class TiTallyMaster(models.Model):
    """Tally's lists read in step 0 (units, godowns, voucher types, tax and bank ledgers, stock items):
    what accounts check before Odoo sends anything in step 2. Voucher types also tell which custom types
    are purchases, payments or debit notes."""
    _name = 'ti.tally.master'
    _description = 'Tally List Entry'
    _order = 'kind, name'

    connection_id = fields.Many2one('ti.tally.connection', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='connection_id.company_id', store=True)
    kind = fields.Selection(MASTER_KINDS, required=True, index=True)
    name = fields.Char(required=True)
    guid = fields.Char(string='Tally ID')
    parent = fields.Char(string='Under / Unit')
    detail = fields.Char()

    @api.model
    def _ti_take(self, conn, kind, rows):
        """Replace the list of this kind with what Tally sent."""
        old = self.search([('connection_id', '=', conn.id), ('kind', '=', kind)])
        by_key = {(m.guid or m.name): m for m in old}
        seen = self.browse()
        for row in rows:
            if not row['name']:
                continue
            vals = {'name': row['name'], 'guid': row['guid'], 'parent': row['parent'], 'detail': row['detail']}
            master = by_key.get(row['guid'] or row['name'])
            if master:
                master.write(vals)
            else:
                master = self.create(dict(vals, connection_id=conn.id, kind=kind))
            seen |= master
        (old - seen).unlink()
        label = dict(MASTER_KINDS).get(kind, kind)
        return _('%(label)s: %(n)s read', label=label, n=len(seen))

    @api.model
    def _ti_base_type(self, conn, type_name):
        """The Tally base type (Purchase, Payment, Debit Note ...) of a voucher type, following "Under"."""
        types = {m.name: m.parent for m in self.search([('connection_id', '=', conn.id),
                                                        ('kind', '=', 'voucher_type')])}
        name = type_name
        for _depth in range(10):
            if name in tx.READ_BASE_TYPES or name not in types or not types[name] or types[name] == name:
                break
            name = types[name]
        return name
