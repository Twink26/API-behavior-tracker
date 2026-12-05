"""Alert rules: CRUD + auth, evaluation (fire once / resolve), scoping, webhooks."""
import json
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import app as app_module
from app import AlertEvent, AlertRule, APIRequest, Project, app, db, evaluate_alerts, flush_logs
from tests.conftest import AUTH_HEADERS

ADMIN = {'Authorization': 'Bearer test-admin'}


@pytest.fixture(autouse=True)
def admin_and_clean(client, monkeypatch):
    monkeypatch.setattr(app_module, 'ADMIN_TOKEN', 'test-admin')
    with app.app_context():
        AlertEvent.query.delete()
        AlertRule.query.delete()
        db.session.commit()
    yield
    with app.app_context():
        AlertEvent.query.delete()
        AlertRule.query.delete()
        APIRequest.query.delete()
        Project.query.delete()
        db.session.commit()


@pytest.fixture
def hook():
    """A local webhook receiver; .received holds the JSON bodies, .status what it answers."""
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers['Content-Length']))
            received.append(json.loads(body))
            self.send_response(server.status)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(('127.0.0.1', 0), Handler)
    server.status = 200
    server.received = received
    server.url = f'http://127.0.0.1:{server.server_port}/hook'
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()


def traffic(ok=0, server_errors=0, client_errors=0, latency=10.0, project_id=None, ago_min=1):
    ts = datetime.now(timezone.utc) - timedelta(minutes=ago_min)
    with app.app_context():
        for status, n in ((200, ok), (500, server_errors), (404, client_errors)):
            for _ in range(n):
                db.session.add(APIRequest(endpoint='/x', method='GET', status_code=status,
                                          latency_ms=latency, timestamp=ts, project_id=project_id))
        db.session.commit()


def clear_traffic():
    with app.app_context():
        APIRequest.query.delete()
        db.session.commit()


def create(client, **body):
    body.setdefault('name', 'High 5xx')
    body.setdefault('metric', 'server_error_rate')
    body.setdefault('threshold', 5)
    body.setdefault('min_requests', 10)
    resp = client.post('/api/alerts', json=body, headers=ADMIN)
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()


def rule_state(client, rule_id):
    rules = client.get('/api/alerts', headers=AUTH_HEADERS).get_json()['rules']
    return next(r for r in rules if r['id'] == rule_id)


# --- auth & validation -------------------------------------------------------

def test_managing_alerts_needs_admin_token(client):
    assert client.post('/api/alerts', json={'name': 'x', 'metric': 'error_rate',
                                            'threshold': 1}).status_code == 401
    assert client.post('/api/alerts', json={'name': 'x', 'metric': 'error_rate', 'threshold': 1},
                       headers=AUTH_HEADERS).status_code == 401
    rule = create(client)
    assert client.patch(f"/api/alerts/{rule['id']}", json={'threshold': 9}).status_code == 401
    assert client.delete(f"/api/alerts/{rule['id']}").status_code == 401
    assert client.post('/api/alerts/check').status_code == 401


def test_reading_alerts_needs_analytics_key(client):
    assert client.get('/api/alerts').status_code == 401
    assert client.get('/api/alerts/events').status_code == 401


def test_webhook_url_is_never_returned(client):
    secret = 'https://hooks.slack.com/services/T000/B000/SECRET'
    rule = create(client, webhook_url=secret)
    listed = client.get('/api/alerts', headers=AUTH_HEADERS).get_data(as_text=True)
    assert 'SECRET' not in listed and 'SECRET' not in json.dumps(rule)
    assert rule['webhook_host'] == 'hooks.slack.com'


@pytest.mark.parametrize('body, message', [
    ({'metric': 'error_rate', 'threshold': 1}, 'missing'),
    ({'name': 'x', 'metric': 'cpu', 'threshold': 1}, 'metric'),
    ({'name': 'x', 'metric': 'error_rate', 'threshold': 150}, 'percentage'),
    ({'name': 'x', 'metric': 'error_rate', 'threshold': -1}, 'threshold'),
    ({'name': 'x', 'metric': 'error_rate', 'threshold': True}, 'threshold'),
    ({'name': 'x', 'metric': 'p95_latency', 'threshold': 500, 'window_minutes': 0}, 'window'),
    ({'name': 'x', 'metric': 'p95_latency', 'threshold': 500, 'min_requests': 1.5}, 'min_requests'),
    ({'name': 'x', 'metric': 'error_rate', 'threshold': 1, 'webhook_url': 'ftp://a/b'}, 'webhook'),
    ({'name': 'x', 'metric': 'error_rate', 'threshold': 1, 'webhook_url': 'javascript:alert(1)'}, 'webhook'),
    ({'name': 'x', 'metric': 'error_rate', 'threshold': 1, 'project': 'abc'}, 'project'),
    ({'name': 'x', 'metric': 'error_rate', 'threshold': 1, 'colour': 'red'}, 'unknown'),
])
def test_invalid_rules_are_rejected(client, body, message):
    resp = client.post('/api/alerts', json=body, headers=ADMIN)
    assert resp.status_code == 400
    assert message in resp.get_json()['error']


def test_rule_for_unknown_project_is_404(client):
    resp = client.post('/api/alerts', json={'name': 'x', 'metric': 'error_rate',
                                            'threshold': 1, 'project': '999999'}, headers=ADMIN)
    assert resp.status_code == 404


def test_patch_validates_threshold_against_existing_metric(client):
    rule = create(client)  # a rate
    resp = client.patch(f"/api/alerts/{rule['id']}", json={'threshold': 500}, headers=ADMIN)
    assert resp.status_code == 400
    resp = client.patch(f"/api/alerts/{rule['id']}",
                        json={'metric': 'p95_latency', 'threshold': 500}, headers=ADMIN)
    assert resp.status_code == 200 and resp.get_json()['threshold'] == 500


def test_alert_api_calls_are_not_logged(client):
    create(client)
    client.get('/api/alerts', headers=AUTH_HEADERS)
    client.get('/api/alerts/events', headers=AUTH_HEADERS)
    flush_logs()
    with app.app_context():
        assert APIRequest.query.count() == 0


# --- evaluation ----------------------------------------------------------------

def test_fires_once_then_resolves(client, hook):
    rule = create(client, webhook_url=hook.url)
    traffic(ok=18, server_errors=2)          # 10% 5xx > 5%
    first = evaluate_alerts()
    assert [(e['state'], e['value'], e['delivered']) for e in first] == [('firing', 10.0, True)]
    assert evaluate_alerts() == []          # still firing: no repeat notification
    assert rule_state(client, rule['id'])['state'] == 'firing'

    clear_traffic()
    traffic(ok=20)                           # 0% 5xx
    assert [e['state'] for e in evaluate_alerts()] == ['resolved']
    assert rule_state(client, rule['id'])['state'] == 'ok'

    assert [b['alert']['state'] for b in hook.received] == ['firing', 'resolved']
    fired = hook.received[0]
    assert fired['text'].startswith('🔴 FIRING: High 5xx (All traffic). 5xx rate 10% > 5%')
    assert fired['alert']['request_count'] == 20 and fired['content'] == fired['text']


def test_client_errors_do_not_trip_a_5xx_rule(client):
    create(client)
    traffic(ok=10, client_errors=10)        # 50% errors, all 4xx
    assert evaluate_alerts() == []


def test_too_little_traffic_does_not_change_state(client):
    rule = create(client, min_requests=10)
    traffic(ok=1, server_errors=4)          # 80% but only 5 requests
    assert evaluate_alerts() == []
    r = rule_state(client, rule['id'])
    assert r['state'] == 'ok' and r['last_value'] is None and r['last_request_count'] == 5


def test_only_traffic_inside_the_window_counts(client):
    create(client, window_minutes=5)
    traffic(ok=10, server_errors=10, ago_min=30)   # old incident
    traffic(ok=20)
    assert evaluate_alerts() == []


def test_project_scope(client):
    with app.app_context():
        shop = Project(name='shop', key_prefix='apt_shop', key_hash='h1')
        blog = Project(name='blog', key_prefix='apt_blog', key_hash='h2')
        db.session.add_all([shop, blog])
        db.session.commit()
        shop_id, blog_id = shop.id, blog.id
    create(client, name='shop 5xx', project=str(shop_id))
    traffic(ok=20, project_id=shop_id)
    traffic(server_errors=20, project_id=blog_id)  # blog is on fire, shop is fine
    assert evaluate_alerts() == []
    traffic(server_errors=5, project_id=shop_id)
    events = evaluate_alerts()
    assert [(e['name'], e['value']) for e in events] == [('shop 5xx', 20.0)]


@pytest.mark.parametrize('metric, threshold, fires', [
    ('p95_latency', 999, True),   # 18x10ms + 2x1000ms: k = 19 * 0.95 = 18.05 -> 1000ms
    ('p95_latency', 1000, False),
    ('avg_latency', 100, True),   # avg = (180 + 2000) / 20 = 109ms
    ('avg_latency', 110, False),
    ('error_rate', 9.99, True),   # 2 / 20 = 10%
    ('error_rate', 10, False),    # must be above, not equal
])
def test_latency_and_error_rate_metrics(client, metric, threshold, fires):
    create(client, metric=metric, threshold=threshold)
    traffic(ok=18)
    traffic(server_errors=2, latency=1000.0)
    assert bool(evaluate_alerts()) is fires


def test_pause_resets_state_so_resume_notifies_again(client):
    rule = create(client)
    traffic(ok=10, server_errors=10)
    assert len(evaluate_alerts()) == 1
    client.patch(f"/api/alerts/{rule['id']}", json={'is_active': False}, headers=ADMIN)
    assert rule_state(client, rule['id'])['state'] == 'paused'
    assert evaluate_alerts() == []          # paused rules are skipped
    client.patch(f"/api/alerts/{rule['id']}", json={'is_active': True}, headers=ADMIN)
    assert [e['state'] for e in evaluate_alerts()] == ['firing']


def test_only_one_process_records_a_state_change(client, monkeypatch):
    """If another process claims the change first, this one must not notify again."""
    rule = create(client)
    traffic(ok=10, server_errors=10)
    real = app_module._alert_measure

    def measure_while_other_process_wins(r, now):
        result = real(r, now)
        AlertRule.query.filter_by(id=r.id).update({'state': 'firing'}, synchronize_session=False)
        return result

    monkeypatch.setattr(app_module, '_alert_measure', measure_while_other_process_wins)
    assert evaluate_alerts() == []
    with app.app_context():
        assert AlertEvent.query.count() == 0
        assert db.session.get(AlertRule, rule['id']).state == 'firing'


def test_failed_webhook_is_recorded(client, hook):
    hook.status = 500
    create(client, webhook_url=hook.url)
    traffic(ok=10, server_errors=10)
    [event] = evaluate_alerts()
    assert event['delivered'] is False and event['delivery_error'] == 'HTTP 500'
    stored = client.get('/api/alerts/events', headers=AUTH_HEADERS).get_json()['events'][0]
    assert stored['delivered'] is False and stored['delivery_error'] == 'HTTP 500'


def test_unreachable_webhook_does_not_break_checks(client, monkeypatch):
    monkeypatch.setattr(app_module, 'ALERT_WEBHOOK_TIMEOUT', 1)
    create(client, webhook_url='http://127.0.0.1:9/nothing-listens-here')
    traffic(ok=10, server_errors=10)
    [event] = evaluate_alerts()
    assert event['delivered'] is False and event['delivery_error']


def test_rule_without_webhook_still_records_event(client):
    create(client)
    traffic(ok=10, server_errors=10)
    [event] = evaluate_alerts()
    assert 'delivered' not in event
    stored = client.get('/api/alerts/events', headers=AUTH_HEADERS).get_json()['events']
    assert stored[0]['delivered'] is None and stored[0]['rule_name'] == 'High 5xx'


def test_check_endpoint_and_delete(client):
    rule = create(client)
    traffic(ok=10, server_errors=10)
    resp = client.post('/api/alerts/check', headers=ADMIN)
    assert [e['state'] for e in resp.get_json()['events']] == ['firing']
    listed = client.get('/api/alerts', headers=AUTH_HEADERS).get_json()
    assert listed['firing_count'] == 1
    assert client.delete(f"/api/alerts/{rule['id']}", headers=ADMIN).status_code == 204
    assert client.delete(f"/api/alerts/{rule['id']}", headers=ADMIN).status_code == 404
    assert client.get('/api/alerts/events', headers=AUTH_HEADERS).get_json()['events'] == []


# --- no_traffic: fires when requests stop arriving ------------------------------

def quiet_rule(client, **body):
    body.setdefault('name', 'Shop went quiet')
    body.setdefault('metric', 'no_traffic')
    body.setdefault('threshold', 1)
    body.setdefault('window_minutes', 5)
    return create(client, **body)


def test_no_traffic_fires_when_requests_stop_and_resolves_when_they_return(client, hook):
    rule = quiet_rule(client, threshold=3, webhook_url=hook.url)
    assert rule['direction'] == 'below' and rule['unit'] == 'requests'
    traffic(ok=5)
    assert evaluate_alerts() == []                    # 5 >= 3: fine
    clear_traffic()
    traffic(ok=2)
    [fired] = evaluate_alerts()                       # 2 < 3
    assert (fired['state'], fired['value']) == ('firing', 2.0)
    assert evaluate_alerts() == []                    # no repeat while still quiet
    traffic(ok=1)
    [resolved] = evaluate_alerts()                    # 3 is not fewer than 3
    assert resolved['state'] == 'resolved'

    down, up = hook.received
    assert down['text'] == ('🔴 FIRING: Shop went quiet (All traffic). Only 2 requests in the last '
                            '5 min, expected at least 3 requests. The API may be down or no '
                            'longer reporting.')
    assert down['alert']['direction'] == 'below'
    assert up['text'] == '✅ RESOLVED: Shop went quiet (All traffic). Traffic is back: 3 requests in the last 5 min.'


def test_no_traffic_fires_on_zero_requests_and_ignores_min_requests(client):
    """Other metrics wait for min_requests; for this one, no traffic is the point."""
    quiet_rule(client, min_requests=50)
    [event] = evaluate_alerts()
    assert (event['state'], event['value'], event['request_count']) == ('firing', 0.0, 0)


def test_no_traffic_only_counts_the_window_and_the_scope(client):
    with app.app_context():
        shop = Project(name='shop', key_prefix='apt_shop', key_hash='h1')
        blog = Project(name='blog', key_prefix='apt_blog', key_hash='h2')
        db.session.add_all([shop, blog])
        db.session.commit()
        shop_id, blog_id = shop.id, blog.id
    quiet_rule(client, project=str(shop_id))
    traffic(ok=50, project_id=blog_id)               # other projects do not count
    traffic(ok=50, project_id=shop_id, ago_min=30)   # nor old traffic
    [event] = evaluate_alerts()
    assert event['state'] == 'firing'


def test_no_traffic_waits_while_the_project_is_deactivated(client):
    """A deactivated project is quiet on purpose: no alert, state is kept."""
    with app.app_context():
        shop = Project(name='shop', key_prefix='apt_shop', key_hash='h1', is_active=False)
        db.session.add(shop)
        db.session.commit()
        shop_id = shop.id
    rule = quiet_rule(client, project=str(shop_id))
    assert evaluate_alerts() == []
    r = rule_state(client, rule['id'])
    assert r['state'] == 'ok' and r['last_value'] is None


@pytest.mark.parametrize('threshold', [0, 0.5, 2.5])
def test_no_traffic_threshold_is_a_whole_number_of_at_least_one(client, threshold):
    resp = client.post('/api/alerts', headers=ADMIN, json={
        'name': 'x', 'metric': 'no_traffic', 'threshold': threshold})
    assert resp.status_code == 400 and 'no_traffic' in resp.get_json()['error']


def test_other_metrics_report_direction_above(client):
    assert create(client)['direction'] == 'above'
