import base64
import logging
import time

from odoo import _, fields, models

from . import tally_xml as tx

_logger = logging.getLogger(__name__)

JOB_KINDS = [
    ('status', 'Check Tally'),
    ('vouchers', 'Read bills and payments'),
    ('voucher_ids', 'Check for deleted vouchers'),
    ('ledgers', 'Read vendors and customers'),
    ('master', 'Read a Tally list'),
    ('import', 'Send to Tally'),
    ('lookup', 'Read back from Tally'),
]


class TiTallyJob(models.Model):
    """One request to Tally and what came of it: the log in plain words (plan: "Log in plain words").
    A request only counts as done when Tally's reply could be read (problem 10)."""
    _name = 'ti.tally.job'
    _description = 'Request to Tally'
    _order = 'id desc'

    connection_id = fields.Many2one('ti.tally.connection', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='connection_id.company_id', store=True)
    kind = fields.Selection(JOB_KINDS, required=True)
    name = fields.Char(string='Request', required=True)
    request_xml = fields.Text(string='Request Sent')
    params = fields.Json()
    state = fields.Selection([('pending', 'Waiting to be sent'), ('sent', 'With Tally'), ('done', 'Done'),
                              ('failed', 'Failed')], default='pending', required=True, index=True)
    attempts = fields.Integer(default=0)
    sent_at = fields.Datetime(string='Sent')
    done_at = fields.Datetime(string='Answered')
    seconds = fields.Float(string='Seconds to Process', digits=(16, 1))
    reply_size = fields.Integer(string='Reply Size (bytes)')
    result = fields.Char(string='Result')
    error = fields.Text(string='Why It Failed')

    def _ti_mark_sent(self):
        self.write({'state': 'sent', 'sent_at': fields.Datetime.now(), 'attempts': self.attempts + 1})

    def _ti_retry_or_fail(self, reason, keep_pending=False):
        """Back to the queue for another try, or failed after MAX_ATTEMPTS (Tally closed: keep waiting)."""
        from .tally_connection import MAX_ATTEMPTS
        for job in self:
            if keep_pending or job.attempts < MAX_ATTEMPTS:
                job.write({'state': 'pending', 'error': reason})
            else:
                job.write({'state': 'failed', 'error': reason, 'done_at': fields.Datetime.now()})

    def _ti_take_reply(self, reply):
        """Read Tally's reply and act on it. A refused or unreadable reply fails the request with Tally's
        reason; the connection shows it."""
        self.ensure_one()
        conn = self.connection_id
        started = time.time()
        if conn.keep_replies:
            self.env['ir.attachment'].sudo().create({
                'name': 'tally_reply_%s_%s.xml' % (self.kind, self.id), 'res_model': self._name, 'res_id': self.id,
                'datas': base64.b64encode((reply or '').encode('utf-8')), 'mimetype': 'text/xml'})
        try:
            root = tx.parse_reply(reply)
            with self.env.cr.savepoint():
                result = getattr(self, '_ti_process_%s' % self.kind)(root)
        except tx.TallyError as exc:
            message = str(exc)
            if self.kind == 'import':       # Tally refused what Odoo sent: the entry says why, the link is fine
                outbox = self.env['ti.tally.outbox'].sudo().browse((self.params or {}).get('outbox_id')).exists()
                reason = message.replace('Tally refused the request: ', '')
                outbox._ti_refused(reason)
                self.write({'state': 'failed', 'error': reason, 'done_at': fields.Datetime.now(),
                            'reply_size': len(reply or '')})
                conn.write({'last_tally_ok': fields.Datetime.now()})
                return False
            wrong_company = 'svcurrentcompany' in message.lower()
            conn.write({'link_state': 'wrong_company' if wrong_company else 'error', 'last_message': message})
            self.write({'state': 'failed', 'error': message, 'done_at': fields.Datetime.now(),
                        'reply_size': len(reply or '')})
            return False
        except Exception as exc:        # a fault in Odoo's reading: kept on the request, the cycle goes on
            _logger.exception('Reading Tally reply %s failed', self.id)
            self.write({'state': 'failed', 'error': _('Odoo could not process the reply: %s', exc),
                        'done_at': fields.Datetime.now(), 'reply_size': len(reply or '')})
            conn.write({'link_state': 'error', 'last_message': _('Odoo could not process Tally\'s reply: %s', exc)})
            return False
        now = fields.Datetime.now()
        self.write({'state': 'done', 'done_at': now, 'result': result, 'error': False,
                    'reply_size': len(reply or ''), 'seconds': time.time() - started})
        values = {'last_tally_ok': now}
        if self.kind != 'status' and conn.link_state in ('new', 'tally_closed', 'error', 'helper_silent'):
            values['link_state'] = 'ok'
        conn.write(values)
        return True

    # ------------------------------------------------------------------
    # What each reply does
    # ------------------------------------------------------------------
    def _ti_process_status(self, root):
        conn = self.connection_id
        companies = [tx.read_company(el) for el in tx.collection_objects(root, 'COMPANY')]
        wanted = (conn.tally_company or '').strip().casefold()
        found = [c for c in companies if c['name'].strip().casefold() == wanted]
        if not found:
            names = ', '.join(c['name'] for c in companies) or _('no company')
            conn.write({'link_state': 'wrong_company', 'last_message': _(
                'Tally is open with: %(names)s. Open "%(want)s" in Tally; nothing is read until then.',
                names=names, want=conn.tally_company)})
            return _('"%s" is not open in Tally', conn.tally_company)
        company = found[0]
        if conn.tally_company_guid and company['guid'] and company['guid'] != conn.tally_company_guid:
            conn.write({'link_state': 'wrong_company', 'last_message': _(
                'A company named "%(name)s" is open, but it is not the one this connection is locked to '
                '(Tally ID %(got)s, expected %(want)s). Nothing is read.',
                name=company['name'], got=company['guid'], want=conn.tally_company_guid)})
            return _('Another company with the same name is open')
        values = {'link_state': 'ok', 'tally_alt_vch_id': company['alt_vch_id'],
                  'tally_alt_mst_id': company['alt_mst_id'], 'tally_books_from': company['books_from'],
                  'last_message': _('Connected to "%s".', company['name'])}
        if not conn.tally_company_guid and company['guid']:
            values['tally_company_guid'] = company['guid']
        conn.write(values)
        queued = []
        if not company['alt_mst_id'] or company['alt_mst_id'] > conn.ledger_alter_id:
            conn._ti_queue('ledgers', tx.ledgers_request(conn.tally_company, conn.ledger_alter_id),
                           _('Read vendors and customers changed after %s', conn.ledger_alter_id),
                           params={'alter_from': conn.ledger_alter_id})
            queued.append(_('vendors and customers'))
        if not company['alt_vch_id'] or company['alt_vch_id'] > conn.vch_alter_id:
            conn._ti_queue_vouchers()
            queued.append(_('vouchers'))
        if queued:
            return _('Changes in Tally: reading %s', _(' and ').join(queued))
        return _('Nothing changed in Tally')

    def _ti_process_vouchers(self, root):
        conn = self.connection_id
        params = self.params or {}
        Voucher = self.env['ti.tally.voucher'].sudo()
        counts = {}
        top = conn.vch_alter_id
        known = set(Voucher.search([('connection_id', '=', conn.id)]).mapped('guid'))
        for el in tx.collection_objects(root, 'VOUCHER'):
            data = tx.read_voucher(el)
            if not data['guid']:
                continue
            top = max(top, data['alter_id'])
            # TallyPrime ignores the period of a Voucher collection: Odoo keeps to Read From itself
            if conn.start_date and data['date'] and data['date'] < conn.start_date and data['guid'] not in known:
                continue
            voucher = Voucher._ti_upsert(conn, data)
            if voucher:
                counts[voucher.state] = counts.get(voucher.state, 0) + 1
        alter_to = params.get('alter_to')
        if alter_to and not params.get('gap'):
            top = max(top, alter_to)
        conn.vch_alter_id = max(conn.vch_alter_id, top)
        if conn.tally_alt_vch_id and conn.vch_alter_id < conn.tally_alt_vch_id and not params.get('gap'):
            conn._ti_queue_vouchers()
        labels = dict(Voucher._fields['state']._description_selection(self.env))
        if not counts:
            return _('No changed bills or payments')
        return ', '.join('%s: %s' % (labels.get(state, state), n) for state, n in sorted(counts.items()))

    def _ti_process_voucher_ids(self, root):
        conn = self.connection_id
        in_tally = {}
        for el in tx.collection_objects(root, 'VOUCHER'):
            guid, vdate = tx.text(el, 'GUID'), tx.to_date(tx.text(el, 'DATE'))
            if guid and not (conn.start_date and vdate and vdate < conn.start_date):
                in_tally[guid] = tx.to_int(tx.text(el, 'ALTERID'))
        Voucher = self.env['ti.tally.voucher'].sudo()
        ours = Voucher.search([('connection_id', '=', conn.id), ('state', '!=', 'removed'),
                               ('date', '>=', conn.start_date)])
        gone = ours.filtered(lambda v: v.guid not in in_tally)
        for voucher in gone:
            voucher._ti_remove(_('Deleted in Tally'))
        known = {v.guid: v.alter_id for v in Voucher.search([('connection_id', '=', conn.id)])}
        # missed: changes the watch has passed (up to what Odoo read) yet Odoo does not have; newer ones are on their way
        missing = [alter for guid, alter in in_tally.items()
                   if known.get(guid, -1) < alter and alter <= conn.vch_alter_id]
        if missing:
            date_from, date_to = conn._ti_read_period()
            low, high = min(missing) - 1, max(missing)
            conn._ti_queue('vouchers', tx.vouchers_request(conn.tally_company, low, high, date_from, date_to),
                           _('Read %s vouchers the change watch missed', len(missing)),
                           params={'alter_from': low, 'alter_to': high, 'gap': True})
        conn.last_ids_check = fields.Date.context_today(conn)
        return _('%(n)s vouchers in Tally; %(gone)s deleted there; %(missing)s to read again',
                 n=len(in_tally), gone=len(gone), missing=len(missing))

    def _ti_process_ledgers(self, root):
        conn = self.connection_id
        rows = [tx.read_ledger(el) for el in tx.collection_objects(root, 'LEDGER')]
        result = self.env['ti.tally.ledger'].sudo()._ti_take(conn, rows)
        top = max([conn.ledger_alter_id, conn.tally_alt_mst_id] + [r['alter_id'] for r in rows])
        conn.ledger_alter_id = top
        return result

    def _ti_process_master(self, root):
        conn = self.connection_id
        kind = (self.params or {}).get('kind')
        object_type = tx.MASTER_REQUESTS[kind][0]
        rows = [tx.read_master(el) for el in tx.collection_objects(root, object_type)]
        return self.env['ti.tally.master'].sudo()._ti_take(conn, kind, rows)

    def _ti_process_import(self, root):
        """Tally's answer to what Odoo sent: saved (created or altered) or not."""
        outbox = self.env['ti.tally.outbox'].sudo().browse((self.params or {}).get('outbox_id')).exists()
        result = tx.read_import_result(root)
        if result['created'] + result['altered'] + result['cancelled'] >= 1:
            outbox._ti_accepted(result)
            self.connection_id._ti_dispatch_outbox()      # what waited for it may go now
            return _('Saved in Tally (created %(c)s, altered %(a)s)', c=result['created'], a=result['altered'])
        reason = _('Tally did not save it (%(e)s errors, %(x)s exceptions) and gave no reason.',
                   e=result['errors'], x=result['exceptions'])
        outbox._ti_refused(reason)
        return reason

    def _ti_process_lookup(self, root):
        """The voucher Odoo just created, read back: its Tally ID and number go on the link, and an order Tally
        numbered gets that number as its PO No. (TIPL)."""
        conn = self.connection_id
        outbox = self.env['ti.tally.outbox'].sudo().browse((self.params or {}).get('outbox_id')).exists()
        found = tx.collection_objects(root, 'VOUCHER')
        if not outbox or not found:
            return _('Not found in Tally')
        el = found[0]
        number, guid = tx.text(el, 'VOUCHERNUMBER'), tx.text(el, 'GUID')
        record = outbox._ti_record()
        values = {'tally_name': number, 'tally_guid': guid, 'tally_master_id': tx.to_int(tx.text(el, 'MASTERID')),
                  'tally_date': tx.to_date(tx.text(el, 'DATE'))}
        if outbox.kind == 'purchase_order':
            values['tally_order_no'] = outbox.order_no or number
        self.env['ti.tally.link'].sudo()._ti_set(conn, outbox.kind, record, **values)
        outbox.tally_name = number
        if outbox.kind == 'purchase_order' and number and not record.partner_ref:
            record.with_context(ti_tally_import=True).partner_ref = number
            record.message_post(body=_('Tally numbered this order %s (PO No. (TIPL)).', number))
        conn._ti_dispatch_outbox()          # its Receipt Notes may go now
        return _('%(what)s is No. %(no)s in Tally', what=record.display_name, no=number)
