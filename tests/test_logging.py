"""Request-logging behaviour."""
import queue
from unittest.mock import patch

from app import APIRequest, app, flush_logs, _log_queue


def _rows():
    """All logged rows in the current app context."""
    with app.app_context():
        return APIRequest.query.all()


def test_request_is_logged(client):
    """A normal route writes one row with endpoint, method, status, and latency > 0."""
    client.get('/api/requests')
    flush_logs()
    rows = _rows()
    assert len(rows) == 1
    row = rows[0]
    assert row.endpoint == '/api/requests'
    assert row.method == 'GET'
    assert row.status_code == 200
    assert row.latency_ms > 0


def test_health_is_not_logged(client):
    """GET /health must not create a log row."""
    client.get('/health')
    flush_logs()
    assert _rows() == []


def test_dashboard_and_analytics_not_logged(client):
    """GET /dashboard and /api/analytics/summary must not create log rows."""
    client.get('/dashboard')
    client.get('/api/analytics/summary')
    flush_logs()
    assert _rows() == []


def test_unknown_route_saved_as_unmatched(client):
    """Unknown URLs are stored as endpoint 'unmatched' with status 404."""
    response = client.get('/this-route-does-not-exist')
    flush_logs()
    assert response.status_code == 404
    rows = _rows()
    assert len(rows) == 1
    assert rows[0].endpoint == 'unmatched'
    assert rows[0].status_code == 404


def test_endpoint_is_normalized(client):
    """Different IDs for /users/<id> should store one template, not each raw path."""
    client.get('/users/1')
    client.get('/users/2')
    flush_logs()
    endpoints = {row.endpoint for row in _rows()}
    assert endpoints == {'/users/<id>'}


def test_request_is_saved_after_flush_logs(client):
    """flush_logs() writes the queued record to the database."""
    client.get('/users/1')
    flush_logs()
    rows = _rows()
    assert len(rows) == 1
    assert rows[0].endpoint == '/users/<id>'


def test_db_insert_failure_does_not_fail_request(client):
    """A failed DB log insert must not change the HTTP response."""
    with patch('app._write_batch', side_effect=RuntimeError('db down')):
        resp = client.get('/users/1')
        assert resp.status_code == 200
        flush_logs()  # swallows the insert error


def test_full_queue_drops_record(client):
    """A full queue drops the extra record; the request still returns 200."""
    original = _log_queue.put_nowait

    def _always_full(_item):
        raise queue.Full

    _log_queue.put_nowait = _always_full
    try:
        resp = client.get('/users/1')
        assert resp.status_code == 200
        status = client.get('/api/analytics/logger-status').get_json()
        assert status['dropped_count'] >= 1
    finally:
        _log_queue.put_nowait = original
