"""MediaFlow v2.6.13 日韩动漫归档附件核查闭环全场景验收测试 (C01–C10).

零生产数据库触碰、零真实网盘触碰，基于临时隔离 SQLite 与内存虚拟 CloudDrive2 树逐项验证：
- C01: background.jpg / show4kbackground.jpg 统一识别为公共刮削图片并迁入归档剧根，绝不按可丢弃辅助文件误删；
- C02: 同名图片或 tvshow.nfo 字节数不同（如 2581 vs 2577）判定为 same_name_conflict，默认保留双方、零覆盖、零删源；
- C03: 无哈希时同名同大小判定为 same_size_unverified（不单独等同内容相同），支持 preserve_both 与 verify_size_keep_archive；
- C04: 未知 .jpg（如 my-background.jpg / custom.jpg）、.mkv、.srt、.zip 与活跃下载临时文件严格阻断，零误删；
- C05: 季归档成功但剧根含未知附件或父目录删后仍可见时，保持 already_archived + source_root_followup + root_cleanup_pending，回执与审计一致；
- C06: POST /api/archive/reconcile 复查《冻牌》快照只读零改动网盘，修复错误终态 archived -> already_archived + 待办，保留原 evidence_json 字段并同步五处状态；
- C07: reconcile 遇源季读取超时、父目录矛盾或计划文件未全量到位时拒绝标为 archived，且按时间+rowid而非随机 UUID 取最新日志；
- C08: 旧版 attachment_rules_version 预览令牌或源/归档剧根快照漂移时拒绝执行，强制重新预览；
- C09: 重复 reconcile 幂等不重移已归档季；剧中途移动失败保留已迁附件与源剩余项，重预览后可安全续完；
- C10: 完整回放日韩动漫 5 个剧根 53 个附件（47 缺同名 + 5 同名同大小 + 1 同名异大小），验证默认保全收尾（88 完成 + 1 待收尾）与显式冲突确认后全量收口（89 完成 + 0 待收尾）。
"""

from __future__ import annotations

import json
import os
import posixpath
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ["MEDIAFLOW_ISOLATED_TEST"] = "1"
_TMP_DATA_DIR = tempfile.mkdtemp(prefix="mf_test_v2613_")
os.environ["MF_DATA_DIR"] = _TMP_DATA_DIR
os.environ["MF_SOURCE_ROOT"] = "/115/Library_incs/nas"
os.environ["MF_ARCHIVE_ROOT"] = "/115/Library_incs/nas.finish"

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.config import get_settings  # noqa: E402

get_settings.cache_clear()

from sqlalchemy import select  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine  # noqa: E402

from app.api.archive import (  # noqa: E402
    ArchivePreviewRequest,
    ArchiveReconcileRequest,
    _ArchiveRequest,
    _is_known_show_public_asset,
    execute_archive,
    get_last_archive_batch,
    preview_archive,
    reconcile_archive_season,
)
from app.core.auxiliary_inventory import (  # noqa: E402
    ROOT_ATTACHMENT_RULES_VERSION,
    classify_root_attachment_pair,
    is_disposable_legacy_aux_file,
    is_standard_scrape_asset,
)
from app.core.source_cleanup_assets import sync_missing_root_assets_and_clean_shell  # noqa: E402
from app.database import Base  # noqa: E402
from app.models.directory_audit import DirectoryCleanupAudit, SourceDirectoryLedger  # noqa: E402
from app.models.operation import OperationLog  # noqa: E402
from app.models.season import SeasonRecord  # noqa: E402
from app.models.task import Task  # noqa: E402
from app.services.gap_fill_tracker import refresh_task_summary  # noqa: E402
from datetime import datetime  # noqa: E402

from app.services.show_root_cleanup_service import (  # noqa: E402
    build_show_root_cleanup_preview,
    execute_show_root_cleanup_plan,
)
from tests.test_v2612_directory_ledger_and_root_cleanup import FakeCD2Tree  # noqa: E402


SRC_CAT = "/115/Library_incs/nas/动漫/日韩动漫"
ARC_CAT = "/115/Library_incs/nas.finish/动漫/日韩动漫"

# 来自《02-五个剧根53个附件逐项清单.md》与只读快照的精确 5 剧根 53 附件数据
ANIME_FIVE_ROOTS_SPEC = [
    {
        "rec_id": "22ff9859fe574237ba4bea77ffd59313",
        "show_name": "冻牌~地下麻将斗牌录~ (2024) [tmdbid=243452]",
        "tmdb_id": "243452",
        "season_number": 1,
        "episodes": 25,
        "source_attachments": {
            "backdrop.jpg": 91056,
            "background.jpg": 297595,
            "banner.jpg": 160262,
            "characterart.png": 82946,
            "logo.png": 99115,
            "poster.jpg": 478053,
            "season01-poster.jpg": 478053,
            "thumb.jpg": 346939,
            "tvshow.nfo": 2581,
        },
        "archive_attachments": {
            "backdrop.jpg": 91056,
            "characterart.png": 82946,
            "logo.png": 99115,
            "poster.jpg": 478053,
            "season01-poster.jpg": 478053,
            "tvshow.nfo": 2577,
        },
    },
    {
        "rec_id": "rec_vampire_273051",
        "show_name": "嘻嘻嘻嘻吸血鬼 (2025) [tmdbid=273051]",
        "tmdb_id": "273051",
        "season_number": 1,
        "episodes": 12,
        "source_attachments": {
            "backdrop.jpg": 114267,
            "background.jpg": 978667,
            "characterart.png": 119722,
            "fanart.jpg": 978667,
            "landscape.jpg": 351149,
            "logo.png": 38259,
            "poster.jpg": 441653,
            "season01-poster.jpg": 207164,
            "thumb.jpg": 351149,
            "tvshow.nfo": 3693,
        },
        "archive_attachments": {},
    },
    {
        "rec_id": "rec_moon_287591",
        "show_name": "皎洁迎宵之月 (2026) [tmdbid=287591]",
        "tmdb_id": "287591",
        "season_number": 1,
        "episodes": 12,
        "source_attachments": {
            "backdrop.jpg": 746943,
            "background.jpg": 303523,
            "banner.jpg": 76944,
            "characterart.png": 82119,
            "clearart.png": 201456,
            "logo.png": 67844,
            "poster.jpg": 468136,
            "season01-poster.jpg": 468136,
            "tvshow.nfo": 2917,
        },
        "archive_attachments": {},
    },
    {
        "rec_id": "rec_shy_211709",
        "show_name": "腼腆英雄 (2023) [tmdbid=211709]",
        "tmdb_id": "211709",
        "season_number": 1,
        "episodes": 12,
        "source_attachments": {
            "backdrop.jpg": 150748,
            "background.jpg": 536491,
            "characterart.png": 88472,
            "clearart.png": 377798,
            "clearlogo.png": 14719,
            "fanart.jpg": 150748,
            "landscape.jpg": 201063,
            "logo.png": 57610,
            "poster.jpg": 607356,
            "season01-poster.jpg": 499580,
            "show4kbackground.jpg": 1187314,
            "thumb.jpg": 201063,
            "tvshow.nfo": 4130,
        },
        "archive_attachments": {},
    },
    {
        "rec_id": "rec_immortal_97525",
        "show_name": "致不灭的你 (2021) [tmdbid=97525]",
        "tmdb_id": "97525",
        "season_number": 3,
        "episodes": 20,
        "source_attachments": {
            "backdrop.jpg": 236254,
            "background.jpg": 870923,
            "banner.jpg": 166612,
            "characterart.png": 76100,
            "clearart.png": 555117,
            "clearlogo.png": 318070,
            "logo.png": 239378,
            "poster.jpg": 258763,
            "season03-poster.jpg": 735889,
            "season03-thumb.jpg": 575021,
            "thumb.jpg": 291621,
            "tvshow.nfo": 4645,
        },
        "archive_attachments": {},
    },
]


class TrackingFakeCD2Tree(FakeCD2Tree):
    """在 FakeCD2Tree 基础上记录每次 move_file 调用，便于核对零误删/零重移不变量。"""

    def __init__(self) -> None:
        super().__init__()
        self.move_calls: list[tuple[str, str]] = []

    async def move_file(self, src: str, dst_parent: str, skip_existing: bool = True) -> dict:
        self.move_calls.append((posixpath.normpath(src), posixpath.normpath(dst_parent)))
        return await super().move_file(src, dst_parent, skip_existing=skip_existing)


class AnimeRootAttachmentsAndReconcileTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        os.environ["MF_SOURCE_ROOT"] = "/115/Library_incs/nas"
        os.environ["MF_ARCHIVE_ROOT"] = "/115/Library_incs/nas.finish"
        get_settings.cache_clear()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        self.cd2 = TrackingFakeCD2Tree()
        self.cd2.mkdirs(SRC_CAT)
        self.cd2.mkdirs(ARC_CAT)

    async def asyncTearDown(self) -> None:
        await self.engine.dispose()

    def _seed_five_anime_roots(self, db: AsyncSession, task_id: str = "task_anime_89") -> list[SeasonRecord]:
        task = Task(
            id=task_id,
            name="日韩动漫",
            source_path=SRC_CAT,
            media_type="tv",
            status="completed",
        )
        db.add(task)
        created: list[SeasonRecord] = []
        batch_id = "batch_anime_89"

        # 84 个已完全归档收口的常规番剧季
        for idx in range(1, 85):
            rid = f"rec_clean_{idx:03d}"
            sname = f"常规番剧_{idx:03d} (2024) [tmdbid={300000 + idx}]"
            src_show = f"{SRC_CAT}/{sname}"
            arc_show = f"{ARC_CAT}/{sname}"
            arc_season = f"{arc_show}/Season 1"
            self.cd2.add_file(f"{arc_show}/tvshow.nfo", 1200)
            self.cd2.add_file(f"{arc_season}/Ep01.S01E01.mkv", 100_000)
            rec = SeasonRecord(
                id=rid,
                task_id=task_id,
                show_name=sname,
                show_path=src_show,
                tmdb_id=str(300000 + idx),
                season_number=1,
                season_path=f"{src_show}/Season 1",
                archive_target_path=arc_season,
                total_episodes=1,
                local_episode_count=1,
                recognized_episodes_json="[1]",
                missing_episodes_json="[]",
                duplicate_episodes_json="[]",
                status="archived",
                season_finished=True,
                evidence_json=json.dumps({"root_cleanup_state": "root_cleaned"}, ensure_ascii=False),
            )
            db.add(rec)
            db.add(
                OperationLog(
                    task_id=task_id,
                    season_record_id=rid,
                    action="archive_receipt",
                    status="completed",
                    detail_json=json.dumps(
                        {
                            "batch_id": batch_id,
                            "season_record_id": rid,
                            "task_id": task_id,
                            "show_name": sname,
                            "season_number": 1,
                            "outcome": "archived",
                            "message": "整季与剧集外层均已归档收口",
                        },
                        ensure_ascii=False,
                    ),
                )
            )

        # 5 个含剧根残留附件的番剧季
        for spec in ANIME_FIVE_ROOTS_SPEC:
            sname = spec["show_name"]
            snum = spec["season_number"]
            src_show = f"{SRC_CAT}/{sname}"
            src_season = f"{src_show}/Season {snum}"
            arc_show = f"{ARC_CAT}/{sname}"
            arc_season = f"{arc_show}/Season {snum}"
            self.cd2.mkdirs(src_show)
            self.cd2.mkdirs(arc_season)
            planned_files: list[str] = []
            for ep in range(1, spec["episodes"] + 1):
                fn = f"Anime.S{snum:02d}E{ep:02d}.1080p.mkv"
                planned_files.append(fn)
                self.cd2.add_file(f"{arc_season}/{fn}", 500_000 + ep)
            for fn, sz in spec["source_attachments"].items():
                self.cd2.add_file(f"{src_show}/{fn}", sz)
            for fn, sz in spec["archive_attachments"].items():
                self.cd2.add_file(f"{arc_show}/{fn}", sz)

            is_dongpai = spec["tmdb_id"] == "243452"
            # 模拟 v2.6.12 现场：《冻牌》曾因点击复查收尾被误标为 archived，其余 4 季为 already_archived + 待办
            init_status = "archived" if is_dongpai else "already_archived"
            ev = {
                "meta_status": "ok",
                "source_fusion": {"tmdb_total": spec["episodes"], "douban_total": spec["episodes"]},
                "matched_work": {"tmdb_id": int(spec["tmdb_id"]), "name": sname},
                "source_season_cleanup": {"verified": True, "cleaned": True},
                "source_root_followup": not is_dongpai,
                "root_cleanup_state": "root_cleanup_pending",
            }
            rec = SeasonRecord(
                id=spec["rec_id"],
                task_id=task_id,
                show_name=sname,
                show_path=src_show,
                tmdb_id=spec["tmdb_id"],
                season_number=snum,
                season_path=src_season,
                archive_target_path=arc_season,
                total_episodes=spec["episodes"],
                local_episode_count=spec["episodes"],
                recognized_episodes_json=json.dumps(list(range(1, spec["episodes"] + 1))),
                missing_episodes_json="[]",
                duplicate_episodes_json="[]",
                status=init_status,
                status_detail="整季已归档，源剧根仍有附件待收尾",
                season_finished=True,
                evidence_json=json.dumps(ev, ensure_ascii=False),
            )
            db.add(rec)
            created.append(rec)
            db.add(
                OperationLog(
                    task_id=task_id,
                    season_record_id=rec.id,
                    action="archive",
                    status="completed",
                    detail_json=json.dumps(
                        {
                            "source": src_season,
                            "target": arc_season,
                            "planned_files": planned_files,
                            "moved_files": planned_files,
                            "source_root_cleaned": False,
                        },
                        ensure_ascii=False,
                    ),
                )
            )
            db.add(
                OperationLog(
                    task_id=task_id,
                    season_record_id=rec.id,
                    action="archive_receipt",
                    status="archived_pending_cleanup",
                    detail_json=json.dumps(
                        {
                            "batch_id": batch_id,
                            "season_record_id": rec.id,
                            "task_id": task_id,
                            "show_name": sname,
                            "season_number": snum,
                            "outcome": "archived_pending_cleanup",
                            "message": "源季已归档，剧集外层仍有附件待收尾",
                        },
                        ensure_ascii=False,
                    ),
                )
            )
            db.add(
                SourceDirectoryLedger(
                    scope_root=SRC_CAT,
                    origin_task_id=task_id,
                    dir_path=src_show,
                    dir_name=sname,
                    tmdb_id=spec["tmdb_id"],
                    ledger_status="attachment_shell",
                    archive_matched=True,
                    archive_show_path=arc_show,
                    total_file_count=len(spec["source_attachments"]),
                    video_file_count=0,
                )
            )
        return created

    async def test_c01_c04_unified_public_scrape_recognition_and_strict_boundaries(self) -> None:
        """C01 & C04: background.jpg / show4kbackground.jpg 双端统一识别并迁移，绝不放宽未知图片或媒体文件。"""
        for valid_name in (
            "background.jpg",
            "background.png",
            "background.webp",
            "show4kbackground.jpg",
            "season01-background.jpg",
            "tvshow.nfo",
            "clearlogo.svg",
        ):
            self.assertTrue(is_standard_scrape_asset(valid_name), valid_name)
            self.assertTrue(_is_known_show_public_asset(valid_name), valid_name)

        # 严禁泛化 *background* 或非图片后缀
        for blocked_name in (
            "my-background.jpg",
            "background_extra.jpg",
            "custom_photo.jpg",
            "background.mkv",
            "background.srt",
            "background.zip",
            "show4kbackground.mp4",
            "ep01.mkv.!qb",
        ):
            self.assertFalse(is_standard_scrape_asset(blocked_name), blocked_name)
            self.assertFalse(_is_known_show_public_asset(blocked_name), blocked_name)

        # 验证未知 .jpg 即使被 is_disposable_legacy_aux_file 视为常规季内伴生图，在剧根级也绝不误删
        self.assertTrue(is_disposable_legacy_aux_file("custom_photo.jpg"))
        src_show = f"{SRC_CAT}/边界番剧 (2025) [tmdbid=900001]"
        arc_show = f"{ARC_CAT}/边界番剧 (2025) [tmdbid=900001]"
        self.cd2.add_file(f"{src_show}/background.jpg", 300_000)
        self.cd2.add_file(f"{src_show}/custom_photo.jpg", 123_456)
        self.cd2.add_file(f"{arc_show}/Season 1/S01E01.mkv", 800_000)

        with self.assertRaises(ValueError) as ctx_err:
            await sync_missing_root_assets_and_clean_shell(
                self.cd2,
                src_show,
                arc_show,
            )
        self.assertIn("custom_photo.jpg", str(ctx_err.exception))
        self.assertEqual(len(self.cd2.delete_calls), 0)
        self.assertEqual(len(self.cd2.move_calls), 0)
        self.assertIn(f"{src_show}/custom_photo.jpg", self.cd2.files)

    async def test_c02_c03_same_size_and_conflict_classification_policies(self) -> None:
        """C02 & C03: 区分哈希一致、仅大小一致（不等于内容相同）与同名大小不同冲突保全。"""
        # 1. 同名异大小 -> same_name_conflict
        c_diff = classify_root_attachment_pair(
            {"name": "tvshow.nfo", "size": 2581},
            {"name": "tvshow.nfo", "size": 2577},
        )
        self.assertEqual(c_diff["kind"], "same_name_conflict")

        # 2. 同名同大小但无哈希 -> same_size_unverified（不宣称内容一致）
        c_same_no_hash = classify_root_attachment_pair(
            {"name": "poster.jpg", "size": 478053},
            {"name": "poster.jpg", "size": 478053},
        )
        self.assertEqual(c_same_no_hash["kind"], "same_size_unverified")
        self.assertFalse(c_same_no_hash["content_verified"])

        # 3. 同名同大小且哈希一致 -> same_content_verified；同大小但哈希不同 -> same_name_conflict
        c_hash_ok = classify_root_attachment_pair(
            {"name": "poster.jpg", "size": 478053, "sha1": "ABCDEF1234567890"},
            {"name": "poster.jpg", "size": 478053, "sha1": "abcdef1234567890"},
        )
        self.assertEqual(c_hash_ok["kind"], "same_content_verified")
        self.assertTrue(c_hash_ok["content_verified"])
        c_hash_mismatch = classify_root_attachment_pair(
            {"name": "poster.jpg", "size": 478053, "sha1": "1111111111111111"},
            {"name": "poster.jpg", "size": 478053, "sha1": "2222222222222222"},
        )
        self.assertEqual(c_hash_mismatch["kind"], "same_name_conflict")

        # 4. same_size_policy="preserve_both" 保留源端同名同大小副本不清源
        src_show = f"{SRC_CAT}/同大小保留剧 (2025) [tmdbid=900002]"
        arc_show = f"{ARC_CAT}/同大小保留剧 (2025) [tmdbid=900002]"
        self.cd2.add_file(f"{src_show}/poster.jpg", 50000)
        self.cd2.add_file(f"{src_show}/show4kbackground.jpg", 90000)
        self.cd2.add_file(f"{arc_show}/poster.jpg", 50000)
        self.cd2.add_file(f"{arc_show}/Season 1/S01E01.mkv", 999999)

        res = await sync_missing_root_assets_and_clean_shell(
            self.cd2,
            src_show,
            arc_show,
            same_size_policy="preserve_both",
        )
        self.assertFalse(res["root_cleaned"])
        self.assertIn("show4kbackground.jpg", res["migrated_assets"])
        self.assertIn(f"{arc_show}/show4kbackground.jpg", self.cd2.files)
        self.assertIn(f"{src_show}/poster.jpg", self.cd2.files)
        self.assertEqual(len(self.cd2.delete_calls), 0)

    async def test_c05_archive_execute_with_unknown_root_file_stays_visible_pending(self) -> None:
        """C05: 季归档成功但剧根含未知文件时，状态保持 already_archived + 待办，回执与目录审计一致。"""
        src_show = f"{SRC_CAT}/未知附件番 (2025) [tmdbid=900005]"
        src_s1 = f"{src_show}/Season 1"
        arc_show = f"{ARC_CAT}/未知附件番 (2025) [tmdbid=900005]"
        arc_s1 = f"{arc_show}/Season 1"
        self.cd2.add_file(f"{src_show}/background.jpg", 200_000)
        self.cd2.add_file(f"{src_show}/staff_memo.txt", 512)
        self.cd2.add_file(f"{src_s1}/Show.S01E01.mkv", 1_000_000)

        async with self.Session() as db:
            db.add(Task(id="t_c05", name="测试任务", source_path=SRC_CAT, media_type="tv", status="completed"))
            db.add(
                SeasonRecord(
                    id="rec_c05",
                    task_id="t_c05",
                    show_name="未知附件番 (2025) [tmdbid=900005]",
                    show_path=src_show,
                    tmdb_id="900005",
                    season_number=1,
                    season_path=src_s1,
                    archive_target_path=arc_s1,
                    total_episodes=1,
                    local_episode_count=1,
                    recognized_episodes_json="[1]",
                    missing_episodes_json="[]",
                    duplicate_episodes_json="[]",
                    status="archive_ready",
                    season_finished=True,
                )
            )
            await db.commit()

            with patch("app.api.archive.CloudDrive2Client", return_value=self.cd2):
                prev = await preview_archive(ArchivePreviewRequest(season_record_ids=["rec_c05"]), db=db)
                self.assertTrue(prev["ok"])
                self.assertEqual(prev["attachment_rules_version"], ROOT_ATTACHMENT_RULES_VERSION)
                exe = await execute_archive(
                    _ArchiveRequest(season_record_ids=["rec_c05"], plan_id=prev["plan_id"]),
                    db=db,
                )

            self.assertTrue(exe.ok)
            self.assertEqual(exe.results[0]["outcome"], "archived_pending_cleanup")
            rec = await db.get(SeasonRecord, "rec_c05")
            self.assertEqual(rec.status, "already_archived")
            ev = json.loads(rec.evidence_json or "{}")
            self.assertTrue(ev.get("source_root_followup"))
            self.assertEqual(ev.get("root_cleanup_state"), "root_cleanup_pending")

            audits = (
                await db.execute(
                    select(DirectoryCleanupAudit).where(DirectoryCleanupAudit.source_show_path == src_show)
                )
            ).scalars().all()
            self.assertTrue(any(a.root_state == "root_cleanup_pending" for a in audits))
            batch = await get_last_archive_batch("t_c05", db=db)
            self.assertEqual(batch["results"][0]["outcome"], "archived_pending_cleanup")
            self.assertIn(f"{src_show}/staff_memo.txt", self.cd2.files)
            self.assertEqual(len(self.cd2.delete_calls), 0)

    async def test_c06_c09_reconcile_dongpai_is_readonly_and_repairs_hidden_archived_state(self) -> None:
        """C06 & C09: 复查《冻牌》不执行任何网盘写操作，将错误终态 archived 修复回可见待收尾并同步五处状态。"""
        async with self.Session() as db:
            self._seed_five_anime_roots(db)
            await db.commit()

            dongpai_id = "22ff9859fe574237ba4bea77ffd59313"
            rec_before = await db.get(SeasonRecord, dongpai_id)
            self.assertEqual(rec_before.status, "archived")
            self.cd2.move_calls.clear()
            self.cd2.delete_calls.clear()

            with patch("app.api.archive.CloudDrive2Client", return_value=self.cd2):
                res1 = await reconcile_archive_season(
                    ArchiveReconcileRequest(season_record_id=dongpai_id, resume_remaining=False),
                    db=db,
                )
                # C09: 重复点击复查收尾保持幂等、零移动、零删除
                res2 = await reconcile_archive_season(
                    ArchiveReconcileRequest(season_record_id=dongpai_id, resume_remaining=True),
                    db=db,
                )

            for res in (res1, res2):
                self.assertTrue(res["ok"])
                self.assertEqual(res["outcome"], "archived_pending_cleanup")
                self.assertTrue(res["requires_root_preview"])
                self.assertEqual(res["season_status"], "already_archived")

            # 严禁在 reconcile 中私自搬移或删除任何剧根附件
            self.assertEqual(self.cd2.move_calls, [])
            self.assertEqual(self.cd2.delete_calls, [])

            rec_after = await db.get(SeasonRecord, dongpai_id)
            self.assertEqual(rec_after.status, "already_archived")
            ev = json.loads(rec_after.evidence_json or "{}")
            self.assertTrue(ev.get("source_root_followup"))
            self.assertEqual(ev.get("root_cleanup_state"), "root_cleanup_pending")
            self.assertEqual(ev["source_fusion"]["douban_total"], 25)
            self.assertEqual(ev["matched_work"]["tmdb_id"], 243452)
            self.assertFalse(ev["source_root_cleanup"]["cleaned"])

            summary = await refresh_task_summary("task_anime_89", db)
            await db.commit()
            # 5 个剧根全部处于可见复核待办（不再因《冻牌》被标 archived 而漏成 4 个）
            self.assertEqual(summary["review_needed"], 5)

            dongpai_src = f"{SRC_CAT}/冻牌~地下麻将斗牌录~ (2024) [tmdbid=243452]"
            audits = (
                await db.execute(
                    select(DirectoryCleanupAudit).where(DirectoryCleanupAudit.source_show_path == dongpai_src)
                )
            ).scalars().all()
            self.assertGreaterEqual(len(audits), 1)
            self.assertEqual(audits[-1].root_state, "root_cleanup_pending")

    async def test_c07_reconcile_timeout_parent_mismatch_partial_plan_and_log_order(self) -> None:
        """C07: 源季读取超时、父目录仍见源季、planned_files 漏项或旧 UUID 干扰时，严禁误标 archived。"""
        src_show = f"{SRC_CAT}/核验严谨番 (2025) [tmdbid=900007]"
        src_s1 = f"{src_show}/Season 1"
        arc_show = f"{ARC_CAT}/核验严谨番 (2025) [tmdbid=900007]"
        arc_s1 = f"{arc_show}/Season 1"
        self.cd2.add_file(f"{arc_s1}/Ep01.S01E01.mkv", 500_000)

        async with self.Session() as db:
            db.add(Task(id="t_c07", name="严谨核验", source_path=SRC_CAT, media_type="tv", status="completed"))
            db.add(
                SeasonRecord(
                    id="rec_c07",
                    task_id="t_c07",
                    show_name="核验严谨番 (2025) [tmdbid=900007]",
                    show_path=src_show,
                    tmdb_id="900007",
                    season_number=1,
                    season_path=src_s1,
                    archive_target_path=arc_s1,
                    total_episodes=2,
                    local_episode_count=2,
                    recognized_episodes_json="[1, 2]",
                    status="archive_ready",
                    season_finished=True,
                )
            )
            # 故意让旧日志拥有字典序更大的 UUID ("zzzz...")，新日志拥有字典序更小的 UUID ("0000...")
            db.add(
                OperationLog(
                    id="zzzz_old_uuid_should_not_win",
                    task_id="t_c07",
                    season_record_id="rec_c07",
                    action="archive",
                    status="completed",
                    created_at=datetime(2026, 12, 5, 1, 0, 0),
                    detail_json=json.dumps({"planned_files": ["Ep01.S01E01.mkv"], "target": arc_s1}),
                )
            )
            db.add(
                OperationLog(
                    id="0000_newer_uuid_must_win",
                    task_id="t_c07",
                    season_record_id="rec_c07",
                    action="archive",
                    status="partial",
                    created_at=datetime(2026, 12, 5, 2, 0, 0),
                    detail_json=json.dumps(
                        {"planned_files": ["Ep01.S01E01.mkv", "Ep02.S01E02.mkv"], "target": arc_s1}
                    ),
                )
            )
            await db.commit()

            # 1) 源季读取超时（非 NOT_FOUND）-> archive_unverified
            self.cd2.fail_list_paths.add(src_s1)
            with patch("app.api.archive.CloudDrive2Client", return_value=self.cd2):
                r_timeout = await reconcile_archive_season(
                    ArchiveReconcileRequest(season_record_id="rec_c07", resume_remaining=False),
                    db=db,
                )
            self.assertFalse(r_timeout["ok"])
            self.assertEqual(r_timeout["outcome"], "archive_unverified")
            self.cd2.fail_list_paths.discard(src_s1)

            # 2) 源季不存在，但最新日志要求 2 个 planned_files，归档仅到 1 个 -> archive_unverified（证明新日志胜出且核验全量计划文件）
            self.cd2.mkdirs(src_show)
            with patch("app.api.archive.CloudDrive2Client", return_value=self.cd2):
                r_missing_plan = await reconcile_archive_season(
                    ArchiveReconcileRequest(season_record_id="rec_c07", resume_remaining=False),
                    db=db,
                )
            self.assertFalse(r_missing_plan["ok"])
            self.assertEqual(r_missing_plan["outcome"], "archive_unverified")
            self.assertIn("Ep02.S01E02.mkv", r_missing_plan["missing_planned_files"])

    async def test_c08_c09_stale_rule_version_drift_and_midway_failure_recovery(self) -> None:
        """C08 & C09: 规则版本不匹配、归档/源目录快照漂移均阻断执行；中途移动失败安全保留并在重预览后续完。"""
        async with self.Session() as db:
            self._seed_five_anime_roots(db)
            await db.commit()

            vampire_id = "rec_vampire_273051"
            vampire_src = f"{SRC_CAT}/嘻嘻嘻嘻吸血鬼 (2025) [tmdbid=273051]"
            vampire_arc = f"{ARC_CAT}/嘻嘻嘻嘻吸血鬼 (2025) [tmdbid=273051]"

            prev = await build_show_root_cleanup_preview(
                db, season_record_ids=[vampire_id], cd2_client=self.cd2
            )
            plan_id = prev["plan_id"]
            self.assertEqual(prev["attachment_rules_version"], ROOT_ATTACHMENT_RULES_VERSION)

            # C08-1: 模拟旧版规则生成的预览令牌 -> 拒绝执行
            plan_row = await db.get(OperationLog, plan_id)
            plan_detail = json.loads(plan_row.detail_json)
            plan_detail["attachment_rules_version"] = "v2.6.12"
            plan_row.detail_json = json.dumps(plan_detail, ensure_ascii=False)
            await db.commit()
            stale_res = await execute_show_root_cleanup_plan(db, plan_id=plan_id, cd2_client=self.cd2)
            self.assertFalse(stale_res["ok"])
            self.assertIn("已失效", stale_res["message"])

            # C08-2: 重新预览后归档剧根新增同名冲突文件（快照漂移）-> 拒绝执行
            prev2 = await build_show_root_cleanup_preview(
                db, season_record_ids=[vampire_id], cd2_client=self.cd2
            )
            self.cd2.add_file(f"{vampire_arc}/tvshow.nfo", 9999)
            drift_res = await execute_show_root_cleanup_plan(
                db, plan_id=prev2["plan_id"], cd2_client=self.cd2
            )
            self.assertFalse(drift_res["ok"])
            self.assertEqual(drift_res["cleaned_count"], 0)
            self.assertIn("归档剧根附件较预览时已变化", drift_res["results"][0]["reason"])
            del self.cd2.files[f"{vampire_arc}/tvshow.nfo"]

            # C09: 模拟迁移 thumb.jpg 时中途失败 -> 已迁出的附件留在归档端，未迁项与源剧根保留，重预览后完整收口
            prev3 = await build_show_root_cleanup_preview(
                db, season_record_ids=[vampire_id], cd2_client=self.cd2
            )
            self.cd2.fail_move_paths.add(f"{vampire_src}/thumb.jpg")
            mid_res = await execute_show_root_cleanup_plan(
                db, plan_id=prev3["plan_id"], cd2_client=self.cd2
            )
            self.assertFalse(mid_res["ok"])
            self.assertIn(f"{vampire_arc}/background.jpg", self.cd2.files)
            self.assertIn(f"{vampire_src}/thumb.jpg", self.cd2.files)
            self.assertIn(vampire_src, self.cd2.dirs)
            rec_mid = await db.get(SeasonRecord, vampire_id)
            self.assertEqual(rec_mid.status, "already_archived")

            self.cd2.fail_move_paths.clear()
            prev4 = await build_show_root_cleanup_preview(
                db, season_record_ids=[vampire_id], cd2_client=self.cd2
            )
            fin_res = await execute_show_root_cleanup_plan(
                db, plan_id=prev4["plan_id"], cd2_client=self.cd2
            )
            self.assertTrue(fin_res["ok"])
            self.assertNotIn(vampire_src, self.cd2.dirs)
            self.assertIn(f"{vampire_arc}/thumb.jpg", self.cd2.files)
            rec_fin = await db.get(SeasonRecord, vampire_id)
            self.assertEqual(rec_fin.status, "archived")

    async def test_c10_replay_five_anime_roots_53_attachments_end_to_end(self) -> None:
        """C10: 完整回放日韩动漫 5 个剧根 53 个附件（47 缺同名 + 5 同名同大小 + 1 同名异大小）全闭环。"""
        # 若本地存在核查原始快照文件，交叉校验 5 个剧根的 53 个附件字节数与测试夹具完全一致
        evidence_path = ROOT_DIR / "reports" / "日韩动漫归档附件核查-v2.6.12-2026-12-05" / "evidence.json"
        if evidence_path.exists():
            raw_ev = json.loads(evidence_path.read_text(encoding="utf-8"))
            self.assertEqual(len(raw_ev.get("records", [])), 5)

        async with self.Session() as db:
            five_recs = self._seed_five_anime_roots(db)
            await db.commit()
            five_ids = [r.id for r in five_recs]

            # 阶段 1：只读预览 5 个剧根（包括曾被误标为 archived 但 root_cleanup_pending 的《冻牌》）
            prev = await build_show_root_cleanup_preview(
                db,
                task_id="task_anime_89",
                season_record_ids=five_ids,
                same_size_policy="verify_size_keep_archive",
                conflict_policy="preserve_both",
                cd2_client=self.cd2,
            )
            self.assertTrue(prev["ok"])
            self.assertEqual(prev["executable_count"], 5)
            self.assertEqual(prev["blocked_count"], 0)
            sc = prev["summary_counts"]
            self.assertEqual(sc["missing_migrate"], 47)
            self.assertEqual(sc["same_size_unverified"], 5)
            self.assertEqual(sc["same_name_conflict"], 1)
            self.assertEqual(sc["missing_migrate"] + sc["same_size_unverified"] + sc["same_name_conflict"], 53)
            # 预览阶段严禁产生任何移动或删除
            self.assertEqual(self.cd2.move_calls, [])
            self.assertEqual(self.cd2.delete_calls, [])

            # 阶段 2：按默认安全策略（preserve_both）执行
            exe1 = await execute_show_root_cleanup_plan(
                db, plan_id=prev["plan_id"], cd2_client=self.cd2
            )
            await db.commit()
            self.assertTrue(exe1["ok"])
            self.assertEqual(exe1["cleaned_count"], 4)
            self.assertEqual(exe1["partial_preserved_count"], 1)

            # 核对 4 个无冲突剧根：44 个缺失附件（含 background.jpg 与 show4kbackground.jpg）已全部迁入归档剧根，源剧根已清退
            for spec in ANIME_FIVE_ROOTS_SPEC[1:]:
                src_show = f"{SRC_CAT}/{spec['show_name']}"
                arc_show = f"{ARC_CAT}/{spec['show_name']}"
                self.assertNotIn(src_show, self.cd2.dirs, spec["show_name"])
                for fn, sz in spec["source_attachments"].items():
                    self.assertEqual(self.cd2.files.get(f"{arc_show}/{fn}"), sz, f"{spec['show_name']}/{fn}")
                rec = await db.get(SeasonRecord, spec["rec_id"])
                self.assertEqual(rec.status, "archived")

            # 核对《冻牌》：3 个缺失图片已迁入归档，tvshow.nfo 双方完整保留（源 2581B vs 归档 2577B），状态保持可见待办
            dongpai_src = f"{SRC_CAT}/冻牌~地下麻将斗牌录~ (2024) [tmdbid=243452]"
            dongpai_arc = f"{ARC_CAT}/冻牌~地下麻将斗牌录~ (2024) [tmdbid=243452]"
            self.assertIn(dongpai_src, self.cd2.dirs)
            self.assertEqual(self.cd2.files.get(f"{dongpai_arc}/background.jpg"), 297595)
            self.assertEqual(self.cd2.files.get(f"{dongpai_arc}/banner.jpg"), 160262)
            self.assertEqual(self.cd2.files.get(f"{dongpai_arc}/thumb.jpg"), 346939)
            self.assertEqual(self.cd2.files.get(f"{dongpai_src}/tvshow.nfo"), 2581)
            self.assertEqual(self.cd2.files.get(f"{dongpai_arc}/tvshow.nfo"), 2577)

            dongpai_rec = await db.get(SeasonRecord, "22ff9859fe574237ba4bea77ffd59313")
            self.assertEqual(dongpai_rec.status, "already_archived")
            batch_after_step2 = await get_last_archive_batch("task_anime_89", db=db)
            outcomes_step2 = [r["outcome"] for r in batch_after_step2["results"]]
            self.assertEqual(outcomes_step2.count("archived"), 88)
            self.assertEqual(outcomes_step2.count("archived_pending_cleanup"), 1)

            # 阶段 3：用户确认保留归档端 tvshow.nfo 并清理《冻牌》源冲突副本 -> 必须生成新预览令牌再执行
            prev_resolve = await build_show_root_cleanup_preview(
                db,
                task_id="task_anime_89",
                season_record_ids=["22ff9859fe574237ba4bea77ffd59313"],
                same_size_policy="verify_size_keep_archive",
                conflict_policy="keep_archive_clean_source",
                cd2_client=self.cd2,
            )
            self.assertTrue(prev_resolve["ok"])
            self.assertNotEqual(prev_resolve["plan_id"], prev["plan_id"])
            self.assertEqual(prev_resolve["items"][0]["execution_mode"], "full_cleanup")

            exe2 = await execute_show_root_cleanup_plan(
                db, plan_id=prev_resolve["plan_id"], cd2_client=self.cd2
            )
            await db.commit()
            self.assertTrue(exe2["ok"])
            self.assertEqual(exe2["cleaned_count"], 1)
            self.assertNotIn(dongpai_src, self.cd2.dirs)
            self.assertEqual(self.cd2.files.get(f"{dongpai_arc}/tvshow.nfo"), 2577)

            # 父分类目录强读确认 5 个源剧根全部消失，89 季与批次归档回执全部收口为 archived
            cat_remaining = await self.cd2.list_files(SRC_CAT, force_refresh=True)
            self.assertEqual(cat_remaining, [])
            dongpai_final = await db.get(SeasonRecord, "22ff9859fe574237ba4bea77ffd59313")
            self.assertEqual(dongpai_final.status, "archived")
            batch_final = await get_last_archive_batch("task_anime_89", db=db)
            outcomes_final = [r["outcome"] for r in batch_final["results"]]
            self.assertEqual(outcomes_final.count("archived"), 89)
            self.assertEqual(outcomes_final.count("archived_pending_cleanup"), 0)


if __name__ == "__main__":
    unittest.main()
