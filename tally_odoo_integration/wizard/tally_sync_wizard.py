# -*- coding: utf-8 -*-
import logging
from odoo import models, fields, api, _
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


class TallySyncWizard(models.TransientModel):
    """
    Master sync wizard for all Tally operations.
    Provides a single UI to trigger any push/pull sync.
    """
    _name = 'tally.sync.wizard'
    _description = 'Tally Sync Wizard'

    config_id = fields.Many2one(
        'tally.config', string='Tally Configuration',
        required=True,
        default=lambda self: self.env['tally.config'].get_default_config(),
    )
    operation = fields.Selection([
        ('push_vendors', 'Push Vendors to Tally'),
        ('push_customers', 'Push Customers to Tally'),
        ('push_all_partners', 'Push All Vendors & Customers'),
        ('push_journals', 'Push Journal Entries to Tally'),
        ('push_po', 'Push Purchase Orders to Tally'),
        ('push_so', 'Push Sale Orders to Tally'),
        ('push_all', 'Full Push (All Records)'),
        ('fetch_trial_balance', 'Fetch Trial Balance from Tally'),
        ('fetch_balance_sheet', 'Fetch Balance Sheet from Tally'),
        ('fetch_ledger', 'Fetch Ledger Statement from Tally'),
    ], string='Operation', required=True, default='push_all_partners')

    # Date filters for push operations
    date_from = fields.Date(string='From Date')
    date_to = fields.Date(string='To Date', default=fields.Date.today)

    # For ledger fetch
    ledger_name = fields.Char(string='Ledger Name (Tally)', help='Exact ledger name in Tally')

    # Push filters
    only_unsynced = fields.Boolean(
        string='Only Unsynced Records',
        default=True,
        help='When checked, only records not yet synced to Tally will be pushed',
    )
    include_draft = fields.Boolean(
        string='Include Draft Orders',
        default=False,
    )

    # Summary (computed after execution)
    result_summary = fields.Text(string='Result', readonly=True)
    state = fields.Selection([
        ('draft', 'Ready'),
        ('done', 'Completed'),
    ], default='draft')

    @api.onchange('operation')
    def _onchange_operation(self):
        """Auto-set date_from for reports."""
        import datetime
        if self.operation in ('fetch_trial_balance', 'fetch_ledger'):
            today = fields.Date.today()
            self.date_from = today.replace(month=4, day=1) if today.month >= 4 else \
                (today - datetime.timedelta(days=365)).replace(month=4, day=1)

    def action_execute(self):
        """Execute the selected sync operation."""
        self.ensure_one()
        config = self.config_id
        op = self.operation

        if op in ('push_vendors', 'push_customers', 'push_all_partners'):
            return self._push_partners(config, op)
        elif op == 'push_journals':
            return self._push_journals(config)
        elif op == 'push_po':
            return self._push_purchase_orders(config)
        elif op == 'push_so':
            return self._push_sale_orders(config)
        elif op == 'push_all':
            return self._push_all(config)
        elif op == 'fetch_trial_balance':
            return self._fetch_report(config, 'trial_balance')
        elif op == 'fetch_balance_sheet':
            return self._fetch_report(config, 'balance_sheet')
        elif op == 'fetch_ledger':
            return self._fetch_report(config, 'ledger')
        else:
            raise UserError(_('Unknown operation: %s') % op)

    def _push_partners(self, config, op):
        domain = [('tally_sync_enabled', '=', True)]
        if op == 'push_vendors':
            domain.append(('supplier_rank', '>', 0))
        elif op == 'push_customers':
            domain.append(('customer_rank', '>', 0))
        else:
            domain.append('|')
            domain.append(('supplier_rank', '>', 0))
            domain.append(('customer_rank', '>', 0))

        if self.only_unsynced:
            domain.append(('tally_sync_status', '!=', 'synced'))

        partners = self.env['res.partner'].search(domain)
        if not partners:
            raise UserError(_('No matching partners found to sync.'))
        return partners.action_sync_to_tally()

    def _push_journals(self, config):
        domain = [
            ('state', '=', 'posted'),
            ('tally_sync_enabled', '=', True),
        ]
        if self.only_unsynced:
            domain.append(('tally_synced', '=', False))
        if self.date_from:
            domain.append(('date', '>=', self.date_from))
        if self.date_to:
            domain.append(('date', '<=', self.date_to))

        moves = self.env['account.move'].search(domain)
        if not moves:
            raise UserError(_('No journal entries found matching filters.'))
        return moves.action_sync_to_tally()

    def _push_purchase_orders(self, config):
        states = ['purchase', 'done']
        if self.include_draft:
            states.append('draft')
        domain = [('state', 'in', states), ('tally_sync_enabled', '=', True)]
        if self.only_unsynced:
            domain.append(('tally_synced', '=', False))
        if self.date_from:
            domain.append(('date_order', '>=', self.date_from))
        if self.date_to:
            domain.append(('date_order', '<=', self.date_to))

        pos = self.env['purchase.order'].search(domain)
        if not pos:
            raise UserError(_('No purchase orders found matching filters.'))
        return pos.action_sync_to_tally()

    def _push_sale_orders(self, config):
        states = ['sale', 'done']
        if self.include_draft:
            states.append('draft')
        domain = [('state', 'in', states), ('tally_sync_enabled', '=', True)]
        if self.only_unsynced:
            domain.append(('tally_synced', '=', False))
        if self.date_from:
            domain.append(('date_order', '>=', self.date_from))
        if self.date_to:
            domain.append(('date_order', '<=', self.date_to))

        sos = self.env['sale.order'].search(domain)
        if not sos:
            raise UserError(_('No sale orders found matching filters.'))
        return sos.action_sync_to_tally()

    def _push_all(self, config):
        """Push all record types sequentially."""
        results = []

        # Partners
        try:
            partners = self.env['res.partner'].search([
                ('tally_sync_enabled', '=', True),
                '|', ('supplier_rank', '>', 0), ('customer_rank', '>', 0),
                ('tally_sync_status', '!=', 'synced') if self.only_unsynced else (1, '=', 1),
            ])
            if partners:
                partners.action_sync_to_tally()
                results.append('Partners: %s synced' % len(partners))
        except Exception as e:
            results.append('Partners: FAILED - %s' % str(e))

        # Journals
        try:
            domain = [('state', '=', 'posted'), ('tally_sync_enabled', '=', True)]
            if self.only_unsynced:
                domain.append(('tally_synced', '=', False))
            moves = self.env['account.move'].search(domain)
            if moves:
                moves.action_sync_to_tally()
                results.append('Journal Entries: %s synced' % len(moves))
        except Exception as e:
            results.append('Journal Entries: FAILED - %s' % str(e))

        # POs
        try:
            pos = self.env['purchase.order'].search([
                ('state', 'in', ['purchase', 'done']),
                ('tally_sync_enabled', '=', True),
                ('tally_synced', '=', False) if self.only_unsynced else (1, '=', 1),
            ])
            if pos:
                pos.action_sync_to_tally()
                results.append('Purchase Orders: %s synced' % len(pos))
        except Exception as e:
            results.append('Purchase Orders: FAILED - %s' % str(e))

        # SOs
        try:
            sos = self.env['sale.order'].search([
                ('state', 'in', ['sale', 'done']),
                ('tally_sync_enabled', '=', True),
                ('tally_synced', '=', False) if self.only_unsynced else (1, '=', 1),
            ])
            if sos:
                sos.action_sync_to_tally()
                results.append('Sale Orders: %s synced' % len(sos))
        except Exception as e:
            results.append('Sale Orders: FAILED - %s' % str(e))

        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Full Sync Complete'),
                'message': '\n'.join(results) or 'Nothing to sync',
                'type': 'success',
            }
        }

    def _fetch_report(self, config, report_type):
        if report_type == 'ledger' and not self.ledger_name:
            raise UserError(_('Please enter the Tally Ledger Name to fetch ledger statement.'))

        report = self.env['tally.report'].create_and_fetch(
            report_type=report_type,
            config_id=config.id,
            to_date=self.date_to,
            from_date=self.date_from,
            ledger_name=self.ledger_name,
        )
        return {
            'type': 'ir.actions.act_window',
            'name': _('Tally Report'),
            'res_model': 'tally.report',
            'res_id': report.id,
            'view_mode': 'form',
            'target': 'current',
        }
