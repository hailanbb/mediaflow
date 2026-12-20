"""配置持久化公共底座：跨进程文件锁、原子落盘、任务运行临界区、URL 校验与脱敏审计。"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import threading
from typing import Any, Iterator
from urllib.parse import urlsplit
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

log_audit = logging.getLogger("mediaflow.config_audit")

# 任务启动与 CD2/MP 地址热变更共用的进程内异步临界区锁
TASK_CONFIG_CRITICAL_LOCK = asyncio.Lock()

# 进程内按锁文件路径缓存的可重入线程锁（配合 OS 文件锁实现跨线程 + 跨进程双互斥）
_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.RLock] = {}

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f\s]")


def _get_thread_lock(lock_key: str) -> threading.RLock:
    with _THREAD_LOCKS_GUARD:
        lk = _THREAD_LOCKS.get(lock_key)
        if lk is None:
            lk = threading.RLock()
            _THREAD_LOCKS[lock_key] = lk
        return lk


@contextmanager
def cross_process_file_lock(target_path: Path) -> Iterator[None]:
    """针对目标配置文件执行线程 + 跨进程独占锁（兼容 Windows msvcrt 与 POSIX fcntl）。"""
    lock_path = target_path.parent / f".{target_path.name}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    t_lock = _get_thread_lock(str(lock_path.resolve()))
    with t_lock:
        fh = open(lock_path, "a+b")
        locked = False
        try:
            fh.seek(0)
            if os.name == "nt":
                import msvcrt

                # Windows msvcrt.locking 要求文件至少有 1 字节可锁区域
                if os.path.getsize(lock_path) == 0:
                    fh.write(b"\x00")
                    fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                locked = True
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                locked = True
            yield
        finally:
            if locked:
                try:
                    fh.seek(0)
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                fh.close()
            except OSError:
                pass


def atomic_write_text(target_path: Path, text: str) -> None:
    """同目录临时文件 + UTF-8 无 BOM + flush/fsync + os.replace 原子写入。"""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = f".{target_path.name}.{os.getpid()}.{uuid4().hex[:8]}.tmp"
    tmp_path = target_path.parent / tmp_name
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def atomic_write_json(target_path: Path, payload: Any) -> None:
    """将 JSON 对象以 UTF-8 无 BOM 格式原子落盘。"""
    serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(target_path, serialized)


def validate_http_url(
    raw_url: Any,
    *,
    field_label: str = "服务地址",
    allow_empty: bool = True,
) -> str:
    """严格校验 HTTP(S) 目标地址：禁止内嵌凭据、控制字符与非法主机名。"""
    val = str(raw_url or "").strip()
    if not val:
        if allow_empty:
            return ""
        raise ValueError(f"{field_label}不能为空")
    if _CONTROL_CHAR_RE.search(val):
        raise ValueError(f"{field_label}不能包含空格或控制字符")
    try:
        parts = urlsplit(val)
    except Exception as exc:
        raise ValueError(f"{field_label}格式无效") from exc
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"{field_label}必须以 http:// 或 https:// 开头")
    if parts.username is not None or parts.password is not None or "@" in (parts.netloc or ""):
        raise ValueError(f"{field_label}禁止在 URL 中内嵌用户名或密码凭据")
    if not parts.hostname:
        raise ValueError(f"{field_label}缺少有效的主机名或 IP")
    try:
        _ = parts.port
    except ValueError as exc:
        raise ValueError(f"{field_label}端口号无效") from exc
    return val.rstrip("/")


def normalize_comparable_url(raw_url: Any) -> str:
    """归一化 URL 用于等价性比较（忽略大小写、默认端口与尾斜杠差异）。"""
    val = str(raw_url or "").strip()
    if not val:
        return ""
    try:
        parts = urlsplit(val)
        scheme = (parts.scheme or "").lower()
        host = (parts.hostname or "").lower()
        if not scheme or not host:
            return val.rstrip("/").lower()
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port = parts.port
        if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
            netloc = f"{host}:{port}"
        else:
            netloc = host
        path = (parts.path or "").rstrip("/")
        query = f"?{parts.query}" if parts.query else ""
        return f"{scheme}://{netloc}{path}{query}"
    except Exception:
        return val.rstrip("/").lower()


def mask_url_for_display(raw_url: str | None) -> str:
    """对回调或外部地址做安全脱敏展示（隐藏 query 与路径细节，保留协议与主机）。"""
    val = str(raw_url or "").strip()
    if not val:
        return ""
    try:
        parts = urlsplit(val)
        scheme = (parts.scheme or "").lower()
        host = parts.hostname or ""
        if not scheme or not host:
            return ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = f"{host}:{parts.port}" if parts.port else host
        path = parts.path or ""
        if len(path) > 18:
            segs = [s for s in path.split("/") if s]
            if len(segs) >= 2:
                path = f"/{segs[0]}/…/{segs[-1][:6]}***"
            elif segs:
                path = f"/{segs[0][:8]}***"
        return f"{scheme}://{netloc}{path}"
    except Exception:
        return ""


async def has_running_inspection_tasks(db: AsyncSession | None = None) -> tuple[bool, list[str]]:
    """复核当前是否存在运行中/暂停中/停止中的初检任务（内存协程 + 进度表 + 数据库）。"""
    from app.models.task import Task
    from app.services.task_service import TASK_PROGRESS, TASK_RUNNING_WORKERS

    running_ids: set[str] = set()
    for tid, worker in list(TASK_RUNNING_WORKERS.items()):
        try:
            if worker is not None and not worker.done():
                running_ids.add(str(tid))
        except Exception:
            pass
    for tid, prog in list(TASK_PROGRESS.items()):
        if isinstance(prog, dict) and str(prog.get("status") or "") in ("running", "paused", "stopping"):
            running_ids.add(str(tid))

    if db is not None:
        try:
            rows = list(
                (
                    await db.scalars(
                        select(Task.id).where(Task.status.in_(("running", "paused", "stopping")))
                    )
                ).all()
            )
            for tid in rows:
                running_ids.add(str(tid))
        except Exception:
            pass

    sorted_ids = sorted(running_ids)
    return bool(sorted_ids), sorted_ids


def scrub_secret_values(text: str, secrets: list[str] | tuple[str, ...] = ()) -> str:
    """擦洗文本中的常见敏感参数以及明确传入的候选密钥明文。"""
    from app.core.open_api_auth import scrub_sensitive_text

    cleaned = scrub_sensitive_text(str(text or ""))
    for sec in secrets:
        s = str(sec or "").strip()
        if len(s) >= 4 and s in cleaned:
            cleaned = cleaned.replace(s, "***")
    return cleaned


def record_config_audit(
    *,
    client_ip: str,
    target: str,
    action: str,
    changed_fields: list[str] | None = None,
    old_version: Any = None,
    new_version: Any = None,
    outcome: str = "ok",
    error_code: str = "",
) -> None:
    """记录脱敏配置操作审计日志：仅含来源、时间、对象、动作、字段名、版本与结果，严禁记录凭据或原文。"""
    entry = {
        "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "client_ip": str(client_ip or "unknown"),
        "target": str(target),
        "action": str(action),
        "fields": list(changed_fields or []),
        "old_version": old_version,
        "new_version": new_version,
        "outcome": str(outcome),
    }
    if error_code:
        entry["error_code"] = str(error_code)
    log_audit.info("CONFIG_AUDIT %s", json.dumps(entry, ensure_ascii=False, separators=(",", ":")))
