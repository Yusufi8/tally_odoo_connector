# -*- coding: utf-8 -*-
import logging
from odoo import models, fields, api, _
from odoo.exceptions import ValidationError, UserError

_logger = logging.getLogger(__name__)


class TallyConfig(models.Model):
    """
    Tally Server Connection Configuration.
    Tally exposes an HTTP server (default port 9000) that accepts XML requests
    using the Tally XML API / TDL protocol.
    """
    _name = 'tally.config'
    _description = 'Tally Integration Configuration'
    _rec_name = 'name'

    name = fields.Char(
        string='Configuration Name',
        required=True,
        default='Tally Primary',
    )
    host = fields.Char(
        string='Tally Host / IP',
        required=True,
        default='localhost',
        help='IP address or hostname where Tally ERP is running (e.g. 192.168.1.10)',
    )
    port = fields.Integer(
        string='Tally Port',
        required=True,
        default=9000,
        help='Port on which Tally HTTP server listens (default: 9000)',
    )
    company_name = fields.Char(
        string='Tally Company Name',
        required=True,
        help='Exact company name as configured in Tally ERP',
    )
    tally_version = fields.Selection([
        ('tally_erp9', 'Tally ERP 9'),
        ('tally_prime', 'Tally Prime'),
    ], string='Tally Version', default='tally_prime', required=True)

    active = fields.Boolean(default=True)
    is_default = fields.Boolean(
        string='Default Configuration',
        help='Use this configuration as the default for all sync operations',
    )
    connection_status = fields.Selection([
        ('not_tested', 'Not Tested'),
        ('connected', 'Connected'),
        ('failed', 'Connection Failed'),
    ], string='Connection Status', default='not_tested', readonly=True)
    last_connected = fields.Datetime(string='Last Connected', readonly=True)

    # Sync Settings
    sync_vendors = fields.Boolean(string='Sync Vendors', default=True)
    sync_customers = fields.Boolean(string='Sync Customers', default=True)
    sync_journals = fields.Boolean(string='Sync Journal Entries', default=True)
    sync_purchase_orders = fields.Boolean(string='Sync Purchase Orders', default=True)
    sync_sale_orders = fields.Boolean(string='Sync Sale Orders', default=True)

    auto_sync = fields.Boolean(string='Enable Auto Sync', default=False)
    sync_interval = fields.Selection([
        ('hourly', 'Every Hour'),
        ('daily', 'Daily'),
        ('weekly', 'Weekly'),
    ], string='Sync Interval', default='daily')

    # Tally Ledger Group Mapping
    vendor_group = fields.Char(
        string='Vendor Ledger Group (Tally)',
        default='Sundry Creditors',
        help='Tally group under which vendors will be created',
    )
    customer_group = fields.Char(
        string='Customer Ledger Group (Tally)',
        default='Sundry Debtors',
        help='Tally group under which customers will be created',
    )
    bank_group = fields.Char(
        string='Bank Ledger npm install -g @openai/codexGroup (Tally)',
        default='Bank Accounts',
    )

    # Odoo Journal mapping
    purchase_journal_id = fields.Many2one(
        'account.journal', string='Purchase Journal',
        domain=[('type', '=', 'purchase')],
    )
    sales_journal_id = fields.Many2one(
        'account.journal', string='Sales Journal',
        domain=[('type', '=', 'sale')],
    )

    @api.constrains('port')
    def _check_port(self):
        for rec in self:
            if not (1 <= rec.port <= 65535):
                raise ValidationError(_('Port must be between 1 and 65535.'))

    @api.constrains('is_default')
    def _check_single_default(self):
        if self.is_default:
            others = self.search([('is_default', '=', True), ('id', '!=', self.id)])
            if others:
                others.write({'is_default': False})

    def action_test_connection(self):
        """Test connectivity to Tally HTTP server."""
        self.ensure_one()
        connector = self.env['tally.connector']
        result = connector.test_connection(self)
        if result.get('success'):
            self.write({
                'connection_status': 'connected',
                'last_connected': fields.Datetime.now(),
            })
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Connection Successful'),
                    'message': _('Successfully connected to Tally at %s:%s') % (self.host, self.port),
                    'type': 'success',
                }
            }
        else:
            self.write({'connection_status': 'failed'})
            raise UserError(_(
                'Connection to Tally failed!\n\n'
                'Host: %s\nPort: %s\n\nError: %s\n\n'
                'Please ensure:\n'
                '1. Tally is running on the specified host\n'
                '2. Tally XML server is enabled (Gateway of Tally → F12 → Advanced Configuration)\n'
                '3. The port matches Tally HTTP server port\n'
                '4. Firewall allows connection on port %s'
            ) % (self.host, self.port, result.get('error', 'Unknown error'), self.port))

    @api.model
    def get_default_config(self):
        """Return the default Tally configuration."""
        config = self.search([('is_default', '=', True), ('active', '=', True)], limit=1)
        if not config:
            config = self.search([('active', '=', True)], limit=1)
        return config

    def get_base_url(self):
        self.ensure_one()
        return 'http://%s:%s' % (self.host, self.port)
