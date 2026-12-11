from odoo import _, api, fields, models
from odoo.exceptions import UserError

from .tally_voucher import CONFIRMED_STATES

DIRECTOR_HOLD = ('waiting', 'rejected')


class PurchaseOrderToTally(models.Model):
    """An approved order goes to Tally as a Purchase Order (D4A: through accounts' approval in To Tally while that
    is on), with the vendor, units and items Tally lacks; a change goes as "Alter", a cancellation as "Cancel"."""
    _inherit = 'purchase.order'

    ti_tally_status = fields.Char(string='Tally', compute='_compute_ti_tally_status')
    ti_tally_number = fields.Char(string='No. in Tally', compute='_compute_ti_tally_status')

    def _compute_ti_tally_status(self):
        Link, Outbox = self.env['ti.tally.link'].sudo(), self.env['ti.tally.outbox'].sudo()
        labels = dict(Outbox._fields['state'].selection)
        for po in self:
            po.ti_tally_status = po.ti_tally_number = False
            if not po.id:
                continue
            link = Link.search([('kind', '=', 'purchase_order'), ('res_model', '=', 'purchase.order'),
                                ('res_id', '=', po.id)], limit=1)
            entry = Outbox.search([('kind', '=', 'purchase_order'), ('res_model', '=', 'purchase.order'),
                                   ('res_id', '=', po.id)], limit=1, order='id desc')
            po.ti_tally_number = link.tally_name or False
            if link.tally_order_no and link.tally_name and link.tally_order_no != link.tally_name:
                po.ti_tally_number = _('%(no)s (Order No. %(order)s)', no=link.tally_name, order=link.tally_order_no)
            if entry and entry.state != 'done':
                po.ti_tally_status = labels[entry.state] + (': %s' % entry.error if entry.error else '')
            elif link:
                po.ti_tally_status = _('Cancelled in Tally') if link.cancelled else _('In Tally')

    def _ti_tally_connection(self):
        self.ensure_one()
        conn = self.env['ti.tally.connection'].sudo().search([('company_id', '=', self.company_id.id)], limit=1)
        return conn if conn and conn.send_orders and not conn.paused and not conn._ti_is_copy() else conn.browse()

    def _ti_tally_ready(self):
        self.ensure_one()
        held = 'ti_director_state' in self._fields and self.ti_director_state in DIRECTOR_HOLD
        return self.state in CONFIRMED_STATES and not held

    def _ti_queue_to_tally(self, action='create', force=False):
        """Queue the order (and what it needs) for Tally. Without force only orders confirmed since "Send Orders
        Confirmed From" and not sent yet."""
        Outbox, Link = self.env['ti.tally.outbox'].sudo(), self.env['ti.tally.link'].sudo()
        wanted = action
        for po in self:
            conn = po._ti_tally_connection()
            if not conn or not po._ti_tally_ready():
                continue
            link = Link._ti_get(conn, 'purchase_order', po)
            action = 'alter' if wanted == 'create' and link and not link.cancelled else wanted
            if not force:
                confirmed = fields.Datetime.to_datetime(po.date_approve or po.date_order)
                if link or (conn.send_from and confirmed and confirmed.date() < conn.send_from):
                    continue
            label = po.partner_ref or po.name
            masters = conn._ti_queue_masters_for(po, label) if action != 'cancel' else Outbox
            Outbox._ti_queue(conn, 'purchase_order', po, action=action, purchase=po, document=label,
                             name=_('Purchase Order %(no)s · %(vendor)s', no=label,
                                    vendor=po.partner_id.commercial_partner_id.name),
                             depends=masters)
            conn._ti_dispatch_outbox()
            conn._ti_run_direct()

    def write(self, vals):
        before = {po.id: po._ti_tally_ready() for po in self} if {'state', 'ti_director_state'} & set(vals) else {}
        result = super().write(vals)
        if before:
            self.filtered(lambda po: not before.get(po.id) and po._ti_tally_ready())._ti_queue_to_tally()
        if 'order_line' in vals and not self.env.context.get('ti_tally_import'):
            Link = self.env['ti.tally.link'].sudo()
            changed = self.filtered(lambda po: po._ti_tally_connection() and
                                    Link._ti_get(po._ti_tally_connection(), 'purchase_order', po))
            changed._ti_queue_to_tally('alter', force=True)
        return result

    def button_cancel(self):
        Link = self.env['ti.tally.link'].sudo()
        sent = self.filtered(lambda po: po._ti_tally_connection() and
                             Link._ti_get(po._ti_tally_connection(), 'purchase_order', po))
        result = super().button_cancel()
        Outbox = self.env['ti.tally.outbox'].sudo()
        for po in sent:
            conn = po._ti_tally_connection()
            Outbox._ti_queue(conn, 'purchase_order', po, action='cancel', purchase=po, document=po.partner_ref or po.name,
                             name=_('Cancel Purchase Order %s', po.partner_ref or po.name))
            conn._ti_dispatch_outbox()
            conn._ti_run_direct()
        return result

    def action_ti_send_to_tally(self):
        """Send to Tally (or send the change). Accounts still approve it while "Accounts approve" is on."""
        for po in self:
            if not po._ti_tally_connection():
                raise UserError(_('Sending to Tally is not switched on for %s (Tally > Settings > Connections).',
                                  po.company_id.name))
            if not po._ti_tally_ready():
                raise UserError(_('%s goes to Tally once it is confirmed and the directors have approved it.', po.name))
        self.sudo()._ti_queue_to_tally(force=True)
        return {'type': 'ir.actions.client', 'tag': 'display_notification',
                'params': {'message': _('Queued for Tally (To Tally list).'), 'type': 'info'}}


class StockPickingToTally(models.Model):
    """A validated receipt of a purchase order goes to Tally as a Receipt Note against the order (D3A: the GRN is
    entered in Odoo, counted once)."""
    _inherit = 'stock.picking'

    def _action_done(self):
        result = super()._action_done()
        Outbox, Link = self.env['ti.tally.outbox'].sudo(), self.env['ti.tally.link'].sudo()
        for picking in self.sudo().filtered(lambda p: p.picking_type_code == 'incoming' and p.purchase_id
                                                     and p.state == 'done'):
            po = picking.purchase_id
            conn = po._ti_tally_connection()
            if not conn:
                continue
            po_entry = Outbox.search([('kind', '=', 'purchase_order'), ('res_model', '=', 'purchase.order'),
                                      ('res_id', '=', po.id), ('state', 'not in', ('cancelled',))], limit=1,
                                     order='id desc')
            if not po_entry and not Link._ti_get(conn, 'purchase_order', po):
                po._ti_queue_to_tally(force=True)
                po_entry = Outbox.search([('kind', '=', 'purchase_order'), ('res_model', '=', 'purchase.order'),
                                          ('res_id', '=', po.id)], limit=1, order='id desc')
            Outbox._ti_queue(conn, 'receipt_note', picking, purchase=po, document=po.partner_ref or po.name,
                             name=_('Receipt Note %(r)s · %(po)s', r=picking.name, po=po.partner_ref or po.name),
                             depends=po_entry.filtered(lambda e: e.state != 'done'))
            conn._ti_dispatch_outbox()
            conn._ti_run_direct()
        return result


class PurchaseOrderLineToTally(models.Model):
    """A change of what was ordered (item, quantity, unit, price, discount) on an order already in Tally goes as
    "Alter"; receipts and bills writing the received or billed quantities do not."""
    _inherit = 'purchase.order.line'

    TI_TALLY_FIELDS = ('product_id', 'product_qty', 'product_uom', 'price_unit', 'discount', 'name')

    def _ti_sent_orders(self):
        Link = self.env['ti.tally.link'].sudo()
        return self.order_id.filtered(lambda po: po._ti_tally_connection() and
                                      Link._ti_get(po._ti_tally_connection(), 'purchase_order', po))

    def write(self, vals):
        result = super().write(vals)
        if set(self.TI_TALLY_FIELDS) & set(vals) and not self.env.context.get('ti_tally_import'):
            self._ti_sent_orders()._ti_queue_to_tally('alter', force=True)
        return result

    @api.model_create_multi
    def create(self, vals_list):
        lines = super().create(vals_list)
        if not self.env.context.get('ti_tally_import'):
            lines.filtered(lambda l: not l.display_type)._ti_sent_orders()._ti_queue_to_tally('alter', force=True)
        return lines

    def unlink(self):
        orders = self._ti_sent_orders()
        result = super().unlink()
        orders.exists()._ti_queue_to_tally('alter', force=True)
        return result
