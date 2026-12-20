"""MediaFlow 外部系统开放 API 子应用 (/api/open/v1) — 遵循 OpenAPI 3.1 与标准 data-meta 信封。

包含 18 个业务端点 + 2 个 OpenAPI 3.1 终态 Webhooks：
- ReadOnly (R01-R09): 系统概览、任务、剧季分页、按路径反查、作品聚合、异常池、实盘目录台账、多目录组、治理规则
- Issues   (I01-I04): 单个/批量提交黑盒目录异常工单、查询单条/分页工单状态与结果（外部不参与处理过程）
- PTSearch (P01-P05): 脱敏 PT 站点目录、实时/快照检索、异步批量检索作业创建与查询、纯离线种子标题解析裁决器
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import time
from typing import Any

from fastapi import Depends, FastAPI, Header, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.openapi.utils import get_openapi
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import func, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.config import VERSION, get_settings
from app.core.directory_governance import normalize_dir_path
from app.core.open_api_auth import (
    OpenApiError,
    OpenApiKeyPrincipal,
    require_open_scopes,
    scrub_nested_mapping,
    scrub_sensitive_text,
)
from app.database import get_db
from app.models.directory_audit import DirectoryCleanupAudit, SourceDirectoryLedger
from app.models.directory_group import DirectoryGroup
from app.models.gap_fill_site_rule import GapFillSiteRule
from app.models.manual_confirmation import ManualSeasonConfirmation
from app.models.season import SeasonRecord
from app.models.season_mapping import SeasonMapping
from app.models.task import Task
from app.models.transfer_repair import TransferRepairRule
from app.schemas.open_v1 import (
    DataEnvelope,
    ErrorEnvelope,
    IssueBatchAcceptedOut,
    IssueBatchCreateRequest,
    IssueCreateRequest,
    IssueRecordOut,
    ManagedRootsOut,
    OpenAnomalyItemOut,
    OpenApiErrorBody,
    OpenApiErrorDetail,
    OpenApiPaginationMeta,
    OpenCleanupAuditItemOut,
    OpenDirectoryGroupItemOut,
    OpenDirectoryLedgerItemOut,
    OpenDirectoryLedgerOut,
    OpenGovernanceRulesOut,
    OpenSeasonDetailOut,
    OpenSeasonItemOut,
    OpenTaskItemOut,
    OpenWorkAggregateOut,
    PtSearchDataOut,
    PtSearchJobCreateRequest,
    PtSearchJobOut,
    PtSearchRequest,
    PtSiteCatalogOut,
    PtTorrentAnalyzeOut,
    PtTorrentAnalyzeRequest,
    SystemOverviewOut,
    build_open_meta,
)
from app.services.open_issue_service import (
    create_external_issue,
    create_external_issues_batch,
    get_external_issue,
    list_external_issues,
)
from app.services.open_pt_search_service import (
    create_pt_search_batch_job,
    execute_open_pt_search,
    get_pt_search_batch_job,
    list_sanitized_pt_sites,
)
from app.services.open_torrent_arbiter import analyze_offline_torrents

_COMMON_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorEnvelope, "description": "业务参数组合错误"},
    401: {"model": ErrorEnvelope, "description": "未认证或 API Key 无效/已过期"},
    403: {"model": ErrorEnvelope, "description": "缺少所需 Scope、IP 不在白名单或路径越界"},
    422: {"model": ErrorEnvelope, "description": "请求字段 Schema 校验未通过"},
    429: {
        "model": ErrorEnvelope,
        "description": "触发速率限制或并发回源上限",
        "headers": {
            "Retry-After": {
                "description": "建议退避重试的秒数",
                "schema": {"type": "integer", "minimum": 1},
            }
        },
    },
    503: {"model": ErrorEnvelope, "description": "开放 API 未启用或上游服务未配置"},
}


def _fmt_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_updated_after(raw: str | None) -> datetime | None:
    if not raw or not raw.strip():
        return None
    txt = raw.strip()
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(txt)
    except ValueError as exc:
        raise OpenApiError(
            400,
            "INVALID_ARGUMENT",
            "updated_after 必须是有效的 ISO-8601 时间戳（例如 2026-12-19T00:00:00Z）",
        ) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _safe_json_load(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _request_id_from(request: Request) -> str | None:
    return (request.headers.get("X-Request-Id") or "").strip() or None


def _dump_jsonable(val: Any) -> Any:
    if hasattr(val, "model_dump"):
        return val.model_dump(mode="json")
    if isinstance(val, list):
        return [_dump_jsonable(x) for x in val]
    if isinstance(val, dict):
        return {k: _dump_jsonable(v) for k, v in val.items()}
    return val


def _json_envelope(
    data: Any,
    request: Request,
    *,
    status_code: int = 200,
    pagination: OpenApiPaginationMeta | None = None,
    query: Any | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    meta = build_open_meta(_request_id_from(request), pagination=pagination, query=query)
    payload = {
        "data": _dump_jsonable(data),
        "meta": meta.model_dump(mode="json", exclude_none=True),
    }
    resp_headers = {"X-Request-Id": meta.request_id}
    if headers:
        resp_headers.update(headers)
    return JSONResponse(status_code=status_code, content=payload, headers=resp_headers)


def _season_to_item(r: SeasonRecord) -> OpenSeasonItemOut:
    rec_eps = [int(x) for x in _safe_json_load(r.recognized_episodes_json, []) if str(x).isdigit()]
    miss_eps = [int(x) for x in _safe_json_load(r.missing_episodes_json, []) if str(x).isdigit()]
    dup_eps = [int(x) for x in _safe_json_load(r.duplicate_episodes_json, []) if str(x).isdigit()]
    return OpenSeasonItemOut(
        id=r.id,
        task_id=r.task_id,
        show_name=r.show_name,
        show_path=r.show_path,
        season_path=r.season_path,
        tmdb_id=r.tmdb_id,
        season_number=r.season_number,
        total_episodes=r.total_episodes,
        local_episode_count=r.local_episode_count,
        recognized_episodes=rec_eps,
        missing_episodes=miss_eps,
        duplicate_episodes=dup_eps,
        status=r.status,
        status_detail=scrub_sensitive_text(r.status_detail) if r.status_detail else None,
        archive_target_path=r.archive_target_path,
        season_finished=bool(r.season_finished),
        last_checked_at=_fmt_iso(r.last_checked_at),
        updated_at=_fmt_iso(r.updated_at),
    )


def _season_to_detail(r: SeasonRecord) -> OpenSeasonDetailOut:
    base = _season_to_item(r)
    ev = scrub_nested_mapping(_safe_json_load(r.evidence_json, {}))
    cf = scrub_nested_mapping(_safe_json_load(r.conflict_json, {}))
    mp = scrub_nested_mapping(_safe_json_load(r.mapping_json, {}))
    return OpenSeasonDetailOut(
        **base.model_dump(),
        evidence=ev if isinstance(ev, dict) else {},
        conflict=cf if isinstance(cf, dict) else {},
        mapping=mp if isinstance(mp, dict) else {},
    )


def _dir_group_to_out(g: DirectoryGroup) -> OpenDirectoryGroupItemOut:
    raw_paths = scrub_nested_mapping(_safe_json_load(g.paths_json, []))
    return OpenDirectoryGroupItemOut(
        id=g.id,
        task_id=g.task_id,
        tmdb_id=g.tmdb_id,
        category_key=g.category_key or "",
        group_kind=g.group_kind or "",
        title=g.title or "",
        paths=raw_paths if isinstance(raw_paths, list) else [],
        suggested_target_path=g.suggested_target_path or "",
        confirmed_target_path=g.confirmed_target_path or "",
        confirmation_mode=g.confirmation_mode or "",
        status=g.status or "",
        season_count=int(g.season_count or 0),
        updated_at=_fmt_iso(g.updated_at),
    )


def create_open_v1_app() -> FastAPI:
    """创建物理隔离的 /api/open/v1 子应用（严格遵循 OpenAPI 3.1 与标准 data-meta 信封）。"""
    open_app = FastAPI(
        title="MediaFlow Open API",
        version=VERSION,
        summary="MediaFlow 外部系统开放查询、黑盒异常工单与 PT 资源检索接口",
        openapi_version="3.1.0",
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
    )

    @open_app.middleware("http")
    async def _record_open_v1_metrics(request: Request, call_next):
        """在开放子应用请求边界记录 15 分钟定长进程内指标（排除 /openapi.json 与 /docs，绝不阻塞业务）。"""
        from app.core.open_api_metrics import EXCLUDED_PATHS, open_api_metrics

        rel_path = request.scope.get("path") or request.url.path or ""
        root_path = str(request.scope.get("root_path") or "").rstrip("/")
        if root_path and rel_path.startswith(root_path):
            rel_path = rel_path[len(root_path) :] or "/"
        if rel_path in EXCLUDED_PATHS:
            return await call_next(request)

        t0 = time.perf_counter()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = int(getattr(response, "status_code", 500))
            return response
        finally:
            try:
                latency_ms = max(0.0, (time.perf_counter() - t0) * 1000.0)
                route_obj = request.scope.get("route")
                route_tpl = getattr(route_obj, "path", None) if route_obj is not None else None
                if route_tpl not in EXCLUDED_PATHS:
                    open_api_metrics.record(request.method, route_tpl, status_code, latency_ms)
            except Exception:
                open_api_metrics.mark_incomplete()

    # ── 统一 error-meta 异常处理器（仅作用于开放子应用，不影响主站前端） ──

    @open_app.exception_handler(OpenApiError)
    async def _handle_open_api_error(request: Request, exc: OpenApiError) -> JSONResponse:
        meta = build_open_meta(_request_id_from(request))
        env = ErrorEnvelope(
            error=OpenApiErrorBody(
                code=exc.code,
                message=exc.message,
                details=[OpenApiErrorDetail(field=d.get("field", ""), reason=d.get("reason", "")) for d in exc.details],
            ),
            meta=meta,
        )
        headers = {"X-Request-Id": meta.request_id, **exc.headers}
        return JSONResponse(status_code=exc.status_code, content=env.model_dump(mode="json", exclude_none=True), headers=headers)

    @open_app.exception_handler(RequestValidationError)
    async def _handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        meta = build_open_meta(_request_id_from(request))
        details: list[OpenApiErrorDetail] = []
        for err in exc.errors():
            loc_parts = [str(p) for p in (err.get("loc") or ()) if p not in ("body", "query", "path", "header")]
            field_name = ".".join(loc_parts) or "request"
            details.append(
                OpenApiErrorDetail(
                    field=field_name,
                    reason=scrub_sensitive_text(str(err.get("msg") or "invalid value")),
                )
            )
        env = ErrorEnvelope(
            error=OpenApiErrorBody(
                code="VALIDATION_ERROR",
                message="请求参数校验未通过",
                details=details,
            ),
            meta=meta,
        )
        return JSONResponse(
            status_code=422,
            content=env.model_dump(mode="json", exclude_none=True),
            headers={"X-Request-Id": meta.request_id},
        )

    @open_app.exception_handler(StarletteHTTPException)
    async def _handle_http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        meta = build_open_meta(_request_id_from(request))
        code_map = {
            400: "INVALID_ARGUMENT",
            401: "UNAUTHORIZED",
            403: "FORBIDDEN_SCOPE",
            404: "TARGET_NOT_FOUND",
            405: "METHOD_NOT_ALLOWED",
            409: "CONFLICT",
            410: "SNAPSHOT_EXPIRED",
            429: "RATE_LIMITED",
            502: "UPSTREAM_ERROR",
            503: "UPSTREAM_NOT_CONFIGURED",
            504: "UPSTREAM_TIMEOUT",
        }
        env = ErrorEnvelope(
            error=OpenApiErrorBody(
                code=code_map.get(exc.status_code, "HTTP_ERROR"),
                message=scrub_sensitive_text(str(exc.detail or "请求处理失败")),
                details=[],
            ),
            meta=meta,
        )
        return JSONResponse(
            status_code=exc.status_code,
            content=env.model_dump(mode="json", exclude_none=True),
            headers={"X-Request-Id": meta.request_id},
        )

    @open_app.exception_handler(Exception)
    async def _handle_unexpected_exception(request: Request, exc: Exception) -> JSONResponse:
        meta = build_open_meta(_request_id_from(request))
        env = ErrorEnvelope(
            error=OpenApiErrorBody(
                code="INTERNAL_ERROR",
                message=scrub_sensitive_text(f"服务内部处理异常 ({type(exc).__name__})"),
                details=[],
            ),
            meta=meta,
        )
        return JSONResponse(
            status_code=500,
            content=env.model_dump(mode="json", exclude_none=True),
            headers={"X-Request-Id": meta.request_id},
        )

    # ── OpenAPI 3.1 契约与受保护文档端点 ──────────────────────

    def _custom_openapi() -> dict[str, Any]:
        if open_app.openapi_schema:
            return open_app.openapi_schema
        schema = get_openapi(
            title=open_app.title,
            version=VERSION,
            openapi_version="3.1.0",
            summary=open_app.summary,
            routes=open_app.routes,
            webhooks=open_app.webhooks.routes,
            servers=[{"url": "/api/open/v1", "description": "MediaFlow Open API v1"}],
        )
        schema["openapi"] = "3.1.0"
        schema["jsonSchemaDialect"] = "https://json-schema.org/draft/2020-12/schema"
        components = schema.setdefault("components", {})
        schemas_map = components.get("schemas")
        if isinstance(schemas_map, dict):
            # 移除 FastAPI 默认未使用的 HTTPValidationError，全部 422 统一使用 ErrorEnvelope
            schemas_map.pop("HTTPValidationError", None)
            schemas_map.pop("ValidationError", None)
            for path_obj in (schema.get("paths") or {}).values():
                if not isinstance(path_obj, dict):
                    continue
                for op_obj in path_obj.values():
                    if not isinstance(op_obj, dict):
                        continue
                    resps = op_obj.get("responses")
                    if isinstance(resps, dict) and "422" in resps:
                        resps["422"] = {
                            "description": "请求字段 Schema 校验未通过",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/ErrorEnvelope"}
                                }
                            },
                        }
        open_app.openapi_schema = schema
        return schema

    open_app.openapi = _custom_openapi  # type: ignore[method-assign]

    @open_app.get("/openapi.json", include_in_schema=False)
    async def get_open_api_schema(
        _principal: OpenApiKeyPrincipal = Depends(require_open_scopes()),
    ) -> JSONResponse:
        return JSONResponse(content=open_app.openapi())

    @open_app.get("/docs", include_in_schema=False)
    async def get_open_api_docs(
        _principal: OpenApiKeyPrincipal = Depends(require_open_scopes()),
    ) -> HTMLResponse:
        if not get_settings().open_api_docs_enabled:
            raise OpenApiError(404, "TARGET_NOT_FOUND", "交互式文档未启用（可通过 MF_OPEN_API_DOCS_ENABLED=true 开启）")
        return get_swagger_ui_html(
            openapi_url="/api/open/v1/openapi.json",
            title="MediaFlow Open API Docs",
        )

    # ── OpenAPI 3.1 终态 Webhooks 声明 ────────────────────────

    @open_app.webhooks.post(
        "issueTerminalEvent",
        operation_id="onIssueTerminalEvent",
        summary="剧集目录异常工单终态通知（resolved / rejected / failed）",
        tags=["Issues"],
    )
    async def _webhook_issue_terminal(
        body: DataEnvelope[IssueRecordOut],
        x_mediaflow_event: str = Header(default="issue.terminal", alias="X-MediaFlow-Event"),
        x_mediaflow_timestamp: str = Header(..., alias="X-MediaFlow-Timestamp"),
        x_mediaflow_signature: str | None = Header(default=None, alias="X-MediaFlow-Signature"),
    ) -> dict[str, bool]:
        return {"received": True}

    @open_app.webhooks.post(
        "ptSearchJobTerminalEvent",
        operation_id="onPtSearchJobTerminalEvent",
        summary="异步批量 PT 资源检索任务终态通知（completed / failed）",
        tags=["PTSearch"],
    )
    async def _webhook_pt_job_terminal(
        body: DataEnvelope[PtSearchJobOut],
        x_mediaflow_event: str = Header(default="pt_search_job.terminal", alias="X-MediaFlow-Event"),
        x_mediaflow_timestamp: str = Header(..., alias="X-MediaFlow-Timestamp"),
        x_mediaflow_signature: str | None = Header(default=None, alias="X-MediaFlow-Signature"),
    ) -> dict[str, bool]:
        return {"received": True}

    # ==========================================================
    # 1. 只读查询底座 (R01-R09 · Tag: ReadOnly · Scope: read:all)
    # ==========================================================

    @open_app.get(
        "/system/overview",
        operation_id="getSystemOverview",
        tags=["ReadOnly"],
        summary="查询系统版本、服务配置状态与受管目录根路径",
        response_model=DataEnvelope[SystemOverviewOut],
        responses=_COMMON_ERROR_RESPONSES,
    )
    async def r01_get_system_overview(
        request: Request,
        principal: OpenApiKeyPrincipal = Depends(require_open_scopes("read:all")),
    ) -> JSONResponse:
        cfg = get_settings()
        data = SystemOverviewOut(
            app_name=cfg.app_name,
            version=VERSION,
            services_configured={
                "clouddrive2": bool(cfg.cd2_url and cfg.cd2_token),
                "moviepilot": bool(cfg.mp_url and cfg.mp_token),
                "tmdb": bool(cfg.tmdb_api_key),
                "douban_proxy": bool(cfg.douban_proxy_base),
                "neodb": bool(cfg.neodb_enabled),
            },
            managed_roots=ManagedRootsOut(
                source_root=cfg.source_root or "",
                archive_root=cfg.archive_root or "",
                library_root=cfg.library_root or "",
            ),
            caller_key_id=principal.key_id,
            caller_scopes=sorted(principal.scopes),
        )
        return _json_envelope(data, request)

    @open_app.get(
        "/tasks",
        operation_id="listTasks",
        tags=["ReadOnly"],
        summary="查询初检任务列表与统计摘要",
        response_model=DataEnvelope[list[OpenTaskItemOut]],
        responses=_COMMON_ERROR_RESPONSES,
    )
    async def r02_list_tasks(
        request: Request,
        db: AsyncSession = Depends(get_db),
        _principal: OpenApiKeyPrincipal = Depends(require_open_scopes("read:all")),
    ) -> JSONResponse:
        rows = list((await db.scalars(select(Task).order_by(Task.updated_at.desc()))).all())
        items = [
            OpenTaskItemOut(
                id=t.id,
                name=t.name,
                source_path=t.source_path,
                media_type=t.media_type,
                status=t.status,
                summary=scrub_nested_mapping(_safe_json_load(t.summary_json, {})) or {},
                created_at=_fmt_iso(t.created_at),
                updated_at=_fmt_iso(t.updated_at),
            )
            for t in rows
        ]
        return _json_envelope(items, request)

    @open_app.get(
        "/seasons",
        operation_id="listSeasons",
        tags=["ReadOnly"],
        summary="多条件分页查询最新有效剧季记录",
        response_model=DataEnvelope[list[OpenSeasonItemOut]],
        responses=_COMMON_ERROR_RESPONSES,
    )
    async def r03_list_seasons(
        request: Request,
        tmdb_id: int | None = Query(default=None, ge=1),
        status: str | None = Query(default=None, max_length=64),
        path_prefix: str | None = Query(default=None, max_length=1024),
        updated_after: str | None = Query(default=None, description="ISO-8601 UTC 时间戳"),
        latest_only: bool = Query(default=True, description="同一 season_path 仅保留最新任务记录"),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=50, ge=1, le=200),
        db: AsyncSession = Depends(get_db),
        _principal: OpenApiKeyPrincipal = Depends(require_open_scopes("read:all")),
    ) -> JSONResponse:
        dt_after = _parse_updated_after(updated_after)
        stmt = select(SeasonRecord).join(Task, SeasonRecord.task_id == Task.id)
        if tmdb_id is not None:
            stmt = stmt.where(SeasonRecord.tmdb_id == str(tmdb_id))
        if status:
            stmt = stmt.where(SeasonRecord.status == status.strip())
        if path_prefix:
            np = normalize_dir_path(path_prefix)
            if np and np != "/":
                stmt = stmt.where(
                    or_(
                        SeasonRecord.season_path == np,
                        SeasonRecord.season_path.startswith(np + "/"),
                        SeasonRecord.show_path == np,
                        SeasonRecord.show_path.startswith(np + "/"),
                    )
                )
        if dt_after is not None:
            stmt = stmt.where(SeasonRecord.updated_at >= dt_after.replace(tzinfo=None))

        stmt = stmt.order_by(
            Task.updated_at.desc(),
            literal_column("tasks.rowid").desc(),
            SeasonRecord.updated_at.desc(),
            literal_column("season_records.rowid").desc(),
        )
        all_rows = list((await db.scalars(stmt)).all())

        if latest_only:
            deduped: list[SeasonRecord] = []
            seen_paths: set[str] = set()
            for r in all_rows:
                key = normalize_dir_path(r.season_path) or r.id
                if key not in seen_paths:
                    seen_paths.add(key)
                    deduped.append(r)
            all_rows = deduped

        total = len(all_rows)
        total_pages = math.ceil(total / page_size) if total > 0 else 0
        start = (page - 1) * page_size
        sliced = [_season_to_item(r) for r in all_rows[start : start + page_size]]
        page_meta = OpenApiPaginationMeta(
            page=page,
            page_size=page_size,
            total=total,
            total_pages=total_pages,
            has_next=page < total_pages,
        )
        return _json_envelope(sliced, request, pagination=page_meta)

    @open_app.get(
        "/seasons/by-path",
        operation_id="getSeasonByPath",
        tags=["ReadOnly"],
        summary="按 season_path 或 show_path 精确反查最新剧季状态与证据",
        response_model=DataEnvelope[list[OpenSeasonDetailOut]],
        responses={**_COMMON_ERROR_RESPONSES, 404: {"model": ErrorEnvelope, "description": "未找到对应路径记录"}},
    )
    async def r04_get_season_by_path(
        request: Request,
        path: str = Query(..., min_length=1, max_length=1024, description="季目录或剧集根目录路径"),
        db: AsyncSession = Depends(get_db),
        _principal: OpenApiKeyPrincipal = Depends(require_open_scopes("read:all")),
    ) -> JSONResponse:
        norm_p = normalize_dir_path(path)
        stmt = (
            select(SeasonRecord)
            .join(Task, SeasonRecord.task_id == Task.id)
            .where(or_(SeasonRecord.season_path == norm_p, SeasonRecord.show_path == norm_p))
            .order_by(
                Task.updated_at.desc(),
                literal_column("tasks.rowid").desc(),
                SeasonRecord.updated_at.desc(),
                literal_column("season_records.rowid").desc(),
            )
        )
        rows = list((await db.scalars(stmt)).all())
        if not rows:
            raise OpenApiError(404, "TARGET_NOT_FOUND", f"未找到路径 ({norm_p}) 对应的已建档剧季记录")

        deduped: list[SeasonRecord] = []
        seen_sp: set[str] = set()
        for r in rows:
            sp = normalize_dir_path(r.season_path) or r.id
            if sp not in seen_sp:
                seen_sp.add(sp)
                deduped.append(r)
        deduped.sort(key=lambda x: x.season_number)
        return _json_envelope([_season_to_detail(r) for r in deduped], request)

    @open_app.get(
        "/works/{tmdb_id}",
        operation_id="getWorkByTmdbId",
        tags=["ReadOnly"],
        summary="按作品 TMDB ID 聚合所有季状态、多目录组与映射确认规则",
        response_model=DataEnvelope[OpenWorkAggregateOut],
        responses={**_COMMON_ERROR_RESPONSES, 404: {"model": ErrorEnvelope, "description": "作品未入库"}},
    )
    async def r05_get_work_by_tmdb_id(
        request: Request,
        tmdb_id: int = Path(..., ge=1),
        db: AsyncSession = Depends(get_db),
        _principal: OpenApiKeyPrincipal = Depends(require_open_scopes("read:all")),
    ) -> JSONResponse:
        tid_str = str(tmdb_id)
        s_rows = list(
            (
                await db.scalars(
                    select(SeasonRecord)
                    .join(Task, SeasonRecord.task_id == Task.id)
                    .where(SeasonRecord.tmdb_id == tid_str)
                    .order_by(
                        Task.updated_at.desc(),
                        literal_column("tasks.rowid").desc(),
                        SeasonRecord.updated_at.desc(),
                        literal_column("season_records.rowid").desc(),
                    )
                )
            ).all()
        )
        g_rows = list(
            (
                await db.scalars(
                    select(DirectoryGroup)
                    .where(DirectoryGroup.tmdb_id == tid_str)
                    .order_by(DirectoryGroup.updated_at.desc())
                )
            ).all()
        )
        m_rows = list(
            (
                await db.scalars(
                    select(SeasonMapping).where(
                        SeasonMapping.is_active.is_(True),
                        or_(SeasonMapping.source_tmdb_id == tmdb_id, SeasonMapping.target_tmdb_id == tmdb_id),
                    )
                )
            ).all()
        )
        c_rows = list(
            (
                await db.scalars(
                    select(ManualSeasonConfirmation).where(
                        ManualSeasonConfirmation.is_active.is_(True),
                        or_(
                            ManualSeasonConfirmation.tmdb_id == tid_str,
                            ManualSeasonConfirmation.confirmed_tmdb_id == tmdb_id,
                        ),
                    )
                )
            ).all()
        )
        if not (s_rows or g_rows or m_rows or c_rows):
            raise OpenApiError(404, "TARGET_NOT_FOUND", f"未找到 TMDB ID={tmdb_id} 的任何剧季或治理记录")

        seen_sp: set[str] = set()
        latest_seasons: list[SeasonRecord] = []
        titles: list[str] = []
        for r in s_rows:
            if r.show_name and r.show_name not in titles:
                titles.append(r.show_name)
            sp = normalize_dir_path(r.season_path) or r.id
            if sp not in seen_sp:
                seen_sp.add(sp)
                latest_seasons.append(r)
        latest_seasons.sort(key=lambda x: (x.season_number, x.season_path))

        out = OpenWorkAggregateOut(
            tmdb_id=tmdb_id,
            titles=titles,
            seasons=[_season_to_detail(r) for r in latest_seasons],
            directory_groups=[_dir_group_to_out(g) for g in g_rows],
            season_mappings=[
                {
                    "id": m.id,
                    "source_tmdb_id": m.source_tmdb_id,
                    "source_season": m.source_season,
                    "season_path": m.season_path,
                    "target_tmdb_id": m.target_tmdb_id,
                    "target_season": m.target_season,
                    "target_title": m.target_title,
                    "numbering_mode": m.numbering_mode,
                    "expected_total_episodes": m.expected_total_episodes,
                }
                for m in m_rows
            ],
            manual_confirmations=[
                {
                    "id": c.id,
                    "season_path": c.season_path,
                    "season_number": c.season_number,
                    "confirmed_tmdb_id": c.confirmed_tmdb_id,
                    "confirmed_total_episodes": c.confirmed_total_episodes,
                    "broadcast_status": c.broadcast_status,
                    "note": scrub_sensitive_text(c.note),
                }
                for c in c_rows
            ],
        )
        return _json_envelope(out, request)

    @open_app.get(
        "/anomalies",
        operation_id="listAnomalies",
        tags=["ReadOnly"],
        summary="分页聚合查询异常剧集、待复核清理、待确认多目录组与实盘空壳",
        response_model=DataEnvelope[list[OpenAnomalyItemOut]],
        responses=_COMMON_ERROR_RESPONSES,
    )
    async def r06_list_anomalies(
        request: Request,
        kind: str | None = Query(default=None, description="season_anomaly | review_needed | directory_group | empty_shell"),
        updated_after: str | None = Query(default=None),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=50, ge=1, le=200),
        db: AsyncSession = Depends(get_db),
        _principal: OpenApiKeyPrincipal = Depends(require_open_scopes("read:all")),
    ) -> JSONResponse:
        dt_after = _parse_updated_after(updated_after)
        dt_naive = dt_after.replace(tzinfo=None) if dt_after else None
        items: list[OpenAnomalyItemOut] = []

        if kind in (None, "", "season_anomaly", "review_needed"):
            s_stmt = (
                select(SeasonRecord)
                .join(Task, SeasonRecord.task_id == Task.id)
                .where(
                    SeasonRecord.status.in_([
                        "review_needed",
                        "unknown",
                        "read_failed",
                        "identity_review",
                        "period_review",
                        "already_archived",
                        "archive_check",
                    ])
                )
            )
            if dt_naive is not None:
                s_stmt = s_stmt.where(SeasonRecord.updated_at >= dt_naive)
            s_stmt = s_stmt.order_by(Task.updated_at.desc(), SeasonRecord.updated_at.desc())
            seen_sp: set[str] = set()
            for r in (await db.scalars(s_stmt)).all():
                sp = normalize_dir_path(r.season_path) or r.id
                if sp in seen_sp:
                    continue
                seen_sp.add(sp)
                item_kind = "review_needed" if r.status in ("review_needed", "already_archived", "archive_check") else "season_anomaly"
                if kind and kind != item_kind:
                    continue
                items.append(
                    OpenAnomalyItemOut(
                        kind=item_kind,  # type: ignore[arg-type]
                        record_id=r.id,
                        target_path=r.season_path,
                        show_name=r.show_name,
                        tmdb_id=r.tmdb_id,
                        season_number=r.season_number,
                        status=r.status,
                        detail=scrub_sensitive_text(r.status_detail or ""),
                        updated_at=_fmt_iso(r.updated_at),
                    )
                )

        if kind in (None, "", "directory_group"):
            g_stmt = select(DirectoryGroup).where(DirectoryGroup.status == "pending_confirm")
            if dt_after is not None:
                g_stmt = g_stmt.where(DirectoryGroup.updated_at >= dt_after)
            for g in (await db.scalars(g_stmt)).all():
                items.append(
                    OpenAnomalyItemOut(
                        kind="directory_group",
                        record_id=g.id,
                        target_path=g.suggested_target_path or g.category_key,
                        show_name=g.title,
                        tmdb_id=g.tmdb_id,
                        season_number=None,
                        status=g.status,
                        detail=f"同 TMDB ID 多目录待确认 ({g.group_kind})",
                        updated_at=_fmt_iso(g.updated_at),
                    )
                )

        if kind in (None, "", "empty_shell"):
            l_stmt = select(SourceDirectoryLedger).where(
                SourceDirectoryLedger.ledger_status.in_(["empty_dir", "attachment_shell", "season_attachment_only", "read_failed"])
            )
            if dt_naive is not None:
                l_stmt = l_stmt.where(SourceDirectoryLedger.updated_at >= dt_naive)
            for l_row in (await db.scalars(l_stmt)).all():
                items.append(
                    OpenAnomalyItemOut(
                        kind="empty_shell",
                        record_id=l_row.id,
                        target_path=l_row.dir_path,
                        show_name=l_row.dir_name,
                        tmdb_id=l_row.tmdb_id,
                        season_number=None,
                        status=l_row.ledger_status,
                        detail=f"实盘账本状态: {l_row.ledger_status}",
                        updated_at=_fmt_iso(l_row.updated_at),
                    )
                )

        items.sort(key=lambda x: x.updated_at or "", reverse=True)
        total = len(items)
        total_pages = math.ceil(total / page_size) if total > 0 else 0
        start = (page - 1) * page_size
        page_meta = OpenApiPaginationMeta(
            page=page,
            page_size=page_size,
            total=total,
            total_pages=total_pages,
            has_next=page < total_pages,
        )
        return _json_envelope(items[start : start + page_size], request, pagination=page_meta)

    @open_app.get(
        "/directory-ledger",
        operation_id="listDirectoryLedger",
        tags=["ReadOnly"],
        summary="分页查询实盘目录盘点账本与清理审计记录",
        response_model=DataEnvelope[OpenDirectoryLedgerOut],
        responses=_COMMON_ERROR_RESPONSES,
    )
    async def r07_list_directory_ledger(
        request: Request,
        scope_root: str | None = Query(default=None),
        ledger_status: str | None = Query(default=None),
        updated_after: str | None = Query(default=None),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=50, ge=1, le=200),
        db: AsyncSession = Depends(get_db),
        _principal: OpenApiKeyPrincipal = Depends(require_open_scopes("read:all")),
    ) -> JSONResponse:
        dt_after = _parse_updated_after(updated_after)
        dt_naive = dt_after.replace(tzinfo=None) if dt_after else None

        l_filters = []
        if scope_root:
            nr = normalize_dir_path(scope_root)
            l_filters.append(or_(SourceDirectoryLedger.scope_root == nr, SourceDirectoryLedger.scope_root.startswith(nr + "/")))
        if ledger_status:
            l_filters.append(SourceDirectoryLedger.ledger_status == ledger_status.strip())
        if dt_naive is not None:
            l_filters.append(SourceDirectoryLedger.updated_at >= dt_naive)

        c_stmt = select(func.count()).select_from(SourceDirectoryLedger)
        if l_filters:
            c_stmt = c_stmt.where(*l_filters)
        total = int((await db.scalar(c_stmt)) or 0)
        total_pages = math.ceil(total / page_size) if total > 0 else 0

        l_stmt = select(SourceDirectoryLedger)
        if l_filters:
            l_stmt = l_stmt.where(*l_filters)
        l_stmt = (
            l_stmt.order_by(SourceDirectoryLedger.updated_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        l_rows = list((await db.scalars(l_stmt)).all())

        a_stmt = select(DirectoryCleanupAudit)
        if scope_root:
            nr = normalize_dir_path(scope_root)
            a_stmt = a_stmt.where(
                or_(
                    DirectoryCleanupAudit.source_scope_root == nr,
                    DirectoryCleanupAudit.source_scope_root.startswith(nr + "/"),
                )
            )
        if dt_naive is not None:
            a_stmt = a_stmt.where(DirectoryCleanupAudit.updated_at >= dt_naive)
        a_stmt = a_stmt.order_by(DirectoryCleanupAudit.updated_at.desc()).limit(page_size)
        a_rows = list((await db.scalars(a_stmt)).all())

        out = OpenDirectoryLedgerOut(
            ledgers=[
                OpenDirectoryLedgerItemOut(
                    dir_path=r.dir_path,
                    dir_name=r.dir_name,
                    scope_root=r.scope_root,
                    tmdb_id=r.tmdb_id or "",
                    ledger_status=r.ledger_status,
                    video_count=int(r.video_file_count or 0),
                    season_dir_count=int(r.physical_season_count or 0),
                    attachment_count=max(0, int(r.total_file_count or 0) - int(r.video_file_count or 0)),
                    matched_archive_path=r.archive_show_path or "",
                    updated_at=_fmt_iso(r.updated_at),
                )
                for r in l_rows
            ],
            audits=[
                OpenCleanupAuditItemOut(
                    id=a.id,
                    dir_path=a.source_show_path,
                    action=a.action,
                    outcome=a.root_state,
                    summary=f"{a.season_state} / {a.root_state}",
                    deleted_files_count=int((_safe_json_load(a.detail_json, {}) or {}).get("deleted_files") or 0)
                    if isinstance((_safe_json_load(a.detail_json, {}) or {}).get("deleted_files"), int)
                    else len((_safe_json_load(a.detail_json, {}) or {}).get("deleted_files") or []),
                    updated_at=_fmt_iso(a.updated_at),
                )
                for a in a_rows
            ],
        )
        page_meta = OpenApiPaginationMeta(
            page=page,
            page_size=page_size,
            total=total,
            total_pages=total_pages,
            has_next=page < total_pages,
        )
        return _json_envelope(out, request, pagination=page_meta)

    @open_app.get(
        "/directory-groups",
        operation_id="listDirectoryGroups",
        tags=["ReadOnly"],
        summary="查询同一 TMDB ID 多目录组清单与确认状态",
        response_model=DataEnvelope[list[OpenDirectoryGroupItemOut]],
        responses=_COMMON_ERROR_RESPONSES,
    )
    async def r08_list_directory_groups(
        request: Request,
        status: str | None = Query(default=None),
        tmdb_id: int | None = Query(default=None, ge=1),
        db: AsyncSession = Depends(get_db),
        _principal: OpenApiKeyPrincipal = Depends(require_open_scopes("read:all")),
    ) -> JSONResponse:
        stmt = select(DirectoryGroup)
        if status:
            stmt = stmt.where(DirectoryGroup.status == status.strip())
        if tmdb_id is not None:
            stmt = stmt.where(DirectoryGroup.tmdb_id == str(tmdb_id))
        stmt = stmt.order_by(DirectoryGroup.updated_at.desc())
        rows = list((await db.scalars(stmt)).all())
        return _json_envelope([_dir_group_to_out(g) for g in rows], request)

    @open_app.get(
        "/governance-rules",
        operation_id="getGovernanceRules",
        tags=["ReadOnly"],
        summary="查询已生效的跨条目季映射、人工确认、补缺站点规则与整理复用规则",
        response_model=DataEnvelope[OpenGovernanceRulesOut],
        responses=_COMMON_ERROR_RESPONSES,
    )
    async def r09_get_governance_rules(
        request: Request,
        db: AsyncSession = Depends(get_db),
        _principal: OpenApiKeyPrincipal = Depends(require_open_scopes("read:all")),
    ) -> JSONResponse:
        mappings = list((await db.scalars(select(SeasonMapping).where(SeasonMapping.is_active.is_(True)))).all())
        confs = list(
            (await db.scalars(select(ManualSeasonConfirmation).where(ManualSeasonConfirmation.is_active.is_(True)))).all()
        )
        site_rules = list((await db.scalars(select(GapFillSiteRule))).all())
        repair_rules = list(
            (await db.scalars(select(TransferRepairRule).where(TransferRepairRule.is_active.is_(True)))).all()
        )

        out = OpenGovernanceRulesOut(
            season_mappings=[
                {
                    "id": m.id,
                    "source_tmdb_id": m.source_tmdb_id,
                    "source_season": m.source_season,
                    "season_path": m.season_path,
                    "target_tmdb_id": m.target_tmdb_id,
                    "target_season": m.target_season,
                    "target_title": m.target_title,
                    "numbering_mode": m.numbering_mode,
                    "expected_total_episodes": m.expected_total_episodes,
                }
                for m in mappings
            ],
            manual_confirmations=[
                {
                    "id": c.id,
                    "season_path": c.season_path,
                    "tmdb_id": c.tmdb_id,
                    "season_number": c.season_number,
                    "confirmed_tmdb_id": c.confirmed_tmdb_id,
                    "confirmed_total_episodes": c.confirmed_total_episodes,
                    "broadcast_status": c.broadcast_status,
                }
                for c in confs
            ],
            gap_fill_site_rules=[
                {
                    "category": sr.category,
                    "status": sr.status,
                    "selected_site_ids": _safe_json_load(getattr(sr, "selected_site_ids_json", "[]"), []),
                    "version": getattr(sr, "version", 1),
                }
                for sr in site_rules
            ],
            transfer_repair_rules=[
                {
                    "id": rr.id,
                    "scope_kind": rr.scope_kind,
                    "show_title": rr.show_title,
                    "tmdb_id": rr.tmdb_id,
                    "season_number": rr.season_number,
                    "numbering_mode": rr.numbering_mode,
                    "episode_offset": rr.episode_offset,
                }
                for rr in repair_rules
            ],
        )
        return _json_envelope(out, request)

    # ==========================================================
    # 2. 剧集目录异常工单 (I01-I04 · Tag: Issues · 黑盒闭环)
    # ==========================================================

    @open_app.post(
        "/issues",
        operation_id="createIssue",
        tags=["Issues"],
        summary="提交剧集目录异常工单（外部不参与处理过程，短等终态返 200，后台/内部处理返 202）",
        response_model=DataEnvelope[IssueRecordOut],
        responses={
            200: {"model": DataEnvelope[IssueRecordOut], "description": "已在等待窗口内自动闭环结案"},
            202: {
                "model": DataEnvelope[IssueRecordOut],
                "description": "工单已受理或转入 MediaFlow 内部工作台处理中",
                "headers": {
                    "Location": {
                        "description": "工单结果轮询路径",
                        "schema": {"type": "string", "format": "uri-reference"},
                    }
                },
            },
            **_COMMON_ERROR_RESPONSES,
            404: {"model": ErrorEnvelope, "description": "目标未找到"},
            409: {"model": ErrorEnvelope, "description": "目标多目录歧义或幂等键参数冲突"},
        },
    )
    async def i01_create_issue(
        request: Request,
        body: IssueCreateRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
        principal: OpenApiKeyPrincipal = Depends(require_open_scopes("issue:submit")),
    ) -> JSONResponse:
        status_code, record_out, extra_headers = await create_external_issue(
            body, principal, idempotency_key=idempotency_key
        )
        return _json_envelope(record_out, request, status_code=status_code, headers=extra_headers)

    @open_app.post(
        "/issues/batch",
        operation_id="createIssueBatch",
        tags=["Issues"],
        status_code=202,
        summary="批量提交剧集目录异常工单（单批 1-20 条，异步串行处理）",
        response_model=DataEnvelope[IssueBatchAcceptedOut],
        responses={
            202: {"model": DataEnvelope[IssueBatchAcceptedOut], "description": "批量工单已受理入队"},
            **_COMMON_ERROR_RESPONSES,
            409: {"model": ErrorEnvelope, "description": "目标多目录歧义或幂等键参数冲突"},
        },
    )
    async def i02_create_issue_batch(
        request: Request,
        body: IssueBatchCreateRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
        principal: OpenApiKeyPrincipal = Depends(require_open_scopes("issue:submit")),
    ) -> JSONResponse:
        accepted = await create_external_issues_batch(body, principal, idempotency_key=idempotency_key)
        return _json_envelope(accepted, request, status_code=202)

    @open_app.get(
        "/issues/{issue_id}",
        operation_id="getIssue",
        tags=["Issues"],
        summary="查询单个剧集目录异常工单的当前状态与最终处理结果",
        response_model=DataEnvelope[IssueRecordOut],
        responses={**_COMMON_ERROR_RESPONSES, 404: {"model": ErrorEnvelope, "description": "工单不存在"}},
    )
    async def i03_get_issue(
        request: Request,
        issue_id: str = Path(..., min_length=4, max_length=64),
        db: AsyncSession = Depends(get_db),
        _principal: OpenApiKeyPrincipal = Depends(require_open_scopes("issue:submit", "read:all")),
    ) -> JSONResponse:
        out = await get_external_issue(db, issue_id)
        return _json_envelope(out, request)

    @open_app.get(
        "/issues",
        operation_id="listIssues",
        tags=["Issues"],
        summary="多条件分页查询剧集目录异常工单列表与结果",
        response_model=DataEnvelope[list[IssueRecordOut]],
        responses=_COMMON_ERROR_RESPONSES,
    )
    async def i04_list_issues(
        request: Request,
        status: str | None = Query(default=None),
        is_terminal: bool | None = Query(default=None),
        external_issue_id: str | None = Query(default=None),
        tmdb_id: int | None = Query(default=None, ge=1),
        season_path: str | None = Query(default=None),
        updated_after: str | None = Query(default=None),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=50, ge=1, le=200),
        db: AsyncSession = Depends(get_db),
        _principal: OpenApiKeyPrincipal = Depends(require_open_scopes("issue:submit", "read:all")),
    ) -> JSONResponse:
        dt_after = _parse_updated_after(updated_after)
        items, page_meta = await list_external_issues(
            db,
            status=status,
            is_terminal=is_terminal,
            external_issue_id=external_issue_id,
            tmdb_id=tmdb_id,
            season_path=season_path,
            updated_after=dt_after,
            page=page,
            page_size=page_size,
        )
        return _json_envelope(items, request, pagination=page_meta)

    # ==========================================================
    # 3. PT 站影视剧资源检索 (P01-P05 · Tag: PTSearch · 纯只读)
    # ==========================================================

    @open_app.get(
        "/pt/sites",
        operation_id="listPtSites",
        tags=["PTSearch"],
        summary="获取脱敏 PT 站点目录、MP 默认索引站点与 MediaFlow 分类规则站点",
        response_model=DataEnvelope[PtSiteCatalogOut],
        responses={**_COMMON_ERROR_RESPONSES, 502: {"model": ErrorEnvelope, "description": "上游 MP 错误"}},
    )
    async def p01_list_pt_sites(
        request: Request,
        db: AsyncSession = Depends(get_db),
        _principal: OpenApiKeyPrincipal = Depends(require_open_scopes("pt:search", "read:all")),
    ) -> JSONResponse:
        catalog = await list_sanitized_pt_sites(db)
        return _json_envelope(catalog, request)

    @open_app.post(
        "/pt/search",
        operation_id="searchPtResources",
        tags=["PTSearch"],
        summary="提交单个影视剧 PT 站资源检索（支持快照翻页、防撞片核验、标题裁决与超时平滑转异步）",
        response_model=DataEnvelope[PtSearchDataOut],
        responses={
            200: {"model": DataEnvelope[PtSearchDataOut], "description": "检索完成并返回脱敏结构化资源页"},
            202: {
                "model": DataEnvelope[PtSearchDataOut],
                "description": "慢查询超过等待窗口已平滑转为异步作业",
                "headers": {
                    "Location": {
                        "description": "异步检索任务轮询路径",
                        "schema": {"type": "string", "format": "uri-reference"},
                    }
                },
            },
            **_COMMON_ERROR_RESPONSES,
            410: {"model": ErrorEnvelope, "description": "分页快照已过期"},
            502: {"model": ErrorEnvelope, "description": "上游 MP 检索错误"},
            504: {"model": ErrorEnvelope, "description": "上游 MP 检索超时"},
        },
    )
    async def p02_search_pt_resources(
        request: Request,
        body: PtSearchRequest,
        principal: OpenApiKeyPrincipal = Depends(require_open_scopes("pt:search")),
    ) -> JSONResponse:
        status_code, data_out, page_meta, query_meta, extra_headers = await execute_open_pt_search(body, principal)
        return _json_envelope(
            data_out,
            request,
            status_code=status_code,
            pagination=page_meta,
            query=query_meta,
            headers=extra_headers,
        )

    @open_app.post(
        "/pt/search/jobs",
        operation_id="createPtSearchJob",
        tags=["PTSearch"],
        status_code=202,
        summary="创建异步批量 PT 资源检索作业（单批 1-20 个目标，串行节流执行）",
        response_model=DataEnvelope[PtSearchJobOut],
        responses={
            202: {
                "model": DataEnvelope[PtSearchJobOut],
                "description": "批量检索作业已创建入队",
                "headers": {
                    "Location": {
                        "description": "异步检索任务轮询路径",
                        "schema": {"type": "string", "format": "uri-reference"},
                    }
                },
            },
            **_COMMON_ERROR_RESPONSES,
            409: {"model": ErrorEnvelope, "description": "幂等键参数冲突"},
        },
    )
    async def p03_create_pt_search_job(
        request: Request,
        body: PtSearchJobCreateRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
        principal: OpenApiKeyPrincipal = Depends(require_open_scopes("pt:search")),
    ) -> JSONResponse:
        job_out = await create_pt_search_batch_job(body, principal, idempotency_key=idempotency_key)
        headers = {"Location": f"/api/open/v1/pt/search/jobs/{job_out.job_id}"}
        return _json_envelope(job_out, request, status_code=202, headers=headers)

    @open_app.get(
        "/pt/search/jobs/{job_id}",
        operation_id="getPtSearchJob",
        tags=["PTSearch"],
        summary="查询异步批量 PT 资源检索任务进度与结果",
        response_model=DataEnvelope[PtSearchJobOut],
        responses={**_COMMON_ERROR_RESPONSES, 404: {"model": ErrorEnvelope, "description": "异步任务不存在"}},
    )
    async def p04_get_pt_search_job(
        request: Request,
        job_id: str = Path(..., min_length=4, max_length=64),
        db: AsyncSession = Depends(get_db),
        _principal: OpenApiKeyPrincipal = Depends(require_open_scopes("pt:search", "read:all")),
    ) -> JSONResponse:
        job_out = await get_pt_search_batch_job(db, job_id)
        return _json_envelope(job_out, request)

    @open_app.post(
        "/pt/torrents/analyze",
        operation_id="analyzePtTorrents",
        tags=["PTSearch"],
        summary="纯离线无状态 PT 种子标题解析裁决器（不访问 MP/PT）",
        response_model=DataEnvelope[PtTorrentAnalyzeOut],
        responses=_COMMON_ERROR_RESPONSES,
    )
    async def p05_analyze_pt_torrents(
        request: Request,
        body: PtTorrentAnalyzeRequest,
        _principal: OpenApiKeyPrincipal = Depends(require_open_scopes("read:all", "pt:search")),
    ) -> JSONResponse:
        items, arbiter = analyze_offline_torrents(body)
        return _json_envelope(PtTorrentAnalyzeOut(arbiter_summary=arbiter, items=items), request)

    return open_app
