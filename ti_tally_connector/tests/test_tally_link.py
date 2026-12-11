import importlib.util
import os
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, tagged

from .fake_tally import FakeTally

COMPANY = 'TEST T&I Projects Private Limited'
HELPER = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'tally_link', 'tally_link.py')


def _load_helper():
    spec = importlib.util.spec_from_file_location('ti_tally_link_helper', HELPER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@tagged('post_install', '-at_install')
class TestTallyLink(TransactionCase):
    """The Tally Link helper's side: it takes the waiting requests with its own login, gives the replies
    back, and a closed Tally or a stopped helper shows on the connection."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        company = cls.env.company
        Users = cls.env['res.users'].with_context(no_reset_password=True)
        cls.link_user = Users.create({'name': 'TI Tally Link Helper', 'login': 'ti_tally_link_test',
                                      'company_id': company.id, 'company_ids': [(6, 0, company.ids)],
                                      'groups_id': [(6, 0, [cls.env.ref('ti_tally_connector.group_tally_link').id])]})
        cls.other = Users.create({'name': 'TI Tally Someone', 'login': 'ti_tally_someone', 'company_id': company.id,
                                  'company_ids': [(6, 0, company.ids)],
                                  'groups_id': [(6, 0, [cls.env.ref('base.group_user').id])]})
        cls.env['ti.tally.connection'].with_context(active_test=False).search(
            [('company_id', '=', company.id)]).unlink()
        cls.conn = cls.env['ti.tally.connection'].create({
            'name': 'Test', 'company_id': company.id, 'tally_company': COMPANY, 'transport': 'helper',
            'start_date': fields.Date.today() - timedelta(days=30), 'hour_from': 0.0, 'hour_to': 24.0})
        cls.fake = FakeTally()
        cls.fake.add_company(COMPANY, 'company-guid-link')
        cls.fake.add_ledger(COMPANY, 'TI Link Vendor')

    def test_01_helper_carries_requests(self):
        Conn = self.env['ti.tally.connection'].with_user(self.link_user)
        self.conn.action_fetch_now()
        work = Conn.link_take_jobs(self.conn.id)
        self.assertEqual(len(work['jobs']), 1)
        self.assertEqual(self.conn.job_ids.state, 'sent')
        reply = self.fake.handle(work['jobs'][0]['xml'])
        self.assertTrue(Conn.link_put_result(work['jobs'][0]['id'], reply, False)['ok'])
        self.assertEqual(self.conn.link_state, 'ok')
        self.assertTrue(self.conn.last_helper_poll)
        follow_ups = Conn.link_take_jobs(self.conn.id)['jobs']
        self.assertEqual(len(follow_ups), 2, 'vendors and vouchers to read next')
        for job in follow_ups:
            Conn.link_put_result(job['id'], self.fake.handle(job['xml']), False)
        self.assertEqual(self.conn.ledger_ids.name, 'TI Link Vendor')

    def test_02_only_the_helper_login(self):
        with self.assertRaises(AccessError):
            self.env['ti.tally.connection'].with_user(self.other).link_take_jobs(self.conn.id)

    def test_03_tally_closed_and_helper_silent(self):
        Conn = self.env['ti.tally.connection'].with_user(self.link_user)
        self.conn.action_fetch_now()
        job = Conn.link_take_jobs(self.conn.id)['jobs'][0]
        Conn.link_put_result(job['id'], False, 'Connection refused')
        self.assertEqual(self.conn.link_state, 'tally_closed')
        self.assertEqual(self.conn.job_ids.state, 'pending', 'it waits for Tally')
        self.conn.last_helper_poll = fields.Datetime.now() - timedelta(hours=1)
        self.conn.last_cycle = False
        self.env['ti.tally.connection']._cron_ti_cycle()
        self.assertEqual(self.conn.link_state, 'helper_silent')
        Conn.link_take_jobs(self.conn.id)
        self.assertEqual(self.conn.link_state, 'ok', 'the helper is back')

    def test_04_helper_script_run_once(self):
        """The helper's own loop, with Odoo and Tally stood in for."""
        helper = _load_helper()
        conn = self.conn
        link_env = self.env['ti.tally.connection'].with_user(self.link_user)

        class FakeOdoo:
            def execute(self, model, method, *args):
                return getattr(link_env, method)(*args)

        conn.action_fetch_now()
        with patch.object(helper, 'post_to_tally', lambda url, xml, timeout: self.fake.handle(xml)):
            carried = helper.run_once(FakeOdoo(), conn.id, 'http://localhost:9000', 30)
            carried += helper.run_once(FakeOdoo(), conn.id, 'http://localhost:9000', 30)
        self.assertEqual(carried, 3)
        self.assertEqual(conn.link_state, 'ok')

        def refused(url, xml, timeout):
            raise OSError('Connection refused')
        conn.action_fetch_now()
        with patch.object(helper, 'post_to_tally', refused):
            self.assertEqual(helper.run_once(FakeOdoo(), conn.id, 'http://localhost:9000', 30), 0)
        self.assertEqual(conn.link_state, 'tally_closed')
