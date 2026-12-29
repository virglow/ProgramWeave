"""用户应用的默认拒绝策略。内部工具不挂载到用户应用。"""
import os
import secrets
import sqlite3

from fastapi.responses import JSONResponse
from redis.exceptions import RedisError
from core.runtime_profile import alpha_offline

COOKIE = "pw_session"


def session_cookie(request=None):
    if request is not None and getattr(request.app.state, "beta", None) is not None:
        return "pw_beta_session"
    return "pw_alpha_session" if alpha_offline() else COOKIE


def production():
    return os.getenv("ECHOMIND_ENV", "development").lower() != "development"


def same_origin(request):
    if request.headers.get("sec-fetch-site") not in (None, "same-origin"):
        return False
    origin = request.headers.get("origin")
    scheme = "https" if production() else request.url.scheme
    return not origin or origin == f"{scheme}://{request.url.netloc}"


async def authenticate_request(request, call_next):
    route = (request.method, request.url.path)
    if route == ("GET", "/health"):
        return await call_next(request)
    login = route == ("POST", "/auth/login")
    token = request.cookies.get(session_cookie(request))
    if not login and not token:
        return JSONResponse({"detail": "请先登录"}, status_code=401)
    if not same_origin(request):
        return JSONResponse({"detail": "请求来源无效"}, status_code=403)
    auth = getattr(request.app.state, "auth", None)
    if auth is None:
        return JSONResponse({"detail": "认证服务不可用"}, status_code=503)
    try:
        if login:
            if request.headers.get("x-pw-request") != "login":
                return JSONResponse({"detail": "登录请求无效"}, status_code=403)
        else:
            probe = (route == ("GET", "/auth/me") and request.headers.get("x-pw-probe") == "1"
                     and getattr(request.app.state, "beta", None) is not None)
            user = await (auth.recheck(token) if probe else auth.authenticate(token))
            if user is None:
                return JSONResponse({"detail": "登录已失效"}, status_code=401)
            if route not in {("GET", "/auth/me"), ("POST", "/auth/logout"), ("POST", "/chat")}:
                return JSONResponse({"detail": "无访问权限"}, status_code=403)
            if request.method == "POST" and not secrets.compare_digest(
                    request.headers.get("x-csrf-token", "").encode(), user.csrf.encode()):
                return JSONResponse({"detail": "登录上下文已变更"}, status_code=403)
            request.state.account = user
        result = await call_next(request)
        result.headers["Cache-Control"] = "no-store"
        return result
    except (RedisError, sqlite3.Error):
        return JSONResponse({"detail": "服务暂不可用"}, status_code=503)
