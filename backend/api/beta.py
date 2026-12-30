"""Opt-in local Beta application. No legacy chat, monitor or model routes."""
import asyncio
import uuid
import os
import time
import json
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field

from application.beta_runtime import BetaRuntime, project
from application.private_receipt import Stop
from application.private_turn import PrivateTurns
from core.access import session_cookie
from core.ticket_profile import BETA, V010

from api.auth import router
from api.beta_h11 import BetaH11, close_unfinished
from auth.auth_service import AuthService
from auth.session_store import SessionStore
from core.access import authenticate_request


ERRORS = {
    401: ("login_expired", "请重新登录"),
    403: ("wrong_conversation", "登录或会话已变化"),
    409: ("request_conflict", "请核对原问题后重新查询"),
    422: ("invalid_request", "请求参数无效"),
    503: ("turn_unavailable", "暂时无法查询，请稍后核对"),
    504: ("turn_timeout", "本轮超时，请用原问题重试"),
}


def failure(status, code=None):
    status = status if status in ERRORS else 503
    default, message = ERRORS[status]
    allowed = {409: {"answer_unavailable", "retry_context_changed"},
               503: {"auth_unavailable", "verification_unavailable", "verification_timeout", "stale_turn"}}
    return JSONResponse(dict(status="failed", detail=message, retryable=status in (503, 504),
        error_code=code if code in allowed.get(status, ()) else default),
        status_code=status, headers={"Cache-Control":"no-store"})


class Chat(BaseModel):
    message: str = Field(min_length=1, max_length=12000)
    client_request_id: str | None = Field(None, min_length=1, max_length=128)
    conv_id: str | None = Field(None, min_length=1, max_length=128)


async def chat(body: Chat, request: Request):
    if "pw.h11" not in request.scope:
        return failure(503)
    runtime, auth = request.app.state.beta, request.app.state.auth
    account = request.state.account
    client = body.client_request_id or uuid.uuid4().hex
    conv = body.conv_id or str(uuid.uuid5(uuid.UUID(account.session_id), client))
    try:
        runtime.source()
        beta = await PrivateTurns.from_login(auth, request.cookies[session_cookie(request)], conv,
            runtime.keys, runtime.flow, runtime.source, **runtime.options)
        if (beta.identity.user, beta.identity.login) != (account.user_id, account.session_id):
            raise Stop(403, "wrong_conversation")
        if not body.conv_id:
            remaining = account.expires_at - int(auth.sessions.clock())
            if remaining <= 0:
                raise Stop(401, "login_expired")
            await beta.enroll(remaining)
        if body.conv_id:
            beta.expected_view = request.headers.get("x-pw-view", "")
        delivery = await runtime.execute(beta, client, body.message)
        payload = project(delivery.result)
        request.state.delivery = delivery
        return JSONResponse(payload, status_code=503 if payload["status"] == "failed" else 200)
    except TimeoutError:
        return failure(504)
    except Stop as exc:
        return failure(exc.status, exc.error_code)


def create_app(users, redis, snapshot, key, **options):
    managed = options.pop("managed", False)

    @asynccontextmanager
    async def lifespan(app):
        try:
            if managed:
                await redis.ping()
                # Local deployments use dedicated instances. Refuse accidental reuse.
                if app.state.beta.profile == V010:
                    async for name in redis.scan_iter(count=256):
                        if not name.startswith(V010.prefix):
                            raise ValueError("dedicated v010 Redis required")
                elif await anext(redis.scan_iter(match=V010.prefix + "*"), None) is not None:
                    raise ValueError("v010 Redis cannot serve Beta")
            if app.state.beta.profile == V010:
                async with app.state.beta.flow.weather.started():
                    yield
            else:
                yield
        finally:
            app.state.beta.enabled = False
            if managed:
                await redis.aclose()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.beta = BetaRuntime(snapshot, key, **options)
    app.state.auth = AuthService(users, SessionStore(redis, profile=app.state.beta.profile))
    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        return failure(422)

    app.include_router(router)
    app.middleware("http")(authenticate_request)
    app.post("/chat")(chat)
    app.add_middleware(PrivateResponse)
    return app


class PrivateResponse:
    """Hold the entire response outside BaseHTTPMiddleware until it is releasable."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] != "/chat":
            return await self.app(scope, receive, send)
        start = None
        data = bytearray()
        complete = started = False

        async def collect(message):
            nonlocal start, complete
            if message["type"] == "http.response.start" and start is None:
                start = message
            elif message["type"] == "http.response.body" and start and not complete:
                if len(data) + len(message["body"]) > 128 * 1024:
                    raise Stop(503, "turn_unavailable")
                data.extend(message["body"])
                complete = not message.get("more_body", False)
            else:
                raise Stop(503, "turn_unavailable")

        try:
            await self.app(scope, receive, collect)
            if not complete:
                raise Stop(503, "turn_unavailable")
            delivery = scope.get("state", {}).pop("delivery", None)
            if delivery is None:
                if start["status"] < 400:
                    raise Stop(503, "turn_unavailable")
                started = True
                await failure(start["status"], json.loads(data).get("error_code"))(scope, receive, send)
                return
            runtime = delivery.runtime
            await runtime.observe("buffered")
            async with delivery.guarded() as (snap, lease):
                response = None
                live_list = False

                def prepare(message):
                    nonlocal response, live_list
                    if message["type"] == "http.response.start":
                        payload, view = delivery.public(snap)
                        headers = {"Cache-Control": "no-store"}
                        headers["X-PW-Mode"] = runtime.profile.protocol
                        if view:
                            headers["X-PW-View"] = view
                        live_list = bool(view and snap.receipt["kind"] == "list")
                        response = JSONResponse(payload, status_code=start["status"], headers=headers)
                        if len(response.body) > 128 * 1024:
                            raise Stop(503, "turn_unavailable")
                        message.update(status=response.status_code, headers=response.raw_headers)
                    elif live_list and not delivery.current_list(snap):
                        # Headers (including content length and view) are already on the wire.
                        raise Stop(409, "retry_context_changed")
                    else:
                        message["body"] = response.body

                cycle = scope["pw.h11"]
                try:
                    await cycle.flow.write(send, {"type":"http.response.start"}, delivery, snap, lease, prepare)
                    await runtime.observe("before_body")
                    await cycle.flow.write(send, {"type":"http.response.body"}, delivery, snap, lease, prepare)
                except asyncio.CancelledError:
                    close_unfinished(cycle)
                    raise
                finally:
                    started = cycle.response_started
            return
        except Stop as exc:
            code, status = exc.error_code, exc.status
        except TimeoutError:
            code, status = "turn_timeout", 504
        except Exception:
            code, status = "turn_unavailable", 503
        cycle = scope.get("pw.h11")
        if cycle is not None and (started or cycle.flow.write_paused or cycle.disconnected):
            # An error cannot replace sent headers or wait again on a blocked connection.
            close_unfinished(cycle)
            return
        if started:
            raise RuntimeError("incomplete private response") from None
        await failure(status, code)(scope, receive, send)


def local_app(config):
    """Explicit local-only bootstrap. The user-facing application never mounts legacy routes."""
    if (config.get("PW_BETA_ENABLED") != "1" or config.get("PW_ROUTING_MODE") != "ticket"
            or config.get("PW_RUNTIME_PROFILE") == "v010"):
        raise ValueError("Beta ticket mode not enabled")
    key = bytes.fromhex(config.get("PW_BETA_KEY", ""))
    if len(key) < 32:
        raise ValueError("Beta key required")
    return assemble_local(config, BETA, key, int(config["PW_BETA_REDIS_PORT"]))


def assemble_local(config, profile, key, port, *, clock=time.time, weather=None):
    from redis.asyncio import Redis
    from auth.user_repository import UserRepository
    from ticketing.private import build_snapshot
    from ticketing.private.models import Bundle

    users = UserRepository(config["PW_ACCOUNT_DB"])
    users.check_ready()
    bundle = json.loads(Path(config["PW_PRIVATE_DATA"]).read_bytes())
    owners = {order.access.owner_user_id for order in Bundle.model_validate(bundle).orders}
    if not all(users.active(uid) for uid in owners):
        raise ValueError("unknown or inactive simulated owner")
    snapshot = build_snapshot(bundle, account_keys=owners, catalog=config["PW_CATALOG_DB"],
                              run_dir=config["PW_PRIVATE_DIR"])
    retriever = None
    if config.get("PW_POLICY_RETRIEVAL") == "active":
        if not os.getenv("PW_POLICY_INDEX_PATH") or not os.getenv("PW_POLICY_MODEL_DIR"):
            raise ValueError("local policy resources required")
        from knowledge import load_corpus
        from knowledge.index import PolicyIndex
        from knowledge.retrieval import PolicyRetriever
        index = PolicyIndex(load_corpus(), "v010" if profile == V010 else "live")
        index.prepare()
        retriever = PolicyRetriever(index, mode="active")
    redis = Redis(host="127.0.0.1", port=port,
                  socket_timeout=3, socket_connect_timeout=3, decode_responses=True)
    return create_app(users, redis, snapshot, key, retriever=retriever, managed=True,
                      profile=profile.protocol, clock=clock, weather=weather)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(local_app(os.environ), host="127.0.0.1", port=int(os.getenv("PW_BETA_HTTP_PORT", "18000")),
                workers=1, access_log=False, http=BetaH11, ws="none")
