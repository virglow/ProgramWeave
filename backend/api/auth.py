from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field, SecretStr

from auth.auth_service import TooManyAttempts
from core.access import production, session_cookie

router = APIRouter(prefix="/auth")


class Login(BaseModel):
    username: str = Field(min_length=1, max_length=80)
    password: SecretStr = Field(min_length=1, max_length=256)


def profile(user, response, sessions):
    if getattr(sessions, "profile", None) is not None:
        response.headers["X-PW-Mode"] = sessions.profile.protocol
    response.headers["X-CSRF-Token"] = user.csrf
    return {"user_id": user.user_id, "nickname": user.nickname,
            "expires_in": max(0, user.expires_at - int(sessions.clock())), "idle_seconds": sessions.idle}


@router.post("/login")
async def login(body: Login, request: Request, response: Response):
    auth = request.app.state.auth
    try:
        result = await auth.login(body.username.strip(), body.password.get_secret_value(),
                                  request.client.host if request.client else "local", request.cookies.get(session_cookie(request)))
    except TooManyAttempts:
        raise HTTPException(429, "尝试次数过多，请稍后再试") from None
    if not result:
        raise HTTPException(401, "账号或密码错误")
    user, token = result
    response.set_cookie(session_cookie(request), token, max_age=auth.sessions.lifetime, httponly=True,
                        secure=production(), samesite="strict", path="/")
    return profile(user, response, auth.sessions)


@router.get("/me")
async def me(request: Request, response: Response):
    return profile(request.state.account, response, request.app.state.auth.sessions)


@router.post("/logout")
async def logout(request: Request, response: Response):
    await request.app.state.auth.sessions.revoke(request.cookies[session_cookie(request)])
    response.delete_cookie(session_cookie(request), httponly=True, secure=production(), samesite="strict", path="/")
    return {"ok": True}
