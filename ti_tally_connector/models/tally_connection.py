import logging
import threading
from datetime import timedelta

import pytz
import requests

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

from . import tally_xml as tx

_logger = logging.getLogger(__name__)

LINK_STATES = [
    ('new', 'Not connected yet'),
    ('ok', 'Connected'),
    ('tally_closed', 'Tally is not answering'),
    ('wrong_company', 'The company is not open in Tally'),
    ('helper_silent', 'The Tally Link helper is not running'),
    ('error', 'Error'),
    ('paused', 'Paused'),
    ('copy', 'Off: copy of the database'),
]
# A request sent to Tally and not answered after this long is sent again
STALE_MINUTES = 10
MAX_ATTEMPTS = 3
DIRECT_TIMEOUT = (5, 180)


class TiTallyConnection(models.Model):
    """One Odoo company tied to one Tally company (plan of 10 Dec 2026, D1A). Odoo keeps all the rules;
    the requests go to Tally either through the Tally Link helper on the accounts PC (it takes them from
    here and brings the replies back) or straight from Odoo to Tally's port (setting "How Odoo reaches
    Tally"). Steps 0 and 1: Tally is only read."""
    _name = 'ti.tally.connection'
    _description = 'Tally Connection'
    _order = 'company_id, id'

    name = fields.Char(required=True, default=lambda self: self.env.company.name)
    active = fields.Boolean(default=True)
    company_id = fields.Many2one('res.company', string='Odoo Company', required=True,
                                 default=lambda self: self.env.company)
    tally_company = fields.Char(string='Tally Company Name', required=True,
                               help='Exactly as in Tally (Select Company), for example "T&I Projects Private '
                                    'Limited". Nothing is read while another company is open.')
    tally_company_guid = fields.Char(string='Tally Company ID', readonly=True, copy=False,
                                     help='Tally\'s own ID of the company, kept at the first contact: a '
                                          'different company with the same name is refused.')
    tally_kind = fields.Selection([('test', 'Test Tally (a copy of the company)'), ('real', 'Real Tally')],
                                  string='Which Tally', required=True, default='test',
                                  help='Only one Odoo database may write into the real Tally (rule 7). '
                                       'Steps 0 and 1 only read.')
    transport = fields.Selection([('helper', 'Tally Link helper on the Tally PC'),
                                  ('direct', 'Odoo calls Tally directly')],
                                 string='How Odoo Reaches Tally', required=True, default='helper',
                                 help='Helper (recommended, D1A): Tally\'s port stays closed to the network; the '
                                      'helper takes the requests from Odoo. Direct: Odoo posts to the address '
                                      'below, which must be reachable from the Odoo server.')
    direct_url = fields.Char(string='Tally Address', default='http://localhost:9000',
                             help='For "Odoo calls Tally directly": http://<Tally PC>:9000.')
    enabled_db = fields.Char(string='Switched On In', readonly=True, copy=False,
                             help='The database this connection was switched on in. In a copy of the database '
                                  'it stays off until it is switched on there.')
    paused = fields.Boolean(string='Paused', help='Nothing is read or sent while paused.')
    start_date = fields.Date(string='Read From', required=True,
                             default=lambda self: self.env.company.ti_bill_tracking_start or
                             fields.Date.context_today(self),
                             help='Vouchers dated before this day are not read (rule 8).')
    interval_minutes = fields.Integer(string='Every (minutes)', default=5)
    hour_from = fields.Float(string='Office Hours From', default=9.0)
    hour_to = fields.Float(string='Office Hours To', default=20.0,
                           help='Outside these hours Odoo does not ask Tally by itself (the buttons still work).')
    window = fields.Integer(string='Changes per Request', default=500,
                            help='How many of Tally\'s alteration numbers one request covers: small replies '
                                 'keep Tally quick for accounts.')
    amount_tolerance = fields.Float(string='Bill Difference Allowed (₹)', default=1.0)
    keep_replies = fields.Boolean(string='Keep Tally\'s Replies',
                                  help='Saves each reply as a file on its request, to check what Tally sent.')

    # Odoo -> Tally (steps 2 and 3)
    send_orders = fields.Boolean(string='Send Purchase Orders and Receipts to Tally',
                                 help='Approved purchase orders go to Tally as Purchase Orders, their receipts as Receipt '
                                      'Notes; the vendor, items and units the first time they are needed.')
    approve_before_send = fields.Boolean(string='Accounts Approve Before Sending', default=True,
                                         help='Each order or receipt waits in To Tally until an accounts user approves '
                                              'it (D4A: the first month).')
    send_from = fields.Date(string='Send Orders Confirmed From', default=fields.Date.context_today,
                            help='Orders confirmed before this day go only with the "Send to Tally" button.')
    purchase_ledger = fields.Char(string='Purchase Ledger in Tally', default='Purchases')
    godown = fields.Char(string='Godown in Tally', default='Main Location')
    vendor_group = fields.Char(string='Group for New Vendors', default='Sundry Creditors')
    edu_first_day = fields.Boolean(string='Educational Tally: Date Vouchers on the 1st',
                                   help='TallyPrime in Educational mode takes vouchers and order due dates on the '
                                        '1st, 2nd or 31st only: for a test Tally, send every voucher and due date '
                                        'on the 1st of its month.')
    outbox_ids = fields.One2many('ti.tally.outbox', 'connection_id')
    outbox_waiting_count = fields.Integer(compute='_compute_outbox_counts')
    outbox_refused_count = fields.Integer(compute='_compute_outbox_counts')

    def _compute_outbox_counts(self):
        Outbox = self.env['ti.tally.outbox']
        for conn in self:
            conn.outbox_waiting_count = Outbox.search_count([('connection_id', '=', conn.id), ('state', '=', 'waiting')])
            conn.outbox_refused_count = Outbox.search_count([('connection_id', '=', conn.id), ('state', '=', 'refused')])

    link_state = fields.Selection(LINK_STATES, string='Status', default='new', readonly=True, copy=False)
    last_message = fields.Text(string='Last Message', readonly=True, copy=False)
    last_tally_ok = fields.Datetime(string='Last Answer from Tally', readonly=True, copy=False)
    last_helper_poll = fields.Datetime(string='Helper Last Seen', readonly=True, copy=False)
    last_cycle = fields.Datetime(string='Last Check', readonly=True, copy=False)
    last_ids_check = fields.Date(string='Last Deletion Check', readonly=True, copy=False)
    tally_books_from = fields.Date(string='Books Begin From (Tally)', readonly=True, copy=False)
    tally_alt_vch_id = fields.Integer(string='Tally\'s Last Voucher Change', readonly=True, copy=False)
    tally_alt_mst_id = fields.Integer(string='Tally\'s Last Master Change', readonly=True, copy=False)
    vch_alter_id = fields.Integer(string='Vouchers Read Up To', readonly=True, copy=False)
    ledger_alter_id = fields.Integer(string='Ledgers Read Up To', readonly=True, copy=False)

    voucher_ids = fields.One2many('ti.tally.voucher', 'connection_id')
    ledger_ids = fields.One2many('ti.tally.ledger', 'connection_id')
    job_ids = fields.One2many('ti.tally.job', 'connection_id')
    voucher_count = fields.Integer(compute='_compute_counts')
    to_match_count = fields.Integer(compute='_compute_counts')
    ledger_count = fields.Integer(compute='_compute_counts')
    ledger_open_count = fields.Integer(compute='_compute_counts')
    master_count = fields.Integer(compute='_compute_counts')
    job_failed_count = fields.Integer(compute='_compute_counts')

    _sql_constraints = [
        ('company_uniq', 'unique(company_id)', 'One Tally connection per Odoo company.'),
    ]

    def _compute_counts(self):
        Voucher = self.env['ti.tally.voucher']
        Ledger = self.env['ti.tally.ledger']
        for conn in self:
            conn.voucher_count = Voucher.search_count([('connection_id', '=', conn.id)])
            conn.to_match_count = Voucher.search_count([('connection_id', '=', conn.id), ('state', '=', 'to_match')])
            conn.ledger_count = Ledger.search_count([('connection_id', '=', conn.id)])
            conn.ledger_open_count = Ledger.search_count([('connection_id', '=', conn.id),
                                                          ('match_state', '!=', 'linked')])
            conn.master_count = self.env['ti.tally.master'].search_count([('connection_id', '=', conn.id)])
            conn.job_failed_count = self.env['ti.tally.job'].search_count([('connection_id', '=', conn.id),
                                                                          ('state', '=', 'failed')])

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            vals.setdefault('enabled_db', self.env.cr.dbname)
        return super().create(vals_list)

    # ------------------------------------------------------------------
    # Buttons
    # ------------------------------------------------------------------
    def action_fetch_now(self):
        """Fetch from Tally now: ask whether anything changed and read it (direct: at once)."""
        for conn in self:
            conn._ti_check_usable(force=True)
            conn._ti_queue_status()
            conn._ti_dispatch_outbox()
            conn._ti_run_direct()
        return self._ti_notify(_('Asked Tally for what changed.') if self.transport == 'direct' else
                               _('Asked Tally for what changed: the helper brings the answer within a minute.'))

    def action_read_ledgers(self):
        for conn in self:
            conn._ti_check_usable(force=True)
            conn._ti_queue('ledgers', tx.ledgers_request(conn.tally_company), _('Read all vendors and customers'),
                           params={'full': True})
            conn._ti_run_direct()
        return self._ti_notify(_('Reading Tally\'s vendors and customers.'))

    def action_read_masters(self):
        labels = dict(self.env['ti.tally.master']._fields['kind']._description_selection(self.env))
        for conn in self:
            conn._ti_check_usable(force=True)
            for kind in tx.MASTER_REQUESTS:
                conn._ti_queue('master', tx.master_request(conn.tally_company, kind),
                               _('Read Tally\'s list: %s', labels.get(kind, kind)), params={'kind': kind})
            conn._ti_run_direct()
        return self._ti_notify(_('Reading Tally\'s lists (units, godowns, voucher types, tax and bank ledgers, '
                                 'stock items).'))

    def action_check_deleted(self):
        for conn in self:
            conn._ti_check_usable(force=True)
            conn._ti_queue_ids_check()
            conn._ti_run_direct()
        return self._ti_notify(_('Checking for vouchers deleted in Tally.'))

    def action_switch_on_here(self):
        self._ti_check_manager()
        self.write({'enabled_db': self.env.cr.dbname, 'paused': False, 'link_state': 'new',
                    'last_message': _('Switched on in %s.', self.env.cr.dbname)})
        return True

    def action_pause(self):
        self.write({'paused': True, 'link_state': 'paused'})
        return True

    def action_resume(self):
        self.write({'paused': False, 'link_state': 'new'})
        return True

    def action_unlock_company(self):
        self._ti_check_manager()
        self.write({'tally_company_guid': False})
        return True

    def action_read_again_from_start(self):
        """Read every voucher again from Read From (after a change of the start date, for example)."""
        self._ti_check_manager()
        self.write({'vch_alter_id': 0})
        return self.action_fetch_now()

    def action_open_vouchers(self):
        return self._ti_open('ti_tally_connector.action_ti_tally_vouchers', [('connection_id', 'in', self.ids)])

    def action_open_to_match(self):
        return self._ti_open('ti_tally_connector.action_ti_tally_vouchers',
                             [('connection_id', 'in', self.ids), ('state', '=', 'to_match')])

    def action_open_ledgers(self):
        return self._ti_open('ti_tally_connector.action_ti_tally_ledgers', [('connection_id', 'in', self.ids)])

    def action_open_masters(self):
        return self._ti_open('ti_tally_connector.action_ti_tally_masters', [('connection_id', 'in', self.ids)])

    def action_open_jobs(self):
        return self._ti_open('ti_tally_connector.action_ti_tally_jobs', [('connection_id', 'in', self.ids)])

    def _ti_open(self, xmlid, domain):
        action = self.env['ir.actions.act_window']._for_xml_id(xmlid)
        action['domain'] = domain
        action['context'] = {}
        return action

    def _ti_notify(self, message):
        return {'type': 'ir.actions.client', 'tag': 'display_notification',
                'params': {'message': message, 'type': 'info', 'next': {'type': 'ir.actions.act_window_close'}}}

    def _ti_check_manager(self):
        if not self.env.user.has_group('ti_tally_connector.group_tally_manager'):
            raise AccessError(_('Only a Tally manager may change this.'))

    # ------------------------------------------------------------------
    # When Odoo may talk to Tally
    # ------------------------------------------------------------------
    def _ti_is_copy(self):
        return self.enabled_db != self.env.cr.dbname

    def _ti_check_usable(self, force=False):
        """Raise with the reason when nothing may be sent now (a button press)."""
        self.ensure_one()
        if self._ti_is_copy():
            self.sudo().write({'link_state': 'copy'})
            raise UserError(_('This connection was switched on in database "%(db)s"; this is "%(here)s" (a copy). '
                              'Press "Switch on here" if this database should talk to Tally.',
                              db=self.enabled_db or '-', here=self.env.cr.dbname))
        if self.paused:
            raise UserError(_('The connection is paused. Press Resume first.'))

    def _ti_due(self, now):
        """Whether the scheduled check runs now: not a copy, not paused, office hours, interval passed."""
        self.ensure_one()
        if self._ti_is_copy():
            if self.link_state != 'copy':
                self.write({'link_state': 'copy'})
            return False
        if self.paused:
            return False
        tz = pytz.timezone(self.company_id.partner_id.tz or self.env.user.tz or 'Asia/Kolkata')
        local = pytz.utc.localize(now).astimezone(tz)
        hour = local.hour + local.minute / 60.0
        if not (self.hour_from <= hour < self.hour_to):
            return False
        if self.last_cycle and now < self.last_cycle + timedelta(minutes=max(self.interval_minutes, 1) - 0.5):
            return False
        return True

    @api.model
    def _cron_ti_cycle(self):
        now = fields.Datetime.now()
        commit = not getattr(threading.current_thread(), 'testing', False)
        for conn in self.sudo().search([]):
            try:
                with self.env.cr.savepoint():
                    conn._ti_cycle_one(now)
                if commit:
                    self.env.cr.commit()        # each company's reading stands on its own
            except Exception:
                _logger.exception('Tally cycle failed for %s', conn.display_name)

    def _ti_cycle_one(self, now):
        conn = self
        if not conn._ti_due(now):
            return
        conn.last_cycle = now
        conn._ti_requeue_stale()
        if conn.transport == 'helper' and conn._ti_helper_silent(now):
            conn.write({'link_state': 'helper_silent', 'last_message': _(
                'The Tally Link helper has not asked for work since %s. Check that it runs on the Tally PC.',
                conn.last_helper_poll or _('it was set up'))})
        if not conn.job_ids.filtered(lambda j: j.state in ('pending', 'sent')):
            conn._ti_queue_status()
        conn._ti_dispatch_outbox()
        if conn.last_ids_check != fields.Date.context_today(conn) and conn.link_state == 'ok' and \
                not conn.job_ids.filtered(lambda j: j.kind == 'voucher_ids' and j.state in ('pending', 'sent')):
            conn._ti_queue_ids_check()
        conn._ti_run_direct()

    def _ti_helper_silent(self, now):
        limit = timedelta(minutes=max(self.interval_minutes, 1) * 3 + 2)
        seen = self.last_helper_poll or self.create_date
        return bool(seen) and now - seen > limit

    def _ti_requeue_stale(self):
        limit = fields.Datetime.now() - timedelta(minutes=STALE_MINUTES)
        for job in self.job_ids.filtered(lambda j: j.state == 'sent' and j.sent_at and j.sent_at < limit):
            job._ti_retry_or_fail(_('Tally did not answer within %s minutes.', STALE_MINUTES))

    # ------------------------------------------------------------------
    # Requests
    # ------------------------------------------------------------------
    def _ti_queue(self, kind, request_xml, name, params=None):
        self.ensure_one()
        return self.env['ti.tally.job'].sudo().create({
            'connection_id': self.id, 'kind': kind, 'name': name, 'request_xml': request_xml,
            'params': params or {},
        })

    def _ti_queue_status(self):
        return self._ti_queue('status', tx.companies_request(), _('Ask Tally whether anything changed'))

    def _ti_read_period(self):
        today = fields.Date.context_today(self)
        return self.start_date, today + timedelta(days=366)

    def _ti_queue_vouchers(self):
        """The next window of changed vouchers after what Odoo has read."""
        self.ensure_one()
        alter_from = self.vch_alter_id
        # Tally said where its changes end: read up to there in windows. If it did not (an older Tally),
        # read everything after what Odoo has and move on only to what came back.
        alter_to = min(alter_from + max(self.window, 100), self.tally_alt_vch_id) if self.tally_alt_vch_id \
            else None
        date_from, date_to = self._ti_read_period()
        name = _('Read bills, payments and debit notes changed after %(a)s, up to %(b)s', a=alter_from,
                 b=alter_to) if alter_to else _('Read bills, payments and debit notes changed after %s', alter_from)
        return self._ti_queue('vouchers', tx.vouchers_request(self.tally_company, alter_from, alter_to,
                                                              date_from, date_to),
                              name, params={'alter_from': alter_from, 'alter_to': alter_to})

    def _ti_queue_ids_check(self):
        self.ensure_one()
        date_from, date_to = self._ti_read_period()
        return self._ti_queue('voucher_ids', tx.voucher_ids_request(self.tally_company, date_from, date_to),
                              _('Check for vouchers deleted in Tally'))

    def _ti_run_direct(self, budget=50):
        """Direct: send the waiting requests to Tally's port now, one after another (follow-ups included)."""
        for conn in self.filtered(lambda c: c.transport == 'direct'):
            for _i in range(budget):
                job = conn.job_ids.filtered(lambda j: j.state == 'pending').sorted('id')[:1]
                if not job:
                    break
                job._ti_mark_sent()
                try:
                    reply = conn._ti_post_to_tally(job.request_xml)
                except requests.exceptions.RequestException as exc:
                    conn.write({'link_state': 'tally_closed', 'last_message': _(
                        'Tally did not answer at %(url)s: %(why)s. Is Tally open, with its XML server on?',
                        url=conn.direct_url, why=exc.__class__.__name__)})
                    job._ti_retry_or_fail(_('Tally did not answer: %s', exc), keep_pending=True)
                    break
                job._ti_take_reply(reply)

    def _ti_post_to_tally(self, request_xml):
        """POST to TallyPrime's XML server; the reply as text. (Tests replace this with the fake Tally.)"""
        response = requests.post(self.direct_url, data=request_xml.encode('utf-8'), timeout=DIRECT_TIMEOUT,
                                 headers={'Content-Type': 'text/xml; charset=utf-8'})
        response.raise_for_status()
        return tx.decode_reply(response.content)

    # ------------------------------------------------------------------
    # The Tally Link helper (JSON-RPC, as its own login with the group "Tally Link helper")
    # ------------------------------------------------------------------
    @api.model
    def link_take_jobs(self, connection_id, limit=5):
        """The helper asks for work: the waiting requests of its connection, now marked as sent."""
        conn = self._ti_link_connection(connection_id)
        conn.last_helper_poll = fields.Datetime.now()
        if conn.link_state == 'helper_silent':
            conn.link_state = 'ok'
        if conn.paused or conn._ti_is_copy():
            return {'jobs': [], 'tally_company': conn.tally_company, 'paused': True}
        conn._ti_requeue_stale()
        conn._ti_dispatch_outbox()
        jobs = conn.job_ids.filtered(lambda j: j.state == 'pending').sorted('id')[:max(1, min(limit, 20))]
        for job in jobs:
            job._ti_mark_sent()
        return {'jobs': [{'id': job.id, 'xml': job.request_xml, 'name': job.name} for job in jobs],
                'tally_company': conn.tally_company, 'paused': False}

    @api.model
    def link_put_result(self, job_id, reply=None, error=None):
        """The helper brings Tally's reply (or why Tally could not be reached)."""
        job = self.env['ti.tally.job'].sudo().browse(int(job_id)).exists()
        if not job:
            return {'ok': False, 'message': 'unknown request'}
        conn = self._ti_link_connection(job.connection_id.id)
        conn.last_helper_poll = fields.Datetime.now()
        if job.state != 'sent':
            return {'ok': False, 'message': 'request is %s' % job.state}
        if error:
            conn.write({'link_state': 'tally_closed', 'last_message': _(
                'The helper could not reach Tally: %s. Is Tally open, with its XML server on?', error)})
            job._ti_retry_or_fail(_('Tally did not answer: %s', error), keep_pending=True)
            return {'ok': True}
        job._ti_take_reply(reply or '')
        return {'ok': True, 'state': job.state}

    @api.model
    def _ti_link_connection(self, connection_id):
        if not self.env.user.has_group('ti_tally_connector.group_tally_link'):
            raise AccessError(_('Only the Tally Link helper\'s login may do this.'))
        conn = self.sudo().browse(int(connection_id)).exists()
        if not conn or not conn.active:
            raise UserError(_('No Tally connection %s.', connection_id))
        if conn.company_id not in self.env.user.company_ids:
            raise AccessError(_('The helper\'s login is not allowed in %s.', conn.company_id.name))
        return conn

    # ------------------------------------------------------------------
    # Sending to Tally (To Tally list)
    # ------------------------------------------------------------------
    def action_open_outbox(self):
        return self._ti_open('ti_tally_connector.action_ti_tally_outbox', [('connection_id', 'in', self.ids)])

    def _ti_can_send(self, entry):
        """Everything it needs is in Tally (and a Receipt Note knows its order's number in Tally)."""
        if any(dep.state != 'done' for dep in entry.depends_on_ids):
            return False
        if entry.kind == 'receipt_note':
            po = entry._ti_record().purchase_id
            return bool(self.env['ti.tally.link'].sudo()._ti_get(self, 'purchase_order', po).tally_name)
        if entry.kind == 'purchase_order' and entry.action != 'create':
            return bool(self.env['ti.tally.link'].sudo()._ti_get(self, 'purchase_order', entry._ti_record()).tally_name)
        return True

    def _ti_dispatch_outbox(self):
        """Ready entries whose prerequisites are in Tally become requests (masters first). Never in a copy or while
        paused; refusals of a prerequisite hold what depends on it."""
        from .tally_outbox import MASTER_KINDS, SEND_ORDER
        for conn in self:
            if conn.paused or conn._ti_is_copy() or not conn.send_orders:
                continue
            ready = conn.outbox_ids.filtered(lambda o: o.state == 'ready').sorted(lambda o: (SEND_ORDER[o.kind], o.id))
            for entry in ready:
                if not conn._ti_can_send(entry):
                    continue
                record = entry._ti_record()
                if entry.kind in MASTER_KINDS and record and conn._ti_master_known(entry.kind, record):
                    # Tally has it now (a match confirmed after a refusal): link it, never "Create" over it
                    entry.write({'state': 'done', 'done_on': fields.Datetime.now(), 'error': False, 'hint': False,
                                 'tally_name': self.env['ti.tally.link'].sudo()._ti_get(conn, entry.kind, record).tally_name
                                 or entry.tally_name})
                    continue
                try:
                    xml = entry._ti_build()
                except UserError as exc:
                    entry._ti_refused(str(exc.args[0] if exc.args else exc))
                    continue
                job = conn._ti_queue('import', xml, _('Send to Tally: %s', entry.name), params={'outbox_id': entry.id})
                entry.write({'state': 'sent', 'job_id': job.id, 'request_xml': xml, 'attempts': entry.attempts + 1})

    # names in Tally: what Tally already has, else what Odoo creates there
    def _ti_ledger_name(self, partner):
        self.ensure_one()
        partner = partner.commercial_partner_id
        known = self.env['ti.tally.ledger'].sudo().search([('connection_id', '=', self.id), ('partner_id', '=', partner.id),
                                                           ('match_state', '=', 'linked')], limit=1)
        if known:
            return known.name
        link = self.env['ti.tally.link'].sudo()._ti_get(self, 'ledger', partner)
        if link.tally_name:
            return link.tally_name
        name = (partner.name or '').strip()
        taken = self.env['ti.tally.ledger'].sudo().search([('connection_id', '=', self.id), ('name', '=', name),
                                                           ('partner_id', 'not in', (False, partner.id))], limit=1)
        if taken:       # another partner already has this name in Tally
            name = '%s (%s)' % (name, partner.city or partner.id)
        return name[:200]

    def _ti_unit_name(self, uom):
        self.ensure_one()
        link = self.env['ti.tally.link'].sudo()._ti_get(self, 'unit', uom)
        if link.tally_name:
            return link.tally_name
        units = self.env['ti.tally.master'].sudo().search([('connection_id', '=', self.id), ('kind', '=', 'unit')])
        same = units.filtered(lambda u: u.name.casefold() == (uom.name or '').casefold())
        return same[:1].name or uom.name

    def _ti_item_name(self, product):
        self.ensure_one()
        link = self.env['ti.tally.link'].sudo()._ti_get(self, 'stock_item', product)
        return link.tally_name or (product.display_name or product.name or '')[:200]

    def _ti_master_known(self, kind, record):
        """Whether Tally has this master already (linked, or a same-named entry in Tally's lists): then Odoo never
        sends it, since a "Create" of an existing master alters it in Tally."""
        self.ensure_one()
        Link = self.env['ti.tally.link'].sudo()
        if Link._ti_get(self, kind, record):
            return True
        if kind == 'ledger':
            Ledger = self.env['ti.tally.ledger'].sudo()
            if Ledger.search_count([('connection_id', '=', self.id), ('partner_id', '=', record.id),
                                    ('match_state', '=', 'linked')]):
                return True
            same = Ledger.search([('connection_id', '=', self.id), ('name', '=', self._ti_ledger_name(record))], limit=1)
            if same:
                Link._ti_set(self, 'ledger', record, tally_name=same.name, tally_guid=same.guid)
                return True
            return False
        name = self._ti_unit_name(record) if kind == 'unit' else self._ti_item_name(record)
        master_kind = 'unit' if kind == 'unit' else 'stock_item'
        same = self.env['ti.tally.master'].sudo().search([('connection_id', '=', self.id), ('kind', '=', master_kind),
                                                          ('name', '=ilike', name)], limit=1)
        if same:
            Link._ti_set(self, kind, record, tally_name=same.name, tally_guid=same.guid)
            return True
        return False

    def _ti_queue_masters_for(self, po, document):
        """The vendor, units and items an order needs in Tally, queued when Tally does not have them."""
        self.ensure_one()
        Outbox = self.env['ti.tally.outbox'].sudo()
        needed = Outbox
        partner = po.partner_id.commercial_partner_id
        if not self._ti_master_known('ledger', partner):
            needed |= Outbox._ti_queue(self, 'ledger', partner, name=_('Vendor %s', partner.name), document=document,
                                       purchase=po)
        for line in po.order_line.filtered(lambda l: not l.display_type and l.product_id):
            units = Outbox
            for uom in (line.product_uom | line.product_id.uom_po_id):
                if not self._ti_master_known('unit', uom):
                    units |= Outbox._ti_queue(self, 'unit', uom, name=_('Unit %s', uom.name), document=document,
                                              purchase=po)
            needed |= units
            if not self._ti_master_known('stock_item', line.product_id):
                needed |= Outbox._ti_queue(self, 'stock_item', line.product_id,
                                           name=_('Item %s', line.product_id.display_name), document=document,
                                           purchase=po, depends=units)
        return needed
