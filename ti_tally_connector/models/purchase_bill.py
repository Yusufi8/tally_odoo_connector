from odoo import _, api, fields, models
from odoo.exceptions import UserError


class TiPurchaseBill(models.Model):
    """Bills (Tally) learn where they came from: typed in Odoo, or read from Tally (then Tally owns them,
    rule 1), with the payments and debit notes booked against them in Tally (part payments add up)."""
    _inherit = 'ti.purchase.bill'

    state = fields.Selection(selection_add=[('partial', 'Part paid'), ('paid',), ('removed', 'Removed in Tally')],
                             ondelete={'partial': lambda bills: bills.write({'state': 'unpaid'}),
                                       'removed': lambda bills: bills.write({'state': 'unpaid'})})
    ti_source = fields.Selection([('typed', 'Typed in Odoo'), ('tally', 'From Tally')], string='Source',
                                 default='typed', required=True, readonly=True)
    ti_tally_voucher_id = fields.Many2one('ti.tally.voucher', string='Tally Voucher', readonly=True, index=True)
    ti_tally_guid = fields.Char(string='Tally ID', readonly=True, index=True, copy=False)
    ti_tally_voucher_no = fields.Char(string='Tally Voucher No.', readonly=True)
    ti_tally_bill_ref = fields.Char(string='Tally Bill Reference', readonly=True,
                                    help='The name payments in Tally use for this bill (Agst Ref).')
    ti_tally_removed = fields.Boolean(string='Removed in Tally', readonly=True,
                                      help='Deleted or cancelled in Tally: kept for the record, no longer counted.')
    ti_booked_early = fields.Boolean(string='Booked Before Approval', readonly=True,
                                     help='Booked in Tally while the directors had not yet approved the order.')
    ti_payment_ids = fields.One2many('ti.purchase.bill.payment', 'bill_id', string='Payments (Tally)')
    ti_paid_amount = fields.Monetary(string='Paid', compute='_compute_ti_paid', store=True,
                                     currency_field='currency_id')
    ti_balance = fields.Monetary(string='Balance', compute='_compute_ti_paid', store=True,
                                 currency_field='currency_id')
    ti_paid_from = fields.Char(string='Paid From', compute='_compute_ti_paid', store=True)
    ti_payment_ref = fields.Char(string='Cheque / UTR No.', compute='_compute_ti_paid', store=True)

    @api.depends('ti_payment_ids.amount', 'ti_payment_ids.date', 'paid_date', 'amount')
    def _compute_ti_paid(self):
        for bill in self:
            lines = bill.ti_payment_ids.sorted(lambda l: (l.date or fields.Date.today(), l.id))
            paid = sum(lines.mapped('amount')) if lines else (bill.amount if bill.paid_date else 0.0)
            payments = lines.filtered(lambda l: l.kind == 'payment')
            bill.ti_paid_amount = paid
            bill.ti_balance = bill.amount - paid
            bill.ti_paid_from = payments[-1:].paid_from or False
            bill.ti_payment_ref = ', '.join(r for r in payments.mapped('reference') if r) or False

    @api.depends('paid_date', 'ti_tally_removed', 'ti_paid_amount')
    def _compute_state(self):
        for bill in self:
            if bill.ti_tally_removed:
                bill.state = 'removed'
            elif bill.paid_date:
                bill.state = 'paid'
            elif bill.ti_paid_amount > 0:
                bill.state = 'partial'
            else:
                bill.state = 'unpaid'

    @api.depends('due_date', 'paid_date', 'ti_tally_removed')
    def _compute_days_overdue(self):
        super()._compute_days_overdue()
        for bill in self.filtered('ti_tally_removed'):
            bill.days_overdue = 0

    def _ti_update_paid(self):
        """Paid On follows Tally: the date of the payment that settles the bill, empty while part is open."""
        for bill in self.filtered(lambda b: b.ti_payment_ids or b.ti_source == 'tally'):
            lines = bill.ti_payment_ids
            rounding = bill.currency_id.rounding or 0.01
            settled = lines and bill.amount - sum(lines.mapped('amount')) <= max(rounding, 0.5)
            paid_date = max(lines.mapped('date')) if settled else False
            if bill.paid_date != paid_date:
                bill.with_context(ti_tally_import=True).write({'paid_date': paid_date})

    def _ti_check_order_approved(self):
        """A bill read from Tally is already in the books: it is recorded and the directors get a card
        (D7A), it is not refused. Typed bills keep the rule."""
        if self.env.context.get('ti_tally_import'):
            return
        return super()._ti_check_order_approved()

    def write(self, vals):
        tally_owned = {'name', 'bill_date', 'amount', 'purchase_id'}
        if not self.env.context.get('ti_tally_import') and tally_owned & set(vals) and \
                any(b.ti_source == 'tally' and not b.ti_tally_removed for b in self):
            raise UserError(_('This bill comes from Tally: change it in Tally, and Odoo follows within minutes.'))
        return super().write(vals)

    def unlink(self):
        if not self.env.context.get('ti_tally_import') and \
                any(b.ti_source == 'tally' and not b.ti_tally_removed for b in self):
            raise UserError(_('This bill comes from Tally: delete or cancel it in Tally; Odoo then shows it as '
                              '"Removed in Tally".'))
        return super().unlink()

    def action_ti_mark_paid(self):
        if any(b.ti_source == 'tally' for b in self):
            raise UserError(_('This bill comes from Tally: its payment is read from Tally.'))
        return super().action_ti_mark_paid()


class TiPurchaseBillPayment(models.Model):
    """A payment or debit note booked in Tally against a bill (Agst Ref)."""
    _name = 'ti.purchase.bill.payment'
    _description = 'Payment of a Bill (Tally)'
    _order = 'date desc, id desc'

    bill_id = fields.Many2one('ti.purchase.bill', required=True, ondelete='cascade', index=True)
    purchase_id = fields.Many2one(related='bill_id.purchase_id', store=True)
    company_id = fields.Many2one(related='bill_id.company_id', store=True)
    currency_id = fields.Many2one(related='bill_id.currency_id')
    voucher_id = fields.Many2one('ti.tally.voucher', string='Tally Voucher', ondelete='cascade', index=True)
    tally_voucher_no = fields.Char(related='voucher_id.number', string='Tally Voucher No.')
    kind = fields.Selection([('payment', 'Payment'), ('debit_note', 'Debit note')], required=True, default='payment')
    date = fields.Date(required=True)
    amount = fields.Monetary(required=True, currency_field='currency_id')
    paid_from = fields.Char(string='Paid From', help='The bank or cash ledger in Tally.')
    reference = fields.Char(string='Cheque / UTR No.')
    mode = fields.Char(string='Mode', help='Cheque, e-Fund Transfer ... as in Tally.')
