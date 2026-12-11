import os
from datetime import date

from lxml import etree

from odoo.tests import BaseCase, tagged

from ..models import tally_xml as tx
from .fake_tally import FakeTally


@tagged('post_install', '-at_install')
class TestTallyXml(BaseCase):
    """The first connector's reading and writing faults, one by one (plan UMFVaHi1VDAomkvberUkFs)."""

    def test_01_requests_escape_names(self):
        """Problem 1: "T&I Projects" made every request broken XML."""
        xml = tx.vouchers_request('T&I Projects Private Limited', 10, 2010, date(2026, 4, 1), date(2027, 3, 31))
        root = etree.fromstring(xml.encode('utf-8'))
        self.assertEqual(root.findtext('.//SVCURRENTCOMPANY'), 'T&I Projects Private Limited')
        self.assertEqual(root.findtext('.//SVFROMDATE'), '20260401')
        formulas = ' '.join(s.text for s in root.iter('SYSTEM'))
        self.assertIn('$AlterID > 10 AND $AlterID <= 2010', formulas)
        self.assertIn('$$IsPurchase:$VoucherTypeName', formulas)
        for request in (tx.companies_request(), tx.ledgers_request("A & B's <Co>", 5),
                        tx.voucher_ids_request('X & Y', date(2026, 4, 1), date(2027, 3, 31))) + tuple(
                tx.master_request('T&I', kind) for kind in tx.MASTER_REQUESTS):
            etree.fromstring(request.encode('utf-8'))       # every request is well-formed

    def test_02_replies_with_control_characters(self):
        """Problem 7: Tally's &#4; and raw control characters stopped the whole read."""
        reply = ('<ENVELOPE><HEADER><STATUS>1</STATUS></HEADER><BODY><DATA><COLLECTION>'
                 '<LEDGER NAME="A &amp; B Traders"><PARENT>&#4; Primary</PARENT>\x04<GUID>g1</GUID></LEDGER>'
                 '</COLLECTION></DATA></BODY></ENVELOPE>')
        root = tx.parse_reply(reply)
        ledger = tx.collection_objects(root, 'LEDGER')[0]
        self.assertEqual(tx.name_of(ledger), 'A & B Traders', 'problem 8: the name from the NAME attribute')
        self.assertEqual(tx.text(ledger, 'PARENT'), 'Primary')

    def test_03_refusals_are_errors(self):
        """Problem 10: a refusal or an unreadable reply once counted as "Synced"."""
        for reply in ('<RESPONSE>Unknown Request, cannot be processed</RESPONSE>',
                      '<ENVELOPE><HEADER><STATUS>0</STATUS></HEADER><BODY><DATA><LINEERROR>Could not set '
                      '\'SVCurrentCompany\' to \'X\'</LINEERROR></DATA></BODY></ENVELOPE>',
                      'not xml at all <', ''):
            with self.assertRaises(tx.TallyError):
                tx.parse_reply(reply)

    def test_04_utf16_reply(self):
        reply = '<ENVELOPE><BODY><DATA><COLLECTION><UNIT NAME="Nos"/></COLLECTION></DATA></BODY></ENVELOPE>'
        root = tx.parse_reply(b'\xff\xfe' + reply.encode('utf-16-le'))
        self.assertEqual(tx.name_of(tx.collection_objects(root, 'UNIT')[0]), 'Nos')

    def test_05_voucher_reading(self):
        fake = FakeTally()
        fake.add_company('T&I', 'c1')
        fake.add_ledger('T&I', 'A & B Traders')
        fake.add_purchase('T&I', '12', date(2026, 12, 5), 'A & B Traders', 118000.0, reference='INV/55',
                          reference_date=date(2026, 12, 3), orders=['TIPL/0002568/26-27'], credit_days=30)
        fake.add_payment('T&I', '7', date(2026, 12, 8), 'A & B Traders', [('Agst Ref', 'INV/55', 50000.0)],
                         utr='UTR0001')
        reply = fake.handle(tx.vouchers_request('T&I', 0, None, date(2026, 4, 1), date(2027, 3, 31)))
        rows = [tx.read_voucher(el) for el in tx.collection_objects(tx.parse_reply(reply), 'VOUCHER')]
        bill, payment = rows
        self.assertEqual(bill['base_type'], 'Purchase')
        self.assertEqual(bill['party'], 'A & B Traders')
        self.assertEqual(bill['party_amount'], 118000.0)
        self.assertEqual(bill['reference'], 'INV/55')
        self.assertEqual(tx.order_numbers(*bill['orders']), ['TIPL/0002568/26-27'])
        new_ref = [e for e in bill['entries'] if e['is_party']][0]['bills'][0]
        self.assertEqual((new_ref['type'], new_ref['due_date']), ('New Ref', date(2027, 1, 4)),
                         '"30 Days" after the voucher date')
        self.assertEqual(payment['base_type'], 'Payment')
        party = [e for e in payment['entries'] if e['is_party']][0]
        self.assertEqual(party['bills'][0], {'name': 'INV/55', 'type': 'Agst Ref', 'amount': 50000.0,
                                             'due_date': None})
        bank = [e for e in payment['entries'] if e['banks']][0]
        self.assertEqual((bank['ledger'], bank['banks'][0]['instrument']), ('HDFC Bank CA', 'UTR0001'))

    def test_06_order_numbers_people_write(self):
        self.assertEqual(tx.order_numbers('Tally Ref:no:TIPL/0001229/24-25 & W.O-11859', 'P09817 and tipl / 0002568 / 26-27'),
                         ['TIPL/0001229/24-25', 'TIPL/0002568/26-27', 'P09817'])
        self.assertEqual(tx.order_numbers('', None, 'no number here 2568'), [])

    def test_07_names_people_type(self):
        self.assertTrue(tx.same_name('M/s. PSR Steels', 'psr steels'))
        self.assertTrue(tx.same_name('A & B Traders', 'A and B Traders.'))
        self.assertFalse(tx.same_name('PSR Steels', 'PSR Steel Works'))
        self.assertTrue(tx.same_name('ஸ்ரீ முருகன் டிரேடர்ஸ்', 'ஸ்ரீ முருகன் டிரேடர்ஸ் '))

    def test_08_dates_and_numbers(self):
        self.assertEqual(tx.to_date('20261205'), date(2026, 12, 5))
        self.assertEqual(tx.to_date('5-Dec-2026'), date(2026, 12, 5))
        self.assertIsNone(tx.to_date('soon'))
        self.assertEqual(tx.to_number(' -1,18,000.50'), -118000.5)
        self.assertEqual(tx.to_number('10 Nos'), 10.0)
        self.assertEqual(tx.to_int(' 4567'), 4567)

    def test_09_real_tallyprime_7_2_replies(self):
        """Replies saved from TallyPrime 7.2 Educational (11 Dec 2026, company "T&I Projects Private Limited"):
        the bank line of a payment is flagged as a party line, every line carries empty bill and bank lists, an
        item invoice has its party in both ledger lists, and Order No. holds "&#4; Not Applicable"."""
        folder = os.path.join(os.path.dirname(__file__), 'data', 'tallyprime_7_2')

        def root(name):
            with open(os.path.join(folder, name + '.xml'), 'rb') as handle:
                return tx.parse_reply(handle.read())
        company = tx.read_company(tx.collection_objects(root('companies'), 'COMPANY')[0])
        self.assertEqual((company['name'], company['guid'], company['books_from']),
                         ('T&I Projects Private Limited', 'bd91f5c6-d238-4a11-9c24-4403dfb2dd5d', date(2026, 4, 1)))
        self.assertGreater(company['alt_mst_id'], 200, 'the change watch numbers come through')
        ledgers = {l['name']: l for l in map(tx.read_ledger, tx.collection_objects(root('ledgers'), 'LEDGER'))}
        self.assertEqual(set(ledgers), {'C & R MOTORS LIMITED', 'M/s. ABAP Developer at LIXIL',
                                        'Tamil Nadu Electricity Board', 'Vaghjiyani Enterprises'},
                         'only vendors and customers; the counts block in front (CMPINFO) is not read as ledgers')
        self.assertEqual(ledgers['C & R MOTORS LIMITED']['role'], 'creditor')
        vouchers = [tx.read_voucher(el) for el in tx.collection_objects(root('vouchers'), 'VOUCHER')]
        self.assertEqual(len(vouchers), 7)
        by_key = {(v['type_name'], v['number']): v for v in vouchers}
        bill = by_key[('Purchase', '1')]
        self.assertEqual((bill['base_type'], bill['reference'], bill['party_amount']), ('Purchase', 'TEST/INV/1', 20880.0))
        self.assertEqual(tx.order_numbers(*(bill['orders'] + [bill['narration'], bill['reference']])), ['P00004'])
        item_bill = by_key[('Purchase', '5')]
        self.assertEqual(item_bill['party_amount'], 1000.0, 'the party of an item invoice is counted once')
        self.assertEqual(item_bill['orders'], [], '"Not Applicable" is not an order number')
        payment = by_key[('Payment', '1')]
        self.assertEqual(payment['party_amount'], 5000.0, 'the bank line is not the party')
        party = [e for e in payment['entries'] if e['is_party']]
        bank = [e for e in payment['entries'] if e['banks']]
        self.assertEqual([(b['type'], b['name'], b['amount']) for e in party for b in e['bills']],
                         [('Agst Ref', 'TEST/INV/1', 5000.0)])
        self.assertEqual((bank[0]['ledger'], bank[0]['banks'][0]['instrument'], bank[0]['banks'][0]['transaction_type']),
                         ('HDFC Bank CA', 'UTR0001', 'e-Fund Transfer'))
        on_account = by_key[('Payment', '2')]
        self.assertEqual([b['type'] for e in on_account['entries'] if e['is_party'] for b in e['bills']], ['On Account'])
        ids = [tx.text(el, 'GUID') for el in tx.collection_objects(root('voucher_ids'), 'VOUCHER')]
        self.assertEqual(sorted(ids), sorted(v['guid'] for v in vouchers))
        types = {m['name']: m['parent'] for m in map(tx.read_master, tx.collection_objects(root('voucher_types'), 'VOUCHERTYPE'))}
        self.assertEqual((types.get('Purchase'), types.get('Payment')), ('Purchase', 'Payment'))
