"""v2.5.97 智能分段完整性识别、免手动自动归档与残缺单分段自动转缺集待补回归测试。"""
from __future__ import annotations

import atexit
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.abspath("."))
sys.stdout.reconfigure(encoding="utf-8")

_TMP_V2597_DATA_DIR = tempfile.mkdtemp(prefix="mf-test-v2597-")
atexit.register(shutil.rmtree, _TMP_V2597_DATA_DIR, True)
os.environ.update(
    MF_DATA_DIR=_TMP_V2597_DATA_DIR,
    MF_SOURCE_ROOT="/qa/src",
    MF_ARCHIVE_ROOT="/qa/dst",
    MF_LIBRARY_ROOT="/qa/dst",
    MF_AUTH_TOKEN="fixture",
)

from tests.test_archiver import _FakeCD2
from app.core.episode_parser import detect_segment_part
from app.core.inspector import run_inspection
from app.core.segments import analyze_regular_segment_integrity, is_story_arc_episode_title_part


class SmartSegmentAutoArchiveTests(unittest.IsolatedAsyncioTestCase):
    """覆盖 6 类真实受阻剧集的全自动放行与残缺单分段自动转缺集待补闭环。"""

    async def asyncSetUp(self):
        os.environ.update(
            MF_DATA_DIR=_TMP_V2597_DATA_DIR,
            MF_SOURCE_ROOT="/qa/src",
            MF_ARCHIVE_ROOT="/qa/dst",
            MF_LIBRARY_ROOT="/qa/dst",
            MF_AUTH_TOKEN="fixture",
        )
        from app.config import get_settings

        get_settings.cache_clear()
        import httpx
        from app.database import Base, engine, init_db
        from app.main import app
        from app.api.archive import _ARCHIVE_PREVIEW_PLANS, _COMPLETED_PLAN_SEASONS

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

    def test_party_word_boundary_and_story_arc_detection(self):
        """英文词 Party / Apartment 不误吸为分段；Finale.Part.2 / Elevation.Part.1 准确识别为篇章副标题。"""
        self.assertEqual(
            detect_segment_part("女子推理社.收官派对.SHErlock.S02E01.Party.2024.1080p.mp4"),
            (None, ""),
        )
        self.assertEqual(detect_segment_part("Apartment.404.S01E01.1080p.mkv"), (None, ""))
        self.assertEqual(detect_segment_part("Show.S01E01.Part.B.mkv"), (2, "PartB"))
        self.assertEqual(
            detect_segment_part("喜剧之王单口季 - S03E01-part4 - The.King.of.Stand-up.Comedy.2026.S03E01.part4.1080p.mp4"),
            (4, "Part4"),
        )

        self.assertTrue(
            is_story_arc_episode_title_part(
                "厨艺大师 - S16E18-Part2 - MasterChef.US.S16E18.Finale.Part.2.1080p.DSNP.WEB-DL.DDP5.1.H.264-NTb.mkv"
            )
        )
        self.assertTrue(is_story_arc_episode_title_part("Show.S03E08.Elevation.Part.1.mkv"))
        self.assertFalse(
            is_story_arc_episode_title_part(
                "喜剧之王单口季 - S03E01-part4 - The.King.of.Stand-up.Comedy.2026.S03E01.part4.1080p.WEB-DL.H264.AAC-PTerWEB.mp4"
            )
        )
        self.assertFalse(
            is_story_arc_episode_title_part(
                "无限超越班 - S01E01-Part1 - Memories.Beyond.Horizon.S01E01.Part1.2022.1080p.WEB-DL.mp4"
            )
        )

        # 跨相邻集连续配对：E01->Part1, E02->Part2
        seq_res = analyze_regular_segment_integrity(
            [
                {"name": "Variety.S01E01.Part1.mp4", "size": 500, "isDirectory": False},
                {"name": "Variety.S01E02.Part2.mp4", "size": 500, "isDirectory": False},
            ],
            season_number=1,
            total_episodes=2,
        )
        self.assertTrue(seq_res["is_complete"])
        self.assertEqual(seq_res["sequential_paired_episodes"], [1, 2])

    async def test_batch_preview_and_execute_auto_handles_all_six_real_world_patterns(self):
        """批量预检与执行：5 类合法分段全自动放行归档，1 类孤立残缺 part4 自动自愈转入缺集待补。"""
        from app.database import async_session
        from app.models.season import SeasonRecord
        from app.models.task import Task

        async with async_session() as db:
            db.add(Task(id="t_seg6", name="智能分段任务", source_path="/qa/src", status="completed"))
            await db.flush()
            records = [
                SeasonRecord(
                    id="r_masterchef",
                    task_id="t_seg6",
                    show_name="厨艺大师 (2010) [tmdbid=40290]",
                    show_path="/qa/src/厨艺大师 (2010) [tmdbid=40290]",
                    tmdb_id="40290",
                    season_number=16,
                    season_path="/qa/src/厨艺大师 (2010) [tmdbid=40290]/Season 16",
                    archive_target_path="/qa/dst/厨艺大师 (2010) [tmdbid=40290]/Season 16",
                    total_episodes=2,
                    local_episode_count=2,
                    recognized_episodes_json="[17, 18]",
                    status="archive_ready",
                    season_finished=True,
                ),
                SeasonRecord(
                    id="r_blindbox",
                    task_id="t_seg6",
                    show_name="盲盒旅行局 (2024) [tmdbid=270737]",
                    show_path="/qa/src/盲盒旅行局 (2024) [tmdbid=270737]",
                    tmdb_id="270737",
                    season_number=1,
                    season_path="/qa/src/盲盒旅行局 (2024) [tmdbid=270737]/Season 1",
                    archive_target_path="/qa/dst/盲盒旅行局 (2024) [tmdbid=270737]/Season 1",
                    total_episodes=2,
                    local_episode_count=2,
                    recognized_episodes_json="[1, 2]",
                    status="archive_ready",
                    season_finished=True,
                ),
                SeasonRecord(
                    id="r_sherlock",
                    task_id="t_seg6",
                    show_name="女子推理社 (2023) [tmdbid=224755]",
                    show_path="/qa/src/女子推理社 (2023) [tmdbid=224755]",
                    tmdb_id="224755",
                    season_number=1,
                    season_path="/qa/src/女子推理社 (2023) [tmdbid=224755]/Season 1",
                    archive_target_path="/qa/dst/女子推理社 (2023) [tmdbid=224755]/Season 1",
                    total_episodes=2,
                    local_episode_count=4,
                    recognized_episodes_json="[1, 2]",
                    status="archive_ready",
                    season_finished=True,
                ),
                SeasonRecord(
                    id="r_memories",
                    task_id="t_seg6",
                    show_name="无限超越班 (2022) [tmdbid=216487]",
                    show_path="/qa/src/无限超越班 (2022) [tmdbid=216487]",
                    tmdb_id="216487",
                    season_number=1,
                    season_path="/qa/src/无限超越班 (2022) [tmdbid=216487]/Season 1",
                    archive_target_path="/qa/dst/无限超越班 (2022) [tmdbid=216487]/Season 1",
                    total_episodes=2,
                    local_episode_count=4,
                    recognized_episodes_json="[1, 2]",
                    status="archive_ready",
                    season_finished=True,
                ),
                SeasonRecord(
                    id="r_standup_orphan",
                    task_id="t_seg6",
                    show_name="喜剧之王单口季 (2024) [tmdbid=261391]",
                    show_path="/qa/src/喜剧之王单口季 (2024) [tmdbid=261391]",
                    tmdb_id="261391",
                    season_number=3,
                    season_path="/qa/src/喜剧之王单口季 (2024) [tmdbid=261391]/Season 3",
                    archive_target_path="/qa/dst/喜剧之王单口季 (2024) [tmdbid=261391]/Season 3",
                    total_episodes=3,
                    local_episode_count=3,
                    recognized_episodes_json="[1, 2, 3]",
                    status="archive_ready",
                    season_finished=True,
                ),
            ]
            db.add_all(records)
            await db.commit()

        disk = _FakeCD2({
            "/qa/src": [
                {"name": "厨艺大师 (2010) [tmdbid=40290]", "path": "/qa/src/厨艺大师 (2010) [tmdbid=40290]", "isDirectory": True},
                {"name": "盲盒旅行局 (2024) [tmdbid=270737]", "path": "/qa/src/盲盒旅行局 (2024) [tmdbid=270737]", "isDirectory": True},
                {"name": "女子推理社 (2023) [tmdbid=224755]", "path": "/qa/src/女子推理社 (2023) [tmdbid=224755]", "isDirectory": True},
                {"name": "无限超越班 (2022) [tmdbid=216487]", "path": "/qa/src/无限超越班 (2022) [tmdbid=216487]", "isDirectory": True},
                {"name": "喜剧之王单口季 (2024) [tmdbid=261391]", "path": "/qa/src/喜剧之王单口季 (2024) [tmdbid=261391]", "isDirectory": True},
            ],
            "/qa/dst": [],
            "/qa/src/厨艺大师 (2010) [tmdbid=40290]": [
                {"name": "Season 16", "path": "/qa/src/厨艺大师 (2010) [tmdbid=40290]/Season 16", "isDirectory": True},
            ],
            "/qa/src/厨艺大师 (2010) [tmdbid=40290]/Season 16": [
                {"name": "厨艺大师 - S16E17 - MasterChef.US.S16E17.1080p.DSNP.WEB-DL.mkv", "path": "/qa/src/厨艺大师 (2010) [tmdbid=40290]/Season 16/厨艺大师 - S16E17 - MasterChef.US.S16E17.1080p.DSNP.WEB-DL.mkv", "isDirectory": False, "size": 500},
                {"name": "厨艺大师 - S16E18-Part2 - MasterChef.US.S16E18.Finale.Part.2.1080p.DSNP.WEB-DL.DDP5.1.H.264-NTb.mkv", "path": "/qa/src/厨艺大师 (2010) [tmdbid=40290]/Season 16/厨艺大师 - S16E18-Part2 - MasterChef.US.S16E18.Finale.Part.2.1080p.DSNP.WEB-DL.DDP5.1.H.264-NTb.mkv", "isDirectory": False, "size": 500},
            ],
            "/qa/src/盲盒旅行局 (2024) [tmdbid=270737]": [
                {"name": "Season 1", "path": "/qa/src/盲盒旅行局 (2024) [tmdbid=270737]/Season 1", "isDirectory": True},
            ],
            "/qa/src/盲盒旅行局 (2024) [tmdbid=270737]/Season 1": [
                {"name": "盲盒旅行局 - S01E01 - Blindbox.Travel.Bureau.S01E01.mp4", "path": "/qa/src/盲盒旅行局 (2024) [tmdbid=270737]/Season 1/盲盒旅行局 - S01E01 - Blindbox.Travel.Bureau.S01E01.mp4", "isDirectory": False, "size": 500},
                {"name": "盲盒旅行局 - S01E02 - Blindbox.Travel.Bureau.S01E02.mp4", "path": "/qa/src/盲盒旅行局 (2024) [tmdbid=270737]/Season 1/盲盒旅行局 - S01E02 - Blindbox.Travel.Bureau.S01E02.mp4", "isDirectory": False, "size": 500},
                {"name": "[盲盒旅行局 加更] - S01E01-Part1 - Extra.Version.Part1.mp4", "path": "/qa/src/盲盒旅行局 (2024) [tmdbid=270737]/Season 1/[盲盒旅行局 加更] - S01E01-Part1 - Extra.Version.Part1.mp4", "isDirectory": False, "size": 200},
                {"name": "[盲盒旅行局 福利局] - S01E01-Part1 - Plus.Part1.mp4", "path": "/qa/src/盲盒旅行局 (2024) [tmdbid=270737]/Season 1/[盲盒旅行局 福利局] - S01E01-Part1 - Plus.Part1.mp4", "isDirectory": False, "size": 200},
            ],
            "/qa/src/女子推理社 (2023) [tmdbid=224755]": [
                {"name": "Season 1", "path": "/qa/src/女子推理社 (2023) [tmdbid=224755]/Season 1", "isDirectory": True},
            ],
            "/qa/src/女子推理社 (2023) [tmdbid=224755]/Season 1": [
                {"name": "女子推理社 - S01E01 - SHErlock.S01E01.2023.2160p.mp4", "path": "/qa/src/女子推理社 (2023) [tmdbid=224755]/Season 1/女子推理社 - S01E01 - SHErlock.S01E01.2023.2160p.mp4", "isDirectory": False, "size": 800},
                {"name": "女子推理社 - S01E02 - SHErlock.S01E02.2023.2160p.mp4", "path": "/qa/src/女子推理社 (2023) [tmdbid=224755]/Season 1/女子推理社 - S01E02 - SHErlock.S01E02.2023.2160p.mp4", "isDirectory": False, "size": 800},
                {"name": "女子推理社 - S01E02-Part1 - SHErlock.S01E02.Part1.2023.2160p.mp4", "path": "/qa/src/女子推理社 (2023) [tmdbid=224755]/Season 1/女子推理社 - S01E02-Part1 - SHErlock.S01E02.Part1.2023.2160p.mp4", "isDirectory": False, "size": 400},
                {"name": "女子推理社 - S01E02-Part2 - SHErlock.S01E02.Part2.2023.2160p.mp4", "path": "/qa/src/女子推理社 (2023) [tmdbid=224755]/Season 1/女子推理社 - S01E02-Part2 - SHErlock.S01E02.Part2.2023.2160p.mp4", "isDirectory": False, "size": 400},
            ],
            "/qa/src/无限超越班 (2022) [tmdbid=216487]": [
                {"name": "Season 1", "path": "/qa/src/无限超越班 (2022) [tmdbid=216487]/Season 1", "isDirectory": True},
            ],
            "/qa/src/无限超越班 (2022) [tmdbid=216487]/Season 1": [
                {"name": "无限超越班 - S01E01-Part1 - Memories.Beyond.Horizon.S01E01.Part1.2022.1080p.mp4", "path": "/qa/src/无限超越班 (2022) [tmdbid=216487]/Season 1/无限超越班 - S01E01-Part1 - Memories.Beyond.Horizon.S01E01.Part1.2022.1080p.mp4", "isDirectory": False, "size": 400},
                {"name": "无限超越班 - S01E01-Part2 - Memories.Beyond.Horizon.S01E01.Part2.2022.1080p.mp4", "path": "/qa/src/无限超越班 (2022) [tmdbid=216487]/Season 1/无限超越班 - S01E01-Part2 - Memories.Beyond.Horizon.S01E01.Part2.2022.1080p.mp4", "isDirectory": False, "size": 400},
                {"name": "无限超越班 - S01E02 - Memories.Beyond.Horizon.S01E02.2022.1080p.mp4", "path": "/qa/src/无限超越班 (2022) [tmdbid=216487]/Season 1/无限超越班 - S01E02 - Memories.Beyond.Horizon.S01E02.2022.1080p.mp4", "isDirectory": False, "size": 800},
                {"name": "无限超越班 - S01E02-Part2 - Memories.Beyond.Horizon.S01E02.Part2.2022.1080p.mp4", "path": "/qa/src/无限超越班 (2022) [tmdbid=216487]/Season 1/无限超越班 - S01E02-Part2 - Memories.Beyond.Horizon.S01E02.Part2.2022.1080p.mp4", "isDirectory": False, "size": 400},
            ],
            "/qa/src/喜剧之王单口季 (2024) [tmdbid=261391]": [
                {"name": "Season 3", "path": "/qa/src/喜剧之王单口季 (2024) [tmdbid=261391]/Season 3", "isDirectory": True},
            ],
            "/qa/src/喜剧之王单口季 (2024) [tmdbid=261391]/Season 3": [
                {"name": "喜剧之王单口季 - S03E01-part4 - The.King.of.Stand-up.Comedy.2026.S03E01.part4.1080p.WEB-DL.H264.AAC-PTerWEB.mp4", "path": "/qa/src/喜剧之王单口季 (2024) [tmdbid=261391]/Season 3/喜剧之王单口季 - S03E01-part4 - The.King.of.Stand-up.Comedy.2026.S03E01.part4.1080p.WEB-DL.H264.AAC-PTerWEB.mp4", "isDirectory": False, "size": 250},
                {"name": "喜剧之王单口季 - S03E02 - The.King.of.Stand-up.Comedy.2026.S03E02.1080p.mp4", "path": "/qa/src/喜剧之王单口季 (2024) [tmdbid=261391]/Season 3/喜剧之王单口季 - S03E02 - The.King.of.Stand-up.Comedy.2026.S03E02.1080p.mp4", "isDirectory": False, "size": 800},
                {"name": "喜剧之王单口季 - S03E03 - The.King.of.Stand-up.Comedy.2026.S03E03.1080p.mp4", "path": "/qa/src/喜剧之王单口季 (2024) [tmdbid=261391]/Season 3/喜剧之王单口季 - S03E03 - The.King.of.Stand-up.Comedy.2026.S03E03.1080p.mp4", "isDirectory": False, "size": 800},
            ],
        })

        all_ids = ["r_masterchef", "r_blindbox", "r_sherlock", "r_memories", "r_standup_orphan"]
        with patch("app.api.archive.CloudDrive2Client", return_value=disk):
            prev = (await self.http.post("/api/archive/preview", json={
                "season_record_ids": all_ids,
                "task_id": "t_seg6",
                "force_archive": False,
            })).json()

            self.assertTrue(prev["ok"], prev)
            self.assertCountEqual(
                prev["executable_ids"],
                ["r_masterchef", "r_blindbox", "r_sherlock", "r_memories"],
            )
            self.assertEqual(prev["blocked_ids"], ["r_standup_orphan"])

            by_id = {it["season_record_id"]: it for it in prev["items"]}
            for ok_id in ("r_masterchef", "r_blindbox", "r_sherlock", "r_memories"):
                self.assertTrue(by_id[ok_id]["executable"], by_id[ok_id])
                self.assertTrue(
                    any("智能分段核验" in ln for ln in by_id[ok_id]["summary_lines"]),
                    by_id[ok_id]["summary_lines"],
                )

            orphan_item = by_id["r_standup_orphan"]
            self.assertFalse(orphan_item["executable"])
            self.assertTrue(orphan_item.get("auto_routed_to_download"))
            self.assertEqual(orphan_item["next_step"], "goto_download")
            self.assertEqual(orphan_item["current_category"], "download")
            self.assertIn("E01(仅Part4)", orphan_item["block_reason"])

            # 验证数据库中《喜剧之王单口季 S03》已自动自愈转入 download_needed 且 missing=[1]
            async with async_session() as db:
                healed = await db.get(SeasonRecord, "r_standup_orphan")
                self.assertEqual(healed.status, "download_needed")
                self.assertEqual(json.loads(healed.missing_episodes_json), [1])
                self.assertEqual(json.loads(healed.recognized_episodes_json), [2, 3])

            # 一键执行其余 4 部可执行剧集归档，全部成功入库
            exe = (await self.http.post("/api/archive/execute", json={
                "season_record_ids": prev["executable_ids"],
                "plan_id": prev["plan_id"],
            })).json()
            self.assertTrue(exe["ok"], exe)
            for r in exe["results"]:
                self.assertEqual(r["outcome"], "archived", r)

    async def test_inspector_routes_orphan_part_directly_to_download_needed(self):
        """初检扫描：当某集仅含孤立残缺分段（如 S03E01-part4）时，直接诊断为 download_needed 缺 [1] 集。"""
        disk = _FakeCD2({
            "/qa/src/喜剧之王单口季 (2024) [tmdbid=261391]": [
                {"name": "Season 3", "path": "/qa/src/喜剧之王单口季 (2024) [tmdbid=261391]/Season 3", "isDirectory": True},
            ],
            "/qa/src/喜剧之王单口季 (2024) [tmdbid=261391]/Season 3": [
                {"name": "喜剧之王单口季 - S03E01-part4 - The.King.of.Stand-up.Comedy.2026.S03E01.part4.1080p.mp4", "path": "/qa/src/喜剧之王单口季 (2024) [tmdbid=261391]/Season 3/喜剧之王单口季 - S03E01-part4 - The.King.of.Stand-up.Comedy.2026.S03E01.part4.1080p.mp4", "isDirectory": False, "size": 250000},
                {"name": "喜剧之王单口季 - S03E02 - The.King.of.Stand-up.Comedy.2026.S03E02.1080p.mp4", "path": "/qa/src/喜剧之王单口季 (2024) [tmdbid=261391]/Season 3/喜剧之王单口季 - S03E02 - The.King.of.Stand-up.Comedy.2026.S03E02.1080p.mp4", "isDirectory": False, "size": 800000},
                {"name": "喜剧之王单口季 - S03E03 - The.King.of.Stand-up.Comedy.2026.S03E03.1080p.mp4", "path": "/qa/src/喜剧之王单口季 (2024) [tmdbid=261391]/Season 3/喜剧之王单口季 - S03E03 - The.King.of.Stand-up.Comedy.2026.S03E03.1080p.mp4", "isDirectory": False, "size": 800000},
            ],
            "/qa/dst": [],
        })
        mp = AsyncMock()
        with patch(
            "app.core.inspector._fetch_seasons_by_tmdb_id",
            new=AsyncMock(return_value={3: {"total": 3, "finished": True, "season_year": 2024}}),
        ):
            res = await run_inspection(
                task_id="t_insp_seg",
                source_path="/qa/src/喜剧之王单口季 (2024) [tmdbid=261391]",
                cd2_client=disk,
                mp_client=mp,
                tmdb_client=AsyncMock(),
                archive_root="/qa/dst",
                global_source_root="/qa/src",
            )
        self.assertEqual(len(res.seasons), 1)
        s = res.seasons[0]
        self.assertEqual(s.status, "download_needed")
        self.assertEqual(s.missing_episodes, [1])
        self.assertEqual(s.recognized_episodes, [2, 3])
        self.assertIn("E01(仅Part4)", s.status_detail)

    async def test_cross_library_complementary_segment_incremental_merge(self):
        """跨库上下段互补：归档库已有 E01-Part1，源端补入 E01-Part2 + E02.Party，零冲突合并入库。"""
        from app.database import async_session
        from app.models.season import SeasonRecord
        from app.models.task import Task

        async with async_session() as db:
            db.add(Task(id="t_comp_seg", name="跨库互补分段", source_path="/qa/src", status="completed"))
            await db.flush()
            db.add(SeasonRecord(
                id="r_comp_seg",
                task_id="t_comp_seg",
                show_name="推理派对 [tmdbid=99001]",
                show_path="/qa/src/推理派对 [tmdbid=99001]",
                tmdb_id="99001",
                season_number=1,
                season_path="/qa/src/推理派对 [tmdbid=99001]/Season 1",
                archive_target_path="/qa/dst/推理派对 [tmdbid=99001]/Season 1",
                total_episodes=2,
                local_episode_count=2,
                recognized_episodes_json="[1, 2]",
                status="archive_ready",
                season_finished=True,
            ))
            await db.commit()

        disk = _FakeCD2({
            "/qa/src": [
                {"name": "推理派对 [tmdbid=99001]", "path": "/qa/src/推理派对 [tmdbid=99001]", "isDirectory": True},
            ],
            "/qa/src/推理派对 [tmdbid=99001]": [
                {"name": "Season 1", "path": "/qa/src/推理派对 [tmdbid=99001]/Season 1", "isDirectory": True},
            ],
            "/qa/src/推理派对 [tmdbid=99001]/Season 1": [
                {"name": "Mystery.S01E01.Part2.1080p.mp4", "path": "/qa/src/推理派对 [tmdbid=99001]/Season 1/Mystery.S01E01.Part2.1080p.mp4", "isDirectory": False, "size": 400},
                {"name": "Mystery.S01E02.Party.2024.1080p.mp4", "path": "/qa/src/推理派对 [tmdbid=99001]/Season 1/Mystery.S01E02.Party.2024.1080p.mp4", "isDirectory": False, "size": 800},
            ],
            "/qa/dst": [
                {"name": "推理派对 [tmdbid=99001]", "path": "/qa/dst/推理派对 [tmdbid=99001]", "isDirectory": True},
            ],
            "/qa/dst/推理派对 [tmdbid=99001]": [
                {"name": "Season 1", "path": "/qa/dst/推理派对 [tmdbid=99001]/Season 1", "isDirectory": True},
            ],
            "/qa/dst/推理派对 [tmdbid=99001]/Season 1": [
                {"name": "Mystery.S01E01.Part1.1080p.mp4", "path": "/qa/dst/推理派对 [tmdbid=99001]/Season 1/Mystery.S01E01.Part1.1080p.mp4", "isDirectory": False, "size": 400},
            ],
        })

        with patch("app.api.archive.CloudDrive2Client", return_value=disk):
            prev = (await self.http.post("/api/archive/preview", json={
                "season_record_ids": ["r_comp_seg"],
                "task_id": "t_comp_seg",
            })).json()
            self.assertTrue(prev["ok"], prev)
            exe = (await self.http.post("/api/archive/execute", json={
                "season_record_ids": ["r_comp_seg"],
                "plan_id": prev["plan_id"],
            })).json()
            self.assertTrue(exe["ok"], exe)
            dst_names = sorted(x["name"] for x in disk.entries["/qa/dst/推理派对 [tmdbid=99001]/Season 1"])
            self.assertEqual(
                dst_names,
                [
                    "Mystery.S01E01.Part1.1080p.mp4",
                    "Mystery.S01E01.Part2.1080p.mp4",
                    "Mystery.S01E02.Party.2024.1080p.mp4",
                ],
            )


if __name__ == "__main__":
    unittest.main()
