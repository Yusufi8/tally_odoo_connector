# -*- coding: utf-8 -*-
import logging
from odoo import models, fields, api, _

_logger = logging.getLogger(__name__)


class TallySyncLog(models.Model):
    """Log of all Tally synchronization operations."""
    _name = 'tally.sync.log'
    _description = 'Tally Sync Log'
    _order = 'create_date desc'
    _rec_name = 'display_name'

    config_id = fields.Many2one('tally.config', string='Configuration', ondelete='set null')
    sync_type = fields.Selection([
        ('partner_to_tally', 'Vendor/Customer → Tally'),
        ('journal_to_tally', 'Journal Entry → Tally'),
        ('po_to_tally', 'Purchase Order → Tally'),
        ('so_to_tally', 'Sale Order → Tally'),
        ('trial_balance_import', 'Trial Balance ← Tally'),
        ('balance_sheet_import', 'Balance Sheet ← Tally'),
        ('ledger_import', 'Ledger Statement ← Tally'),
        ('full_sync', 'Full Sync'),
    ], string='Sync Type', required=True)
    state = fields.Selection([
        ('pending', 'Pending'),
        ('running', 'Running'),
        ('success', 'Success'),
        ('partial', 'Partial Success'),
        ('failed', 'Failed'),
    ], string='Status', default='pending')

    started_at = fields.Datetime(string='Started At', default=fields.Datetime.now)
    finished_at = fields.Datetime(string='Finished At')
    duration = fields.Float(string='Duration (s)', digits=(16, 2), compute='_compute_duration', store=True)

    records_total = fields.Integer(string='Total Records')
    records_success = fields.Integer(string='Synced Successfully')
    records_failed = fields.Integer(string='Failed')

    error_message = fields.Text(string='Error Details')
    notes = fields.Text(string='Notes')
    display_name = fields.Char(compute='_compute_display_name', store=True)

    line_ids = fields.One2many('tally.sync.log.line', 'log_id', string='Detail Lines')

    @api.depends('started_at', 'finished_at')
    def _compute_duration(self):
        for rec in self:
            if rec.started_at and rec.finished_at:
                delta = rec.finished_at - rec.started_at
                rec.duration = delta.total_seconds()
            else:
                rec.duration = 0.0

    @api.depends('sync_type', 'create_date', 'state')
    def _compute_display_name(self):
        type_labels = dict(self._fields['sync_type'].selection)
        for rec in self:
            rec.display_name = '%s - %s' % (
                type_labels.get(rec.sync_type, rec.sync_type),
                rec.create_date.strftime('%Y-%m-%d %H:%M') if rec.create_date else '',
            )

    def action_view_lines(self):
        return {
            'type': 'ir.actions.act_window',
            'name': _('Sync Details'),
            'res_model': 'tally.sync.log.line',
            'view_mode': 'list,form',
            'domain': [('log_id', '=', self.id)],
            'context': {'default_log_id': self.id},
        }


class TallySyncLogLine(models.Model):
    """Individual record sync result within a sync log."""
    _name = 'tally.sync.log.line'
    _description = 'Tally Sync Log Line'
    _order = 'create_date desc'

    log_id = fields.Many2one('tally.sync.log', string='Sync Log', ondelete='cascade', required=True)
    record_model = fields.Char(string='Model')
    record_id = fields.Integer(string='Record ID')
    record_name = fields.Char(string='Record Name')
    state = fields.Selection([
        ('success', 'Success'),
        ('failed', 'Failed'),
        ('skipped', 'Skipped'),
    ], string='Status')
    message = fields.Text(string='Message')
    tally_response = fields.Text(string='Tally Response (Raw XML)')
