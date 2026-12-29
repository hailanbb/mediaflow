"""单管理员 (admin) Web 登录、首次设密、退出与修改密码 API 路由 (/api/auth/*)。"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.config import get_settings
from app.services.admin_auth_service import (
    ADMIN_USERNAME,
    MF_SESSION_COOKIE,
    AdminAlreadyInitializedError,
    AdminAuthError,
    AdminInvalidCredentialsError,
    AdminNotInitializedError,
    AdminPasswordMismatchError,
    AdminRateLimitError,
    authenticate_admin,
    change_admin_password,
    check_request_csrf_origin,
    get_public_auth_metadata,
    revoke_session_token,
    resolve_request_admin_auth,
    setup_initial_password,
)

router = APIRouter()

_NO_STORE_HEADERS = {"Cache-Control": "no-store"}


class SetupPasswordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(default=ADMIN_USERNAME, max_length=64)
    password: str = Field(..., min_length=1, max_length=256)
    confirm_password: str | None = Field(default=None, max_length=256)
    remember_me: bool = Field(default=False)


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=256)
    remember_me: bool = Field(default=False)


class ChangePasswordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    current_password: str = Field(..., min_length=1, max_length=256)
    new_password: str = Field(..., min_length=1, max_length=256)
    confirm_password: str | None = Field(default=None, max_length=256)


def _client_ip(request: Request) -> str:
    xf_for = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if xf_for:
        return xf_for
    if request.client and request.client.host:
        return str(request.client.host).strip()
    return "unknown"


def _is_https_request(request: Request) -> bool:
    if request.url.scheme.lower() == "https":
        return True
    xf_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return xf_proto == "https"


def _apply_session_cookie(
    response: JSONResponse,
    request: Request,
    token: str,
    max_age: int,
) -> None:
    response.set_cookie(
        key=MF_SESSION_COOKIE,
        value=token,
        max_age=max_age,
        httponly=True,
        samesite="lax",
        secure=_is_https_request(request),
        path="/",
    )


def _clear_session_cookie(response: JSONResponse, request: Request) -> None:
    response.delete_cookie(
        key=MF_SESSION_COOKIE,
        httponly=True,
        samesite="lax",
        secure=_is_https_request(request),
        path="/",
    )


@router.get("/status")
async def auth_status(request: Request) -> JSONResponse:
    """查询当前系统登录门禁、初始化状态与当前会话信息（禁止缓存）。"""
    settings = get_settings()
    meta = get_public_auth_metadata(settings)
    auth_res = resolve_request_admin_auth(request, settings)
    authenticated = bool(auth_res.get("authenticated"))
    sess = auth_res.get("session") or {}

    payload = {
        "auth_enabled": bool(meta["auth_enabled"]),
        "initialized": bool(meta["initialized"]),
        "corrupted": bool(meta.get("corrupted", False)),
        "authenticated": authenticated if meta["auth_enabled"] or bool(settings.auth_token) else True,
        "username": ADMIN_USERNAME if (authenticated or not (meta["auth_enabled"] or bool(settings.auth_token))) else None,
        "auth_method": auth_res.get("method") if authenticated else None,
        "remember_me": bool(sess.get("remember_me", False)) if authenticated else False,
        "expires_at": sess.get("expires_at_iso") if authenticated else None,
        "password_updated_at": meta.get("password_updated_at") if authenticated else None,
    }
    return JSONResponse(payload, headers=_NO_STORE_HEADERS)


@router.post("/setup")
async def auth_setup(body: SetupPasswordRequest, request: Request) -> JSONResponse:
    """首次访问初始化 `admin` 登录密码（仅未初始化状态可执行一次，完成后自动登录）。"""
    if not check_request_csrf_origin(request):
        raise HTTPException(status_code=403, detail="跨站请求来源校验失败")
    if str(body.username or "").strip() != ADMIN_USERNAME:
        raise HTTPException(status_code=400, detail="管理员用户名固定为 admin")

    settings = get_settings()
    try:
        token, max_age, sess_meta = await setup_initial_password(
            body.password,
            confirm_password=body.confirm_password,
            remember_me=body.remember_me,
            data_dir=settings.data_dir,
        )
    except AdminAlreadyInitializedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except AdminAuthError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    resp = JSONResponse(
        {
            "ok": True,
            "initialized": True,
            "authenticated": True,
            "username": ADMIN_USERNAME,
            "remember_me": bool(sess_meta["remember_me"]),
            "expires_at": sess_meta["expires_at_iso"],
            "password_updated_at": sess_meta.get("password_updated_at"),
            "message": "管理员初始密码设置成功，已自动登录",
        },
        headers=_NO_STORE_HEADERS,
    )
    _apply_session_cookie(resp, request, token, max_age)
    return resp


@router.post("/login")
async def auth_login(body: LoginRequest, request: Request) -> JSONResponse:
    """`admin` 账号密码登录（默认保持 24 小时，勾选“记住我”保持 30 天）。"""
    if not check_request_csrf_origin(request):
        raise HTTPException(status_code=403, detail="跨站请求来源校验失败")

    settings = get_settings()
    client_ip = _client_ip(request)
    try:
        token, max_age, sess_meta = await authenticate_admin(
            body.username,
            body.password,
            remember_me=body.remember_me,
            client_ip=client_ip,
            data_dir=settings.data_dir,
        )
    except AdminRateLimitError as exc:
        return JSONResponse(
            status_code=429,
            content={"detail": str(exc), "retry_after_seconds": exc.retry_after_seconds},
            headers={**_NO_STORE_HEADERS, "Retry-After": str(exc.retry_after_seconds)},
        )
    except AdminNotInitializedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except AdminInvalidCredentialsError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except AdminAuthError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    resp = JSONResponse(
        {
            "ok": True,
            "initialized": True,
            "authenticated": True,
            "username": ADMIN_USERNAME,
            "remember_me": bool(sess_meta["remember_me"]),
            "expires_at": sess_meta["expires_at_iso"],
            "password_updated_at": sess_meta.get("password_updated_at"),
            "message": "登录成功",
        },
        headers=_NO_STORE_HEADERS,
    )
    _apply_session_cookie(resp, request, token, max_age)
    return resp


@router.post("/logout")
async def auth_logout(request: Request) -> JSONResponse:
    """退出当前登录会话并吊销当前 Cookie 令牌。"""
    if not check_request_csrf_origin(request):
        raise HTTPException(status_code=403, detail="跨站请求来源校验失败")

    settings = get_settings()
    cookie_token = request.cookies.get(MF_SESSION_COOKIE)
    if cookie_token:
        await revoke_session_token(cookie_token, data_dir=settings.data_dir)

    resp = JSONResponse({"ok": True, "authenticated": False, "message": "已退出登录"}, headers=_NO_STORE_HEADERS)
    _clear_session_cookie(resp, request)
    return resp


@router.post("/change-password")
async def auth_change_password(body: ChangePasswordRequest, request: Request) -> JSONResponse:
    """已登录管理员修改密码（验证当前密码，修改后所有其他设备会话立即失效，本机自动续期新会话）。"""
    settings = get_settings()
    auth_res = resolve_request_admin_auth(request, settings)
    if auth_res.get("method") == "cookie_csrf_blocked" or not check_request_csrf_origin(request):
        raise HTTPException(status_code=403, detail="跨站请求来源校验失败")
    if not auth_res.get("authenticated"):
        raise HTTPException(status_code=401, detail="未登录或会话已过期，请重新登录")

    cur_sess = auth_res.get("session") or {}
    preserve_remember = bool(cur_sess.get("remember_me", False))
    # 若通过 MF_AUTH_TOKEN Bearer 调用改密且尚未经过原密码校验，依然强制校验 current_password
    try:
        token, max_age, sess_meta = await change_admin_password(
            body.current_password,
            body.new_password,
            confirm_password=body.confirm_password,
            preserve_remember_me=preserve_remember,
            verify_current=True,
            data_dir=settings.data_dir,
        )
    except AdminNotInitializedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except AdminPasswordMismatchError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except AdminAuthError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    resp = JSONResponse(
        {
            "ok": True,
            "username": ADMIN_USERNAME,
            "remember_me": bool(sess_meta["remember_me"]),
            "expires_at": sess_meta["expires_at_iso"],
            "password_updated_at": sess_meta.get("password_updated_at"),
            "message": "密码已修改，其他设备的登录会话已自动失效",
        },
        headers=_NO_STORE_HEADERS,
    )
    if auth_res.get("method") == "session_cookie":
        _apply_session_cookie(resp, request, token, max_age)
    return resp
