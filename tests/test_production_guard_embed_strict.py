import pytest

from webapi import production_guard


def _complete_production_env(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("API_AUTH_ENABLED", "true")
    monkeypatch.setenv("ADMIN_AUTH_ENABLED", "true")
    monkeypatch.setenv("ADMIN_AUTH_TOKEN", "a" * 40)
    monkeypatch.setenv("SEARCH_DEBUG_ENABLED", "false")
    monkeypatch.setenv("ALLOWED_HOSTS", "rag.example.co.jp")
    monkeypatch.setenv("METRICS_TOKEN", "m" * 40)
    monkeypatch.setenv("FEEDBACK_TOKEN_SECRET", "f" * 40)
    monkeypatch.setenv("TENANT_FILTER_STRICT", "true")
    for name in (
        "ADMIN_AUTH_ALLOW_INSECURE_DEV", "DISABLE_GUARD", "CORS_ALLOW_ORIGINS", "ENTERPRISE_OIDC_ENABLED",
        "API_AUTH_ALLOW_ANY_TENANT_WITHOUT_MAP", "OIDC_ALLOW_ANY_TENANT_WITHOUT_MAP", "OIDC_COOKIE_SECURE",
        "WEB_CONCURRENCY", "VECTOR_BACKEND",
    ):
        monkeypatch.delenv(name, raising=False)

    # F1: prerequisites unrelated to the guard under test.
    monkeypatch.setenv("VECTOR_BACKEND", "qdrant")
    monkeypatch.setenv("GROUNDING_VERIFY_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("ADMIN_SHARED_TOKEN_ACKNOWLEDGED", "true")

    # Use an isolated, matching embedding fingerprint.
    import config
    from rag_core import embedding_provider

    monkeypatch.setattr(
        embedding_provider,
        "active_fingerprint",
        lambda: {"embed_model": "fixture-embedding"},
    )
    monkeypatch.setattr(
        config,
        "RAG_DIST_CALIBRATED_MODEL",
        "fixture-embedding",
    )


def test_production_requires_the_strict_embedding_fingerprint(monkeypatch):
    _complete_production_env(monkeypatch)
    monkeypatch.delenv("EMBED_FINGERPRINT_STRICT", raising=False)
    assert any("EMBED_FINGERPRINT_STRICT" in p for p in production_guard.production_problems())
    with pytest.raises(RuntimeError, match="EMBED_FINGERPRINT_STRICT"):
        production_guard.check_production_settings()
    monkeypatch.setenv("EMBED_FINGERPRINT_STRICT", "false")
    assert any("EMBED_FINGERPRINT_STRICT" in p for p in production_guard.production_problems())
    monkeypatch.setenv("EMBED_FINGERPRINT_STRICT", "true")
    assert production_guard.production_problems() == []
    production_guard.check_production_settings()


def test_development_mode_does_not_require_the_strict_embedding_fingerprint(monkeypatch):
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv("EMBED_FINGERPRINT_STRICT", raising=False)
    production_guard.check_production_settings()
