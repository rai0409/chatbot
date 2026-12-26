"""Isolated document service. Never mounted by the ordinary application."""
import os
from uuid import uuid4

from anyio import fail_after, sleep
from fastapi import Depends, FastAPI, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from rag_core import document_policy
from rag_core.retrieval import normalize_tenant_id
from webapi import oidc_auth, production_guard
from webapi.api_auth import ApiAuthContext, enforce_tenant_authorization
from webapi.document_ledger import Capacity, FRAGMENT_BYTES, MIXED_BUDGET, Ledger
from webapi.rate_limit import require_api_auth_rate_limited
from webapi.routers import auth, chat, chat_source, conversations
from webapi.security_middleware import HardeningMiddleware


async def document_access(request: Request, caller: ApiAuthContext = Depends(require_api_auth_rate_limited)):
    if not caller.authenticated or not caller.document_subject:
        raise HTTPException(401, "OIDC login required. Please sign in again.")
    data = await request.json() if request.method == "POST" else request.query_params
    if not hasattr(data, "get"):
        raise HTTPException(422, "invalid request")
    tenant = normalize_tenant_id(data.get("tenant_id"))
    enforce_tenant_authorization(caller, tenant)
    binding = await run_in_threadpool(document_policy.prepare, Ledger(), tenant, caller.document_subject)
    with binding:
        if not await run_in_threadpool(document_policy.current, tenant):
            raise HTTPException(403, "document authorization unavailable")
        request.state.document_tenant = tenant
        yield


async def _authorized(tenant):
    return document_policy.active() and await run_in_threadpool(document_policy.current, tenant)


# A bounded wait for this isolated service, never a lease on a reservation.
_SEND_TIMEOUT_SECONDS = 15
_CAPACITY_RETRIES = 50
# A frozen mixed answer should not consume a whole document's shared budget.
# Keep at least one small fragment available to a narrower, still valid view.
_SMALL = FRAGMENT_BYTES - MIXED_BUDGET
_CHUNK = MIXED_BUDGET


class _Resize(Exception):
    """A request may retry a known refusal with less data."""


async def _confirmed(ticket):
    return await run_in_threadpool(Ledger().confirm, ticket)


async def _finish(ticket):
    try:
        return await run_in_threadpool(Ledger().finish, ticket) is True
    except Exception:  # noqa: BLE001  Stop delivery if completion is uncertain.
        # Unknown completion: stop this stream. Recovery requires fencing the owner.
        return False


async def _reserve(tenant, stream, byte_count):
    for attempt in range(_CAPACITY_RETRIES + 1):
        try:
            subject, view = document_policy.frame_scope(tenant)
            ticket = await run_in_threadpool(Ledger().reserve, tenant, subject, view, stream, byte_count)
            break
        except Capacity:
            # No reservation, connection or lock is held. Revalidate on every attempt.
            if byte_count > _SMALL:
                raise _Resize from None
            if attempt == _CAPACITY_RETRIES:
                return None
            await sleep(0.02)
        except Exception:  # noqa: BLE001  Never retry a reservation with an unknown outcome.
            # Includes a lost commit response. Never adopt or retry an uncertain ticket.
            return None
    try:
        confirmed = await _confirmed(ticket) is True
    except Exception:  # noqa: BLE001  Release unconfirmed tickets without sending.
        confirmed = False
    if confirmed:
        return ticket
    # No send callable has been invoked or scheduled for this ticket.
    await _finish(ticket)
    return None


class _Delivery:
    """Reserve one nonempty SSE body at the outer boundary of the isolated app."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        stopped = False
        stream = None

        async def checked(message):
            nonlocal stopped, stream
            tenant = scope.get("state", {}).get("document_tenant")
            if message["type"] == "http.response.start":
                headers = message.get("headers", ())
                if any(k.lower() == b"content-type" and v.partition(b";")[0].strip().lower() == b"text/event-stream"
                       for k, v in headers):
                    stream = str(uuid4())
                if tenant or stream:
                    # A revocation can truncate the stream after headers were sent.
                    message = dict(message, headers=[(k, v) for k, v in headers
                                                     if k.lower() not in (b"content-length", b"cache-control")]
                                   + [(b"cache-control", b"no-store")])
            if (tenant or stream) and message["type"] == "http.response.body" and message.get("body"):
                if stopped or not tenant or not await _authorized(tenant):
                    stopped = True
                    message = dict(message, body=b"")
                elif stream:
                    # Fragment encoded bodies only. The SSE event and its entire
                    # authorization scope stay intact, including uncited inputs.
                    stopped = True
                    body = message["body"]
                    offset, limit = 0, _CHUNK
                    while offset < len(body):
                        chunk = body[offset:offset + limit]
                        try:
                            ticket = await _reserve(tenant, stream, len(chunk))
                        except _Resize:
                            limit = _SMALL
                            continue
                        last = offset + len(chunk) == len(body)
                        part = dict(message, body=chunk)
                        if not last:
                            part["more_body"] = True
                        if ticket is None:
                            # No error event or later payload can follow a partial JSON.
                            return await send(dict(message, body=b""))
                        # Errors, cancellations and timeouts leave the reservation intact.
                        with fail_after(_SEND_TIMEOUT_SECONDS) as deadline:
                            await send(part)
                        if deadline.cancel_called or not await _finish(ticket):
                            if not last:
                                await send(dict(message, body=b""))
                            return
                        offset += len(chunk)
                    stopped = False
                    return
            await send(message)

        await self.app(scope, receive, checked)


def create_document_app() -> FastAPI:
    """Separate development entry point for a dedicated corpus, database and OIDC client."""
    if (production_guard.app_env() != "development" or not oidc_auth.oidc_enabled()
            or not os.getenv("POSTGRES_URL", "").strip()
            or len(os.getenv("DOCUMENT_INDEX_KEY", "").strip().encode()) < 32):
        raise RuntimeError("isolated document configuration required")
    app = FastAPI(openapi_url=None)
    app.add_middleware(HardeningMiddleware)
    app.add_middleware(_Delivery)
    app.add_api_route("/auth/oidc/login", auth.oidc_login, methods=["GET"])
    app.add_api_route("/auth/oidc/callback", auth.oidc_callback, methods=["GET"])
    app.add_api_route("/auth/oidc/logout", auth.oidc_logout, methods=["GET", "POST"])
    for method, path, endpoint in (
        ("POST", "/chat", chat.chat),
        ("POST", "/chat/stream", chat.chat_stream),
        ("POST", "/search", chat.search),
        ("GET", "/chat/source", chat_source.chat_source),
        ("GET", "/chat/threads", conversations.list_chat_threads),
        ("GET", "/chat/threads/{thread_id}", conversations.get_chat_thread),
    ):
        app.add_api_route(path, endpoint, methods=[method], dependencies=[Depends(document_access)])
    return app
