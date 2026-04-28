# -*- coding: utf-8 -*-
import logging
from odoo import models, fields, api, _
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


class PurchaseOrder(models.Model):
    """Extend purchase.order with Tally sync."""
    _inherit = 'purchase.order'

    tally_synced = fields.Boolean(string='Synced to Tally', default=False, readonly=True)
    tally_last_synced = fields.Datetime(string='Last Synced to Tally', readonly=True)
    tally_sync_status = fields.Selection([
        ('not_synced', 'Not Synced'),
        ('synced', 'Synced'),
        ('failed', 'Sync Failed'),
    ], string='Tally Sync Status', default='not_synced', readonly=True)
    tally_sync_message = fields.Char(string='Sync Message', readonly=True)
    tally_sync_enabled = fields.Boolean(string='Sync to Tally', default=True)

    def _prepare_tally_po_data(self):
        """Prepare PO data for Tally XML."""
        self.ensure_one()
        lines = []
        for line in self.order_line:
            lines.append({
                'product_name': line.product_id.name if line.product_id else line.name,
                'price_unit': line.price_unit,
                'quantity': line.product_qty,
                'price_subtotal': line.price_subtotal,
                'uom': line.product_uom.name if line.product_uom else 'Nos',
            })
        return {
            'remote_id': 'ODOO-PO-%s' % self.id,
            'name': self.name,
            'date': self.date_order.strftime('%Y%m%d') if self.date_order else '',
            'partner_name': self.partner_id.name if self.partner_id else '',
            'amount_total': self.amount_total,
            'currency': self.currency_id.name if self.currency_id else 'INR',
            'lines': lines,
        }

    def action_sync_to_tally(self):
        """Push selected purchase orders to Tally."""
        config = self.env['tally.config'].get_default_config()
        if not config:
            raise UserError(_('No active Tally configuration found.'))

        connector = self.env['tally.connector']
        log = self.env['tally.sync.log'].create({
            'config_id': config.id,
            'sync_type': 'po_to_tally',
            'state': 'running',
            'records_total': len(self),
        })

        success_count = 0
        failed_count = 0

        for po in self.filtered(lambda o: o.tally_sync_enabled):
            try:
                data = po._prepare_tally_po_data()
                xml = connector._build_purchase_order_xml(config.company_name, data)
                result = connector._post_to_tally(config, xml)

                if result.get('success'):
                    po.write({
                        'tally_synced': True,
                        'tally_last_synced': fields.Datetime.now(),
                        'tally_sync_status': 'synced',
                        'tally_sync_message': 'Synced successfully',
                    })
                    self.env['tally.sync.log.line'].create({
                        'log_id': log.id,
                        'record_model': 'purchase.order',
                        'record_id': po.id,
                        'record_name': po.name,
                        'state': 'success',
                    })
                    success_count += 1
                else:
                    raise Exception(result.get('error', 'Tally error'))

            except Exception as e:
                _logger.error('Failed to sync PO %s to Tally: %s', po.name, str(e))
                po.write({'tally_sync_status': 'failed', 'tally_sync_message': str(e)[:200]})
                self.env['tally.sync.log.line'].create({
                    'log_id': log.id,
                    'record_model': 'purchase.order',
                    'record_id': po.id,
                    'record_name': po.name,
                    'state': 'failed',
                    'message': str(e),
                })
                failed_count += 1

        log.write({
            'state': 'success' if failed_count == 0 else ('partial' if success_count > 0 else 'failed'),
            'finished_at': fields.Datetime.now(),
            'records_success': success_count,
            'records_failed': failed_count,
        })

        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Purchase Order Sync'),
                'message': _('%s POs synced, %s failed') % (success_count, failed_count),
                'type': 'success' if failed_count == 0 else 'warning',
            }
        }

    @api.model
    def sync_pending_po_to_tally(self):
        """Cron: sync confirmed POs not yet in Tally."""
        pending = self.search([
            ('state', 'in', ['purchase', 'done']),
            ('tally_synced', '=', False),
            ('tally_sync_enabled', '=', True),
        ])
        if pending:
            pending.action_sync_to_tally()
