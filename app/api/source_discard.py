"""用户明确放弃补缺后的单季删源；无其他需保留季时一并清理剧集目录并刷新 CD2。"""
import asyncio
import json
import logging
import posixpath
import re
from datetime import datetime, timezone
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.clients.clouddrive2 import CloudDrive2Client
from app.clients.moviepilot import MoviePilotClient, parse_season_str
from app.config import get_settings
from app.core import batch_journal
from app.core.auxiliary_inventory import is_ignorable_junk_or_scrape_temp
from app.core.directory_merge import _directory_inventory_snapshot
from app.core.episode_parser import is_subtitle_file, is_video_file
from app.core.season_classifier import TERMINAL_STATUSES, build_work_key, get_record_work_main_category
from app.core.source_cleanup_assets import checked_listing
from app.database import get_db
from app.models.gap_fill import GapFillEpisode
from app.models.operation import OperationLog
from app.models.season import SeasonRecord
from app.models.task import Task
from app.services.gap_fill_tracker import (
    IN_FLIGHT_RECONCILE_STATES,
    compute_season_gap_fill_view,
    refresh_task_summary,
)
from app.services.source_presence import record_source_absent, source_entry

router = APIRouter()
log = logging.getLogger(__name__)
_BATCH_LOCKS = {}

_SAFE_SHOW_ROOT_EXTS = {
    ".nfo", ".jpg", ".jpeg", ".png", ".webp", ".avif", ".tbn", ".svg", ".gif", ".bmp",
    ".xml", ".txt", ".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx",
}
_INACTIVE_SHOW_SEASON_STATUSES = {"source_absent", "archived", "cleaned_redundant"}


class PreviewRequest(BaseModel):
    season_record_id: str


class ExecuteRequest(PreviewRequest):
    preview_token: str
    confirm_abandon: bool = False


class BatchPreviewRequest(BaseModel):
    task_id: str
    season_record_ids: list[str] = Field(min_length=1, max_length=100)


class BatchExecuteRequest(BaseModel):
    preview_token: str
    confirm_abandon: bool = False


def _has_running_loop() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


def _is_safe_show_root_companion(item: dict) -> bool:
    """判断剧集根目录下除待删季之外的条目是否仅为纯刮削伴生文件或系统隐藏垃圾（零子目录、零视频、零 STRM）。"""
    if item.get("isDirectory"):
        return False
    name = str(item.get("name") or "").strip()
    if not name or is_video_file(name) or name.lower().endswith(".strm"):
        return False
    if is_ignorable_junk_or_scrape_temp(name):
        return True
    ext = posixpath.splitext(name.lower())[1]
    return ext in _SAFE_SHOW_ROOT_EXTS


async def _inspect_show_scope(db, cd2, records, *, seasons_present):
    """由同剧全部已选季与剧根的真实内容生成可复核的删除范围。"""
    rec = records[0]
    settings = get_settings()
    root = posixpath.normpath(settings.source_root or "").rstrip("/")
    archive = posixpath.normpath(settings.archive_root or "").rstrip("/")
    show_path = posixpath.normpath(rec.show_path or "")
    task = await db.get(Task, rec.task_id)
    task_source_path = posixpath.normpath(task.source_path) if (task and task.source_path) else ""

    paths = sorted(posixpath.normpath(r.season_path) for r in records)
    ids = sorted(r.id for r in records)
    if (not root or not show_path.startswith(root + "/") or show_path == task_source_path
            or any(posixpath.dirname(p) != show_path for p in paths)
            or any(r.task_id != rec.task_id or posixpath.normpath(r.show_path) != show_path for r in records)
            or (archive and (show_path == archive or show_path.startswith(archive + "/")
                             or archive.startswith(show_path + "/")))):
        return None
    other = await db.scalars(select(SeasonRecord.id).where(
        SeasonRecord.show_path == rec.show_path, SeasonRecord.id.not_in(ids),
        SeasonRecord.status.not_in(_INACTIVE_SHOW_SEASON_STATUSES),
    ).limit(1))
    if other.first() is not None:
        return None
    contents = await read_listing(cd2, show_path)
    dirs = {f["path"] for f in contents if f["isDirectory"]}
    files = [f for f in contents if not f["isDirectory"]]
    if dirs != (set(paths) if seasons_present else set()) or not all(_is_safe_show_root_companion(f) for f in files):
        return None
    entry = await source_entry(cd2, show_path, root)
    if not entry or not entry.get("id"):
        return None
    return {"show_path": show_path, "directory_id": str(entry["id"]),
            "season_record_ids": ids, "season_paths": paths, "files": _directory_inventory_snapshot(files),
            "total_size_bytes": sum(int(f.get("size") or 0) for f in files)}


async def require_no_resource(db, rec):
    if rec is None or (await compute_season_gap_fill_view(db, rec)).get('view_bucket') != 'no_resource':
        reject("本季已不属于无合格资源清单，请更新预览；在途、接口失败及未搜索项不参与批量删源")
    related = (await db.scalars(select(SeasonRecord).where(
        SeasonRecord.task_id == rec.task_id,
        SeasonRecord.season_number == rec.season_number,
        SeasonRecord.status.not_in(tuple(TERMINAL_STATUSES)),
    ))).all()
    for other in related:
        if other.id != rec.id and build_work_key(other) == build_work_key(rec):
            if (await compute_season_gap_fill_view(db, other)).get('view_bucket') != 'no_resource':
                reject("同一作品季的其他目录尚未满足无合格资源条件，请更新清单后逐项核对")


async def read_listing(cd2, path):
    listing = await cd2.list_files(path, force_refresh=True)
    if not isinstance(listing, list):
        reject("目录读取未返回完整清单，不能确认删除结果")
    return checked_listing(listing, path)


class _PreviewListings:
    """一次只读批量预览共享剧根和分类目录清单，季内文件逐季读取。"""
    def __init__(self, cd2):
        self.cd2 = cd2
        self.parents = set()
        self.cache = {}

    async def list_files(self, path, *, force_refresh):
        if path not in self.parents:
            return await self.cd2.list_files(path, force_refresh=force_refresh)
        if path not in self.cache:
            self.cache[path] = await read_listing(self.cd2, path)
        return self.cache[path]


async def _verify_deleted_from_parent(cd2, parent_dir: str, deleted_path: str, error_msg: str) -> list[dict]:
    """强读父目录确认目标已消失（兼容 115 / CD2 删后毫秒级父目录缓存短延迟退避）。"""
    listing = await read_listing(cd2, parent_dir)
    if any(posixpath.normpath(x.get("path") or "") == deleted_path for x in listing) and _has_running_loop():
        for delay in (0.4, 0.8, 1.5):
            await asyncio.sleep(delay)
            listing = await read_listing(cd2, parent_dir)
            if not any(posixpath.normpath(x.get("path") or "") == deleted_path for x in listing):
                break
    if any(posixpath.normpath(x.get("path") or "") == deleted_path for x in listing):
        reject(error_msg)
    return listing


async def _refresh_cd2_directories(cd2, *dirs: str) -> None:
    """对受影响的父目录及初检根目录执行 CloudDrive2 强制刷新。"""
    settings = get_settings()
    root = posixpath.normpath(settings.source_root or "").rstrip("/")
    seen: set[str] = set()
    for raw_d in dirs:
        if not raw_d:
            continue
        norm_d = posixpath.normpath(raw_d)
        if norm_d in seen:
            continue
        if root and not (norm_d == root or norm_d.startswith(root + "/")):
            continue
        seen.add(norm_d)
        try:
            await cd2.list_files(norm_d, force_refresh=True)
        except Exception as exc:
            log.warning("刷新 CloudDrive2 目录缓存异常 (%s): %s", norm_d, exc)


def reject(message):
    raise HTTPException(status_code=409, detail=message)


async def _resolve_discard_scope(db, rec, mp_cache=None) -> tuple[str, str]:
    if rec is None:
        reject("季记录已不存在")
    from app.core.inspector import _parse_season_number
    from app.core.season_classifier import get_record_work_context, is_airing_protected
    work = await get_record_work_context(db, rec)
    if work.get("airing_protected") or is_airing_protected(rec):
        reject("本季受连载留源/排期待更新保护，暂不能删除源文件")
    if (work.get("gap_fill_state") or {}).get("review_pending"):
        reject("补缺后复核尚未完成，请先核对入库；暂不开放删除源端")
    main_cat = str(work.get("main_category") or "")
    effective_cat = str(work.get("original_main_category") or main_cat) if main_cat == "held" else main_cat
    if effective_cat not in ("download", "anomaly"):
        reject("单季删源仅适用于缺集待补或异常剧集模块的单季条目")
    task = await db.get(Task, rec.task_id)
    if task and task.status in ("running", "paused", "stopping"):
        reject("当前初检任务尚未结束，请结束后再处理本季")
    settings = get_settings()
    path = posixpath.normpath(rec.season_path or "")
    show = posixpath.normpath(rec.show_path or "")
    root = posixpath.normpath(settings.source_root or "")
    archive = posixpath.normpath(settings.archive_root or "")
    if not settings.source_root or not path.startswith(root.rstrip('/') + '/') or path == root:
        reject("本季目录不在受控源目录内")
    if settings.archive_root and (path == archive or path.startswith(archive.rstrip('/') + '/') or archive.startswith(path + '/')):
        reject("目标位于归档库，禁止删除")
    season_basename = posixpath.basename(path)
    is_valid_season_subdir = (
        bool(re.fullmatch(rf"(?:Season\s*|S)0*{rec.season_number}", season_basename, re.I))
        or _parse_season_number(season_basename) == rec.season_number
    )
    if posixpath.dirname(path) != show or not is_valid_season_subdir:
        reject("仅支持独立的本季目录；平铺整剧或共享目录不能按季整目录删除")
    shared = list((await db.scalars(select(SeasonRecord).where(SeasonRecord.season_path == rec.season_path,
        SeasonRecord.season_number != rec.season_number, SeasonRecord.status != "source_absent"))).all())
    if shared:
        reject("本目录还被其他季引用，禁止删除")
    inflight = list((await db.scalars(select(GapFillEpisode).where(
        GapFillEpisode.season_path == path, GapFillEpisode.state.in_(tuple(IN_FLIGHT_RECONCILE_STATES))))).all())
    if inflight:
        reject("本季仍有在途或提交待确认的补缺任务，请先完成对账")
    if settings.mp_url and settings.mp_token:
        mp = None
        try:
            if mp_cache is not None and 'downloads' in mp_cache:
                downloads = mp_cache['downloads']
            else:
                mp = MoviePilotClient()
                downloads = await mp.get_active_downloads()
                if mp_cache is not None:
                    mp_cache['downloads'] = downloads
            if not isinstance(downloads, list):
                reject("无法核验 MoviePilot 活跃下载状态")
            for dl in downloads:
                tid = str(dl.get('tmdb_id') or dl.get('tmdbid') or '')
                paths = [str(dl.get(k) or '').rstrip('/') for k in ('path','save_path','content_path','target_path')]
                title = str(dl.get('title') or dl.get('name') or '')
                name = re.sub(r'\s*[（(]\d{4}[)）].*$', '', rec.show_name or '').strip()
                overlaps = any(p and (p == path or p.startswith(path+'/') or path.startswith(p+'/')) for p in paths)
                seasons = parse_season_str(dl.get('season_number') or dl.get('season') or dl.get('seasons') or '')
                if seasons and rec.season_number not in seasons and not overlaps:
                    continue
                if (tid and tid == str(rec.tmdb_id)) or overlaps or (name and name in title):
                    reject("MoviePilot 仍有该作品相关下载，请先结束下载并对账")
        except HTTPException:
            raise
        except Exception:
            reject("MoviePilot 下载状态读取失败，暂不能确认删源范围")
        finally:
            if mp is not None:
                await mp.close()
    return path, effective_cat


async def check_scope(db, rec):
    path, _ = await _resolve_discard_scope(db, rec)
    return path


async def inventory(cd2, path):
    snapshots = {}
    pending = [(path, 0)]
    total = 0
    while pending:
        parent, depth = pending.pop()
        if depth > 8:
            reject("目录层级过深，无法完整预览")
        items = await read_listing(cd2, parent)
        snapshots[parent] = _directory_inventory_snapshot(items)
        total += len(items)
        if total > 20000:
            reject("单季目录条目过多，无法在本次预览中完整核验")
        for item in items:
            if item.get('isDirectory'):
                pending.append((item['path'], depth+1))
    return snapshots


@router.post('/discard-source-season/preview')
async def preview(body: PreviewRequest, db=Depends(get_db)):
    rec = await db.get(SeasonRecord, body.season_record_id)
    cd2 = CloudDrive2Client()
    try:
        return {'ok': True, 'data': await _preview_season(db, cd2, rec)}
    finally:
        await cd2.close()


async def _preview_season(db, cd2, rec, *, batch_token=None, mp_cache=None):
    path, effective_cat = await _resolve_discard_scope(db, rec, mp_cache=mp_cache)
    show_path = posixpath.normpath(rec.show_path or "")
    task_obj = await db.get(Task, rec.task_id)
    task_source_path = posixpath.normpath(task_obj.source_path) if (task_obj and task_obj.source_path) else ""
    target = await source_entry(cd2, path, get_settings().source_root)
    snapshot = await inventory(cd2, path) if target is not None else {}
    show_scope = (await _inspect_show_scope(db, cd2, [rec], seasons_present=True)
                  if target is not None and batch_token is None else None)
    will_del_show = show_scope is not None
    show_other_files = show_scope['files'] if show_scope else []

    token = 'plan_rec_' + uuid4().hex[:12]
    batch_journal.save(token, {
        'kind': 'discard_source_season',
        'task_id': rec.task_id,
        'season_record_id': rec.id,
        'source_category': effective_cat,
        'path': path,
        'show_path': show_path,
        'task_source_path': task_source_path,
        'will_delete_show_dir': will_del_show,
        'show_scope': show_scope,
        'batch_token': batch_token,
        'require_no_resource': batch_token is not None,
        'snapshot': snapshot,
        'directory_id': str((target or {}).get('id') or ''),
        'source_absent': target is None,
        'created_at': datetime.now(timezone.utc).isoformat(),
        'state': 'previewed',
    })

    season_files = [f for items in snapshot.values() for f in items if not f['isDirectory']]
    all_files = season_files + [
        {'name': str(f.get('name') or ''), 'path': posixpath.normpath(f.get('path') or ''), 'size': int(f.get('size') or 0)}
        for f in show_other_files
    ]
    size = sum(int(f.get('size') or 0) for f in all_files)
    videos = sum(is_video_file(f['name']) for f in all_files)
    subs = sum(is_subtitle_file(f['name']) for f in all_files)
    target_delete_path = show_path if will_del_show else path
    try:
        raw_eps = json.loads(rec.recognized_episodes_json or '[]')
        episodes_display = [f'E{int(ep):02d}' for ep in sorted({int(x) for x in raw_eps if str(x).isdigit() and int(x) > 0})]
    except Exception:
        episodes_display = []

    is_anomaly = effective_cat == 'anomaly'
    lead_warn = (
        '将在源端物理删除此目录内全部视频、字幕及附件（不代表这些内容已有归档副本，绝不触碰归档成品库）。'
        if is_anomaly
        else '这是主动放弃本季补缺；将删除此目录内全部视频、不同版本、字幕及附件，不代表这些内容已有归档副本。'
    )
    if target is None:
        warnings = ['原源目录已不存在；确认后仅更新条目，不执行删除，也不代表归档完成。']
    elif will_del_show:
        warnings = [
            lead_warn,
            f'检测到该剧集已无其他需保留季，确认后将一并删除剧集目录【{show_path}】并在目录【{task_source_path or posixpath.dirname(show_path)}】执行 CloudDrive2 刷新。',
        ]
    else:
        warnings = [
            lead_warn,
            '此季清单仅包含本季目录及其文件。剧集外层的收尾范围以确认清单单独列出的目录为准。',
        ]

    return {
        'preview_token': token,
        'source_category': effective_cat,
        'season_path': path,
        'show_path': show_path,
        'task_source_path': task_source_path,
        'target_delete_path': target_delete_path,
        'will_delete_show_dir': will_del_show,
        'has_active_mp_downloads': False,
        'source_absent': target is None,
        'episodes': episodes_display,
        'file_stats': {
            'video_count': videos,
            'sub_count': subs,
            'other_count': len(all_files) - videos - subs,
            'total_size_display': f'{size / 1024**3:.2f} GiB',
        },
        'warnings': warnings,
        'files': [{'path': f['path'], 'size': int(f.get('size') or 0)} for f in all_files],
    }


@router.post('/discard-source-season')
async def execute(body: ExecuteRequest, db=Depends(get_db)):
    return await _execute_season(body, db)


async def _clean_planned_show(db, cd2, records, scope):
    """在首次剧根写入之前，重新核实已授权目录的身份、成员和附件集合。"""
    path = scope['show_path']
    result = {'show_path': path, 'ok': False, 'deleted': False}
    try:
        if await _inspect_show_scope(db, cd2, records, seasons_present=False) != scope:
            return {**result, 'message': '剧集目录或附件已变化，保留外层，请重新核对。'}
        response = await cd2.delete_file(path)
        if isinstance(response, dict) and response.get('success') is False:
            return {**result, 'message': '云盘未确认剧集目录删除，请核对源目录。'}
        await _verify_deleted_from_parent(cd2, posixpath.dirname(path), path, '剧集目录尚未核实移除')
    except Exception:
        log.exception('剧集外层清理结果待核实：%s', path)
        return {**result, 'message': '剧集外层清理结果待核实，请核对源目录。'}
    return {**result, 'ok': True, 'deleted': True, 'message': '已核实剧集外层和预览内附件移除。'}


async def _execute_season(body, db, *, batch_token=None):
    if not body.confirm_abandon:
        reject("尚未明确确认删除本季源目录")
    plan = batch_journal.load(body.preview_token)
    if not plan or plan.get('kind') != 'discard_source_season' or plan.get('season_record_id') != body.season_record_id:
        reject("未找到本季有效删除预览")
    if plan.get('batch_token') != batch_token:
        reject("本季预览属于其他批次，请从原确认清单执行")
    if plan.get('state') == 'completed':
        return plan.get('result') or {'ok': True, 'message': '本季已有完成回执'}
    if plan.get('will_delete_show_dir') and not plan.get('show_scope'):
        reject("旧预览缺少剧根身份与附件清单，请重新预览")
    if plan.get('state') not in ('previewed', 'deleting'):
        reject("本季计划状态待核实，请重新预览")
    from app.api.archive import _RECOMMENDED_TASK_LOCKS
    lock = _RECOMMENDED_TASK_LOCKS.setdefault(plan['task_id'], asyncio.Lock())
    if lock.locked():
        reject("当前任务正在执行其他处理，请完成后再删除本季")
    async with lock:
        rec = await db.get(SeasonRecord, body.season_record_id)
        path, effective_cat = await _resolve_discard_scope(db, rec)
        is_anomaly_discard = plan.get('source_category') == 'anomaly' or effective_cat == 'anomaly'
        if plan.get('require_no_resource'):
            await require_no_resource(db, rec)
        if path != plan['path'] or rec.task_id != plan['task_id']:
            reject("本季目录已变化，请重新预览")
        if (datetime.now(timezone.utc)-datetime.fromisoformat(plan['created_at'])).total_seconds() > 1800 and plan.get('state') == 'previewed':
            reject("删除预览已过期，请重新预览")
        cd2 = CloudDrive2Client()
        try:
            parent = posixpath.dirname(path)
            root = get_settings().source_root
            target = await source_entry(cd2, path, root)
            if target is None:
                await record_source_absent(db, rec, show_absent=await source_entry(cd2, rec.show_path, root) is None)
                await refresh_task_summary(rec.task_id, db)
                await db.commit()
                plan['state'] = 'completed'
                plan['result'] = {'ok': True, 'season_deleted': False, 'deleted_show_dir': False,
                                  'message': '已核实源目录不存在并移出待办，未再次执行删除'}
                batch_journal.save(body.preview_token, plan)
                return plan['result']
            if plan.get('source_absent'):
                reject('源目录重新出现，请重新预览；不能按不存在的快照删除')
            if plan.get('state') == 'deleting' and target is not None:
                reject("上次删除未完成对账；目录仍存在，请重新预览，不能重复套用旧删除请求")

            if plan.get('state') == 'previewed':
                if target is None or (plan.get('directory_id') and str(target.get('id') or '') != plan['directory_id']):
                    reject("本季目录已消失或被替换，请重新预览")
                if await inventory(cd2, path) != plan['snapshot']:
                    reject("本季文件在预览后发生变化，请重新预览")
                if plan.get('show_scope'):
                    if await _inspect_show_scope(db, cd2, [rec], seasons_present=True) != plan['show_scope']:
                        reject("剧集目录在预览后发生变化，请重新预览")
                plan['state'] = 'deleting'
                batch_journal.save(body.preview_token, plan)
                result = await cd2.delete_file(path)
                if isinstance(result, dict) and result.get('success') is False:
                    reject("云盘未完成删除，请核对执行结果")
                await _verify_deleted_from_parent(cd2, parent, path, "删除后仍看到本季目录，尚未通过核验")

            rec.status = 'source_absent'
            rec.local_episode_count = 0
            rec.recognized_episodes_json = '[]'
            rec.duplicate_episodes_json = '[]'

            norm_show_path = parent
            task_source_path = plan.get('task_source_path') or ''
            root_result = await _clean_planned_show(db, cd2, [rec], plan['show_scope']) if plan.get('show_scope') else None
            deleted_show_dir = bool(root_result and root_result['deleted'])
            refreshed_parent = posixpath.dirname(parent) if deleted_show_dir else parent
            if task_source_path and task_source_path != refreshed_parent:
                await _refresh_cd2_directories(cd2, task_source_path)

            ev = json.loads(rec.evidence_json or '{}')
            ev['source_presence'] = {
                'state': 'absent',
                'path': path,
                'show_absent': deleted_show_dir,
                'checked_at': datetime.now(timezone.utc).isoformat(),
                'media_operation': True,
            }
            rec.evidence_json = json.dumps(ev, ensure_ascii=False)
            if is_anomaly_discard:
                if deleted_show_dir:
                    rec.status_detail = f'用户手动复核确认删除源端，该剧集已无其他需保留季，已一并删除剧集目录 ({norm_show_path}) 并刷新 CD2'
                    done_msg = '已删除本季及剧集源目录，并完成 CloudDrive2 目录刷新'
                else:
                    rec.status_detail = '用户手动复核确认删除本季源目录；剧集外层未确认移除'
                    done_msg = '已删除本季源目录并刷新父目录'
            else:
                if deleted_show_dir:
                    rec.status_detail = f'用户主动放弃补缺，该剧集已无其他需保留季，已一并删除剧集目录 ({norm_show_path}) 并刷新 CD2'
                    done_msg = '已删除本季及剧集目录，并完成 CloudDrive2 目录刷新'
                else:
                    rec.status_detail = '用户主动放弃补缺并删除本季源目录；剧集外层未确认移除'
                    done_msg = '已删除本季源目录并刷新父目录，本季标记为主动放弃补缺'

            reason_code = 'manual_review_deleted' if is_anomaly_discard else 'user_abandoned_deleted'
            reason_text = '用户手动复核确认删除本季源目录' if is_anomaly_discard else '用户主动放弃补缺并删除本季源目录'
            rows = list((await db.scalars(select(GapFillEpisode).where(GapFillEpisode.season_path == path))).all())
            for row in rows:
                if row.state not in ('completed', 'archived'):
                    row.state = 'cancelled_or_failed'
                    row.outcome_code = reason_code
                    row.reason = reason_text
            db.add(OperationLog(
                task_id=rec.task_id,
                season_record_id=rec.id,
                action='discard_source_season',
                status='completed',
                detail_json=json.dumps({
                    'path': path,
                    'show_path': norm_show_path,
                    'deleted_show_dir': deleted_show_dir,
                    'show_root_result': root_result,
                    'preview_token': body.preview_token,
                    'source_category': effective_cat,
                    'reason': reason_code,
                    'verification_passed': True,
                }, ensure_ascii=False),
            ))
            await refresh_task_summary(rec.task_id, db)
            await db.commit()
            plan['state'] = 'completed'
            if root_result and not root_result['ok']:
                done_msg = '本季源目录已删除。' + root_result['message']
            plan['result'] = {'ok': root_result is None or root_result['ok'], 'season_deleted': True,
                              'deleted_show_dir': deleted_show_dir, 'message': done_msg}
            batch_journal.save(body.preview_token, plan)
            return plan['result']
        finally:
            await cd2.close()


@router.post('/discard-source-batch/preview')
async def preview_batch(body: BatchPreviewRequest, db=Depends(get_db)):
    """先逐季核验，再按整批选中范围单列可清理的剧根及附件。"""
    token = 'plan_rec_' + uuid4().hex[:12]
    client = CloudDrive2Client()
    try:
        return await _preview_batch_items(db, _PreviewListings(client), token, body)
    finally:
        await client.close()


async def _preview_batch_items(db, cd2, token, body):
    items, blocked, paths = [], [], set()
    groups = {}
    mp_cache = {}
    for record_id in dict.fromkeys(body.season_record_ids):
        label = record_id
        try:
            rec = await db.get(SeasonRecord, record_id)
            if rec is None or rec.task_id != body.task_id:
                reject("季记录不属于所选任务")
            label = f'{rec.show_name} S{rec.season_number:02d}'
            await require_no_resource(db, rec)
            path = posixpath.normpath(rec.season_path or '')
            if path in paths:
                reject("同一物理季目录已纳入预览，不能重复删除")
            parent = posixpath.dirname(path)
            cd2.parents.update((parent, posixpath.dirname(parent)))
            data = await _preview_season(db, cd2, rec, batch_token=token, mp_cache=mp_cache)
            items.append({'season_record_id': record_id, 'title': label, **data})
            paths.add(path)
            if not data['source_absent']:
                groups.setdefault(parent, []).append(record_id)
        except HTTPException as exc:
            blocked.append({'season_record_id': record_id, 'title': label, 'error': exc.detail})
        except Exception:
            await db.rollback()
            log.exception('批量删源预览失败')
            blocked.append({'season_record_id': record_id, 'title': label, 'error': '读取或核验失败，本季未纳入删除范围'})
    show_roots, root_notes = [], []
    for show_path, ids in groups.items():
        try:
            records = [await db.get(SeasonRecord, rid) for rid in ids]
            scope = await _inspect_show_scope(db, cd2, records, seasons_present=True)
            if scope:
                show_roots.append(scope)
        except Exception:
            await db.rollback()
            log.exception('批量剧根预览未完成：%s', show_path)
            root_notes.append(f'{show_path} 无法核验，本批仅处理列出的季目录。')
    batch_journal.save(token, {'kind': 'discard_source_batch', 'task_id': body.task_id,
        'state': 'previewed', 'items': [{'season_record_id': x['season_record_id'],
            'title': x['title'], 'preview_token': x['preview_token']} for x in items],
        'blocked': blocked, 'results': [], 'show_roots': show_roots, 'show_root_results': [],
        'created_at': datetime.now(timezone.utc).isoformat()})
    return {'ok': True, 'preview_token': token, 'items': items, 'blocked': blocked,
            'show_roots': show_roots, 'show_root_notes': root_notes,
            'message': f'可执行 {len(items)} 季，另含 {len(show_roots)} 个剧集外层目录，未纳入 {len(blocked)} 季。'}


@router.get('/discard-source-batch/{token}')
async def batch_status(token: str):
    plan = batch_journal.load(token)
    if not plan or plan.get('kind') != 'discard_source_batch':
        reject('未找到批量删源预览')
    state = plan['state']
    lock = _BATCH_LOCKS.get(token)
    if state == 'running' and not (lock and lock.locked()):
        state = 'needs_repreview'
    return {'state': state, 'results': plan.get('results', []), 'blocked': plan.get('blocked', []),
            'show_root_results': plan.get('show_root_results', []),
            'total': len(plan['items']), 'result': plan.get('result')}


async def _finish_batch_show(db, plan, scope):
    path = scope['show_path']
    skipped = {'show_path': path, 'ok': False, 'deleted': False}
    completed = {r['season_record_id'] for r in plan['results'] if r['ok'] and r.get('season_deleted')}
    if not set(scope['season_record_ids']).issubset(completed):
        return {**skipped, 'message': '本剧仍有季未确认完成删除，保留剧集外层。'}
    from app.api.archive import _RECOMMENDED_TASK_LOCKS
    lock = _RECOMMENDED_TASK_LOCKS.setdefault(plan['task_id'], asyncio.Lock())
    if lock.locked():
        return {**skipped, 'message': '任务正在处理其他操作，保留剧集外层。'}
    async with lock:
        task = await db.get(Task, plan['task_id'])
        records = [await db.get(SeasonRecord, rid) for rid in scope['season_record_ids']]
        if (not task or task.status in ('running', 'paused', 'stopping')
                or any(not r or r.task_id != task.id or r.status != 'source_absent' for r in records)):
            return {**skipped, 'message': '季记录或初检任务状态已变化，保留剧集外层。'}
        cd2 = CloudDrive2Client()
        try:
            result = await _clean_planned_show(db, cd2, records, scope)
            if result['deleted']:
                for rec in records:
                    evidence = json.loads(rec.evidence_json or '{}')
                    presence = evidence.setdefault('source_presence', {})
                    presence['show_absent'] = True
                    rec.evidence_json = json.dumps(evidence, ensure_ascii=False)
                    rec.status_detail = '本季及批量预览列出的剧集外层目录均已核实移除'
                if task.source_path and posixpath.normpath(task.source_path) != posixpath.dirname(path):
                    await _refresh_cd2_directories(cd2, task.source_path)
                db.add(OperationLog(task_id=task.id, action='discard_source_show_root', status='completed',
                                    detail_json=json.dumps(scope, ensure_ascii=False)))
                await refresh_task_summary(task.id, db)
                await db.commit()
            return result
        finally:
            await cd2.close()


@router.post('/discard-source-batch/execute')
async def execute_batch(body: BatchExecuteRequest, db=Depends(get_db)):
    if not body.confirm_abandon:
        reject('尚未明确确认放弃所选季补缺并删除源端')
    async with _claim_batch(body.preview_token):
        plan = batch_journal.load(body.preview_token)
        if not plan or plan.get('kind') != 'discard_source_batch':
            reject('未找到有效批量预览')
        if plan['state'] == 'completed':
            return plan['result']
        if 'show_roots' not in plan:
            reject('请更新旧批次预览，确认本次季目录和剧集外层范围')
        if plan['state'] != 'previewed':
            reject('上次执行尚未完成对账，请查看回执并重新预览剩余项，不能重发整批')
        if not plan['items']:
            reject('本次没有通过预览的可删除季')
        if (datetime.now(timezone.utc) - datetime.fromisoformat(plan['created_at'])).total_seconds() > 1800:
            reject('批量预览已过期，请重新预览')
        plan['state'] = 'running'
        batch_journal.save(body.preview_token, plan)
        for item in plan['items']:
            try:
                response = await _execute_season(ExecuteRequest(season_record_id=item['season_record_id'],
                    preview_token=item['preview_token'], confirm_abandon=True), db, batch_token=body.preview_token)
                result = {**item, 'ok': bool(response.get('ok')), 'season_deleted': bool(response.get('season_deleted')),
                          'message': response.get('message', '')}
            except HTTPException as exc:
                await db.rollback()
                result = {**item, 'ok': False, 'message': exc.detail}
            except Exception:
                await db.rollback()
                log.exception('批量删源单季执行异常')
                result = {**item, 'ok': False, 'message': '执行结果未确认，请核对本季回执；未自动重试'}
            plan['results'].append(result)
            batch_journal.save(body.preview_token, plan)
        for scope in plan['show_roots']:
            try:
                root_result = await _finish_batch_show(db, plan, scope)
            except Exception:
                await db.rollback()
                log.exception('批量剧根收尾异常：%s', scope['show_path'])
                root_result = {'show_path': scope['show_path'], 'ok': False, 'deleted': False,
                               'message': '剧集外层清理结果待核实，请核对源目录。'}
            plan['show_root_results'].append(root_result)
            batch_journal.save(body.preview_token, plan)
        completed = sum(bool(x['ok']) for x in plan['results'])
        failed = len(plan['results']) - completed
        roots_done = sum(bool(r['deleted']) for r in plan['show_root_results'])
        roots_total = len(plan['show_roots'])
        plan['state'] = 'completed'
        plan['result'] = {'ok': failed == 0 and not plan['blocked'] and roots_done == roots_total, 'completed': completed,
            'failed': failed, 'blocked': len(plan['blocked']), 'results': plan['results'],
            'show_root_results': plan['show_root_results'],
            'message': f'本轮结束：处理完成 {completed} 季、未完成 {failed} 季、未纳入 {len(plan["blocked"])} 季，剧集外层已核实移除 {roots_done}/{roots_total} 个'}
        batch_journal.save(body.preview_token, plan)
        return plan['result']


@asynccontextmanager
async def _claim_batch(token):
    lock = _BATCH_LOCKS.setdefault(token, asyncio.Lock())
    if lock.locked():
        reject('该批次正在执行，请查看回执，不要重复提交')
    try:
        async with lock:
            yield
    finally:
        _BATCH_LOCKS.pop(token, None)
