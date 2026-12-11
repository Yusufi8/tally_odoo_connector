"""Tally's XML: the requests Odoo sends to TallyPrime's XML server (port 9000) and the reading of its
replies. Plain Python, no Odoo: the tests and the Tally Link helper's fake Tally use it as it is.

What the first connector got wrong is handled here once (plan UMFVaHi1VDAomkvberUkFs, problems 1, 6-10):
every value is escaped, replies are cleaned of the control characters Tally writes (&#4; before
"Primary"), names are read from the tag's NAME attribute as well as from inner tags, only changed
vouchers are asked for, and a reply only counts when Tally says it worked.
"""
import re
from datetime import date, datetime, timedelta
from xml.sax.saxutils import escape as _sax_escape

from lxml import etree

# Base voucher types Odoo reads in step 1 (Tally's own names; custom types point to one of them)
PURCHASE, PAYMENT, DEBIT_NOTE = 'Purchase', 'Payment', 'Debit Note'
READ_BASE_TYPES = (PURCHASE, PAYMENT, DEBIT_NOTE)

_BAD_CHAR_REF = re.compile(r'&#(x[0-9a-fA-F]+|[0-9]+);')
_BAD_RAW = re.compile('[\x00-\x08\x0b\x0c\x0e-\x1f]')
_XML_DECL = re.compile(r'^\s*<\?xml[^>]*\?>')
_NUMBER = re.compile(r'-?\d+(?:\.\d+)?')
_DAYS = re.compile(r'(\d+)\s*Days?', re.I)
# Tally's own group names (the parties' ledgers are under these or their sub-groups)
CREDITORS, DEBTORS = 'Sundry Creditors', 'Sundry Debtors'


class TallyError(Exception):
    """Tally answered, but refused the request or could not be read. The message is shown to people."""


# ----------------------------------------------------------------------
# Writing requests
# ----------------------------------------------------------------------
def esc(value):
    """A value inside an XML tag or attribute: & < > " ' escaped (problem 1: "T&I Projects")."""
    if value is None or value is False:
        return ''
    return _sax_escape(str(value), {'"': '&quot;', "'": '&apos;'})


def tally_date(value):
    """20261205, Tally's date in requests."""
    if isinstance(value, datetime):
        value = value.date()
    return value.strftime('%Y%m%d') if value else ''


def _tdl_string(value):
    """A text constant inside a TDL formula: "Sundry Creditors" (quotes doubled)."""
    return '"%s"' % str(value).replace('"', '""')


def collection_request(collection, object_type, fetch, company=None, filters=(), computes=(),
                       date_from=None, date_to=None):
    """Tally's "Export Collection" request: objects of one type with only the named fields.
    filters: [(name, TDL formula)], all must hold. computes: [(name, TDL formula)], extra fields."""
    statics = ['<SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>']
    if company:
        statics.append('<SVCURRENTCOMPANY>%s</SVCURRENTCOMPANY>' % esc(company))
    if date_from:
        statics.append('<SVFROMDATE TYPE="Date">%s</SVFROMDATE>' % tally_date(date_from))
    if date_to:
        statics.append('<SVTODATE TYPE="Date">%s</SVTODATE>' % tally_date(date_to))
    body = ['<TYPE>%s</TYPE>' % esc(object_type)]
    body.append('<FETCH>%s</FETCH>' % esc(', '.join(fetch)))
    body.extend('<COMPUTE>%s : %s</COMPUTE>' % (esc(name), esc(formula)) for name, formula in computes)
    if filters:
        body.append('<FILTER>%s</FILTER>' % esc(', '.join(name for name, _f in filters)))
    systems = ''.join('<SYSTEM TYPE="Formulae" NAME="%s">%s</SYSTEM>' % (esc(name), esc(formula))
                      for name, formula in filters)
    return (
        '<ENVELOPE>'
        '<HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Collection</TYPE>'
        '<ID>%(id)s</ID></HEADER>'
        '<BODY><DESC><STATICVARIABLES>%(statics)s</STATICVARIABLES>'
        '<TDL><TDLMESSAGE><COLLECTION NAME="%(id)s" ISMODIFY="No">%(body)s</COLLECTION>%(systems)s'
        '</TDLMESSAGE></TDL></DESC></BODY></ENVELOPE>'
    ) % {'id': esc(collection), 'statics': ''.join(statics), 'body': ''.join(body), 'systems': systems}


def companies_request():
    """The companies open in Tally, with the last alteration numbers of vouchers and masters
    (the change watch: one tiny reply tells whether anything changed)."""
    return collection_request('TI Companies', 'Company', ['Name', 'GUID', 'StartingFrom', 'BooksFrom',
                                                          'AltVchID', 'AltMstID'])


def _base_type_compute():
    return ('TIBaseType', 'if $$IsPurchase:$VoucherTypeName then "%s" else if $$IsPayment:$VoucherTypeName '
            'then "%s" else if $$IsDebitNote:$VoucherTypeName then "%s" else "Other"'
            % (PURCHASE, PAYMENT, DEBIT_NOTE))


def _read_types_filter():
    return ('TIReadTypes', '$$IsPurchase:$VoucherTypeName OR $$IsPayment:$VoucherTypeName '
                           'OR $$IsDebitNote:$VoucherTypeName')


# Only the fields Odoo reads (checked on TallyPrime 7.2, 11 Dec 2026): a whole voucher is ~18 KB, these ~3 KB.
# BankAllocations only comes back as a whole; its fields named one by one come back empty.
_LINE_FIELDS = ['LedgerName', 'Amount', 'IsPartyLedger', 'BillAllocations.Name', 'BillAllocations.BillType',
                'BillAllocations.Amount', 'BillAllocations.BillCreditPeriod', 'BankAllocations']
VOUCHER_FETCH = ['GUID', 'MasterID', 'AlterID', 'Date', 'VoucherTypeName', 'VoucherNumber', 'Reference',
                 'ReferenceDate', 'PartyLedgerName', 'Narration', 'IsCancelled', 'IsOptional', 'IsInvoice'] + \
    ['AllLedgerEntries.' + f for f in _LINE_FIELDS] + ['LedgerEntries.' + f for f in _LINE_FIELDS] + \
    ['InvoiceOrderList.BasicPurchaseOrderNo', 'AllInventoryEntries.BatchAllocations.OrderNo']


def vouchers_request(company, alter_from, alter_to, date_from, date_to):
    """Purchase, payment and debit note vouchers altered after alter_from, up to alter_to (a window, so
    one reply stays small: problem 9)."""
    alter = '$AlterID > %d' % int(alter_from)
    if alter_to:
        alter += ' AND $AlterID <= %d' % int(alter_to)
    return collection_request('TI Vouchers', 'Voucher', VOUCHER_FETCH, company=company,
                              filters=[_read_types_filter(), ('TIAltered', alter)],
                              computes=[_base_type_compute()], date_from=date_from, date_to=date_to)


def voucher_ids_request(company, date_from, date_to):
    """Only the IDs of the vouchers Odoo reads: the nightly check for vouchers deleted in Tally."""
    return collection_request('TI Voucher IDs', 'Voucher', ['GUID', 'AlterID', 'Date'], company=company,
                              filters=[_read_types_filter()], date_from=date_from, date_to=date_to)


LEDGER_FETCH = ['Name', 'GUID', 'MasterID', 'AlterID', 'Parent', 'PartyGSTIN', 'LedGSTRegDetails',
                'GSTRegistrationType', 'LedStateName', 'LedMailingDetails', 'IncomeTaxNumber', 'Email',
                'LedgerPhone', 'LedgerMobile', 'Address', 'PinCode', 'CountryName', 'BillCreditPeriod']


def ledgers_request(company, alter_from=0):
    """Vendor and customer ledgers (Sundry Creditors and Debtors, with their sub-groups)."""
    filters = [('TIParties', '$$IsBelongsTo:%s OR $$IsBelongsTo:%s' % (_tdl_string(CREDITORS), _tdl_string(DEBTORS)))]
    if alter_from:
        filters.append(('TIAltered', '$AlterID > %d' % int(alter_from)))
    return collection_request('TI Parties', 'Ledger', LEDGER_FETCH, company=company, filters=filters,
                              computes=[('TIRole', 'if $$IsBelongsTo:%s then "creditor" else "debtor"'
                                         % _tdl_string(CREDITORS))])


# Lists read once in step 0, for the match lists of step 2: what Odoo will send to
MASTER_REQUESTS = {
    'unit': ('Unit', ['Name', 'GUID', 'OriginalName', 'DecimalPlaces', 'IsSimpleUnit'], None),
    'godown': ('Godown', ['Name', 'GUID', 'Parent'], None),
    'voucher_type': ('VoucherType', ['Name', 'GUID', 'Parent', 'NumberingMethod', 'IsActive'], None),
    'tax_ledger': ('Ledger', ['Name', 'GUID', 'Parent', 'TaxType', 'GSTDutyHead', 'RateOfTaxCalculation'],
                   ('TITaxes', '$$IsBelongsTo:%s' % _tdl_string('Duties & Taxes'))),
    'bank_ledger': ('Ledger', ['Name', 'GUID', 'Parent'],
                    ('TIBanks', ' OR '.join('$$IsBelongsTo:%s' % _tdl_string(group) for group in
                                           ('Bank Accounts', 'Bank OD A/c', 'Cash-in-Hand')))),
    'stock_item': ('StockItem', ['Name', 'GUID', 'Parent', 'BaseUnits'], None),
}


def master_request(company, kind):
    object_type, fetch, flt = MASTER_REQUESTS[kind]
    return collection_request('TI %s' % kind, object_type, fetch, company=company,
                              filters=[flt] if flt else [])


# ----------------------------------------------------------------------
# Reading replies
# ----------------------------------------------------------------------
def decode_reply(raw):
    """Tally's reply as text: UTF-16 when it says so with a byte order mark, else UTF-8."""
    if isinstance(raw, str):
        return raw
    if raw[:2] in (b'\xff\xfe', b'\xfe\xff'):
        return raw.decode('utf-16')
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        return raw.decode('cp1252', errors='replace')


def clean_reply(text):
    """Remove what makes Tally's XML unreadable for a strict reader (problem 7): character references
    to control characters (&#4; before "Primary") and raw control characters."""
    def _ref(match):
        code = match.group(1)
        number = int(code[1:], 16) if code[:1] in 'xX' else int(code)
        return '' if number < 32 and number not in (9, 10, 13) else match.group(0)
    text = _XML_DECL.sub('', text.lstrip('﻿'))
    return _BAD_RAW.sub('', _BAD_CHAR_REF.sub(_ref, text))


def parse_reply(raw):
    """The reply's root element. Raises TallyError when Tally refused the request (LINEERROR, STATUS 0,
    "Unknown Request") or the reply is not XML (problem 10: such replies once counted as success)."""
    text = clean_reply(decode_reply(raw)).strip()
    if not text:
        raise TallyError('Tally sent an empty reply.')
    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True, remove_blank_text=True)
    try:
        root = etree.fromstring(text.encode('utf-8'), parser)
    except etree.XMLSyntaxError as exc:
        raise TallyError('Tally\'s reply could not be read: %s' % exc) from exc
    if root.tag.upper() == 'RESPONSE':
        message = ' '.join(root.itertext()).strip()
        if not root.findall('.//CREATED') and not root.findall('.//ALTERED'):
            raise TallyError('Tally refused the request: %s' % (message or 'no reason given'))
    errors = [(e.text or '').strip() for e in root.iter('LINEERROR') if (e.text or '').strip()]
    if errors:
        raise TallyError('Tally refused the request: %s' % '; '.join(errors[:3]))
    status = root.find('./HEADER/STATUS')
    if status is not None and (status.text or '').strip() == '0':
        message = ' '.join(t.strip() for t in root.find('BODY').itertext() if t.strip()) \
            if root.find('BODY') is not None else ''
        raise TallyError('Tally refused the request: %s' % (message or 'status 0'))
    return root


def collection_objects(root, tag):
    """The objects of a collection reply (<VOUCHER>, <LEDGER> ...), wherever Tally nests them."""
    tag = tag.upper()
    return [el for el in root.iter(tag) if el.getparent() is not None and el.getparent().tag in (
        'COLLECTION', 'DATA', 'TALLYMESSAGE')]


def text(el, *names):
    """The text of the first named child (stripped), else ''."""
    if el is None:
        return ''
    for name in names:
        child = el.find(name.upper())
        if child is not None and child.text and child.text.strip():
            return child.text.strip()
    return ''


def name_of(el):
    """An object's name: the NAME attribute, else <NAME>, else the first <NAME.LIST><NAME> (problem 8)."""
    name = (el.get('NAME') or '').strip()
    if name:
        return name
    name = text(el, 'NAME')
    if name:
        return name
    for child in el.iter('NAME'):
        if child.text and child.text.strip():
            return child.text.strip()
    return ''


def to_number(value):
    """Tally amounts and quantities: '118000.00', ' -1,18,000.00', '10 Nos' -> float."""
    if not value:
        return 0.0
    match = _NUMBER.search(value.replace(',', ''))
    return float(match.group(0)) if match else 0.0


def to_int(value):
    return int(to_number(value))


def to_date(value):
    """20261205, 2026-12-05, 5-Dec-2026, 5-Dec-26 -> date, else None."""
    value = (value or '').strip()
    for fmt in ('%Y%m%d', '%Y-%m-%d', '%d-%b-%Y', '%d-%b-%y', '%d-%m-%Y', '%d/%m/%Y'):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def to_bool(value):
    return (value or '').strip().lower() in ('yes', 'true', '1')


def due_date_of(el, base_date):
    """A bill's due date from Tally's credit period: a date, or "30 Days" after the bill date."""
    if el is None:
        return None
    as_date = to_date(el.text or '')
    if as_date:
        return as_date
    for candidate in (el.get('P') or '', el.text or ''):
        match = _DAYS.search(candidate)
        if match and base_date:
            return base_date + timedelta(days=int(match.group(1)))
    return None


def _ledger_entries(voucher):
    """The voucher's ledger lines. Item invoices carry the party in both lists (TallyPrime 7.2): read
    AllLedgerEntries when it has lines, else LedgerEntries, never both."""
    lines = [e for e in voucher.findall('ALLLEDGERENTRIES.LIST') if text(e, 'LEDGERNAME')]
    return lines or [e for e in voucher.findall('LEDGERENTRIES.LIST') if text(e, 'LEDGERNAME')]


def _placeholder(value):
    """Tally's reserved values ("Not Applicable", "End of List", "Any"), sent after &#4;."""
    return value.strip().lower() in ('not applicable', 'end of list', 'any', '')


def read_voucher(el):
    """One voucher as a plain dict (see VOUCHER_FETCH)."""
    vdate = to_date(text(el, 'DATE'))
    party = text(el, 'PARTYLEDGERNAME')
    entries = []
    for entry in _ledger_entries(el):
        ledger = text(entry, 'LEDGERNAME')
        allocations = []
        for alloc in entry.findall('BILLALLOCATIONS.LIST'):
            bill = {
                'name': text(alloc, 'NAME'),
                'type': text(alloc, 'BILLTYPE'),
                'amount': abs(to_number(text(alloc, 'AMOUNT'))),
                'due_date': due_date_of(alloc.find('BILLCREDITPERIOD'), vdate),
            }
            if bill['name'] or bill['type'] or bill['amount']:      # Tally sends empty lists on every line
                allocations.append(bill)
        banks = []
        for bank in entry.findall('BANKALLOCATIONS.LIST'):
            info = {
                'instrument': text(bank, 'INSTRUMENTNUMBER', 'UNIQUEREFERENCENUMBER', 'CHEQUENUMBER'),
                'instrument_date': to_date(text(bank, 'INSTRUMENTDATE')),
                'transaction_type': text(bank, 'TRANSACTIONTYPE'),
            }
            if info['instrument'] or info['transaction_type'] or info['instrument_date']:
                banks.append(info)
        entries.append({
            'ledger': ledger,
            'amount': to_number(text(entry, 'AMOUNT')),
            'flagged_party': to_bool(text(entry, 'ISPARTYLEDGER')),
            'bills': allocations,
            'banks': banks,
        })
    # The party's lines: the voucher's party, and lines settling bills that are not bank lines. Tally also flags
    # the bank line of a payment as a party line (TallyPrime 7.2), so that flag only counts without a party name.
    for entry in entries:
        entry['is_party'] = (bool(party) and entry['ledger'] == party) or (bool(entry['bills']) and not entry['banks']) \
            or (not party and entry['flagged_party'] and not entry['banks'])
    orders = [text(o, 'BASICPURCHASEORDERNO', 'BASICORDERREF', 'ORDERNO')
              for o in el.findall('INVOICEORDERLIST.LIST')]
    for inv in el.findall('ALLINVENTORYENTRIES.LIST'):
        for batch in inv.findall('BATCHALLOCATIONS.LIST'):
            orders.append(text(batch, 'ORDERNO'))
    orders = [o for o in orders if not _placeholder(o)]
    party_amount = sum(abs(e['amount']) for e in entries if e['is_party'])
    return {
        'guid': text(el, 'GUID') or (el.get('REMOTEID') or '').strip(),
        'master_id': to_int(text(el, 'MASTERID')),
        'alter_id': to_int(text(el, 'ALTERID')),
        'date': vdate,
        'type_name': text(el, 'VOUCHERTYPENAME') or (el.get('VCHTYPE') or '').strip(),
        'base_type': text(el, 'TIBASETYPE'),
        'number': text(el, 'VOUCHERNUMBER'),
        'reference': text(el, 'REFERENCE'),
        'reference_date': to_date(text(el, 'REFERENCEDATE')),
        'party': party,
        'narration': text(el, 'NARRATION'),
        'cancelled': to_bool(text(el, 'ISCANCELLED')),
        'optional': to_bool(text(el, 'ISOPTIONAL')),
        'orders': orders,
        'entries': entries,
        'party_amount': party_amount,
    }


def read_ledger(el):
    gstin = text(el, 'PARTYGSTIN')
    if not gstin:
        for reg in el.findall('LEDGSTREGDETAILS.LIST'):
            gstin = text(reg, 'GSTIN')
            if gstin:
                break
    state = text(el, 'LEDSTATENAME', 'STATENAME')
    if not state:
        for mailing in el.findall('LEDMAILINGDETAILS.LIST'):
            state = text(mailing, 'STATE')
            if state:
                break
    return {
        'name': name_of(el),
        'guid': text(el, 'GUID'),
        'master_id': to_int(text(el, 'MASTERID')),
        'alter_id': to_int(text(el, 'ALTERID')),
        'parent': text(el, 'PARENT'),
        'role': text(el, 'TIROLE'),
        'gstin': gstin.upper().replace(' ', ''),
        'state': state,
        'pan': text(el, 'INCOMETAXNUMBER'),
        'email': text(el, 'EMAIL'),
        'phone': text(el, 'LEDGERPHONE', 'LEDGERMOBILE'),
    }


def read_company(el):
    return {
        'name': name_of(el),
        'guid': text(el, 'GUID'),
        'books_from': to_date(text(el, 'BOOKSFROM', 'STARTINGFROM')),
        'alt_vch_id': to_int(text(el, 'ALTVCHID')),
        'alt_mst_id': to_int(text(el, 'ALTMSTID')),
    }


def read_master(el):
    return {
        'name': name_of(el),
        'guid': text(el, 'GUID'),
        'parent': text(el, 'PARENT', 'BASEUNITS'),
        'detail': ' · '.join(v for v in (text(el, 'ORIGINALNAME'), text(el, 'DECIMALPLACES') and
                                         'decimals %s' % text(el, 'DECIMALPLACES'), text(el, 'GSTDUTYHEAD'),
                                         text(el, 'RATEOFTAXCALCULATION'), text(el, 'NUMBERINGMETHOD')) if v),
    }


def same_name(a, b):
    """Names compared the way people type them: case, spaces, dots and "M/s." do not count."""
    return bool(a and b) and name_key(a) == name_key(b)


def name_key(value):
    """A name the way people type it: case, spaces, dots, "&" or "and" and "M/s." do not count.
    Indian scripts (Devanagari to Sinhala) are kept."""
    value = (value or '').lower().replace('&', ' and ')
    value = re.sub(r'^m/?s\.?\s+', '', value.strip())
    return re.sub(r'[^0-9a-zऀ-෿]+', '', value)


TIPL_NUMBER = re.compile(r'TIPL\s*/\s*\d{3,8}\s*/\s*\d{2}\s*-\s*\d{2}', re.I)
P_NUMBER = re.compile(r'\bP\d{4,6}\b')


def order_numbers(*texts):
    """PO numbers people write in Tally (Order No., narration, reference): TIPL/0002568/26-27 and P09817."""
    found = []
    for value in texts:
        for match in TIPL_NUMBER.findall(value or ''):
            number = re.sub(r'\s+', '', match).upper()
            if number not in found:
                found.append(number)
        for match in P_NUMBER.findall(value or ''):
            if match not in found:
                found.append(match)
    return found


def today():
    return date.today()


# ----------------------------------------------------------------------
# Sending to Tally (step 2 and 3: masters, Purchase Orders, Receipt Notes)
# ----------------------------------------------------------------------
# What TallyPrime 7.2 does with them (checked 11 Dec 2026): "Create" of a master that exists alters it (so Odoo never
# sends a master Tally already has); an order naming an unknown item is refused with "Stock Item 'X' does not exist!";
# order vouchers need F11 > Inventory > purchase order processing, else "Bad Order Number in Voucher!"; Tally does not
# keep Odoo's REMOTEID as the voucher's ID, so a voucher is found again by its date, type and number.
ORDER_TYPES = ('Purchase Order', 'Receipt Note')
HINTS = {
    'bad order number': 'In Tally: F11 Features > Inventory > Enable purchase order processing and Use tracking '
                        'numbers (Delivery/Receipt Notes) = Yes, and the voucher types Purchase Order and Receipt '
                        'Note active. (Tally also says this when an order\'s Reference is not its Order No.)',
    'bad unit name': 'Tally takes no digits in a unit symbol: rename the unit in Odoo (Inventory > Units of Measure), or '
                     'create it in Tally under another symbol and read Tally\'s lists again.',
    'does not exist': 'The ledger, item or unit is missing in Tally: Odoo sends it first; check the names in '
                      'Tally > Match Lists.',
    'gave no reason': 'Tally drops an order line without a due date, or an order while F11 Features > Inventory > '
                      'Enable purchase order processing is off.',
}


def import_envelope(company, report, body):
    """Tally's "Import Data" request: report "All Masters" or "Vouchers"."""
    return ('<ENVELOPE><HEADER><TALLYREQUEST>Import Data</TALLYREQUEST></HEADER><BODY><IMPORTDATA><REQUESTDESC>'
            '<REPORTNAME>%s</REPORTNAME><STATICVARIABLES><SVCURRENTCOMPANY>%s</SVCURRENTCOMPANY></STATICVARIABLES>'
            '</REQUESTDESC><REQUESTDATA><TALLYMESSAGE xmlns:UDF="TallyUDF">%s</TALLYMESSAGE></REQUESTDATA>'
            '</IMPORTDATA></BODY></ENVELOPE>') % (esc(report), esc(company), body)


def ledger_xml(name, parent, gstin='', state='', pan='', address=(), pincode='', email='', phone='',
               registration='', credit_days=0, country='India'):
    """A new vendor or customer ledger, bill-by-bill."""
    parts = ['<LEDGER NAME="%s" ACTION="Create"><NAME.LIST TYPE="String"><NAME>%s</NAME></NAME.LIST>' % (esc(name), esc(name)),
             '<PARENT>%s</PARENT><ISBILLWISEON>Yes</ISBILLWISEON>' % esc(parent)]
    if address:
        parts.append('<ADDRESS.LIST TYPE="String">%s</ADDRESS.LIST>'
                     % ''.join('<ADDRESS>%s</ADDRESS>' % esc(line) for line in address if line))
    for tag, value in (('COUNTRYOFRESIDENCE', country), ('LEDSTATENAME', state), ('PINCODE', pincode),
                       ('EMAIL', email), ('LEDGERPHONE', phone), ('INCOMETAXNUMBER', pan),
                       ('GSTREGISTRATIONTYPE', registration), ('PARTYGSTIN', gstin)):
        if value:
            parts.append('<%s>%s</%s>' % (tag, esc(value), tag))
    if credit_days:
        parts.append('<BILLCREDITPERIOD>%s Days</BILLCREDITPERIOD>' % int(credit_days))
    parts.append('</LEDGER>')
    return ''.join(parts)


def unit_xml(name, decimals=0):
    """A simple unit. No formal name: TallyPrime 7.2 refuses a new unit that has one ("DUPLICATE ORIGINAL NAME",
    11 Dec 2026); accounts can add it in Tally."""
    return ('<UNIT NAME="%s" ACTION="Create"><NAME>%s</NAME><ISSIMPLEUNIT>Yes</ISSIMPLEUNIT>'
            '<DECIMALPLACES>%d</DECIMALPLACES></UNIT>') % (esc(name), esc(name), int(decimals))


def stock_item_xml(name, base_unit, hsn='', group=''):
    parts = ['<STOCKITEM NAME="%s" ACTION="Create"><NAME.LIST TYPE="String"><NAME>%s</NAME></NAME.LIST>' % (esc(name), esc(name)),
             '<BASEUNITS>%s</BASEUNITS>' % esc(base_unit)]
    if group:
        parts.append('<PARENT>%s</PARENT>' % esc(group))
    if hsn:
        parts.append('<GSTDETAILS.LIST><APPLICABLEFROM>20170701</APPLICABLEFROM><HSNCODE>%s</HSNCODE></GSTDETAILS.LIST>'
                     % esc(hsn))
    parts.append('</STOCKITEM>')
    return ''.join(parts)


def _qty(value, unit):
    text_value = ('%.3f' % value).rstrip('0').rstrip('.')
    return ' %s %s' % (text_value, unit)


def order_voucher_xml(vtype, date, number, party, lines, purchase_ledger, godown, order_no, narration='',
                      reference='', due_date=None, tracking=None, action='Create', tag_number=None, tag_date=None):
    """A Purchase Order or a Receipt Note in invoice view: the party credited, the items debited through the purchase
    ledger, each line's batch on the godown carrying the order number (Tally's order tracking) and its due date.
    lines: [{'item', 'unit', 'qty', 'rate', 'amount', 'due'}] with amounts before tax; 'due' defaults to due_date.
    TallyPrime 7.2 (11 Dec 2026): a Purchase Order's Reference must be the order number on its lines ("Bad Order
    Number in Voucher!" otherwise) and every line needs a due date (refused without a reason otherwise).
    action Alter or Cancel: the voucher is found by tag_date + vtype + its Voucher Number (tag_number)."""
    if vtype == 'Purchase Order':
        reference = order_no
    total = round(sum(l['amount'] for l in lines), 2)
    if action == 'Create':
        head = '<VOUCHER VCHTYPE="%s" ACTION="Create" OBJVIEW="Invoice Voucher View">' % esc(vtype)
    else:
        head = ('<VOUCHER DATE="%s" TAGNAME="Voucher Number" TAGVALUE="%s" VCHTYPE="%s" ACTION="%s" '
                'OBJVIEW="Invoice Voucher View">') % (tally_date(tag_date or date), esc(tag_number or number),
                                                      esc(vtype), esc(action))
    parts = [head, '<DATE>%s</DATE><VOUCHERTYPENAME>%s</VOUCHERTYPENAME>' % (tally_date(date), esc(vtype))]
    if number:
        parts.append('<VOUCHERNUMBER>%s</VOUCHERNUMBER>' % esc(number))
    if reference:
        parts.append('<REFERENCE>%s</REFERENCE>' % esc(reference))
    parts.append('<PARTYLEDGERNAME>%s</PARTYLEDGERNAME><NARRATION>%s</NARRATION>'
                 '<PERSISTEDVIEW>Invoice Voucher View</PERSISTEDVIEW><ISINVOICE>Yes</ISINVOICE>' % (esc(party), esc(narration)))
    if action == 'Cancel':
        parts.append('</VOUCHER>')
        return ''.join(parts)
    parts.append('<LEDGERENTRIES.LIST><LEDGERNAME>%s</LEDGERNAME><ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE>'
                 '<ISPARTYLEDGER>Yes</ISPARTYLEDGER><AMOUNT>%.2f</AMOUNT></LEDGERENTRIES.LIST>' % (esc(party), total))
    for line in lines:
        qty = _qty(line['qty'], line['unit'])
        batch = ['<BATCHALLOCATIONS.LIST><GODOWNNAME>%s</GODOWNNAME><BATCHNAME>Primary Batch</BATCHNAME>' % esc(godown)]
        if order_no:
            batch.append('<ORDERNO>%s</ORDERNO>' % esc(order_no))
        due = line.get('due') or due_date
        if due:
            batch.append('<ORDERDUEDATE P="%s">%s</ORDERDUEDATE>' % (due.strftime('%-d-%b-%Y'), tally_date(due)))
        if tracking:
            batch.append('<TRACKINGNUMBER>%s</TRACKINGNUMBER>' % esc(tracking))
        batch.append('<AMOUNT>-%.2f</AMOUNT><ACTUALQTY>%s</ACTUALQTY><BILLEDQTY>%s</BILLEDQTY></BATCHALLOCATIONS.LIST>'
                     % (line['amount'], qty, qty))
        parts.append('<ALLINVENTORYENTRIES.LIST><STOCKITEMNAME>%s</STOCKITEMNAME><ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE>'
                     '<RATE>%.2f/%s</RATE><AMOUNT>-%.2f</AMOUNT><ACTUALQTY>%s</ACTUALQTY><BILLEDQTY>%s</BILLEDQTY>%s'
                     '<ACCOUNTINGALLOCATIONS.LIST><LEDGERNAME>%s</LEDGERNAME><ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE>'
                     '<AMOUNT>-%.2f</AMOUNT></ACCOUNTINGALLOCATIONS.LIST></ALLINVENTORYENTRIES.LIST>' % (
                         esc(line['item']), line['rate'], esc(line['unit']), line['amount'], qty, qty, ''.join(batch),
                         esc(purchase_ledger), line['amount']))
    parts.append('</VOUCHER>')
    return ''.join(parts)


def voucher_by_master_id_request(company, master_id, date_from, date_to):
    """One voucher by Tally's master number (the LASTVCHID of an import): its ID and number, read back."""
    return collection_request('TI Voucher', 'Voucher', ['GUID', 'MasterID', 'AlterID', 'Date', 'VoucherTypeName',
                                                        'VoucherNumber', 'IsCancelled'], company=company,
                              filters=[('TIMasterID', '$MasterID = %d' % int(master_id))],
                              date_from=date_from, date_to=date_to)


def read_import_result(root):
    """Tally's answer to an import: the counts and the line errors (empty when it was saved)."""
    def count(tag):
        return sum(to_int(e.text or '') for e in root.iter(tag))
    return {
        'created': count('CREATED'), 'altered': count('ALTERED'), 'deleted': count('DELETED'),
        'errors': count('ERRORS'), 'exceptions': count('EXCEPTIONS'), 'cancelled': count('CANCELLED'),
        'last_vch_id': count('LASTVCHID'), 'last_mid': count('LASTMID'),
    }


def hint_for(message):
    low = (message or '').lower()
    return next((hint for key, hint in HINTS.items() if key in low), '')
