from odoo import _, api, fields, models
from odoo.tools import float_compare, float_is_zero

from .tally_voucher import CHECK_TODO, EARLY_TODO

# The administrator and directors are not buyers (as for the bill card)
NOT_BUYERS = ('ti_workflow_core.group_operations_director', 'ti_workflow_core.group_managing_director',
              'ti_workflow_core.group_system_admin')


class PurchaseOrderTally(models.Model):
    """The order's billing follows Tally: a bill removed in Tally no longer counts, and part payments
    lower what is to pay. Cards from Tally's bills: "Check the bill" (buyer) and "Booked in Tally before
    approval" (directors), each closed with OK."""
    _inherit = 'purchase.order'

    ti_tally_voucher_ids = fields.One2many('ti.tally.voucher', 'purchase_id', string='From Tally')

    @api.depends('ti_bill_ids.amount', 'ti_bill_ids.paid_date', 'ti_bill_ids.ti_tally_removed',
                 'ti_bill_ids.ti_paid_amount', 'amount_total')
    def _compute_ti_bills(self):
        for order in self:
            bills = order.ti_bill_ids.filtered(lambda b: not b.ti_tally_removed)
            rounding = order.currency_id.rounding or 0.01
            billed = sum(bills.mapped('amount'))
            to_pay = sum(max(b.amount - b.ti_paid_amount, 0.0) for b in bills if not b.paid_date)
            order.ti_billed_amount = billed
            order.ti_to_pay_amount = to_pay
            if not bills:
                order.ti_bill_status = 'none'
                order.ti_pay_status = 'no_bill'
                continue
            order.ti_bill_status = 'full' if float_compare(
                billed, order.amount_total - 1.0, precision_rounding=rounding) >= 0 else 'partial'
            if float_is_zero(to_pay, precision_rounding=rounding):
                order.ti_pay_status = 'paid'
            elif float_compare(to_pay, billed, precision_rounding=rounding) < 0:
                order.ti_pay_status = 'partial'
            else:
                order.ti_pay_status = 'unpaid'

    # ------------------------------------------------------------------
    # Cards
    # ------------------------------------------------------------------
    def _ti_tally_buyers(self):
        """Who checks a Tally bill that differs: the order's buyer (Buyer (Name), else the Purchase
        Representative) when they have purchase rights, else the company's Purchase Managers. Stores logins
        that raised the order (store@, inventory@ on UAT) and directors or the administrator are not buyers."""
        self.ensure_one()
        excluded = self.env['res.groups'].sudo()
        for xmlid in NOT_BUYERS:
            excluded |= self.env.ref(xmlid, raise_if_not_found=False) or excluded
        purchase = self.env.ref('purchase.group_purchase_user')

        def buyers(users):
            return users.filtered(lambda u: u.active and not u.share and purchase in u.groups_id
                                  and not (u.groups_id & excluded) and self.company_id in u.company_ids)
        named = self.sudo().ti_buyer_person_id.user_id if 'ti_buyer_person_id' in self._fields else self.env['res.users']
        return buyers(named) or buyers(self.sudo().user_id) or buyers(
            self.env.ref('purchase.group_purchase_manager').sudo().users)

    def _ti_tally_directors(self):
        """The directors the order waits for, else the one who rejected it."""
        self.ensure_one()
        users = self.env['res.users']
        if hasattr(self, '_ti_waiting_picks'):
            users = self._ti_waiting_picks('director').user_id
        if not users and 'ti_director_rejected_by' in self._fields:
            users = self.sudo().ti_director_rejected_by
        return users.filtered(lambda u: u.active and not u.share)

    def _ti_tally_card(self, ti_state, users, note):
        activity_type = self.env.ref('ti_workflow_core.mail_activity_type_ti_workflow_action',
                                     raise_if_not_found=False)
        if not activity_type:
            return
        for po in self.sudo():
            todos = po.activity_ids.filtered(lambda a: a.ti_state == ti_state)
            todos.write({'note': note})
            for user in users - todos.user_id:
                po.with_context(mail_activity_quick_update=True).activity_schedule(
                    activity_type_id=activity_type.id, user_id=user.id, ti_state=ti_state,
                    date_deadline=fields.Date.context_today(po), note=note)

    def _ti_task_card(self, task):
        if task.ti_state not in (CHECK_TODO, EARLY_TODO):
            return super()._ti_task_card(task)
        bills = self.ti_bill_ids.filtered(lambda b: b.ti_source == 'tally' and not b.ti_tally_removed)
        return {
            'step': _('Check the Tally bill') if task.ti_state == CHECK_TODO else _('Booked in Tally before approval'),
            'info': ' · '.join(v for v in (self.partner_id.display_name, self.partner_ref or '',
                                           ', '.join(bills.mapped('name'))) if v),
            'value': self._ti_fmt_amount(sum(bills.mapped('amount')), self.currency_id),
            'need_by': '',
            'done': _('OK'),
        }

    def _ti_task_done(self, activity):
        if activity.ti_state in (CHECK_TODO, EARLY_TODO):
            activity.sudo().action_feedback(feedback=_('Seen'))
            return
        parent = getattr(super(), '_ti_task_done', None)
        if parent:
            parent(activity)

    def _ti_task_open_action(self, ti_state):
        if ti_state in (CHECK_TODO, EARLY_TODO):
            return self.sudo().action_ti_open_bills()
        return super()._ti_task_open_action(ti_state)
