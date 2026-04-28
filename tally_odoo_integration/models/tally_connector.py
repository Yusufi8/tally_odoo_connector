# -*- coding: utf-8 -*-
import logging
import requests
import xml.etree.ElementTree as ET
from xml.dom import minidom
from datetime import datetime
from odoo import models, fields, api, _
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

REQUEST_TIMEOUT = 30  # seconds


class TallyConnector(models.AbstractModel):
    """
    Core Tally XML API connector.
    Handles all HTTP communication with Tally ERP using Tally XML Gateway protocol.
    Tally listens on HTTP and responds to POST requests with XML body.
    """
    _name = 'tally.connector'
    _description = 'Tally XML API Connector'

    # -----------------------------------------------------------------------
    # XML Request Builders
    # -----------------------------------------------------------------------

    @api.model
    def _build_envelope(self, request_type, body_xml, company_name=None):
        """Wrap a TDL/XML body in the standard Tally XML envelope."""
        header = ''
        if company_name:
            header = '<HEADER><TALLYREQUEST>Export Data</TALLYREQUEST></HEADER>'
        return '''<ENVELOPE>
  <HEADER>
    <TALLYREQUEST>%s</TALLYREQUEST>
  </HEADER>
  <BODY>
    %s
  </BODY>
</ENVELOPE>''' % (request_type, body_xml)

    @api.model
    def _get_ledger_list_xml(self, company_name):
        """TDL request to fetch all ledgers from Tally."""
        return '''<ENVELOPE>
  <HEADER>
    <TALLYREQUEST>Export Data</TALLYREQUEST>
  </HEADER>
  <BODY>
    <EXPORTDATA>
      <REQUESTDESC>
        <STATICVARIABLES>
          <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
          <SVCURRENTCOMPANY>%s</SVCURRENTCOMPANY>
        </STATICVARIABLES>
        <REPORTNAME>List of Ledgers</REPORTNAME>
      </REQUESTDESC>
    </EXPORTDATA>
  </BODY>
</ENVELOPE>''' % company_name

    @api.model
    def _get_trial_balance_xml(self, company_name, from_date, to_date):
        """TDL request to fetch Trial Balance from Tally."""
        return '''<ENVELOPE>
  <HEADER>
    <TALLYREQUEST>Export Data</TALLYREQUEST>
  </HEADER>
  <BODY>
    <EXPORTDATA>
      <REQUESTDESC>
        <STATICVARIABLES>
          <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
          <SVCURRENTCOMPANY>%s</SVCURRENTCOMPANY>
          <SVFROMDATE>%s</SVFROMDATE>
          <SVTODATE>%s</SVTODATE>
        </STATICVARIABLES>
        <REPORTNAME>Trial Balance</REPORTNAME>
      </REQUESTDESC>
    </EXPORTDATA>
  </BODY>
</ENVELOPE>''' % (company_name, from_date, to_date)

    @api.model
    def _get_balance_sheet_xml(self, company_name, to_date):
        """TDL request to fetch Balance Sheet from Tally."""
        return '''<ENVELOPE>
  <HEADER>
    <TALLYREQUEST>Export Data</TALLYREQUEST>
  </HEADER>
  <BODY>
    <EXPORTDATA>
      <REQUESTDESC>
        <STATICVARIABLES>
          <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
          <SVCURRENTCOMPANY>%s</SVCURRENTCOMPANY>
          <SVTODATE>%s</SVTODATE>
        </STATICVARIABLES>
        <REPORTNAME>Balance Sheet</REPORTNAME>
      </REQUESTDESC>
    </EXPORTDATA>
  </BODY>
</ENVELOPE>''' % (company_name, to_date)

    @api.model
    def _get_ledger_vouchers_xml(self, company_name, ledger_name, from_date, to_date):
        """TDL request to fetch vouchers for a specific ledger (Ledger Statement)."""
        return '''<ENVELOPE>
  <HEADER>
    <TALLYREQUEST>Export Data</TALLYREQUEST>
  </HEADER>
  <BODY>
    <EXPORTDATA>
      <REQUESTDESC>
        <STATICVARIABLES>
          <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
          <SVCURRENTCOMPANY>%s</SVCURRENTCOMPANY>
          <SVFROMDATE>%s</SVFROMDATE>
          <SVTODATE>%s</SVTODATE>
          <LEDGERNAME>%s</LEDGERNAME>
        </STATICVARIABLES>
        <REPORTNAME>Ledger</REPORTNAME>
      </REQUESTDESC>
    </EXPORTDATA>
  </BODY>
</ENVELOPE>''' % (company_name, from_date, to_date, ledger_name)

    @api.model
    def _build_ledger_create_xml(self, company_name, partner_data):
        """
        XML to create/update a Ledger in Tally for a vendor or customer.
        partner_data: dict with name, group, address, phone, email, gstin, pan, opening_balance
        """
        opening_bal = partner_data.get('opening_balance', 0.0)
        bal_type = 'Dr' if opening_bal >= 0 else 'Cr'
        ledger_xml = '''<ENVELOPE>
  <HEADER>
    <TALLYREQUEST>Import Data</TALLYREQUEST>
  </HEADER>
  <BODY>
    <IMPORTDATA>
      <REQUESTDESC>
        <REPORTNAME>All Masters</REPORTNAME>
        <STATICVARIABLES>
          <SVCURRENTCOMPANY>%s</SVCURRENTCOMPANY>
        </STATICVARIABLES>
      </REQUESTDESC>
      <REQUESTDATA>
        <TALLYMESSAGE xmlns:UDF="TallyUDF">
          <LEDGER NAME="%s" ACTION="Create">
            <NAME>%s</NAME>
            <PARENT>%s</PARENT>
            <MAILINGNAME>%s</MAILINGNAME>
            <ADDRESS.LIST TYPE="String">
              <ADDRESS>%s</ADDRESS>
            </ADDRESS.LIST>
            <COUNTRYNAME>%s</COUNTRYNAME>
            <PINCODE>%s</PINCODE>
            <LEDPHONE>%s</LEDPHONE>
            <LEDEMAIL>%s</LEDEMAIL>
            <INCOMETAXNUMBER>%s</INCOMETAXNUMBER>
            <GSTREGISTRATIONTYPE>%s</GSTREGISTRATIONTYPE>
            <PARTYGSTIN>%s</PARTYGSTIN>
            <OPENINGBALANCE>%s %s</OPENINGBALANCE>
          </LEDGER>
        </TALLYMESSAGE>
      </REQUESTDATA>
    </IMPORTDATA>
  </BODY>
</ENVELOPE>''' % (
            company_name,
            partner_data['name'],
            partner_data['name'],
            partner_data.get('group', 'Sundry Creditors'),
            partner_data.get('name', ''),
            partner_data.get('street', ''),
            partner_data.get('country', 'India'),
            partner_data.get('zip', ''),
            partner_data.get('phone', ''),
            partner_data.get('email', ''),
            partner_data.get('pan', ''),
            partner_data.get('gst_type', 'Regular'),
            partner_data.get('vat', ''),
            abs(opening_bal),
            bal_type,
        )
        return ledger_xml

    @api.model
    def _build_voucher_xml(self, company_name, voucher_data):
        """
        XML to push a Journal Entry (voucher) to Tally.
        voucher_data: dict with voucher_type, date, narration, ledger_entries
        ledger_entries: list of {'ledger': name, 'amount': float, 'is_debit': bool}
        """
        entries_xml = ''
        for entry in voucher_data.get('ledger_entries', []):
            amount = abs(entry['amount'])
            if entry.get('is_debit'):
                entries_xml += '''<ALLLEDGERENTRIES.LIST>
              <LEDGERNAME>%s</LEDGERNAME>
              <ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE>
              <AMOUNT>-%s</AMOUNT>
            </ALLLEDGERENTRIES.LIST>''' % (entry['ledger'], amount)
            else:
                entries_xml += '''<ALLLEDGERENTRIES.LIST>
              <LEDGERNAME>%s</LEDGERNAME>
              <ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE>
              <AMOUNT>%s</AMOUNT>
            </ALLLEDGERENTRIES.LIST>''' % (entry['ledger'], amount)

        return '''<ENVELOPE>
  <HEADER>
    <TALLYREQUEST>Import Data</TALLYREQUEST>
  </HEADER>
  <BODY>
    <IMPORTDATA>
      <REQUESTDESC>
        <REPORTNAME>Vouchers</REPORTNAME>
        <STATICVARIABLES>
          <SVCURRENTCOMPANY>%s</SVCURRENTCOMPANY>
        </STATICVARIABLES>
      </REQUESTDESC>
      <REQUESTDATA>
        <TALLYMESSAGE xmlns:UDF="TallyUDF">
          <VOUCHER REMOTEID="%s" VCHTYPE="%s" ACTION="Create">
            <DATE>%s</DATE>
            <NARRATION>%s</NARRATION>
            <VOUCHERTYPENAME>%s</VOUCHERTYPENAME>
            <VOUCHERNUMBER>%s</VOUCHERNUMBER>
            %s
          </VOUCHER>
        </TALLYMESSAGE>
      </REQUESTDATA>
    </IMPORTDATA>
  </BODY>
</ENVELOPE>''' % (
            company_name,
            voucher_data.get('remote_id', ''),
            voucher_data.get('voucher_type', 'Journal'),
            voucher_data.get('date', ''),
            voucher_data.get('narration', ''),
            voucher_data.get('voucher_type', 'Journal'),
            voucher_data.get('voucher_number', ''),
            entries_xml,
        )

    @api.model
    def _build_purchase_order_xml(self, company_name, po_data):
        """XML to push a Purchase Order to Tally as a Purchase Order voucher."""
        items_xml = ''
        for line in po_data.get('lines', []):
            items_xml += '''<INVENTORYENTRIES.LIST>
              <STOCKITEMNAME>%s</STOCKITEMNAME>
              <ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE>
              <RATE>%s/Nos</RATE>
              <AMOUNT>-%s</AMOUNT>
              <ACTUALQTY>%s Nos</ACTUALQTY>
              <BILLEDQTY>%s Nos</BILLEDQTY>
            </INVENTORYENTRIES.LIST>''' % (
                line.get('product_name', ''),
                line.get('price_unit', 0),
                line.get('price_subtotal', 0),
                line.get('quantity', 0),
                line.get('quantity', 0),
            )
        return '''<ENVELOPE>
  <HEADER>
    <TALLYREQUEST>Import Data</TALLYREQUEST>
  </HEADER>
  <BODY>
    <IMPORTDATA>
      <REQUESTDESC>
        <REPORTNAME>Vouchers</REPORTNAME>
        <STATICVARIABLES>
          <SVCURRENTCOMPANY>%s</SVCURRENTCOMPANY>
        </STATICVARIABLES>
      </REQUESTDESC>
      <REQUESTDATA>
        <TALLYMESSAGE xmlns:UDF="TallyUDF">
          <VOUCHER REMOTEID="%s" VCHTYPE="Purchase Order" ACTION="Create">
            <DATE>%s</DATE>
            <NARRATION>PO: %s</NARRATION>
            <VOUCHERTYPENAME>Purchase Order</VOUCHERTYPENAME>
            <VOUCHERNUMBER>%s</VOUCHERNUMBER>
            <ALLLEDGERENTRIES.LIST>
              <LEDGERNAME>%s</LEDGERNAME>
              <ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE>
              <AMOUNT>-%s</AMOUNT>
            </ALLLEDGERENTRIES.LIST>
            %s
          </VOUCHER>
        </TALLYMESSAGE>
      </REQUESTDATA>
    </IMPORTDATA>
  </BODY>
</ENVELOPE>''' % (
            company_name,
            po_data.get('remote_id', ''),
            po_data.get('date', ''),
            po_data.get('name', ''),
            po_data.get('name', ''),
            po_data.get('partner_name', ''),
            po_data.get('amount_total', 0),
            items_xml,
        )

    @api.model
    def _build_sale_order_xml(self, company_name, so_data):
        """XML to push a Sale Order to Tally as a Sales Order voucher."""
        items_xml = ''
        for line in so_data.get('lines', []):
            items_xml += '''<INVENTORYENTRIES.LIST>
              <STOCKITEMNAME>%s</STOCKITEMNAME>
              <ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE>
              <RATE>%s/Nos</RATE>
              <AMOUNT>%s</AMOUNT>
              <ACTUALQTY>%s Nos</ACTUALQTY>
              <BILLEDQTY>%s Nos</BILLEDQTY>
            </INVENTORYENTRIES.LIST>''' % (
                line.get('product_name', ''),
                line.get('price_unit', 0),
                line.get('price_subtotal', 0),
                line.get('quantity', 0),
                line.get('quantity', 0),
            )
        return '''<ENVELOPE>
  <HEADER>
    <TALLYREQUEST>Import Data</TALLYREQUEST>
  </HEADER>
  <BODY>
    <IMPORTDATA>
      <REQUESTDESC>
        <REPORTNAME>Vouchers</REPORTNAME>
        <STATICVARIABLES>
          <SVCURRENTCOMPANY>%s</SVCURRENTCOMPANY>
        </STATICVARIABLES>
      </REQUESTDESC>
      <REQUESTDATA>
        <TALLYMESSAGE xmlns:UDF="TallyUDF">
          <VOUCHER REMOTEID="%s" VCHTYPE="Sales Order" ACTION="Create">
            <DATE>%s</DATE>
            <NARRATION>SO: %s</NARRATION>
            <VOUCHERTYPENAME>Sales Order</VOUCHERTYPENAME>
            <VOUCHERNUMBER>%s</VOUCHERNUMBER>
            <ALLLEDGERENTRIES.LIST>
              <LEDGERNAME>%s</LEDGERNAME>
              <ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE>
              <AMOUNT>%s</AMOUNT>
            </ALLLEDGERENTRIES.LIST>
            %s
          </VOUCHER>
        </TALLYMESSAGE>
      </REQUESTDATA>
    </IMPORTDATA>
  </BODY>
</ENVELOPE>''' % (
            company_name,
            so_data.get('remote_id', ''),
            so_data.get('date', ''),
            so_data.get('name', ''),
            so_data.get('name', ''),
            so_data.get('partner_name', ''),
            so_data.get('amount_total', 0),
            items_xml,
        )

    # -----------------------------------------------------------------------
    # HTTP Communication
    # -----------------------------------------------------------------------

    @api.model
    def _post_to_tally(self, config, xml_payload):
        """
        Send XML payload to Tally HTTP server via POST request.
        Returns parsed response dict or raises UserError.
        """
        url = config.get_base_url()
        headers = {'Content-Type': 'application/xml; charset=utf-8'}
        try:
            response = requests.post(
                url,
                data=xml_payload.encode('utf-8'),
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            )
            response.raise_for_status()
            return self._parse_tally_response(response.text)
        except requests.exceptions.ConnectionError:
            raise UserError(_(
                'Cannot connect to Tally at %s.\n'
                'Please check that Tally is running and XML server is enabled.'
            ) % url)
        except requests.exceptions.Timeout:
            raise UserError(_('Connection to Tally timed out after %s seconds.') % REQUEST_TIMEOUT)
        except requests.exceptions.HTTPError as e:
            raise UserError(_('Tally HTTP error: %s') % str(e))
        except Exception as e:
            raise UserError(_('Unexpected error communicating with Tally: %s') % str(e))

    @api.model
    def _parse_tally_response(self, xml_text):
        """Parse Tally XML response and return structured dict."""
        try:
            root = ET.fromstring(xml_text)
            result = {'raw': xml_text, 'success': True, 'data': {}}

            # Check for Tally error response
            lineerror = root.find('.//LINEERROR')
            if lineerror is not None and lineerror.text:
                result['success'] = False
                result['error'] = lineerror.text
                return result

            created = root.find('.//CREATED')
            altered = root.find('.//ALTERED')
            if created is not None:
                result['created'] = int(created.text or 0)
            if altered is not None:
                result['altered'] = int(altered.text or 0)

            result['root'] = root
            return result
        except ET.ParseError as e:
            _logger.warning('Failed to parse Tally XML response: %s', str(e))
            return {'success': True, 'raw': xml_text, 'data': {}}

    @api.model
    def test_connection(self, config):
        """Test connection to Tally by requesting company info."""
        xml = '''<ENVELOPE>
  <HEADER>
    <TALLYREQUEST>Export Data</TALLYREQUEST>
  </HEADER>
  <BODY>
    <EXPORTDATA>
      <REQUESTDESC>
        <REPORTNAME>List of Companies</REPORTNAME>
      </REQUESTDESC>
    </EXPORTDATA>
  </BODY>
</ENVELOPE>'''
        try:
            result = self._post_to_tally(config, xml)
            return {'success': True}
        except UserError as e:
            return {'success': False, 'error': str(e)}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    # -----------------------------------------------------------------------
    # Data Import from Tally
    # -----------------------------------------------------------------------

    @api.model
    def fetch_ledgers_from_tally(self, config):
        """Fetch all ledgers from Tally and return as list of dicts."""
        xml = self._get_ledger_list_xml(config.company_name)
        result = self._post_to_tally(config, xml)
        ledgers = []
        if result.get('root') is not None:
            for ledger in result['root'].findall('.//LEDGER'):
                name = ledger.get('NAME') or (ledger.find('NAME') and ledger.find('NAME').text) or ''
                parent = ''
                parent_el = ledger.find('PARENT')
                if parent_el is not None:
                    parent = parent_el.text or ''
                ledgers.append({'name': name, 'parent': parent})
        return ledgers

    @api.model
    def fetch_trial_balance_from_tally(self, config, from_date, to_date):
        """Fetch Trial Balance from Tally."""
        xml = self._get_trial_balance_xml(
            config.company_name,
            from_date.strftime('%Y%m%d') if hasattr(from_date, 'strftime') else from_date,
            to_date.strftime('%Y%m%d') if hasattr(to_date, 'strftime') else to_date,
        )
        return self._post_to_tally(config, xml)

    @api.model
    def fetch_balance_sheet_from_tally(self, config, to_date):
        """Fetch Balance Sheet from Tally."""
        xml = self._get_balance_sheet_xml(
            config.company_name,
            to_date.strftime('%Y%m%d') if hasattr(to_date, 'strftime') else to_date,
        )
        return self._post_to_tally(config, xml)

    @api.model
    def fetch_ledger_statement_from_tally(self, config, ledger_name, from_date, to_date):
        """Fetch Ledger Statement (vouchers) from Tally for a specific ledger."""
        xml = self._get_ledger_vouchers_xml(
            config.company_name,
            ledger_name,
            from_date.strftime('%Y%m%d') if hasattr(from_date, 'strftime') else from_date,
            to_date.strftime('%Y%m%d') if hasattr(to_date, 'strftime') else to_date,
        )
        return self._post_to_tally(config, xml)
