from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

from .fake_tally import FakeTally

COMPANY = 'TEST T&I Projects Private Limited'


@tagged('post_install', '-at_install')
class TestTallySend(TransactionCase):
    """Steps 2 and 3: an approved purchase order goes to Tally as a Purchase Order with the vendor, units and items
    Tally lacks, its receipt as a Receipt Note; accounts approve first (D4A); Tally's refusals come back in plain words
    (behaviour of TallyPrime 7.2 checked on 11 Dec 2026)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        cls.today = fields.Date.today()
        Users = cls.env['res.users'].with_context(no_reset_password=True)
        cls.accounts = Users.create({'name': 'TI Send Accounts', 'login': 'ti_send_accounts',
                                     'company_id': cls.company.id, 'company_ids': [(6, 0, cls.company.ids)],
                                     'groups_id': [(6, 0, [cls.env.ref('base.group_user').id,
                                                           cls.env.ref('account.group_account_user').id])]})
        cls.vendor = cls.env['res.partner'].create({'name': 'TI Send Agency & Co', 'is_company': True,
                                                    'vat': '33ABCDE9999F1Z5', 'city': 'Chennai'})
        cls.known_vendor = cls.env['res.partner'].create({'name': 'TI Send Known Vendor', 'is_company': True})
        cls.nos = cls.env['uom.uom'].search([('name', '=', 'Nos')], limit=1) or cls.env.ref('uom.product_uom_unit')
        cls.pipe = cls.env['product.product'].create({'name': 'TI Send Pipe', 'detailed_type': 'product',
                                                      'uom_id': cls.nos.id, 'uom_po_id': cls.nos.id})
        cls.bolt = cls.env['product.product'].create({'name': 'TI Send Bolt', 'default_code': 'TSB-1',
                                                      'detailed_type': 'product', 'uom_id': cls.nos.id,
                                                      'uom_po_id': cls.nos.id})
        cls.env['ti.tally.connection'].with_context(active_test=False).search(
            [('company_id', '=', cls.company.id)]).unlink()
        cls.conn = cls.env['ti.tally.connection'].create({
            'name': 'Test', 'company_id': cls.company.id, 'tally_company': COMPANY, 'transport': 'direct',
            'start_date': cls.today - timedelta(days=60), 'hour_from': 0.0, 'hour_to': 24.0,
            'send_orders': True, 'approve_before_send': True, 'send_from': cls.today - timedelta(days=1),
            'purchase_ledger': 'Purchases', 'godown': 'Main Location'})

    def setUp(self):
        super().setUp()
        # a fresh Tally for every test: what one test sends must not be in the next one's Tally
        fake = self.fake = FakeTally()
        fake.add_company(COMPANY, 'company-guid-send')
        fake.add_account(COMPANY, 'Purchases')
        fake.add_unit(COMPANY, self.nos.name)
        fake.add_ledger(COMPANY, 'TI Send Known Vendor')
        fake.add_item(COMPANY, self.bolt.display_name, self.nos.name)
        patcher = patch.object(type(self.env['ti.tally.connection']), '_ti_post_to_tally',
                               lambda conn, xml: fake.handle(xml))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.conn.action_read_ledgers()
        self.conn.action_read_masters()
        self.env['ti.tally.ledger'].search([('connection_id', '=', self.conn.id),
                                           ('name', '=', 'TI Send Known Vendor')]).action_confirm()

    def _order(self, ref='TIPL/9800001/26-27', vendor=None, lines=((None, 10.0, 100.0),), confirm=True):
        po = self.env['purchase.order'].create({
            'partner_id': (vendor or self.vendor).id, 'company_id': self.company.id, 'partner_ref': ref or False,
            'order_line': [(0, 0, {'product_id': (product or self.pipe).id, 'name': 'line', 'product_qty': qty,
                                   'price_unit': price, 'product_uom': (product or self.pipe).uom_po_id.id,
                                   'taxes_id': [(6, 0, [])]})
                           for product, qty, price in lines]})
        if confirm:
            po.write({'state': 'purchase', 'date_approve': fields.Datetime.now()})
            po._create_picking()
        return po

    def _entries(self, po):
        return self.env['ti.tally.outbox'].search([('purchase_id', '=', po.id)])

    def _receive(self, po, qty):
        picking = po.picking_ids.filtered(lambda p: p.state not in ('done', 'cancel'))
        for move in picking.move_ids:
            move.quantity_done = qty
        res = picking.button_validate()
        if isinstance(res, dict) and res.get('res_model') == 'stock.backorder.confirmation':
            self.env['stock.backorder.confirmation'].with_context(res['context']).create({}).process()
        return picking

    def _tally_voucher(self, vtype):
        return [v for v in self.fake.vouchers.values() if v['type'] == vtype]

    # ------------------------------------------------------------------
    def test_01_order_waits_for_accounts_then_goes(self):
        self.fake.manual_numbers = True     # numbering set to manual in Tally: the TIPL number is the voucher's
        po = self._order(lines=((self.pipe, 10.0, 100.0), (self.bolt, 5.0, 20.0)))
        entries = self._entries(po)
        self.assertEqual(sorted(entries.mapped('kind')), ['ledger', 'purchase_order', 'stock_item'],
                         'the new vendor and item go first; the bolt and Nos are in Tally already')
        self.assertEqual(set(entries.mapped('state')), {'waiting'})
        self.assertFalse(self._tally_voucher('Purchase Order'), 'nothing reaches Tally before accounts approve')
        order_entry = entries.filtered(lambda e: e.kind == 'purchase_order')
        order_entry.with_user(self.accounts).action_approve()
        self.assertEqual(set(entries.mapped('state')), {'done'}, entries.mapped('error'))
        self.assertIn(('ledger', 'TI Send Agency & Co', 'created'), self.fake.imports)
        self.assertIn(('stockitem', 'TI Send Pipe', 'created'), self.fake.imports)
        self.assertEqual(self.fake.ledgers[(COMPANY, 'TI Send Agency & Co')]['gstin'], '33ABCDE9999F1Z5')
        voucher = self._tally_voucher('Purchase Order')[0]
        self.assertEqual((voucher['number'], voucher['party'], voucher['amount']),
                         ('TIPL/9800001/26-27', 'TI Send Agency & Co', 1100.0))
        self.assertEqual([(l['item'], l['qty'], l['order_no']) for l in voucher['lines']],
                         [('TI Send Pipe', '10 Nos', 'TIPL/9800001/26-27'), ('[TSB-1] TI Send Bolt', '5 Nos', 'TIPL/9800001/26-27')])
        self.assertEqual(voucher['reference'], 'TIPL/9800001/26-27', 'Tally: the Reference is the lines\' order number')
        self.assertTrue(all(l['due'] for l in voucher['lines']), 'Tally drops an order line without a due date')
        self.assertEqual((po.ti_tally_status, po.ti_tally_number), ('In Tally', 'TIPL/9800001/26-27'))
        ledger = self.env['ti.tally.ledger'].search([('connection_id', '=', self.conn.id), ('name', '=', 'TI Send Agency & Co')])
        self.assertEqual((ledger.partner_id, ledger.match_method, ledger.match_state), (self.vendor, 'sent', 'linked'))
        # the next order of the same vendor and item sends only the order
        po2 = self._order(ref='TIPL/9800002/26-27')
        self.assertEqual(self._entries(po2).mapped('kind'), ['purchase_order'])

    def test_02_tally_numbers_an_order_without_tipl(self):
        self.conn.approve_before_send = False
        po = self._order(ref=False)
        self.assertEqual(po.partner_ref, 'TIPL/0000001/26-27', 'Tally numbered it; the number came back to Odoo')
        voucher = self._tally_voucher('Purchase Order')[0]
        self.assertEqual((voucher['number'], voucher['reference']), ('TIPL/0000001/26-27', po.name),
                         'its Order No. in Tally is the P number')
        self.assertEqual(po.ti_tally_number, 'TIPL/0000001/26-27 (Order No. %s)' % po.name)
        po.order_line[0].product_qty = 12.0
        self.assertEqual((voucher['amount'], voucher['reference'], len(self._tally_voucher('Purchase Order'))),
                         (1200.0, po.name, 1), 'a change keeps the Order No. it was sent with, not the new TIPL number')

    def test_02b_tally_numbers_an_order_with_tipl(self):
        """Automatic numbering in Tally ignores the TIPL number Odoo sends: the order keeps it as its Order No."""
        self.conn.approve_before_send = False
        po = self._order(ref='TIPL/9800021/26-27')
        voucher = self._tally_voucher('Purchase Order')[0]
        self.assertEqual((voucher['number'], voucher['reference']), ('TIPL/0000001/26-27', 'TIPL/9800021/26-27'))
        self.assertEqual(po.partner_ref, 'TIPL/9800021/26-27', 'the order\'s own number is not overwritten')
        self.assertEqual(po.ti_tally_number, 'TIPL/0000001/26-27 (Order No. TIPL/9800021/26-27)')

    def test_03_receipt_note_follows_its_order(self):
        self.conn.approve_before_send = False
        po = self._order(ref='TIPL/9800003/26-27')
        picking = self._receive(po, 4.0)
        note = self._entries(po).filtered(lambda e: e.kind == 'receipt_note')
        self.assertEqual(note.state, 'done', note.error)
        voucher = self._tally_voucher('Receipt Note')[0]
        self.assertEqual(voucher['reference'], picking.name)
        self.assertEqual([(l['qty'], l['order_no'], l['tracking']) for l in voucher['lines']],
                         [('4 Nos', 'TIPL/9800003/26-27', picking.name)],
                         'against the order\'s Order No. (not Tally\'s voucher number), trackable by the bill')

    def test_04_refused_with_reason_then_sent_again(self):
        self.conn.write({'approve_before_send': False, 'purchase_ledger': 'Purchase GST 18%'})
        po = self._order(ref='TIPL/9800004/26-27')
        entry = self._entries(po).filtered(lambda e: e.kind == 'purchase_order')
        self.assertEqual(entry.state, 'refused')
        self.assertIn("Ledger 'Purchase GST 18%' does not exist!", entry.error)
        self.assertIn('Not taken by Tally', po.message_ids[0].body)
        self.assertIn('Refused by Tally', po.ti_tally_status)
        self.conn.purchase_ledger = 'Purchases'
        entry.with_user(self.accounts).action_send_again()
        self.assertEqual(entry.state, 'done')

    def test_05_order_processing_off_in_tally(self):
        self.conn.approve_before_send = False
        self.fake.orders_on = False
        po = self._order(ref='TIPL/9800005/26-27')
        entry = self._entries(po).filtered(lambda e: e.kind == 'purchase_order')
        self.assertEqual(entry.state, 'refused')
        self.assertIn('Bad Order Number', entry.error)
        self.assertIn('Enable purchase order processing', entry.hint)
        self.assertEqual(self.conn.link_state, 'ok', 'a refusal is not a broken connection')
        self.fake.orders_on = True

    def test_06_change_and_cancel(self):
        self.conn.approve_before_send = False
        po = self._order(ref='TIPL/9800006/26-27')
        po.order_line[0].product_qty = 12.0
        voucher = self._tally_voucher('Purchase Order')[0]
        self.assertEqual(voucher['amount'], 1200.0, 'the change went as "Alter"')
        self.assertEqual(len(self._tally_voucher('Purchase Order')), 1, 'no second order in Tally')
        po.button_cancel()
        self.assertTrue(voucher['cancelled'])
        self.assertEqual(po.ti_tally_status, 'Cancelled in Tally')

    def test_07_waits_for_the_directors(self):
        self.conn.approve_before_send = False
        po = self._order(ref='TIPL/9800007/26-27', confirm=False)
        po.write({'state': 'purchase', 'ti_director_state': 'waiting', 'date_approve': fields.Datetime.now()})
        self.assertFalse(self._entries(po), 'not before the directors approve')
        with self.assertRaisesRegex(UserError, 'directors'):
            po.action_ti_send_to_tally()
        po.ti_director_state = 'approved'
        self.assertEqual(self._entries(po).filtered(lambda e: e.kind == 'purchase_order').state, 'done')

    def test_08_older_orders_only_by_button(self):
        self.conn.approve_before_send = False
        po = self._order(ref='TIPL/9800008/26-27', confirm=False)
        po.write({'state': 'purchase', 'date_approve': fields.Datetime.now() - timedelta(days=30)})
        self.assertFalse(self._entries(po), 'confirmed before "Send orders confirmed from"')
        po.action_ti_send_to_tally()
        self.assertEqual(self._entries(po).filtered(lambda e: e.kind == 'purchase_order').state, 'done')

    def test_09_vendor_tally_has_is_never_resent(self):
        self.conn.approve_before_send = False
        po = self._order(ref='TIPL/9800009/26-27', vendor=self.known_vendor)
        self.assertNotIn('ledger', self._entries(po).mapped('kind'))
        self.assertNotIn(('ledger', 'TI Send Known Vendor', 'altered'), self.fake.imports,
                         'a "Create" would alter the vendor accounts keep in Tally')

    def test_10_copy_and_educational_date(self):
        self.conn.write({'approve_before_send': False, 'enabled_db': 'another_database'})
        po = self._order(ref='TIPL/9800010/26-27')
        self.assertFalse(self._entries(po), 'a copy of the database never sends')
        po.order_line.date_planned = fields.Datetime.now().replace(day=9) + timedelta(days=31)
        self.conn.write({'enabled_db': self.env.cr.dbname, 'edu_first_day': True})
        self.fake.educational = True
        po.action_ti_send_to_tally()
        voucher = self._tally_voucher('Purchase Order')[0]
        self.assertEqual(voucher['date'], self.today.replace(day=1), 'Educational Tally: dated the 1st')
        self.assertTrue(voucher['lines'][0]['due'].endswith('01'), 'and due on the 1st (else dropped without a reason)')

    def test_11_tally_order_rules(self):
        """TallyPrime 7.2's two silent rules for an order, as the fake Tally keeps them (11 Dec 2026)."""
        from odoo.addons.ti_tally_connector.models import tally_xml as tx
        self.fake.add_ledger(COMPANY, 'TI Send Agency & Co')
        self.fake.add_item(COMPANY, 'TI Send Pipe', self.nos.name)
        line = {'item': 'TI Send Pipe', 'unit': self.nos.name, 'qty': 2.0, 'rate': 5.0, 'amount': 10.0}

        def send(**kw):
            xml = tx.import_envelope(COMPANY, 'Vouchers', tx.order_voucher_xml(
                'Purchase Order', self.today, '', 'TI Send Agency & Co', [dict(line, **kw.pop('line', {}))],
                'Purchases', 'Main Location', **kw))
            reply = self.fake.handle(xml)
            return tx.read_import_result(tx.parse_reply(reply)), reply

        result, _reply = send(order_no='P-1', due_date=self.today)
        self.assertEqual(result['created'], 1)
        result, reply = send(order_no='P-2')
        self.assertEqual((result['created'], result['exceptions']), (0, 1))
        self.assertNotIn('LINEERROR', reply, 'no due date: dropped without a reason')
        xml = tx.order_voucher_xml('Purchase Order', self.today, '', 'X', [dict(line, due=self.today)], 'Purchases',
                                   'Main Location', order_no='P-3', reference='P00999')
        self.assertIn('<REFERENCE>P-3</REFERENCE>', xml, 'an order\'s Reference is always its order number')
        self.assertEqual(tx.hint_for('Tally did not save it (0 errors, 1 exceptions) and gave no reason.')[:22],
                         'Tally drops an order l')

    def test_12_vendor_waiting_for_its_match(self):
        """Tally has the vendor under another name ("M/s. ..."), not yet confirmed: no second ledger is created; once
        accounts confirm the match, Send again links it and the order goes (8016, 11 Dec 2026)."""
        self.conn.approve_before_send = False
        similar = self.env['res.partner'].create({'name': 'TI Send Similar Traders', 'is_company': True})
        self.fake.add_ledger(COMPANY, 'M/s. TI Send Similar Traders')
        self.conn.action_read_ledgers()
        ledger = self.env['ti.tally.ledger'].search([('connection_id', '=', self.conn.id),
                                                    ('name', '=', 'M/s. TI Send Similar Traders')])
        self.assertEqual((ledger.partner_id, ledger.match_state), (similar, 'to_confirm'))
        po = self._order(ref='TIPL/9800012/26-27', vendor=similar)
        vendor_entry = self._entries(po).filtered(lambda e: e.kind == 'ledger')
        self.assertEqual(vendor_entry.state, 'refused')
        self.assertIn('M/s. TI Send Similar Traders', vendor_entry.error)
        self.assertNotIn(('ledger', 'TI Send Similar Traders', 'created'), self.fake.imports, 'no second ledger')
        self.assertFalse(self._tally_voucher('Purchase Order'), 'the order waits for its vendor')
        ledger.action_confirm()
        vendor_entry.with_user(self.accounts).action_send_again()
        self.assertEqual(vendor_entry.state, 'done')
        self.assertNotIn(('ledger', 'TI Send Similar Traders', 'created'), self.fake.imports)
        voucher = self._tally_voucher('Purchase Order')[0]
        self.assertEqual(voucher['party'], 'M/s. TI Send Similar Traders', 'the order uses the confirmed ledger')

    def test_13_new_units(self):
        """A unit Tally lacks goes with the order, without a formal name; a symbol with digits is refused with what to
        do (TallyPrime 7.2, 11 Dec 2026)."""
        self.conn.approve_before_send = False
        Uom = self.env['uom.uom']
        drums = Uom.create({'name': 'Drums', 'category_id': self.nos.category_id.id, 'uom_type': 'bigger',
                            'factor_inv': 1.0})
        packs = Uom.create({'name': 'Pack10', 'category_id': self.nos.category_id.id, 'uom_type': 'bigger',
                            'factor_inv': 10.0})
        oil = self.env['product.product'].create({'name': 'TI Send Oil', 'detailed_type': 'product',
                                                  'uom_id': drums.id, 'uom_po_id': drums.id})
        po = self._order(ref='TIPL/9800013/26-27', lines=((oil, 2.0, 500.0),))
        unit_entry = self._entries(po).filtered(lambda e: e.kind == 'unit')
        self.assertEqual(unit_entry.state, 'done', unit_entry.error)
        self.assertIn((COMPANY, 'Drums'), self.fake.units)
        self.assertNotIn('ORIGINALNAME', unit_entry.request_xml)
        self.assertEqual(self._entries(po).filtered(lambda e: e.kind == 'purchase_order').state, 'done')
        nails = self.env['product.product'].create({'name': 'TI Send Nails', 'detailed_type': 'product',
                                                    'uom_id': packs.id, 'uom_po_id': packs.id})
        po2 = self._order(ref='TIPL/9800014/26-27', lines=((nails, 1.0, 50.0),))
        refused = self._entries(po2).filtered(lambda e: e.kind == 'unit')
        self.assertEqual(refused.state, 'refused')
        self.assertIn('BAD UNIT NAME', refused.error)
        self.assertIn('no digits', refused.hint)
