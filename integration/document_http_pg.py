"""Dedicated PG runner only. Synthetic IdP and model transports."""
import json
import os
from pathlib import Path
import subprocess
import sys
from collections import OrderedDict
from types import SimpleNamespace as NS
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from test_document_identity import login
from test_document_revocation_http import _payload
from integration.document_ledger_pg import ADMIN, T, latest, reset, seed, update
import config
from rag_core import answer_cache, answer_evidence, embedder, qa, retrieval, store, vector_backend
from scripts import ingest_canonical_jsonl as ingest
from webapi import document_app, state_backend
from webapi.routers import chat
from webapi.document_ledger import Ledger, StaleGeneration

QUESTION = "合成研修の申請期限はいつですか"
DATES = dict(A="4月5日", B="7月9日", E="8月3日")
ROUTES = ["/chat", "/chat/stream"]
EXPECTED = ["AB", "B", "", "B", "AB", "B", "AB", "", "", "AB"]


def row(key):
    return dict(id="01", text=f"合成研修の申請期限は{DATES[key]}です。申請書には確認番号を記入してください。marker-{key}。",
                source_doc=f"path-{key}.pdf", title=f"title-{key}", type="pdf", tenant_id=T,
                source_pages=[1], searchable=1, chunk_index=0)


def contains(text, k):
    return any(x in text for x in [DATES[k], f"marker-{k}", f"path-{k}", f"title-{k}"])


def record(name, data):
    with (Path(os.environ["OUT"]) / (name + ".jsonl")).open("a") as file:
        print(json.dumps(data), file=file)


def configure_worker(monkeypatch, tmp_path, key):
    """Each worker has a private index, independent sessions and real HTTP routes."""
    from rag_core import profile_loader
    monkeypatch.setattr(profile_loader, "PROFILE_ROOT", tmp_path / "profiles")
    directory = profile_loader.PROFILE_ROOT / "default" / "exported"
    directory.mkdir(parents=True)
    for name, (filename, root) in profile_loader.JSON_FILES.items():
        rules = [{"applies_to_question_type": "other", "answer_must_contain_all": ["申請期限", "月", "日"]}]
        (directory / filename).write_text(json.dumps({root: rules if name == "validation_rules" else []} if root else {}))
    (directory / "golden_qa.jsonl").touch()
    chunks = tmp_path / "chunks.jsonl"
    for name, value in dict(RETRIEVAL_ACL_SCOPED="1", KEYWORD_INDEX_PERSIST="false", READING_LANE_ENABLED="false",
                            KEYWORD_INDEX_REFRESH="sync", CHAT_STORAGE_MODE="compat", AUDIT_EVIDENCE_ENABLED="1",
                            ANSWER_CACHE_BACKEND="local", ENTERPRISE_OIDC_ENABLED="true", DOCUMENT_INDEX_KEY=key,
                            CONVERSATION_HISTORY_ENABLED="true", POSTGRES_POOL_TIMEOUT_SECONDS="0.3").items():
        monkeypatch.setenv(name, value)
    for name, value in dict(CHUNKS_JSONL_PATH=str(chunks), RUNS_DIR=str(tmp_path / "runs"),
                            INDEX_DIR=str(tmp_path / "index"), VECTORSTORE_DIR=str(tmp_path / "vectorstore"),
                            VECTORSTORE_COLLECTION_NAME="isolated_docs", APPROVED_QA_ENABLED=False,
                            ANSWER_CACHE_ENABLED=True, CHAT_USE_TENANT_PROFILE=False, ENABLE_HYBRID_RETRIEVAL=True,
                            GROUNDING_VERIFY_ENABLED=True, GROUNDING_LLM_REJECT=True, LLM_ENABLED=True,
                            LLM_FEATURES=["generate", "verify"], CHAT_GENERATION_MODE="llm",
                            CROSS_ENCODER_RERANK_ENABLED=False).items():
        monkeypatch.setattr(config, name, value)
    assert vector_backend._connection_settings() == (str(tmp_path / "vectorstore/qdrant"), "")
    monkeypatch.setattr(retrieval.ja_tokenizer, "active_tokenizer_name", lambda: "heuristic")
    monkeypatch.setattr(answer_cache, "_CACHE", OrderedDict())
    monkeypatch.setattr(answer_evidence, "_RECENT", OrderedDict())
    answer_cache.clear_state_memo()
    monkeypatch.setattr(embedder, "embed_documents", lambda texts, client: [
        [.97, .03] if "marker-B" in text else [1., 0.] for text in texts])
    monkeypatch.setattr(retrieval, "_resolve_query_embedding", lambda *args: [1., 0.])
    monkeypatch.setattr(chat, "_embedding_client", lambda: None)
    calls = []

    def invoke(feature, tenant, callback, **kw):
        def create(messages, **kwargs):
            text = str(messages)
            keys = "".join(k for k in DATES if contains(text, k))
            calls.append((feature, keys))
            if feature == "generate":
                answer = "\n".join(f"- 合成研修の申請期限は{DATES[k]}です。 [S{i}]"
                                   for i, k in enumerate(sorted(keys, key=lambda x: text.index(DATES[x])), 1))
            else:
                answer = '{"supported": true}'
            msg = NS(content=answer)
            return [NS(choices=[NS(delta=msg)])] if kwargs.get("stream") else NS(choices=[NS(message=msg)])
        return callback(NS(chat=NS(completions=NS(create=create))), NS(max_tokens=512, timeout_seconds=1, model="local"))

    monkeypatch.setattr(chat, "ensure_openai_client", lambda **kw: NS(chat=True))
    monkeypatch.setattr(qa.llm_gateway, "invoke", invoke)
    monkeypatch.setattr(qa.llm_gateway, "invoke_stream", invoke)
    app = document_app.create_document_app()
    u, v, w = [TestClient(app) for _ in range(3)]
    user = login(monkeypatch, u)
    other = login(monkeypatch, v, "V")
    foreign = login(monkeypatch, w, "W", "other")
    assert len({user, other, foreign}) == 3
    return app, u, v, w, user, other, foreign, calls, chunks


@pytest.fixture
def world(monkeypatch, tmp_path):
    reset()
    app, u, v, w, user, other, foreign, calls, chunks = configure_worker(monkeypatch, tmp_path, uuid4().hex)
    seed(T, ADMIN, user, other)
    seed("other", ADMIN, foreign)
    db = Ledger()
    ids = {k: db.register(T, ADMIN, latest(), "external" if k == "E" else "internal") for k in DATES}
    for k in "AB":
        ingest.index_internal_document(db, T, ADMIN, latest(), ids[k], [row(k)], keyword_path=chunks, client=object())
    external = dict(row("E"), id=ids["E"] + ":01", document_uid=ids["E"])
    ingest.ingest_canonical_rows([external], replace_documents=False, client=object())
    ingest.write_keyword_rows(chunks, [external], replace_documents=False)
    assert store.get_vectorstore().count() == 3
    update("restricted", ids["A"])
    update("grant", ids["A"], user)
    update("public", ids["B"])
    try:
        yield NS(u=u, v=v, w=w, ids=ids, user=user, db=db, calls=calls, chunks=chunks, app=app)
    finally:
        for client in (u, v, w):
            client.close()
        store.reset_vectorstore_clients()
        state_backend.close_all()
        answer_cache.clear_state_memo()


def ask(client, path="/chat"):
    return client.post(path, json={"question": QUESTION, "tenant_id": T})


def source(case, client, key, rid):
    return client.get("/chat/source", params=dict(chunk_id=case.ids[key] + ":01", tenant_id=T, request_id=rid))


def hit(payload):
    return answer_evidence.lookup_evidence_diagnostic(payload["request_id"], T)["served_from_cache"]


@pytest.mark.parametrize("number,allowed", list(enumerate(EXPECTED, 1)))
def test_matrix(world, number, allowed):
    c = world
    a = c.ids["A"]
    first = _payload(ask(c.u))
    assert not hit(first) and all(DATES[k] in first["answer_text"] for k in "AB"), (first["answer_mode"], c.calls)
    assert hit(_payload(ask(c.u))) and answer_cache._CACHE
    old = latest()
    if number == 4:
        # This reader retains its old cookie, open connections and warm cache.
        subprocess.run([sys.executable, "-c", """
import json,sys
from webapi.document_ledger import Ledger
g,a,u = json.load(sys.stdin)
Ledger().change("default","a"*64,g,"revoke",a,u)
assert not any(uid == a for _,uid in Ledger().snapshot("default",u)[1])
"""], input=json.dumps([old, a, c.user]), text=True, check=True)
    elif number == 5:
        with pytest.raises(RuntimeError, match="rollback"), state_backend.postgres() as conn:
            c.db._change(conn, T, ADMIN, old, "revoke", a, c.user)
            raise RuntimeError("rollback")
    elif number in (6, 7):
        update("revoke", a, c.user)
        if number == 6:
            with pytest.raises(StaleGeneration):
                c.db.change(T, ADMIN, old, "grant", a, c.user)
        else:
            assert source(c, c.u, "A", first["request_id"]).status_code == 404
            update("grant", a, c.user)
    elif number == 8:
        update("suspend", subject=c.user)
    elif number == 9:
        state_backend.close_all()
        data = os.environ["C2F2_PGDATA"]
        subprocess.run(["pg_ctl", "-D", data, "-m", "fast", "-w", "stop"], check=True)
    elif number == 10:
        with pytest.raises(PermissionError):
            update("grant", c.ids["E"], c.user)
    client = {2: c.v, 3: c.w}.get(number, c.u)
    try:
        for path in [*ROUTES, "/search", "source"]:
            c.calls.clear()
            cached = None
            if path == "source":
                responses = [source(c, client, k, first["request_id"]) for k in DATES]
                assert [r.status_code for r in responses] == [200 if k in allowed else 404 if allowed else 403 for k in DATES]
                for k, response in zip(DATES, responses):
                    if k in allowed:
                        assert DATES[k] in response.json()["text"]
            else:
                response = ask(client, path) if path in ROUTES else client.post(path, json={"query": QUESTION})
                responses = [response]
                assert response.status_code == (200 if allowed else 403)
                if allowed and path in ROUTES:
                    payload = _payload(response)
                    cached = hit(payload)
                    assert all(DATES[k] in payload["answer_text"] for k in allowed)
                    assert {x["chunk_id"] for x in payload["citations"]} == {c.ids[k]+":01" for k in allowed}
                    if number == 4 and path == "/chat":
                        assert not hit(payload) and ("generate", "B") in c.calls and ("verify", "B") in c.calls
                elif allowed:
                    assert {x["metadata"]["document_uid"] for x in response.json()["hits"]} == {c.ids[k] for k in allowed}
            body = "".join(r.text for r in responses)
            assert "_document_proof" not in body
            denied = set(DATES) - set(allowed)
            assert all(not contains(body, k) and c.ids[k] not in body for k in denied)
            counts = {f: sum(bool(denied.intersection(keys)) for name, keys in c.calls if name == f)
                      for f in ("generate", "verify")}
            assert not any(counts.values())
            record("matrix", dict(case=number, route=path, allowed=allowed, status=[r.status_code for r in responses],
                                  dispatch=c.calls, denied_dispatch=counts, cache_hit=cached))
    finally:
        if number == 9:
            state_backend.close_all()
            subprocess.run(["pg_ctl", "-D", data, "-l", data+"/server.log", "-w", "start"], check=True)


def test_relogin_history_and_reindex(world, monkeypatch):
    from test_document_identity import legacy_cookie
    from webapi import api_auth, conversation_store

    c = world
    other = TestClient(c.app)
    assert login(monkeypatch, other) == c.user
    assert source(c, other, "A", "prior").status_code == 200
    assert login(monkeypatch, other, issuer="https://alternate.invalid") != c.user
    assert source(c, other, "A", "prior").status_code == 403
    legacy_cookie(other)
    assert source(c, other, "A", "prior").status_code == 401
    actor = api_auth.require_api_auth_headers(c.u.build_request("GET", "/chat").headers)
    fp = actor.key_fingerprint
    conversation_store.append_turn(T, fp, "old", question=QUESTION, answer_text=DATES["A"])
    a = c.ids["A"]
    renamed = [dict(row("A"), source_doc="renamed.pdf", id=str(i), chunk_index=i) for i in (1, 2)]
    ingest.index_internal_document(c.db, T, ADMIN, latest(), a, renamed, keyword_path=c.chunks, client=object())
    assert source(c, c.u, "A", "prior").status_code == 404
    for i in (1, 2):
        url = "/chat/source?chunk_id=" + a + ":" + str(i)
        assert c.u.get(url).json()["source_doc"] == "renamed.pdf"
        assert c.v.get(url).status_code == 404
    update("revoke", a, c.user)
    assert c.u.get(url).status_code == 404
    assert c.u.get("/chat/threads/old").status_code == 404
    assert conversation_store.get_thread(T, fp, "old")[0]["answer_text"] == DATES["A"]


def test_minimal_revoke_regrant(world, monkeypatch):
    c = world
    monkeypatch.setenv("CHAT_STORAGE_MODE", "minimal")
    for action, allowed in [(None, "AB"), ("revoke", "B"), ("grant", "AB")]:
        if action:
            update(action, c.ids["A"], c.user)
        for path in ROUTES:
            c.calls.clear()
            response = ask(c.u, path)
            payload = _payload(response)
            assert not hit(payload) and not answer_cache._CACHE
            assert ("generate", allowed) in c.calls and ("verify", "B") in c.calls
            assert all((DATES[k] in payload["answer_text"]) == (k in allowed) for k in DATES)
            assert not any(contains(response.text, k) or any(k in keys for _, keys in c.calls)
                           for k in DATES if k not in allowed)
            record("minimal", dict(stage=action, route=path, calls=c.calls, cache_size=len(answer_cache._CACHE)))


@pytest.mark.parametrize("phase", ["before_check", "after_check", "inside_send"])
def test_sse_boundary(world, monkeypatch, phase):
    import time
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    c = world
    _payload(ask(c.u))
    assert hit(_payload(ask(c.u)))
    paused, resume = Event(), Event()
    timeline = []
    start = time.monotonic_ns()

    def mark(name):
        timeline.append([name, time.monotonic_ns() - start])

    def barrier():
        paused.set()
        assert resume.wait(15)

    original = document_app._authorized

    async def check(tenant):
        if phase == "before_check":
            barrier()
        ok = await original(tenant)
        mark("allow" if ok else "deny")
        if phase == "after_check":
            barrier()
        return ok

    async def transport(scope, receive, send):
        async def observed(message):
            if message["type"] != "http.response.body" or not message.get("more_body"):
                return await send(message)
            if not message.get("body") and phase == "inside_send":
                # The first fragment was already sent. Only empty termination is legal.
                return await send(message)
            mark("send_start")
            if phase == "inside_send":
                barrier()
            await send(message)
            mark("send_complete")
        await c.app(scope, receive, observed)

    monkeypatch.setattr(document_app, "_authorized", check)
    client = TestClient(transport, cookies=c.u.cookies)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(ask, client, "/chat/stream")
        try:
            assert paused.wait(15)
            if phase == "inside_send":
                from webapi.document_ledger import PendingChange
                generation = latest()
                with pytest.raises(PendingChange):
                    update("revoke", c.ids["A"], c.user)
                assert latest() == generation
                mark("pending")
            else:
                update("revoke", c.ids["A"], c.user)
                mark("commit_return")
        finally:
            resume.set()
        result = pending.result(15)
    if phase == "inside_send":
        assert c.db.change(T, ADMIN, generation, "revoke", c.ids["A"], c.user) == latest()
        mark("commit_return")
    assert len(result.content) == (3072 if phase == "inside_send" else 0)
    delivered = contains(result.text, "A")
    record("boundary", dict(phase=phase, timeline_ns=timeline, delivered=delivered))
    assert result.status_code == 200 and delivered == (phase == "inside_send")
    assert [x for x, _ in timeline] == {
        "before_check": ["commit_return", "deny", "send_start", "send_complete"],
        "after_check": ["allow", "commit_return", "send_start", "send_complete"],
        "inside_send": ["allow", "send_start", "pending", "send_complete", "commit_return"],
    }[phase]
    fresh = ask(c.u, "/chat/stream")
    assert not contains(fresh.text, "A") and DATES["B"] in _payload(fresh)["answer_text"]
