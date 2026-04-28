# -*- coding: utf-8 -*-
import logging
import xml.etree.ElementTree as ET
from odoo import models, fields, api, _
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


class TallyReport(models.Model):
    """
    Stores imported financial reports fetched from Tally.
    Supports: Balance Sheet, Trial Balance, Ledger Statement.
    """
    _name = 'tally.report'
    _description = 'Tally Imported Report'
    _order = 'fetch_date desc'
    _rec_name = 'display_name'

    config_id = fields.Many2one('tally.config', string='Tally Config', required=True)
    report_type = fields.Selection([
        ('balance_sheet', 'Balance Sheet'),
        ('trial_balance', 'Trial Balance'),
        ('ledger', 'Ledger Statement'),
        ('journal', 'Journal Report'),
    ], string='Report Type', required=True)

    from_date = fields.Date(string='From Date')
    to_date = fields.Date(string='To Date', required=True)
    ledger_name = fields.Char(string='Ledger Name', help='For ledger statement: which ledger')
    fetch_date = fields.Datetime(string='Fetched At', default=fields.Datetime.now)

    raw_xml = fields.Text(string='Raw XML Response', readonly=True)
    state = fields.Selection([
        ('draft', 'Draft'),
        ('fetched', 'Fetched'),
        ('error', 'Error'),
    ], string='Status', default='draft')
    error_message = fields.Text(string='Error')

    line_ids = fields.One2many('tally.report.line', 'report_id', string='Report Lines')
    display_name = fields.Char(compute='_compute_display_name', store=True)

    total_debit = fields.Float(string='Total Debit', compute='_compute_totals', store=True)
    total_credit = fields.Float(string='Total Credit', compute='_compute_totals', store=True)

    @api.depends('report_type', 'to_date', 'ledger_name')
    def _compute_display_name(self):
        types = dict(self._fields['report_type'].selection)
        for rec in self:
            rec.display_name = '%s - %s%s' % (
                types.get(rec.report_type, ''),
                rec.to_date or '',
                ' (%s)' % rec.ledger_name if rec.ledger_name else '',
            )

    @api.depends('line_ids.debit', 'line_ids.credit')
    def _compute_totals(self):
        for rec in self:
            rec.total_debit = sum(rec.line_ids.mapped('debit'))
            rec.total_credit = sum(rec.line_ids.mapped('credit'))

    def action_fetch_from_tally(self):
        """Fetch data from Tally and parse into report lines."""
        self.ensure_one()
        connector = self.env['tally.connector']
        config = self.config_id

        try:
            if self.report_type == 'trial_balance':
                if not self.from_date:
                    raise UserError(_('From Date is required for Trial Balance.'))
                result = connector.fetch_trial_balance_from_tally(config, self.from_date, self.to_date)
            elif self.report_type == 'balance_sheet':
                result = connector.fetch_balance_sheet_from_tally(config, self.to_date)
            elif self.report_type == 'ledger':
                if not self.ledger_name:
                    raise UserError(_('Ledger Name is required for Ledger Statement.'))
                if not self.from_date:
                    raise UserError(_('From Date is required for Ledger Statement.'))
                result = connector.fetch_ledger_statement_from_tally(
                    config, self.ledger_name, self.from_date, self.to_date)
            else:
                raise UserError(_('Unsupported report type: %s') % self.report_type)

            self.write({
                'raw_xml': result.get('raw', ''),
                'state': 'fetched',
                'fetch_date': fields.Datetime.now(),
            })
            # Delete old lines
            self.line_ids.unlink()
            # Parse and create lines
            self._parse_and_create_lines(result)

        except UserError:
            raise
        except Exception as e:
            self.write({'state': 'error', 'error_message': str(e)})
            raise UserError(_('Failed to fetch report from Tally: %s') % str(e))

    def _parse_and_create_lines(self, result):
        """Parse Tally XML response and create report lines."""
        self.ensure_one()
        raw_xml = result.get('raw', '')
        if not raw_xml:
            return
        try:
            root = ET.fromstring(raw_xml)
        except ET.ParseError:
            _logger.warning('Could not parse Tally response XML for report %s', self.id)
            return

        lines_to_create = []

        if self.report_type in ('trial_balance', 'balance_sheet'):
            # Parse GROUP or LEDGER elements for trial balance / balance sheet
            for elem in root.iter():
                name_el = elem.find('NAME')
                closing_el = elem.find('CLOSINGBALANCE')
                if name_el is None or closing_el is None:
                    continue
                name = name_el.text or ''
                closing_text = (closing_el.text or '').strip()
                amount = 0.0
                is_dr = True
                if closing_text:
                    parts = closing_text.split()
                    try:
                        amount = float(parts[0])
                    except (ValueError, IndexError):
                        pass
                    if len(parts) > 1 and parts[-1].lower() == 'cr':
                        is_dr = False
                lines_to_create.append({
                    'report_id': self.id,
                    'name': name,
                    'account_group': elem.tag,
                    'debit': amount if is_dr else 0.0,
                    'credit': 0.0 if is_dr else amount,
                    'balance': amount if is_dr else -amount,
                })

        elif self.report_type == 'ledger':
            # Parse VOUCHER elements for ledger statement
            for voucher in root.iter('VOUCHER'):
                date_el = voucher.find('DATE')
                narration_el = voucher.find('NARRATION')
                vch_type_el = voucher.find('VOUCHERTYPENAME')
                vch_no_el = voucher.find('VOUCHERNUMBER')
                amount = 0.0
                is_dr = True
                for entry in voucher.findall('.//ALLLEDGERENTRIES.LIST'):
                    ledger_el = entry.find('LEDGERNAME')
                    amt_el = entry.find('AMOUNT')
                    if ledger_el is not None and ledger_el.text == self.ledger_name:
                        amt_text = (amt_el.text or '0').strip() if amt_el is not None else '0'
                        try:
                            amount = float(amt_text)
                        except ValueError:
                            pass
                        is_dr = amount < 0

                lines_to_create.append({
                    'report_id': self.id,
                    'name': (narration_el.text if narration_el is not None else '') or '',
                    'date': date_el.text if date_el is not None else '',
                    'voucher_type': vch_type_el.text if vch_type_el is not None else '',
                    'voucher_number': vch_no_el.text if vch_no_el is not None else '',
                    'debit': abs(amount) if is_dr else 0.0,
                    'credit': 0.0 if is_dr else abs(amount),
                    'balance': amount,
                })

        if lines_to_create:
            self.env['tally.report.line'].create(lines_to_create)

    @api.model
    def create_and_fetch(self, report_type, config_id, to_date, from_date=None, ledger_name=None):
        """Helper to create a report record and immediately fetch data."""
        report = self.create({
            'config_id': config_id,
            'report_type': report_type,
            'to_date': to_date,
            'from_date': from_date,
            'ledger_name': ledger_name,
        })
        report.action_fetch_from_tally()
        return report


class TallyReportLine(models.Model):
    """Individual line in a Tally imported report."""
    _name = 'tally.report.line'
    _description = 'Tally Report Line'
    _order = 'sequence, name'

    report_id = fields.Many2one('tally.report', string='Report', ondelete='cascade', required=True)
    sequence = fields.Integer(default=10)
    name = fields.Char(string='Account / Ledger Name')
    account_group = fields.Char(string='Group')
    date = fields.Char(string='Date')
    voucher_type = fields.Char(string='Voucher Type')
    voucher_number = fields.Char(string='Voucher No.')
    debit = fields.Float(string='Debit', digits=(16, 2))
    credit = fields.Float(string='Credit', digits=(16, 2))
    balance = fields.Float(string='Balance', digits=(16, 2))
    notes = fields.Char(string='Notes')
