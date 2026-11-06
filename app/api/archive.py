"""归档与清理端点 — 真实 CD2 文件操作。"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.season import SeasonRecord
from app.models.operation import OperationLog
from app.schemas.common import StatusResponse
from app.config import get_settings
from app.clients.clouddrive2 import CloudDrive2Client
from app.core.episode_parser import is_subtitle_file

router = APIRouter()
log = logging.getLogger("mediaflow.archive")


class _ArchiveRequest(BaseModel):
    season_record_ids: list[str]


@router.post("/execute", response_model=StatusResponse)
async def execute_archive(body: _ArchiveRequest, db: AsyncSession = Depends(get_db)) -> StatusResponse:
    """执行归档 — 将选中的剧季移动到归档目录。

    规则：
    - 按季移动（不是整部剧一起移动）
    - tvshow.nfo、剧集根目录的海报等共享资源不移动
    - 自动创建归档目标目录
    """
    if not body.season_record_ids:
        return StatusResponse(ok=False, message="未选择任何项目")

    settings = get_settings()
    if not settings.archive_root:
        return StatusResponse(ok=False, message="未配置归档目录 (MF_ARCHIVE_ROOT)")

    # 查询选中的 SeasonRecord
    stmt = select(SeasonRecord).where(SeasonRecord.id.in_(body.season_record_ids))
    result = await db.execute(stmt)
    records = list(result.scalars().all())

    if not records:
        return StatusResponse(ok=False, message="未找到匹配的季度记录")

    cd2 = CloudDrive2Client()
    success_count = 0
    errors: list[str] = []

    try:
        for rec in records:
            if rec.status != "archive_ready":
                errors.append(f"{rec.show_name} S{rec.season_number:02d}: 状态为 {rec.status}，跳过")
                continue

            source_season_path = rec.season_path
            archive_target = rec.archive_target_path

            if not archive_target:
                # 动态计算归档路径
                source_root = settings.source_root.rstrip("/")
                if source_season_path.startswith(source_root):
                    relative = source_season_path[len(source_root):]
                    archive_target = settings.archive_root.rstrip("/") + relative
                else:
                    errors.append(f"{rec.show_name} S{rec.season_number:02d}: 无法计算归档路径")
                    continue

            # 归档目标的父目录 = 剧集级目录
            target_parent = archive_target.rsplit("/", 1)[0] if "/" in archive_target else archive_target

            try:
                # 确保目标父目录存在
                await cd2.mkdir(target_parent)
                log.info("归档: %s → %s", source_season_path, target_parent)

                # 移动 Season 目录到归档
                move_result = await cd2.move_file(source_season_path, target_parent)
                if move_result.get("success", True):
                    success_count += 1
                    rec.status = "archived"
                    rec.archive_target_path = archive_target

                    # 记录操作日志
                    op_log = OperationLog(
                        task_id=rec.task_id,
                        season_record_id=rec.id,
                        action="archive",
                        status="completed",
                        detail_json=json.dumps({
                            "show": rec.show_name,
                            "season": rec.season_number,
                            "source": source_season_path,
                            "target": archive_target,
                        }),
                    )
                    db.add(op_log)
                else:
                    err_msg = move_result.get("errorMessage", "未知错误")
                    errors.append(f"{rec.show_name} S{rec.season_number:02d}: {err_msg}")

            except Exception as e:
                errors.append(f"{rec.show_name} S{rec.season_number:02d}: {str(e)[:200]}")
                log.error("归档 %s 失败: %s", source_season_path, e)

        await db.commit()

    finally:
        await cd2.close()

    msg = f"归档完成：{success_count}/{len(records)} 季成功"
    if errors:
        msg += f"，{len(errors)} 处失败"
        log.warning("归档错误: %s", errors)

    return StatusResponse(ok=success_count > 0, message=msg)


@router.post("/clean", response_model=StatusResponse)
async def clean_duplicates(body: _ArchiveRequest, db: AsyncSession = Depends(get_db)) -> StatusResponse:
    """清理重复文件 — 保留最优版本，删除多余副本。

    规则：
    - 字幕文件 (.srt, .ass 等) 永远不删除
    - 优先保留：4K > 1080p > 720p，HEVC > x264，HDR > SDR，体积更大者
    - 删除操作进 CD2 回收站（可恢复）
    """
    if not body.season_record_ids:
        return StatusResponse(ok=False, message="未选择任何项目")

    stmt = select(SeasonRecord).where(SeasonRecord.id.in_(body.season_record_ids))
    result = await db.execute(stmt)
    records = list(result.scalars().all())

    if not records:
        return StatusResponse(ok=False, message="未找到匹配的季度记录")

    cd2 = CloudDrive2Client()
    total_deleted = 0
    errors: list[str] = []

    try:
        for rec in records:
            dup_json = rec.duplicate_episodes_json
            if not dup_json:
                continue

            duplicates = json.loads(dup_json)
            if not duplicates:
                continue

            # 获取该 Season 目录下所有文件，找出重复集的文件
            try:
                all_files = await cd2.list_files(rec.season_path)
            except Exception as e:
                errors.append(f"{rec.show_name} S{rec.season_number:02d}: 无法列出文件: {e}")
                continue

            from app.core.episode_parser import parse_episode, is_video_file

            for dup_ep_num in duplicates:
                # 找到该集号的所有视频文件
                candidates: list[dict] = []
                for f in all_files:
                    if f["isDirectory"] or not is_video_file(f["name"]):
                        continue
                    parsed = parse_episode(f["name"], f["path"], f.get("size", 0))
                    if dup_ep_num in parsed.episode_numbers:
                        candidates.append({
                            "file": f,
                            "parsed": parsed,
                        })

                if len(candidates) <= 1:
                    continue

                # 选择最优版本保留，其余删除
                def _quality_score(c: dict) -> int:
                    p = c["parsed"]
                    score = 0
                    res = (p.resolution or "").lower()
                    if "4k" in res or "2160" in res:
                        score += 400
                    elif "1080" in res:
                        score += 300
                    elif "720" in res:
                        score += 200
                    codec = (p.codec or "").upper()
                    if codec in ("HEVC", "H.265", "X265"):
                        score += 50
                    if p.is_hdr:
                        score += 30
                    score += min(p.file_size_bytes // (1024 * 1024), 100)  # 大小加分（封顶 100）
                    return score

                candidates.sort(key=_quality_score, reverse=True)
                to_delete = candidates[1:]  # 保留得分最高的

                for td in to_delete:
                    fpath = td["file"]["path"]
                    fname = td["file"]["name"]

                    # 安全检查：绝不删字幕
                    if is_subtitle_file(fname):
                        continue

                    try:
                        await cd2.delete_file(fpath)
                        total_deleted += 1
                        log.info("清理重复: 删除 %s (E%02d)", fname, dup_ep_num)

                        op_log = OperationLog(
                            task_id=rec.task_id,
                            season_record_id=rec.id,
                            action="clean_duplicate",
                            status="completed",
                            detail_json=json.dumps({
                                "episode": dup_ep_num,
                                "filename": fname,
                                "filepath": fpath,
                                "reason": "duplicate",
                            }),
                        )
                        db.add(op_log)
                    except Exception as e:
                        errors.append(f"删除 {fname} 失败: {str(e)[:100]}")

        await db.commit()

    finally:
        await cd2.close()

    msg = f"清理完成：删除 {total_deleted} 个重复文件"
    if errors:
        msg += f"，{len(errors)} 处失败"

    return StatusResponse(ok=True, message=msg)
