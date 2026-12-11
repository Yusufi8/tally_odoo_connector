"""A fake TallyPrime XML server for the tests and the lab: it answers Odoo's collection requests the way
Tally does (objects with TYPE attributes, NAME attributes, numbers with a leading space, &#4; control
characters, "&" in names) from a scenario the test builds. No Odoo imports: the lab runs it as an HTTP
server for the Tally Link helper too (python3 fake_tally.py --port 9123 --scenario demo).

Replies follow Tally's documented XML; once replies from the test copy of your Tally are saved
(connection setting "Keep Tally's replies"), they are added beside these as the real reference.
"""
import argparse
import itertools
import re
import threading
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape

from lxml import etree

PURCHASE_TYPES = {'Purchase', 'Purchase GST'}
PAYMENT_TYPES = {'Payment', 'Bank Payment'}
DEBIT_NOTE_TYPES = {'Debit Note'}


def _e(value):
    return escape(str(value), {'"': '&quot;'})


def _d(value):
    return value.strftime('%Y%m%d') if value else ''


def _amount(value):
    return '%.2f' % value


class FakeTally:
    def __init__(self):
        self.companies = {}          # name -> dict
        self.open = set()            # names of companies open in Tally
        self.ledgers = {}            # (company, name) -> dict
        self.vouchers = {}           # guid -> dict
        self.counter = itertools.count(1001)
        self.requests = []           # every request received (text)
        self.closed = False          # Tally not answering (the HTTP server refuses)
        self.units = {}              # (company, name) -> decimals
        self.items = {}              # (company, name) -> base unit
        self.accounts = set()        # (company, name) of other ledgers (Purchases, banks)
        self.orders_on = True        # F11 purchase order processing (off: "Bad Order Number in Voucher!")
        self.manual_numbers = False  # voucher numbering of orders: automatic ignores an imported number
        self.educational = False     # Educational mode: dates and order due dates on the 1st, 2nd or 31st only
        self.honours_period = False  # TallyPrime 7.2 ignores SVFROMDATE/SVTODATE on Voucher collections (11 Dec 2026)
        self.imports = []            # what was imported: (kind, name, action)

    # ------------------------------------------------------------------
    # Building the scenario
    # ------------------------------------------------------------------
    def add_company(self, name, guid, books_from=date(2026, 4, 1), open_=True):
        self.companies[name] = {'name': name, 'guid': guid, 'books_from': books_from}
        if open_:
            self.open.add(name)
        return self.companies[name]

    def _next(self):
        return next(self.counter)

    def add_unit(self, company, name, decimals=0):
        self.units[(company, name)] = decimals

    def add_item(self, company, name, unit):
        self.items[(company, name)] = unit

    def add_ledger(self, company, name, parent='Sundry Creditors', gstin='', state='Tamil Nadu', pan=''):
        alter = self._next()
        self.ledgers[(company, name)] = {'company': company, 'name': name, 'parent': parent, 'gstin': gstin,
                                         'state': state, 'pan': pan, 'alter_id': alter, 'master_id': alter,
                                         'guid': 'ledger-%s-%s' % (re.sub(r'\W', '', company)[:4], alter)}
        return self.ledgers[(company, name)]

    def _voucher(self, company, vtype, number, vdate, party, **values):
        alter = self._next()
        guid = values.pop('guid', None) or 'vch-%s-%s' % (re.sub(r'\W', '', company)[:4], alter)
        voucher = {'company': company, 'type': vtype, 'number': number, 'date': vdate, 'party': party,
                   'guid': guid, 'alter_id': alter, 'master_id': alter, 'cancelled': False, 'optional': False,
                   'narration': '', 'reference': '', 'reference_date': None, 'orders': [], 'new_ref': None,
                   'credit_days': None, 'allocations': [], 'bank': None, 'utr': '', 'mode': 'e-Fund Transfer',
                   'amount': 0.0, 'item_invoice': True, 'taxes': []}
        voucher.update(values)
        self.vouchers[guid] = voucher
        return voucher

    def add_purchase(self, company, number, vdate, party, amount, reference='', reference_date=None, orders=(),
                     narration='', new_ref=None, credit_days=30, item_invoice=True, vtype='Purchase', **extra):
        return self._voucher(company, vtype, number, vdate, party, amount=amount, reference=reference,
                             reference_date=reference_date, orders=list(orders), narration=narration,
                             new_ref=new_ref if new_ref is not None else reference, credit_days=credit_days,
                             item_invoice=item_invoice, **extra)

    def add_payment(self, company, number, vdate, party, allocations, bank='HDFC Bank CA', utr='',
                    mode='e-Fund Transfer', vtype='Payment', **extra):
        """allocations: [(bill type, bill name, amount)], e.g. [('Agst Ref', 'INV-55', 1000.0)]."""
        amount = sum(a[2] for a in allocations)
        return self._voucher(company, vtype, number, vdate, party, amount=amount, allocations=list(allocations),
                             bank=bank, utr=utr, mode=mode, **extra)

    def add_debit_note(self, company, number, vdate, party, allocations, **extra):
        amount = sum(a[2] for a in allocations)
        return self._voucher(company, 'Debit Note', number, vdate, party, amount=amount,
                             allocations=list(allocations), **extra)

    def alter(self, guid, **values):
        voucher = self.vouchers[guid]
        voucher.update(values)
        voucher['alter_id'] = self._next()
        return voucher

    def delete(self, guid):
        self.vouchers.pop(guid)

    def alt_vch_id(self, company):
        ids = [v['alter_id'] for v in self.vouchers.values() if v['company'] == company]
        return max(ids) if ids else 0

    def alt_mst_id(self, company):
        ids = [l['alter_id'] for l in self.ledgers.values() if l['company'] == company]
        return max(ids) if ids else 0

    # ------------------------------------------------------------------
    # Answering
    # ------------------------------------------------------------------
    def add_account(self, company, name):
        self.accounts.add((company, name))

    def _ledger_known(self, company, name):
        return (company, name) in self.ledgers or (company, name) in self.accounts

    @staticmethod
    def _response(created=0, altered=0, last_vch=0, error='', cancelled=0, exceptions=0):
        return ('<RESPONSE>%s<CREATED>%s</CREATED><ALTERED>%s</ALTERED><DELETED>0</DELETED><LASTVCHID>%s</LASTVCHID>'
                '<LASTMID>0</LASTMID><COMBINED>0</COMBINED><IGNORED>0</IGNORED><ERRORS>0</ERRORS><CANCELLED>%s</CANCELLED>'
                '<EXCEPTIONS>%s</EXCEPTIONS></RESPONSE>') % (
            '<LINEERROR>%s</LINEERROR>' % _e(error) if error else '', created, altered, last_vch, cancelled,
            1 if error or exceptions else 0)

    def _import(self, root):
        """Tally's "Import Data", as TallyPrime 7.2 answers it (11 Dec 2026)."""
        company = (root.findtext('.//SVCURRENTCOMPANY') or '').strip()
        if company not in self.open:
            return self._response(error="Could not set 'SVCurrentCompany' to '%s'" % company)
        created = altered = last = 0
        for el in root.find('.//TALLYMESSAGE'):
            tag, name = el.tag, (el.get('NAME') or el.findtext('NAME') or '').strip()
            if tag == 'LEDGER':
                existed = self._ledger_known(company, name)
                parent = el.findtext('PARENT') or ''
                if parent in ('Sundry Creditors', 'Sundry Debtors'):
                    old = self.ledgers.get((company, name))
                    self.add_ledger(company, name, parent=parent, gstin=el.findtext('PARTYGSTIN') or '',
                                    state=el.findtext('LEDSTATENAME') or '')
                    if old:
                        self.ledgers[(company, name)]['guid'] = old['guid']
                else:
                    self.accounts.add((company, name))
            elif tag == 'UNIT':
                # TallyPrime 7.2 (11 Dec 2026): no digits in a symbol; a new unit with a formal name is refused
                if re.search(r'\d', name):
                    return self._response(error='BAD UNIT NAME')
                if (company, name) not in self.units and (el.findtext('ORIGINALNAME') or '').strip():
                    return self._response(error='DUPLICATE ORIGINAL NAME')
                existed = (company, name) in self.units
                self.units[(company, name)] = int(el.findtext('DECIMALPLACES') or 0)
            elif tag == 'STOCKITEM':
                unit = (el.findtext('BASEUNITS') or '').strip()
                if (company, unit) not in self.units:
                    return self._response(error="Unit '%s' does not exist!" % unit)
                existed = (company, name) in self.items
                self.items[(company, name)] = unit
            elif tag == 'VOUCHER':
                result = self._import_voucher(company, el)
                if result is None:      # dropped without a reason, as TallyPrime 7.2 does
                    return self._response(exceptions=1)
                if isinstance(result, str):
                    return self._response(error=result)
                kind, voucher = result
                if kind == 'created':
                    created += 1
                else:
                    altered += 1
                last = voucher['master_id']
                self.imports.append(('voucher', voucher['type'], el.get('ACTION')))
                continue
            else:
                continue
            self.imports.append((tag.lower(), name, 'altered' if existed else 'created'))
            if existed:
                altered += 1
            else:
                created += 1
        return self._response(created=created, altered=altered, last_vch=last)

    def _import_voucher(self, company, el):
        vtype = el.get('VCHTYPE') or el.findtext('VOUCHERTYPENAME') or ''
        action = el.get('ACTION') or 'Create'
        if vtype in ('Purchase Order', 'Receipt Note') and not self.orders_on:
            return 'Bad Order Number in Voucher!'
        if self.educational:
            days = [el.findtext('DATE') or ''] + [b.findtext('ORDERDUEDATE') or '' for b in el.iter('BATCHALLOCATIONS.LIST')]
            if any(d.strip() and d.strip()[-2:] not in ('01', '02', '31') for d in days):
                return None
        if vtype == 'Purchase Order' and action in ('Create', 'Alter'):
            # TallyPrime 7.2, 11 Dec 2026: the Reference is the order number of every line, and every line has a
            # due date (else the order is dropped with "1 exception" and no reason)
            reference = (el.findtext('REFERENCE') or '').strip()
            for inv in el.findall('ALLINVENTORYENTRIES.LIST'):
                batch = inv.find('BATCHALLOCATIONS.LIST')
                if batch is None or (batch.findtext('ORDERNO') or '').strip() != reference or not reference:
                    return 'Bad Order Number in Voucher!'
                if not (batch.findtext('ORDERDUEDATE') or '').strip():
                    return None
        if action in ('Alter', 'Cancel'):
            number = el.get('TAGVALUE')
            found = [v for v in self.vouchers.values() if v['company'] == company and v['type'] == vtype
                     and v['number'] == number]
            if not found:
                return "Voucher '%s' does not exist!" % number
            voucher = found[0]
            if action == 'Cancel':
                voucher['cancelled'] = True
            else:
                voucher['lines'] = self._voucher_lines(el)
                voucher['amount'] = sum(l['amount'] for l in voucher['lines'])
            voucher['alter_id'] = self._next()
            return 'altered', voucher
        party = (el.findtext('PARTYLEDGERNAME') or '').strip()
        if not self._ledger_known(company, party):
            return "Ledger '%s' does not exist!" % party
        for inv in el.findall('ALLINVENTORYENTRIES.LIST'):
            item = (inv.findtext('STOCKITEMNAME') or '').strip()
            if (company, item) not in self.items:
                return "Stock Item '%s' does not exist!" % item
            for alloc in inv.findall('ACCOUNTINGALLOCATIONS.LIST'):
                ledger = (alloc.findtext('LEDGERNAME') or '').strip()
                if not self._ledger_known(company, ledger):
                    return "Ledger '%s' does not exist!" % ledger
        number = (el.findtext('VOUCHERNUMBER') or '').strip()
        if vtype in ('Purchase Order', 'Receipt Note') and not self.manual_numbers:
            number = ''
        if not number:
            number = 'TIPL/%07d/26-27' % (sum(1 for v in self.vouchers.values() if v['type'] == vtype) + 1) \
                if vtype == 'Purchase Order' else str(sum(1 for v in self.vouchers.values() if v['type'] == vtype) + 1)
        lines = self._voucher_lines(el)
        voucher = self._voucher(company, vtype, number, self._date(el.findtext('DATE')), party,
                                amount=sum(l['amount'] for l in lines), narration=el.findtext('NARRATION') or '',
                                reference=el.findtext('REFERENCE') or '')
        voucher['lines'] = lines
        return 'created', voucher

    @staticmethod
    def _voucher_lines(el):
        lines = []
        for inv in el.findall('ALLINVENTORYENTRIES.LIST'):
            batch = inv.find('BATCHALLOCATIONS.LIST')
            lines.append({'item': (inv.findtext('STOCKITEMNAME') or '').strip(),
                          'qty': (inv.findtext('ACTUALQTY') or '').strip(),
                          'amount': abs(float(inv.findtext('AMOUNT') or 0)),
                          'order_no': (batch.findtext('ORDERNO') or '').strip() if batch is not None else '',
                          'due': (batch.findtext('ORDERDUEDATE') or '').strip() if batch is not None else '',
                          'tracking': (batch.findtext('TRACKINGNUMBER') or '').strip() if batch is not None else ''})
        return lines

    def handle(self, request):
        self.requests.append(request)
        try:
            root = etree.fromstring(request.encode('utf-8') if isinstance(request, str) else request)
        except etree.XMLSyntaxError:
            # what Tally does with broken XML (problem 1 of the first connector)
            return '<RESPONSE>Unknown Request, cannot be processed</RESPONSE>'
        if (root.findtext('./HEADER/TALLYREQUEST') or '').strip() == 'Import Data':
            return self._import(root)
        if (root.findtext('./HEADER/TYPE') or '').strip().lower() != 'collection':
            return '<RESPONSE>Unknown Request, cannot be processed</RESPONSE>'
        statics = root.find('.//STATICVARIABLES')
        company = (statics.findtext('SVCURRENTCOMPANY') or '').strip() if statics is not None else ''
        if company and company not in self.open:
            return ('<ENVELOPE><HEADER><VERSION>1</VERSION><STATUS>0</STATUS></HEADER><BODY><DATA>'
                    '<LINEERROR>Could not set \'SVCurrentCompany\' to \'%s\'</LINEERROR></DATA></BODY></ENVELOPE>'
                    % _e(company))
        collection = root.find('.//COLLECTION')
        object_type = (collection.findtext('TYPE') or '').strip()
        fetch = ' '.join(f.text or '' for f in collection.findall('FETCH'))
        formulas = ' '.join(s.text or '' for s in root.findall('.//SYSTEM'))
        date_from = self._date(statics.findtext('SVFROMDATE') if statics is not None else '')
        date_to = self._date(statics.findtext('SVTODATE') if statics is not None else '')
        if object_type == 'Company':
            body = ''.join(self._company_xml(self.companies[name]) for name in sorted(self.open))
        elif object_type == 'Ledger' and 'Sundry Creditors' in formulas:
            body = ''.join(self._ledger_xml(l) for l in self.ledgers.values()
                           if l['company'] == company and self._alter_ok(l['alter_id'], formulas))
        elif object_type == 'Voucher' and '$MasterID =' in formulas:
            master = int(re.search(r'\$MasterID = (\d+)', formulas).group(1))
            body = ''.join('<VOUCHER REMOTEID="%s" VCHTYPE="%s"><GUID TYPE="String">%s</GUID><MASTERID TYPE="Number"> %s'
                           '</MASTERID><DATE TYPE="Date">%s</DATE><VOUCHERNUMBER>%s</VOUCHERNUMBER></VOUCHER>'
                           % (v['guid'], _e(v['type']), v['guid'], v['master_id'], _d(v['date']), _e(v['number']))
                           for v in self.vouchers.values() if v['company'] == company and v['master_id'] == master)
        elif object_type == 'Voucher':
            read_types = 'IsPurchase' in formulas
            chosen = [v for v in self.vouchers.values() if v['company'] == company
                      and self._alter_ok(v['alter_id'], formulas)
                      and (not read_types or self._base(v['type']) != 'Other')
                      and (not self.honours_period
                           or ((not date_from or v['date'] >= date_from) and (not date_to or v['date'] <= date_to)))]
            only_ids = 'PartyLedgerName' not in fetch
            body = ''.join(self._voucher_ids_xml(v) if only_ids else self._voucher_xml(v)
                           for v in sorted(chosen, key=lambda v: v['alter_id']))
        elif object_type == 'Unit':
            units = [(n, d) for (c, n), d in self.units.items() if c == company]
            body = ''.join('<UNIT NAME="%s"><GUID TYPE="String">unit-%s</GUID><ORIGINALNAME TYPE="String">%s'
                           '</ORIGINALNAME><DECIMALPLACES TYPE="Number"> %s</DECIMALPLACES></UNIT>'
                           % (_e(n), i, _e(n), d) for i, (n, d) in enumerate(units))
        elif object_type == 'StockItem':
            body = ''.join('<STOCKITEM NAME="%s"><GUID TYPE="String">item-%s</GUID><BASEUNITS TYPE="String">%s'
                           '</BASEUNITS></STOCKITEM>' % (_e(n), i, _e(u))
                           for i, ((c, n), u) in enumerate(self.items.items()) if c == company)
        elif object_type == 'VoucherType':
            body = ''.join('<VOUCHERTYPE NAME="%s"><GUID TYPE="String">vt-%s</GUID><PARENT TYPE="String">%s'
                           '</PARENT></VOUCHERTYPE>' % (_e(n), i, _e(p)) for i, (n, p) in enumerate(
                               [('Purchase', 'Purchase'), ('Purchase GST', 'Purchase'), ('Payment', 'Payment'),
                                ('Bank Payment', 'Payment'), ('Debit Note', 'Debit Note'), ('Sales', 'Sales')]))
        elif object_type in ('Godown', 'Ledger'):
            tag = object_type.upper()
            body = '<%s NAME="Main Location"><GUID TYPE="String">m-1</GUID><PARENT TYPE="String">&#4; Primary' \
                   '</PARENT></%s>' % (tag, tag)
        else:
            return '<RESPONSE>Unknown Request, cannot be processed</RESPONSE>'
        return ('<ENVELOPE><HEADER><VERSION>1</VERSION><STATUS>1</STATUS></HEADER><BODY><DESC></DESC><DATA>'
                '<COLLECTION>%s</COLLECTION></DATA></BODY></ENVELOPE>' % body)

    @staticmethod
    def _date(value):
        value = (value or '').strip()
        if len(value) == 8 and value.isdigit():
            return date(int(value[:4]), int(value[4:6]), int(value[6:]))
        return None

    @staticmethod
    def _alter_ok(alter_id, formulas):
        low = re.search(r'\$AlterID\s*>\s*(\d+)', formulas)
        high = re.search(r'\$AlterID\s*<=\s*(\d+)', formulas)
        return (not low or alter_id > int(low.group(1))) and (not high or alter_id <= int(high.group(1)))

    def _company_xml(self, c):
        return ('<COMPANY NAME="%s" RESERVEDNAME=""><GUID TYPE="String">%s</GUID><BOOKSFROM TYPE="Date">%s'
                '</BOOKSFROM><ALTVCHID TYPE="Number"> %s</ALTVCHID><ALTMSTID TYPE="Number"> %s</ALTMSTID></COMPANY>'
                % (_e(c['name']), c['guid'], _d(c['books_from']), self.alt_vch_id(c['name']),
                   self.alt_mst_id(c['name'])))

    def _ledger_xml(self, l):
        role = 'creditor' if l['parent'] == 'Sundry Creditors' else 'debtor'
        return ('<LEDGER NAME="%(name)s" RESERVEDNAME=""><GUID TYPE="String">%(guid)s</GUID>'
                '<PARENT TYPE="String">%(parent)s</PARENT><MASTERID TYPE="Number"> %(mid)s</MASTERID>'
                '<ALTERID TYPE="Number"> %(aid)s</ALTERID><INCOMETAXNUMBER TYPE="String">%(pan)s</INCOMETAXNUMBER>'
                '<LEDGSTREGDETAILS.LIST><GSTIN TYPE="String">%(gstin)s</GSTIN></LEDGSTREGDETAILS.LIST>'
                '<LEDMAILINGDETAILS.LIST><STATE TYPE="String">%(state)s</STATE></LEDMAILINGDETAILS.LIST>'
                '<TIROLE TYPE="String">%(role)s</TIROLE>'
                '<LANGUAGENAME.LIST><NAME.LIST TYPE="String"><NAME>%(name)s</NAME></NAME.LIST></LANGUAGENAME.LIST>'
                '</LEDGER>') % {'name': _e(l['name']), 'guid': l['guid'], 'parent': _e(l['parent']),
                                'mid': l['master_id'], 'aid': l['alter_id'], 'pan': _e(l['pan']),
                                'gstin': _e(l['gstin']), 'state': _e(l['state']), 'role': role}

    @staticmethod
    def _base(vtype):
        if vtype in PURCHASE_TYPES:
            return 'Purchase'
        if vtype in PAYMENT_TYPES:
            return 'Payment'
        if vtype in DEBIT_NOTE_TYPES:
            return 'Debit Note'
        return 'Other'

    def _voucher_ids_xml(self, v):
        return ('<VOUCHER REMOTEID="%s" VCHTYPE="%s"><GUID TYPE="String">%s</GUID><ALTERID TYPE="Number"> %s'
                '</ALTERID><DATE TYPE="Date">%s</DATE></VOUCHER>' % (v['guid'], _e(v['type']), v['guid'], v['alter_id'],
                                                                   _d(v['date'])))

    def _voucher_xml(self, v):
        base = self._base(v['type'])
        head = ('<VOUCHER REMOTEID="%(guid)s" VCHKEY="%(guid)s:0001" VCHTYPE="%(type)s" ACTION="Create" '
                'OBJVIEW="%(view)s"><DATE TYPE="Date">%(date)s</DATE><GUID TYPE="String">%(guid)s</GUID>'
                '<NARRATION TYPE="String">%(narr)s&#4;</NARRATION><VOUCHERTYPENAME TYPE="String">%(type)s'
                '</VOUCHERTYPENAME><VOUCHERNUMBER TYPE="String">%(number)s</VOUCHERNUMBER>'
                '<REFERENCE TYPE="String">%(ref)s</REFERENCE><REFERENCEDATE TYPE="Date">%(refdate)s</REFERENCEDATE>'
                '<PARTYLEDGERNAME TYPE="String">%(party)s</PARTYLEDGERNAME>'
                '<ISCANCELLED TYPE="Logical">%(cancelled)s</ISCANCELLED><ISOPTIONAL TYPE="Logical">%(optional)s'
                '</ISOPTIONAL><ISINVOICE TYPE="Logical">%(invoice)s</ISINVOICE>'
                '<ALTERID TYPE="Number"> %(alter)s</ALTERID><MASTERID TYPE="Number"> %(master)s</MASTERID>'
                '<TIBASETYPE TYPE="String">%(base)s</TIBASETYPE>') % {
            'guid': v['guid'], 'type': _e(v['type']), 'date': _d(v['date']), 'narr': _e(v['narration']),
            'number': _e(v['number']), 'ref': _e(v['reference']), 'refdate': _d(v['reference_date']),
            'party': _e(v['party']), 'cancelled': 'Yes' if v['cancelled'] else 'No',
            'optional': 'Yes' if v['optional'] else 'No', 'invoice': 'Yes' if v['item_invoice'] else 'No',
            'alter': v['alter_id'], 'master': v['master_id'], 'base': base,
            'view': 'Invoice Voucher View' if v['item_invoice'] and base == 'Purchase' else 'Accounting Voucher View'}
        parts = [head]
        if base == 'Purchase':
            parts.extend(self._purchase_parts(v))
        else:
            parts.extend(self._settlement_parts(v, base))
        parts.append('</VOUCHER>')
        return ''.join(parts)

    def _purchase_parts(self, v):
        parts = []
        taxable = round(v['amount'] / 1.18, 2)
        tax = round(v['amount'] - taxable, 2)
        for order in v['orders']:
            parts.append('<INVOICEORDERLIST.LIST><BASICORDERDATE TYPE="Date">%s</BASICORDERDATE>'
                         '<BASICPURCHASEORDERNO TYPE="String">%s</BASICPURCHASEORDERNO></INVOICEORDERLIST.LIST>'
                         % (_d(v['date']), _e(order)))
        entries_tag = 'ALLLEDGERENTRIES.LIST'
        if v['item_invoice']:
            parts.append('<ALLINVENTORYENTRIES.LIST><STOCKITEMNAME TYPE="String">[ABC-1] SS Pipe (2 inch)'
                         '</STOCKITEMNAME><ISDEEMEDPOSITIVE TYPE="Logical">Yes</ISDEEMEDPOSITIVE>'
                         '<RATE TYPE="Rate">%s/Nos</RATE><AMOUNT TYPE="Amount">-%s</AMOUNT>'
                         '<ACTUALQTY TYPE="Quantity"> 1 Nos</ACTUALQTY><BILLEDQTY TYPE="Quantity"> 1 Nos</BILLEDQTY>'
                         '<BATCHALLOCATIONS.LIST><GODOWNNAME TYPE="String">Main Location</GODOWNNAME>'
                         '<ORDERNO TYPE="String">%s</ORDERNO></BATCHALLOCATIONS.LIST>'
                         '<ACCOUNTINGALLOCATIONS.LIST><LEDGERNAME TYPE="String">Purchase GST 18%%</LEDGERNAME>'
                         '<AMOUNT TYPE="Amount">-%s</AMOUNT></ACCOUNTINGALLOCATIONS.LIST></ALLINVENTORYENTRIES.LIST>'
                         % (_amount(taxable), _amount(taxable), _e(v['orders'][0]) if v['orders'] else
                            '&#4; Not Applicable', _amount(taxable)))
        # like TallyPrime 7.2: empty bill and bank lists on every line, the purchase ledger in AllLedgerEntries
        parts.append('<ALLLEDGERENTRIES.LIST><LEDGERNAME TYPE="String">Purchase GST 18%%</LEDGERNAME>'
                     '<ISDEEMEDPOSITIVE TYPE="Logical">Yes</ISDEEMEDPOSITIVE><ISPARTYLEDGER TYPE="Logical">No'
                     '</ISPARTYLEDGER><AMOUNT TYPE="Amount">-%s</AMOUNT><BANKALLOCATIONS.LIST>      '
                     '</BANKALLOCATIONS.LIST><BILLALLOCATIONS.LIST>      </BILLALLOCATIONS.LIST></ALLLEDGERENTRIES.LIST>'
                     % _amount(taxable))
        bill = ''
        if v['new_ref']:
            period = ('<BILLCREDITPERIOD JD="46000" P="%s Days">%s Days</BILLCREDITPERIOD>'
                      % (v['credit_days'], v['credit_days'])) if v['credit_days'] else ''
            bill = ('<BILLALLOCATIONS.LIST><NAME TYPE="String">%s</NAME><BILLTYPE TYPE="String">New Ref</BILLTYPE>'
                    '%s<AMOUNT TYPE="Amount">%s</AMOUNT></BILLALLOCATIONS.LIST>'
                    % (_e(v['new_ref']), period, _amount(v['amount'])))
        party_line = ('<LEDGERNAME TYPE="String">%(party)s</LEDGERNAME><ISDEEMEDPOSITIVE TYPE="Logical">No'
                      '</ISDEEMEDPOSITIVE><ISPARTYLEDGER TYPE="Logical">Yes</ISPARTYLEDGER><AMOUNT TYPE="Amount"> '
                      '%(amount)s</AMOUNT><BANKALLOCATIONS.LIST>      </BANKALLOCATIONS.LIST>%(bill)s'
                      % {'party': _e(v['party']), 'amount': _amount(v['amount']),
                         'bill': bill or '<BILLALLOCATIONS.LIST>      </BILLALLOCATIONS.LIST>'})
        parts.append('<ALLLEDGERENTRIES.LIST>%s</ALLLEDGERENTRIES.LIST>' % party_line)
        if v['item_invoice']:       # item invoices: the party line again, in LedgerEntries
            parts.append('<LEDGERENTRIES.LIST>%s</LEDGERENTRIES.LIST>' % party_line)
        for name in ('Input CGST 9%', 'Input SGST 9%'):
            parts.append('<%s><LEDGERNAME TYPE="String">%s</LEDGERNAME><ISDEEMEDPOSITIVE TYPE="Logical">Yes'
                         '</ISDEEMEDPOSITIVE><AMOUNT TYPE="Amount">-%s</AMOUNT></%s>'
                         % (entries_tag, _e(name), _amount(tax / 2), entries_tag))
        return parts

    def _settlement_parts(self, v, base):
        bills = ''.join('<BILLALLOCATIONS.LIST><NAME TYPE="String">%s</NAME><BILLTYPE TYPE="String">%s</BILLTYPE>'
                        '<AMOUNT TYPE="Amount">-%s</AMOUNT></BILLALLOCATIONS.LIST>'
                        % (_e(name), _e(btype), _amount(amount)) for btype, name, amount in v['allocations'])
        parts = ['<ALLLEDGERENTRIES.LIST><LEDGERNAME TYPE="String">%s</LEDGERNAME><ISDEEMEDPOSITIVE TYPE="Logical">'
                 'Yes</ISDEEMEDPOSITIVE><ISPARTYLEDGER TYPE="Logical">Yes</ISPARTYLEDGER><AMOUNT TYPE="Amount">-%s'
                 '</AMOUNT>%s</ALLLEDGERENTRIES.LIST>' % (_e(v['party']), _amount(v['amount']), bills)]
        if base == 'Payment':
            parts.append('<ALLLEDGERENTRIES.LIST><LEDGERNAME TYPE="String">%s</LEDGERNAME><ISDEEMEDPOSITIVE '
                         'TYPE="Logical">No</ISDEEMEDPOSITIVE><ISPARTYLEDGER TYPE="Logical">Yes</ISPARTYLEDGER>'
                         '<AMOUNT TYPE="Amount">%s</AMOUNT><BILLALLOCATIONS.LIST>      </BILLALLOCATIONS.LIST>'
                         '<BANKALLOCATIONS.LIST><DATE TYPE="Date">%s</DATE><INSTRUMENTDATE TYPE="Date">%s'
                         '</INSTRUMENTDATE><TRANSACTIONTYPE TYPE="String">%s</TRANSACTIONTYPE>'
                         '<INSTRUMENTNUMBER TYPE="String">%s</INSTRUMENTNUMBER><AMOUNT TYPE="Amount">%s</AMOUNT>'
                         '</BANKALLOCATIONS.LIST></ALLLEDGERENTRIES.LIST>'
                         % (_e(v['bank']), _amount(v['amount']), _d(v['date']), _d(v['date']), _e(v['mode']),
                            _e(v['utr']), _amount(v['amount'])))
        else:
            parts.append('<ALLLEDGERENTRIES.LIST><LEDGERNAME TYPE="String">Purchase Returns</LEDGERNAME>'
                         '<ISDEEMEDPOSITIVE TYPE="Logical">No</ISDEEMEDPOSITIVE><AMOUNT TYPE="Amount">%s</AMOUNT>'
                         '</ALLLEDGERENTRIES.LIST>' % _amount(v['amount']))
        return parts


# ----------------------------------------------------------------------
# HTTP server (lab: the Tally Link helper talks to this as to Tally)
# ----------------------------------------------------------------------
def make_server(fake, port, host='127.0.0.1'):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get('Content-Length') or 0)
            body = self.rfile.read(length).decode('utf-8', errors='replace')
            reply = fake.handle(body).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/xml; charset=utf-8')
            self.send_header('Content-Length', str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, fmt, *args):
            pass
    return ThreadingHTTPServer((host, port), Handler)


def demo_scenario(company='T&I Projects Private Limited', orders=(), vendor='PSR Steels', gstin=''):
    """The lab's scenario: a vendor, a bill on the given TIPL order numbers, a part payment."""
    fake = FakeTally()
    fake.add_company(company, 'company-guid-tipl')
    fake.add_company('TEST Other Company', 'company-guid-other')
    fake.add_ledger(company, vendor, gstin=gstin)
    fake.add_ledger(company, 'Tamil Nadu Electricity Board', parent='Sundry Creditors')
    today = date.today()
    for i, (order, amount) in enumerate(orders, start=1):
        fake.add_purchase(company, str(100 + i), today - timedelta(days=2), vendor, amount, reference='INV-%s' % i,
                          reference_date=today - timedelta(days=3), orders=[order])
    fake.add_purchase(company, '199', today - timedelta(days=1), 'Tamil Nadu Electricity Board', 25000.0,
                      reference='EB/NOV', orders=[])
    return fake


def scenario_from_json(data):
    """{"company": .., "other_companies": [..], "ledgers": [{"name", "gstin", "parent"}],
    "purchases": [{"number", "party", "amount", "reference", "orders", "days_ago", "type"}],
    "payments": [{"number", "party", "allocations": [[type, name, amount]], "utr", "days_ago"}]}"""
    fake = FakeTally()
    company = data['company']
    fake.add_company(company, data.get('company_guid', 'company-guid-lab'))
    for other in data.get('other_companies', []):
        fake.add_company(other, 'guid-' + re.sub(r'\W', '', other)[:8])
    for ledger in data.get('ledgers', []):
        fake.add_ledger(company, ledger['name'], parent=ledger.get('parent', 'Sundry Creditors'),
                        gstin=ledger.get('gstin', ''))
    today = date.today()
    for p in data.get('purchases', []):
        vdate = today - timedelta(days=p.get('days_ago', 1))
        fake.add_purchase(company, p['number'], vdate, p['party'], p['amount'], reference=p.get('reference', ''),
                          reference_date=vdate, orders=p.get('orders', []), vtype=p.get('type', 'Purchase'),
                          narration=p.get('narration', ''))
    for p in data.get('payments', []):
        fake.add_payment(company, p['number'], today - timedelta(days=p.get('days_ago', 0)), p['party'],
                         [tuple(a) for a in p['allocations']], utr=p.get('utr', ''))
    return fake


def main():
    parser = argparse.ArgumentParser(description='Fake TallyPrime XML server (lab only)')
    parser.add_argument('--port', type=int, default=9123)
    parser.add_argument('--scenario', help='JSON file (see scenario_from_json)')
    parser.add_argument('--order', action='append', default=[], help='TIPL number=amount, e.g. TIPL/0002568/26-27=118000')
    parser.add_argument('--vendor', default='PSR Steels')
    args = parser.parse_args()
    if args.scenario:
        import json
        with open(args.scenario, encoding='utf-8') as handle:
            fake = scenario_from_json(json.load(handle))
    else:
        orders = [(o.split('=')[0], float(o.split('=')[1])) for o in args.order]
        fake = demo_scenario(orders=orders, vendor=args.vendor)
    server = make_server(fake, args.port)
    print('fake Tally on http://127.0.0.1:%s with %s vouchers' % (args.port, len(fake.vouchers)), flush=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == '__main__':
    main()
