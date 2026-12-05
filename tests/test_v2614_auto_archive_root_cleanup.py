"""MediaFlow v2.6.14 符合归档条件剧集全量移入归档库、源剧根自动清除与一键批量收尾验收测试.

验证目标（零触碰生产数据库与真实网盘，全内存虚拟 CD2 + 隔离 SQLite）：
1. 完整回放日韩动漫 5 部剧集共 53 个剧根附件（含 5 张 background.jpg、1 张 show4kbackground.jpg 及《冻牌》同名不同大小 tvshow.nfo）：
   符合归档条件且无其它未就绪季目录时，一次归档执行即全量迁入缺失公共刮削、保留归档已有同名文件零覆盖、直接清除源端全部 5 个剧集目录（0 外层待收尾残留）。
2. 多季剧集保护（有其它季目录不满足归档条件的除外）：
   当同剧存在未满足归档条件或未选中的其它季目录（如 Season 2）时，保留源剧集目录及公共海报/NFO；待 Season 2 归档后自动迁入公共资产并清除源剧集目录。
3. 剧根刮削附属子目录（.actors / extrafanart / backdrops）与后台刮削 .nfo 时间戳刷新容错：
   正常迁入纯图片刮削附属子目录且不因后台 .nfo 重写误判失败；若附属目录藏有视频或预览后出现 .!qB 活跃下载临时文件则严格拦截保护。
4. 存量已归档待收尾批次一键收尾（POST /api/archive/reconcile 支持单季与 season_record_ids 批量）：
   复现《冻牌》status='archived'+root_cleanup_pending 及另外 4 部 status='already_archived' 的 89 季批次回执，单次调用即可全部补齐缺失刮削、清除 5 个源剧根、合并父目录强刷 1 次，并将 last-batch 回执更新为 89 季全部 archived。
5. 真实未知非刮削文件（booklet.pdf）与源季读取超时保护：
   不将超时误判为源季已删，未知非刮削附件不误标终态 archived。
"""

from __future__ import annotations

import json
import os
import posixpath
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_TMP_DATA_DIR = tempfile.mkdtemp(prefix="mf_test_v2614_")
os.environ["MEDIAFLOW_ISOLATED_TEST"] = "1"
os.environ["MF_DATA_DIR"] = _TMP_DATA_DIR
os.environ["MF_SOURCE_ROOT"] = "/115/Library_incs/nas"
os.environ["MF_ARCHIVE_ROOT"] = "/115/Library_incs/nas.finish"

ROOT_DIR = Path(__file__).resolve().parent.parent
TESTS_DIR = Path(__file__).resolve().parent
for _p in (str(ROOT_DIR), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app.config import get_settings  # noqa: E402

get_settings.cache_clear()

from sqlalchemy import select  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine  # noqa: E402

from app.api.archive import (  # noqa: E402
    ArchivePreviewRequest,
    ArchiveReconcileRequest,
    _ArchiveRequest,
    execute_archive,
    get_last_archive_batch,
    preview_archive,
    reconcile_archive_season,
)
from app.core.auxiliary_inventory import (  # noqa: E402
    is_ignorable_junk_or_scrape_temp,
    is_scrape_artwork_subdir,
    is_standard_scrape_asset,
)
from app.database import Base  # noqa: E402
from app.models.directory_audit import DirectoryCleanupAudit, SourceDirectoryLedger  # noqa: E402
from app.models.operation import OperationLog  # noqa: E402
from app.models.season import SeasonRecord  # noqa: E402
from app.models.task import Task  # noqa: E402
from test_v2612_directory_ledger_and_root_cleanup import FakeCD2Tree  # noqa: E402

SRC_CAT = "/115/Library_incs/nas/动漫/日韩动漫"
ARC_CAT = "/115/Library_incs/nas.finish/动漫/日韩动漫"

# 实盘 5 部日韩动漫 53 个源剧根附件精确字节表
FIVE_ANIME_SPECS = [
    {
        "id": "22ff9859fe574237ba4bea77ffd59313",
        "name": "冻牌~地下麻将斗牌录~ (2024) [tmdbid=243452]",
        "tmdb_id": "243452",
        "season": 1,
        "src_assets": {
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
        "preexisting_arc_assets": {
            "backdrop.jpg": 91056,
            "characterart.png": 82946,
            "logo.png": 99115,
            "poster.jpg": 478053,
            "season01-poster.jpg": 478053,
            "tvshow.nfo": 2577,
        },
    },
    {
        "id": "rec_vampire_273051",
        "name": "嘻嘻嘻嘻吸血鬼 (2025) [tmdbid=273051]",
        "tmdb_id": "273051",
        "season": 1,
        "src_assets": {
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
        "preexisting_arc_assets": {},
    },
    {
        "id": "rec_moon_287591",
        "name": "皎洁迎宵之月 (2026) [tmdbid=287591]",
        "tmdb_id": "287591",
        "season": 1,
        "src_assets": {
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
        "preexisting_arc_assets": {},
    },
    {
        "id": "rec_shy_211709",
        "name": "腼腆英雄 (2023) [tmdbid=211709]",
        "tmdb_id": "211709",
        "season": 1,
        "src_assets": {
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
        "preexisting_arc_assets": {},
    },
    {
        "id": "rec_eternity_97525",
        "name": "致不灭的你 (2021) [tmdbid=97525]",
        "tmdb_id": "97525",
        "season": 3,
        "src_assets": {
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
        "preexisting_arc_assets": {},
    },
]


class TestV2614AutoArchiveAndRootCleanup(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(_TMP_DATA_DIR, ignore_errors=True)

    async def asyncSetUp(self) -> None:
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)

    async def asyncTearDown(self) -> None:
        await self.engine.dispose()

    def test_01_extended_scrape_asset_and_subdir_boundaries(self) -> None:
        """精确识别扩展刮削图片/主题音与刮削附属图目录，同时严格保护媒体、字幕、UUID临时文件与普通未知附件."""
        for valid_asset in (
            "background.jpg",
            "background1.png",
            "show4kbackground.jpg",
            "show4kposter.jpg",
            "4kbackground.webp",
            "poster-4k.jpg",
            "season01-background.jpg",
            "season-specials-background.png",
            "ShowTitle-background.jpg",
            "cover.jpg",
            "discart.png",
            "theme.mp3",
            "theme1.flac",
        ):
            self.assertTrue(is_standard_scrape_asset(valid_asset), f"应识别为公共刮削资产: {valid_asset}")

        for invalid_asset in (
            "background.mkv",
            "background.srt",
            "background.zip",
            "show4kbackground.mp4",
            "S01E01-thumb.jpg",
            "Show - S01E02-background.jpg",
            "3e668123-df56-4c1b-b56a-feae20b569e7.jpg",
            "photo.jpg",
            "booklet.pdf",
            "unknown.bin",
        ):
            self.assertFalse(is_standard_scrape_asset(invalid_asset), f"不得误判为公共刮削资产: {invalid_asset}")

        self.assertTrue(is_ignorable_junk_or_scrape_temp("3e668123-df56-4c1b-b56a-feae20b569e7.jpg"))
        self.assertTrue(is_ignorable_junk_or_scrape_temp("show4kbackground.jpg.tmp"))
        self.assertTrue(is_scrape_artwork_subdir(".actors"))
        self.assertTrue(is_scrape_artwork_subdir("extrafanart"))
        self.assertFalse(is_scrape_artwork_subdir("Season 2"))
        self.assertFalse(is_scrape_artwork_subdir("extras"))

    async def test_02_five_anime_53_attachments_batch_archive_cleans_all_source_roots(self) -> None:
        """5 部日韩动漫（含 53 个附件及同名不同大小 tvshow.nfo）符合归档条件时，一次归档全部移入归档库并彻底清除源端剧集目录."""
        cd2 = FakeCD2Tree()
        cd2.mkdirs(SRC_CAT)
        cd2.mkdirs(ARC_CAT)

        rec_ids: list[str] = []
        async with self.Session() as db:
            db.add(Task(id="t_anime", name="日韩动漫", source_path=SRC_CAT, media_type="tv", status="completed"))
            for spec in FIVE_ANIME_SPECS:
                src_show = f"{SRC_CAT}/{spec['name']}"
                arc_show = f"{ARC_CAT}/{spec['name']}"
                sn = spec["season"]
                src_s = f"{src_show}/Season {sn}"
                arc_s = f"{arc_show}/Season {sn}"
                for fname, fsize in spec["src_assets"].items():
                    cd2.add_file(f"{src_show}/{fname}", fsize)
                for fname, fsize in spec["preexisting_arc_assets"].items():
                    cd2.add_file(f"{arc_show}/{fname}", fsize)
                cd2.add_file(f"{src_s}/Show.S{sn:02d}E01.1080p.mkv", 500_000)
                cd2.add_file(f"{src_s}/Show.S{sn:02d}E02.1080p.mkv", 500_000)

                rec_ids.append(spec["id"])
                db.add(
                    SeasonRecord(
                        id=spec["id"],
                        task_id="t_anime",
                        show_name=spec["name"],
                        show_path=src_show,
                        tmdb_id=spec["tmdb_id"],
                        season_number=sn,
                        season_path=src_s,
                        archive_target_path=arc_s,
                        total_episodes=2,
                        local_episode_count=2,
                        recognized_episodes_json="[1, 2]",
                        missing_episodes_json="[]",
                        duplicate_episodes_json="[]",
                        status="archive_ready",
                        season_finished=True,
                        evidence_json=json.dumps({"broadcast_evidence": {"status": "finished"}}),
                    )
                )
            await db.commit()

            with patch("app.api.archive.CloudDrive2Client", return_value=cd2):
                prev = await preview_archive(ArchivePreviewRequest(season_record_ids=rec_ids, task_id="t_anime"), db)
                self.assertTrue(prev["ok"])
                self.assertEqual(prev["executable_count"], 5)
                self.assertTrue(all(it["will_cleanup_show_root"] for it in prev["items"]))

                exe = await execute_archive(_ArchiveRequest(season_record_ids=rec_ids, plan_id=prev["plan_id"]), db)
                self.assertTrue(exe.ok, exe.message)
                self.assertEqual(exe.summary["archived"], 5)
                self.assertEqual(exe.summary["archived_pending_cleanup"], 0)

            for spec in FIVE_ANIME_SPECS:
                src_show = f"{SRC_CAT}/{spec['name']}"
                arc_show = f"{ARC_CAT}/{spec['name']}"
                sn = spec["season"]
                self.assertNotIn(src_show, cd2.dirs, f"源端剧集目录必须已清除: {src_show}")
                self.assertIn(f"{arc_show}/Season {sn}/Show.S{sn:02d}E01.1080p.mkv", cd2.files)
                for fname, src_sz in spec["src_assets"].items():
                    self.assertIn(f"{arc_show}/{fname}", cd2.files, f"归档剧根必须包含附件: {fname}")
                    expected_sz = spec["preexisting_arc_assets"].get(fname, src_sz)
                    self.assertEqual(cd2.files[f"{arc_show}/{fname}"], expected_sz)

                rec_row = await db.get(SeasonRecord, spec["id"])
                self.assertEqual(rec_row.status, "archived")

    async def test_03_retains_source_show_when_other_unarchived_season_exists(self) -> None:
        """当同剧下还有其它不满足归档条件的季目录（Season 2）时保留源剧集目录，待 Season 2 归档后再一并清除."""
        cd2 = FakeCD2Tree()
        src_show = f"{SRC_CAT}/多季番剧 (2025) [tmdbid=880001]"
        arc_show = f"{ARC_CAT}/多季番剧 (2025) [tmdbid=880001]"
        cd2.add_file(f"{src_show}/background.jpg", 300_000)
        cd2.add_file(f"{src_show}/poster.jpg", 200_000)
        cd2.add_file(f"{src_show}/tvshow.nfo", 2000)
        cd2.add_file(f"{src_show}/Season 1/Multi.S01E01.mkv", 400_000)
        cd2.add_file(f"{src_show}/Season 2/Multi.S02E01.mkv", 400_000)

        async with self.Session() as db:
            db.add(Task(id="t_multi", name="多季测试", source_path=SRC_CAT, media_type="tv", status="completed"))
            db.add_all([
                SeasonRecord(
                    id="m_s1", task_id="t_multi", show_name="多季番剧 (2025) [tmdbid=880001]",
                    show_path=src_show, tmdb_id="880001", season_number=1,
                    season_path=f"{src_show}/Season 1", archive_target_path=f"{arc_show}/Season 1",
                    total_episodes=1, local_episode_count=1, recognized_episodes_json="[1]",
                    missing_episodes_json="[]", duplicate_episodes_json="[]",
                    status="archive_ready", season_finished=True,
                ),
                SeasonRecord(
                    id="m_s2", task_id="t_multi", show_name="多季番剧 (2025) [tmdbid=880001]",
                    show_path=src_show, tmdb_id="880001", season_number=2,
                    season_path=f"{src_show}/Season 2", archive_target_path=f"{arc_show}/Season 2",
                    total_episodes=12, local_episode_count=1, recognized_episodes_json="[1]",
                    missing_episodes_json="[2,3,4,5,6,7,8,9,10,11,12]", duplicate_episodes_json="[]",
                    status="download_needed", season_finished=True,
                ),
            ])
            await db.commit()

            with patch("app.api.archive.CloudDrive2Client", return_value=cd2):
                prev1 = await preview_archive(ArchivePreviewRequest(season_record_ids=["m_s1"], task_id="t_multi"), db)
                self.assertFalse(prev1["items"][0]["will_cleanup_show_root"])
                exe1 = await execute_archive(_ArchiveRequest(season_record_ids=["m_s1"], plan_id=prev1["plan_id"]), db)
                self.assertTrue(exe1.ok)
                self.assertEqual(exe1.results[0]["outcome"], "archived")
                self.assertEqual(exe1.results[0]["root_state"], "root_retained_expected")
                self.assertIn(src_show, cd2.dirs)
                self.assertIn(f"{src_show}/Season 2/Multi.S02E01.mkv", cd2.files)
                self.assertIn(f"{src_show}/background.jpg", cd2.files)

                # 模拟 Season 2 后续补齐满足归档条件后执行归档 -> 自动迁入 background.jpg 并清除源剧集目录
                s2_row = await db.get(SeasonRecord, "m_s2")
                s2_row.total_episodes = 1
                s2_row.missing_episodes_json = "[]"
                s2_row.status = "archive_ready"
                await db.commit()

                prev2 = await preview_archive(ArchivePreviewRequest(season_record_ids=["m_s2"], task_id="t_multi"), db)
                self.assertTrue(prev2["items"][0]["will_cleanup_show_root"])
                exe2 = await execute_archive(_ArchiveRequest(season_record_ids=["m_s2"], plan_id=prev2["plan_id"]), db)
                self.assertTrue(exe2.ok)
                self.assertEqual(exe2.results[0]["root_state"], "root_cleaned")
                self.assertNotIn(src_show, cd2.dirs)
                self.assertIn(f"{arc_show}/background.jpg", cd2.files)

    async def test_04_scrape_artwork_subdirs_and_benign_nfo_refresh_resilience(self) -> None:
        """剧根含 .actors / extrafanart 刮削目录及预览后 Emby 重写 tvshow.nfo 时正常迁入并清除源剧集目录."""
        cd2 = FakeCD2Tree()
        src_show = f"{SRC_CAT}/演员头像番 (2025) [tmdbid=880002]"
        arc_show = f"{ARC_CAT}/演员头像番 (2025) [tmdbid=880002]"
        cd2.add_file(f"{src_show}/.actors/Actor_A.jpg", 15_000)
        cd2.add_file(f"{src_show}/extrafanart/fanart1.jpg", 95_000)
        cd2.add_file(f"{src_show}/tvshow.nfo", 2100)
        cd2.add_file(f"{src_show}/theme.mp3", 800_000)
        cd2.add_file(f"{src_show}/Season 1/Act.S01E01.mkv", 500_000)

        async with self.Session() as db:
            db.add(Task(id="t_art", name="刮削子目录测试", source_path=SRC_CAT, media_type="tv", status="completed"))
            db.add(
                SeasonRecord(
                    id="r_art", task_id="t_art", show_name="演员头像番 (2025) [tmdbid=880002]",
                    show_path=src_show, tmdb_id="880002", season_number=1,
                    season_path=f"{src_show}/Season 1", archive_target_path=f"{arc_show}/Season 1",
                    total_episodes=1, local_episode_count=1, recognized_episodes_json="[1]",
                    missing_episodes_json="[]", duplicate_episodes_json="[]",
                    status="archive_ready", season_finished=True,
                )
            )
            await db.commit()

            with patch("app.api.archive.CloudDrive2Client", return_value=cd2):
                prev = await preview_archive(ArchivePreviewRequest(season_record_ids=["r_art"], task_id="t_art"), db)
                self.assertTrue(prev["items"][0]["will_cleanup_show_root"])
                # 模拟批次执行期间 Emby 后台重写了剧根 tvshow.nfo 字节大小与文件 ID
                cd2.files[f"{src_show}/tvshow.nfo"] = 2150
                cd2.ids[f"{src_show}/tvshow.nfo"] = "cd2_refreshed_nfo"

                exe = await execute_archive(_ArchiveRequest(season_record_ids=["r_art"], plan_id=prev["plan_id"]), db)
                self.assertTrue(exe.ok)
                self.assertEqual(exe.results[0]["outcome"], "archived")
                self.assertEqual(exe.results[0]["root_state"], "root_cleaned")
                self.assertNotIn(src_show, cd2.dirs)
                self.assertIn(f"{arc_show}/.actors/Actor_A.jpg", cd2.files)
                self.assertIn(f"{arc_show}/extrafanart/fanart1.jpg", cd2.files)
                self.assertIn(f"{arc_show}/theme.mp3", cd2.files)

    async def test_05_batch_reconcile_finishes_five_pending_anime_roots_in_one_click(self) -> None:
        """存量 89 季批次（84 完成 + 5 外层待收尾，含《冻牌》旧版误写 archived 态）一键批量收尾后全部收敛为 89 季完成."""
        cd2 = FakeCD2Tree()
        cd2.mkdirs(SRC_CAT)
        cd2.mkdirs(ARC_CAT)

        pending_ids: list[str] = []
        async with self.Session() as db:
            db.add(Task(id="t_live_batch", name="日韩动漫", source_path=SRC_CAT, media_type="tv", status="completed"))
            batch_id = "batch_1796441114774"

            for idx in range(1, 85):
                rid = f"done_{idx:02d}"
                db.add(
                    OperationLog(
                        task_id="t_live_batch",
                        season_record_id=rid,
                        action="archive_receipt",
                        status="archived",
                        detail_json=json.dumps({
                            "season_record_id": rid,
                            "task_id": "t_live_batch",
                            "show_name": f"已完成番_{idx:02d}",
                            "season_number": 1,
                            "outcome": "archived",
                            "batch_id": batch_id,
                        }, ensure_ascii=False),
                    )
                )

            for idx, spec in enumerate(FIVE_ANIME_SPECS):
                src_show = f"{SRC_CAT}/{spec['name']}"
                arc_show = f"{ARC_CAT}/{spec['name']}"
                sn = spec["season"]
                src_s = f"{src_show}/Season {sn}"
                arc_s = f"{arc_show}/Season {sn}"
                # 源季已移走，源剧根仅剩 53 个附件；归档季已有全部视频
                for fname, fsize in spec["src_assets"].items():
                    cd2.add_file(f"{src_show}/{fname}", fsize)
                for fname, fsize in spec["preexisting_arc_assets"].items():
                    cd2.add_file(f"{arc_show}/{fname}", fsize)
                cd2.add_file(f"{arc_s}/Show.S{sn:02d}E01.1080p.mkv", 500_000)
                cd2.add_file(f"{arc_s}/Show.S{sn:02d}E02.1080p.mkv", 500_000)

                pending_ids.append(spec["id"])
                # 第 0 条《冻牌》模拟旧版 reconcile 误写 status='archived' 但 root_cleanup_state='root_cleanup_pending'
                init_status = "archived" if idx == 0 else "already_archived"
                db.add(
                    SeasonRecord(
                        id=spec["id"],
                        task_id="t_live_batch",
                        show_name=spec["name"],
                        show_path=src_show,
                        tmdb_id=spec["tmdb_id"],
                        season_number=sn,
                        season_path=src_s,
                        archive_target_path=arc_s,
                        total_episodes=2,
                        local_episode_count=2,
                        recognized_episodes_json="[1, 2]",
                        missing_episodes_json="[]",
                        duplicate_episodes_json="[]",
                        status=init_status,
                        season_finished=True,
                        evidence_json=json.dumps({
                            "root_cleanup_state": "root_cleanup_pending",
                            "source_root_followup": True,
                            "source_root_cleanup": {
                                "cleaned": False,
                                "status": "retained_unknown_attachments",
                                "reason": "源剧集目录存在未知附件 (background.jpg)，已安全留源",
                            },
                        }, ensure_ascii=False),
                    )
                )
                db.add(
                    SourceDirectoryLedger(
                        scope_root=SRC_CAT,
                        dir_path=src_show,
                        dir_name=spec["name"],
                        tmdb_id=spec["tmdb_id"],
                        ledger_status="attachment_only_shell",
                        total_file_count=len(spec["src_assets"]),
                        video_file_count=0,
                    )
                )
                db.add(
                    OperationLog(
                        task_id="t_live_batch",
                        season_record_id=spec["id"],
                        action="archive",
                        status="completed",
                        detail_json=json.dumps({
                            "batch_id": batch_id,
                            "show": spec["name"],
                            "season": sn,
                            "source": src_s,
                            "target": arc_s,
                            "planned_files": [f"Show.S{sn:02d}E01.1080p.mkv", f"Show.S{sn:02d}E02.1080p.mkv"],
                            "moved_files": [f"Show.S{sn:02d}E01.1080p.mkv", f"Show.S{sn:02d}E02.1080p.mkv"],
                            "outcome": "archived",
                        }, ensure_ascii=False),
                    )
                )
                db.add(
                    OperationLog(
                        task_id="t_live_batch",
                        season_record_id=spec["id"],
                        action="archive_receipt",
                        status="archived_pending",
                        detail_json=json.dumps({
                            "season_record_id": spec["id"],
                            "task_id": "t_live_batch",
                            "show_name": spec["name"],
                            "season_number": sn,
                            "outcome": "archived_pending_cleanup",
                            "target_path": arc_s,
                            "batch_id": batch_id,
                            "message": "季已归档，外层待收尾：源剧集目录存在未知附件 (background.jpg)",
                        }, ensure_ascii=False),
                    )
                )
            await db.commit()

            cd2.force_refresh_calls.clear()
            with patch("app.api.archive.CloudDrive2Client", return_value=cd2):
                batch_res = await reconcile_archive_season(
                    ArchiveReconcileRequest(season_record_ids=pending_ids, resume_remaining=True),
                    db,
                )
            self.assertTrue(batch_res["ok"], batch_res)
            self.assertEqual(batch_res["archived_count"], 5)
            self.assertEqual(batch_res["pending_count"], 0)
            # 5 个源剧根共享同一分类父目录 SRC_CAT，延迟合并后仅强刷 1 次父目录
            cat_refreshes = [p for p in cd2.force_refresh_calls if p == SRC_CAT]
            self.assertEqual(len(cat_refreshes), 1)

            for spec in FIVE_ANIME_SPECS:
                src_show = f"{SRC_CAT}/{spec['name']}"
                arc_show = f"{ARC_CAT}/{spec['name']}"
                self.assertNotIn(src_show, cd2.dirs)
                self.assertIn(f"{arc_show}/background.jpg", cd2.files)
                rec_after = await db.get(SeasonRecord, spec["id"])
                self.assertEqual(rec_after.status, "archived")
                ev_after = json.loads(rec_after.evidence_json or "{}")
                self.assertNotIn("source_root_followup", ev_after)
                self.assertEqual(ev_after["root_cleanup_state"], "root_cleaned")

            # 验证冻牌归档原件 tvshow.nfo (2577B) 零覆盖保留
            self.assertEqual(
                cd2.files[f"{ARC_CAT}/冻牌~地下麻将斗牌录~ (2024) [tmdbid=243452]/tvshow.nfo"],
                2577,
            )

            # 验证实盘账本与 89 条批次回执全部同步为已完成
            ledgers = list((await db.scalars(select(SourceDirectoryLedger))).all())
            self.assertTrue(all(l.ledger_status == "deleted_verified" for l in ledgers))
            audits = list((await db.scalars(select(DirectoryCleanupAudit))).all())
            self.assertEqual(len(audits), 5)
            self.assertTrue(all(a.root_state == "root_cleaned" for a in audits))

            last_batch = await get_last_archive_batch("t_live_batch", db)
            self.assertEqual(len(last_batch["results"]), 89)
            self.assertTrue(all(r["outcome"] == "archived" for r in last_batch["results"]))

    async def test_06_reconcile_timeout_and_genuine_unknown_file_safety(self) -> None:
        """源季读取超时保持 archive_unverified，真实未知非刮削文件 (booklet.pdf) 保持 already_archived 待处理."""
        cd2 = FakeCD2Tree()
        src_show = f"{SRC_CAT}/异常与未知附件番 (2025) [tmdbid=880006]"
        arc_show = f"{ARC_CAT}/异常与未知附件番 (2025) [tmdbid=880006]"
        src_s1 = f"{src_show}/Season 1"
        arc_s1 = f"{arc_show}/Season 1"
        cd2.add_file(f"{src_show}/booklet.pdf", 88_888)
        cd2.add_file(f"{arc_s1}/Book.S01E01.mkv", 400_000)

        async with self.Session() as db:
            db.add(Task(id="t_safe", name="安全边界", source_path=SRC_CAT, media_type="tv", status="completed"))
            db.add(
                SeasonRecord(
                    id="r_safe", task_id="t_safe", show_name="异常与未知附件番 (2025) [tmdbid=880006]",
                    show_path=src_show, tmdb_id="880006", season_number=1,
                    season_path=src_s1, archive_target_path=arc_s1,
                    total_episodes=1, local_episode_count=1, recognized_episodes_json="[1]",
                    missing_episodes_json="[]", duplicate_episodes_json="[]",
                    status="archived", season_finished=True,
                )
            )
            db.add(
                OperationLog(
                    task_id="t_safe", season_record_id="r_safe", action="archive", status="completed",
                    detail_json=json.dumps({
                        "source": src_s1, "target": arc_s1,
                        "planned_files": ["Book.S01E01.mkv"],
                    }, ensure_ascii=False),
                )
            )
            await db.commit()

            # 1. 源季读取超时 -> archive_unverified
            cd2.fail_list_paths.add(src_s1)
            with patch("app.api.archive.CloudDrive2Client", return_value=cd2):
                res_timeout = await reconcile_archive_season(ArchiveReconcileRequest(season_record_id="r_safe"), db)
            self.assertFalse(res_timeout["ok"])
            self.assertEqual(res_timeout["outcome"], "archive_unverified")

            # 2. 解除超时后遇到真实非刮削 booklet.pdf -> 转回可见的 already_archived，绝不隐藏为终态 archived
            cd2.fail_list_paths.discard(src_s1)
            with patch("app.api.archive.CloudDrive2Client", return_value=cd2):
                res_unk = await reconcile_archive_season(ArchiveReconcileRequest(season_record_id="r_safe"), db)
            self.assertTrue(res_unk["ok"])
            self.assertEqual(res_unk["outcome"], "archived_pending_cleanup")
            rec_row = await db.get(SeasonRecord, "r_safe")
            self.assertEqual(rec_row.status, "already_archived")
            self.assertIn(f"{src_show}/booklet.pdf", cd2.files)

    async def test_07_cross_batch_historical_pending_not_masked_by_newer_batch(self) -> None:
        """当后续执行了新的全成功归档批次时，last-batch 仍通过 historical_pending 透出更早批次未收尾项."""
        async with self.Session() as db:
            db.add(Task(id="t_cross", name="跨批次不遮蔽", source_path=SRC_CAT, media_type="tv", status="completed"))
            db.add_all([
                SeasonRecord(
                    id="r_old_pend", task_id="t_cross", show_name="前序待收尾番 [tmdbid=700001]",
                    show_path=f"{SRC_CAT}/前序待收尾番 [tmdbid=700001]", tmdb_id="700001", season_number=1,
                    season_path=f"{SRC_CAT}/前序待收尾番 [tmdbid=700001]/Season 1",
                    archive_target_path=f"{ARC_CAT}/前序待收尾番 [tmdbid=700001]/Season 1",
                    total_episodes=1, local_episode_count=1, recognized_episodes_json="[1]",
                    missing_episodes_json="[]", duplicate_episodes_json="[]",
                    status="already_archived", season_finished=True,
                    evidence_json=json.dumps({"root_cleanup_state": "root_cleanup_pending", "source_root_followup": True}),
                ),
                SeasonRecord(
                    id="r_new_done", task_id="t_cross", show_name="后续全成功番 [tmdbid=700002]",
                    show_path=f"{SRC_CAT}/后续全成功番 [tmdbid=700002]", tmdb_id="700002", season_number=1,
                    season_path=f"{SRC_CAT}/后续全成功番 [tmdbid=700002]/Season 1",
                    archive_target_path=f"{ARC_CAT}/后续全成功番 [tmdbid=700002]/Season 1",
                    total_episodes=1, local_episode_count=1, recognized_episodes_json="[1]",
                    missing_episodes_json="[]", duplicate_episodes_json="[]",
                    status="archived", season_finished=True,
                ),
            ])
            db.add(
                OperationLog(
                    task_id="t_cross", season_record_id="r_old_pend",
                    action="archive_receipt", status="archived_pending",
                    detail_json=json.dumps({
                        "season_record_id": "r_old_pend", "task_id": "t_cross",
                        "show_name": "前序待收尾番 [tmdbid=700001]", "season_number": 1,
                        "outcome": "archived_pending_cleanup", "batch_id": "batch_older",
                    }, ensure_ascii=False),
                )
            )
            await db.flush()
            db.add(
                OperationLog(
                    task_id="t_cross", season_record_id="r_new_done",
                    action="archive_receipt", status="archived",
                    detail_json=json.dumps({
                        "season_record_id": "r_new_done", "task_id": "t_cross",
                        "show_name": "后续全成功番 [tmdbid=700002]", "season_number": 1,
                        "outcome": "archived", "batch_id": "batch_newer",
                    }, ensure_ascii=False),
                )
            )
            await db.commit()

            lb = await get_last_archive_batch("t_cross", db)
            self.assertEqual(lb["batch_id"], "batch_newer")
            self.assertEqual(len(lb["results"]), 1)
            self.assertEqual(len(lb["historical_pending"]), 1)
            self.assertEqual(lb["historical_pending"][0]["season_record_id"], "r_old_pend")


if __name__ == "__main__":
    unittest.main()
