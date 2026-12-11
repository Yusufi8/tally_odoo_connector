"""Tally Link: the helper on the PC where TallyPrime is open (plan of 10 Dec 2026, D1A).

It only carries messages. Every few seconds it asks Odoo for the connection's waiting requests (JSON-RPC,
signed in with its own login and API key), posts each one to Tally's XML server on this PC
(http://localhost:9000), and gives Tally's reply back to Odoo. All the rules stay in Odoo; Tally's port
stays closed to the office network. Standard Python 3.8+ only, nothing to install.

    python tally_link.py tally_link.ini            run (Ctrl+C stops)
    python tally_link.py tally_link.ini --check    check Odoo and Tally once, then stop
"""
import argparse
import configparser
import json
import logging
import logging.handlers
import os
import sys
import time
import urllib.error
import urllib.request

_log = logging.getLogger('tally_link')


class OdooError(Exception):
    pass


class Odoo:
    def __init__(self, url, db, login, api_key, timeout=60):
        self.url = url.rstrip('/') + '/jsonrpc'
        self.db, self.login, self.api_key, self.timeout = db, login, api_key, timeout
        self.uid = None

    def _call(self, service, method, *args):
        payload = json.dumps({'jsonrpc': '2.0', 'method': 'call', 'id': int(time.time() * 1000),
                              'params': {'service': service, 'method': method, 'args': args}}).encode('utf-8')
        request = urllib.request.Request(self.url, data=payload, headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            answer = json.loads(response.read().decode('utf-8'))
        if answer.get('error'):
            data = answer['error'].get('data') or {}
            raise OdooError(data.get('message') or answer['error'].get('message') or 'Odoo error')
        return answer.get('result')

    def sign_in(self):
        self.uid = self._call('common', 'authenticate', self.db, self.login, self.api_key, {})
        if not self.uid:
            raise OdooError('Odoo refused the login %s (check the login and the API key)' % self.login)
        return self.uid

    def execute(self, model, method, *args):
        if not self.uid:
            self.sign_in()
        return self._call('object', 'execute_kw', self.db, self.uid, self.api_key, model, method, list(args))


def post_to_tally(tally_url, xml, timeout):
    """Tally's reply as text (UTF-16 when it sends a byte order mark, else UTF-8)."""
    request = urllib.request.Request(tally_url, data=xml.encode('utf-8'),
                                     headers={'Content-Type': 'text/xml; charset=utf-8'})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read()
    if raw[:2] in (b'\xff\xfe', b'\xfe\xff'):
        return raw.decode('utf-16')
    return raw.decode('utf-8', errors='replace')


def run_once(odoo, connection_id, tally_url, tally_timeout):
    """Take the waiting requests, ask Tally, give the replies back. Returns how many were carried."""
    work = odoo.execute('ti.tally.connection', 'link_take_jobs', connection_id)
    carried = 0
    for job in work.get('jobs') or []:
        try:
            reply = post_to_tally(tally_url, job['xml'], tally_timeout)
        except (urllib.error.URLError, OSError) as exc:
            reason = getattr(exc, 'reason', exc)
            _log.warning('Tally did not answer (%s): %s', job.get('name'), reason)
            odoo.execute('ti.tally.connection', 'link_put_result', job['id'], False, str(reason))
            break        # Tally is closed: the others wait in Odoo
        odoo.execute('ti.tally.connection', 'link_put_result', job['id'], reply, False)
        carried += 1
        _log.info('Done: %s (%s bytes)', job.get('name'), len(reply))
    return carried


def load_config(path):
    parser = configparser.ConfigParser()
    if not parser.read(path, encoding='utf-8'):
        sys.exit('Cannot read %s' % path)
    section = parser['tally_link']
    return {
        'odoo_url': section.get('odoo_url'),
        'db': section.get('database'),
        'login': section.get('login'),
        'api_key': section.get('api_key') or os.environ.get('TALLY_LINK_API_KEY', ''),
        'connection_id': section.getint('connection_id'),
        'tally_url': section.get('tally_url', 'http://localhost:9000'),
        'poll_seconds': section.getint('poll_seconds', 15),
        'tally_timeout': section.getint('tally_timeout', 180),
        'log_file': section.get('log_file', ''),
    }


def setup_logging(log_file):
    handlers = [logging.StreamHandler()]
    if log_file:
        handlers.append(logging.handlers.RotatingFileHandler(log_file, maxBytes=2_000_000, backupCount=3,
                                                             encoding='utf-8'))
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s', handlers=handlers)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Tally Link: carries Odoo\'s requests to Tally on this PC.')
    parser.add_argument('config')
    parser.add_argument('--check', action='store_true', help='check Odoo and Tally once, then stop')
    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    setup_logging(cfg['log_file'])
    odoo = Odoo(cfg['odoo_url'], cfg['db'], cfg['login'], cfg['api_key'])
    if args.check:
        odoo.sign_in()
        _log.info('Odoo: signed in as %s (user %s)', cfg['login'], odoo.uid)
        try:
            post_to_tally(cfg['tally_url'], '<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export'
                          '</TALLYREQUEST><TYPE>Collection</TYPE><ID>TI Check</ID></HEADER><BODY><DESC><TDL>'
                          '<TDLMESSAGE><COLLECTION NAME="TI Check"><TYPE>Company</TYPE><FETCH>Name</FETCH>'
                          '</COLLECTION></TDLMESSAGE></TDL></DESC></BODY></ENVELOPE>', 30)
            _log.info('Tally: answering at %s', cfg['tally_url'])
        except (urllib.error.URLError, OSError) as exc:
            _log.error('Tally: no answer at %s (%s). Is Tally open, with its XML server on port 9000?',
                       cfg['tally_url'], getattr(exc, 'reason', exc))
            return 1
        return 0
    _log.info('Tally Link started: Odoo %s (%s), connection %s, Tally %s', cfg['odoo_url'], cfg['db'],
              cfg['connection_id'], cfg['tally_url'])
    pause = cfg['poll_seconds']
    while True:
        try:
            carried = run_once(odoo, cfg['connection_id'], cfg['tally_url'], cfg['tally_timeout'])
            pause = 1 if carried else cfg['poll_seconds']        # more may follow at once
        except OdooError as exc:
            _log.error('Odoo: %s', exc)
            odoo.uid = None
            pause = 60
        except (urllib.error.URLError, OSError) as exc:
            _log.warning('Odoo not reachable: %s', getattr(exc, 'reason', exc))
            pause = 60
        except KeyboardInterrupt:
            _log.info('Stopped.')
            return 0
        try:
            time.sleep(pause)
        except KeyboardInterrupt:
            _log.info('Stopped.')
            return 0


if __name__ == '__main__':
    sys.exit(main())
