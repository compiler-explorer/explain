import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture
def client(monkeypatch):
    """A client for the app as deployed: behind API Gateway, under /explain."""
    monkeypatch.setattr(app, "root_path", "/explain")
    with TestClient(app, base_url="https://api.example.com", follow_redirects=False) as client:
        yield client


@pytest.mark.parametrize("path", ["/explain", "/explain/"])
def test_options_are_served_without_a_redirect(client, path):
    response = client.get(path)
    assert response.status_code == 200
    assert response.json()["audience"]


@pytest.mark.parametrize("path", ["/explain", "/explain/"])
def test_explain_requests_are_handled_without_a_redirect(client, path):
    # An empty body reaches the handler's validation, and so never calls Claude.
    assert client.post(path, json={}).status_code == 422
