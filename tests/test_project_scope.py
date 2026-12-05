"""?project= scoping on analytics endpoints + GET /api/projects."""
from datetime import datetime, timezone

import pytest

from app import APIRequest, Project, app, db
from tests.conftest import AUTH_HEADERS

ANALYTICS_PATHS = [
    '/api/analytics/summary',
    '/api/analytics/most-used',
    '/api/analytics/error-rates',
    '/api/analytics/response-times',
    '/api/analytics/timeseries',
    '/api/requests',
]


@pytest.fixture
def projects(client):
    """Two projects plus tracker-own rows: shop=3 rows (1 error), blog=2, self=1."""
    with app.app_context():
        APIRequest.query.delete()
        Project.query.delete()
        shop = Project(name='shop', key_prefix='apt_shop', key_hash='h-shop')
        blog = Project(name='blog', key_prefix='apt_blog', key_hash='h-blog', is_active=False)
        db.session.add_all([shop, blog])
        db.session.flush()
        now = datetime.now(timezone.utc)
        for pid, endpoint, status in [
            (shop.id, '/orders', 200), (shop.id, '/orders', 500), (shop.id, '/cart', 200),
            (blog.id, '/posts', 200), (blog.id, '/posts', 200),
            (None, '/health', 200),
        ]:
            db.session.add(APIRequest(project_id=pid, endpoint=endpoint, method='GET',
                                      status_code=status, latency_ms=10.0, timestamp=now))
        db.session.commit()
        ids = {'shop': shop.id, 'blog': blog.id}
    yield ids
    with app.app_context():
        APIRequest.query.delete()
        Project.query.delete()
        db.session.commit()


def _summary(client, qs=''):
    resp = client.get('/api/analytics/summary' + qs, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    return resp.get_json()['summary']


def test_no_project_param_returns_all_traffic(client, projects):
    assert _summary(client)['total_requests'] == 6
    assert _summary(client, '?project=all')['total_requests'] == 6


def test_project_id_scopes_summary(client, projects):
    s = _summary(client, f'?project={projects["shop"]}')
    assert s['total_requests'] == 3
    assert s['error_count'] == 1
    assert s['unique_endpoints'] == 2


def test_self_scopes_to_tracker_traffic(client, projects):
    assert _summary(client, '?project=self')['total_requests'] == 1


def test_scope_applies_to_endpoint_breakdowns(client, projects):
    q = f'?project={projects["blog"]}'
    most = client.get('/api/analytics/most-used' + q, headers=AUTH_HEADERS).get_json()
    assert [(r['endpoint'], r['request_count']) for r in most['results']] == [('/posts', 2)]
    errs = client.get('/api/analytics/error-rates' + q, headers=AUTH_HEADERS).get_json()
    assert [r['endpoint'] for r in errs['results']] == ['/posts']
    times = client.get('/api/analytics/response-times' + q, headers=AUTH_HEADERS).get_json()
    assert [r['request_count'] for r in times['results']] == [2]
    ts = client.get('/api/analytics/timeseries' + q, headers=AUTH_HEADERS).get_json()
    assert sum(b['total'] for b in ts['results']) == 2
    recent = client.get('/api/requests' + q, headers=AUTH_HEADERS).get_json()
    assert recent['count'] == 2
    assert {r['project_id'] for r in recent['requests']} == {projects['blog']}


@pytest.mark.parametrize('path', ANALYTICS_PATHS)
@pytest.mark.parametrize('bad', ['abc', '-1', '1.5', '²', '9' * 19])
def test_invalid_project_is_400(client, projects, path, bad):
    resp = client.get(f'{path}?project={bad}', headers=AUTH_HEADERS)
    assert resp.status_code == 400


@pytest.mark.parametrize('path', ANALYTICS_PATHS)
def test_unknown_project_is_404(client, projects, path):
    resp = client.get(f'{path}?project=999999', headers=AUTH_HEADERS)
    assert resp.status_code == 404


def test_list_projects_requires_analytics_key(client, projects):
    assert client.get('/api/projects').status_code == 401


def test_list_projects_never_exposes_keys(client, projects):
    resp = client.get('/api/projects', headers=AUTH_HEADERS)
    assert resp.status_code == 200
    rows = resp.get_json()['projects']
    assert [(p['name'], p['is_active']) for p in rows] == [('shop', True), ('blog', False)]
    for p in rows:
        assert set(p) == {'id', 'name', 'key_prefix', 'is_active', 'created_at', 'last_event_at'}
