# -*- coding: utf-8 -*-
import logging
from odoo import models, fields, api, _
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


class ResPartner(models.Model):
    """Extend res.partner with Tally ledger sync capability."""
    _inherit = 'res.partner'

    # Tally sync fields
    tally_sync_enabled = fields.Boolean(
        string='Sync to Tally',
        default=True,
        help='When enabled, this partner will be pushed to Tally as a Ledger',
    )
    tally_ledger_name = fields.Char(
        string='Tally Ledger Name',
        help='Name used in Tally (defaults to partner name if empty)',
    )
    tally_ledger_group = fields.Char(
        string='Tally Ledger Group',
        help='Override the default ledger group in Tally for this partner',
    )
    tally_last_synced = fields.Datetime(string='Last Synced to Tally', readonly=True)
    tally_sync_status = fields.Selection([
        ('not_synced', 'Not Synced'),
        ('synced', 'Synced'),
        ('pending', 'Pending Sync'),
        ('failed', 'Sync Failed'),
    ], string='Tally Sync Status', default='not_synced', readonly=True)
    tally_sync_message = fields.Char(string='Last Sync Message', readonly=True)

    def _get_tally_ledger_group(self, config):
        """Determine the Tally ledger group for this partner."""
        self.ensure_one()
        if self.tally_ledger_group:
            return self.tally_ledger_group
        if self.supplier_rank > 0:
            return config.vendor_group or 'Sundry Creditors'
        return config.customer_group or 'Sundry Debtors'

    def _prepare_tally_ledger_data(self, config):
        """Prepare partner data dict for Tally ledger creation."""
        self.ensure_one()
        return {
            'name': self.tally_ledger_name or self.name,
            'group': self._get_tally_ledger_group(config),
            'street': self.street or '',
            'city': self.city or '',
            'zip': self.zip or '',
            'country': self.country_id.name if self.country_id else 'India',
            'phone': self.phone or self.mobile or '',
            'email': self.email or '',
            'vat': self.vat or '',  # GSTIN
            'pan': '',  # Custom field if needed
            'gst_type': 'Regular',
            'opening_balance': 0.0,
        }

    def action_sync_to_tally(self):
        """Manually sync selected partners to Tally."""
        config = self.env['tally.config'].get_default_config()
        if not config:
            raise UserError(_('No active Tally configuration found. Please configure Tally connection first.'))

        connector = self.env['tally.connector']
        log = self.env['tally.sync.log'].create({
            'config_id': config.id,
            'sync_type': 'partner_to_tally',
            'state': 'running',
            'records_total': len(self),
        })

        success_count = 0
        failed_count = 0

        for partner in self:
            if not partner.tally_sync_enabled:
                self.env['tally.sync.log.line'].create({
                    'log_id': log.id,
                    'record_model': 'res.partner',
                    'record_id': partner.id,
                    'record_name': partner.name,
                    'state': 'skipped',
                    'message': 'Tally sync disabled for this partner',
                })
                continue
            try:
                data = partner._prepare_tally_ledger_data(config)
                xml = connector._build_ledger_create_xml(config.company_name, data)
                result = connector._post_to_tally(config, xml)

                if result.get('success'):
                    partner.write({
                        'tally_last_synced': fields.Datetime.now(),
                        'tally_sync_status': 'synced',
                        'tally_sync_message': 'Successfully synced to Tally',
                    })
                    self.env['tally.sync.log.line'].create({
                        'log_id': log.id,
                        'record_model': 'res.partner',
                        'record_id': partner.id,
                        'record_name': partner.name,
                        'state': 'success',
                        'message': 'Created/Updated ledger in Tally',
                        'tally_response': result.get('raw', ''),
                    })
                    success_count += 1
                else:
                    raise Exception(result.get('error', 'Unknown Tally error'))

            except Exception as e:
                _logger.error('Failed to sync partner %s to Tally: %s', partner.name, str(e))
                partner.write({
                    'tally_sync_status': 'failed',
                    'tally_sync_message': str(e)[:200],
                })
                self.env['tally.sync.log.line'].create({
                    'log_id': log.id,
                    'record_model': 'res.partner',
                    'record_id': partner.id,
                    'record_name': partner.name,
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
                'title': _('Tally Sync Complete'),
                'message': _('%s synced, %s failed') % (success_count, failed_count),
                'type': 'success' if failed_count == 0 else 'warning',
            }
        }

    @api.model
    def sync_all_partners_to_tally(self):
        """Cron job: sync all enabled partners to Tally."""
        partners = self.search([
            ('tally_sync_enabled', '=', True),
            '|', ('supplier_rank', '>', 0), ('customer_rank', '>', 0),
        ])
        if partners:
            partners.action_sync_to_tally()
