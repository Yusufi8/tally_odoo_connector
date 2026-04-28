# -*- coding: utf-8 -*-
import json
import logging
import xml.etree.ElementTree as ET
from odoo import http, fields
from odoo.http import request, Response

_logger = logging.getLogger(__name__)


class TallyController(http.Controller):
    """
    REST/Webhook endpoints for Tally integration.

    These routes allow Tally (or a middleware) to push data INTO Odoo,
    and provide JSON APIs for querying Odoo data for Tally consumption.

    Base path: /tally/api/v1/
    """

    # ------------------------------------------------------------------
    # Health check
    # ------------------------------------------------------------------

    @http.route('/tally/api/v1/ping', type='http', auth='none', methods=['GET'], csrf=False)
    def ping(self, **kwargs):
        """Simple health check endpoint."""
        return Response(
            json.dumps({'status': 'ok', 'service': 'Tally-Odoo Integration'}),
            content_type='application/json',
            status=200,
        )

    # ------------------------------------------------------------------
    # Partner / Vendor / Customer APIs
    # ------------------------------------------------------------------

    @http.route('/tally/api/v1/partners', type='http', auth='user', methods=['GET'], csrf=False)
    def get_partners(self, partner_type='all', limit=100, offset=0, **kwargs):
        """
        GET /tally/api/v1/partners?partner_type=vendor|customer|all
        Returns vendors/customers formatted for Tally ledger consumption.
        """
        try:
            domain = [('tally_sync_enabled', '=', True)]
            if partner_type == 'vendor':
                domain.append(('supplier_rank', '>', 0))
            elif partner_type == 'customer':
                domain.append(('customer_rank', '>', 0))
            else:
                domain += ['|', ('supplier_rank', '>', 0), ('customer_rank', '>', 0)]

            partners = request.env['res.partner'].search(
                domain, limit=int(limit), offset=int(offset)
            )
            config = request.env['tally.config'].get_default_config()

            data = []
            for p in partners:
                data.append({
                    'id': p.id,
                    'name': p.tally_ledger_name or p.name,
                    'tally_group': p._get_tally_ledger_group(config) if config else '',
                    'street': p.street or '',
                    'city': p.city or '',
                    'state': p.state_id.name if p.state_id else '',
                    'zip': p.zip or '',
                    'country': p.country_id.name if p.country_id else 'India',
                    'phone': p.phone or p.mobile or '',
                    'email': p.email or '',
                    'vat': p.vat or '',
                    'is_vendor': p.supplier_rank > 0,
                    'is_customer': p.customer_rank > 0,
                    'tally_sync_status': p.tally_sync_status,
                    'tally_last_synced': p.tally_last_synced.isoformat() if p.tally_last_synced else None,
                })
            return Response(
                json.dumps({'count': len(data), 'results': data}),
                content_type='application/json',
            )
        except Exception as e:
            _logger.error('Error in /tally/api/v1/partners: %s', str(e))
            return Response(
                json.dumps({'error': str(e)}),
                content_type='application/json',
                status=500,
            )

    # ------------------------------------------------------------------
    # Journal Entry APIs
    # ------------------------------------------------------------------

    @http.route('/tally/api/v1/journals', type='http', auth='user', methods=['GET'], csrf=False)
    def get_journals(self, date_from=None, date_to=None, only_unsynced='true',
                     limit=200, offset=0, **kwargs):
        """
        GET /tally/api/v1/journals
        Returns posted journal entries ready for Tally voucher import.
        """
        try:
            domain = [('state', '=', 'posted'), ('tally_sync_enabled', '=', True)]
            if only_unsynced == 'true':
                domain.append(('tally_synced', '=', False))
            if date_from:
                domain.append(('date', '>=', date_from))
            if date_to:
                domain.append(('date', '<=', date_to))

            moves = request.env['account.move'].search(
                domain, limit=int(limit), offset=int(offset), order='date asc'
            )
            data = []
            for move in moves:
                lines = []
                for line in move.line_ids:
                    lines.append({
                        'account': line.account_id.name if line.account_id else '',
                        'partner': line.partner_id.name if line.partner_id else '',
                        'debit': line.debit,
                        'credit': line.credit,
                        'name': line.name or '',
                    })
                data.append({
                    'id': move.id,
                    'name': move.name,
                    'date': move.date.isoformat() if move.date else '',
                    'journal_type': move.journal_id.type if move.journal_id else '',
                    'narration': move.narration or '',
                    'amount_total': move.amount_total,
                    'currency': move.currency_id.name if move.currency_id else 'INR',
                    'tally_voucher_type': move._get_tally_voucher_type(),
                    'lines': lines,
                    'tally_synced': move.tally_synced,
                })
            return Response(
                json.dumps({'count': len(data), 'results': data}),
                content_type='application/json',
            )
        except Exception as e:
            _logger.error('Error in /tally/api/v1/journals: %s', str(e))
            return Response(json.dumps({'error': str(e)}), content_type='application/json', status=500)

    # ------------------------------------------------------------------
    # Purchase Order APIs
    # ------------------------------------------------------------------

    @http.route('/tally/api/v1/purchase_orders', type='http', auth='user', methods=['GET'], csrf=False)
    def get_purchase_orders(self, date_from=None, date_to=None, only_unsynced='true',
                            limit=100, offset=0, **kwargs):
        """
        GET /tally/api/v1/purchase_orders
        Returns confirmed purchase orders for Tally consumption.
        """
        try:
            domain = [('state', 'in', ['purchase', 'done']), ('tally_sync_enabled', '=', True)]
            if only_unsynced == 'true':
                domain.append(('tally_synced', '=', False))
            if date_from:
                domain.append(('date_order', '>=', date_from))
            if date_to:
                domain.append(('date_order', '<=', date_to))

            pos = request.env['purchase.order'].search(
                domain, limit=int(limit), offset=int(offset), order='date_order asc'
            )
            data = []
            for po in pos:
                lines = []
                for line in po.order_line:
                    lines.append({
                        'product': line.product_id.name if line.product_id else line.name,
                        'description': line.name,
                        'qty': line.product_qty,
                        'uom': line.product_uom.name if line.product_uom else 'Nos',
                        'price_unit': line.price_unit,
                        'taxes': [t.name for t in line.taxes_id],
                        'price_subtotal': line.price_subtotal,
                        'price_total': line.price_total,
                    })
                data.append({
                    'id': po.id,
                    'name': po.name,
                    'date': po.date_order.isoformat() if po.date_order else '',
                    'vendor': po.partner_id.name if po.partner_id else '',
                    'vendor_ref': po.partner_ref or '',
                    'amount_untaxed': po.amount_untaxed,
                    'amount_tax': po.amount_tax,
                    'amount_total': po.amount_total,
                    'currency': po.currency_id.name if po.currency_id else 'INR',
                    'state': po.state,
                    'lines': lines,
                    'tally_synced': po.tally_synced,
                })
            return Response(json.dumps({'count': len(data), 'results': data}), content_type='application/json')
        except Exception as e:
            _logger.error('Error in /tally/api/v1/purchase_orders: %s', str(e))
            return Response(json.dumps({'error': str(e)}), content_type='application/json', status=500)

    # ------------------------------------------------------------------
    # Sale Order APIs
    # ------------------------------------------------------------------

    @http.route('/tally/api/v1/sale_orders', type='http', auth='user', methods=['GET'], csrf=False)
    def get_sale_orders(self, date_from=None, date_to=None, only_unsynced='true',
                        limit=100, offset=0, **kwargs):
        """
        GET /tally/api/v1/sale_orders
        Returns confirmed sale orders for Tally consumption.
        """
        try:
            domain = [('state', 'in', ['sale', 'done']), ('tally_sync_enabled', '=', True)]
            if only_unsynced == 'true':
                domain.append(('tally_synced', '=', False))
            if date_from:
                domain.append(('date_order', '>=', date_from))
            if date_to:
                domain.append(('date_order', '<=', date_to))

            sos = request.env['sale.order'].search(
                domain, limit=int(limit), offset=int(offset), order='date_order asc'
            )
            data = []
            for so in sos:
                lines = []
                for line in so.order_line:
                    lines.append({
                        'product': line.product_id.name if line.product_id else line.name,
                        'description': line.name,
                        'qty': line.product_uom_qty,
                        'uom': line.product_uom.name if line.product_uom else 'Nos',
                        'price_unit': line.price_unit,
                        'taxes': [t.name for t in line.tax_id],
                        'price_subtotal': line.price_subtotal,
                        'price_total': line.price_total,
                    })
                data.append({
                    'id': so.id,
                    'name': so.name,
                    'date': so.date_order.isoformat() if so.date_order else '',
                    'customer': so.partner_id.name if so.partner_id else '',
                    'customer_ref': so.client_order_ref or '',
                    'amount_untaxed': so.amount_untaxed,
                    'amount_tax': so.amount_tax,
                    'amount_total': so.amount_total,
                    'currency': so.currency_id.name if so.currency_id else 'INR',
                    'state': so.state,
                    'lines': lines,
                    'tally_synced': so.tally_synced,
                })
            return Response(json.dumps({'count': len(data), 'results': data}), content_type='application/json')
        except Exception as e:
            _logger.error('Error in /tally/api/v1/sale_orders: %s', str(e))
            return Response(json.dumps({'error': str(e)}), content_type='application/json', status=500)

    # ------------------------------------------------------------------
    # Inbound Webhook — Tally pushes data to Odoo
    # ------------------------------------------------------------------

    @http.route('/tally/api/v1/webhook/sync_ack', type='http', auth='user',
                methods=['POST'], csrf=False)
    def sync_ack(self, **kwargs):
        """
        POST /tally/api/v1/webhook/sync_ack
        Tally acknowledges successful receipt of records by posting back their IDs.
        Marks those records as synced in Odoo.

        Expected JSON body:
        {
            "type": "journal" | "purchase_order" | "sale_order" | "partner",
            "synced_ids": [1, 2, 3]
        }
        """
        try:
            body = json.loads(request.httprequest.data.decode('utf-8'))
            record_type = body.get('type')
            synced_ids = body.get('synced_ids', [])

            if not synced_ids:
                return Response(json.dumps({'status': 'ok', 'updated': 0}), content_type='application/json')

            updated = 0
            now = fields.Datetime.now()

            if record_type == 'journal':
                moves = request.env['account.move'].browse(synced_ids).filtered(lambda m: m.exists())
                moves.write({'tally_synced': True, 'tally_last_synced': now, 'tally_sync_status': 'synced'})
                updated = len(moves)
            elif record_type == 'purchase_order':
                pos = request.env['purchase.order'].browse(synced_ids).filtered(lambda o: o.exists())
                pos.write({'tally_synced': True, 'tally_last_synced': now, 'tally_sync_status': 'synced'})
                updated = len(pos)
            elif record_type == 'sale_order':
                sos = request.env['sale.order'].browse(synced_ids).filtered(lambda o: o.exists())
                sos.write({'tally_synced': True, 'tally_last_synced': now, 'tally_sync_status': 'synced'})
                updated = len(sos)
            elif record_type == 'partner':
                partners = request.env['res.partner'].browse(synced_ids).filtered(lambda p: p.exists())
                partners.write({'tally_sync_status': 'synced', 'tally_last_synced': now})
                updated = len(partners)
            else:
                return Response(
                    json.dumps({'error': 'Unknown type: %s' % record_type}),
                    content_type='application/json', status=400,
                )

            return Response(
                json.dumps({'status': 'ok', 'updated': updated}),
                content_type='application/json',
            )
        except Exception as e:
            _logger.error('Error in /tally/api/v1/webhook/sync_ack: %s', str(e))
            return Response(json.dumps({'error': str(e)}), content_type='application/json', status=500)

    @http.route('/tally/api/v1/webhook/tally_xml', type='http', auth='user',
                methods=['POST'], csrf=False)
    def receive_tally_xml(self, **kwargs):
        """
        POST /tally/api/v1/webhook/tally_xml
        Receive raw Tally XML export (e.g. Balance Sheet, Trial Balance)
        and store it as a tally.report record.

        Query params: ?report_type=balance_sheet|trial_balance|ledger&to_date=YYYY-MM-DD
        """
        try:
            report_type = request.httprequest.args.get('report_type', 'balance_sheet')
            to_date = request.httprequest.args.get('to_date', fields.Date.today().isoformat())
            from_date = request.httprequest.args.get('from_date')
            ledger_name = request.httprequest.args.get('ledger_name')

            raw_xml = request.httprequest.data.decode('utf-8')
            config = request.env['tally.config'].get_default_config()

            if not config:
                return Response(
                    json.dumps({'error': 'No Tally configuration found'}),
                    content_type='application/json', status=400,
                )

            report = request.env['tally.report'].create({
                'config_id': config.id,
                'report_type': report_type,
                'to_date': to_date,
                'from_date': from_date,
                'ledger_name': ledger_name,
                'raw_xml': raw_xml,
                'state': 'fetched',
                'fetch_date': fields.Datetime.now(),
            })
            report._parse_and_create_lines({'raw': raw_xml, 'success': True})

            return Response(
                json.dumps({'status': 'ok', 'report_id': report.id}),
                content_type='application/json',
            )
        except Exception as e:
            _logger.error('Error in /tally/api/v1/webhook/tally_xml: %s', str(e))
            return Response(json.dumps({'error': str(e)}), content_type='application/json', status=500)
