"""v2.5.90 专项验收与回归测试：
1. 复现《大追踪〜警视厅SSBC强行犯系〜 (2025) [tmdbid=293433]》S02：整季包补缺后源端含 E01-E09，归档库已有同名同体积 E01 与异名同标准版 E02 -> 常规预检与执行自动迁入 E03-E09、保留归档库既有 E01-E02、后验核实后清理源端重复视频及伴生/同名标准刮削并回收空季目录；
2. 复现非连续重叠（如《美妆搭档情人》S02 归档库已有 E01/E02/E06）与重叠集独有外挂字幕保全；
3. 零丢数硬安全防线：同名但字节大小不一致拦截、导演剪辑版等独立内容版本防误删（支持强制双版并存）、目标入库后验缺失时严禁删除源端重叠正片。
"""

import atexit
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.abspath("."))
sys.stdout.reconfigure(encoding="utf-8")

_TMP_V2590_DATA_DIR = tempfile.mkdtemp(prefix="mf-test-v2590-")
atexit.register(shutil.rmtree, _TMP_V2590_DATA_DIR, True)
os.environ.update(
    MF_DATA_DIR=_TMP_V2590_DATA_DIR,
    MF_SOURCE_ROOT="/qa/src",
    MF_ARCHIVE_ROOT="/qa/dst",
    MF_LIBRARY_ROOT="/qa/dst",
    MF_AUTH_TOKEN="fixture",
)

from tests.test_archiver import _FakeCD2


class _FakeCD2WithDropSingle(_FakeCD2):
    def __init__(self, tree: dict[str, list[dict]], *, drop_single_move_name: str | None = None):
        super().__init__(tree)
        self.drop_single_move_name = drop_single_move_name

    async def move_file(self, src: str, dst_parent: str, *, skip_existing: bool = False):
        s_name = src.rstrip("/").rsplit("/", 1)[-1]
        if self.drop_single_move_name and s_name == self.drop_single_move_name:
            # 模拟网盘声称移动成功但目标实际未落盘
            self.move_calls.append((src.rstrip("/"), dst_parent.rstrip("/"), skip_existing))
            return {"success": True, "resultFilePaths": []}
        return await super().move_file(src, dst_parent, skip_existing=skip_existing)


class TestV2590CrossLibraryOverlapArchive(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        os.environ.update(
            MF_DATA_DIR=_TMP_V2590_DATA_DIR,
            MF_SOURCE_ROOT="/qa/src",
            MF_ARCHIVE_ROOT="/qa/dst",
            MF_LIBRARY_ROOT="/qa/dst",
            MF_AUTH_TOKEN="fixture",
        )
        from app.config import get_settings

        get_settings.cache_clear()
        import httpx
        from app.api.archive import _ARCHIVE_PREVIEW_PLANS, _COMPLETED_PLAN_SEASONS
        from app.database import Base, engine, init_db
        from app.main import app

        _ARCHIVE_PREVIEW_PLANS.clear()
        _COMPLETED_PLAN_SEASONS.clear()

        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await init_db()
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://fixture",
            headers={"Authorization": "Bearer fixture"},
        )

    async def asyncTearDown(self):
        from app.database import engine

        await self.http.aclose()
        await engine.dispose()

    async def test_01_big_chase_s02_season_pack_overlap_incremental_dedup(self):
        """复现《大追踪〜警视厅SSBC强行犯系〜 (2025) [tmdbid=293433]》S02 整季包增量去重合并闭环."""
        from app.database import async_session
        from app.models.season import SeasonRecord
        from app.models.task import Task

        show_name = "大追踪〜警视厅SSBC强行犯系〜 (2025) [tmdbid=293433]"
        src_show = f"/qa/src/{show_name}"
        src_s2 = f"{src_show}/Season 2"
        dst_show = f"/qa/dst/{show_name}"
        dst_s2 = f"{dst_show}/Season 2"

        async with async_session() as db:
            db.add(Task(id="t_ssbc", name="日剧巡检", source_path="/qa/src", status="completed"))
            await db.flush()
            db.add(SeasonRecord(
                id="rec_ssbc_s02",
                task_id="t_ssbc",
                show_name=show_name,
                show_path=src_show,
                tmdb_id="293433",
                season_number=2,
                season_path=src_s2,
                archive_target_path=dst_s2,
                total_episodes=9,
                local_episode_count=9,
                recognized_episodes_json="[1, 2, 3, 4, 5, 6, 7, 8, 9]",
                missing_episodes_json="[]",
                duplicate_episodes_json="[]",
                status="archive_ready",
                status_detail="两库合计已齐，源端含增量集 [3, 4, 5, 6, 7, 8, 9]",
                season_finished=True,
            ))
            await db.commit()

        src_s2_files = [
            {"name": "poster.jpg", "path": f"{src_s2}/poster.jpg", "isDirectory": False, "size": 444254},
            {"name": "season.nfo", "path": f"{src_s2}/season.nfo", "isDirectory": False, "size": 1628},
            # E01：与归档库完全同名同大小 (3650901920)
            {"name": "大追踪〜警视厅SSBC强行犯系〜 - S02E01 - The.Big.Chase.Tokyo.SSBC.Files.S02E01.1080p.friDay.WEB-DL.AAC2.0.H.264-CHDWEB-thumb.jpg", "path": f"{src_s2}/大追踪〜警视厅SSBC强行犯系〜 - S02E01 - The.Big.Chase.Tokyo.SSBC.Files.S02E01.1080p.friDay.WEB-DL.AAC2.0.H.264-CHDWEB-thumb.jpg", "isDirectory": False, "size": 45422},
            {"name": "大追踪〜警视厅SSBC强行犯系〜 - S02E01 - The.Big.Chase.Tokyo.SSBC.Files.S02E01.1080p.friDay.WEB-DL.AAC2.0.H.264-CHDWEB.jpg", "path": f"{src_s2}/大追踪〜警视厅SSBC强行犯系〜 - S02E01 - The.Big.Chase.Tokyo.SSBC.Files.S02E01.1080p.friDay.WEB-DL.AAC2.0.H.264-CHDWEB.jpg", "isDirectory": False, "size": 45422},
            {"name": "大追踪〜警视厅SSBC强行犯系〜 - S02E01 - The.Big.Chase.Tokyo.SSBC.Files.S02E01.1080p.friDay.WEB-DL.AAC2.0.H.264-CHDWEB.mkv", "path": f"{src_s2}/大追踪〜警视厅SSBC强行犯系〜 - S02E01 - The.Big.Chase.Tokyo.SSBC.Files.S02E01.1080p.friDay.WEB-DL.AAC2.0.H.264-CHDWEB.mkv", "isDirectory": False, "size": 3650901920},
            {"name": "大追踪〜警视厅SSBC强行犯系〜 - S02E01 - The.Big.Chase.Tokyo.SSBC.Files.S02E01.1080p.friDay.WEB-DL.AAC2.0.H.264-CHDWEB.nfo", "path": f"{src_s2}/大追踪〜警视厅SSBC强行犯系〜 - S02E01 - The.Big.Chase.Tokyo.SSBC.Files.S02E01.1080p.friDay.WEB-DL.AAC2.0.H.264-CHDWEB.nfo", "isDirectory": False, "size": 3246},
            # E02：整季包内为 CHDWEB，归档库已有 LINETV ADWeb，且源端还有历史残留 LINETV .jpg/.nfo
            {"name": "大追踪〜警视厅SSBC强行犯系〜 - S02E02 - The.Big.Chase.Tokyo.SSBC.Files.S02E02.1080p.friDay.WEB-DL.AAC2.0.H.264-CHDWEB.jpg", "path": f"{src_s2}/大追踪〜警视厅SSBC强行犯系〜 - S02E02 - The.Big.Chase.Tokyo.SSBC.Files.S02E02.1080p.friDay.WEB-DL.AAC2.0.H.264-CHDWEB.jpg", "isDirectory": False, "size": 63503},
            {"name": "大追踪〜警视厅SSBC强行犯系〜 - S02E02 - The.Big.Chase.Tokyo.SSBC.Files.S02E02.1080p.friDay.WEB-DL.AAC2.0.H.264-CHDWEB.mkv", "path": f"{src_s2}/大追踪〜警视厅SSBC强行犯系〜 - S02E02 - The.Big.Chase.Tokyo.SSBC.Files.S02E02.1080p.friDay.WEB-DL.AAC2.0.H.264-CHDWEB.mkv", "isDirectory": False, "size": 3630407740},
            {"name": "大追踪〜警视厅SSBC强行犯系〜 - S02E02 - The.Big.Chase.Tokyo.SSBC.Files.S02E02.1080p.friDay.WEB-DL.AAC2.0.H.264-CHDWEB.nfo", "path": f"{src_s2}/大追踪〜警视厅SSBC强行犯系〜 - S02E02 - The.Big.Chase.Tokyo.SSBC.Files.S02E02.1080p.friDay.WEB-DL.AAC2.0.H.264-CHDWEB.nfo", "isDirectory": False, "size": 3152},
            {"name": "大追踪〜警视厅SSBC强行犯系〜 - S02E02 - The.Big.Chase.Tokyo.SSBC.Files.S02E02.2026.1080p.LINETV.WEB-DL.H264.AAC-ADWeb.jpg", "path": f"{src_s2}/大追踪〜警视厅SSBC强行犯系〜 - S02E02 - The.Big.Chase.Tokyo.SSBC.Files.S02E02.2026.1080p.LINETV.WEB-DL.H264.AAC-ADWeb.jpg", "isDirectory": False, "size": 52585},
            {"name": "大追踪〜警视厅SSBC强行犯系〜 - S02E02 - The.Big.Chase.Tokyo.SSBC.Files.S02E02.2026.1080p.LINETV.WEB-DL.H264.AAC-ADWeb.nfo", "path": f"{src_s2}/大追踪〜警视厅SSBC强行犯系〜 - S02E02 - The.Big.Chase.Tokyo.SSBC.Files.S02E02.2026.1080p.LINETV.WEB-DL.H264.AAC-ADWeb.nfo", "isDirectory": False, "size": 3152},
        ]
        for ep in range(3, 10):
            stem = f"大追踪〜警视厅SSBC强行犯系〜 - S02E{ep:02d} - The.Big.Chase.Tokyo.SSBC.Files.S02E{ep:02d}.1080p.friDay.WEB-DL.AAC2.0.H.264-CHDWEB"
            src_s2_files.extend([
                {"name": f"{stem}.jpg", "path": f"{src_s2}/{stem}.jpg", "isDirectory": False, "size": 50000},
                {"name": f"{stem}.mkv", "path": f"{src_s2}/{stem}.mkv", "isDirectory": False, "size": 3280000000},
                {"name": f"{stem}.nfo", "path": f"{src_s2}/{stem}.nfo", "isDirectory": False, "size": 3100},
            ])

        dst_s2_files = [
            {"name": "poster.jpg", "path": f"{dst_s2}/poster.jpg", "isDirectory": False, "size": 444254},
            {"name": "season.nfo", "path": f"{dst_s2}/season.nfo", "isDirectory": False, "size": 1628},
            {"name": "大追踪〜警视厅SSBC强行犯系〜 - S02E01 - The.Big.Chase.Tokyo.SSBC.Files.S02E01.1080p.friDay.WEB-DL.AAC2.0.H.264-CHDWEB-thumb.jpg", "path": f"{dst_s2}/大追踪〜警视厅SSBC强行犯系〜 - S02E01 - The.Big.Chase.Tokyo.SSBC.Files.S02E01.1080p.friDay.WEB-DL.AAC2.0.H.264-CHDWEB-thumb.jpg", "isDirectory": False, "size": 45422},
            {"name": "大追踪〜警视厅SSBC强行犯系〜 - S02E01 - The.Big.Chase.Tokyo.SSBC.Files.S02E01.1080p.friDay.WEB-DL.AAC2.0.H.264-CHDWEB.mkv", "path": f"{dst_s2}/大追踪〜警视厅SSBC强行犯系〜 - S02E01 - The.Big.Chase.Tokyo.SSBC.Files.S02E01.1080p.friDay.WEB-DL.AAC2.0.H.264-CHDWEB.mkv", "isDirectory": False, "size": 3650901920},
            {"name": "大追踪〜警视厅SSBC强行犯系〜 - S02E01 - The.Big.Chase.Tokyo.SSBC.Files.S02E01.1080p.friDay.WEB-DL.AAC2.0.H.264-CHDWEB.nfo", "path": f"{dst_s2}/大追踪〜警视厅SSBC强行犯系〜 - S02E01 - The.Big.Chase.Tokyo.SSBC.Files.S02E01.1080p.friDay.WEB-DL.AAC2.0.H.264-CHDWEB.nfo", "isDirectory": False, "size": 3246},
            {"name": "大追踪〜警视厅SSBC强行犯系〜 - S02E02 - The.Big.Chase.Tokyo.SSBC.Files.S02E02.2026.1080p.LINETV.WEB-DL.H264.AAC-ADWeb.jpg", "path": f"{dst_s2}/大追踪〜警视厅SSBC强行犯系〜 - S02E02 - The.Big.Chase.Tokyo.SSBC.Files.S02E02.2026.1080p.LINETV.WEB-DL.H264.AAC-ADWeb.jpg", "isDirectory": False, "size": 52585},
            {"name": "大追踪〜警视厅SSBC强行犯系〜 - S02E02 - The.Big.Chase.Tokyo.SSBC.Files.S02E02.2026.1080p.LINETV.WEB-DL.H264.AAC-ADWeb.mkv", "path": f"{dst_s2}/大追踪〜警视厅SSBC强行犯系〜 - S02E02 - The.Big.Chase.Tokyo.SSBC.Files.S02E02.2026.1080p.LINETV.WEB-DL.H264.AAC-ADWeb.mkv", "isDirectory": False, "size": 1184776616},
            {"name": "大追踪〜警视厅SSBC强行犯系〜 - S02E02 - The.Big.Chase.Tokyo.SSBC.Files.S02E02.2026.1080p.LINETV.WEB-DL.H264.AAC-ADWeb.nfo", "path": f"{dst_s2}/大追踪〜警视厅SSBC强行犯系〜 - S02E02 - The.Big.Chase.Tokyo.SSBC.Files.S02E02.2026.1080p.LINETV.WEB-DL.H264.AAC-ADWeb.nfo", "isDirectory": False, "size": 3152},
        ]

        disk = _FakeCD2({
            "/qa/src": [{"name": show_name, "path": src_show, "isDirectory": True}],
            src_show: [{"name": "Season 2", "path": src_s2, "isDirectory": True}],
            src_s2: src_s2_files,
            dst_show: [{"name": "Season 2", "path": dst_s2, "isDirectory": True}],
            dst_s2: dst_s2_files,
        })

        with patch("app.api.archive.CloudDrive2Client", return_value=disk):
            prev = (await self.http.post("/api/archive/preview", json={
                "season_record_ids": ["rec_ssbc_s02"],
                "task_id": "t_ssbc",
            })).json()
            self.assertTrue(prev["ok"], f"整季包跨库重叠增量合并预检不应受阻: {prev}")
            it = prev["items"][0]
            self.assertEqual(it["mode_label"], "增量去重合并")
            self.assertEqual(it["overlap_episodes"], [1, 2])
            self.assertEqual(len(it["regular_files_to_move"]), 21)
            self.assertEqual(len(it["redundant_files_to_clean"]), 11)
            self.assertTrue(any("跨库重叠自动去重" in ln for ln in it["summary_lines"]))

            exe = (await self.http.post("/api/archive/execute", json={
                "season_record_ids": ["rec_ssbc_s02"],
                "plan_id": prev["plan_id"],
            })).json()
            self.assertTrue(exe["ok"], f"执行应成功完成增量去重合并: {exe}")
            self.assertEqual(exe["results"][0]["outcome"], "archived")
            self.assertTrue(exe["results"][0]["cleanup_result"]["season_dir_cleaned"])

            # 目标季应包含原有 8 个文件 + 新增 21 个文件 = 29 个文件，且 E02 仍为原有 LINETV 版本零覆盖
            dst_names = [x["name"] for x in disk.entries[dst_s2]]
            self.assertEqual(len(dst_names), 29)
            self.assertIn("大追踪〜警视厅SSBC强行犯系〜 - S02E02 - The.Big.Chase.Tokyo.SSBC.Files.S02E02.2026.1080p.LINETV.WEB-DL.H264.AAC-ADWeb.mkv", dst_names)
            self.assertNotIn("大追踪〜警视厅SSBC强行犯系〜 - S02E02 - The.Big.Chase.Tokyo.SSBC.Files.S02E02.1080p.friDay.WEB-DL.AAC2.0.H.264-CHDWEB.mkv", dst_names)
            # 源季目录已彻底清空销毁
            self.assertNotIn(src_s2, disk.entries)

    async def test_02_non_contiguous_overlap_and_unique_subtitle_preserved(self):
        """非连续重叠（E01/E02/E06 已在归档库）且重叠集带有目标缺失的外挂字幕 -> 外挂字幕迁入保全，视频自动去重."""
        from app.database import async_session
        from app.models.season import SeasonRecord
        from app.models.task import Task

        async with async_session() as db:
            db.add(Task(id="t_cos", name="非连续重叠", source_path="/qa/src", status="completed"))
            await db.flush()
            db.add(SeasonRecord(
                id="rec_cos_s02",
                task_id="t_cos",
                show_name="美妆搭档情人 (2024) [tmdbid=259131]",
                show_path="/qa/src/美妆搭档情人",
                tmdb_id="259131",
                season_number=2,
                season_path="/qa/src/美妆搭档情人/Season 2",
                archive_target_path="/qa/dst/美妆搭档情人/Season 2",
                total_episodes=4,
                local_episode_count=4,
                recognized_episodes_json="[1, 2, 3, 4]",
                status="archive_ready",
                season_finished=True,
            ))
            await db.commit()

        disk = _FakeCD2({
            "/qa/src": [{"name": "美妆搭档情人", "path": "/qa/src/美妆搭档情人", "isDirectory": True}],
            "/qa/src/美妆搭档情人": [{"name": "Season 2", "path": "/qa/src/美妆搭档情人/Season 2", "isDirectory": True}],
            "/qa/src/美妆搭档情人/Season 2": [
                {"name": "Cosmetic.S02E01.CHDWEB.mkv", "path": "/qa/src/美妆搭档情人/Season 2/Cosmetic.S02E01.CHDWEB.mkv", "isDirectory": False, "size": 800},
                {"name": "Cosmetic.S02E01.CHDWEB.chs.srt", "path": "/qa/src/美妆搭档情人/Season 2/Cosmetic.S02E01.CHDWEB.chs.srt", "isDirectory": False, "size": 20},
                {"name": "Cosmetic.S02E02.CHDWEB.mkv", "path": "/qa/src/美妆搭档情人/Season 2/Cosmetic.S02E02.CHDWEB.mkv", "isDirectory": False, "size": 820},
                {"name": "Cosmetic.S02E03.CHDWEB.mkv", "path": "/qa/src/美妆搭档情人/Season 2/Cosmetic.S02E03.CHDWEB.mkv", "isDirectory": False, "size": 850},
                {"name": "Cosmetic.S02E04.CHDWEB.mkv", "path": "/qa/src/美妆搭档情人/Season 2/Cosmetic.S02E04.CHDWEB.mkv", "isDirectory": False, "size": 860},
            ],
            "/qa/dst/美妆搭档情人": [{"name": "Season 2", "path": "/qa/dst/美妆搭档情人/Season 2", "isDirectory": True}],
            "/qa/dst/美妆搭档情人/Season 2": [
                {"name": "Cosmetic.S02E01.UBWEB.mkv", "path": "/qa/dst/美妆搭档情人/Season 2/Cosmetic.S02E01.UBWEB.mkv", "isDirectory": False, "size": 800},
                {"name": "Cosmetic.S02E03.UBWEB.mkv", "path": "/qa/dst/美妆搭档情人/Season 2/Cosmetic.S02E03.UBWEB.mkv", "isDirectory": False, "size": 850},
            ],
        })

        with patch("app.api.archive.CloudDrive2Client", return_value=disk):
            prev = (await self.http.post("/api/archive/preview", json={
                "season_record_ids": ["rec_cos_s02"],
                "task_id": "t_cos",
            })).json()
            self.assertTrue(prev["ok"])
            self.assertEqual(prev["items"][0]["overlap_episodes"], [1, 3])
            exe = (await self.http.post("/api/archive/execute", json={
                "season_record_ids": ["rec_cos_s02"],
                "plan_id": prev["plan_id"],
            })).json()
            self.assertTrue(exe["ok"])
            dst_names = [x["name"] for x in disk.entries["/qa/dst/美妆搭档情人/Season 2"]]
            self.assertIn("Cosmetic.S02E01.CHDWEB.chs.srt", dst_names, "重叠集的独有外挂字幕必须迁入归档库保全")
            self.assertIn("Cosmetic.S02E02.CHDWEB.mkv", dst_names)
            self.assertIn("Cosmetic.S02E04.CHDWEB.mkv", dst_names)
            self.assertNotIn("Cosmetic.S02E01.CHDWEB.mkv", dst_names)

    async def test_03_safety_redlines_size_mismatch_distinct_cut_and_verify_failure(self):
        """安全红线：同名异体积拦截、独立剪辑版不误删、后验缺件时严禁删除源端重叠视频."""
        from app.database import async_session
        from app.models.season import SeasonRecord
        from app.models.task import Task

        async with async_session() as db:
            db.add(Task(id="t_safe", name="安全红线", source_path="/qa/src", status="completed"))
            await db.flush()
            db.add_all([
                SeasonRecord(
                    id="rec_size_diff",
                    task_id="t_safe",
                    show_name="同名异体积剧",
                    show_path="/qa/src/同名异体积剧",
                    tmdb_id="9001",
                    season_number=1,
                    season_path="/qa/src/同名异体积剧/Season 1",
                    archive_target_path="/qa/dst/同名异体积剧/Season 1",
                    total_episodes=2,
                    local_episode_count=2,
                    recognized_episodes_json="[1, 2]",
                    status="archive_ready",
                    season_finished=True,
                ),
                SeasonRecord(
                    id="rec_dir_cut",
                    task_id="t_safe",
                    show_name="导演剪辑剧",
                    show_path="/qa/src/导演剪辑剧",
                    tmdb_id="9002",
                    season_number=1,
                    season_path="/qa/src/导演剪辑剧/Season 1",
                    archive_target_path="/qa/dst/导演剪辑剧/Season 1",
                    total_episodes=2,
                    local_episode_count=2,
                    recognized_episodes_json="[1, 2]",
                    status="archive_ready",
                    season_finished=True,
                ),
                SeasonRecord(
                    id="rec_drop_verify",
                    task_id="t_safe",
                    show_name="丢包保护剧",
                    show_path="/qa/src/丢包保护剧",
                    tmdb_id="9003",
                    season_number=1,
                    season_path="/qa/src/丢包保护剧/Season 1",
                    archive_target_path="/qa/dst/丢包保护剧/Season 1",
                    total_episodes=2,
                    local_episode_count=2,
                    recognized_episodes_json="[1, 2]",
                    status="archive_ready",
                    season_finished=True,
                ),
            ])
            await db.commit()

        disk = _FakeCD2WithDropSingle({
            "/qa/src/同名异体积剧/Season 1": [
                {"name": "Diff.S01E01.mkv", "path": "/qa/src/同名异体积剧/Season 1/Diff.S01E01.mkv", "isDirectory": False, "size": 500},
                {"name": "Diff.S01E02.mkv", "path": "/qa/src/同名异体积剧/Season 1/Diff.S01E02.mkv", "isDirectory": False, "size": 500},
            ],
            "/qa/dst/同名异体积剧": [{"name": "Season 1", "path": "/qa/dst/同名异体积剧/Season 1", "isDirectory": True}],
            "/qa/dst/同名异体积剧/Season 1": [
                {"name": "Diff.S01E01.mkv", "path": "/qa/dst/同名异体积剧/Season 1/Diff.S01E01.mkv", "isDirectory": False, "size": 100},
            ],
            "/qa/src/导演剪辑剧/Season 1": [
                {"name": "Cut.S01E01.DirectorCut.mkv", "path": "/qa/src/导演剪辑剧/Season 1/Cut.S01E01.DirectorCut.mkv", "isDirectory": False, "size": 900},
                {"name": "Cut.S01E02.WEB-DL.mkv", "path": "/qa/src/导演剪辑剧/Season 1/Cut.S01E02.WEB-DL.mkv", "isDirectory": False, "size": 500},
            ],
            "/qa/dst/导演剪辑剧": [{"name": "Season 1", "path": "/qa/dst/导演剪辑剧/Season 1", "isDirectory": True}],
            "/qa/dst/导演剪辑剧/Season 1": [
                {"name": "Cut.S01E01.WEB-DL.mkv", "path": "/qa/dst/导演剪辑剧/Season 1/Cut.S01E01.WEB-DL.mkv", "isDirectory": False, "size": 500},
            ],
            "/qa/src/丢包保护剧/Season 1": [
                {"name": "Drop.S01E01.mkv", "path": "/qa/src/丢包保护剧/Season 1/Drop.S01E01.mkv", "isDirectory": False, "size": 300},
                {"name": "Drop.S01E02.mkv", "path": "/qa/src/丢包保护剧/Season 1/Drop.S01E02.mkv", "isDirectory": False, "size": 300},
            ],
            "/qa/dst/丢包保护剧": [{"name": "Season 1", "path": "/qa/dst/丢包保护剧/Season 1", "isDirectory": True}],
            "/qa/dst/丢包保护剧/Season 1": [
                {"name": "Drop.S01E01.mkv", "path": "/qa/dst/丢包保护剧/Season 1/Drop.S01E01.mkv", "isDirectory": False, "size": 300},
            ],
        }, drop_single_move_name="Drop.S01E02.mkv")

        with patch("app.api.archive.CloudDrive2Client", return_value=disk):
            prev = (await self.http.post("/api/archive/preview", json={
                "season_record_ids": ["rec_size_diff", "rec_dir_cut", "rec_drop_verify"],
                "task_id": "t_safe",
            })).json()
            by_id = {it["season_record_id"]: it for it in prev["items"]}
            # 1) 同名异体积必须硬拦截且不可强制
            self.assertFalse(by_id["rec_size_diff"]["executable"])
            self.assertFalse(by_id["rec_size_diff"]["can_force_archive"])
            self.assertIn("大小不一致", by_id["rec_size_diff"]["block_reason"])
            # 2) DirectorCut 属不同内容版本，常规模式不静默当冗余删掉，可人工强制双版本共存
            self.assertFalse(by_id["rec_dir_cut"]["executable"])
            self.assertTrue(by_id["rec_dir_cut"]["can_force_archive"])
            # 3) 丢包保护剧预检通过，但执行时 Drop.S01E02.mkv 未实际落盘 -> 绝不能删除源端 Drop.S01E01.mkv！
            self.assertTrue(by_id["rec_drop_verify"]["executable"])
            exe = (await self.http.post("/api/archive/execute", json={
                "season_record_ids": ["rec_drop_verify"],
                "plan_id": prev["plan_id"],
            })).json()
            self.assertFalse(exe["ok"])
            self.assertEqual(disk.delete_calls, [], "目标后验缺失计划视频时，严禁删除源端任何重叠文件")


if __name__ == "__main__":
    unittest.main()
