"""Synthetic OIDC callback with a signed ID token, local JWKS and ordinary session resolution."""
import json
import re

import pytest
from fastapi.testclient import TestClient

import config
from test_oidc_login_session import (
    JsonWebKey, _ISSUER, _drive_login_get_txn, _enable_oidc, _jwks, _mint,
)
from webapi import api_auth, main, oidc_auth


def _headers(client):
    return client.build_request("GET", "/chat/source").headers


def _session(client):
    token = client.cookies[oidc_auth.SESSION_COOKIE]
    return oidc_auth._read_signed(token, oidc_auth._session_secret())


def legacy_cookie(client):
    """Model a session issued before the document_subject field was added."""
    data = _session(client)
    del data["document_subject"]
    client.cookies.delete(oidc_auth.SESSION_COOKIE)
    client.cookies.set(oidc_auth.SESSION_COOKIE, oidc_auth._sign(data, oidc_auth._session_secret(), 3600))


def _callback(monkeypatch, client, sub, tenant, issuer):
    _enable_oidc(monkeypatch)
    monkeypatch.setenv("OIDC_DISCOVERY", "false")
    monkeypatch.setenv("OIDC_ISSUER", issuer)
    monkeypatch.setenv("OIDC_JWKS_URI", issuer + "/jwks")
    monkeypatch.setenv("OIDC_TENANT_MAP", f"team={tenant}" if tenant else "")
    key = JsonWebKey.generate_key("RSA", 2048, is_private=True)
    monkeypatch.setattr(oidc_auth, "_fetch_jwks", lambda uri: _jwks(key))
    _, state, nonce = _drive_login_get_txn(client)
    token = _mint(key, nonce=nonce, iss=issuer, sub=sub, tenant="team",
                  name="shared-display", email="shared@example.invalid")
    monkeypatch.setattr(oidc_auth, "_exchange_code", lambda *a, **k: {"id_token": token})
    return client.get("/auth/oidc/callback", params={"code": "test", "state": state}, follow_redirects=False)


def login(monkeypatch, client, sub="U", tenant="default", issuer=_ISSUER):
    assert _callback(monkeypatch, client, sub, tenant, issuer).status_code == 302
    auth = api_auth.require_api_auth_headers(_headers(client))
    assert auth.authenticated and auth.allowed_tenants == frozenset({tenant or "default"})
    assert re.fullmatch("[0-9a-f]{64}", auth.document_subject)
    return auth.document_subject


def test_issuer_and_subject_stable_across_login_and_independent_of_tenant(monkeypatch):
    client = TestClient(main.app)
    subject = login(monkeypatch, client, "case-sensitive", "one")
    data = _session(client)
    assert set(data) == {"fp", "authz", "tenants", "role", "sid", "iat", "exp", "document_subject"}
    for value in ("case-sensitive", _ISSUER, "shared-display", "shared@example.invalid"):
        assert value not in json.dumps(data)
    assert subject not in repr(api_auth.require_api_auth_headers(_headers(client)))
    assert subject not in client.get("/ui/context").text
    assert subject == login(monkeypatch, client, "case-sensitive", "one")
    assert data["sid"] != _session(client)["sid"]
    assert subject == login(monkeypatch, client, "case-sensitive", "two")
    assert subject == login(monkeypatch, client, "case-sensitive", None)
    assert not api_auth.require_api_auth_headers(_headers(client)).tenant_allowed("one")
    assert subject != login(monkeypatch, client, "Case-sensitive")
    assert subject != login(monkeypatch, client, "case-sensitive", issuer="https://other.invalid")
    assert data["fp"] == _session(client)["fp"]


def test_legacy_session_and_api_key_have_no_document_principal(monkeypatch):
    client = TestClient(main.app)
    subject = login(monkeypatch, client)
    client.headers.update({"X-Document-Subject": "1" * 64})
    assert api_auth.require_api_auth_headers(_headers(client)).document_subject == subject
    legacy_cookie(client)
    auth = api_auth.require_api_auth_headers(_headers(client))
    assert auth.authenticated and auth.key_fingerprint and auth.document_subject is None
    monkeypatch.setenv("API_AUTH_ENABLED", "true")
    monkeypatch.setenv("API_AUTH_KEYS", "synthetic")
    auth = api_auth.require_api_auth_headers({"X-Api-Key": "synthetic", "X-Document-Subject": subject})
    assert auth.authenticated and auth.document_subject is None
    assert api_auth.ApiAuthContext(authenticated=True, role="admin").document_subject is None


def test_wrong_subject_type_rejected_before_session(monkeypatch):
    client = TestClient(main.app)
    assert _callback(monkeypatch, client, 123, "default", _ISSUER).status_code == 401
    assert oidc_auth.SESSION_COOKIE not in client.cookies


def test_logout_and_admin_revocation_respected(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "RUNS_DIR", str(tmp_path))
    client = TestClient(main.app)
    subject = login(monkeypatch, client)
    copied = _headers(client)
    assert client.post("/auth/oidc/logout").status_code == 200
    assert oidc_auth.resolve_oidc_session(copied) is None
    assert subject == login(monkeypatch, client)
    oidc_auth.revoke_identity(_session(client)["fp"])
    with pytest.raises(api_auth.HTTPException) as exc:
        api_auth.require_api_auth_headers(_headers(client))
    assert exc.value.status_code == 401
