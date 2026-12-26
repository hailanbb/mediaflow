"""开放 v1 的九个只读接口。仅访问已保存的记录与健康快照，不触发扫描或上游探测。"""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextvars import ContextVar
import json
import math
import re

from fastapi import Depends, FastAPI, Path, Query, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import func, literal, literal_column, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.open_v1 import _COMMON_ERROR_RESPONSES, _fmt_iso, _json_envelope, _parse_updated_after
from app.config import VERSION, get_settings
from app.core.directory_governance import normalize_dir_path
from app.core.identity_resolver import resolve_active_season_mapping
from app.core.manual_confirmation import resolve_active_manual_confirmation
from app.core.open_api_auth import (
    OpenApiError, OpenApiKeyPrincipal, require_open_scopes,
)
from app.core.season_classifier import classify_single_record
from app.database import get_db
from app.models.directory_audit import DirectoryCleanupAudit, SourceDirectoryLedger
from app.models.directory_group import DirectoryGroup
from app.models.manual_confirmation import ManualSeasonConfirmation
from app.models.season import SeasonRecord
from app.models.season_mapping import SeasonMapping
from app.models.task import Task
from app.models.transfer_repair import TransferRepairRule
from app.schemas.open_v1 import (
    DataEnvelope, ErrorEnvelope, ManagedRootsOut, OpenAnomalyItemOut, OpenAnomalyKind,
    OpenApiPaginationMeta, OpenCleanupAuditItemOut, OpenConfirmationOut, OpenConflictOut,
    OpenDirectoryGroupItemOut, OpenDirectoryLedgerItemOut, OpenDirectoryLedgerOut,
    OpenDirectoryMemberOut, OpenGovernanceRulesOut, OpenMappingOut, OpenRepairRuleOut,
    OpenSeasonDetailOut, OpenSeasonEvidenceOut, OpenSeasonItemOut, OpenServiceHealthOut,
    OpenSiteRuleOut, OpenTaskItemOut, OpenTaskSummaryOut, OpenWorkAggregateOut, SystemOverviewOut,
)
from app.services.download_service import get_gap_fill_site_rules


# 一个请求内的 SQL 过滤和证据投影共用同一组根目录，避免逐行重读热配置。
_READ_ROOTS: ContextVar[tuple[str, ...]] = ContextVar("open_read_roots", default=())


def _normalize(raw: str | None) -> str:
    """查询条件、历史记录与跨任务去重使用完全相同的规范化规则。"""
    if not isinstance(raw, str) or raw != raw.strip() or not raw.startswith("/") or "\\" in raw or "\x00" in raw:
        return ""
    if any(segment in (".", "..") for segment in raw.split("/")):
        return ""
    return normalize_dir_path("/" + raw.lstrip("/"))


async def _read_db(db: AsyncSession = Depends(get_db)) -> AsyncIterator[AsyncSession]:
    # 仅给当前 SQLite 连接注册纯函数；不修改表或持久化配置。
    conn = await db.connection()
    raw = await conn.get_raw_connection()
    await raw.driver_connection.create_function("mf_read_path", 1, _normalize, deterministic=True)
    cfg = get_settings()
    roots = (_normalize(cfg.source_root), _normalize(cfg.archive_root))
    token = _READ_ROOTS.set(tuple(root for root in roots if root and root != "/"))
    try:
        yield db
    finally:
        _READ_ROOTS.reset(token)


def _safe_path(path: str | None) -> str:
    norm = _normalize(path)
    return norm if any(norm == root or norm.startswith(root + "/") for root in _READ_ROOTS.get()) else ""


def _required_path(path: str) -> str:
    norm = _safe_path(path)
    if not norm:
        raise OpenApiError(403, "PATH_OUT_OF_SANDBOX", "路径必须位于受管源目录或归档目录内，且不能含穿越片段")
    return norm


def _within(column, *roots):
    # 使用逐字符精确比较，禁止 SQLite LIKE 将用户路径中的 %、_ 或大小写变成通配匹配。
    path = func.mf_read_path(column)
    return or_(False, *(or_(path == root, func.substr(path, 1, len(root) + 1) == root + "/") for root in roots))


def _since(updated_after: str | None) -> str | None:
    parsed = _parse_updated_after(updated_after)
    # SQLite CURRENT_TIMESTAMP 没有小数部分。整秒边界按秒格式比较，避免遗漏与边界相等的历史行。
    return parsed.replace(tzinfo=None).isoformat(sep=" ") if parsed else None


def _json(raw: str | None, default):
    try:
        value = json.loads(raw or "")
    except (ValueError, TypeError, RecursionError):
        return default
    return value if isinstance(value, type(default)) else default


def _numbers(values: list) -> list[int]:
    return [int(x) for x in values if re.fullmatch(r"[0-9]{1,12}", str(x))]


def _project(model, payload: dict):
    """白名单按模型收窄。单个旧字段类型损坏时仅丢弃该字段，仍可查询其余证据。"""
    try:
        return model.model_validate(payload)
    except ValidationError as exc:
        invalid = {err["loc"][0] for err in exc.errors() if err["loc"]}
        return model.model_validate({k: v for k, v in payload.items() if k not in invalid})


def _page(page: int, page_size: int, total: int) -> OpenApiPaginationMeta:
    pages = math.ceil(total / page_size)
    return OpenApiPaginationMeta(
        page=page, page_size=page_size, total=total, total_pages=pages, has_next=page < pages,
    )


def _seasons(latest_only: bool = True):
    # 先取同一路径的最新记录，后应用状态、作品及增量筛选，旧异常不能因新状态不匹配而复活。
    order = (
        Task.updated_at.desc(), literal_column("tasks.rowid").desc(),
        SeasonRecord.updated_at.desc(), literal_column("season_records.rowid").desc(),
    )
    stmt = select(SeasonRecord).join(Task, SeasonRecord.task_id == Task.id)
    if latest_only:
        ranked = select(
            SeasonRecord.id,
            func.row_number().over(
                partition_by=func.mf_read_path(SeasonRecord.season_path), order_by=order
            ).label("rn"),
        ).join(Task, SeasonRecord.task_id == Task.id).subquery()
        stmt = stmt.join(ranked, ranked.c.id == SeasonRecord.id).where(ranked.c.rn == 1)
    return stmt.where(
        _within(SeasonRecord.season_path, *_READ_ROOTS.get()), _within(SeasonRecord.show_path, *_READ_ROOTS.get()),
    ).order_by(*order)


def _season_to_item(r: SeasonRecord) -> OpenSeasonItemOut:
    return OpenSeasonItemOut(
        id=r.id, task_id=r.task_id, show_name=r.show_name,
        show_path=_normalize(r.show_path), season_path=_normalize(r.season_path),
        tmdb_id=r.tmdb_id, season_number=r.season_number,
        total_episodes=r.total_episodes, local_episode_count=r.local_episode_count,
        recognized_episodes=_numbers(_json(r.recognized_episodes_json, [])),
        missing_episodes=_numbers(_json(r.missing_episodes_json, [])),
        duplicate_episodes=_numbers(_json(r.duplicate_episodes_json, [])),
        status=r.status, status_detail=r.status_detail,
        archive_target_path=_safe_path(r.archive_target_path) or None, season_finished=r.season_finished,
        last_checked_at=_fmt_iso(r.last_checked_at), updated_at=_fmt_iso(r.updated_at),
    )


async def _season_to_detail(db: AsyncSession, r: SeasonRecord) -> OpenSeasonDetailOut:
    base = _season_to_item(r)
    mapping = _json(r.mapping_json, {})
    if "season_path" in mapping:
        mapping["season_path"] = _safe_path(mapping["season_path"])
    tid = int(r.tmdb_id) if r.tmdb_id and r.tmdb_id.isdecimal() else None
    effective = await resolve_active_season_mapping(db, tid, r.season_number, base.show_path, base.season_path)
    manual = await resolve_active_manual_confirmation(
        db, tmdb_id=r.tmdb_id, season_number=r.season_number,
        show_path=base.show_path, season_path=base.season_path,
    )
    # 用持久化事实输出，避免展示层对特别季 0 和尚未人工确认的季号作默认填充。
    row = await db.get(ManualSeasonConfirmation, manual["id"]) if manual else None
    active = OpenConfirmationOut.model_validate(row, from_attributes=True) if row else None
    if active:
        active.season_path = _safe_path(active.season_path)
    return OpenSeasonDetailOut(
        **base.model_dump(),
        evidence=_project(OpenSeasonEvidenceOut, _json(r.evidence_json, {})),
        conflict=_project(OpenConflictOut, _json(r.conflict_json, {})),
        mapping=_project(OpenMappingOut, mapping),
        effective_mapping=_project(OpenMappingOut, effective) if effective else None,
        manual_confirmation=active,
    )


def _dir_group_to_out(g: DirectoryGroup) -> OpenDirectoryGroupItemOut | None:
    paths = []
    for value in _json(g.paths_json, []):
        if isinstance(value, str) and (path := _safe_path(value)):
            paths.append(path)
        if not isinstance(value, dict):
            continue
        path = _safe_path(value.get("norm_path") or value.get("path") or value.get("show_path"))
        if not path:
            continue
        episodes = value.get("episodes_by_season")
        value["episodes_by_season"] = {
            k: _numbers(v) for k, v in episodes.items() if k.isdecimal() and isinstance(v, list)
        } if isinstance(episodes, dict) else {}
        paths.append(_project(OpenDirectoryMemberOut, {**value, "norm_path": path}))
    suggested = _safe_path(g.suggested_target_path)
    confirmed = _safe_path(g.confirmed_target_path)
    if not paths and not suggested and not confirmed:
        return None
    return OpenDirectoryGroupItemOut(
        id=g.id, task_id=g.task_id, tmdb_id=g.tmdb_id,
        category_key=_safe_path(g.category_key) if g.category_key.startswith("/") else g.category_key,
        group_kind=g.group_kind, title=g.title, paths=paths, suggested_target_path=suggested,
        confirmed_target_path=confirmed, confirmation_mode=g.confirmation_mode,
        status=g.status, season_count=g.season_count, updated_at=_fmt_iso(g.updated_at),
    )


async def _groups(db: AsyncSession, *, tmdb_id=None, status=None, since=None):
    stmt = select(DirectoryGroup).order_by(DirectoryGroup.updated_at.desc(), DirectoryGroup.id)
    if tmdb_id is not None:
        stmt = stmt.where(DirectoryGroup.tmdb_id == str(tmdb_id))
    if status:
        stmt = stmt.where(DirectoryGroup.status == status.strip())
    if since:
        stmt = stmt.where(DirectoryGroup.updated_at >= since)
    return [out for row in await db.scalars(stmt) if (out := _dir_group_to_out(row))]


async def _rules(db: AsyncSession, tmdb_id: int | None = None):
    m, c = SeasonMapping, ManualSeasonConfirmation
    maps = select(m).where(m.is_active.is_(True), m.mapping_kind != "revoked")
    confs = select(c).where(c.is_active.is_(True))
    if tmdb_id is not None:
        maps = maps.where(or_(m.source_tmdb_id == tmdb_id, m.target_tmdb_id == tmdb_id))
        confs = confs.where(or_(c.tmdb_id == str(tmdb_id), c.confirmed_tmdb_id == tmdb_id))
    mappings = [
        OpenMappingOut.model_validate(row, from_attributes=True)
        for row in await db.scalars(maps.order_by(m.id))
        if not (row.season_path or row.show_path) or _safe_path(row.season_path or row.show_path)
    ]
    confirmations = [
        OpenConfirmationOut.model_validate(row, from_attributes=True)
        for row in await db.scalars(confs.order_by(c.id))
        if not (row.season_path or row.show_path) or _safe_path(row.season_path or row.show_path)
    ]
    return mappings, confirmations


def register_read_routes(open_app: FastAPI) -> None:
    @open_app.get(
        "/system/overview", operation_id="getSystemOverview", tags=["ReadOnly"],
        summary="系统运行状态、服务最近探测结果与受管目录",
        response_model=DataEnvelope[SystemOverviewOut], responses=_COMMON_ERROR_RESPONSES,
    )
    async def r01_get_system_overview(
        request: Request,
        principal: OpenApiKeyPrincipal = Depends(require_open_scopes("read:all")),
    ) -> JSONResponse:
        from app.api.system import get_health_meta_snapshot

        cfg = get_settings()
        snapshot = get_health_meta_snapshot()
        health = {}
        for key in ("cd2", "moviepilot", "tmdb", "douban", "neodb"):
            meta = snapshot.get(key) or {}
            status = str(meta.get("status") or "unknown")
            health[key] = _project(OpenServiceHealthOut, {
                "status": status if re.fullmatch(r"[a-z_]{1,40}", status) else "unknown",
                "latency_ms": meta.get("latency_ms"), "checked_at": meta.get("checked_at"),
            })
        data = SystemOverviewOut(
            app_name=cfg.app_name, version=VERSION, service_health=health,
            services_configured={
                "clouddrive2": bool(cfg.cd2_url and cfg.cd2_token),
                "moviepilot": bool(cfg.mp_url and cfg.mp_token),
                "tmdb": bool(cfg.tmdb_api_key),
                "douban_proxy": bool(cfg.douban_proxy_base),
                "neodb": bool(cfg.neodb_enabled),
            },
            managed_roots=ManagedRootsOut(
                source_root=cfg.source_root or "", archive_root=cfg.archive_root or "",
                library_root=cfg.library_root or "",
            ),
            caller_key_id=principal.key_id, caller_scopes=sorted(principal.scopes),
        )
        return _json_envelope(data, request)

    @open_app.get(
        "/tasks", operation_id="listTasks", tags=["ReadOnly"], summary="初检任务及最近一次五模块统计",
        response_model=DataEnvelope[list[OpenTaskItemOut]], responses=_COMMON_ERROR_RESPONSES,
    )
    async def r02_list_tasks(
        request: Request,
        _principal: OpenApiKeyPrincipal = Depends(require_open_scopes("read:all")),
        db: AsyncSession = Depends(_read_db),
    ) -> JSONResponse:
        stmt = select(Task).where(_within(Task.source_path, *_READ_ROOTS.get())).order_by(Task.updated_at.desc(), Task.id)
        rows = [
            OpenTaskItemOut(
                id=t.id, name=t.name, source_path=_normalize(t.source_path), media_type=t.media_type,
                status=t.status, summary=_project(OpenTaskSummaryOut, _json(t.summary_json, {})),
                created_at=_fmt_iso(t.created_at), updated_at=_fmt_iso(t.updated_at),
            )
            for t in await db.scalars(stmt)
        ]
        # 未生成汇总的扫描任务仍返回 {}，不把未知统计写成零。
        return _json_envelope([row.model_dump(exclude_unset=True) for row in rows], request)

    @open_app.get(
        "/seasons", operation_id="listSeasons", tags=["ReadOnly"], summary="多条件分页查询最新有效剧季记录",
        response_model=DataEnvelope[list[OpenSeasonItemOut]], responses=_COMMON_ERROR_RESPONSES,
    )
    async def r03_list_seasons(
        request: Request,
        tmdb_id: int | None = Query(None, ge=1),
        status: str | None = Query(None, max_length=64),
        path_prefix: str | None = Query(None, min_length=1, max_length=1024),
        updated_after: str | None = Query(None, description="ISO-8601 UTC 时间戳"),
        latest_only: bool = Query(True, description="同一 season_path 仅保留最新任务记录"),
        page: int = Query(1, ge=1),
        page_size: int = Query(50, ge=1, le=200),
        _principal: OpenApiKeyPrincipal = Depends(require_open_scopes("read:all")),
        db: AsyncSession = Depends(_read_db),
    ) -> JSONResponse:
        stmt = _seasons(latest_only)
        if tmdb_id is not None:
            stmt = stmt.where(SeasonRecord.tmdb_id == str(tmdb_id))
        if status:
            stmt = stmt.where(SeasonRecord.status == status.strip())
        if path_prefix:
            root = _required_path(path_prefix)
            stmt = stmt.where(or_(_within(SeasonRecord.season_path, root), _within(SeasonRecord.show_path, root)))
        if since := _since(updated_after):
            stmt = stmt.where(SeasonRecord.updated_at >= since)
        ids = stmt.with_only_columns(SeasonRecord.id).order_by(None).subquery()
        total = await db.scalar(select(func.count()).select_from(ids))
        rows = await db.scalars(stmt.offset(min((page - 1) * page_size, total)).limit(page_size))
        return _json_envelope([_season_to_item(r) for r in rows], request, pagination=_page(page, page_size, total))

    @open_app.get(
        "/seasons/by-path", operation_id="getSeasonByPath", tags=["ReadOnly"],
        summary="按 path、season_path 或 show_path 三选一反查最新剧季、核查证据和生效规则",
        response_model=DataEnvelope[list[OpenSeasonDetailOut]],
        responses={**_COMMON_ERROR_RESPONSES, 404: {"model": ErrorEnvelope, "description": "未找到对应路径记录"}},
    )
    async def r04_get_season_by_path(
        request: Request,
        path: str | None = Query(None, min_length=1, max_length=1024, description="兼容原季目录或剧集根目录参数"),
        season_path: str | None = Query(None, min_length=1, max_length=1024),
        show_path: str | None = Query(None, min_length=1, max_length=1024),
        _principal: OpenApiKeyPrincipal = Depends(require_open_scopes("read:all")),
        db: AsyncSession = Depends(_read_db),
    ) -> JSONResponse:
        if sum(bool(p) for p in (path, season_path, show_path)) != 1:
            raise OpenApiError(400, "INVALID_ARGUMENT", "请仅传入 path、season_path、show_path 其中一项")
        target = _required_path(path or season_path or show_path)
        fields = []
        if season_path or path:
            fields.append(SeasonRecord.season_path)
        if show_path or path:
            fields.append(SeasonRecord.show_path)
        stmt = _seasons().where(or_(*(func.mf_read_path(col) == target for col in fields)))
        rows = (await db.scalars(stmt.order_by(None).order_by(SeasonRecord.season_number, SeasonRecord.id))).all()
        if not rows:
            raise OpenApiError(404, "TARGET_NOT_FOUND", "该路径未找到已建档剧季记录")
        # 旧客户端用空对象判断有无冲突、映射，避免给不存在的证据人为补上默认值。
        details = [await _season_to_detail(db, row) for row in rows]
        return _json_envelope([detail.model_dump(exclude_unset=True) for detail in details], request)

    @open_app.get(
        "/works/{tmdb_id}", operation_id="getWorkByTmdbId", tags=["ReadOnly"],
        summary="按作品 TMDB ID 聚合最新各季、源盘与归档目录、多目录组与映射确认规则",
        response_model=DataEnvelope[OpenWorkAggregateOut],
        responses={**_COMMON_ERROR_RESPONSES, 404: {"model": ErrorEnvelope, "description": "作品未入库"}},
    )
    async def r05_get_work_by_tmdb_id(
        request: Request,
        tmdb_id: int = Path(..., ge=1, le=9223372036854775807),
        _principal: OpenApiKeyPrincipal = Depends(require_open_scopes("read:all")),
        db: AsyncSession = Depends(_read_db),
    ) -> JSONResponse:
        stmt = _seasons().where(SeasonRecord.tmdb_id == str(tmdb_id)).order_by(None)
        rows = (await db.scalars(stmt.order_by(SeasonRecord.season_number, SeasonRecord.season_path))).all()
        groups = await _groups(db, tmdb_id=tmdb_id)
        mappings, confs = await _rules(db, tmdb_id)
        if not (rows or groups or mappings or confs):
            raise OpenApiError(404, "TARGET_NOT_FOUND", "未找到该 TMDB ID 的任何剧季或治理记录")
        return _json_envelope(OpenWorkAggregateOut(
            tmdb_id=tmdb_id,
            titles=list(dict.fromkeys(row.show_name for row in rows if row.show_name)),
            seasons=[await _season_to_detail(db, row) for row in rows],
            directory_groups=groups, season_mappings=mappings, manual_confirmations=confs,
        ).model_dump(exclude_unset=True), request)

    @open_app.get(
        "/anomalies", operation_id="listAnomalies", tags=["ReadOnly"],
        summary="按物理目录查询异常剧季、待复核清理、待确认多目录组与留存的空壳盘点记录",
        response_model=DataEnvelope[list[OpenAnomalyItemOut]], responses=_COMMON_ERROR_RESPONSES,
    )
    async def r06_list_anomalies(
        request: Request,
        kind: OpenAnomalyKind | None = Query(None),
        updated_after: str | None = Query(None),
        page: int = Query(1, ge=1),
        page_size: int = Query(50, ge=1, le=200),
        _principal: OpenApiKeyPrincipal = Depends(require_open_scopes("read:all")),
        db: AsyncSession = Depends(_read_db),
    ) -> JSONResponse:
        since = _since(updated_after)
        items = []
        if kind in (None, "season_anomaly", "review_needed"):
            stmt = _seasons()
            if since:
                stmt = stmt.where(SeasonRecord.updated_at >= since)
            pending = set(await db.scalars(select(DirectoryGroup.id).where(DirectoryGroup.status == "pending_confirm")))
            # 必须用核心分流器识别兼有副本、归档阻断等情况，不能仅按数据库 status 推断。
            stream = await db.stream_scalars(stmt.execution_options(yield_per=128))
            async for r in stream:
                try:
                    category, _ = classify_single_record(r, pending)
                except (TypeError, ValueError, AttributeError, KeyError):
                    category = "anomaly"  # 局部旧证据不完整，交给人工复核
                item_kind = {"anomaly": "season_anomaly", "review": "review_needed"}.get(category)
                if item_kind is None or (kind and kind != item_kind):
                    continue
                items.append(OpenAnomalyItemOut(
                    kind=item_kind, record_id=r.id, target_path=_normalize(r.season_path),
                    show_name=r.show_name, tmdb_id=r.tmdb_id, season_number=r.season_number,
                    status=r.status, detail=r.status_detail or "", updated_at=_fmt_iso(r.updated_at),
                ))
        if kind in (None, "directory_group"):
            for g in await _groups(db, status="pending_confirm", since=since):
                first = g.paths[0] if g.paths else ""
                items.append(OpenAnomalyItemOut(
                    kind="directory_group", record_id=g.id,
                    target_path=g.suggested_target_path or (first if isinstance(first, str) else first.norm_path),
                    show_name=g.title, tmdb_id=g.tmdb_id, status=g.status,
                    detail=f"同 TMDB ID 多目录待确认 ({g.group_kind})", updated_at=g.updated_at,
                ))
        if kind in (None, "empty_shell"):
            ledger = SourceDirectoryLedger
            stmt = select(ledger).where(
                _within(ledger.dir_path, *_READ_ROOTS.get()),
                ledger.ledger_status.in_(["empty_dir", "attachment_shell", "season_attachment_only", "read_failed"]),
            )
            if since:
                stmt = stmt.where(ledger.updated_at >= since)
            for row in await db.scalars(stmt):
                items.append(OpenAnomalyItemOut(
                    kind="empty_shell", record_id=row.id, target_path=row.dir_path, show_name=row.dir_name,
                    tmdb_id=row.tmdb_id, status=row.ledger_status, detail=f"实盘账本状态: {row.ledger_status}",
                    updated_at=_fmt_iso(row.updated_at),
                ))
        items.sort(key=lambda x: (x.updated_at or "", x.kind, x.record_id), reverse=True)
        start = (page - 1) * page_size
        return _json_envelope(items[start:start + page_size], request, pagination=_page(page, page_size, len(items)))

    @open_app.get(
        "/directory-ledger", operation_id="listDirectoryLedger", tags=["ReadOnly"],
        summary="历史实盘目录和清理审计合并排序、统一分页，total 统计两类记录总数",
        response_model=DataEnvelope[OpenDirectoryLedgerOut], responses=_COMMON_ERROR_RESPONSES,
    )
    async def r07_list_directory_ledger(
        request: Request,
        scope_root: str | None = Query(None, min_length=1, max_length=1024),
        ledger_status: str | None = Query(None, max_length=64),
        updated_after: str | None = Query(None),
        page: int = Query(1, ge=1),
        page_size: int = Query(50, ge=1, le=200),
        _principal: OpenApiKeyPrincipal = Depends(require_open_scopes("read:all")),
        db: AsyncSession = Depends(_read_db),
    ) -> JSONResponse:
        ledger, audit = SourceDirectoryLedger, DirectoryCleanupAudit
        roots = (_required_path(scope_root),) if scope_root else _READ_ROOTS.get()
        ledgers = select(literal("ledger").label("kind"), ledger.id, ledger.updated_at).where(
            _within(ledger.dir_path, *roots)
        )
        audits = select(literal("audit").label("kind"), audit.id, audit.updated_at).where(
            _within(audit.source_show_path, *roots)
        )
        if ledger_status:
            matches = ledger.ledger_status == ledger_status.strip()
            ledgers = ledgers.where(matches)
            audits = audits.where(audit.source_show_path.in_(select(ledger.dir_path).where(matches)))
        if since := _since(updated_after):
            ledgers = ledgers.where(ledger.updated_at >= since)
            audits = audits.where(audit.updated_at >= since)
        # 对两类记录统一分页，避免审计一直反复返回第一页，或纯审计结果 total 为零。
        entries = union_all(ledgers, audits).subquery()
        total = await db.scalar(select(func.count()).select_from(entries))
        stmt = select(entries).order_by(entries.c.updated_at.desc(), entries.c.kind, entries.c.id)
        indexes = (await db.execute(stmt.offset(min((page - 1) * page_size, total)).limit(page_size))).all()
        out = OpenDirectoryLedgerOut()
        ledger_ids = [r.id for r in indexes if r.kind == "ledger"]
        audit_ids = [r.id for r in indexes if r.kind == "audit"]
        if ledger_ids:
            stmt = select(ledger).where(ledger.id.in_(ledger_ids)).order_by(ledger.updated_at.desc(), ledger.id)
            for row in await db.scalars(stmt):
                out.ledgers.append(OpenDirectoryLedgerItemOut(
                    id=row.id, dir_path=row.dir_path, dir_name=row.dir_name,
                    scope_root=_safe_path(row.scope_root), tmdb_id=row.tmdb_id or "",
                    ledger_status=row.ledger_status, video_count=row.video_file_count,
                    season_dir_count=row.physical_season_count,
                    attachment_count=max(0, row.total_file_count - row.video_file_count),
                    matched_archive_path=_safe_path(row.archive_show_path), updated_at=_fmt_iso(row.updated_at),
                ))
        if audit_ids:
            stmt = select(audit).where(audit.id.in_(audit_ids)).order_by(audit.updated_at.desc(), audit.id)
            for row in await db.scalars(stmt):
                deleted = _json(row.detail_json, {}).get("deleted_files")
                count = len(deleted) if isinstance(deleted, list) else deleted if isinstance(deleted, int) else 0
                out.audits.append(OpenCleanupAuditItemOut(
                    id=row.id, dir_path=row.source_show_path, action=row.action, outcome=row.root_state,
                    summary=f"{row.season_state} / {row.root_state}", deleted_files_count=max(0, count),
                    updated_at=_fmt_iso(row.updated_at),
                ))
        return _json_envelope(out, request, pagination=_page(page, page_size, total))

    @open_app.get(
        "/directory-groups", operation_id="listDirectoryGroups", tags=["ReadOnly"],
        summary="查询同一 TMDB ID 多目录组清单与确认状态",
        response_model=DataEnvelope[list[OpenDirectoryGroupItemOut]], responses=_COMMON_ERROR_RESPONSES,
    )
    async def r08_list_directory_groups(
        request: Request,
        status: str | None = Query(None, max_length=64),
        tmdb_id: int | None = Query(None, ge=1),
        _principal: OpenApiKeyPrincipal = Depends(require_open_scopes("read:all")),
        db: AsyncSession = Depends(_read_db),
    ) -> JSONResponse:
        groups = await _groups(db, tmdb_id=tmdb_id, status=status)
        return _json_envelope([group.model_dump(exclude_unset=True) for group in groups], request)

    @open_app.get(
        "/governance-rules", operation_id="getGovernanceRules", tags=["ReadOnly"],
        summary="查询跨条目季映射、人工确认、当前实例补缺站点规则与整理复用规则",
        response_model=DataEnvelope[OpenGovernanceRulesOut], responses=_COMMON_ERROR_RESPONSES,
    )
    async def r09_get_governance_rules(
        request: Request,
        _principal: OpenApiKeyPrincipal = Depends(require_open_scopes("read:all")),
        db: AsyncSession = Depends(_read_db),
    ) -> JSONResponse:
        mappings, confs = await _rules(db)
        sites = await get_gap_fill_site_rules(db)
        site_rules = []
        if not sites["instance_collision"]:
            for key in ("anime", "non_anime"):
                rule = sites[key]
                if rule["persisted"]:
                    ids = rule.get("selected_site_ids")
                    site_rules.append(OpenSiteRuleOut(
                        category=key, status=rule["status"], version=rule["version"],
                        selected_site_ids=_numbers(ids) if isinstance(ids, list) else [],
                    ))
        repair = TransferRepairRule
        stmt = select(repair).where(repair.is_active.is_(True)).order_by(repair.id)
        return _json_envelope(OpenGovernanceRulesOut(
            season_mappings=mappings, manual_confirmations=confs, gap_fill_site_rules=site_rules,
            transfer_repair_rules=[OpenRepairRuleOut.model_validate(r, from_attributes=True)
                                   for r in await db.scalars(stmt)],
        ).model_dump(exclude_unset=True), request)
