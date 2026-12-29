"""单管理员 (admin) 登录认证、密码哈希持久化、签名会话与防爆破服务。

设计要点：
1. 固定唯一管理员账号 `admin`，不支持多用户注册；
2. 无内置默认弱口令：首次访问需通过初始化流程设置 `admin` 密码（支持服务器 `mf` 面板 CLI 重置）；
3. 凭证独立持久化于 `${MF_DATA_DIR}/admin_auth.json`（原子替换 + 0600 权限 + 文件签名热加载），不受业务 SQLite 回滚影响，CLI 改密无需重启容器即刻生效；
4. 会话采用 `HttpOnly` 签名令牌（默认保持 24 小时，勾选“记住我”保持 30 天），内嵌 `session_epoch`：修改或重置密码后自增代次，所有旧会话立即失效；主动退出登录将 `jti` 记入吊销表防止重放。
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
import math
import os
from pathlib import Path
import secrets
import sys
import time
from typing import Any
from urllib.parse import urlparse

from fastapi import Request

from app.config import Settings, get_settings

_log = logging.getLogger("mediaflow.admin_auth")

ADMIN_USERNAME = "admin"
MF_SESSION_COOKIE = "mf_session"

DEFAULT_SESSION_TTL_SECONDS = 24 * 3600          # 默认保持 24 小时
REMEMBER_ME_SESSION_TTL_SECONDS = 30 * 24 * 3600 # 勾选“记住我”保持 30 天

MIN_PASSWORD_LEN = 6
MAX_PASSWORD_LEN = 128

LOGIN_WINDOW_SECONDS = 300
LOGIN_MAX_FAILURES = 8
LOGIN_LOCKOUT_SECONDS = 300

_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_PBKDF2_ITERATIONS = 600_000
_DKLEN = 32

_WRITE_LOCK = asyncio.Lock()
_DUMMY_SALT = b"mediaflow_admin_dummy_salt_v2648"

# 进程内文件签名缓存（自动感知 CLI 跨进程改密/重置）
_AUTH_CACHE: dict[str, Any] = {
    "path": "",
    "sig": None,
    "state": None,
}

# 按客户端 IP 的登录失败滑动窗口限流状态: ip -> {"failures": [ts, ...], "locked_until": ts}
_LOGIN_ATTEMPTS: dict[str, dict[str, Any]] = {}


class AdminAuthError(Exception):
    """认证领域基础异常。"""


class AdminAlreadyInitializedError(AdminAuthError):
    """管理员已完成首次密码初始化。"""


class AdminNotInitializedError(AdminAuthError):
    """管理员尚未设置初始密码。"""


class AdminInvalidCredentialsError(AdminAuthError):
    """用户名或密码错误。"""


class AdminPasswordMismatchError(AdminAuthError):
    """修改密码时当前密码校验失败。"""


class AdminRateLimitError(AdminAuthError):
    """登录失败次数过多触发临时锁定。"""

    def __init__(self, message: str, retry_after_seconds: int) -> None:
        super().__init__(message)
        self.retry_after_seconds = max(1, int(retry_after_seconds))


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_web_auth_enabled(settings: Settings | None = None) -> bool:
    """判定当前运行环境是否启用 Web 管理员登录门禁。

    - 生产与常规运行默认启用 (True)；
    - 离线隔离单测 (`MEDIAFLOW_ISOLATED_TEST=1`) 若未显式指定 `MF_WEB_AUTH_ENABLED`，默认关闭以保持既有 100+ 业务测试套件免登录直测；
    - 显式设置 `MF_WEB_AUTH_ENABLED=true/false` 时始终以显式配置为准。
    """
    cfg = settings or get_settings()
    explicit = getattr(cfg, "web_auth_enabled", None)
    if explicit is not None:
        return bool(explicit)
    if os.environ.get("MEDIAFLOW_ISOLATED_TEST") == "1":
        return False
    return True


def admin_auth_file_path(data_dir: str | Path | None = None) -> Path:
    """返回管理员认证状态文件路径 (${MF_DATA_DIR}/admin_auth.json)。"""
    if data_dir is not None:
        return Path(data_dir) / "admin_auth.json"
    cfg = get_settings()
    return Path(cfg.data_dir) / "admin_auth.json"


def _stat_signature(path: Path) -> tuple[bool, int, int, int, int]:
    try:
        st = path.stat()
        return (True, int(st.st_mtime_ns), int(st.st_size), int(st.st_ctime_ns), int(getattr(st, "st_ino", 0)))
    except OSError:
        return (False, 0, 0, 0, 0)


def _default_uninitialized_state() -> dict[str, Any]:
    return {
        "version": 1,
        "username": ADMIN_USERNAME,
        "initialized": False,
        "password_algo": "",
        "password_salt": "",
        "password_hash": "",
        "session_secret": "",
        "session_epoch": 0,
        "password_updated_at": None,
        "revoked_sessions": {},
    }


def _normalize_loaded_state(raw: Any) -> dict[str, Any]:
    base = _default_uninitialized_state()
    if not isinstance(raw, dict):
        return base
    algo = str(raw.get("password_algo") or "").strip()
    salt = str(raw.get("password_salt") or "").strip()
    phash = str(raw.get("password_hash") or "").strip()
    secret = str(raw.get("session_secret") or "").strip()
    initialized = bool(raw.get("initialized")) and bool(algo and salt and phash)
    try:
        epoch = max(0, int(raw.get("session_epoch") or 0))
    except (TypeError, ValueError):
        epoch = 0
    revoked_raw = raw.get("revoked_sessions")
    revoked: dict[str, int] = {}
    now_ts = int(time.time())
    if isinstance(revoked_raw, dict):
        for k, v in revoked_raw.items():
            jti = str(k or "").strip()
            if not jti:
                continue
            try:
                exp = int(v)
            except (TypeError, ValueError):
                continue
            if exp > now_ts:
                revoked[jti] = exp
    updated_at = raw.get("password_updated_at")
    return {
        "version": 1,
        "username": ADMIN_USERNAME,
        "initialized": initialized,
        "password_algo": algo if initialized else "",
        "password_salt": salt if initialized else "",
        "password_hash": phash if initialized else "",
        "session_secret": secret,
        "session_epoch": epoch,
        "password_updated_at": str(updated_at).strip() if updated_at else None,
        "revoked_sessions": revoked,
    }


def _load_state_sync(data_dir: str | Path | None = None, *, bypass_cache: bool = False) -> dict[str, Any]:
    path = admin_auth_file_path(data_dir)
    sig = _stat_signature(path)
    path_str = str(path)
    if (
        not bypass_cache
        and _AUTH_CACHE.get("path") == path_str
        and _AUTH_CACHE.get("sig") == sig
        and isinstance(_AUTH_CACHE.get("state"), dict)
    ):
        return _AUTH_CACHE["state"]

    if not sig[0]:
        state = _default_uninitialized_state()
    else:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            state = _normalize_loaded_state(raw)
        except Exception as exc:
            _log.error("读取 admin_auth.json 失败 (%s): %s", path, type(exc).__name__)
            # Fail-Closed：文件损坏时若已存在文件，不允许退回公开未初始化设密态覆盖，保持不可登录直至管理员用 mf 面板重置
            state = {
                **_default_uninitialized_state(),
                "corrupted": True,
            }

    _AUTH_CACHE["path"] = path_str
    _AUTH_CACHE["sig"] = sig
    _AUTH_CACHE["state"] = state
    return state


def _atomic_write_state_sync(state: dict[str, Any], data_dir: str | Path | None = None) -> None:
    path = admin_auth_file_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    now_ts = int(time.time())
    raw_revoked = state.get("revoked_sessions") or {}
    clean_revoked = {
        str(k): int(v)
        for k, v in raw_revoked.items()
        if str(k).strip() and int(v) > now_ts
    }
    payload = {
        "version": 1,
        "username": ADMIN_USERNAME,
        "initialized": bool(state.get("initialized")),
        "password_algo": str(state.get("password_algo") or ""),
        "password_salt": str(state.get("password_salt") or ""),
        "password_hash": str(state.get("password_hash") or ""),
        "session_secret": str(state.get("session_secret") or secrets.token_hex(32)),
        "session_epoch": int(state.get("session_epoch") or 0),
        "password_updated_at": state.get("password_updated_at"),
        "revoked_sessions": clean_revoked,
    }
    serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    tmp_path = path.parent / f".admin_auth.json.tmp.{os.getpid()}.{secrets.token_hex(6)}"
    try:
        tmp_path.write_text(serialized, encoding="utf-8")
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass

    # 刷新本进程缓存
    _AUTH_CACHE["path"] = str(path)
    _AUTH_CACHE["sig"] = _stat_signature(path)
    _AUTH_CACHE["state"] = _normalize_loaded_state(payload)


def invalidate_admin_auth_cache() -> None:
    _AUTH_CACHE["path"] = ""
    _AUTH_CACHE["sig"] = None
    _AUTH_CACHE["state"] = None


def reset_login_rate_limits() -> None:
    _LOGIN_ATTEMPTS.clear()


def is_admin_initialized(settings: Settings | None = None) -> bool:
    cfg = settings or get_settings()
    st = _load_state_sync(cfg.data_dir)
    if st.get("corrupted"):
        # 损坏状态下视为已占用（禁止未授权 /setup 覆盖），仅允许通过登录报错提示或 CLI 重置
        return True
    return bool(st.get("initialized"))


def get_public_auth_metadata(settings: Settings | None = None) -> dict[str, Any]:
    cfg = settings or get_settings()
    st = _load_state_sync(cfg.data_dir)
    corrupted = bool(st.get("corrupted"))
    return {
        "auth_enabled": is_web_auth_enabled(cfg),
        "initialized": True if corrupted else bool(st.get("initialized")),
        "corrupted": corrupted,
        "password_updated_at": st.get("password_updated_at"),
    }


def validate_password_format(password: Any, *, field_label: str = "密码") -> str:
    if not isinstance(password, str):
        raise ValueError(f"{field_label}格式无效")
    if "\x00" in password:
        raise ValueError(f"{field_label}包含非法字符")
    if not password or not password.strip():
        raise ValueError(f"{field_label}不能为空或纯空白字符")
    if len(password) < MIN_PASSWORD_LEN:
        raise ValueError(f"{field_label}长度不能少于 {MIN_PASSWORD_LEN} 位")
    if len(password) > MAX_PASSWORD_LEN:
        raise ValueError(f"{field_label}长度不能超过 {MAX_PASSWORD_LEN} 位")
    return password


def _hash_password(password: str, salt: bytes | None = None) -> tuple[str, str, str]:
    salt_bytes = salt if salt is not None else secrets.token_bytes(16)
    pwd_bytes = password.encode("utf-8")
    if hasattr(hashlib, "scrypt"):
        dk = hashlib.scrypt(
            pwd_bytes,
            salt=salt_bytes,
            n=_SCRYPT_N,
            r=_SCRYPT_R,
            p=_SCRYPT_P,
            dklen=_DKLEN,
        )
        algo = f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}"
    else:
        dk = hashlib.pbkdf2_hmac("sha256", pwd_bytes, salt_bytes, _PBKDF2_ITERATIONS, dklen=_DKLEN)
        algo = f"pbkdf2_sha256${_PBKDF2_ITERATIONS}"
    return algo, salt_bytes.hex(), dk.hex()


def _verify_password_hash(password: str, algo: str, salt_hex: str, expected_hash_hex: str) -> bool:
    try:
        salt_bytes = bytes.fromhex(salt_hex)
        expected_bytes = bytes.fromhex(expected_hash_hex)
    except ValueError:
        return False
    pwd_bytes = (password or "").encode("utf-8")
    try:
        if algo.startswith("scrypt$") and hasattr(hashlib, "scrypt"):
            parts = algo.split("$")
            n_val = int(parts[1])
            r_val = int(parts[2])
            p_val = int(parts[3])
            dk = hashlib.scrypt(
                pwd_bytes,
                salt=salt_bytes,
                n=n_val,
                r=r_val,
                p=p_val,
                dklen=len(expected_bytes),
            )
        elif algo.startswith("pbkdf2_sha256$"):
            parts = algo.split("$")
            iters = int(parts[1])
            dk = hashlib.pbkdf2_hmac("sha256", pwd_bytes, salt_bytes, iters, dklen=len(expected_bytes))
        else:
            return False
    except Exception:
        return False
    return hmac.compare_digest(dk, expected_bytes)


def _dummy_verify(password: str) -> None:
    """常量级耗时兜底计算，避免通过响应时差枚举账号或初始化状态。"""
    _hash_password(password or "dummy_password", salt=_DUMMY_SALT)


def _check_rate_limit(client_ip: str) -> None:
    key = (client_ip or "unknown").strip() or "unknown"
    now = time.monotonic()
    rec = _LOGIN_ATTEMPTS.get(key)
    if not rec:
        return
    locked_until = float(rec.get("locked_until") or 0.0)
    if locked_until > now:
        remain = max(1, int(math.ceil(locked_until - now)))
        mins = max(1, int(math.ceil(remain / 60.0)))
        raise AdminRateLimitError(
            f"登录尝试过于频繁，请约 {mins} 分钟（{remain} 秒）后再试",
            retry_after_seconds=remain,
        )
    cutoff = now - LOGIN_WINDOW_SECONDS
    rec["failures"] = [ts for ts in rec.get("failures", []) if ts > cutoff]
    if not rec["failures"]:
        _LOGIN_ATTEMPTS.pop(key, None)


def _record_login_failure(client_ip: str) -> None:
    key = (client_ip or "unknown").strip() or "unknown"
    now = time.monotonic()
    cutoff = now - LOGIN_WINDOW_SECONDS
    rec = _LOGIN_ATTEMPTS.setdefault(key, {"failures": [], "locked_until": 0.0})
    failures = [ts for ts in rec.get("failures", []) if ts > cutoff]
    failures.append(now)
    rec["failures"] = failures
    if len(failures) >= LOGIN_MAX_FAILURES:
        rec["locked_until"] = now + LOGIN_LOCKOUT_SECONDS


def _clear_login_failures(client_ip: str) -> None:
    key = (client_ip or "unknown").strip() or "unknown"
    _LOGIN_ATTEMPTS.pop(key, None)


def _issue_session_token(state: dict[str, Any], *, remember_me: bool) -> tuple[str, int, dict[str, Any]]:
    ttl = REMEMBER_ME_SESSION_TTL_SECONDS if remember_me else DEFAULT_SESSION_TTL_SECONDS
    now_ts = int(time.time())
    exp_ts = now_ts + ttl
    epoch = int(state.get("session_epoch") or 1)
    rem_flag = 1 if remember_me else 0
    jti = secrets.token_hex(12)
    secret = str(state.get("session_secret") or "")
    if not secret:
        raise AdminAuthError("会话签名密钥未就绪")
    body = f"v1.{epoch}.{now_ts}.{exp_ts}.{rem_flag}.{jti}"
    sig = hmac.new(secret.encode("utf-8"), body.encode("utf-8"), hashlib.sha256).hexdigest()
    token = f"{body}.{sig}"
    exp_iso = datetime.fromtimestamp(exp_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    meta = {
        "username": ADMIN_USERNAME,
        "epoch": epoch,
        "issued_at": now_ts,
        "expires_at": exp_ts,
        "expires_at_iso": exp_iso,
        "remember_me": bool(remember_me),
        "jti": jti,
    }
    return token, ttl, meta


def verify_session_token(
    token: str | None,
    *,
    data_dir: str | Path | None = None,
) -> dict[str, Any] | None:
    """校验 `mf_session` 签名令牌。任何篡改、过期、密码变更代次不符或已退出吊销均返回 None。"""
    if not token or not isinstance(token, str) or len(token) > 512:
        return None
    parts = token.strip().split(".")
    if len(parts) != 7 or parts[0] != "v1":
        return None
    _, epoch_s, iat_s, exp_s, rem_s, jti, sig_hex = parts
    if not jti or len(sig_hex) != 64:
        return None
    try:
        epoch = int(epoch_s)
        iat = int(iat_s)
        exp = int(exp_s)
        rem_flag = int(rem_s)
    except ValueError:
        return None
    if rem_flag not in (0, 1) or exp <= iat:
        return None

    now_ts = int(time.time())
    if now_ts >= exp:
        return None

    state = _load_state_sync(data_dir)
    if state.get("corrupted") or not state.get("initialized"):
        return None
    secret = str(state.get("session_secret") or "")
    if not secret:
        return None
    if epoch != int(state.get("session_epoch") or 0):
        return None

    body = f"v1.{epoch_s}.{iat_s}.{exp_s}.{rem_s}.{jti}"
    expected_sig = hmac.new(secret.encode("utf-8"), body.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig_hex, expected_sig):
        return None

    revoked = state.get("revoked_sessions") or {}
    if jti in revoked:
        return None

    exp_iso = datetime.fromtimestamp(exp, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "username": ADMIN_USERNAME,
        "epoch": epoch,
        "issued_at": iat,
        "expires_at": exp,
        "expires_at_iso": exp_iso,
        "remember_me": bool(rem_flag == 1),
        "jti": jti,
        "password_updated_at": state.get("password_updated_at"),
    }


async def setup_initial_password(
    password: str,
    *,
    confirm_password: str | None = None,
    remember_me: bool = False,
    data_dir: str | Path | None = None,
) -> tuple[str, int, dict[str, Any]]:
    """首次访问初始化 `admin` 密码（仅未初始化时允许执行一次）。"""
    validate_password_format(password, field_label="初始密码")
    if confirm_password is not None and password != confirm_password:
        raise ValueError("两次输入的密码不一致")

    async with _WRITE_LOCK:
        cur = _load_state_sync(data_dir, bypass_cache=True)
        if cur.get("corrupted"):
            raise AdminAuthError("管理员凭证文件异常，请在服务器终端运行 mf 选择重置密码")
        if cur.get("initialized"):
            raise AdminAlreadyInitializedError("管理员密码已完成初始化，请直接登录")

        algo, salt_hex, hash_hex = _hash_password(password)
        now_iso = _utc_now_iso()
        next_epoch = max(1, int(cur.get("session_epoch") or 0) + 1)
        new_state = {
            "version": 1,
            "username": ADMIN_USERNAME,
            "initialized": True,
            "password_algo": algo,
            "password_salt": salt_hex,
            "password_hash": hash_hex,
            "session_secret": secrets.token_hex(32),
            "session_epoch": next_epoch,
            "password_updated_at": now_iso,
            "revoked_sessions": {},
        }
        _atomic_write_state_sync(new_state, data_dir)
        token, ttl, meta = _issue_session_token(new_state, remember_me=remember_me)
        meta["password_updated_at"] = now_iso
        _log.info("管理员账号 admin 已完成首次密码初始化")
        return token, ttl, meta


async def authenticate_admin(
    username: str,
    password: str,
    *,
    remember_me: bool = False,
    client_ip: str = "unknown",
    data_dir: str | Path | None = None,
) -> tuple[str, int, dict[str, Any]]:
    """验证 `admin` 登录并签发会话令牌。"""
    _check_rate_limit(client_ip)

    cur = _load_state_sync(data_dir)
    if cur.get("corrupted"):
        raise AdminAuthError("管理员凭证文件异常，请在服务器终端运行 mf 选择重置密码")
    if not cur.get("initialized"):
        raise AdminNotInitializedError("系统尚未设置管理员初始密码，请刷新页面完成初始化设置")

    clean_user = str(username or "").strip()
    raw_pwd = password if isinstance(password, str) else ""
    if clean_user != ADMIN_USERNAME or not raw_pwd or len(raw_pwd) > MAX_PASSWORD_LEN * 2:
        _dummy_verify(raw_pwd[:MAX_PASSWORD_LEN])
        _record_login_failure(client_ip)
        raise AdminInvalidCredentialsError("用户名或密码错误")

    ok = _verify_password_hash(
        raw_pwd,
        str(cur.get("password_algo") or ""),
        str(cur.get("password_salt") or ""),
        str(cur.get("password_hash") or ""),
    )
    if not ok:
        _record_login_failure(client_ip)
        raise AdminInvalidCredentialsError("用户名或密码错误")

    _clear_login_failures(client_ip)
    async with _WRITE_LOCK:
        latest = _load_state_sync(data_dir, bypass_cache=True)
        if not latest.get("initialized") or latest.get("corrupted"):
            raise AdminNotInitializedError("管理员状态已变更，请重新操作")
        if not latest.get("session_secret") or int(latest.get("session_epoch") or 0) <= 0:
            latest = {
                **latest,
                "session_secret": str(latest.get("session_secret") or secrets.token_hex(32)),
                "session_epoch": max(1, int(latest.get("session_epoch") or 1)),
            }
            _atomic_write_state_sync(latest, data_dir)
        token, ttl, meta = _issue_session_token(latest, remember_me=remember_me)
        meta["password_updated_at"] = latest.get("password_updated_at")
        return token, ttl, meta


async def change_admin_password(
    current_password: str,
    new_password: str,
    *,
    confirm_password: str | None = None,
    preserve_remember_me: bool = False,
    verify_current: bool = True,
    data_dir: str | Path | None = None,
) -> tuple[str, int, dict[str, Any]]:
    """修改 `admin` 密码，自增 `session_epoch` 使旧设备会话全部失效，并为当前会话轮换新令牌。"""
    validate_password_format(new_password, field_label="新密码")
    if confirm_password is not None and new_password != confirm_password:
        raise ValueError("两次输入的新密码不一致")

    async with _WRITE_LOCK:
        cur = _load_state_sync(data_dir, bypass_cache=True)
        if cur.get("corrupted"):
            raise AdminAuthError("管理员凭证文件异常，请在服务器终端运行 mf 选择重置密码")
        if not cur.get("initialized"):
            raise AdminNotInitializedError("管理员密码尚未初始化")

        if verify_current:
            if not isinstance(current_password, str) or not current_password:
                raise AdminPasswordMismatchError("请输入当前密码")
            matched = _verify_password_hash(
                current_password,
                str(cur.get("password_algo") or ""),
                str(cur.get("password_salt") or ""),
                str(cur.get("password_hash") or ""),
            )
            if not matched:
                raise AdminPasswordMismatchError("当前密码不正确")
            if new_password == current_password:
                raise ValueError("新密码不能与当前密码相同")

        algo, salt_hex, hash_hex = _hash_password(new_password)
        now_iso = _utc_now_iso()
        next_epoch = max(1, int(cur.get("session_epoch") or 0) + 1)
        updated_state = {
            "version": 1,
            "username": ADMIN_USERNAME,
            "initialized": True,
            "password_algo": algo,
            "password_salt": salt_hex,
            "password_hash": hash_hex,
            "session_secret": str(cur.get("session_secret") or secrets.token_hex(32)),
            "session_epoch": next_epoch,
            "password_updated_at": now_iso,
            "revoked_sessions": {},
        }
        _atomic_write_state_sync(updated_state, data_dir)
        token, ttl, meta = _issue_session_token(updated_state, remember_me=preserve_remember_me)
        meta["password_updated_at"] = now_iso
        _log.info("管理员账号 admin 已更新登录密码 (epoch=%d)", next_epoch)
        return token, ttl, meta


async def revoke_session_token(
    token: str | None,
    *,
    data_dir: str | Path | None = None,
) -> bool:
    """退出登录时吊销当前会话令牌 jti，防止旧 Cookie 被重放。"""
    sess = verify_session_token(token, data_dir=data_dir)
    if not sess:
        return False
    jti = str(sess.get("jti") or "").strip()
    exp = int(sess.get("expires_at") or 0)
    if not jti or exp <= int(time.time()):
        return False

    async with _WRITE_LOCK:
        cur = _load_state_sync(data_dir, bypass_cache=True)
        if not cur.get("initialized") or cur.get("corrupted"):
            return False
        revoked = dict(cur.get("revoked_sessions") or {})
        revoked[jti] = exp
        cur_updated = {**cur, "revoked_sessions": revoked}
        _atomic_write_state_sync(cur_updated, data_dir)
    return True


def _extract_url_hostname(url_value: str) -> str:
    """从完整 HTTP(S) URL 提取规范化纯主机名（小写、去末尾点号、IPv6 去方括号、忽略端口）。"""
    raw = str(url_value or "").strip()
    if not raw or raw.lower() == "null":
        return ""
    try:
        parsed = urlparse(raw)
        if (parsed.scheme or "").lower() not in ("http", "https"):
            return ""
        _ = parsed.port
        return (parsed.hostname or "").strip().lower().rstrip(".")
    except Exception:
        return ""


def _normalize_origin_key(url_value: str) -> str:
    """将完整 HTTP(S) URL 规范化为 `scheme://host[:non_default_port]` 形式。"""
    raw = str(url_value or "").strip()
    if not raw or raw.lower() == "null":
        return ""
    try:
        parsed = urlparse(raw)
        scheme = (parsed.scheme or "").lower()
        if scheme not in ("http", "https"):
            return ""
        hostname = (parsed.hostname or "").strip().lower().rstrip(".")
        if not hostname:
            return ""
        port = parsed.port
    except Exception:
        return ""
    default_port = 443 if scheme == "https" else 80
    host_part = f"[{hostname}]" if ":" in hostname else hostname
    if port is None or port == default_port:
        return f"{scheme}://{host_part}"
    return f"{scheme}://{host_part}:{port}"


def _extract_host_header_hostname(raw_value: str) -> str:
    """从 Host / X-Forwarded-Host / Forwarded host 等代理头提取规范化纯主机名。"""
    val = str(raw_value or "").strip()
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        val = val[1:-1].strip()
    if not val:
        return ""
    if "://" in val:
        return _extract_url_hostname(val)
    if any(ch.isspace() or ch in "/?#@\\" for ch in val):
        return ""
    try:
        parsed = urlparse(f"http://{val}")
        _ = parsed.port
        return (parsed.hostname or "").strip().lower().rstrip(".")
    except Exception:
        return ""


def _extract_forwarded_param(header_val: str, param_name: str) -> list[str]:
    """解析 RFC 7239 `Forwarded` 请求头中的指定参数值列表（如 `host` / `proto`）。"""
    target = param_name.strip().lower()
    results: list[str] = []
    if not header_val or not target:
        return results
    for segment in str(header_val).split(","):
        for part in segment.split(";"):
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            if k.strip().lower() != target:
                continue
            val = v.strip()
            if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
                val = val[1:-1].replace('\\"', '"').replace("\\\\", "\\").strip()
            if val:
                results.append(val)
    return results


def is_https_request(request: Request) -> bool:
    """判定当前请求是否经由 HTTPS 访问（兼容直连与反代 X-Forwarded-Proto / Forwarded / X-Forwarded-Ssl / X-Url-Scheme）。"""
    if (request.url.scheme or "").lower() == "https":
        return True
    xf_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if xf_proto == "https":
        return True
    if (request.headers.get("x-forwarded-ssl") or "").strip().lower() in ("on", "true", "1"):
        return True
    if (request.headers.get("x-url-scheme") or "").strip().lower() == "https":
        return True
    fwd_protos = _extract_forwarded_param(request.headers.get("forwarded") or "", "proto")
    if fwd_protos and fwd_protos[0].lower() == "https":
        return True
    return False


def _parse_trusted_origins(raw_trusted: str) -> tuple[set[str], set[str]]:
    """解析 `MF_TRUSTED_ORIGINS`（逗号分隔），返回 `(精确 Origin 集合, 纯主机名集合)`。"""
    exact_origins: set[str] = set()
    hostnames: set[str] = set()
    for item in str(raw_trusted or "").split(","):
        entry = item.strip()
        if not entry or entry == "*":
            continue
        if "://" in entry:
            norm = _normalize_origin_key(entry)
            if norm:
                exact_origins.add(norm)
        else:
            h = _extract_host_header_hostname(entry)
            if h:
                hostnames.add(h)
    return exact_origins, hostnames


def _collect_allowed_csrf_hostnames(request: Request) -> set[str]:
    """收集后端直连及标准反向代理头中声明的合法主机名集合。"""
    allowed: set[str] = set()
    for hdr_name in ("host", "x-forwarded-host", "x-original-host", "x-host"):
        raw_hdr = request.headers.get(hdr_name) or ""
        for part in raw_hdr.split(","):
            h = _extract_host_header_hostname(part)
            if h:
                allowed.add(h)
    for fwd_host in _extract_forwarded_param(request.headers.get("forwarded") or "", "host"):
        h = _extract_host_header_hostname(fwd_host)
        if h:
            allowed.add(h)
    url_host = (request.url.hostname or "").strip().lower().rstrip(".")
    if url_host:
        allowed.add(url_host)
    return allowed


def _log_csrf_reject(
    request: Request,
    *,
    reason: str,
    origin_hostname: str = "",
    allowed_hostnames: set[str] | None = None,
) -> None:
    _log.warning(
        "CSRF 来源校验未通过: reason=%s method=%s path=%s sec_fetch_site=%r origin=%r host=%r x_forwarded_host=%r forwarded=%r origin_host=%r allowed_hosts=%s",
        reason,
        request.method,
        request.url.path,
        request.headers.get("sec-fetch-site"),
        request.headers.get("origin"),
        request.headers.get("host"),
        request.headers.get("x-forwarded-host"),
        request.headers.get("forwarded"),
        origin_hostname,
        sorted(allowed_hostnames) if allowed_hostnames else [],
    )


def check_request_csrf_origin(request: Request, settings: Settings | None = None) -> bool:
    """对写操作校验同源请求头（防御跨站表单/脚本携带 Cookie 发起 CSRF，兼容反代与非标准端口）。"""
    if request.method.upper() in ("GET", "HEAD", "OPTIONS"):
        return True

    origin_raw = (request.headers.get("origin") or "").strip()
    referer_raw = (request.headers.get("referer") or "").strip()
    if origin_raw.lower() == "null":
        _log_csrf_reject(request, reason="null_origin")
        return False

    cfg = settings or get_settings()
    trusted_exact, trusted_hosts = _parse_trusted_origins(getattr(cfg, "trusted_origins", ""))
    source_url = origin_raw or referer_raw
    origin_key = _normalize_origin_key(source_url) if source_url else ""

    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch_site in ("same-origin", "none"):
        # Fetch Metadata 由浏览器内核强制生成（Forbidden Header），跨站网页与脚本无法伪造；
        # 在 HTTPS 反向代理改写 Host 或丢弃非标准端口时，以浏览器原生同源声明为准。
        return True
    if sec_fetch_site in ("cross-site", "same-site"):
        if origin_key and origin_key in trusted_exact:
            return True
        _log_csrf_reject(request, reason=f"sec_fetch_site={sec_fetch_site}")
        return False

    # 无 Sec-Fetch-Site 场景（明文 HTTP 局域网/DDNS、老旧浏览器或剥离该头的代理）：
    if not source_url:
        return True

    origin_hostname = _extract_url_hostname(source_url)
    if not origin_hostname:
        _log_csrf_reject(request, reason="invalid_origin_url")
        return False

    if origin_key and origin_key in trusted_exact:
        return True
    if origin_hostname in trusted_hosts:
        return True

    allowed_hostnames = _collect_allowed_csrf_hostnames(request)
    if origin_hostname in allowed_hostnames:
        return True

    _log_csrf_reject(
        request,
        reason="origin_host_mismatch",
        origin_hostname=origin_hostname,
        allowed_hostnames=allowed_hostnames,
    )
    return False


def resolve_request_admin_auth(
    request: Request,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """统一解析请求是否具备内部管理员身份（支持 `MF_AUTH_TOKEN` Bearer 或 `mf_session` Cookie）。"""
    cfg = settings or get_settings()

    # 1. 兼容显式内部管理员 Bearer Token (MF_AUTH_TOKEN)
    configured_token = str(getattr(cfg, "auth_token", "") or "").strip()
    auth_header = request.headers.get("Authorization", "")
    if configured_token and auth_header.startswith("Bearer "):
        provided = auth_header[len("Bearer "):]
        if hmac.compare_digest(provided.encode("utf-8"), configured_token.encode("utf-8")):
            return {
                "authenticated": True,
                "method": "bearer_token",
                "csrf_ok": True,
                "session": {
                    "username": ADMIN_USERNAME,
                    "remember_me": False,
                    "expires_at_iso": None,
                    "password_updated_at": get_public_auth_metadata(cfg).get("password_updated_at"),
                },
            }

    # 2. Web 会话 Cookie (mf_session)
    cookie_token = request.cookies.get(MF_SESSION_COOKIE)
    if cookie_token:
        sess = verify_session_token(cookie_token, data_dir=cfg.data_dir)
        if sess is not None:
            if not check_request_csrf_origin(request, cfg):
                return {
                    "authenticated": False,
                    "method": "cookie_csrf_blocked",
                    "csrf_ok": False,
                    "session": None,
                }
            return {
                "authenticated": True,
                "method": "session_cookie",
                "csrf_ok": True,
                "session": sess,
            }

    return {
        "authenticated": False,
        "method": None,
        "csrf_ok": True,
        "session": None,
    }


# ── 服务器 CLI 运维工具（供 scripts/mf.sh 调用，无需重启容器即刻热生效） ──

def cli_set_password_sync(new_password: str, data_dir: str | Path | None = None) -> dict[str, Any]:
    """同步设置/重置 `admin` 密码，并自增 `session_epoch` 使所有旧会话立即失效。"""
    validate_password_format(new_password, field_label="新密码")
    cur = _load_state_sync(data_dir, bypass_cache=True)
    prev_epoch = 0 if cur.get("corrupted") else int(cur.get("session_epoch") or 0)
    algo, salt_hex, hash_hex = _hash_password(new_password)
    now_iso = _utc_now_iso()
    next_epoch = max(1, prev_epoch + 1)
    new_state = {
        "version": 1,
        "username": ADMIN_USERNAME,
        "initialized": True,
        "password_algo": algo,
        "password_salt": salt_hex,
        "password_hash": hash_hex,
        "session_secret": secrets.token_hex(32),
        "session_epoch": next_epoch,
        "password_updated_at": now_iso,
        "revoked_sessions": {},
    }
    _atomic_write_state_sync(new_state, data_dir)
    return {
        "ok": True,
        "username": ADMIN_USERNAME,
        "initialized": True,
        "session_epoch": next_epoch,
        "password_updated_at": now_iso,
        "file_path": str(admin_auth_file_path(data_dir)),
    }


def cli_reset_to_setup_sync(data_dir: str | Path | None = None) -> dict[str, Any]:
    """将管理员密码重置回“首次打开网页引导设置初始密码”状态，并使所有旧会话失效。"""
    cur = _load_state_sync(data_dir, bypass_cache=True)
    prev_epoch = 0 if cur.get("corrupted") else int(cur.get("session_epoch") or 0)
    next_epoch = max(1, prev_epoch + 1)
    reset_state = {
        "version": 1,
        "username": ADMIN_USERNAME,
        "initialized": False,
        "password_algo": "",
        "password_salt": "",
        "password_hash": "",
        "session_secret": secrets.token_hex(32),
        "session_epoch": next_epoch,
        "password_updated_at": None,
        "revoked_sessions": {},
    }
    _atomic_write_state_sync(reset_state, data_dir)
    return {
        "ok": True,
        "username": ADMIN_USERNAME,
        "initialized": False,
        "session_epoch": next_epoch,
        "file_path": str(admin_auth_file_path(data_dir)),
    }


def _cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MediaFlow admin 登录凭证运维工具")
    parser.add_argument("--data-dir", default=None, help="指定数据目录（默认读取 MF_DATA_DIR）")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="查看当前 admin 账号初始化状态")
    p_set = sub.add_parser("set-password", help="从标准输入读取并重置 admin 密码")
    p_set.add_argument("--stdin", action="store_true", help="从标准输入首行读取新密码（避免命令行参数泄露）")
    sub.add_parser("reset-to-setup", help="重置为首次访问网页引导设置初始密码状态")

    args = parser.parse_args(argv)
    target_dir = args.data_dir

    if args.command == "status":
        path = admin_auth_file_path(target_dir)
        st = _load_state_sync(target_dir, bypass_cache=True)
        out = {
            "username": ADMIN_USERNAME,
            "initialized": bool(st.get("initialized")) and not bool(st.get("corrupted")),
            "corrupted": bool(st.get("corrupted")),
            "password_updated_at": st.get("password_updated_at"),
            "file_path": str(path),
        }
        print(json.dumps(out, ensure_ascii=False))
        return 0

    if args.command == "set-password":
        if not args.stdin:
            print("错误：请使用 --stdin 从标准输入传入新密码，避免命令行历史泄露。", file=sys.stderr)
            return 2
        raw_line = sys.stdin.readline()
        new_pwd = raw_line.rstrip("\r\n")
        try:
            res = cli_set_password_sync(new_pwd, data_dir=target_dir)
            print(json.dumps(res, ensure_ascii=False))
            return 0
        except ValueError as exc:
            print(f"密码校验未通过：{exc}", file=sys.stderr)
            return 2
        except Exception as exc:
            print(f"写入管理员密码失败：{type(exc).__name__}: {exc}", file=sys.stderr)
            return 1

    if args.command == "reset-to-setup":
        try:
            res = cli_reset_to_setup_sync(data_dir=target_dir)
            print(json.dumps(res, ensure_ascii=False))
            return 0
        except Exception as exc:
            print(f"重置管理员初始化状态失败：{type(exc).__name__}: {exc}", file=sys.stderr)
            return 1

    return 2


if __name__ == "__main__":
    raise SystemExit(_cli_main())
