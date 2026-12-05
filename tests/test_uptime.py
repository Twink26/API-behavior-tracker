"""Uptime checks: the tracker requests a URL itself and notices when it goes down / comes back."""
import json
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import app as app_module
from app import (APIRequest, UptimeCheck, UptimeEvent, app, db, flush_logs, probe_url,
                 run_uptime_checks)
from tests.conftest import AUTH_HEADERS

ADMIN = {'Authorization': 'Bearer test-admin'}


@pytest.fixture(autouse=True)
def admin_and_clean(client, monkeypatch):
    monkeypatch.setattr(app_module, 'ADMIN_TOKEN', 'test-admin')
    _wipe()
    yield
    _wipe()


def _wipe():
    with app.app_context():
        UptimeEvent.query.delete()
        UptimeCheck.query.delete()
        db.session.commit()


class _Server:
    """Local HTTP server. .status is what it answers; .hits counts requests (by method)."""

    def __init__(self):
        outer = self
        self.status = 200
        self.hits = []
        self.received = []  # JSON bodies POSTed (when used as a webhook)

        class Handler(BaseHTTPRequestHandler):
            def _answer(self):
                outer.hits.append((self.command, self.path, self.headers.get('User-Agent')))
                self.send_response(outer.status)
                self.send_header('Content-Length', '0')
                self.end_headers()

            do_GET = do_HEAD = _answer

            def do_POST(self):
                body = self.rfile.read(int(self.headers['Content-Length']))
                outer.received.append(json.loads(body))
                self.send_response(200)
                self.send_header('Content-Length', '0')
                self.end_headers()

            def log_message(self, *args):
                pass

        self.httpd = HTTPServer(('127.0.0.1', 0), Handler)
        self.base = f'http://127.0.0.1:{self.httpd.server_port}'
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()


@pytest.fixture
def api():
    server = _Server()
    yield server
    server.httpd.shutdown()


@pytest.fixture
def hook():
    server = _Server()
    yield server
    server.httpd.shutdown()


DEAD_URL = 'http://127.0.0.1:9/health'  # nothing listens on the discard port


def create(client, **body):
    body.setdefault('name', 'Shop health')
    resp = client.post('/api/uptime', json=body, headers=ADMIN)
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()


def listed(client, check_id):
    checks = client.get('/api/uptime', headers=AUTH_HEADERS).get_json()['checks']
    return next(c for c in checks if c['id'] == check_id)


def run(now=None):
    """Force every check now; returns the events."""
    return run_uptime_checks(now=now, force=True)[1]


# --- probe ------------------------------------------------------------------------

def test_probe_up_down_and_unreachable(api):
    ok = probe_url(api.base + '/health')
    assert ok['ok'] is True and ok['status_code'] == 200 and ok['error'] is None
    assert ok['latency_ms'] >= 0
    assert api.hits[-1] == ('GET', '/health', 'api-behavior-tracker-uptime')

    api.status = 503
    bad = probe_url(api.base + '/health')
    assert bad['ok'] is False and bad['status_code'] == 503 and bad['error'] == 'HTTP 503'

    dead = probe_url(DEAD_URL, timeout=2)
    assert dead['ok'] is False and dead['status_code'] is None and dead['error']


def test_probe_expected_status_and_head(api):
    api.status = 204
    assert probe_url(api.base, expected_status=204)['ok'] is True
    wrong = probe_url(api.base, expected_status=200)
    assert wrong['ok'] is False and wrong['error'] == 'HTTP 204 (expected 200)'
    probe_url(api.base + '/ping', method='HEAD')
    assert api.hits[-1][:2] == ('HEAD', '/ping')


# --- state machine -----------------------------------------------------------------

def test_down_after_n_failures_then_up_with_webhooks(client, api, hook):
    check = create(client, url=api.base + '/health', failures_before_alert=2,
                   webhook_url=hook.base + '/hook')
    assert check['state'] == 'unknown'
    t0 = datetime.now(timezone.utc)

    assert run(t0) == []                                   # first success: unknown -> up, no event
    assert listed(client, check['id'])['state'] == 'up'

    api.status = 500
    assert run(t0 + timedelta(minutes=1)) == []            # 1 failure: not down yet
    c = listed(client, check['id'])
    assert c['state'] == 'up' and c['consecutive_failures'] == 1 and c['last_error'] == 'HTTP 500'

    [down] = run(t0 + timedelta(minutes=2))                # 2nd failure in a row: down
    assert (down['state'], down['status_code'], down['delivered']) == ('down', 500, True)
    assert run(t0 + timedelta(minutes=3)) == []            # still down: no repeat
    assert client.get('/api/uptime', headers=AUTH_HEADERS).get_json()['down_count'] == 1

    api.status = 200
    [up] = run(t0 + timedelta(minutes=6))
    assert up['state'] == 'up' and up['down_seconds'] == 240
    assert listed(client, check['id'])['consecutive_failures'] == 0

    down_msg, up_msg = hook.received
    assert down_msg['text'] == (f'🔴 DOWN: Shop health ({api.base}/health). HTTP 500 '
                                '(2 failed checks in a row)')
    assert down_msg['content'] == down_msg['text'] and down_msg['uptime']['state'] == 'down'
    assert up_msg['text'].startswith(f'✅ UP: Shop health ({api.base}/health) is back after 4 min. HTTP 200 in ')
    assert up_msg['uptime']['down_seconds'] == 240


def test_a_single_blip_is_not_an_outage(client, api):
    create(client, url=api.base, failures_before_alert=3)
    run()
    for status in (500, 500, 200, 500, 500, 200):          # never 3 in a row
        api.status = status
        assert run() == []


def test_failures_before_alert_1_and_unreachable_host(client):
    check = create(client, url=DEAD_URL, failures_before_alert=1, timeout_seconds=2)
    [down] = run()
    assert down['state'] == 'down' and down['status_code'] is None and down['error']
    assert listed(client, check['id'])['last_status_code'] is None


def test_never_up_check_that_goes_down_is_reported(client, api):
    """unknown -> down must notify: a check created against a dead URL is an outage."""
    api.status = 502
    create(client, url=api.base, failures_before_alert=2)
    assert run() == []
    assert [e['state'] for e in run()] == ['down']


def test_failed_webhook_is_recorded(client, api, monkeypatch):
    monkeypatch.setattr(app_module, 'ALERT_WEBHOOK_TIMEOUT', 1)
    api.status = 500
    create(client, url=api.base, failures_before_alert=1,
           webhook_url='http://127.0.0.1:9/nothing-listens-here')
    [event] = run()
    assert event['delivered'] is False and event['delivery_error']
    stored = client.get('/api/uptime/events', headers=AUTH_HEADERS).get_json()['events'][0]
    assert stored['delivered'] is False and stored['check_name'] == 'Shop health'


# --- scheduling ----------------------------------------------------------------------

def test_checks_run_only_when_due(client, api):
    create(client, url=api.base, interval_seconds=60)
    t0 = datetime.now(timezone.utc)
    assert len(run_uptime_checks(now=t0)[0]) == 1          # never checked: due
    assert run_uptime_checks(now=t0 + timedelta(seconds=30))[0] == []
    assert len(run_uptime_checks(now=t0 + timedelta(seconds=58))[0]) == 1   # within the slack
    assert len(api.hits) == 2


def test_only_one_process_requests_a_due_check(client, api, monkeypatch):
    """If another process claimed the check first, this one must not request it again."""
    create(client, url=api.base, interval_seconds=60)
    real = app_module._claim_due_checks

    def other_process_claims_first(now, force):
        UptimeCheck.query.update({'last_checked_at': now}, synchronize_session=False)
        db.session.commit()
        return real(now, force)

    monkeypatch.setattr(app_module, '_claim_due_checks', other_process_claims_first)
    assert run_uptime_checks()[0] == []
    assert api.hits == []


def test_paused_checks_are_skipped_and_pausing_resets_state(client, api):
    api.status = 500
    check = create(client, url=api.base, failures_before_alert=1)
    assert [e['state'] for e in run()] == ['down']
    client.patch(f"/api/uptime/{check['id']}", json={'is_active': False}, headers=ADMIN)
    c = listed(client, check['id'])
    assert c['state'] == 'paused'
    hits = len(api.hits)
    assert run() == [] and len(api.hits) == hits
    client.patch(f"/api/uptime/{check['id']}", json={'is_active': True}, headers=ADMIN)
    assert [e['state'] for e in run()] == ['down']         # still down: notifies again


def test_changing_the_url_starts_over(client, api):
    api.status = 500
    check = create(client, url=api.base + '/old', failures_before_alert=1)
    run()
    resp = client.patch(f"/api/uptime/{check['id']}", json={'url': api.base + '/new'}, headers=ADMIN)
    body = resp.get_json()
    assert body['state'] == 'unknown' and body['consecutive_failures'] == 0
    assert body['last_checked_at'] is None                 # checked on the next tick


# --- API ----------------------------------------------------------------------------

def test_managing_needs_admin_and_reading_needs_analytics_key(client, api):
    for headers in ({}, AUTH_HEADERS):
        assert client.post('/api/uptime', json={'name': 'x', 'url': api.base},
                           headers=headers).status_code == 401
    check = create(client, url=api.base)
    assert client.patch(f"/api/uptime/{check['id']}", json={'name': 'y'}).status_code == 401
    assert client.delete(f"/api/uptime/{check['id']}").status_code == 401
    assert client.post('/api/uptime/check').status_code == 401
    assert client.get('/api/uptime').status_code == 401
    assert client.get('/api/uptime/events').status_code == 401


def test_secrets_in_urls_are_never_returned(client):
    check = create(client, url='https://user:pw@api.example.com:8443/health?token=SECRET',
                   webhook_url='https://hooks.slack.com/services/T/B/HOOKSECRET')
    listed_text = client.get('/api/uptime', headers=AUTH_HEADERS).get_data(as_text=True)
    for text in (listed_text, json.dumps(check)):
        assert 'SECRET' not in text and 'pw@' not in text
    assert check['url'] == 'https://api.example.com:8443/health'
    assert check['webhook_host'] == 'hooks.slack.com'


def test_defaults(client):
    check = create(client, url='https://api.example.com/health')
    assert (check['method'], check['expected_status'], check['interval_seconds'],
            check['timeout_seconds'], check['failures_before_alert'], check['is_active']) == \
        ('GET', None, 60, 10.0, 2, True)


@pytest.mark.parametrize('body, message', [
    ({'url': 'https://a.example'}, 'missing'),
    ({'name': 'x'}, 'missing'),
    ({'name': 'x', 'url': 'ftp://a.example'}, 'url'),
    ({'name': 'x', 'url': 'javascript:alert(1)'}, 'url'),
    ({'name': 'x', 'url': 'https://a.example', 'method': 'POST'}, 'method'),
    ({'name': 'x', 'url': 'https://a.example', 'expected_status': 99}, 'expected_status'),
    ({'name': 'x', 'url': 'https://a.example', 'interval_seconds': 10}, 'interval'),
    ({'name': 'x', 'url': 'https://a.example', 'timeout_seconds': 60}, 'timeout'),
    ({'name': 'x', 'url': 'https://a.example', 'failures_before_alert': 0}, 'failures'),
    ({'name': 'x', 'url': 'https://a.example', 'webhook_url': 'nope'}, 'webhook'),
    ({'name': 'x', 'url': 'https://a.example', 'colour': 'red'}, 'unknown'),
])
def test_invalid_checks_are_rejected(client, body, message):
    resp = client.post('/api/uptime', json=body, headers=ADMIN)
    assert resp.status_code == 400
    assert message in resp.get_json()['error']


def test_check_now_endpoint_returns_results_and_delete(client, api):
    api.status = 500
    check = create(client, url=api.base, failures_before_alert=1)
    body = client.post('/api/uptime/check', headers=ADMIN).get_json()
    assert [(r['check_id'], r['ok'], r['status_code']) for r in body['results']] == \
        [(check['id'], False, 500)]
    assert [e['state'] for e in body['events']] == ['down']
    assert client.delete(f"/api/uptime/{check['id']}", headers=ADMIN).status_code == 204
    assert client.delete(f"/api/uptime/{check['id']}", headers=ADMIN).status_code == 404
    assert client.get('/api/uptime/events', headers=AUTH_HEADERS).get_json()['events'] == []


def test_uptime_api_calls_are_not_logged(client, api):
    create(client, url=api.base)
    client.get('/api/uptime', headers=AUTH_HEADERS)
    flush_logs()
    with app.app_context():
        assert APIRequest.query.count() == 0
