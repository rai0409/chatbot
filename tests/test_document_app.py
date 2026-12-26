"""No network calls. Startup and admission precede any database access."""
import pytest
from fastapi.testclient import TestClient

from test_document_identity import legacy_cookie, login
from webapi.document_app import create_document_app


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("ENTERPRISE_OIDC_ENABLED", "true")
    monkeypatch.setenv("DOCUMENT_INDEX_KEY", "i" * 32)
    monkeypatch.setenv("POSTGRES_URL", "unused")


@pytest.mark.parametrize("name,value", [
    ("APP_ENV", "production"), ("ENTERPRISE_OIDC_ENABLED", "false"),
    ("DOCUMENT_INDEX_KEY", "short"), ("POSTGRES_URL", ""),
])
def test_isolated_startup(configured, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(RuntimeError):
        create_document_app()


def test_no_legacy_or_key_access(configured, monkeypatch):
    client = TestClient(create_document_app())
    subject = login(monkeypatch, client)
    legacy_cookie(client)
    client.headers.update({"X-Document-Subject": subject})
    response = client.post("/chat", json={"question": "Q", "document_subject": subject})
    assert response.status_code == 401 and "sign in again" in response.json()["detail"]
    client.cookies.clear()
    monkeypatch.setenv("API_AUTH_ENABLED", "true")
    monkeypatch.setenv("API_AUTH_KEYS", "synthetic")
    client.headers.update({"X-Api-Key": "synthetic"})
    assert client.get("/chat/source?chunk_id=one").status_code == 401
    assert client.post("/search/debug", json={"query": "Q"}).status_code == 404
    assert client.post("/admin/sessions/revoke").status_code == 404
