from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

from .fake_tally import FakeTally

COMPANY = 'TEST T&I Projects Private Limited'


@tagged('post_install', '-at_install')
class TestTallyRead(TransactionCase):
    """Steps 0 and 1 against the fake Tally: bills and payments booked in Tally appear on their orders;
    the rules of the plan (owner, never refused, nothing deleted across, cards) hold; Tally is only read."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        today = fields.Date.today()
        cls.today = today
        cls.company.ti_bill_tracking_start = today - timedelta(days=60)
        Users = cls.env['res.users'].with_context(no_reset_password=True)
        cls.accounts = Users.create({'name': 'TI Tally Accounts', 'login': 'ti_tally_accounts',
                                     'company_id': cls.company.id, 'company_ids': [(6, 0, cls.company.ids)],
                                     'groups_id': [(6, 0, [cls.env.ref('base.group_user').id,
                                                           cls.env.ref('account.group_account_user').id])]})
        cls.buyer = Users.create({'name': 'TI Tally Buyer', 'login': 'ti_tally_buyer',
                                  'company_id': cls.company.id, 'company_ids': [(6, 0, cls.company.ids)],
                                  'groups_id': [(6, 0, [cls.env.ref('purchase.group_purchase_user').id])]})
        cls.director = Users.create({'name': 'TI Tally Director', 'login': 'ti_tally_director',
                                     'company_id': cls.company.id, 'company_ids': [(6, 0, cls.company.ids)],
                                     'groups_id': [(6, 0, [cls.env.ref('base.group_user').id,
                                                           cls.env.ref('ti_workflow_core.group_operations_director').id])]})
        cls.director_employee = cls.env['hr.employee'].create({'name': 'TI Tally Director',
                                                               'user_id': cls.director.id,
                                                               'company_id': cls.company.id})
        cls.vendor = cls.env['res.partner'].create({'name': 'TI Tally Steels & Co', 'vat': '33ABCDE1234F1Z5',
                                                    'is_company': True})
        cls.vendor_by_name = cls.env['res.partner'].create({'name': 'TI Tally Bearings', 'is_company': True})
        cls.product = cls.env['product.product'].create({'name': 'TI Tally Pipe', 'detailed_type': 'product'})
        existing = cls.env['ti.tally.connection'].with_context(active_test=False).search(
            [('company_id', '=', cls.company.id)])
        existing.unlink()
        cls.conn = cls.env['ti.tally.connection'].create({
            'name': 'Test', 'company_id': cls.company.id, 'tally_company': COMPANY, 'transport': 'direct',
            'start_date': today - timedelta(days=60), 'hour_from': 0.0, 'hour_to': 24.0})
        cls.fake = FakeTally()
        cls.fake.add_company(COMPANY, 'company-guid-test')
        cls.fake.add_company('T&I Global Ltd.', 'company-guid-global')
        cls.fake.add_ledger(COMPANY, 'TI Tally Steels & Co', gstin='33ABCDE1234F1Z5')
        cls.fake.add_ledger(COMPANY, 'M/s. TI Tally Bearings')
        cls.fake.add_ledger(COMPANY, 'Tamil Nadu Electricity Board')
        cls.fake.add_ledger(COMPANY, 'TI Tally Customer', parent='Sundry Debtors')
        cls.fake.add_unit(COMPANY, 'Nos')

    def setUp(self):
        super().setUp()
        fake = self.fake
        patcher = patch.object(type(self.env['ti.tally.connection']), '_ti_post_to_tally',
                               lambda conn, xml: fake.handle(xml))
        patcher.start()
        self.addCleanup(patcher.stop)

    # ------------------------------------------------------------------
    def _order(self, ref, price=100.0, qty=10.0, vendor=None):
        po = self.env['purchase.order'].create({
            'partner_id': (vendor or self.vendor).id, 'company_id': self.company.id, 'partner_ref': ref,
            'user_id': self.buyer.id,
            'order_line': [(0, 0, {'product_id': self.product.id, 'product_qty': qty, 'price_unit': price,
                                   'product_uom': self.product.uom_id.id, 'taxes_id': [(6, 0, [])]})]})
        po.write({'state': 'purchase', 'date_approve': fields.Datetime.now()})
        po._create_picking()
        return po

    def _receive(self, po, qty=None):
        picking = po.picking_ids.filtered(lambda p: p.state not in ('done', 'cancel'))
        for move in picking.move_ids:
            move.quantity_done = qty if qty is not None else move.product_uom_qty
        res = picking.button_validate()
        if isinstance(res, dict) and res.get('res_model') == 'stock.backorder.confirmation':
            self.env['stock.backorder.confirmation'].with_context(res['context']).create({}).process()

    def _fetch(self):
        self.conn.action_fetch_now()
        return self.env['ti.tally.voucher'].search([('connection_id', '=', self.conn.id)])

    def _voucher(self, guid):
        return self.env['ti.tally.voucher'].search([('connection_id', '=', self.conn.id), ('guid', '=', guid)])

    def _cards(self, record, ti_state):
        return record.activity_ids.filtered(lambda a: a.ti_state == ti_state)

    # ------------------------------------------------------------------
    def test_01_step0_connect_and_match_vendors(self):
        self._fetch()
        self.assertEqual(self.conn.link_state, 'ok')
        self.assertEqual(self.conn.tally_company_guid, 'company-guid-test', 'locked to Tally\'s company ID')
        ledgers = self.conn.ledger_ids
        self.assertEqual(len(ledgers), 4)
        by_name = {l.name: l for l in ledgers}
        steel = by_name['TI Tally Steels & Co']
        self.assertEqual((steel.partner_id, steel.match_method, steel.match_state),
                         (self.vendor, 'gstin', 'linked'), 'same GSTIN links by itself')
        bearing = by_name['M/s. TI Tally Bearings']
        self.assertEqual((bearing.partner_id, bearing.match_state), (self.vendor_by_name, 'to_confirm'),
                         'same name waits for accounts')
        self.assertEqual(by_name['Tamil Nadu Electricity Board'].match_state, 'none')
        self.assertFalse(self.env['res.partner'].search([('name', '=', 'Tamil Nadu Electricity Board')]),
                         'problem 12: nothing is created from Tally names')
        bearing.with_user(self.accounts).action_confirm()
        self.assertEqual(bearing.match_state, 'linked')
        self.conn.action_read_ledgers()
        self.assertEqual(bearing.match_state, 'linked', 'a confirmed link stays when Tally is read again')
        self.conn.action_read_masters()
        masters = self.env['ti.tally.master'].search([('connection_id', '=', self.conn.id)])
        self.assertIn('Nos', masters.filtered(lambda m: m.kind == 'unit').mapped('name'))
        self.assertEqual(self.env['ti.tally.master']._ti_base_type(self.conn, 'Bank Payment'), 'Payment')
        self.assertFalse(self.conn.job_ids.filtered(lambda j: j.state == 'failed'), self.conn.job_ids.mapped('error'))
        # read only: every request was an Export
        self.assertTrue(all('<TALLYREQUEST>Export</TALLYREQUEST>' in r for r in self.fake.requests))

    def test_02_bill_lands_on_its_order(self):
        po = self._order('TIPL/9900001/26-27', price=100.0, qty=10.0)
        self._receive(po)
        self.assertEqual(po.ti_follow_stage, 'bill_pending')
        self.assertTrue(self._cards(po, 'ti_bill'), 'accounts wait for the bill')
        v = self.fake.add_purchase(COMPANY, '501', self.today, 'TI Tally Steels & Co', po.amount_total,
                                   reference='INV/77', reference_date=self.today, orders=['TIPL/9900001/26-27'])
        self._fetch()
        voucher = self._voucher(v['guid'])
        self.assertEqual(voucher.state, 'applied', voucher.message)
        bill = po.ti_bill_ids
        self.assertEqual((bill.name, bill.amount, bill.ti_source, bill.ti_tally_voucher_no),
                         ('INV/77', po.amount_total, 'tally', '501'))
        self.assertEqual(bill.due_date, self.today + timedelta(days=30))
        self.assertEqual(po.ti_follow_stage, 'payment_pending')
        self.assertFalse(self._cards(po, 'ti_bill'), '"Record the bill from Tally" closes by itself')
        self.assertFalse(self._cards(po, 'ti_tally_check'), 'the amount fits: no card')
        self.assertFalse(self.fake.vouchers and self.env['account.move'].search(
            [('ref', 'ilike', 'INV/77')]), 'problem 13: no accounting entry in Odoo')
        # the same reply again changes nothing (problem 4)
        self.conn.vch_alter_id = 0
        self._fetch()
        self.assertEqual(len(po.ti_bill_ids), 1)
        # accounts cannot change a Tally bill in Odoo
        with self.assertRaisesRegex(UserError, 'comes from Tally'):
            bill.with_user(self.accounts).write({'amount': 1.0})
        with self.assertRaisesRegex(UserError, 'delete or cancel it in Tally'):
            bill.with_user(self.accounts).unlink()

    def test_03_payments_part_then_full(self):
        po = self._order('TIPL/9900002/26-27', price=1000.0, qty=1.0)
        self._receive(po)
        self.fake.add_purchase(COMPANY, '502', self.today, 'TI Tally Steels & Co', 1000.0, reference='INV/78',
                               orders=['TIPL/9900002/26-27'])
        self.fake.add_payment(COMPANY, '71', self.today, 'TI Tally Steels & Co', [('Agst Ref', 'INV/78', 400.0)],
                              utr='UTR111')
        self._fetch()
        bill = po.ti_bill_ids
        self.assertEqual((bill.state, bill.ti_paid_amount, bill.ti_balance), ('partial', 400.0, 600.0))
        self.assertEqual((bill.ti_paid_from, bill.ti_payment_ref), ('HDFC Bank CA', 'UTR111'))
        self.assertEqual(po.ti_to_pay_amount, 600.0)
        self.assertEqual(po.ti_pay_status, 'partial')
        self.fake.add_payment(COMPANY, '72', self.today, 'TI Tally Steels & Co', [('Agst Ref', 'INV/78', 600.0)],
                              utr='UTR112', mode='Cheque')
        self._fetch()
        self.assertEqual((bill.state, bill.paid_date), ('paid', self.today))
        self.assertEqual(po.ti_follow_stage, 'paid')
        self.assertEqual(bill.ti_payment_ref, 'UTR111, UTR112')

    def test_04_bill_without_po_number(self):
        po = self._order('TIPL/9900003/26-27', price=500.0, qty=2.0)
        self._receive(po)
        v = self.fake.add_purchase(COMPANY, '503', self.today, 'TI Tally Steels & Co', 1000.0, reference='INV/79')
        eb = self.fake.add_purchase(COMPANY, '504', self.today, 'Tamil Nadu Electricity Board', 25000.0,
                                    reference='EB/NOV')
        self._fetch()
        voucher = self._voucher(v['guid'])
        self.assertEqual(voucher.state, 'to_match')
        self.assertEqual(voucher.suggested_purchase_id, po, 'vendor and amount suggest the order')
        self.assertTrue(self._cards(voucher, 'ti_tally_match'), 'accounts get "Match the Tally bill"')
        self.assertIn(self.accounts, self._cards(voucher, 'ti_tally_match').user_id)
        self.assertEqual(self._voucher(eb['guid']).state, 'skipped', 'power bills are not for Odoo')
        self.env.flush_all()
        task = self.env['ti.requisition.task'].with_user(self.accounts).search(
            [('res_model', '=', 'ti.tally.voucher'), ('res_id', '=', voucher.id)])
        self.assertEqual(task.step, 'Match the Tally bill')
        # the My Tasks view is rebuilt whenever ti_purchase_requisition is updated, also on its own
        self.env['ti.requisition.task'].init()
        self.assertTrue(self.env['ti.requisition.task'].with_user(self.accounts).search(
            [('res_model', '=', 'ti.tally.voucher'), ('res_id', '=', voucher.id)]), 'the card stays on My Tasks')
        voucher.with_user(self.accounts).action_use_suggestion()
        self.assertEqual(voucher.state, 'applied')
        self.assertEqual(po.ti_bill_ids.name, 'INV/79')
        self.assertFalse(self._cards(voucher, 'ti_tally_match'), 'placed: the card is gone')

    def test_05_bill_differs_and_booked_before_approval(self):
        po = self._order('TIPL/9900004/26-27', price=100.0, qty=10.0)
        self._receive(po, qty=4.0)
        po.ti_director_state = 'waiting'
        self.env['ti.po.approver'].create({'order_id': po.id, 'employee_id': self.director_employee.id,
                                           'user_id': self.director.id, 'step': 'director', 'state': 'waiting'})
        self.fake.add_purchase(COMPANY, '505', self.today, 'TI Tally Steels & Co', 1000.0, reference='INV/80',
                               orders=['TIPL/9900004/26-27'])
        self._fetch()
        bill = po.ti_bill_ids
        self.assertTrue(bill, 'rule 5: a bill in Tally\'s books is recorded, not refused')
        self.assertTrue(bill.ti_booked_early)
        early = self._cards(po, 'ti_tally_early')
        self.assertEqual(early.user_id, self.director, 'the director the order waits for')
        check = self._cards(po, 'ti_tally_check')
        self.assertEqual(check.user_id, self.buyer, 'only 4 of 10 received: the buyer checks the bill')
        self.assertIn('400', check.note)
        self.env.flush_all()
        task = self.env['ti.requisition.task'].with_user(self.director).search(
            [('res_model', '=', 'purchase.order'), ('res_id', '=', po.id), ('ti_state', '=', 'ti_tally_early')])
        self.assertEqual((task.step, task.done_label), ('Booked in Tally before approval', 'OK'))
        task.action_ti_task_done()
        self.assertFalse(self._cards(po, 'ti_tally_early'))

    def test_06_altered_cancelled_deleted_in_tally(self):
        po = self._order('TIPL/9900005/26-27', price=100.0, qty=10.0)
        self._receive(po)
        v = self.fake.add_purchase(COMPANY, '506', self.today, 'TI Tally Steels & Co', 1000.0, reference='INV/81',
                                   orders=['TIPL/9900005/26-27'])
        p = self.fake.add_payment(COMPANY, '73', self.today, 'TI Tally Steels & Co', [('Agst Ref', 'INV/81', 1000.0)])
        self._fetch()
        bill = po.ti_bill_ids
        self.assertEqual(bill.state, 'paid')
        # the amount is corrected in Tally: Odoo follows, no second bill
        self.fake.alter(v['guid'], amount=980.0)
        self._fetch()
        self.assertEqual((len(po.ti_bill_ids), bill.amount), (1, 980.0))
        # the payment is deleted in Tally: found by the nightly check
        self.fake.delete(p['guid'])
        self.conn.action_check_deleted()
        self.assertEqual(self._voucher(p['guid']).state, 'removed')
        self.assertEqual((bill.state, bill.paid_date, bill.ti_paid_amount), ('unpaid', False, 0.0))
        self.assertTrue(self._cards(self._voucher(p['guid']), 'ti_tally_removed'))
        # the bill is cancelled in Tally: kept, no longer counted, the bill card is back
        self.fake.alter(v['guid'], cancelled=True)
        self._fetch()
        self.assertEqual(bill.state, 'removed')
        self.assertTrue(bill.exists(), 'rule 3: nothing deleted across')
        self.assertEqual(po.ti_billed_amount, 0.0)
        self.assertEqual(po.ti_follow_stage, 'bill_pending')
        self.assertTrue(self._cards(po, 'ti_bill'))

    def test_07_typed_bill_taken_over_and_debit_note(self):
        po = self._order('TIPL/9900006/26-27', price=100.0, qty=10.0)
        self._receive(po)
        typed = self.env['ti.purchase.bill'].create({'purchase_id': po.id, 'name': 'INV/82', 'amount': 1000.0})
        self.fake.add_purchase(COMPANY, '507', self.today, 'TI Tally Steels & Co', 1000.0, reference='inv/82',
                               orders=['P' + po.name[1:]])
        self.fake.add_debit_note(COMPANY, 'DN1', self.today, 'TI Tally Steels & Co', [('Agst Ref', 'INV/82', 100.0)])
        self._fetch()
        self.assertEqual(po.ti_bill_ids, typed, 'the typed bill is taken over, not doubled')
        self.assertEqual((typed.ti_source, typed.ti_paid_amount), ('tally', 100.0))
        self.assertEqual(po.ti_to_pay_amount, 900.0)

    def test_08_wrong_company_and_safety(self):
        self.fake.open.discard(COMPANY)
        self._fetch()
        self.assertEqual(self.conn.link_state, 'wrong_company')
        self.assertIn('T&I Global Ltd.', self.conn.last_message)
        self.assertFalse(self.conn.job_ids.filtered(lambda j: j.kind == 'vouchers'), 'nothing read')
        self.fake.open.add(COMPANY)
        self.conn.tally_company_guid = 'another-guid'
        self._fetch()
        self.assertEqual(self.conn.link_state, 'wrong_company', 'same name, different Tally ID: refused')
        # a copy of the database stays off
        self.conn.enabled_db = 'some_other_db'
        with self.assertRaisesRegex(UserError, 'a copy'):
            self.conn.action_fetch_now()
        self.assertEqual(self.conn.link_state, 'copy')

    def test_09_windows_and_tally_closed(self):
        self.conn.window = 100
        for i in range(30):
            self.fake.add_ledger(COMPANY, 'TI Bulk Vendor %s' % i)       # masters between the vouchers
        po = self._order('TIPL/9900009/26-27', price=10.0, qty=1.0)
        self._receive(po)
        for i in range(250):
            self.fake.add_purchase(COMPANY, 'B%s' % i, self.today, 'Tamil Nadu Electricity Board', 10.0)
        self.fake.add_purchase(COMPANY, '509', self.today, 'TI Tally Steels & Co', 10.0, reference='INV/83',
                               orders=['TIPL/9900009/26-27'])
        self._fetch()
        windows = self.conn.job_ids.filtered(lambda j: j.kind == 'vouchers')
        self.assertGreater(len(windows), 2, 'read in small windows (problem 9)')
        self.assertEqual(self.conn.vch_alter_id, self.fake.alt_vch_id(COMPANY))
        self.assertEqual(po.ti_bill_ids.name, 'INV/83')
        # Tally closed: the request waits, nothing is lost
        import requests
        with patch.object(type(self.env['ti.tally.connection']), '_ti_post_to_tally',
                          side_effect=requests.exceptions.ConnectionError('refused')):
            self.conn.action_fetch_now()
        self.assertEqual(self.conn.link_state, 'tally_closed')
        waiting = self.conn.job_ids.filtered(lambda j: j.state == 'pending')
        self.assertEqual(len(waiting), 1)
        self._fetch()
        self.assertEqual(self.conn.link_state, 'ok')
        self.assertFalse(self.conn.job_ids.filtered(lambda j: j.state in ('pending', 'sent', 'failed')))

    def test_11_vendor_confirmed_later(self):
        """A bill from a vendor matched by name only waits; once accounts confirm the vendor it is placed."""
        po = self._order('TIPL/9900011/26-27', price=700.0, qty=1.0, vendor=self.vendor_by_name)
        self._receive(po)
        v = self.fake.add_purchase(COMPANY, '511', self.today, 'M/s. TI Tally Bearings', 700.0, reference='INV/85')
        self._fetch()
        voucher = self._voucher(v['guid'])
        self.assertEqual(voucher.state, 'to_match', 'not set aside: the vendor may be ours')
        self.assertIn('matched by name only', voucher.message)
        voucher.ledger_id.with_user(self.accounts).action_confirm()
        self.assertEqual(voucher.partner_id, self.vendor_by_name)
        self.assertEqual(voucher.suggested_purchase_id, po, 'now vendor and amount suggest the order')
        voucher.with_user(self.accounts).action_not_for_odoo()
        voucher.ledger_id._ti_record_waiting()
        self.assertEqual(voucher.state, 'skipped', 'set aside by accounts: stays aside')

    def test_12_check_card_goes_to_a_buyer(self):
        """An order raised by a stores login: the Purchase Managers check the bill, not the stores."""
        Users = self.env['res.users'].with_context(no_reset_password=True)
        stores = Users.create({'name': 'TI Tally Stores', 'login': 'ti_tally_stores', 'company_id': self.company.id,
                               'company_ids': [(6, 0, self.company.ids)],
                               'groups_id': [(6, 0, [self.env.ref('stock.group_stock_user').id])]})
        manager = Users.create({'name': 'TI Tally Purchase Head', 'login': 'ti_tally_purchase_head',
                                'company_id': self.company.id, 'company_ids': [(6, 0, self.company.ids)],
                                'groups_id': [(6, 0, [self.env.ref('purchase.group_purchase_manager').id])]})
        po = self._order('TIPL/9900012/26-27', price=100.0, qty=1.0)
        po.user_id = stores
        if 'ti_buyer_person_id' in po._fields:
            po.ti_buyer_person_id = False
        self._receive(po)
        self.fake.add_purchase(COMPANY, '512', self.today, 'TI Tally Steels & Co', 150.0, reference='INV/86',
                               orders=['TIPL/9900012/26-27'])
        self._fetch()
        check = self._cards(po, 'ti_tally_check')
        self.assertIn(manager, check.user_id)
        self.assertNotIn(stores, check.user_id)

    def test_13_old_open_order_and_unconfirmed_vendor(self):
        """Real TallyPrime check (11 Dec): an open order dated before Read From still gets its bills, and an
        on-account payment of a vendor matched by name only waits for accounts."""
        po = self._order('TIPL/9900013/26-27', price=900.0, qty=1.0, vendor=self.vendor_by_name)
        po.date_order = self.today - timedelta(days=200)
        self._receive(po)
        bill = self.fake.add_purchase(COMPANY, '513', self.today, 'M/s. TI Tally Bearings', 900.0, reference='INV/87')
        pay = self.fake.add_payment(COMPANY, '74', self.today, 'M/s. TI Tally Bearings', [('On Account', '', 300.0)])
        self._fetch()
        self.assertEqual(self._voucher(bill['guid']).state, 'to_match', 'the vendor has an open order')
        self.assertEqual(self._voucher(bill['guid']).suggested_purchase_id, po)
        self.assertEqual(self._voucher(pay['guid']).state, 'to_match', 'its vendor has an open order')
        self._voucher(bill['guid']).action_use_suggestion()
        self.assertEqual(po.ti_bill_ids.name, 'INV/87')

    def test_14_cancelled_before_odoo_saw_it(self):
        """A voucher read for the first time already cancelled in Tally: kept as removed, no card (8016, 11 Dec)."""
        po = self._order('TIPL/9900014/26-27')
        self._receive(po)
        v = self.fake.add_purchase(COMPANY, '514', self.today, 'TI Tally Steels & Co', 1000.0, reference='INV/88',
                                   orders=['TIPL/9900014/26-27'], cancelled=True)
        self._fetch()
        voucher = self._voucher(v['guid'])
        self.assertEqual(voucher.state, 'removed')
        self.assertFalse(self._cards(voucher, 'ti_tally_removed'), 'nothing was recorded, so nothing to tell')
        self.assertFalse(po.ti_bill_ids)

    def test_15_read_from_kept_by_odoo(self):
        """TallyPrime 7.2 sends vouchers of any date whatever period is asked (8016, 11 Dec): Odoo keeps to Read From,
        also in the IDs check, so years of old bills never come in."""
        po = self._order('TIPL/9900015/26-27')
        old = self.fake.add_purchase(COMPANY, '515', self.conn.start_date - timedelta(days=5), 'TI Tally Steels & Co',
                                     1000.0, reference='INV/89', orders=['TIPL/9900015/26-27'])
        new = self.fake.add_purchase(COMPANY, '516', self.today, 'TI Tally Steels & Co', 1000.0, reference='INV/90',
                                     orders=['TIPL/9900015/26-27'])
        self._fetch()
        self.assertFalse(self._voucher(old['guid']), 'dated before Read From: not read')
        self.assertTrue(self._voucher(new['guid']))
        self.conn.action_check_deleted()
        self.assertFalse(self._voucher(old['guid']), 'and not read as "missed" by the IDs check either')
        self.assertEqual(po.ti_bill_ids.mapped('name'), ['INV/90'])

    def test_10_bill_for_another_vendors_order(self):
        po = self._order('TIPL/9900010/26-27', vendor=self.vendor_by_name)
        self._receive(po)
        v = self.fake.add_purchase(COMPANY, '510', self.today, 'TI Tally Steels & Co', 1000.0, reference='INV/84',
                                   orders=['TIPL/9900010/26-27'])
        self._fetch()
        voucher = self._voucher(v['guid'])
        self.assertEqual(voucher.state, 'to_match')
        self.assertIn('is for', voucher.message)
        self.assertFalse(po.ti_bill_ids)
