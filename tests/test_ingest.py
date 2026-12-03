"""Project creation + /api/ingest."""
import pytest

import app as app_module
from app import APIRequest, Project, app, db, flush_logs
from tests.conftest import AUTH_HEADERS

ADMIN = {'Authorization': 'Bearer test-admin'}


@pytest.fixture(autouse=True)
def _admin_and_clean(client, monkeypatch):
    monkeypatch.setattr(app_module, 'ADMIN_TOKEN', 'test-admin')
    with app.app_context():
        APIRequest.query.delete()
        Project.query.delete()
        db.session.commit()


def _make_key(client, name='shop'):
    resp = client.post('/api/projects', json={'name': name}, headers=ADMIN)
    assert resp.status_code == 201
    return resp.get_json()['api_key']


def _event(**kw):
    ev = {'endpoint': '/orders/<id>', 'method': 'get', 'status_code': 200, 'latency_ms': 12.5}
    ev.update(kw)
    return ev


def _rows():
    with app.app_context():
        return APIRequest.query.all()


def test_create_project_requires_admin(client):
    assert client.post('/api/projects', json={'name': 'x'}).status_code == 401
    assert client.post('/api/projects', json={'name': 'x'},
                       headers={'Authorization': 'Bearer wrong'}).status_code == 401


def test_create_project_disabled_without_admin_token(client, monkeypatch):
    monkeypatch.setattr(app_module, 'ADMIN_TOKEN', '')
    assert client.post('/api/projects', json={'name': 'x'}, headers={'Authorization': 'Bearer '}).status_code == 401


def test_create_project_returns_key_and_stores_only_hash(client):
    key = _make_key(client)
    assert key.startswith('apt_')
    with app.app_context():
        p = Project.query.one()
        assert p.key_hash != key and key not in (p.key_hash, p.key_prefix)
        assert p.key_prefix == key[:8]


def test_create_project_validates_name(client):
    assert client.post('/api/projects', json={}, headers=ADMIN).status_code == 400
    assert client.post('/api/projects', json={'name': '  '}, headers=ADMIN).status_code == 400


def test_ingest_requires_valid_key(client):
    body = {'events': [_event()]}
    assert client.post('/api/ingest', json=body).status_code == 401
    assert client.post('/api/ingest', json=body, headers={'X-API-Key': 'apt_nope'}).status_code == 401


def test_ingest_stores_events_with_project_id(client):
    key = _make_key(client)
    resp = client.post('/api/ingest', headers={'X-API-Key': key}, json={'events': [
        _event(), _event(status_code=500, timestamp='2026-01-01T00:00:00Z', user_agent='curl')]})
    assert resp.status_code == 202
    assert resp.get_json()['accepted'] == 2
    flush_logs()
    rows = _rows()
    assert len(rows) == 2
    with app.app_context():
        pid = Project.query.one().id
    assert {r.project_id for r in rows} == {pid}
    assert {r.method for r in rows} == {'GET'}
    assert {r.status_code for r in rows} == {200, 500}


def test_ingest_request_itself_is_not_logged(client):
    key = _make_key(client)
    client.post('/api/ingest', headers={'X-API-Key': key}, json={'events': [_event()]})
    flush_logs()
    assert [r.endpoint for r in _rows()] == ['/orders/<id>']


def test_ingest_rejects_bad_events_but_keeps_good_ones(client):
    key = _make_key(client)
    bad = [
        'not an object',
        _event(endpoint=''),
        _event(method='FETCH'),
        _event(status_code=99),
        _event(status_code=True),
        _event(latency_ms=-1),
        _event(latency_ms=float('inf')),
        _event(timestamp='yesterday'),
        _event(timestamp='2999-01-01T00:00:00Z'),
    ]
    resp = client.post('/api/ingest', headers={'X-API-Key': key}, json={'events': bad + [_event()]})
    data = resp.get_json()
    assert resp.status_code == 202
    assert data['accepted'] == 1 and data['rejected'] == len(bad)
    assert [e['index'] for e in data['errors']] == list(range(len(bad)))
    flush_logs()
    assert len(_rows()) == 1


def test_ingest_malformed_body(client):
    key = _make_key(client)
    h = {'X-API-Key': key}
    assert client.post('/api/ingest', headers=h, data='nope').status_code == 400
    assert client.post('/api/ingest', headers=h, json={'events': []}).status_code == 400
    assert client.post('/api/ingest', headers=h, json=[_event()]).status_code == 400


def test_ingest_batch_too_large(client, monkeypatch):
    monkeypatch.setattr(app_module, 'INGEST_MAX_EVENTS', 2)
    key = _make_key(client)
    resp = client.post('/api/ingest', headers={'X-API-Key': key}, json={'events': [_event()] * 3})
    assert resp.status_code == 413


def test_ingest_queue_full_returns_503(client, monkeypatch):
    import queue
    key = _make_key(client)

    def _full(_item):
        raise queue.Full
    monkeypatch.setattr(app_module._log_queue, 'put_nowait', _full)
    resp = client.post('/api/ingest', headers={'X-API-Key': key}, json={'events': [_event()]})
    assert resp.status_code == 503
    assert resp.headers['Retry-After'] == '5'
    assert client.get('/api/analytics/logger-status', headers=AUTH_HEADERS).get_json()['dropped_count'] >= 1
