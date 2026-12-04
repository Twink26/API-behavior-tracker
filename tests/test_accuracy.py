"""Accuracy: every number the analytics API reports, checked against hand-computed values.

Dataset (all inside the last hour):
  GET  /a  latencies 10, 20, 30, 40, 100   statuses 200, 200, 404, 500, 200
  POST /b  latencies 5, 5                  statuses 201, 503

  total 7 | errors (>=400) 3 -> 42.86% | server errors (5xx) 2 -> 28.57%
  avg latency 210 / 7 = 30.0
  overall p95: sorted [5,5,10,20,30,40,100], k = 6 * 0.95 = 5.7 -> 40 + 0.7 * 60 = 82.0
  /a p50 = 30.0, p95: k = 4 * 0.95 = 3.8 -> 40 + 0.8 * 60 = 88.0
"""
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

import app as app_module
from app import APIRequest, app, db, flush_logs
from tests.conftest import AUTH_HEADERS

ROWS = [
    ('/a', 'GET', 200, 10.0), ('/a', 'GET', 200, 20.0), ('/a', 'GET', 404, 30.0),
    ('/a', 'GET', 500, 40.0), ('/a', 'GET', 200, 100.0),
    ('/b', 'POST', 201, 5.0), ('/b', 'POST', 503, 5.0),
]


@pytest.fixture
def golden(client):
    now = datetime.now(timezone.utc) - timedelta(minutes=10)
    with app.app_context():
        for i, (endpoint, method, status, latency) in enumerate(ROWS):
            db.session.add(APIRequest(endpoint=endpoint, method=method, status_code=status,
                                      latency_ms=latency, timestamp=now + timedelta(seconds=i)))
        db.session.commit()


def _get(client, path):
    resp = client.get(path, headers=AUTH_HEADERS)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    return resp.get_json()


def test_summary_is_exact(client, golden):
    s = _get(client, '/api/analytics/summary?hours=1')['summary']
    assert s == {
        'total_requests': 7,
        'error_count': 3,
        'error_rate_percent': 42.86,
        'client_error_count': 1,
        'server_error_count': 2,
        'server_error_rate_percent': 28.57,
        'avg_latency_ms': 30.0,
        'unique_endpoints': 2,
        'p95_latency': 82.0,
    }


def test_response_times_are_exact(client, golden):
    rows = {(r['endpoint'], r['method']): r
            for r in _get(client, '/api/analytics/response-times?hours=1')['results']}
    a = rows[('/a', 'GET')]
    assert (a['avg_latency_ms'], a['min_latency_ms'], a['max_latency_ms']) == (40.0, 10.0, 100.0)
    assert (a['p50_latency'], a['p95_latency'], a['request_count']) == (30.0, 88.0, 5)
    b = rows[('/b', 'POST')]
    assert (b['avg_latency_ms'], b['p50_latency'], b['p95_latency']) == (5.0, 5.0, 5.0)


def test_error_rates_split_client_and_server(client, golden):
    rows = _get(client, '/api/analytics/error-rates?hours=1')['results']
    assert [(r['endpoint'], r['total_requests'], r['error_count'], r['server_error_count'],
             r['error_rate_percent']) for r in rows] == [
        ('/b', 2, 1, 1, 50.0),
        ('/a', 5, 2, 1, 40.0),
    ]


def test_most_used_is_exact(client, golden):
    rows = _get(client, '/api/analytics/most-used?hours=1')['results']
    assert [(r['endpoint'], r['request_count']) for r in rows] == [('/a', 5), ('/b', 2)]


def test_timeseries_reconciles_with_summary(client, golden):
    for hours in (1, 24, 168):
        rows = _get(client, f'/api/analytics/timeseries?hours={hours}')['results']
        assert sum(r['total'] for r in rows) == 7
        assert sum(r['errors'] for r in rows) == 3
        assert sum(r['server_errors'] for r in rows) == 2


def test_browser_noise_is_not_logged_as_errors(client):
    for path in ('/favicon.ico', '/robots.txt', '/apple-touch-icon.png',
                 '/apple-touch-icon-precomposed.png', '/.well-known/security.txt'):
        client.get(path)
    client.get('/no-such-page')  # a real 404 is still tracked
    flush_logs()
    with app.app_context():
        assert [(r.endpoint, r.status_code) for r in APIRequest.query.all()] == [('unmatched', 404)]


def test_first_request_latency_excludes_table_setup(client):
    """Creating tables on the first request must not be billed to that request."""
    def slow_create_all():
        time.sleep(0.3)
    with patch.object(app_module, '_db_initialized', False), \
            patch.object(app_module.db, 'create_all', slow_create_all):
        client.get('/users/1')
    flush_logs()
    with app.app_context():
        assert APIRequest.query.one().latency_ms < 250


def _record():
    return {'endpoint': '/r', 'method': 'GET', 'status_code': 200, 'latency_ms': 1.0,
            'timestamp': datetime.now(timezone.utc), 'ip_address': None, 'user_agent': None}


def _wait_for(check, seconds=3):
    """The background log worker may also be retrying, so wait for the outcome."""
    deadline = time.time() + seconds
    while not check() and time.time() < deadline:
        flush_logs()
        time.sleep(0.05)
    return check()


def test_failed_write_is_retried(client):
    """A transient DB error must not lose the batch."""
    real = app_module._write_batch
    calls = []

    def flaky(records):
        calls.append(len(records))
        if len(calls) == 1:
            raise RuntimeError('db blip')
        real(records)

    def written():
        with app.app_context():
            return APIRequest.query.count() == 1

    with patch.object(app_module, '_write_batch', flaky):
        assert app_module._write_or_retry([_record()]) is False  # kept for retry
        assert _wait_for(written)
    assert app_module._dropped_count == 0


def test_permanently_failed_write_is_counted_as_dropped(client):
    with patch.object(app_module, '_write_batch', side_effect=RuntimeError('db down')):
        app_module._write_or_retry([_record()])
        assert _wait_for(lambda: app_module._dropped_count == 1)
    status = _get(client, '/api/analytics/logger-status')
    assert status['dropped_count'] == 1
    assert status['queue_size'] == 0


def test_postgres_buckets_do_not_depend_on_session_timezone():
    """The Postgres bucket must be built on epoch seconds, not timezone-dependent date_trunc."""
    from sqlalchemy.dialects import postgresql
    for hours, step in ((24, 300), (168, 3600)):
        sql = str(app_module._pg_bucket_column(hours).compile(
            dialect=postgresql.dialect(), compile_kwargs={'literal_binds': True}))
        assert 'date_trunc' not in sql
        assert 'EXTRACT(epoch FROM api_requests.timestamp)' in sql
        assert sql.startswith('to_timestamp(floor(') and sql.endswith(f') * {step})')


def test_postgres_scheme_alias_is_accepted(monkeypatch):
    """Some hosts give postgres://, which SQLAlchemy rejects; it must become postgresql://."""
    monkeypatch.setenv('DATABASE_URL', 'postgres://u:p@db.example:5432/x')
    assert app_module._database_url() == 'postgresql://u:p@db.example:5432/x'
    monkeypatch.setenv('DATABASE_URL', 'postgresql://u:p@h/x')
    assert app_module._database_url() == 'postgresql://u:p@h/x'
