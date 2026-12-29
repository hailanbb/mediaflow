"""MoviePilot 代理端点 — 透传前端请求到 MoviePilot API。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.moviepilot import MoviePilotClient, has_recognized_media_info
from app.config import get_settings
from app.core.subscription_cleaner import diagnose_subscription, evaluate_subscriptions
from datetime import datetime, timezone
import json
import logging
import re
from typing import Any, Literal

from app.database import get_db
from app.schemas.common import StatusResponse

log = logging.getLogger("mediaflow.api.moviepilot")

router = APIRouter()


class SubscriptionPlanRequest(BaseModel):
    cleanup: bool = False
    season_record_id: str | None = None
    skip_live_resource_check: bool = False
    auto_degrade_no_source: bool = False


@router.post("/subscriptions/{sub_id}/resource-check")
async def check_subscription_resources(sub_id: int):
    from app.services.subscription_service import subscription, resource_check
    _check_mp_configured()
    mp = MoviePilotClient()
    try:
        sub = await subscription(mp, sub_id)
        if not sub:
            raise HTTPException(404, "订阅不存在")
        return await resource_check(mp, sub)
    finally:
        await mp.close()


@router.get("/subscriptions/{sub_id}/sources")
async def subscription_sources(sub_id: int, db: AsyncSession = Depends(get_db)):
    from app.services.subscription_service import discover_source_season_entries, subscription
    from app.clients.clouddrive2 import CloudDrive2Client
    _check_mp_configured()
    mp, disk = MoviePilotClient(), CloudDrive2Client()
    try:
        sub = await subscription(mp, sub_id)
        if not sub:
            raise HTTPException(404, "订阅不存在")
        return await discover_source_season_entries(db, disk, sub)
    finally:
        await mp.close()
        await disk.close()


@router.post("/subscriptions/{sub_id}/operation-preview")
async def preview_subscription_operation(sub_id: int, body: SubscriptionPlanRequest, db: AsyncSession = Depends(get_db)):
    if body.cleanup:
        raise HTTPException(409, "视频保护已启用，请仅取消订阅并保留文件")
    from app.services.subscription_service import preview
    from app.clients.clouddrive2 import CloudDrive2Client
    _check_mp_configured()
    mp, disk = MoviePilotClient(), CloudDrive2Client()
    try:
        return await preview(
            db,
            mp,
            disk,
            sub_id,
            body.cleanup,
            body.season_record_id,
            skip_live_resource_check=bool(body.skip_live_resource_check),
            auto_degrade_no_source=bool(body.auto_degrade_no_source),
        )
    finally:
        await mp.close()
        await disk.close()


@router.get("/subscription-operations")
async def list_subscription_operations(db: AsyncSession = Depends(get_db)):
    from sqlalchemy import select
    from app.models.operation import OperationLog
    logs = await db.scalars(select(OperationLog).where(OperationLog.action == "subscription_cleanup",
        OperationLog.status != "completed").order_by(OperationLog.created_at.desc()).limit(100))
    return [{"operation_id": op.id, "status": op.status, **json.loads(op.detail_json)} for op in logs]


@router.get("/subscription-operations/{operation_id}/progress")
async def get_subscription_operation_progress(operation_id: str, db: AsyncSession = Depends(get_db)):
    from app.models.operation import OperationLog
    from app.services.subscription_service import get_single_operation_progress

    live = get_single_operation_progress(operation_id)
    if live is not None:
        return live
    op = await db.get(OperationLog, operation_id)
    if not op or op.action != "subscription_cleanup":
        raise HTTPException(404, "操作不存在")
    detail = json.loads(op.detail_json or "{}")
    files = detail.get("files") or []
    deleted = detail.get("deleted") or []
    return {
        "operation_id": operation_id,
        "status": "completed" if op.status == "completed" else ("running" if op.status == "executing" else op.status),
        "stage": op.status,
        "progress_pct": 100 if op.status == "completed" else int(100 * len(deleted) / max(1, len(files))),
        "deleted_files": len(deleted),
        "total_files": len(files),
        "message": "操作已完成" if op.status == "completed" else "正在处理中...",
    }


@router.post("/subscription-operations/{operation_id}/execute")
async def execute_subscription_operation(operation_id: str, db: AsyncSession = Depends(get_db)):
    from app.services.subscription_service import execute
    from app.clients.clouddrive2 import CloudDrive2Client
    _check_mp_configured()
    mp, disk = MoviePilotClient(), CloudDrive2Client()
    try:
        return await execute(db, mp, disk, operation_id)
    finally:
        await mp.close()
        await disk.close()


def _check_mp_configured() -> None:
    settings = get_settings()
    if not settings.mp_url or not settings.mp_token:
        raise HTTPException(status_code=503, detail="MoviePilot 未配置")


# ---------- 订阅管理 ----------

class BatchDeleteSubscriptionsRequest(BaseModel):
    sub_ids: list[int]
    titles: list[str] | None = None
    force: bool = False  # 是否强制跳过保护检查（用于用户明确确认的人工清理）
    cleanup_source: bool = False  # 仅限电视剧：退订后联动彻底删除受控源季目录及空剧集目录并刷新 CD2


async def _set_subscription_state(mp, sid: int, state: str) -> None:
    """明确成功才更新本地。响应丢失时只读回一次，绝不重复写。"""
    try:
        result = await mp.update_subscription_status(sid, state)
    except Exception:
        result = None
    if isinstance(result, dict):
        if result.get("success") is True:
            return
        if result.get("success") is False:
            raise ValueError(result.get("message") or "MoviePilot 拒绝变更")
    entries = await mp.list_subscriptions()
    if not any(str(x.get("id") or x.get("sub_id")) == str(sid) and x.get("state") == state for x in entries):
        raise ValueError("MoviePilot 未确认变更，请刷新订阅后核对")


class SubscriptionStatusUpdateRequest(BaseModel):
    state: str  # "S" (暂停) | "R" (追更) | "P" (待定)


class BatchUpdateStatusRequest(BaseModel):
    sub_ids: list[int]
    state: str  # "S" | "R" | "P"


class SubscriptionCleanPreviewRequest(BaseModel):
    media_type: str = "all"  # "all" | "tv" | "movie"
    mode: str = "safe"       # tv: "safe" | "never_downloaded" | "partial_stalled" | "short_tv" | "low_quality" | "stalled" | "deep"
                             # movie: "safe" | "old_zombie" | "low_quality" | "douban" | "deep"


class SubscriptionCd2SyncRequest(BaseModel):
    scope: str = "all"  # "all" | "tv" | "movie"


class UnifiedSubscriptionQueryRequest(BaseModel):
    media_type: str = "all"  # "all" | "tv" | "movie"
    search_resources: bool = True
    reuse_resource_cache: bool = True


class BatchResourceAuditRequest(BaseModel):
    media_type: str = "tv"           # "tv" | "movie"
    bucket: str = "partial_stalled"  # tv: "partial_stalled" | "never_downloaded" | "all_stalled" | "active_partial" | "active_all" ; movie: "old_zombie" | "never_downloaded"
    sub_ids: list[int] | None = None
    limit: int = 40


class BatchSubscriptionGapFillRequest(BaseModel):
    audit_id: str | None = "unified"
    sub_ids: list[int]


@router.get("/subscriptions")
async def list_subscriptions(
    media_type: str | None = None,
    cached_only: bool = False,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """获取订阅治理数据（支持 cached_only=True 秒读上次统一查询快照，绝不自动触发耗时远程请求）。"""
    from app.services.subscription_governance_service import (
        assemble_subscriptions_payload,
        get_cached_or_empty_subscriptions_payload,
    )
    if cached_only:
        return await get_cached_or_empty_subscriptions_payload(db, media_type=media_type)

    _check_mp_configured()
    mp = MoviePilotClient()
    try:
        raw_subs = await mp.list_subscriptions()
        payload = await assemble_subscriptions_payload(db, raw_subs, save_as_snapshot=True)
        if media_type:
            payload = dict(payload)
            payload["subscriptions"] = [
                x for x in payload["subscriptions"] if x.get("media_type") == media_type
            ]
        return payload
    finally:
        await mp.close()


@router.post("/subscriptions/unified-query")
async def trigger_unified_subscriptions_query(
    body: UnifiedSubscriptionQueryRequest | None = None,
) -> dict:
    """启动统一三阶段订阅数据采集流水线（MoviePilot 订阅 + CD2 实盘库存 + 断更/老片站点补缺资源）。"""
    _check_mp_configured()
    from app.database import async_session
    from app.services.subscription_governance_service import start_unified_subscription_query
    search_res = True if body is None else bool(body.search_resources)
    reuse_cache = True if body is None else bool(body.reuse_resource_cache)
    req_media_type = body.media_type.strip().lower() if body else "all"
    if req_media_type not in ("all", "tv", "movie"):
        raise HTTPException(status_code=422, detail="查询范围必须为 tv、movie 或 all")
    return start_unified_subscription_query(
        async_session,
        media_type=req_media_type,
        search_resources=search_res,
        reuse_resource_cache=reuse_cache,
    )


@router.get("/subscriptions/unified-query/status")
async def get_unified_subscriptions_query_status(
    db: AsyncSession = Depends(get_db),
) -> dict:
    """查询统一三阶段订阅数据采集进度与快照版本号。"""
    from app.services.subscription_governance_service import (
        get_unified_query_status,
        load_unified_snapshot,
    )
    await load_unified_snapshot(db)
    return get_unified_query_status()


@router.post("/subscriptions/unified-query/abort")
async def abort_unified_subscriptions_query() -> dict:
    """停止进行中的统一查询（保留已采集的 MoviePilot、CD2 与站点资源数据）。"""
    from app.services.subscription_governance_service import abort_unified_subscription_query
    return abort_unified_subscription_query()


@router.get("/subscriptions/batch-action/status")
async def get_subscription_batch_action_status() -> dict:
    """查询当前批量操作（批量取消订阅 / 批量补缺下载 / 批量变更状态）的实时进度。"""
    from app.services.subscription_governance_service import get_batch_action_status
    return get_batch_action_status()


@router.post("/subscriptions/sync-cd2")
async def sync_subscriptions_cd2(body: SubscriptionCd2SyncRequest | None = None) -> dict:
    """触发后台异步 CD2 全盘实盘库存同步（电影入库判定与剧集实存集数均以 CD2 为准）。"""
    _check_mp_configured()
    from app.database import async_session
    from app.services.subscription_cd2_index import trigger_cd2_sync_background
    scope = (body.scope if body else "all") or "all"
    return trigger_cd2_sync_background(async_session, scope=scope)


@router.get("/subscriptions/sync-cd2/status")
async def get_subscriptions_cd2_sync_status(db: AsyncSession = Depends(get_db)) -> dict:
    """查询 CD2 实盘库存同步任务进度与当前持久化快照概要。"""
    from app.services.subscription_cd2_index import get_cd2_sync_status, load_cd2_snapshot
    await load_cd2_snapshot(db)
    return get_cd2_sync_status()


@router.post("/subscriptions/batch-resource-audit")
async def start_subscription_batch_audit(
    body: BatchResourceAuditRequest,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """启动异步批量资源梳理（复用补缺选种引擎，筛查断更停滞剧集或往年老片死种的可用资源）。"""
    _check_mp_configured()
    from app.database import async_session
    from app.services.subscription_governance_service import start_batch_resource_audit
    return await start_batch_resource_audit(
        db,
        async_session,
        media_type=body.media_type,
        bucket=body.bucket,
        sub_ids=body.sub_ids,
        limit=body.limit,
    )


@router.get("/subscriptions/batch-resource-audit/{audit_id}")
async def poll_subscription_batch_audit(audit_id: str) -> dict:
    """轮询批量资源梳理进度与分组结果（可补缺 vs 无源待退订）。"""
    from app.services.subscription_governance_service import get_batch_audit_status
    res = get_batch_audit_status(audit_id)
    if res is None:
        raise HTTPException(404, "未找到对应的梳理会话")
    return res


@router.post("/subscriptions/batch-resource-audit/{audit_id}/abort")
async def abort_subscription_batch_audit_endpoint(audit_id: str) -> dict:
    """优雅中止进行中的批量资源梳理任务，已扫出结果完整保留。"""
    from app.services.subscription_governance_service import abort_batch_resource_audit
    return abort_batch_resource_audit(audit_id)


@router.post("/subscriptions/{sub_id}/gap-fill-audit")
async def audit_single_subscription_gap_fill_endpoint(
    sub_id: int,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """对单条订阅（含活跃连载已播缺集、断更或尚未入库）实时执行一次补缺站点选种筛查并更新缓存。"""
    _check_mp_configured()
    from app.services.subscription_governance_service import audit_single_subscription_live
    res = await audit_single_subscription_live(db, sub_id)
    if not res.get("ok") and "已不存在" in str(res.get("message") or ""):
        raise HTTPException(404, res.get("message") or "订阅不存在")
    return res


@router.post("/subscriptions/reconcile-download-queue")
async def reconcile_subscription_download_queue(
    db: AsyncSession = Depends(get_db),
) -> dict:
    """将本地补缺资源缓存与 MoviePilot 当前活跃下载队列实时对账校准。"""
    _check_mp_configured()
    from app.services.subscription_governance_service import sync_resource_cache_with_mp_queue
    return await sync_resource_cache_with_mp_queue(db)


@router.post("/subscriptions/batch-gap-fill-push")
async def push_subscription_batch_gap_fill(
    body: BatchSubscriptionGapFillRequest,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """对批量梳理筛出的合格作品，一键批量推送补缺下载至 MoviePilot。"""
    _check_mp_configured()
    from app.services.subscription_governance_service import execute_batch_subscription_gap_fill
    return await execute_batch_subscription_gap_fill(
        db,
        audit_id=body.audit_id,
        sub_ids=body.sub_ids,
    )


@router.post("/subscriptions/{sub_id}/status", response_model=StatusResponse)
@router.put("/subscriptions/{sub_id}/status", response_model=StatusResponse)
async def update_single_subscription_status(
    sub_id: int,
    body: SubscriptionStatusUpdateRequest,
    db: AsyncSession = Depends(get_db),
) -> StatusResponse:
    """变更单个订阅状态（如置为 S 暂停观察，或置为 R 恢复追更）。"""
    _check_mp_configured()
    mp = MoviePilotClient()
    from app.models.operation import OperationLog
    try:
        await _set_subscription_state(mp, sub_id, body.state)
        state_name = "暂停观察 (S)" if body.state == "S" else ("活跃追更 (R)" if body.state == "R" else f"待定 ({body.state})")
        op_log = OperationLog(
            action="update_subscription_status",
            status="completed",
            detail_json=json.dumps({"sub_id": sub_id, "state": body.state, "state_name": state_name}, ensure_ascii=False),
        )
        db.add(op_log)
        await db.commit()
        from app.services.subscription_governance_service import mutate_unified_snapshot_on_state_change
        await mutate_unified_snapshot_on_state_change(db, [sub_id], body.state)
        return StatusResponse(ok=True, message=f"已成功将订阅 #{sub_id} 变更为 {state_name}")
    except Exception as exc:
        return StatusResponse(ok=False, message=f"变更订阅状态失败: {exc}")
    finally:
        await mp.close()


@router.post("/subscriptions/batch-status", response_model=StatusResponse)
async def batch_update_subscription_status(
    body: BatchUpdateStatusRequest,
    db: AsyncSession = Depends(get_db),
) -> StatusResponse:
    """批量变更订阅状态（如将无源候选批量置为 S 暂停观察）。"""
    if not body.sub_ids:
        return StatusResponse(ok=False, message="未选择任何订阅")

    _check_mp_configured()
    mp = MoviePilotClient()
    from app.models.operation import OperationLog
    from app.services.subscription_governance_service import (
        mutate_unified_snapshot_on_state_change,
        update_batch_action_progress,
    )
    success_count = 0
    fail_count = 0
    errors: list[str] = []
    succeeded = []
    total_count = len(body.sub_ids)
    state_name = "暂停观察 (S)" if body.state == "S" else ("活跃追更 (R)" if body.state == "R" else f"待定 ({body.state})")

    update_batch_action_progress(
        action_type="status_update",
        action_label=f"批量设为{state_name}",
        status="running",
        total=total_count,
        processed=0,
        success_count=0,
        fail_count=0,
        progress_pct=0,
        current_title="",
        message=f"正在批量更新 {total_count} 项订阅状态为 {state_name}...",
    )

    try:
        for idx, sid in enumerate(body.sub_ids):
            update_batch_action_progress(
                processed=idx,
                current_title=f"订阅 #{sid}",
                progress_pct=int(100 * idx / max(1, total_count)),
                message=f"正在变更第 {idx + 1}/{total_count} 项（已完成 {idx} 项）：订阅 #{sid}...",
            )
            try:
                await _set_subscription_state(mp, sid, body.state)
                succeeded.append(sid)
                success_count += 1
            except Exception as e:
                fail_count += 1
                errors.append(f"订阅 #{sid}: {e}")
            update_batch_action_progress(
                processed=idx + 1,
                success_count=success_count,
                fail_count=fail_count,
                progress_pct=min(99, int(100 * (idx + 1) / max(1, total_count))),
                message=f"已完成变更 {idx + 1}/{total_count} 项 · 成功 {success_count} / 失败 {fail_count}",
            )

        if success_count > 0:
            op_log = OperationLog(
                action="batch_update_subscription_status",
                status="partial" if fail_count else "completed",
                detail_json=json.dumps({"sub_ids": succeeded, "failed_count": fail_count, "state": body.state, "success_count": success_count}, ensure_ascii=False),
            )
            db.add(op_log)
            await db.commit()
            await mutate_unified_snapshot_on_state_change(db, succeeded, body.state)

        msg = f"批量变更状态完成：成功 {success_count} 项设置为 {state_name}"
        if fail_count > 0:
            msg += f"，失败 {fail_count} 项"
        update_batch_action_progress(
            status="completed",
            processed=total_count,
            success_count=success_count,
            fail_count=fail_count,
            progress_pct=100,
            message=msg,
        )
        return StatusResponse(ok=fail_count == 0, message=msg + ("。失败项 " + "、".join(errors[:5]) if errors else ""))
    finally:
        await mp.close()


@router.get("/subscriptions/{sub_id}/mediaserver-check")
async def check_subscription_mediaserver(
    sub_id: int,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """实时核查单个订阅的入库实情（优先以 CD2 实盘为准，无 CD2 配置时降级至媒体服务器）。"""
    _check_mp_configured()
    from app.services.subscription_cd2_index import check_single_subscription_cd2
    from app.services.subscription_service import subscription, is_movie_sub
    settings = get_settings()
    mp = MoviePilotClient()
    try:
        sub = await subscription(mp, sub_id)
        if not sub:
            raise HTTPException(404, "订阅不存在")

        # 优先执行 CD2 实盘核验（2.4 & 3.1：以 CD2 为准）
        if settings.cd2_url and (settings.source_root or settings.archive_root):
            cd2_res = await check_single_subscription_cd2(db, sub)
            if cd2_res.get("checked"):
                return cd2_res

        # 兜底：无 CD2 配置时查询 MoviePilot 媒体服务器索引
        tid = int(sub.get("tmdbid") or sub.get("tmdb_id") or 0)
        title = str(sub.get("name") or sub.get("title") or "")
        year = str(sub.get("year") or "")
        is_movie = is_movie_sub(sub)

        if not tid:
            return {"ok": False, "in_library": False, "message": "订阅无有效 TMDB ID，无法查库"}

        if is_movie:
            chk = await mp.check_mediaserver_movie_exists(tid, title=title, year=year)
            return {
                "ok": chk.get("checked", False),
                "source": "mediaserver",
                "media_type": "movie",
                "in_library": chk.get("exists", False),
                "details": chk,
                "message": "媒体服务器中已存在该电影完整条目" if chk.get("exists") else "媒体服务器中未见该电影",
            }
        else:
            chk = await mp.check_mediaserver_exists_remote(tid, title=title, year=year, media_type="电视剧")
            eps_map = chk.get("season_episodes", {})
            season = int(sub.get("season") or 1)
            season_eps = eps_map.get(season, [])
            return {
                "ok": chk.get("checked", False),
                "source": "mediaserver",
                "media_type": "tv",
                "season": season,
                "in_library_episodes": season_eps,
                "count": len(season_eps),
                "message": f"S{str(season).zfill(2)} 已入库 {len(season_eps)} 集" if season_eps else "媒体服务器中未见该季入库集数",
            }
    finally:
        await mp.close()


@router.post("/subscriptions/clean-preview")
async def preview_subscription_cleanup(
    body: SubscriptionCleanPreviewRequest,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """生成订阅清理审计预案，按媒体类型（电视剧 vs 电影）与精细化策略模式筛选（叠加 CD2 实盘真相）。"""
    _check_mp_configured()
    from app.services.subscription_cd2_index import enrich_subscriptions_with_cd2_and_cache
    mp = MoviePilotClient()
    try:
        raw_subs = await mp.list_subscriptions()
        subs, cd2_meta = await enrich_subscriptions_with_cd2_and_cache(db, raw_subs)
        eval_result = evaluate_subscriptions(subs)

        matched = []
        mode_desc = ""

        for diag in eval_result["items"]:
            # 1. 媒体类型过滤
            if body.media_type != "all" and diag.media_type != body.media_type:
                continue

            # 2. 差异化策略规则匹配
            if body.media_type == "movie":
                if body.mode == "safe":
                    mode_desc = "电影安全清理 (CD2 核实已入库完成)"
                    if diag.clean_rule == "completed":
                        matched.append(diag)
                elif body.mode == "old_zombie":
                    mode_desc = "往年老片无源死种清理 (建议先筛查可用资源)"
                    if diag.clean_rule in ("zombie", "douban_stale"):
                        matched.append(diag)
                elif body.mode == "low_quality":
                    mode_desc = "异常特征电影清理 (无封面/繁体/小语种/无中文名)"
                    if (diag.clean_rule == "low_quality" or (diag.is_low_quality and diag.clean_rule != "completed")) and not diag.is_protected:
                        matched.append(diag)
                elif body.mode == "douban":
                    mode_desc = "榜单同步长期无源清理"
                    if diag.is_douban_sync and diag.clean_rule in ("douban_stale", "zombie", "completed"):
                        matched.append(diag)
                else:  # deep
                    mode_desc = "电影深度清理 (已入库 + 异常特征 + 往年死种，锁定待映与收藏)"
                    if diag.clean_rule in ("completed", "zombie", "douban_stale", "low_quality") and not diag.is_protected:
                        matched.append(diag)

            elif body.media_type == "tv":
                if body.mode == "safe":
                    mode_desc = "电视剧安全清理 (CD2 全季已齐完结)"
                    if diag.clean_rule == "completed":
                        matched.append(diag)
                elif body.mode == "never_downloaded":
                    mode_desc = "零进度死种清理 (自订阅起实存 0 集)"
                    if diag.clean_rule == "zombie":
                        matched.append(diag)
                elif body.mode == "partial_stalled":
                    mode_desc = "部分已下·断更停滞 (强烈建议先用补缺模块批量梳理)"
                    if diag.clean_rule == "stalled":
                        matched.append(diag)
                elif body.mode == "short_tv":
                    mode_desc = "微短剧/短剧停滞清理"
                    if diag.clean_rule == "short_tv_stalled":
                        matched.append(diag)
                elif body.mode == "low_quality":
                    mode_desc = "异常特征剧集清理 (无封面/繁体/小语种/无中文名)"
                    if (diag.clean_rule == "low_quality" or (diag.is_low_quality and diag.clean_rule != "completed")) and not diag.is_protected:
                        matched.append(diag)
                elif body.mode == "stalled":
                    mode_desc = "剧集断更与零进度死种清理"
                    if diag.clean_rule in ("stalled", "zombie"):
                        matched.append(diag)
                else:  # deep
                    mode_desc = "电视剧深度清理 (全季完结 + 异常特征 + 零进度死种 + 短剧停滞)"
                    if diag.clean_confidence in ("high", "medium") and not diag.is_protected:
                        matched.append(diag)

            else:  # all 全量模式
                if body.mode == "safe":
                    mode_desc = "全局安全清理 (仅全季完结与已入库电影)"
                    if diag.clean_confidence == "high":
                        matched.append(diag)
                else:
                    mode_desc = "全局深度清理 (含停滞、异常特征与往年死种，保护新片与连载)"
                    if diag.clean_confidence in ("high", "medium") and not diag.is_protected:
                        matched.append(diag)

        # 构建原始订阅字典映射以补全海报与 TMDB ID
        sub_map = {}
        for s in subs:
            sid = s.get("id") or s.get("sub_id")
            if sid is not None:
                try:
                    sub_map[int(sid)] = s
                except (ValueError, TypeError):
                    pass

        clean_items = [
            {
                "id": m.sub_id,
                "sub_id": m.sub_id,
                "name": m.name,
                "year": m.year,
                "media_type": m.media_type,
                "season": m.season,
                "state": m.state,
                "tmdb_id": sub_map.get(m.sub_id, {}).get("tmdbid") or sub_map.get(m.sub_id, {}).get("tmdb_id"),
                "poster": sub_map.get(m.sub_id, {}).get("backdrop") or sub_map.get(m.sub_id, {}).get("poster") or "",
                "clean_confidence": m.clean_confidence,
                "clean_rule": m.clean_rule,
                "clean_rule_name": m.clean_rule_name,
                "clean_reason": m.clean_reason,
                "is_short_tv": m.is_short_tv,
                "short_drama_reason": m.short_drama_reason,
                "username": m.username,
                "release_stage": m.release_stage,
                "in_library_status": m.in_library_status,
                "total_episodes": m.total_episodes,
                "completed_episodes": m.completed_episodes,
                "lack_episodes": m.lack_episodes,
                "stalled_kind": m.stalled_kind,
                "can_gap_fill": m.can_gap_fill,
                "is_low_quality": m.is_low_quality,
                "low_quality_flags": m.low_quality_flags,
                "low_quality_reasons": m.low_quality_reasons,
                "data_source": m.data_source,
                "cd2_verified": m.cd2_verified,
                "cd2_source_episodes": m.cd2_source_episodes,
                "cd2_archive_episodes": m.cd2_archive_episodes,
                "cd2_paths": m.cd2_paths,
                "mp_completed_episodes": m.mp_completed_episodes,
                "progress": f"{m.completed_episodes}/{m.total_episodes or '?'}" if m.media_type == "tv" else (m.year or "电影"),
            }
            for m in matched
        ]

        return {
            "media_type": body.media_type,
            "mode": body.mode,
            "mode_name": mode_desc,
            "matched_count": len(matched),
            "total_evaluated": len(eval_result["items"]),
            "cd2_meta": cd2_meta,
            "to_clean": clean_items,
            "subscriptions": clean_items,  # 兼容字段
            "to_delete": clean_items,      # 兼容字段
            "to_keep": [],                 # 兼容字段
        }
    finally:
        await mp.close()


@router.post("/subscriptions/batch-delete", response_model=StatusResponse)
async def batch_delete_subscriptions(
    body: BatchDeleteSubscriptionsRequest,
    db: AsyncSession = Depends(get_db),
) -> StatusResponse:
    """只允许经验证的保留文件退订。"""
    if body.cleanup_source:
        return StatusResponse(ok=False, message="视频保护已拦截旧批量删源计划，请仅退订")
    if not body.sub_ids:
        return StatusResponse(ok=False, message="未选择任何订阅")

    _check_mp_configured()
    import asyncio
    from app.clients.clouddrive2 import CloudDrive2Client
    from app.models.operation import OperationLog
    from app.services.subscription_cd2_index import load_cd2_snapshot, save_cd2_snapshot
    from app.services.subscription_governance_service import (
        mutate_unified_snapshot_on_delete,
        update_batch_action_progress,
    )
    from app.services.subscription_service import (
        check_queues,
        cleanup_subscription_source_season,
        is_movie_sub,
        subscription,
    )
    mp = MoviePilotClient()
    cleanup_source = bool(getattr(body, "cleanup_source", False))
    disk = CloudDrive2Client() if cleanup_source else None
    success_count = 0
    already_gone_count = 0
    fail_count = 0
    cleaned_seasons = 0
    cleaned_show_dirs = 0
    deleted_files_total = 0
    no_source_count = 0
    source_skipped_count = 0
    deleted_ids: list[int] = []
    unflushed_evict_ids: list[int] = []
    unflushed_op_logs: list[OperationLog] = []
    errors: list[str] = []
    source_skipped_notes: list[str] = []
    total_count = len(body.sub_ids)
    action_label = "批量取消订阅+删源" if cleanup_source else "批量取消订阅"

    update_batch_action_progress(
        action_type="unsubscribe_cleanup" if cleanup_source else "unsubscribe",
        action_label=action_label,
        status="running",
        total=total_count,
        processed=0,
        success_count=0,
        fail_count=0,
        progress_pct=0,
        current_title="",
        message=f"正在准备{action_label}（共 {total_count} 项），正在同步校验订阅状态...",
    )

    try:
        # 一次性预拉取订阅映射、活跃/整理队列及 CD2 快照，消除循环内 2N 次远程请求与 N 次快照反序列化
        sub_name_map: dict[int, str] = {}
        sub_obj_map: dict[int, dict] = {}
        mp_list_loaded = False
        shared_cd2_snap: dict | None = None
        cd2_snap_dirty = False
        try:
            current_subs = await mp.list_subscriptions()
            mp_list_loaded = True
            for cs in current_subs:
                cs_id = cs.get("id") or cs.get("sub_id")
                if cs_id is not None:
                    cid = int(cs_id)
                    sub_obj_map[cid] = cs
                    sub_name_map[cid] = cs.get("name") or cs.get("title") or ""
        except Exception as map_err:
            log.warning("获取订阅列表映射失败: %s", map_err)

        if cleanup_source:
            try:
                loaded_snap = await load_cd2_snapshot(db)
                if isinstance(loaded_snap, dict):
                    shared_cd2_snap = loaded_snap
            except Exception:
                shared_cd2_snap = None

        async def _flush_batch_checkpoint() -> None:
            nonlocal cd2_snap_dirty
            if not unflushed_op_logs and not unflushed_evict_ids and not cd2_snap_dirty:
                return
            if unflushed_op_logs:
                for entry in unflushed_op_logs:
                    db.add(entry)
                await db.commit()
                unflushed_op_logs.clear()
            if cd2_snap_dirty and isinstance(shared_cd2_snap, dict):
                await save_cd2_snapshot(db, shared_cd2_snap, strict=True)
                cd2_snap_dirty = False
            if unflushed_evict_ids:
                evict_chunk = list(unflushed_evict_ids)
                await mutate_unified_snapshot_on_delete(db, evict_chunk)
                del unflushed_evict_ids[:len(evict_chunk)]

        for idx, sid in enumerate(body.sub_ids):
            title = (
                sub_name_map.get(sid)
                or (body.titles[idx] if body.titles and idx < len(body.titles) else f"订阅#{sid}")
            )
            base_pct = int(100 * idx / max(1, total_count))
            span_pct = max(1, int(100 / max(1, total_count)))
            update_batch_action_progress(
                processed=idx,
                current_title=title,
                progress_pct=base_pct,
                message=f"正在执行第 {idx + 1}/{total_count} 项（已完成 {idx} 项）{action_label}：《{title}》...",
            )
            mp_deleted = False
            cleanup_info: dict | None = None
            try:
                current_sub = sub_obj_map.get(int(sid)) if mp_list_loaded else await subscription(mp, sid)
                if not current_sub:
                    # MoviePilot 中已不存在（例如上轮任务中途重启前已退订）：自动核销陈旧快照条目，不误报退订失败
                    already_gone_count += 1
                    deleted_ids.append(int(sid))
                    unflushed_evict_ids.append(int(sid))
                else:
                    if not getattr(body, "force", False):
                        cur_diag = diagnose_subscription(current_sub)
                        if cur_diag.is_protected:
                            raise ValueError(f"订阅处于保护状态（{cur_diag.clean_rule_name}），已拦截退订")
                    if not is_movie_sub(current_sub):
                        await check_queues(mp, current_sub)
                    await mp.delete_subscription(sid)
                    mp_deleted = True

                    if cleanup_source and disk is not None and not is_movie_sub(current_sub):
                        def _on_clean_step(done_f: int, total_f: int, stage: str) -> None:
                            sub_ratio = (done_f / max(1, total_f)) * 0.85 if stage == "deleting_files" else 0.92
                            step_note = (
                                f"清理源文件 {done_f}/{total_f}"
                                if stage == "deleting_files"
                                else "核验空目录并刷新 CD2"
                            )
                            update_batch_action_progress(
                                processed=idx,
                                current_title=title,
                                progress_pct=min(99, base_pct + int(span_pct * sub_ratio)),
                                message=f"第 {idx + 1}/{total_count} 项：《{title}》 · {step_note}...",
                            )

                        try:
                            await check_queues(mp, current_sub)
                            cleanup_info = await cleanup_subscription_source_season(
                                db,
                                disk,
                                current_sub,
                                cd2_snapshot=shared_cd2_snap,
                                persist_cd2_snapshot=shared_cd2_snap is None,
                                progress_cb=_on_clean_step,
                            )
                            c_status = cleanup_info.get("status")
                            if c_status == "cleaned":
                                cleaned_seasons += 1
                                deleted_files_total += int(cleanup_info.get("deleted_files") or 0)
                                if cleanup_info.get("show_dir_deleted"):
                                    cleaned_show_dirs += 1
                                if cleanup_info.get("snapshot_mutated"):
                                    cd2_snap_dirty = True
                            elif c_status == "no_source":
                                no_source_count += 1
                            else:
                                source_skipped_count += 1
                                source_skipped_notes.append(
                                    f"《{title}》：{cleanup_info.get('reason') or '安全核验跳过删源'}"
                                )
                        except Exception as clean_err:
                            source_skipped_count += 1
                            err_text = str(getattr(clean_err, "detail", clean_err))
                            cleanup_info = {"status": "error", "reason": err_text}
                            source_skipped_notes.append(f"《{title}》：{err_text}")
                            log.warning("批量退订后删源失败 (sub_id=%s, title=%s): %s", sid, title, clean_err)

                    op_log = OperationLog(
                        action="unsubscribe_and_cleanup" if cleanup_source else "unsubscribe",
                        status="partial" if cleanup_info and cleanup_info.get("status") not in ("cleaned", "no_source") else "completed",
                        detail_json=json.dumps(
                            {"unsubscribe": "confirmed", "sub_id": sid, "title": title, "cleanup_source": cleanup_source, "cleanup_info": cleanup_info},
                            ensure_ascii=False,
                        ),
                    )
                    unflushed_op_logs.append(op_log)
                    success_count += 1
                    deleted_ids.append(int(sid))
                    unflushed_evict_ids.append(int(sid))
            except Exception as e:
                err_detail = str(getattr(e, "detail", e))
                if mp_deleted:
                    success_count += 1
                    deleted_ids.append(int(sid))
                    unflushed_evict_ids.append(int(sid))
                    errors.append(f"《{title}》：MP 退订已生效，但后续记录写入失败（{err_detail}）")
                else:
                    fail_count += 1
                    errors.append(f"《{title}》：{err_detail}")

            if len(unflushed_evict_ids) >= 5:
                try:
                    await _flush_batch_checkpoint()
                except Exception as fl_err:
                    await db.rollback()
                    log.warning("批量退订增量落盘快照失败（将在批次末尾重试）: %s", fl_err)

            extra_prog = f" · 已删源 {cleaned_seasons} 季" if cleanup_source else ""
            gone_prog = f" · 已核销 {already_gone_count}" if already_gone_count > 0 else ""
            update_batch_action_progress(
                processed=idx + 1,
                success_count=success_count,
                fail_count=fail_count,
                progress_pct=min(99, int(100 * (idx + 1) / max(1, total_count))),
                message=f"已完成 {idx + 1}/{total_count} 项：《{title}》 (退订成功 {success_count}{extra_prog}{gone_prog} · 失败 {fail_count})",
            )

        try:
            await _flush_batch_checkpoint()
        except Exception:
            await db.rollback()
            msg = f"MP 已确认退订 {success_count} 项，本地快照未同步。请刷新订阅和 CD2 盘点，勿重复退订。"
            update_batch_action_progress(status="failed", message=msg)
            return StatusResponse(ok=False, message=msg)

        if cleanup_source:
            msg = f"批量退订+删源完成：成功退订 {success_count} 项"
            if cleaned_seasons > 0:
                msg += f"，彻底清理 {cleaned_seasons} 个源季目录（共 {deleted_files_total} 个文件"
                if cleaned_show_dirs > 0:
                    msg += f"，并移除 {cleaned_show_dirs} 个空剧集目录"
                msg += "，已刷新 CD2）"
            if no_source_count > 0:
                msg += f"；{no_source_count} 项源端原本无文件，已安全仅退订"
            if source_skipped_count > 0:
                msg += f"；{source_skipped_count} 项删源因安全核验跳过"
        else:
            msg = f"批量清理完成：成功退订 {success_count} 项（本地媒体文件完整保留）"
        if already_gone_count > 0:
            msg += f"；另有 {already_gone_count} 项已在 MoviePilot 中不存在，已同步移出本地列表"
        if fail_count > 0:
            msg += f"，退订失败 {fail_count} 项"

        detail_sections: list[str] = []
        if errors:
            shown_errs = errors[:10]
            if len(errors) > 10:
                shown_errs.append(f"... 另有 {len(errors) - 10} 项失败")
            detail_sections.append("退订失败明细：\n• " + "\n• ".join(shown_errs))
        if source_skipped_notes:
            shown_skips = source_skipped_notes[:10]
            if len(source_skipped_notes) > 10:
                shown_skips.append(f"... 另有 {len(source_skipped_notes) - 10} 项删源跳过")
            detail_sections.append("删源跳过明细（已成功退订）：\n• " + "\n• ".join(shown_skips))
        full_msg = msg + ("\n\n" + "\n\n".join(detail_sections) if detail_sections else "")

        update_batch_action_progress(
            status="completed",
            processed=total_count,
            success_count=success_count,
            fail_count=fail_count,
            progress_pct=100,
            message=msg,
        )
        return StatusResponse(ok=(success_count > 0 or already_gone_count > 0), message=full_msg)
    finally:
        await mp.close()
        if disk is not None:
            await disk.close()


@router.delete("/subscriptions/{sub_id}", response_model=StatusResponse)
async def delete_subscription(
    sub_id: int,
    db: AsyncSession = Depends(get_db),
) -> StatusResponse:
    """取消指定订阅。"""
    _check_mp_configured()
    mp = MoviePilotClient()
    try:
        await mp.delete_subscription(sub_id)
        from app.services.subscription_governance_service import mutate_unified_snapshot_on_delete
        await mutate_unified_snapshot_on_delete(db, [sub_id])
        return StatusResponse(ok=True, message=f"订阅 {sub_id} 已取消")
    except Exception as e:
        return StatusResponse(ok=False, message=str(e))
    finally:
        await mp.close()


# ---------- 转移队列 ----------

@router.get("/transfer-queue")
async def list_transfer_queue() -> list[dict]:
    """获取 MP 转移队列。"""
    _check_mp_configured()
    mp = MoviePilotClient()
    try:
        queue = await mp.get_transfer_queue()
        if isinstance(queue, list):
            return queue
        if isinstance(queue, dict):
            return queue.get("data") or queue.get("items") or []
        return []
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"获取转移队列失败: {e}")
    finally:
        await mp.close()


# ---------- 媒体整理智能修复 (Transfer Repair) ----------

class TransferRepairScanRequest(BaseModel):
    max_pages: int = 5
    page_size: int = 50


class TransferRepairBaselineResetRequest(BaseModel):
    clear_existing_items: bool = True
    custom_baseline_id: int | None = None


class TransferRepairExecuteRequest(BaseModel):
    item_ids: list[str]
    skip_preview: bool = False


class TransferRepairBatchRestoreRequest(BaseModel):
    item_ids: list[str] | None = None
    scope: str | None = None


class TransferRepairBatchDeleteRequest(BaseModel):
    item_ids: list[str] | None = None
    scope: str | None = None
    days: int | None = None


class TransferRepairPlanUpdateRequest(BaseModel):
    title: str | None = None
    media_type: str | None = None
    tmdb_id: int | None = None
    season_number: int | None = None
    episode_numbers: list[int] | None = None
    part: str | None = None
    is_special: bool | None = None
    special_type: str | None = None
    special_handling: str | None = "standard"
    remember_scope: str | None = None
    numbering_mode: str | None = "standard"
    episode_offset: int | None = 0


class TransferRepairSettingsRequest(BaseModel):
    is_enabled: bool | None = None
    auto_repair_enabled: bool | None = None
    max_concurrency: int | None = None
    batch_quota: int | None = None
    retry_budget: int | None = None
    scan_interval_minutes: int | None = None


class TransferRepairRuleCreateRequest(BaseModel):
    scope_kind: str
    scope_key: str
    show_title: str
    media_type: str = "tv"
    tmdb_id: int | None = None
    season_number: int = 1
    numbering_mode: str = "standard"
    episode_offset: int = 0
    note: str = ""


@router.post("/transfer-repair/scan")
async def scan_transfer_repair(
    req: TransferRepairScanRequest | None = None,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """启动 MoviePilot 整理失败扫描并执行真实存储核查与智能诊断 (R01, R02, R29)。"""
    from app.services.transfer_repair_service import scan_new_failures
    _check_mp_configured()
    mp = MoviePilotClient()
    try:
        max_p = req.max_pages if req else 5
        p_sz = req.page_size if req else 50
        return await scan_new_failures(db, mp, max_pages=max_p, page_size=p_sz)
    finally:
        await mp.close()


@router.post("/transfer-repair/baseline/reset")
async def reset_transfer_repair_baseline_endpoint(
    req: TransferRepairBaselineResetRequest | None = None,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """重新锚定接管基线至 MoviePilot 最新失败 ID（可同步清理误导入旧记录）。"""
    from app.services.transfer_repair_service import reset_baseline
    _check_mp_configured()
    mp = MoviePilotClient()
    try:
        clear_items = req.clear_existing_items if req else True
        custom_id = req.custom_baseline_id if req else None
        res = await reset_baseline(db, mp, clear_existing_items=clear_items, custom_baseline_id=custom_id)
        if not res.get("ok"):
            raise HTTPException(502, res.get("message") or "基线重设失败")
        return res
    finally:
        await mp.close()


@router.get("/transfer-repair/summary")
async def get_transfer_repair_summary_endpoint(
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """获取整理修复仪表盘统计数据与基线健康度 (R01, R29)。"""
    from app.services.transfer_repair_service import get_repair_summary
    mp = MoviePilotClient() if get_settings().mp_url else None
    try:
        return await get_repair_summary(db, mp)
    finally:
        if mp:
            await mp.close()


@router.get("/transfer-repair/items")
async def list_transfer_repair_items(
    tab: str = "pending",
    category: str | None = None,
    keyword: str | None = None,
    group_by: str = "work",
    limit: int = 100,
    offset: int = 0,
    days: int | None = None,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """获取整理修复项列表与作品/故障组聚合视图（已解决页签支持按近 3/7/30 天筛选）。"""
    from app.services.transfer_repair_service import get_repair_items
    return await get_repair_items(
        db,
        tab=tab,
        category=category,
        keyword=keyword,
        group_by=group_by,
        limit=limit,
        offset=offset,
        days=days,
    )


@router.get("/transfer-repair/items/{item_id}")
async def get_transfer_repair_item_detail(
    item_id: str,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """获取单个修复项完整详情、原识别与新识别对比、真实证据快照与核验进度。"""
    from app.models.transfer_repair import TransferRepairItem
    item = await db.get(TransferRepairItem, item_id)
    if not item:
        raise HTTPException(404, "修复项不存在")
    return {
        "id": item.id,
        "source_path": item.source_path,
        "file_basename": item.file_basename,
        "file_size": item.file_size,
        "src_storage": item.src_storage or item.storage or "local",
        "dest_storage": item.dest_storage or item.target_storage or "",
        "latest_history_id": item.latest_history_id,
        "history_ids": json.loads(item.mp_history_ids_json or "[]"),
        "mp_title": item.mp_title,
        "mp_seasons": item.mp_seasons,
        "mp_episodes": item.mp_episodes,
        "mp_mode": item.mp_mode,
        "mp_date": item.mp_date,
        "title": item.title,
        "media_type": item.media_type,
        "tmdb_id": item.tmdb_id,
        "season_number": item.season_number,
        "episode_numbers": json.loads(item.episode_numbers_json or "[]"),
        "part": item.part,
        "is_special": item.is_special,
        "special_type": item.special_type,
        "target_path": item.target_path,
        "status": item.status,
        "error_category": item.error_category,
        "main_block_reason": item.main_block_reason,
        "failure_group_key": item.failure_group_key,
        "raw_error": item.raw_error,
        "resolution_code": item.resolution_code,
        "skip_reason": item.skip_reason,
        "plan": json.loads(item.plan_json or "{}"),
        "plan_hash": item.plan_hash,
        "evidence": json.loads(item.evidence_json or "{}"),
        "target_verify": json.loads(item.target_verify_json or "{}"),
        "preview": json.loads(item.preview_json or "{}"),
        "last_execution": json.loads(item.last_execution_json or "{}"),
        "verification": json.loads(item.verification_json or "{}"),
        "is_protected": item.is_protected,
        "retry_count": item.retry_count,
        "submitted_at": item.submitted_at.isoformat() if item.submitted_at else None,
        "resolved_at": item.resolved_at.isoformat() if item.resolved_at else None,
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "updated_at": item.updated_at.isoformat() if item.updated_at else None,
    }


@router.post("/transfer-repair/items/{item_id}/recheck")
async def recheck_transfer_repair_item_endpoint(
    item_id: str,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """对单条修复项执行只读重诊断（不等同重新整理，第 10.3 节）。"""
    from app.services.transfer_repair_service import recheck_single_item
    _check_mp_configured()
    mp = MoviePilotClient()
    try:
        res = await recheck_single_item(db, mp, item_id)
        if not res.get("ok"):
            raise HTTPException(400, res.get("message"))
        return res
    finally:
        await mp.close()


@router.post("/transfer-repair/items/{item_id}/preview")
async def preview_transfer_repair_item_endpoint(
    item_id: str,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """实时调用 MoviePilot preview=true 生成逐文件差异预览（R17）。"""
    from app.services.transfer_repair_service import preview_repair_item
    _check_mp_configured()
    mp = MoviePilotClient()
    try:
        return await preview_repair_item(db, mp, item_id)
    finally:
        await mp.close()


@router.post("/transfer-repair/items/{item_id}/verify")
async def verify_transfer_repair_item_endpoint(
    item_id: str,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """手动触发已提交任务的落地核验（检查 MP 历史与目标存储实物，第 7.3 节）。"""
    from app.services.transfer_repair_service import verify_repair_item
    _check_mp_configured()
    mp = MoviePilotClient()
    try:
        return await verify_repair_item(db, mp, item_id)
    finally:
        await mp.close()


@router.post("/transfer-repair/items/{item_id}/plan")
async def update_transfer_repair_plan_endpoint(
    item_id: str,
    req: TransferRepairPlanUpdateRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """用户补充一次选择并生成新计划预览 (R04, R24)。"""
    from app.services.transfer_repair_service import update_item_plan_choice
    res = await update_item_plan_choice(db, item_id, req.model_dump())
    if not res.get("ok"):
        raise HTTPException(400, res.get("message"))
    return res


@router.post("/transfer-repair/execute")
async def execute_transfer_repairs(
    req: TransferRepairExecuteRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """批量提交明确计划执行预览校验、整理并进入落地核验 (R03, R16, R17)。"""
    from app.services.transfer_repair_service import execute_repair_plans
    _check_mp_configured()
    mp = MoviePilotClient()
    try:
        return await execute_repair_plans(db, mp, req.item_ids, skip_preview=req.skip_preview)
    finally:
        await mp.close()


@router.post("/transfer-repair/verify-inflight")
async def verify_inflight_transfer_repairs(
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """批量推进当前在途（submitted/verifying）任务的落地核验。"""
    from app.services.transfer_repair_service import verify_inflight_items
    _check_mp_configured()
    mp = MoviePilotClient()
    try:
        return await verify_inflight_items(db, mp)
    finally:
        await mp.close()


@router.post("/transfer-repair/items/{item_id}/scrape")
async def scrape_transfer_repair_item_endpoint(
    item_id: str,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """对已落地结案条目所属季目录（或电影目录/单文件）调用 MoviePilot 补刮削元数据与图片。"""
    from app.services.transfer_repair_service import scrape_repair_target
    _check_mp_configured()
    mp = MoviePilotClient()
    try:
        res = await scrape_repair_target(db, mp, item_id)
    finally:
        await mp.close()
    if not res.get("ok") and res.get("message") == "修复项不存在":
        raise HTTPException(404, "修复项不存在")
    return res


@router.post("/transfer-repair/items/{item_id}/restore")
async def restore_transfer_repair_item_endpoint(
    item_id: str,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """将已保护/已跳过/脱离队列卡滞的修复项恢复至待处理（保留用户已填季集参数）。"""
    from app.services.transfer_repair_service import restore_repair_item
    mp = MoviePilotClient() if get_settings().mp_url else None
    try:
        res = await restore_repair_item(db, mp, item_id)
    finally:
        if mp:
            await mp.close()
    if not res.get("ok") and res.get("message") == "修复项不存在":
        raise HTTPException(404, "修复项不存在")
    return res


@router.post("/transfer-repair/restore-batch")
async def restore_transfer_repair_items_batch_endpoint(
    req: TransferRepairBatchRestoreRequest | None = None,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """批量恢复搁置/跳过记录或批量退回已脱离队列的卡滞核验项（共享单轮探测缓存）。"""
    from app.services.transfer_repair_service import restore_repair_items_batch
    mp = MoviePilotClient() if get_settings().mp_url else None
    try:
        item_ids = req.item_ids if req else None
        scope = req.scope if req else None
        return await restore_repair_items_batch(db, mp, item_ids=item_ids, scope=scope)
    finally:
        if mp:
            await mp.close()


@router.post("/transfer-repair/delete-batch")
async def delete_transfer_repair_items_batch_endpoint(
    req: TransferRepairBatchDeleteRequest | None = None,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """批量删除跳过/搁置或已解决记录（仅清理 MediaFlow 本地台账并记住已见历史 ID 防回灌，绝不删 MP 历史或媒体文件）。"""
    from app.services.transfer_repair_service import delete_repair_items_batch
    item_ids = req.item_ids if req else None
    scope = req.scope if req else None
    days = req.days if req else None
    return await delete_repair_items_batch(db, item_ids=item_ids, scope=scope, days=days)


@router.post("/transfer-repair/items/{item_id}/protect")
async def toggle_item_protect(
    item_id: str,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """兼容接口：切换搁置保护或恢复待处理 (R26)。"""
    from app.models.transfer_repair import TransferRepairItem
    from app.services.transfer_repair_service import restore_repair_item
    item = await db.get(TransferRepairItem, item_id)
    if not item:
        raise HTTPException(404, "修复项不存在")
    if item.is_protected:
        mp = MoviePilotClient() if get_settings().mp_url else None
        try:
            res = await restore_repair_item(db, mp, item_id)
        finally:
            if mp:
                await mp.close()
        return {"ok": bool(res.get("ok")), "is_protected": False, "status": res.get("status"), "message": res.get("message")}
    if item.status in ("submitted", "verifying", "resolved"):
        raise HTTPException(400, "在途核验或已结案条目不支持设置搁置保护")
    item.is_protected = True
    item.status = "protected"
    item.main_block_reason = "已手动搁置，暂不纳入待处理与自动修复"
    item.updated_at = datetime.now(timezone.utc)
    await db.commit()
    return {"ok": True, "is_protected": True, "status": item.status}


@router.get("/transfer-repair/settings")
async def get_transfer_repair_settings(
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """获取媒体整理自动化设置与基线（始终携带 mp_client 防止 0 基线固化）。"""
    from app.services.transfer_repair_service import get_or_create_baseline
    mp = MoviePilotClient() if get_settings().mp_url else None
    try:
        baseline = await get_or_create_baseline(db, mp)
    finally:
        if mp:
            await mp.close()
    return {
        "instance_id": baseline.instance_id,
        "baseline_status": baseline.baseline_status,
        "baseline_history_id": baseline.baseline_history_id,
        "baseline_date": baseline.baseline_date,
        "mp_version": baseline.mp_version,
        "takeover_at": baseline.takeover_at.isoformat() if baseline.takeover_at else None,
        "is_enabled": baseline.is_enabled,
        "auto_repair_enabled": baseline.auto_repair_enabled,
        "max_concurrency": baseline.max_concurrency,
        "batch_quota": baseline.batch_quota,
        "retry_budget": baseline.retry_budget,
        "scan_interval_minutes": baseline.scan_interval_minutes,
    }


@router.put("/transfer-repair/settings")
async def update_transfer_repair_settings(
    req: TransferRepairSettingsRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """更新媒体整理自动化设置。"""
    from app.services.transfer_repair_service import get_or_create_baseline
    mp = MoviePilotClient() if get_settings().mp_url else None
    try:
        baseline = await get_or_create_baseline(db, mp)
    finally:
        if mp:
            await mp.close()
    if req.is_enabled is not None:
        baseline.is_enabled = req.is_enabled
    if req.auto_repair_enabled is not None:
        baseline.auto_repair_enabled = req.auto_repair_enabled
    if req.max_concurrency is not None:
        baseline.max_concurrency = max(1, min(int(req.max_concurrency), 5))
    if req.batch_quota is not None:
        baseline.batch_quota = max(1, min(int(req.batch_quota), 50))
    if req.retry_budget is not None:
        baseline.retry_budget = max(1, min(int(req.retry_budget), 5))
    if req.scan_interval_minutes is not None:
        baseline.scan_interval_minutes = max(1, min(int(req.scan_interval_minutes), 1440))
    baseline.updated_at = datetime.now(timezone.utc)
    await db.commit()
    return {"ok": True, "message": "设置已保存"}


@router.get("/transfer-repair/rules")
async def list_transfer_repair_rules(
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    """查询整理复用规则列表 (R24)。"""
    from app.models.transfer_repair import TransferRepairRule
    res = await db.execute(select(TransferRepairRule).order_by(TransferRepairRule.created_at.desc()))
    rules = res.scalars().all()
    return [
        {
            "id": r.id,
            "scope_kind": r.scope_kind,
            "scope_key": r.scope_key,
            "show_title": r.show_title,
            "media_type": r.media_type,
            "tmdb_id": r.tmdb_id,
            "season_number": r.season_number,
            "numbering_mode": r.numbering_mode,
            "episode_offset": r.episode_offset,
            "is_active": r.is_active,
            "hit_count": r.hit_count,
            "note": r.note,
        }
        for r in rules
    ]


@router.post("/transfer-repair/rules")
async def create_transfer_repair_rule(
    req: TransferRepairRuleCreateRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """新增媒体整理经验复用规则。"""
    from app.models.transfer_repair import TransferRepairRule
    rule = TransferRepairRule(
        scope_kind=req.scope_kind,
        scope_key=req.scope_key,
        show_title=req.show_title,
        media_type=req.media_type,
        tmdb_id=req.tmdb_id,
        season_number=req.season_number,
        numbering_mode=req.numbering_mode,
        episode_offset=req.episode_offset,
        note=req.note,
    )
    db.add(rule)
    await db.commit()
    return {"ok": True, "id": rule.id, "message": "规则已创建"}


@router.delete("/transfer-repair/rules/{rule_id}")
async def delete_transfer_repair_rule(
    rule_id: str,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """删除或停用经验复用规则。"""
    from app.models.transfer_repair import TransferRepairRule
    rule = await db.get(TransferRepairRule, rule_id)
    if not rule:
        raise HTTPException(404, "规则不存在")
    await db.delete(rule)
    await db.commit()
    return {"ok": True, "message": "规则已删除"}


@router.post("/transfer-repair/{item_id}", response_model=StatusResponse)
async def repair_transfer(
    item_id: str,
    db: AsyncSession = Depends(get_db),
) -> StatusResponse:
    """修复整理任务 — 优先执行文件计划，兼容旧队列直接重试。"""
    from app.models.transfer_repair import TransferRepairItem
    from app.services.transfer_repair_service import execute_repair_plans

    # 1. 如果存在精确的 TransferRepairItem 记录，通过新引擎执行
    item = await db.get(TransferRepairItem, item_id)
    if item:
        _check_mp_configured()
        mp = MoviePilotClient()
        try:
            exec_res = await execute_repair_plans(db, mp, [item_id])
            first_res = exec_res.get("results", [{}])[0]
            ok = bool(first_res.get("ok"))
            msg = first_res.get("message") or first_res.get("reason") or "执行完成"
            return StatusResponse(ok=ok, message=msg)
        finally:
            await mp.close()

    # 2. 否则回退兼容旧版队列逻辑
    _check_mp_configured()
    mp = MoviePilotClient()
    try:
        queue = await mp.get_transfer_queue()
        matched = None
        if isinstance(queue, list):
            for it in queue:
                if str(it.get("id")) == str(item_id) or str(it.get("item_id")) == str(item_id):
                    matched = it
                    break

        source_path = None
        if matched:
            source_path = (
                matched.get("source_path")
                or matched.get("src")
                or matched.get("path")
                or matched.get("file_path")
                or matched.get("title")
            )

        if not source_path:
            return StatusResponse(
                ok=False,
                message=f"未能在 MoviePilot 队列或修复库中找到任务 #{item_id}，建议在后台查看",
            )

        res = await mp.manual_transfer(source_path=source_path)
        success = res.get("success", True) if isinstance(res, dict) else True
        msg = (
            res.get("message")
            if isinstance(res, dict) and res.get("message")
            else f"已向 MoviePilot 提交任务 #{item_id} 重新转移: {source_path}"
        )
        return StatusResponse(ok=bool(success), message=msg)
    except Exception as e:
        return StatusResponse(ok=False, message=f"发起转移修复失败: {e}")
    finally:
        await mp.close()


# ---------- 资源搜索与下载 ----------

class _SearchRequest(BaseModel):
    keyword: str = ""
    media_type: Literal["tv", "movie"] = "tv"
    tmdb_id: int | None = None
    season: int | None = None


@router.post("/search-resources")
async def search_resources(body: _SearchRequest) -> list[dict]:
    """按关键词或指定媒体类型的 TMDB ID 搜索 PT 资源。"""
    if body.tmdb_id is not None and body.tmdb_id <= 0:
        raise HTTPException(status_code=422, detail="TMDB ID 必须是正整数")
    if body.tmdb_id is None and not body.keyword.strip():
        raise HTTPException(status_code=422, detail="请输入搜索关键词或 TMDB ID")
    _check_mp_configured()
    mp = MoviePilotClient()
    try:
        results = await mp.search_resources(
            tmdb_id=body.tmdb_id,
            season=body.season,
            title=body.keyword.strip(),
            media_type=body.media_type,
        )
        return results[:50]  # 限制返回数量
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"资源搜索失败: {e}")
    finally:
        await mp.close()


class _DownloadRequest(BaseModel):
    title: str
    download_url: str
    subtitle: str | None = None
    media_info: dict | None = None
    torrent_info: dict | None = None
    clean_transfer_history: bool = False
    season: int | None = None
    episodes: list[int] | None = None
    show_title: str | None = None


@router.post("/download", response_model=StatusResponse)
async def download_resource(body: _DownloadRequest) -> StatusResponse:
    """推送用户选中的资源，可在确认接收后按指定集号清理整理历史。

    注意：MoviePilot 关键词搜索 (/api/v1/search/title) 返回的 media_info 为空，
    绝不能伪造仅有 title 而缺 type 的字典提交给 POST /api/v1/download/（会触发 MP 500）。
    若 media_info 不完整，先按需调用 /api/v1/media/recognize 补齐完整媒体信息，
    仍无法识别时回退至 MoviePilot 官方 POST /api/v1/download/add。
    """
    _check_mp_configured()
    mp = MoviePilotClient()
    try:
        raw_media = dict(body.media_info) if isinstance(body.media_info, dict) else {}
        torrent = dict(body.torrent_info) if isinstance(body.torrent_info, dict) and body.torrent_info else {
            "title": body.title,
            "enclosure": body.download_url,
        }
        if body.download_url and not str(torrent.get("enclosure") or "").strip():
            torrent["enclosure"] = body.download_url
        if body.title and not str(torrent.get("title") or "").strip():
            torrent["title"] = body.title

        media: dict[str, Any] = {}
        auto_recognized_label = ""
        if has_recognized_media_info(raw_media):
            media = raw_media
            reply = await mp.submit_download(media, torrent)
        else:
            raw_tid = raw_media.get("tmdb_id") or raw_media.get("tmdbid")
            raw_did = raw_media.get("douban_id") or raw_media.get("doubanid")
            raw_mid = raw_media.get("media_id")
            raw_src = raw_media.get("source")
            explicit_id_present = bool(
                str(raw_tid or "").strip() or str(raw_did or "").strip() or str(raw_mid or "").strip()
            )
            if explicit_id_present:
                media = raw_media
                reply = await mp.submit_download_without_media(
                    torrent,
                    tmdb_id=int(raw_tid) if str(raw_tid or "").strip().isdigit() else None,
                    douban_id=str(raw_did).strip() if str(raw_did or "").strip() else None,
                    media_source=str(raw_src).strip() if str(raw_src or "").strip() else None,
                    media_id=str(raw_mid).strip() if str(raw_mid or "").strip() else None,
                )
            else:
                rec_title = str(torrent.get("title") or body.title or "").strip()
                rec_subtitle = str(torrent.get("description") or body.subtitle or "").strip()
                recognized: dict[str, Any] | None = None
                try:
                    recognized = await mp.recognize_media(rec_title, subtitle=rec_subtitle)
                except Exception as rec_err:
                    log.warning("手动推送前实时识别媒体信息失败，将降级 /api/v1/download/add: %s", rec_err)
                if recognized and has_recognized_media_info(recognized):
                    media = dict(recognized)
                    m_type = str(media.get("type") or "").strip()
                    m_title = str(media.get("title") or media.get("en_title") or "").strip()
                    m_year = str(media.get("year") or "").strip()
                    if m_title:
                        yr_part = f" ({m_year})" if m_year else ""
                        auto_recognized_label = f"{m_type}《{m_title}{yr_part}》" if m_type else f"《{m_title}{yr_part}》"
                    reply = await mp.submit_download(media, torrent)
                else:
                    reply = await mp.submit_download_without_media(torrent)

        if not isinstance(reply, dict) or reply.get("success") is not True:
            detail = reply.get("message") if isinstance(reply, dict) else None
            return StatusResponse(ok=False, message=detail or "MoviePilot 未确认接收，请先检查下载队列")
        cleared_count = 0
        if body.clean_transfer_history and body.episodes:
            # 提取剧名、季、集
            raw_title = body.show_title or media.get("title") or body.title
            clean_title = re.sub(r"\[tmdbid[=:]\d+\]", "", str(raw_title), flags=re.I)
            clean_title = re.sub(r"[\(\[（].*?[\)\]）]", " ", clean_title)
            clean_title = re.sub(r"\s+\d{4}$", "", clean_title).strip()
            if not clean_title:
                clean_title = raw_title

            # 季号解析
            target_season = body.season
            if target_season is None:
                meta = body.torrent_info.get("meta_info") if isinstance(body.torrent_info, dict) else {}
                target_season = meta.get("begin_season") if isinstance(meta, dict) else None
                if target_season is None:
                    s_m = re.search(r"S(\d{1,2})", str(body.title), re.I)
                    if s_m:
                        target_season = int(s_m.group(1))

            if clean_title and target_season is not None:
                try:
                    c_res = await mp.clear_transfer_history_for_episodes(
                        title=clean_title,
                        season=target_season,
                        episodes=set(body.episodes),
                        tmdb_id=media.get("tmdb_id") if isinstance(media, dict) else None,
                    )
                    cleared_count = c_res.get("cleared_count", 0)
                except Exception as ce:
                    log.warning("下载已接收，清理转移历史失败（不阻断下载）: %s", ce)

        msg = "MoviePilot 已接收下载任务"
        if auto_recognized_label:
            msg += f"（自动识别：{auto_recognized_label}）"
        if cleared_count > 0:
            msg += f"（已清理所选集的 {cleared_count} 条旧整理记录）"
        return StatusResponse(ok=True, message=msg)
    except Exception as e:
        err_str = str(e)
        if "无法识别媒体信息" in err_str:
            return StatusResponse(
                ok=False,
                message=f"下载失败: {err_str}（该关键词搜索结果缺少影视元数据，建议改用「电影 TMDB ID」或「剧集 TMDB ID」模式搜索后再推送）",
            )
        return StatusResponse(ok=False, message=f"下载失败: {err_str}")
    finally:
        await mp.close()


# ---------- 媒体整理与转移历史 ----------

class InspectAndCleanTransferRequest(BaseModel):
    title: str
    season: int
    episodes: list[int] | None = None
    execute: bool = False  # False 则仅预览，True 则执行仅删除转移记录


@router.get("/transfer-history")
async def get_transfer_history(title: str | None = None, page: int = 1, count: int = 50) -> dict:
    """查询 MoviePilot 媒体整理历史记录。"""
    _check_mp_configured()
    mp = MoviePilotClient()
    try:
        items = await mp.get_transfer_history(title=title, page=page, count=count)
        return {"items": items, "total": len(items)}
    finally:
        await mp.close()


@router.post("/transfer-history/inspect-and-clean")
async def inspect_and_clean_transfer(body: InspectAndCleanTransferRequest) -> dict:
    """检查或执行【仅删除转移记录】（绝对不删除任何实体源/目标文件）。"""
    _check_mp_configured()
    mp = MoviePilotClient()
    try:
        if body.execute:
            return await mp.clear_transfer_history_for_episodes(
                title=body.title,
                season=body.season,
                episodes=set(body.episodes) if body.episodes else None,
            )
        else:
            records = await mp.find_transfer_history(
                title=body.title,
                season=body.season,
                episodes=set(body.episodes) if body.episodes else None,
            )
            return {
                "matched_count": len(records),
                "records": [
                    {
                        "id": r.get("id"),
                        "title": r.get("title"),
                        "seasons": r.get("seasons"),
                        "episodes": r.get("episodes"),
                        "dest": r.get("dest"),
                    }
                    for r in records
                ],
            }
    finally:
        await mp.close()


# ---------- 活跃下载 ----------

@router.get("/downloads")
async def list_active_downloads() -> list[dict]:
    """获取当前活跃下载任务。"""
    _check_mp_configured()
    mp = MoviePilotClient()
    try:
        downloads = await mp.get_active_downloads()
        if isinstance(downloads, list):
            return downloads
        return []
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"获取下载列表失败: {e}")
    finally:
        await mp.close()



# ---------- 智能补缺下载 ----------

class _GapFillRequest(BaseModel):
    season_record_ids: list[str] = []
    record_ids: list[str] = []
    batch_run_id: str | None = None
    selected_episodes: list[int] | None = None
    episodes_by_record: dict[str, list[int]] | None = None
    confirmed_categories: dict[str, str] | None = None

    def get_target_ids(self) -> list[str]:
        return self.season_record_ids or self.record_ids


@router.post("/download-gap-fill")
async def download_gap_fill(
    body: _GapFillRequest,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """针对选中的季度记录，自动从 MoviePilot 搜索做种≥2的最佳资源并推送下载。"""
    _check_mp_configured()
    target_ids = body.get_target_ids()
    if not target_ids:
        return {"ok": False, "message": "未选择任何需要补缺的剧集季度"}

    from app.services.download_service import execute_gap_fill_download
    try:
        return await execute_gap_fill_download(
            target_ids,
            db,
            batch_run_id=body.batch_run_id,
            selected_episodes=body.selected_episodes,
            episodes_by_record=body.episodes_by_record,
            confirmed_categories=body.confirmed_categories,
        )
    except Exception as e:
        await db.rollback()
        import logging
        logging.getLogger(__name__).exception("补缺请求失败；已回滚本次数据库事务")
        busy = "database is locked" in str(e).lower() or "PendingRollback" in type(e).__name__
        message = ("数据库繁忙，本次推送未完整完成；已受理项须先核对下载台账，请勿直接重复推送" if busy
                   else "补缺推送未完整完成，请查看服务日志并核对已受理项")
        return {"ok": False, "message": message, "error_code": "database_busy" if busy else "gap_fill_failed", "errors": [message]}


class _GapFillAbortRequest(BaseModel):
    task_id: str
    season_record_ids: list[str] = []
    batch_run_id: str = ""


@router.post("/gap-fill/mark-aborted")
async def mark_gap_fill_aborted(
    body: _GapFillAbortRequest,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """记录用户在批处理中途点击“中止后续任务”时尚未启动的剧季，确保“本次未执行”独立审计且绝不污染已在途集。"""
    if not body.season_record_ids:
        return {"ok": True, "marked_count": 0, "message": "无尚未开始的剩余剧季"}

    from app.models.season import SeasonRecord
    from app.services.gap_fill_tracker import (
        build_identity_key,
        compute_season_gap_fill_view,
        record_season_run_snapshot,
        record_unsubmitted_episode_outcomes,
        refresh_task_summary,
    )

    recs = list(
        (
            await db.execute(
                select(SeasonRecord).where(
                    SeasonRecord.task_id == body.task_id,
                    SeasonRecord.id.in_(body.season_record_ids),
                )
            )
        )
        .scalars()
        .all()
    )

    marked = 0
    for rec in recs:
        if rec.status not in ("download_needed", "period_missing"):
            continue
        mapping = json.loads(rec.mapping_json or "{}") if getattr(rec, "mapping_json", None) else None
        if isinstance(mapping, dict) and not mapping.get("target_tmdb_id"):
            mapping = None
        id_key = build_identity_key(rec.show_name, rec.tmdb_id, rec.season_number, mapping)
        view = await compute_season_gap_fill_view(db, rec)
        actionable = view.get("actionable_missing_episodes") or []
        if not actionable:
            continue
        await record_unsubmitted_episode_outcomes(
            db,
            rec,
            id_key,
            actionable,
            batch_run_id=body.batch_run_id or "",
            outcome_state="aborted_unstarted",
            outcome_code="aborted_unstarted",
            reason="用户主动中止后续批量任务，本季尚未启动（本次未执行）",
            search_tmdb_id=int(mapping["target_tmdb_id"]) if mapping and mapping.get("target_tmdb_id") else (int(rec.tmdb_id) if rec.tmdb_id and str(rec.tmdb_id).isdigit() else None),
            search_season_number=int(mapping.get("target_season") or 1) if mapping and mapping.get("target_tmdb_id") else rec.season_number,
            numbering_mode=str(mapping.get("numbering_mode") or "standard") if mapping else "standard",
        )
        await record_season_run_snapshot(
            db,
            rec,
            id_key,
            batch_run_id=body.batch_run_id or "",
            outcome_status="aborted_unstarted",
            summary_text="用户中止后续任务，本季本次未执行",
            target_episodes=actionable,
            accepted_episodes=view.get("pushed_episodes") or [],
            unverified_episodes=view.get("unverified_episodes") or [],
            failed_episodes={str(ep): {"code": "aborted_unstarted", "reason": "本次未执行（用户中止）"} for ep in actionable},
        )
        marked += 1

    await refresh_task_summary(body.task_id, db)
    await db.commit()
    return {"ok": True, "marked_count": marked, "message": f"已记录 {marked} 季尚未启动（本次未执行）"}


# ── 补缺站点管理与动漫/非动漫独立规则 (v2.5.40 规范) ───────────────

class _GapFillSiteRuleSaveRequest(BaseModel):
    category: str
    selected_site_ids: list[int | str] = []
    status: str = "active"
    expected_version: int | None = None
    expected_instance_key: str | None = None
    expected_mp_origin: str | None = None
    is_initial_save: bool | None = None
    confirm_rebind: bool = False
    catalog_verified: bool | None = None


class _GapFillWorkPreferenceRequest(BaseModel):
    tmdb_id: str | None = None
    show_name: str = ""
    category: str


@router.get("/gap-fill/sites/catalog")
async def get_gap_fill_sites_catalog(
    db: AsyncSession = Depends(get_db),
) -> dict:
    """读取 MoviePilot 站点目录（严格白名单安全脱敏，禁透传 Cookie/Passkey/Token）。"""
    _check_mp_configured()
    client = MoviePilotClient()
    try:
        sites = await client.get_sites(sanitize=True)
        from app.services.download_service import get_mp_instance_key, get_mp_normalized_origin
        return {
            "ok": True,
            "sites": sites,
            "instance_key": get_mp_instance_key(client),
            "mp_origin": get_mp_normalized_origin(client),
            "fetched_at": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as exc:
        from app.core.runtime_locks import scrub_secret_values
        msg = scrub_secret_values(f"读取 MoviePilot 站点目录失败 ({type(exc).__name__})", [client.token])
        raise HTTPException(status_code=502, detail=msg)
    finally:
        await client.close()


@router.get("/gap-fill/sites/rules")
async def get_gap_fill_site_rules_endpoint(
    db: AsyncSession = Depends(get_db),
) -> dict:
    """读取动漫与非动漫两套独立补缺站点规则（区分 DB 故障与 MP 目录不可验证）。"""
    _check_mp_configured()
    client = MoviePilotClient()
    try:
        from app.services.download_service import get_gap_fill_site_rules
        rules = await get_gap_fill_site_rules(db, mp=client)
        return {"ok": True, **rules}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"读取补缺站点规则数据库失败 ({type(exc).__name__})")
    finally:
        await client.close()


@router.post("/gap-fill/sites/rules")
async def save_gap_fill_site_rule_endpoint(
    body: _GapFillSiteRuleSaveRequest,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """保存某类别的补缺站点规则（带实例校验、乐观锁条件写与离线防凭空覆盖）。"""
    _check_mp_configured()
    client = MoviePilotClient()
    try:
        if body.catalog_verified is False and body.status == "active":
            raise HTTPException(
                status_code=409,
                detail="MoviePilot 站点目录当前不可验证，禁止凭空覆盖启用站点规则（可先切换为暂停）",
            )
        from app.services.download_service import save_gap_fill_site_rule
        saved = await save_gap_fill_site_rule(
            db,
            category=body.category,
            selected_site_ids=body.selected_site_ids,
            status=body.status,
            expected_version=body.expected_version,
            mp=client,
            expected_instance_key=body.expected_instance_key,
            expected_mp_origin=body.expected_mp_origin,
            is_initial_save=body.is_initial_save,
            confirm_rebind=body.confirm_rebind,
        )
        return {"ok": True, "rule": saved}
    except HTTPException:
        raise
    except RuntimeError as r_err:
        raise HTTPException(status_code=409, detail=str(r_err))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"保存补缺站点规则失败: {exc}")
    finally:
        await client.close()


@router.get("/gap-fill/work-preferences")
async def get_work_preferences_endpoint(
    db: AsyncSession = Depends(get_db),
) -> dict:
    """获取所有作品的人工补缺分类偏好设置。"""
    client = MoviePilotClient()
    try:
        from app.services.download_service import get_gap_fill_work_preferences
        prefs = await get_gap_fill_work_preferences(db, mp=client)
        return {"ok": True, "preferences": prefs}
    finally:
        await client.close()


@router.post("/gap-fill/work-preference")
async def save_work_preference_endpoint(
    body: _GapFillWorkPreferenceRequest,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """保存用户对某作品的人工补缺分类偏好（跨初检复用）。"""
    client = MoviePilotClient()
    try:
        from app.services.download_service import save_gap_fill_work_preference
        pref = await save_gap_fill_work_preference(
            db,
            tmdb_id=body.tmdb_id,
            show_name=body.show_name,
            category=body.category,
            mp=client,
        )
        return {"ok": True, "preference": pref}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"保存作品分类偏好失败: {exc}")
    finally:
        await client.close()

