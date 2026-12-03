"""API key protection for analytics endpoints."""
import os

from tests.conftest import AUTH_HEADERS, TEST_API_KEY


def test_no_header_returns_401(client):
    """Missing X-API-Key returns 401 unauthorized."""
    resp = client.get('/api/analytics/summary')
    assert resp.status_code == 401
    assert resp.get_json() == {'error': 'unauthorized'}


def test_wrong_key_returns_401(client):
    """Wrong X-API-Key returns the same 401 message."""
    resp = client.get('/api/analytics/summary', headers={'X-API-Key': 'wrong'})
    assert resp.status_code == 401
    assert resp.get_json() == {'error': 'unauthorized'}


def test_correct_key_returns_200(client):
    """Correct X-API-Key returns 200."""
    resp = client.get('/api/analytics/summary', headers=AUTH_HEADERS)
    assert resp.status_code == 200
    assert 'summary' in resp.get_json()


def test_health_does_not_require_key(client):
    """GET /health stays open for Kubernetes probes."""
    resp = client.get('/health')
    assert resp.status_code == 200


def test_unset_key_returns_503(client, monkeypatch):
    """Protected endpoints return 503 if ANALYTICS_API_KEY is not configured."""
    monkeypatch.delenv('ANALYTICS_API_KEY', raising=False)
    resp = client.get('/api/analytics/summary', headers=AUTH_HEADERS)
    assert resp.status_code == 503
    assert 'ANALYTICS_API_KEY is not configured' in resp.get_json()['error']
    assert os.getenv('ANALYTICS_API_KEY') != TEST_API_KEY
