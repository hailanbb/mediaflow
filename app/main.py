"""MediaFlow 主入口 — FastAPI 应用初始化、路由挂载、静态文件服务。"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from collections.abc import AsyncGenerator

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from pathlib import Path
from logging.handlers import RotatingFileHandler

from app.config import get_settings, VERSION
from app.database import init_db
from app.api.router import api_router
from app.api.open_v1 import create_open_v1_app

settings = get_settings()

# ── 日志持久化配置（控制台 + 文件双写）────────────────────────
log_dir = Path(settings.data_dir) / "logs"
log_dir.mkdir(parents=True, exist_ok=True)
log_file = log_dir / "mediaflow.log"

formatter = logging.Formatter(
    fmt="%(asctime)s %(levelname)-5s [%(name)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

console_handler = logging.StreamHandler()
console_handler.setFormatter(formatter)

# 轮转文件处理器：单文件最大 10MB，保留 5 个备份，UTF-8 编码
file_handler = RotatingFileHandler(
    log_file,
    maxBytes=10 * 1024 * 1024,
    backupCount=5,
    encoding="utf-8",
)
file_handler.setFormatter(formatter)

root_logger = logging.getLogger()
root_logger.setLevel(logging.DEBUG if settings.debug else logging.INFO)
root_logger.handlers.clear()
root_logger.addHandler(console_handler)
root_logger.addHandler(file_handler)

# 降低外部高频网络库与底层驱动噪音
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
logging.getLogger("aiosqlite").setLevel(logging.WARNING)
logging.getLogger("sqlalchemy.engine").setLevel(logging.INFO if settings.debug else logging.WARNING)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """应用生命周期：启动时初始化数据库与自愈孤儿任务。"""
    await init_db()
    try:
        from app.database import async_session
        from app.models.task import Task
        from sqlalchemy import select, update
        async with async_session() as db:
            result = await db.execute(
                select(Task).where(Task.status.in_(["running", "stopping", "paused"]))
            )
            orphan_tasks = result.scalars().all()
            if orphan_tasks:
                orphan_ids = [t.id for t in orphan_tasks]
                logging.getLogger("mediaflow.startup").warning(
                    "检测到服务重启前遗留的孤儿运行任务 %d 个 (%s)，正在自动自愈并标记为 stopped...",
                    len(orphan_ids),
                    orphan_ids,
                )
                await db.execute(
                    update(Task)
                    .where(Task.id.in_(orphan_ids))
                    .values(status="stopped")
                )
                await db.commit()
    except Exception as e:
        logging.getLogger("mediaflow.startup").error("启动自愈孤儿任务异常: %s", e)

    import asyncio

    notification_task = None
    show_tree_recovery_task = None
    # 自愈重启前中断在途的开放 API 异常工单与异步 PT 检索任务：
    # - 传统单季工单 (requested_scope != 'show_tree')：queued/processing 收敛为 failed / EXECUTION_ERROR；
    # - 整剧工单 (requested_scope == 'show_tree')：按持久任务续跑，若已有已发出写动作则仅只读后验不重发 MP；
    # - 已进入 pending_internal 的外部工单持久化保留不改写。
    try:
        from datetime import datetime, timezone
        import json
        from app.database import async_session
        from app.models.external_issue import ExternalDirectoryIssue, OpenPtSearchJob
        from sqlalchemy import or_, select, update

        now_utc = datetime.now(timezone.utc)
        now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        async with async_session() as db:
            orphan_issues = list(
                (
                    await db.scalars(
                        select(ExternalDirectoryIssue).where(
                            ExternalDirectoryIssue.status.in_(["queued", "processing"]),
                            or_(
                                ExternalDirectoryIssue.requested_scope.is_(None),
                                ExternalDirectoryIssue.requested_scope != "show_tree",
                            ),
                        )
                    )
                ).all()
            )
            if orphan_issues:
                for oi in orphan_issues:
                    oi.status = "failed"
                    oi.resolution_code = "EXECUTION_ERROR"
                    oi.result_json = json.dumps(
                        {
                            "resolution_code": "EXECUTION_ERROR",
                            "detected_problems": [],
                            "summary": "SERVICE_RESTARTED: 服务重启导致在途自动体检中断，请按需重新提单",
                            "before_season_status": oi.before_season_status,
                            "after_season_status": oi.before_season_status,
                            "missing_episodes": [],
                            "duplicate_episodes": [],
                            "finished_at": now_iso,
                        },
                        ensure_ascii=False,
                    )
                    oi.finished_at = now_utc
                    oi.updated_at = now_utc
            orphan_pt_jobs = list(
                (
                    await db.scalars(
                        select(OpenPtSearchJob).where(OpenPtSearchJob.status.in_(["queued", "running"]))
                    )
                ).all()
            )
            if orphan_pt_jobs:
                await db.execute(
                    update(OpenPtSearchJob)
                    .where(OpenPtSearchJob.id.in_([j.id for j in orphan_pt_jobs]))
                    .values(
                        status="failed",
                        error_message="SERVICE_RESTARTED: 服务重启导致异步 PT 检索中断",
                        finished_at=now_utc,
                    )
                )
            # 发送中重启无法判定接收方是否收到，标记失败供轮询，不重复投递。
            await db.flush()
            pending = []
            for model, terminal in (
                (ExternalDirectoryIssue, ("resolved", "rejected", "failed")),
                (OpenPtSearchJob, ("completed", "failed")),
            ):
                await db.execute(
                    update(model).where(model.webhook_status == "sending").values(webhook_status="failed")
                )
                ids = await db.scalars(select(model.id).where(
                    model.status.in_(terminal),
                    model.notify_webhook.is_(True),
                    model.webhook_status == "pending",
                ))
                pending.extend((model, item_id) for item_id in ids)
            await db.commit()

        if pending:
            async def notify_after_restart():
                from app.services.open_issue_service import _maybe_fire_issue_webhook
                from app.services.open_pt_search_service import notify_terminal_pt_job

                for model, item_id in pending:
                    try:
                        if model is ExternalDirectoryIssue:
                            await _maybe_fire_issue_webhook(item_id)
                        else:
                            await notify_terminal_pt_job(item_id)
                    except Exception as exc:
                        logging.getLogger("mediaflow.startup").warning(
                            "恢复终态通知失败 %s (%s)", item_id, type(exc).__name__
                        )

            notification_task = asyncio.create_task(notify_after_restart())

        from app.services.open_issue_service import (
            _process_show_tree_issue,
            recover_show_tree_issues_on_startup,
        )

        show_tree_to_resume = await recover_show_tree_issues_on_startup()
        if show_tree_to_resume:
            async def resume_show_tree_after_restart():
                for st_iid, st_jid in show_tree_to_resume:
                    try:
                        await _process_show_tree_issue(st_iid, job_id=st_jid)
                    except Exception as exc:
                        logging.getLogger("mediaflow.startup").warning(
                            "恢复整剧工单 %s 失败 (%s)", st_iid, type(exc).__name__
                        )

            show_tree_recovery_task = asyncio.create_task(resume_show_tree_after_restart())
    except Exception as e:
        logging.getLogger("mediaflow.startup").error("启动自愈开放 API 孤儿工单/作业异常: %s", e)

    # 启动媒体整理智能修复后台调度（仅在非测试进程下启用，支持自动扫描与核验恢复）
    import sys

    repair_scheduler_task = None
    automation_task = None
    _cmd_str = " ".join(sys.argv).lower()
    _is_test = ("pytest" in sys.modules or "pytest" in _cmd_str or "unittest" in _cmd_str)
    import os
    if not _is_test and os.getenv("MEDIAFLOW_ISOLATED_TEST") != "1":
        try:
            from app.services.automation_queue import worker
            automation_task = asyncio.create_task(worker())
            from app.services.transfer_repair_service import transfer_repair_scheduler_loop
            repair_scheduler_task = asyncio.create_task(transfer_repair_scheduler_loop(poll_seconds=60))
        except Exception as e:
            logging.getLogger("mediaflow.startup").warning("启动媒体整理修复后台调度失败: %s", e)

    try:
        yield
    finally:
        if automation_task is not None:
            automation_task.cancel()
            await asyncio.gather(automation_task, return_exceptions=True)
        if show_tree_recovery_task is not None:
            show_tree_recovery_task.cancel()
            await asyncio.gather(show_tree_recovery_task, return_exceptions=True)
        if notification_task is not None:
            notification_task.cancel()
            await asyncio.gather(notification_task, return_exceptions=True)
        if repair_scheduler_task is not None:
            repair_scheduler_task.cancel()
            try:
                await repair_scheduler_task
            except asyncio.CancelledError:
                pass


app = FastAPI(
    title=settings.app_name,
    version=VERSION,
    docs_url="/docs" if settings.debug else None,
    redoc_url=None,
    lifespan=lifespan,
)

# ── CORS（同源 Web 会话使用 Cookie，默认不向任意跨站域反射通配 CORS；仅当显式配置 MF_TRUSTED_ORIGINS 时限域放行）────
_cors_origins = [
    item.strip().rstrip("/")
    for item in str(getattr(settings, "trusted_origins", "") or "").split(",")
    if item.strip().startswith(("http://", "https://")) and item.strip() != "*"
]
if _cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "Authorization"],
    )


# ── 内部管理员鉴权中间件与开放 API 边界隔离 ─────────────────────
@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    """内部路由鉴权与开放 API 边界隔离：
    1. /api/open/v1/* 交由独立挂载子应用执行路由级 Fail-Closed 多 Key + Scope 鉴权；
    2. 内部路由默认启用单管理员 (admin) Web 会话 Cookie 鉴权（同时兼容 Authorization: Bearer <MF_AUTH_TOKEN>）；
    3. 开放 API Key 不可访问内部接口，Web 会话 Cookie 不可访问开放 API 子应用。
    """
    import posixpath
    from app.services.admin_auth_service import (
        is_admin_initialized,
        is_web_auth_enabled,
        resolve_request_admin_auth,
    )

    raw_path = request.url.path or "/"
    has_dotdot = ".." in raw_path.split("/")
    norm_path = posixpath.normpath(raw_path)
    if not has_dotdot and (norm_path == "/api/open/v1" or norm_path.startswith("/api/open/v1/")):
        return await call_next(request)

    cur_settings = get_settings()
    web_auth_on = is_web_auth_enabled(cur_settings)
    auth_required = web_auth_on or bool(cur_settings.auth_token)

    is_public = (not has_dotdot) and (
        norm_path in (
            "/",
            "/index.html",
            "/favicon.ico",
            "/favicon.svg",
            "/favicon.png",
            "/apple-touch-icon.png",
            "/apple-touch-icon-precomposed.png",
            "/logo.png",
            "/icon.png",
            "/site.webmanifest",
            "/manifest.json",
            "/api/system/version",
            "/api/system/ready",
            "/api/auth/status",
            "/api/auth/setup",
            "/api/auth/login",
            "/api/auth/logout",
        )
        or norm_path.startswith("/static/")
        or (not web_auth_on and norm_path.startswith(("/docs", "/openapi.json", "/api/system/health")))
        or (
            not norm_path.startswith("/api/")
            and not norm_path.startswith("/docs")
            and norm_path != "/openapi.json"
            and norm_path.endswith((".html", ".css", ".js", ".ico", ".png", ".svg", ".woff", ".woff2", ".webmanifest"))
        )
    )
    if not is_public and auth_required:
        auth_res = resolve_request_admin_auth(request, cur_settings)
        if auth_res.get("method") == "cookie_csrf_blocked":
            return JSONResponse(
                status_code=403,
                content={"detail": "跨站请求来源校验失败"},
                headers={"Cache-Control": "no-store"},
            )
        if not auth_res.get("authenticated"):
            return JSONResponse(
                status_code=401,
                content={
                    "detail": "未授权，请先登录",
                    "auth_required": True,
                    "initialized": is_admin_initialized(cur_settings),
                },
                headers={"Cache-Control": "no-store"},
            )
    if request.method == "POST" and (norm_path.rstrip("/") in {
        "/api/archive/clean", "/api/archive/clean-source-redundant", "/api/archive/delete-source-show",
        "/api/archive/delete-source-season", "/api/archive/discard-source-season",
        "/api/archive/discard-source-batch/execute", "/api/archive/show-root-cleanup/execute",
    } or norm_path.rstrip("/").endswith("/clean-source-season")):
        logging.getLogger("mediaflow.protection").warning("VIDEO_PROTECTED legacy action")
        return JSONResponse(status_code=409, content={
            "code": "VIDEO_PROTECTED", "ok": False, "message": "保留源端视频与附件",
            "detail": "已取消删除源端入口。请在智能处理面板核对原件和归档副本。"})
    return await call_next(request)


# ── API 路由与开放网关独立子应用 ──────────────────────────
app.mount("/api/open/v1", create_open_v1_app())
app.include_router(api_router)


# ── 前端静态文件 ────────────────────────────────────────
import pathlib

_frontend_dir = pathlib.Path(__file__).resolve().parent.parent / "frontend"
_assets_dir = _frontend_dir / "assets"


def _serve_brand_asset(filename: str, media_type: str):
    target = _assets_dir / filename
    if not target.exists():
        return JSONResponse(status_code=404, content={"detail": f"Asset not found: {filename}"})
    return FileResponse(
        path=target,
        media_type=media_type,
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/favicon.ico", include_in_schema=False)
async def favicon_ico():
    """标准站点图标（供浏览器及各类第三方导航面板直接抓取）。"""
    return _serve_brand_asset("favicon.ico", "image/x-icon")


@app.get("/favicon.svg", include_in_schema=False)
async def favicon_svg():
    """矢量站点图标（SVG）。"""
    return _serve_brand_asset("icon.svg", "image/svg+xml")


@app.get("/favicon.png", include_in_schema=False)
@app.get("/icon.png", include_in_schema=False)
@app.get("/logo.png", include_in_schema=False)
async def favicon_png():
    """高清 PNG 系统图标（供第三方面板、书签与图标抓取器直接读取）。"""
    return _serve_brand_asset("icon-192.png", "image/png")


@app.get("/apple-touch-icon.png", include_in_schema=False)
@app.get("/apple-touch-icon-precomposed.png", include_in_schema=False)
async def apple_touch_icon():
    """Apple / 移动端主屏幕与第三方抓取标准 180×180 图标。"""
    return _serve_brand_asset("apple-touch-icon.png", "image/png")


@app.get("/site.webmanifest", include_in_schema=False)
@app.get("/manifest.json", include_in_schema=False)
async def web_manifest():
    """Web App Manifest（声明系统名称、主题色与多尺寸图标清单）。"""
    return _serve_brand_asset("site.webmanifest", "application/manifest+json")


@app.get("/")
@app.get("/index.html", include_in_schema=False)
@app.get("/static/index.html", include_in_schema=False)
async def root():
    """返回前端首页。"""
    index = _frontend_dir / "index.html"
    if index.exists():
        return HTMLResponse(
            index.read_text(encoding="utf-8").replace("__MEDIAFLOW_VERSION__", VERSION)
                .replace("<!--MEDIAFLOW_VERSION-->版本读取中", f"v{VERSION}"),
            headers={"Cache-Control": "no-store", "X-MediaFlow-Version": VERSION},
        )
    return {"message": "MediaFlow API is running. Frontend not found."}


# 挂载整个 frontend 目录作为静态资源（CSS/JS/图片等）
if _frontend_dir.exists():
    app.mount("/static", StaticFiles(directory=str(_frontend_dir)), name="static")
