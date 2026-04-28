# -*- coding: utf-8 -*-
import logging
from odoo import models, fields, api, _
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

# Mapping from Odoo journal type → Tally voucher type
JOURNAL_TO_TALLY_VOUCHER = {
    'sale': 'Sales',
    'purchase': 'Purchase',
    'cash': 'Payment',
    'bank': 'Payment',
    'general': 'Journal',
}


class AccountMove(models.Model):
    """Extend account.move with Tally voucher sync."""
    _inherit = 'account.move'

    tally_synced = fields.Boolean(string='Synced to Tally', default=False, readonly=True)
    tally_last_synced = fields.Datetime(string='Last Synced to Tally', readonly=True)
    tally_voucher_id = fields.Char(
        string='Tally Voucher ID',
        readonly=True,
        help='Remote ID in Tally after sync',
    )
    tally_sync_status = fields.Selection([
        ('not_synced', 'Not Synced'),
        ('synced', 'Synced'),
        ('failed', 'Sync Failed'),
    ], string='Tally Sync Status', default='not_synced', readonly=True)
    tally_sync_message = fields.Char(string='Sync Message', readonly=True)
    tally_sync_enabled = fields.Boolean(
        string='Sync to Tally',
        default=True,
        help='Push this journal entry to Tally as a voucher',
    )

    def _get_tally_voucher_type(self):
        """Map Odoo journal type to Tally voucher type."""
        self.ensure_one()
        journal_type = self.journal_id.type if self.journal_id else 'general'
        return JOURNAL_TO_TALLY_VOUCHER.get(journal_type, 'Journal')

    def _prepare_tally_voucher_data(self):
        """Build voucher data dict for Tally XML generation."""
        self.ensure_one()
        entries = []
        for line in self.line_ids:
            if not line.account_id:
                continue
            ledger_name = line.partner_id.name if line.partner_id else line.account_id.name
            debit = line.debit or 0.0
            credit = line.credit or 0.0
            if debit > 0:
                entries.append({
                    'ledger': ledger_name,
                    'amount': debit,
                    'is_debit': True,
                })
            elif credit > 0:
                entries.append({
                    'ledger': ledger_name,
                    'amount': credit,
                    'is_debit': False,
                })
        return {
            'remote_id': 'ODOO-%s-%s' % (self._name, self.id),
            'voucher_type': self._get_tally_voucher_type(),
            'date': self.date.strftime('%Y%m%d') if self.date else '',
            'narration': (self.narration or self.name or '').replace('\n', ' ')[:500],
            'voucher_number': self.name or '',
            'ledger_entries': entries,
        }

    def action_sync_to_tally(self):
        """Push selected journal entries to Tally."""
        # Only allow posted entries
        to_sync = self.filtered(lambda m: m.state == 'posted' and m.tally_sync_enabled)
        if not to_sync:
            raise UserError(_('Only posted journal entries can be synced to Tally.'))

        config = self.env['tally.config'].get_default_config()
        if not config:
            raise UserError(_('No active Tally configuration found.'))

        connector = self.env['tally.connector']
        log = self.env['tally.sync.log'].create({
            'config_id': config.id,
            'sync_type': 'journal_to_tally',
            'state': 'running',
            'records_total': len(to_sync),
        })

        success_count = 0
        failed_count = 0

        for move in to_sync:
            try:
                data = move._prepare_tally_voucher_data()
                if not data['ledger_entries']:
                    raise Exception('No valid ledger entries found for this journal entry')
                xml = connector._build_voucher_xml(config.company_name, data)
                result = connector._post_to_tally(config, xml)

                if result.get('success'):
                    move.write({
                        'tally_synced': True,
                        'tally_last_synced': fields.Datetime.now(),
                        'tally_voucher_id': data['remote_id'],
                        'tally_sync_status': 'synced',
                        'tally_sync_message': 'Synced successfully',
                    })
                    self.env['tally.sync.log.line'].create({
                        'log_id': log.id,
                        'record_model': 'account.move',
                        'record_id': move.id,
                        'record_name': move.name,
                        'state': 'success',
                        'message': 'Voucher created in Tally',
                        'tally_response': result.get('raw', ''),
                    })
                    success_count += 1
                else:
                    raise Exception(result.get('error', 'Tally error'))

            except Exception as e:
                _logger.error('Failed to sync journal %s to Tally: %s', move.name, str(e))
                move.write({
                    'tally_sync_status': 'failed',
                    'tally_sync_message': str(e)[:200],
                })
                self.env['tally.sync.log.line'].create({
                    'log_id': log.id,
                    'record_model': 'account.move',
                    'record_id': move.id,
                    'record_name': move.name,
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
            'type': 'ir.acnpm install -g @openai/codextions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Journal Sync to Tally'),
                'message': _('%s entries synced, %s failed') % (success_count, failed_count),
                'type': 'success' if failed_count == 0 else 'warning',
            }
        }

    @api.model
    def sync_pending_journals_to_tally(self):
        """Cron: sync all posted, not-yet-synced journals."""
        pending = self.search([
            ('state', '=', 'posted'),
            ('tally_synced', '=', False),
            ('tally_sync_enabled', '=', True),
        ])
        if pending:
            pending.action_sync_to_tally()
