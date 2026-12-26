"""Isolated synthetic OIDC controls. No credential or payload is written to the trace."""
import time

from fastapi.testclient import TestClient
import pytest

from integration import document_http_pg as http
from integration.document_test_clock import anchor
from webapi import api_auth, oidc_auth, state_backend
from test_document_identity import _headers, _session, login
from test_oidc_login_session import JsonWebKey, _CLIENT, _ISSUER, _jwks, _mint

world = http.world


@pytest.fixture
def clock(monkeypatch):
    # Fractional part is intentional: both rollback samples cross a UTC second.
    now = [int(time.time()) + 0.250]
    monkeypatch.setattr(time, "time", lambda: now[0])
    return now


def probe(case, headers, label):
    token = oidc_auth._cookie(headers, oidc_auth.SESSION_COOKIE)
    signed = oidc_auth._read_signed(token, oidc_auth._session_secret())
    revoked = None
    if signed:
        revoked = state_backend.is_session_revoked(signed["sid"], signed["fp"], signed["iat"])
    session = oidc_auth.resolve_oidc_session(headers)
    try:
        ctx = api_auth.require_api_auth_headers(headers)
    except api_auth.HTTPException as exc:
        api_status = exc.status_code
    else:
        assert ctx.authenticated
        api_status = 200
    # Explicit captured headers exercise server-side checks independent of cookie jar expiry.
    with TestClient(case.app) as client:
        reply = client.post("/chat/stream", headers={"cookie": headers["cookie"]},
                            json={"tenant_id": http.T, "question": http.QUESTION})
    http.record("session_clock", dict(control=label, signature_and_claims=signed is not None,
                                      revoked=revoked, resolved=session is not None,
                                      api_status=api_status, http_status=reply.status_code))
    assert reply.status_code == api_status == (200 if session else 401)
    if api_status == 200:
        assert all(http.DATES[k] in http._payload(reply)["answer_text"] for k in "AB")
    return api_status


@pytest.mark.parametrize("offset_ms", [516, 629])
def test_cross_second(world, clock, monkeypatch, offset_ms):
    c = world
    issued = clock[0]
    login(monkeypatch, c.u)
    headers = _headers(c.u)
    assert probe(c, headers, f"initial_{offset_ms}") == 200
    clock[0] = issued - 0.100
    assert probe(c, headers, f"same_second_{offset_ms}") == 200
    clock[0] = issued - offset_ms / 1000
    assert probe(c, headers, f"rollback_{offset_ms}") == 401
    clock[0] = issued
    assert probe(c, headers, f"restored_{offset_ms}") == 200
    with monkeypatch.context() as mp:
        anchor(mp)
        clock[0] = issued - offset_ms / 1000
        assert probe(c, headers, f"anchored_{offset_ms}") == 200


def test_cookie_lifetime(world, clock, monkeypatch):
    c = world
    login(monkeypatch, c.u)
    headers = _headers(c.u)
    exp = _session(c.u)["exp"]
    observed = {}
    for ms in (-1, 0, 999, 1000):
        clock[0] = exp + ms / 1000
        observed[ms] = probe(c, headers, f"cookie_exp_{ms}")
    # Observe the equality boundary without requiring a particular grace period.
    assert observed[-1] == 200 and observed[1000] == 401


def test_synthetic_id_lifetime(clock):
    issuer = JsonWebKey.generate_key("RSA", 2048, is_private=True)
    exp = int(clock[0]) + 300
    token = _mint(issuer, exp=exp)
    for ms in (-1, 0, 1000):
        clock[0] = exp + ms / 1000
        try:
            oidc_auth.verify_id_token(token, jwks=_jwks(issuer), issuer=_ISSUER, audience=_CLIENT, nonce="N1")
        except ValueError:
            accepted = False
        else:
            accepted = True
        http.record("session_clock", dict(control=f"id_exp_{ms}", accepted=accepted))
        assert accepted == (ms < 0)


def test_new_login_and_revoked_cookie(world, clock, monkeypatch):
    c = world
    login(monkeypatch, c.u)
    headers = _headers(c.u)
    assert probe(c, headers, "before_logout") == 200
    assert c.u.post("/auth/oidc/logout").status_code == 200
    assert probe(c, headers, "after_logout") == 401
    clock[0] += 2
    login(monkeypatch, c.u)
    current = _headers(c.u)
    assert probe(c, current, "new_login") == 200
    assert probe(c, headers, "reused_old_cookie") == 401
    oidc_auth.revoke_identity(_session(c.u)["fp"])
    assert probe(c, current, "admin_revoked") == 401
    clock[0] += 2
    login(monkeypatch, c.u)
    assert probe(c, _headers(c.u), "after_admin_new_login") == 200
