"""MediaFlow 外部系统开放 API 子应用 (/api/open/v1) — 遵循 OpenAPI 3.1 与标准 data-meta 信封。

包含 18 个业务端点 + 2 个 OpenAPI 3.1 终态 Webhooks：
- ReadOnly (R01-R09): 系统概览、任务、剧季分页、按路径反查、作品聚合、异常池、实盘目录台账、多目录组、治理规则
- Issues   (I01-I04): 单个/批量提交黑盒目录异常工单、查询单条/分页工单状态与结果（外部不参与处理过程）
- PTSearch (P01-P05): 脱敏 PT 站点目录、实时/快照检索、异步批量检索作业创建与查询、纯离线种子标题解析裁决器
"""

from __future__ import annotations

from datetime import datetime, timezone
import time
from typing import Any

from fastapi import Depends, FastAPI, Header, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.openapi.utils import get_openapi
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.config import VERSION, get_settings
from app.core.open_api_auth import (
    OpenApiError,
    OpenApiKeyPrincipal,
    authenticate_open_request,
    bearer_auth_scheme,
    principal_supports_show_tree_capability,
    require_open_scopes,
    scrub_nested_mapping,
    scrub_sensitive_text,
)
from app.database import get_db
from app.schemas.open_v1 import (
    DataEnvelope,
    ErrorEnvelope,
    IssueBatchAcceptedOut,
    IssueBatchCreateRequest,
    IssueCreateRequest,
    IssueRecordOut,
    IssueStatusLiteral,
    OpenApiErrorBody,
    OpenApiErrorDetail,
    OpenApiPaginationMeta,
    PtSearchDataOut,
    PtSearchJobCreateRequest,
    PtSearchJobOut,
    PtSearchRequest,
    PtSiteCatalogOut,
    PtTorrentAnalyzeOut,
    PtTorrentAnalyzeRequest,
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
    500: {"model": ErrorEnvelope, "description": "内部处理异常"},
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


def _request_id_from(request: Request) -> str | None:
    rid = (request.headers.get("X-Request-Id") or "").strip()
    # 仅回传可直接安全用作 HTTP 响应头的短 ID，非法值交由 build_open_meta 生成。
    if not rid or len(rid) > 128 or not rid.isascii() or not rid.isprintable():
        return None
    safe = scrub_sensitive_text(rid)
    return safe if safe.isascii() else None


def _extract_valid_external_issue_id(raw_val: Any) -> str | None:
    """仅当原始 external_issue_id 为合法非空字符串（长度 <= 128 且无控制字符）时返回脱敏值。"""
    if not isinstance(raw_val, str) or len(raw_val) > 128:
        return None
    cleaned = raw_val.strip()
    if not cleaned or any(ord(c) < 32 for c in cleaned):
        return None
    return scrub_sensitive_text(cleaned)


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
        "data": scrub_nested_mapping(_dump_jsonable(data)),
        "meta": meta.model_dump(mode="json", exclude_none=True),
    }
    resp_headers = {"X-Request-Id": meta.request_id}
    if headers:
        resp_headers.update(headers)
    return JSONResponse(status_code=status_code, content=payload, headers=resp_headers)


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
        t0 = time.perf_counter()
        status_code = 500
        try:
            # 在 FastAPI 解码 JSON 前验证 Key，未配置时连畸形请求和未知路径也统一返回 503。
            try:
                authenticate_open_request(
                    request, request.headers.get("x-api-key"), await bearer_auth_scheme(request)
                )
            except OpenApiError as exc:
                response = await _handle_open_api_error(request, exc)
            else:
                response = await call_next(request)
            response.headers["Cache-Control"] = "no-store"
            status_code = int(getattr(response, "status_code", 500))
            return response
        finally:
            try:
                latency_ms = max(0.0, (time.perf_counter() - t0) * 1000.0)
                route_obj = request.scope.get("route")
                route_tpl = getattr(route_obj, "path", None) if route_obj is not None else None
                if rel_path not in EXCLUDED_PATHS and route_tpl not in EXCLUDED_PATHS:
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
                details=[OpenApiErrorDetail(**scrub_nested_mapping(d)) for d in exc.details],
            ),
            meta=meta,
        )
        headers = {"X-Request-Id": meta.request_id, **exc.headers}
        return JSONResponse(status_code=exc.status_code, content=env.model_dump(mode="json", exclude_none=True), headers=headers)

    @open_app.exception_handler(RequestValidationError)
    async def _handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        meta = build_open_meta(_request_id_from(request))
        route_obj = request.scope.get("route")
        route_path = getattr(route_obj, "path", None) if route_obj is not None else None
        is_issue_batch = route_path == "/issues/batch" or request.url.path.rstrip("/").endswith("/issues/batch")
        raw_items = exc.body.get("items") if (is_issue_batch and isinstance(exc.body, dict)) else None

        details: list[OpenApiErrorDetail] = []
        for err in exc.errors():
            raw_loc = tuple(err.get("loc") or ())
            loc_parts = [str(p) for p in raw_loc if p not in ("body", "query", "path", "header")]
            if err.get("type") == "extra_forbidden":
                loc_parts[-1:] = ["unknown_field"]
            field_name = scrub_sensitive_text(".".join(loc_parts)) or "request"

            item_index: int | None = None
            detail_code: str | None = None
            ext_id: str | None = None
            if (
                is_issue_batch
                and len(raw_loc) >= 3
                and raw_loc[0] == "body"
                and raw_loc[1] == "items"
                and isinstance(raw_loc[2], int)
                and not isinstance(raw_loc[2], bool)
                and raw_loc[2] >= 0
            ):
                item_index = raw_loc[2]
                detail_code = "VALIDATION_ERROR"
                if isinstance(raw_items, list) and item_index < len(raw_items):
                    raw_item = raw_items[item_index]
                    if isinstance(raw_item, dict):
                        ext_id = _extract_valid_external_issue_id(raw_item.get("external_issue_id"))

            details.append(
                OpenApiErrorDetail(
                    field=field_name,
                    reason=scrub_sensitive_text(str(err.get("msg") or "invalid value")),
                    index=item_index,
                    code=detail_code,
                    external_issue_id=ext_id,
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
            from app.core.open_api_metrics import FIXED_OPEN_V1_ROUTES

            for route in FIXED_OPEN_V1_ROUTES:
                operation = schema["paths"][route.path][route.method.lower()]
                operation["x-any-of-scopes"] = list(route.scopes)
            # 移除 FastAPI 默认未使用的 HTTPValidationError，全部 422 统一使用 ErrorEnvelope
            schemas_map.pop("HTTPValidationError", None)
            schemas_map.pop("ValidationError", None)
            for path_obj in [*schema.get("paths", {}).values(), *schema.get("webhooks", {}).values()]:
                if not isinstance(path_obj, dict):
                    continue
                for op_obj in path_obj.values():
                    if not isinstance(op_obj, dict):
                        continue
                    if op_obj.get("security"):
                        op_obj.setdefault("parameters", []).append({
                            "name": "X-Request-Id", "in": "header", "required": False,
                            "description": "可选请求跟踪标识，使用可打印 ASCII 字符",
                            "schema": {"type": "string", "maxLength": 128},
                        })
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
            swagger_ui_parameters={"spec": open_app.openapi(), "validatorUrl": None},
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
        x_mediaflow_signature: str = Header(..., alias="X-MediaFlow-Signature"),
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
        x_mediaflow_signature: str = Header(..., alias="X-MediaFlow-Signature"),
    ) -> dict[str, bool]:
        return {"received": True}

    # ==========================================================
    # 1. 只读查询底座
    from app.api.open_reads import register_read_routes

    register_read_routes(open_app)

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
        summary="批量提交剧集目录异常工单（单批 1-20 条，整批原子受理、一次性汇总条目级错误并异步串行处理）",
        response_model=DataEnvelope[IssueBatchAcceptedOut],
        responses={
            404: {"model": ErrorEnvelope, "description": "存在未找到目标的条目（error.details 按下标汇总全部坏项）"},
            202: {"model": DataEnvelope[IssueBatchAcceptedOut], "description": "批量工单已受理入队"},
            **_COMMON_ERROR_RESPONSES,
            409: {"model": ErrorEnvelope, "description": "存在多目录歧义、外部单号冲突或批次幂等键参数冲突"},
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
        out = await get_external_issue(db, issue_id, _principal)
        return _json_envelope(out, request)

    @open_app.get(
        "/issues",
        operation_id="listIssues",
        tags=["Issues"],
        summary="多条件分页查询剧集目录异常工单列表与结果",
        response_model=DataEnvelope[list[IssueRecordOut]],
        responses={
            200: {
                "model": DataEnvelope[list[IssueRecordOut]],
                "description": "分页工单列表；当当前 Key 具备 issue:submit 且启用整剧模式并绑定受管前缀时，附加 X-MediaFlow-Issue-Capability 能力提示头",
                "headers": {
                    "X-MediaFlow-Issue-Capability": {
                        "description": "当前调用方获准的整剧工单能力标识（例如 show_tree_v1），仅对具备完整整剧授权的 Key 输出",
                        "schema": {"type": "string", "examples": ["show_tree_v1"]},
                    }
                },
            },
            **_COMMON_ERROR_RESPONSES,
        },
    )
    async def i04_list_issues(
        request: Request,
        status: IssueStatusLiteral | None = Query(default=None),
        is_terminal: bool | None = Query(default=None),
        external_issue_id: str | None = Query(default=None),
        tmdb_id: int | None = Query(default=None, ge=1, le=9223372036854775807),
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
            principal=_principal,
            status=status,
            is_terminal=is_terminal,
            external_issue_id=external_issue_id,
            tmdb_id=tmdb_id,
            season_path=season_path,
            updated_after=dt_after,
            page=page,
            page_size=page_size,
        )
        cap_headers = (
            {"X-MediaFlow-Issue-Capability": "show_tree_v1"}
            if principal_supports_show_tree_capability(_principal)
            else None
        )
        return _json_envelope(items, request, pagination=page_meta, headers=cap_headers)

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
        job_out = await get_pt_search_batch_job(db, job_id, _principal)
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
