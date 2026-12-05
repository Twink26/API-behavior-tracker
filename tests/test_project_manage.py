"""Managing projects: rename, deactivate/reactivate, rotate the key, delete."""
from datetime import datetime, timedelta, timezone

import pytest

import app as app_module
from app import (AlertEvent, AlertRule, APIRequest, Project, _write_batch, app, db,
                 flush_logs)
from tests.conftest import AUTH_HEADERS

ADMIN = {'Authorization': 'Bearer test-admin'}


@pytest.fixture(autouse=True)
def _admin_and_clean(client, monkeypatch):
    monkeypatch.setattr(app_module, 'ADMIN_TOKEN', 'test-admin')
    _wipe()
    yield
    _wipe()


def _wipe():
    with app.app_context():
        AlertEvent.query.delete()
        AlertRule.query.delete()
        APIRequest.query.delete()
        Project.query.delete()
        db.session.commit()


def _create(client, name='shop'):
    resp = client.post('/api/projects', json={'name': name}, headers=ADMIN)
    assert resp.status_code == 201
    return resp.get_json()


def _ingest(client, key, n=1):
    events = [{'endpoint': '/x', 'method': 'GET', 'status_code': 200, 'latency_ms': 1}] * n
    return client.post('/api/ingest', json={'events': events}, headers={'X-API-Key': key})


def _listed(client, project_id):
    rows = client.get('/api/projects', headers=AUTH_HEADERS).get_json()['projects']
    return next(p for p in rows if p['id'] == project_id)


# --- auth --------------------------------------------------------------------

def test_management_needs_admin_token(client):
    p = _create(client)
    for headers in ({}, AUTH_HEADERS, {'Authorization': 'Bearer wrong'}):
        assert client.patch(f"/api/projects/{p['id']}", json={'name': 'x'},
                            headers=headers).status_code == 401
        assert client.post(f"/api/projects/{p['id']}/rotate-key", headers=headers).status_code == 401
        assert client.delete(f"/api/projects/{p['id']}", headers=headers).status_code == 401


def test_unknown_project_is_404(client):
    assert client.patch('/api/projects/999999', json={'name': 'x'}, headers=ADMIN).status_code == 404
    assert client.post('/api/projects/999999/rotate-key', headers=ADMIN).status_code == 404
    assert client.delete('/api/projects/999999', headers=ADMIN).status_code == 404


# --- rename / deactivate ---------------------------------------------------------

def test_rename(client):
    p = _create(client)
    resp = client.patch(f"/api/projects/{p['id']}", json={'name': '  shop-v2 '}, headers=ADMIN)
    assert resp.status_code == 200
    assert resp.get_json()['name'] == 'shop-v2'
    assert _listed(client, p['id'])['name'] == 'shop-v2'


@pytest.mark.parametrize('body', [
    {}, [], {'name': ''}, {'name': 'x' * 101}, {'is_active': 'no'}, {'api_key': 'apt_x'},
])
def test_patch_validation(client, body):
    p = _create(client)
    assert client.patch(f"/api/projects/{p['id']}", json=body, headers=ADMIN).status_code == 400


def test_deactivated_key_is_refused_with_403_and_reactivation_restores_it(client):
    p = _create(client)
    key = p['api_key']
    assert _ingest(client, key).status_code == 202

    resp = client.patch(f"/api/projects/{p['id']}", json={'is_active': False}, headers=ADMIN)
    assert resp.status_code == 200 and resp.get_json()['is_active'] is False
    refused = _ingest(client, key)
    assert refused.status_code == 403
    assert 'deactivated' in refused.get_json()['error']
    # Unknown keys still get 401, so 403 only tells a real key holder the project is off
    assert _ingest(client, 'apt_not-a-real-key').status_code == 401

    client.patch(f"/api/projects/{p['id']}", json={'is_active': True}, headers=ADMIN)
    assert _ingest(client, key).status_code == 202


def test_deactivating_keeps_existing_data(client):
    p = _create(client)
    _ingest(client, p['api_key'], n=3)
    flush_logs()
    client.patch(f"/api/projects/{p['id']}", json={'is_active': False}, headers=ADMIN)
    resp = client.get(f"/api/analytics/summary?project={p['id']}", headers=AUTH_HEADERS)
    assert resp.get_json()['summary']['total_requests'] == 3


# --- rotate -----------------------------------------------------------------------

def test_rotate_key_issues_new_key_and_old_one_stops_working(client):
    p = _create(client)
    old = p['api_key']
    resp = client.post(f"/api/projects/{p['id']}/rotate-key", headers=ADMIN)
    assert resp.status_code == 200
    new = resp.get_json()['api_key']
    assert new.startswith('apt_') and new != old
    assert resp.get_json()['key_prefix'] == new[:8]

    assert _ingest(client, old).status_code == 401
    assert _ingest(client, new).status_code == 202
    with app.app_context():
        stored = db.session.get(Project, p['id'])
        assert new not in (stored.key_hash, stored.key_prefix)
    assert _listed(client, p['id'])['key_prefix'] == new[:8]


def test_rotating_keeps_data_and_project_id(client):
    p = _create(client)
    _ingest(client, p['api_key'], n=2)
    new = client.post(f"/api/projects/{p['id']}/rotate-key", headers=ADMIN).get_json()['api_key']
    _ingest(client, new, n=1)
    flush_logs()
    with app.app_context():
        assert APIRequest.query.filter_by(project_id=p['id']).count() == 3


# --- delete -----------------------------------------------------------------------

def test_delete_removes_project_events_and_its_alert_rules(client):
    gone = _create(client, 'gone')
    kept = _create(client, 'kept')
    _ingest(client, gone['api_key'], n=4)
    _ingest(client, kept['api_key'], n=2)
    flush_logs()
    for scope in (str(gone['id']), str(kept['id']), 'all'):
        assert client.post('/api/alerts', headers=ADMIN, json={
            'name': f'r-{scope}', 'project': scope, 'metric': 'error_rate', 'threshold': 5,
        }).status_code == 201
    with app.app_context():
        rule = AlertRule.query.filter_by(scope=str(gone['id'])).one()
        db.session.add(AlertEvent(rule_id=rule.id, state='firing', value=1, threshold=1,
                                  request_count=1))
        db.session.commit()

    resp = client.delete(f"/api/projects/{gone['id']}", headers=ADMIN)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['deleted_events'] == 4 and body['deleted_alert_rules'] == 1

    assert _ingest(client, gone['api_key']).status_code == 401
    assert client.get(f"/api/analytics/summary?project={gone['id']}",
                      headers=AUTH_HEADERS).status_code == 404
    with app.app_context():
        assert APIRequest.query.filter_by(project_id=gone['id']).count() == 0
        assert APIRequest.query.filter_by(project_id=kept['id']).count() == 2
        assert sorted(r.scope for r in AlertRule.query.all()) == sorted([str(kept['id']), 'all'])
        assert AlertEvent.query.count() == 0


def test_queued_events_of_a_deleted_project_are_dropped_not_the_whole_batch(client):
    gone = _create(client, 'gone')
    kept = _create(client, 'kept')
    client.delete(f"/api/projects/{gone['id']}", headers=ADMIN)
    now = datetime.now(timezone.utc)
    record = {'endpoint': '/x', 'method': 'GET', 'status_code': 200, 'latency_ms': 1.0,
              'timestamp': now, 'ip_address': None, 'user_agent': None}
    # Events queued just before the delete: on Postgres the foreign key would fail the batch
    _write_batch([dict(record, project_id=gone['id']), dict(record, project_id=kept['id']),
                  dict(record, project_id=None)])
    with app.app_context():
        assert APIRequest.query.filter_by(project_id=gone['id']).count() == 0
        assert APIRequest.query.filter_by(project_id=kept['id']).count() == 1
        assert APIRequest.query.filter(APIRequest.project_id.is_(None)).count() == 1
    status = client.get('/api/analytics/logger-status', headers=AUTH_HEADERS).get_json()
    assert status['dropped_count'] == 1


# --- last_event_at ----------------------------------------------------------------

def test_list_shows_when_each_project_last_sent_events(client):
    quiet = _create(client, 'quiet')
    busy = _create(client, 'busy')
    then = datetime.now(timezone.utc) - timedelta(minutes=7)
    with app.app_context():
        db.session.add(APIRequest(endpoint='/x', method='GET', status_code=200, latency_ms=1,
                                  timestamp=then, project_id=busy['id']))
        db.session.commit()
    assert _listed(client, quiet['id'])['last_event_at'] is None
    seen = datetime.fromisoformat(_listed(client, busy['id'])['last_event_at'])
    assert abs((seen - then).total_seconds()) < 1
