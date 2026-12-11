import copy
import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools.misc import format_amount, format_date

from . import tally_xml as tx

_logger = logging.getLogger(__name__)

STATES = [
    ('applied', 'Recorded in Odoo'),
    ('to_match', 'To match'),
    ('skipped', 'Not for Odoo'),
    ('removed', 'Removed in Tally'),
    ('error', 'Error'),
]
BASE_TYPES = [('purchase', 'Purchase bill'), ('payment', 'Payment'), ('debit_note', 'Debit note'),
              ('other', 'Other')]
TALLY_TO_BASE = {tx.PURCHASE: 'purchase', tx.PAYMENT: 'payment', tx.DEBIT_NOTE: 'debit_note'}
CONFIRMED_STATES = ('purchase', 'po_sent', 'received', 'done')
# open orders a bill could be for (the vendor-and-amount suggestion, D6A)
OPEN_STAGES = ('not_received', 'partial', 'bill_pending', 'payment_pending')

# My Tasks cards (ti_state of the To-Do)
MATCH_TODO = 'ti_tally_match'          # accounts: a Tally bill or payment Odoo could not place
REMOVED_TODO = 'ti_tally_removed'      # accounts: a recorded voucher was deleted or cancelled in Tally
CHECK_TODO = 'ti_tally_check'          # buyer (on the order): the bill differs from what was received
EARLY_TODO = 'ti_tally_early'          # directors (on the order): booked in Tally before their approval


class TiTallyVoucher(models.Model):
    """A purchase bill, payment or debit note as booked in Tally, and what Odoo did with it (the
    "From Tally" list). Tally owns these (rule 1): Odoo records them, never refuses them (rule 5), and
    never copies them into its accounting (problem 13)."""
    _name = 'ti.tally.voucher'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _description = 'Voucher from Tally'
    _order = 'date desc, id desc'

    connection_id = fields.Many2one('ti.tally.connection', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='connection_id.company_id', store=True, index=True)
    currency_id = fields.Many2one(related='company_id.currency_id')
    name = fields.Char(compute='_compute_name', store=True)
    guid = fields.Char(string='Tally ID', required=True, index=True)
    master_id = fields.Integer(string='Tally Master No.')
    alter_id = fields.Integer(string='Tally Alteration No.', index=True)
    date = fields.Date(index=True)
    type_name = fields.Char(string='Tally Voucher Type')
    base_type = fields.Selection(BASE_TYPES, string='Kind', index=True)
    number = fields.Char(string='Tally Voucher No.')
    reference = fields.Char(string='Supplier Invoice No.')
    reference_date = fields.Date(string='Supplier Invoice Date')
    party_name = fields.Char(string='Party (Tally)')
    narration = fields.Text()
    amount = fields.Monetary(currency_field='currency_id')
    order_refs = fields.Char(string='PO Numbers in Tally')
    ledger_id = fields.Many2one('ti.tally.ledger', string='Tally Ledger')
    partner_id = fields.Many2one('res.partner', string='Vendor')
    state = fields.Selection(STATES, default='applied', required=True, index=True)
    message = fields.Char(string='What Odoo Did')
    purchase_id = fields.Many2one('purchase.order', string='Purchase Order', index=True)
    suggested_purchase_id = fields.Many2one('purchase.order', string='Suggested Order')
    manual_purchase_id = fields.Many2one('purchase.order', string='Chosen Order',
                                         domain="[('company_id', '=', company_id), "
                                                "('state', 'in', ('purchase', 'po_sent', 'received', 'done'))]")
    bill_id = fields.Many2one('ti.purchase.bill', string='Bill (Tally)')
    payment_line_ids = fields.One2many('ti.purchase.bill.payment', 'voucher_id', string='Recorded Against')
    manual_bill_id = fields.Many2one('ti.purchase.bill', string='Chosen Bill',
                                     domain="[('company_id', '=', company_id), ('state', 'in', ('unpaid', 'partial'))]")
    unmatched_amount = fields.Monetary(string='Not Placed', currency_field='currency_id')
    bank_ledger = fields.Char(string='Paid From')
    instrument = fields.Char(string='Cheque / UTR No.')
    instrument_date = fields.Date(string='Cheque / UTR Date')
    transaction_type = fields.Char(string='Payment Mode')
    data = fields.Json(string='As Read from Tally')
    ti_set_aside = fields.Boolean(string='Set Aside by Accounts', readonly=True,
                                  help='Marked "Not for Odoo": not recorded again by itself.')

    _sql_constraints = [('guid_uniq', 'unique(connection_id, guid)', 'A Tally voucher is read once per connection.')]

    @api.depends('type_name', 'number', 'party_name')
    def _compute_name(self):
        for voucher in self:
            voucher.name = ' · '.join(v for v in (voucher.type_name, voucher.number, voucher.party_name) if v) or '-'

    # ------------------------------------------------------------------
    # From Tally's reply
    # ------------------------------------------------------------------
    @api.model
    def _ti_upsert(self, conn, data):
        """Store a voucher read from Tally and act on it. A voucher Odoo already has in this version is left
        alone, so reading the same reply twice changes nothing (problem 4)."""
        voucher = self.search([('connection_id', '=', conn.id), ('guid', '=', data['guid'])], limit=1)
        # the same version again: leave what is recorded alone; look again at what waited or was set aside by
        # itself (an order or a vendor link may have come since), not at what accounts set aside
        if voucher and voucher.alter_id >= data['alter_id'] and (
                voucher.state in ('applied', 'removed') or voucher.ti_set_aside):
            return voucher
        base = TALLY_TO_BASE.get(data['base_type']) or TALLY_TO_BASE.get(
            self.env['ti.tally.master']._ti_base_type(conn, data['type_name'])) or self._ti_guess_base(data)
        ledger = self.env['ti.tally.ledger']._ti_find(conn, data['party']) if data['party'] else False
        vals = {
            'master_id': data['master_id'], 'alter_id': data['alter_id'], 'date': data['date'],
            'type_name': data['type_name'], 'base_type': base, 'number': data['number'],
            'reference': data['reference'], 'reference_date': data['reference_date'],
            'party_name': data['party'], 'narration': data['narration'], 'amount': data['party_amount'],
            'order_refs': ', '.join(tx.order_numbers(*(data['orders'] + [data['narration'], data['reference']]))),
            'ledger_id': ledger.id if ledger else False,
            'partner_id': ledger.partner_id.id if ledger and ledger.match_state == 'linked' else False,
            'data': self._ti_json(data),
        }
        if voucher:
            voucher.write(vals)
        else:
            voucher = self.create(dict(vals, connection_id=conn.id, guid=data['guid']))
        voucher._ti_apply()
        return voucher

    @staticmethod
    def _ti_json(data):
        """The parsed voucher with its dates as text (kept to apply again without asking Tally)."""
        def clean(value):
            if isinstance(value, dict):
                return {k: clean(v) for k, v in value.items()}
            if isinstance(value, list):
                return [clean(v) for v in value]
            if hasattr(value, 'isoformat'):
                return value.isoformat()
            return value
        return clean(data)

    @staticmethod
    def _ti_guess_base(data):
        name = (data['type_name'] or '').lower()
        if 'debit' in name:
            return 'debit_note'
        if 'payment' in name:
            return 'payment'
        if 'purchase' in name and 'order' not in name:
            return 'purchase'
        return 'other'

    def _ti_entries(self):
        self.ensure_one()
        entries = copy.deepcopy((self.data or {}).get('entries') or [])
        for entry in entries:
            for alloc in entry.get('bills') or []:
                alloc['due_date'] = fields.Date.to_date(alloc.get('due_date'))
        return entries

    def _ti_apply(self):
        """Do what the voucher means in Odoo. A fault stays on this voucher; the others go on."""
        for voucher in self:
            try:
                with self.env.cr.savepoint():
                    voucher._ti_apply_one()
            except Exception as exc:
                _logger.exception('Tally voucher %s could not be recorded', voucher.guid)
                voucher.write({'state': 'error', 'message': _('Could not be recorded: %s', exc)})
            voucher._ti_sync_cards()

    def _ti_apply_one(self):
        data = self.data or {}
        if data.get('cancelled') or data.get('optional'):
            self._ti_remove(_('Cancelled in Tally') if data.get('cancelled') else _('Optional in Tally'))
            return
        if self.date and self.date < self.connection_id.start_date:
            self.write({'state': 'skipped', 'message': _('Dated before Read From (%s)',
                                                         format_date(self.env, self.connection_id.start_date))})
            return
        if self.base_type == 'purchase':
            self._ti_apply_purchase()
        elif self.base_type in ('payment', 'debit_note'):
            self._ti_apply_payment()
        else:
            self.write({'state': 'skipped', 'message': _('Not a purchase, payment or debit note')})

    # ------------------------------------------------------------------
    # Purchase bills
    # ------------------------------------------------------------------
    def _ti_find_order(self):
        """(order, reason, suggestion): by the chosen order, else the PO numbers written in Tally, else
        nothing but a vendor-and-amount suggestion (D6A)."""
        PO = self.env['purchase.order'].sudo()
        base = [('company_id', '=', self.company_id.id), ('state', 'in', CONFIRMED_STATES)]
        if self.manual_purchase_id:
            return self.manual_purchase_id, '', False
        numbers = [n.strip() for n in (self.order_refs or '').split(',') if n.strip()]
        found = PO.browse()
        for number in numbers:
            exact = PO.search(base + ['|', ('name', '=', number), ('partner_ref', '=ilike', number)])
            found |= exact or PO.search(base + [('partner_ref', 'ilike', number)])
        vendor = self.partner_id.commercial_partner_id
        if len(found) == 1:
            if vendor and found.partner_id.commercial_partner_id != vendor:
                return False, _('%(po)s is for %(theirs)s, but Tally\'s bill is for %(ours)s',
                                po=found.name, theirs=found.partner_id.display_name,
                                ours=self.party_name), False
            return found, '', False
        suggestion = self._ti_suggest_order(self._ti_vendor())
        if len(found) > 1:
            return False, _('Several orders carry %s', ', '.join(numbers)), suggestion
        if numbers:
            return False, _('No confirmed order with %s in Odoo', ', '.join(numbers)), suggestion
        return False, _('Tally\'s bill has no PO number'), suggestion

    def _ti_suggest_order(self, vendor):
        if not vendor:
            return False
        tolerance = max(self.connection_id.amount_tolerance, 0.0)
        orders = self.env['purchase.order'].sudo().search([
            ('company_id', '=', self.company_id.id), ('state', 'in', CONFIRMED_STATES),
            ('partner_id', 'child_of', vendor.id), ('ti_follow_stage', 'in', OPEN_STAGES)])
        close = orders.filtered(lambda po: abs(po.amount_total - po.ti_billed_amount - self.amount) <= tolerance)
        return close[:1] if len(close) == 1 else False

    def _ti_vendor(self):
        """The voucher's vendor: the linked partner, else the one matched by name and still to confirm."""
        self.ensure_one()
        if self.partner_id:
            return self.partner_id.commercial_partner_id
        if self.ledger_id.match_state == 'to_confirm':
            return self.ledger_id.partner_id.commercial_partner_id
        return self.env['res.partner']

    def _ti_vendor_in_odoo(self):
        """Whether the vendor is one Odoo buys from (an open order, of any date, or an order since Read From):
        else its Tally bills (rent, power ...) are not for Odoo."""
        vendor = self._ti_vendor()
        if not vendor:
            return False
        return bool(self.env['purchase.order'].sudo().search_count([
            ('company_id', '=', self.company_id.id), ('state', 'in', CONFIRMED_STATES),
            ('partner_id', 'child_of', vendor.id), '|', ('ti_follow_stage', 'in', OPEN_STAGES),
            ('date_order', '>=', self.connection_id.start_date)]))

    def _ti_new_ref(self):
        """The bill's own reference in Tally (New Ref): what payments name it by."""
        for entry in self._ti_entries():
            if entry.get('is_party'):
                for alloc in entry.get('bills') or []:
                    if (alloc.get('type') or '').lower().startswith('new'):
                        return alloc
        return {}

    def _ti_apply_purchase(self):
        order, reason, suggestion = self._ti_find_order()
        if not order:
            if self.bill_id:        # it was on an order before: Tally's change took it off
                self.bill_id.with_context(ti_tally_import=True).write({'ti_tally_removed': True})
            tentative = not self.partner_id and self.ledger_id.match_state == 'to_confirm'
            if tentative:
                reason = _('%s; the vendor is matched by name only: confirm it under Vendors and Customers',
                           reason)
            wanted = bool(self.order_refs) or self._ti_vendor_in_odoo()
            self.write({
                'state': 'to_match' if wanted else 'skipped', 'purchase_id': False,
                'suggested_purchase_id': suggestion.id if suggestion else False,
                'message': reason if wanted else _('No PO number, and Odoo has no order from this vendor'),
            })
            return
        new_ref = self._ti_new_ref()
        vals = {
            'purchase_id': order.id,
            'name': self.reference or new_ref.get('name') or self.number or _('Tally bill'),
            'bill_date': self.reference_date or self.date,
            'amount': self.amount,
            'due_date': new_ref.get('due_date') or False,
            'ti_source': 'tally', 'ti_tally_voucher_id': self.id, 'ti_tally_guid': self.guid,
            'ti_tally_voucher_no': self.number, 'ti_tally_bill_ref': new_ref.get('name') or self.reference,
            'ti_tally_removed': False,
        }
        Bill = self.env['ti.purchase.bill'].sudo().with_context(ti_tally_import=True)
        bill = (self.bill_id or Bill.search([('ti_tally_guid', '=', self.guid)], limit=1) or
                self._ti_typed_bill(order, vals['name'])).with_context(ti_tally_import=True)
        others = order.ti_bill_ids.filtered(lambda b: b != bill and not b.ti_tally_removed)
        if bill:
            bill.write(vals)
        else:
            bill = Bill.create(vals)
        held = 'ti_director_state' in order._fields and order.ti_director_state in ('waiting', 'rejected')
        if held and not bill.ti_booked_early:
            bill.ti_booked_early = True
        self.write({'state': 'applied', 'purchase_id': order.id, 'bill_id': bill.id, 'suggested_purchase_id': False,
                    'message': _('Bill %(bill)s on %(po)s, %(amount)s', bill=bill.name, po=order.name,
                                 amount=format_amount(self.env, bill.amount, self.currency_id))})
        expected = self._ti_expected(order, others)
        if expected is not None and abs(expected - bill.amount) > max(self.connection_id.amount_tolerance, 0.0):
            order._ti_tally_card(CHECK_TODO, order._ti_tally_buyers(), _(
                'Tally bill %(bill)s is %(amount)s; Odoo expects %(expected)s for what was received and not yet '
                'billed. Check the bill with accounts.', bill=bill.name,
                amount=format_amount(self.env, bill.amount, self.currency_id),
                expected=format_amount(self.env, expected, self.currency_id)))
        if held:
            order._ti_tally_card(EARLY_TODO, order._ti_tally_directors(), _(
                'Accounts booked bill %(bill)s (%(amount)s) in Tally while the order still waits for your '
                'approval.', bill=bill.name, amount=format_amount(self.env, bill.amount, self.currency_id)))

    def _ti_typed_bill(self, order, name):
        """A bill accounts typed in Odoo before the connector: Tally's voucher takes it over."""
        key = tx.name_key(name)
        typed = order.ti_bill_ids.filtered(lambda b: b.ti_source != 'tally' and tx.name_key(b.name) == key)
        return typed[:1]

    @staticmethod
    def _ti_expected(order, other_bills):
        """What this bill should be: the value received (with tax) less what is already billed. Services
        and orders with nothing received yet: the order's total."""
        lines = order.order_line.filtered(lambda l: not l.display_type)
        if not lines:
            return None
        received = 0.0
        for line in lines:
            if line.product_id.type in ('product', 'consu') and line.product_qty:
                received += line.price_total * min(line.qty_received / line.product_qty, 1.0)
            else:
                received += line.price_total
        if not any(l.qty_received for l in lines if l.product_id.type in ('product', 'consu')):
            received = order.amount_total
        return received - sum(other_bills.mapped('amount'))

    # ------------------------------------------------------------------
    # Payments and debit notes
    # ------------------------------------------------------------------
    def _ti_apply_payment(self):
        entries = self._ti_entries()
        party = [e for e in entries if e.get('is_party')]
        others = [e for e in entries if not e.get('is_party')]
        bank = next((e for e in others if e.get('banks')), others[0] if others else {})
        bank_info = (bank.get('banks') or [{}])[0] if bank else {}
        self.write({
            'bank_ledger': bank.get('ledger') if self.base_type == 'payment' else False,
            'instrument': bank_info.get('instrument') or False,
            'instrument_date': fields.Date.to_date(bank_info.get('instrument_date')) or False,
            'transaction_type': bank_info.get('transaction_type') or False,
        })
        self.payment_line_ids.sudo().unlink()       # Tally's version replaces what Odoo recorded before
        Line = self.env['ti.purchase.bill.payment'].sudo()
        unplaced, reasons, placed = 0.0, [], []
        for entry in party:
            allocations = entry.get('bills') or []
            if not allocations:
                unplaced += abs(entry.get('amount') or 0.0)
                reasons.append(_('not against a bill'))
            for alloc in allocations:
                bill = False
                if (alloc.get('type') or '').lower().startswith('agst'):
                    bill = self._ti_find_bill(alloc.get('name'))
                    if not bill:
                        reasons.append(_('no Odoo bill "%s"', alloc.get('name')))
                else:
                    reasons.append(' '.join(v for v in (alloc.get('type') or _('on account'), alloc.get('name')) if v))
                if bill:
                    placed.append(Line.create(self._ti_line_vals(bill, alloc.get('amount') or 0.0)))
                else:
                    unplaced += alloc.get('amount') or 0.0
        if unplaced and self.manual_bill_id:
            placed.append(Line.create(self._ti_line_vals(self.manual_bill_id, unplaced)))
            unplaced = 0.0
        bills = self.env['ti.purchase.bill'].union(*[line.bill_id for line in placed])
        bills._ti_update_paid()
        kind = _('Payment') if self.base_type == 'payment' else _('Debit note')
        if not unplaced:
            self.write({'state': 'applied', 'unmatched_amount': 0.0, 'purchase_id': bills[:1].purchase_id.id,
                        'message': _('%(kind)s on %(bills)s', kind=kind,
                                     bills=', '.join('%s (%s)' % (b.name, b.purchase_id.name) for b in bills))})
            return
        wanted = bool(placed) or self._ti_vendor_has_open_bills() or self._ti_vendor_in_odoo()
        self.write({
            'state': 'to_match' if wanted else 'skipped', 'unmatched_amount': unplaced,
            'purchase_id': bills[:1].purchase_id.id if bills else False,
            'message': (_('%(amount)s not placed: %(why)s', amount=format_amount(self.env, unplaced, self.currency_id),
                          why='; '.join(reasons) or '-') if wanted else
                        _('No open bill or order of this vendor in Odoo')),
        })

    def _ti_line_vals(self, bill, amount):
        return {
            'bill_id': bill.id, 'voucher_id': self.id, 'date': self.date, 'amount': amount,
            'kind': 'debit_note' if self.base_type == 'debit_note' else 'payment',
            'paid_from': self.bank_ledger, 'reference': self.instrument, 'mode': self.transaction_type,
        }

    def _ti_find_bill(self, name):
        if not name:
            return False
        Bill = self.env['ti.purchase.bill'].sudo()
        domain = [('company_id', '=', self.company_id.id), ('ti_tally_removed', '=', False),
                  '|', ('ti_tally_bill_ref', '=ilike', name), ('name', '=ilike', name)]
        vendor = self.partner_id.commercial_partner_id
        bills = Bill.search(domain)
        if vendor:
            bills = bills.filtered(lambda b: b.partner_id.commercial_partner_id == vendor) or bills.filtered(
                lambda b: b.ti_tally_voucher_id.party_name == self.party_name)
        elif self.party_name:
            bills = bills.filtered(lambda b: b.ti_tally_voucher_id.party_name == self.party_name)
        return bills if len(bills) == 1 else False

    def _ti_vendor_has_open_bills(self):
        vendor = self._ti_vendor()
        if not vendor:
            return False
        return bool(self.env['ti.purchase.bill'].sudo().search_count([
            ('company_id', '=', self.company_id.id), ('state', 'in', ('unpaid', 'partial')),
            ('partner_id', 'child_of', vendor.id)]))

    # ------------------------------------------------------------------
    # Removed in Tally
    # ------------------------------------------------------------------
    def _ti_remove(self, reason):
        """Deleted, cancelled or made optional in Tally: Odoo's copy stops counting and stays visible
        (rule 3); if it had been recorded, accounts get a card."""
        for voucher in self:
            # a card only when Odoo had recorded something (a voucher read the first time already cancelled: none)
            was_recorded = bool(voucher.bill_id and not voucher.bill_id.ti_tally_removed) or bool(voucher.payment_line_ids)
            if voucher.bill_id:
                voucher.bill_id.with_context(ti_tally_import=True).write({'ti_tally_removed': True})
            bills = voucher.payment_line_ids.bill_id
            voucher.payment_line_ids.sudo().unlink()
            bills._ti_update_paid()
            voucher.write({'state': 'removed', 'message': reason})
            if was_recorded:
                voucher._ti_card(REMOVED_TODO, _('%(what)s: %(name)s was recorded in Odoo and no longer counts.',
                                                 what=reason, name=voucher.name))
            voucher._ti_sync_cards()

    # ------------------------------------------------------------------
    # Buttons on "To match"
    # ------------------------------------------------------------------
    def action_use_suggestion(self):
        for voucher in self.filtered('suggested_purchase_id'):
            voucher.manual_purchase_id = voucher.suggested_purchase_id
        return self.action_record_again()

    def action_record_again(self):
        """Record with the chosen order or bill (or after linking the vendor)."""
        for voucher in self:
            if voucher.state == 'removed':
                raise UserError(_('%s was removed in Tally.', voucher.name))
            ledger = voucher.ledger_id or self.env['ti.tally.ledger']._ti_find(voucher.connection_id,
                                                                                voucher.party_name)
            voucher.sudo().write({'ledger_id': ledger.id if ledger else False,
                                  'partner_id': ledger.partner_id.id if ledger and ledger.match_state == 'linked'
                                  else voucher.partner_id.id})
            voucher.sudo()._ti_apply()
        return True

    def _ti_reapply_after_link(self):
        """Record again with the ledger's partner, unless accounts set the voucher aside themselves."""
        for voucher in self.filtered(lambda v: not v.ti_set_aside):
            ledger = voucher.ledger_id
            voucher.partner_id = ledger.partner_id if ledger.match_state == 'linked' else False
            voucher._ti_apply()

    def action_not_for_odoo(self):
        self.sudo().write({'state': 'skipped', 'ti_set_aside': True,
                           'message': _('Marked "not for Odoo" by %s', self.env.user.name)})
        self.sudo()._ti_sync_cards()
        return True

    # ------------------------------------------------------------------
    # My Tasks
    # ------------------------------------------------------------------
    def _ti_accounts_users(self):
        """Accounts of the company: Bookkeepers who are not directors or the administrator (as for "Record
        the bill from Tally"), else the Tally managers."""
        self.ensure_one()
        order = self.env['purchase.order'].sudo().new({'company_id': self.company_id.id})
        users = order._ti_bill_users()
        if not users:
            users = self.env.ref('ti_tally_connector.group_tally_manager').sudo().users.filtered(
                lambda u: u.active and not u.share and self.company_id in u.company_ids and u.id != 1)
        return users

    def _ti_card(self, ti_state, note):
        activity_type = self.env.ref('ti_workflow_core.mail_activity_type_ti_workflow_action',
                                     raise_if_not_found=False)
        if not activity_type:
            return
        for voucher in self.sudo():
            todos = voucher.activity_ids.filtered(lambda a: a.ti_state == ti_state)
            todos.write({'note': note})
            for user in voucher._ti_accounts_users() - todos.user_id:
                voucher.with_context(mail_activity_quick_update=True).activity_schedule(
                    activity_type_id=activity_type.id, user_id=user.id, ti_state=ti_state,
                    date_deadline=fields.Date.context_today(voucher), note=note)

    def _ti_sync_cards(self):
        """"Match the Tally bill" while the voucher waits for a person; gone once it is placed or set aside."""
        for voucher in self.sudo():
            todos = voucher.activity_ids.filtered(lambda a: a.ti_state == MATCH_TODO)
            if voucher.state == 'to_match':
                voucher._ti_card(MATCH_TODO, voucher.message or '')
            else:
                todos.unlink()

    def _ti_task_card(self, task):
        what = _('Match the Tally bill') if self.base_type == 'purchase' else _('Place the Tally payment')
        steps = {MATCH_TODO: what, REMOVED_TODO: _('Removed in Tally')}
        return {
            'step': steps.get(task.ti_state, _('Tally')),
            'info': ' · '.join(v for v in (self.party_name, self.number, self.message) if v),
            'value': format_amount(self.env, self.amount, self.currency_id),
            'need_by': format_date(self.env, self.date) if self.date else '',
            'done': _('OK') if task.ti_state == REMOVED_TODO else '',
        }

    def _ti_task_done(self, activity):
        if activity.ti_state == REMOVED_TODO:
            activity.sudo().action_feedback(feedback=_('Seen'))
