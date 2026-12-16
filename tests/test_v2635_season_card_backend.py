"""v2.6.35 剧集卡片信息与交互优化后端结构化字段与零分流漂移回归测试 (V03, V04, V06, V07)."""

from __future__ import annotations

import unittest
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.season_classifier import consolidate_seasons_to_work_records
from app.database import Base
from app.models.gap_fill import GapFillEpisode, GapFillSeasonRun
from app.models.season import SeasonRecord
from app.models.task import Task
from app.services.gap_fill_tracker import build_identity_key, compute_season_gap_fill_view


class TestV2635SeasonCardBackend(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)

    async def asyncTearDown(self) -> None:
        await self.engine.dispose()

    def test_v03_v04_structured_fields_and_zero_classification_drift(self) -> None:
        """V03/V04: 后端新增可选字段不改变 main_category/action_type，同时正确提供单位、外层标记与增量拆分。"""
        records = [
            # 1. 普通剧季因缺播期进入 period_review -> unit_kind 必须为 episode，不猜成 period
            {
                "id": "r-period-tv",
                "show_name": "海岸来信",
                "show_path": "/src/海岸来信",
                "tmdb_id": "1001",
                "season_number": 1,
                "season_path": "/src/海岸来信/Season 1",
                "total_episodes": 12,
                "local_episode_count": 12,
                "recognized_episodes": list(range(1, 13)),
                "missing_episodes": [],
                "duplicate_episodes": [],
                "status": "period_review",
                "status_detail": "播期资料待核实",
                "season_finished": False,
                "evidence": {
                    "broadcast_evidence": {
                        "status": "evidence_pending",
                        "undated_episodes": list(range(2, 13)),
                    }
                },
                "conflict": {},
            },
            # 2. 同季增量归档：源端有 E09-E12，归档有 E01-E10 -> S-A=[11,12], S∩A=[9,10], source_list_complete=True
            {
                "id": "r-inc",
                "show_name": "夏日站台",
                "show_path": "/src/夏日站台",
                "tmdb_id": "1002",
                "season_number": 1,
                "season_path": "/src/夏日站台/Season 1",
                "total_episodes": 12,
                "local_episode_count": 4,
                "recognized_episodes": list(range(1, 13)),
                "missing_episodes": [],
                "duplicate_episodes": [],
                "status": "archive_ready",
                "status_detail": "双库齐全",
                "season_finished": True,
                "evidence": {
                    "source_only_episodes": [9, 10, 11, 12],
                    "dual_archive_info": {"archived_episodes": list(range(1, 11))},
                    "broadcast_evidence": {"status": "finished", "schedule_verified": True},
                },
                "conflict": {},
            },
            # 3. 旧记录无 source_only_episodes -> source_list_complete=False（不伪造增量）
            {
                "id": "r-legacy-inc",
                "show_name": "旧版增量剧",
                "show_path": "/src/旧版增量剧",
                "tmdb_id": "1003",
                "season_number": 1,
                "season_path": "/src/旧版增量剧/Season 1",
                "total_episodes": 6,
                "local_episode_count": 6,
                "recognized_episodes": [1, 2, 3, 4, 5, 6],
                "missing_episodes": [],
                "duplicate_episodes": [],
                "status": "archive_ready",
                "status_detail": "旧记录",
                "season_finished": True,
                "evidence": {
                    "dual_archive_info": {"archived_episodes": [1, 2, 3]},
                },
                "conflict": {},
            },
            # 4. 剧集外层待收尾 -> is_outer_root_followup=True 且预测不再误称「源端已清理」
            {
                "id": "r-outer",
                "show_name": "外层收尾剧",
                "show_path": "/src/外层收尾剧",
                "tmdb_id": "1004",
                "season_number": 1,
                "season_path": "/src/外层收尾剧/Season 1",
                "total_episodes": 8,
                "local_episode_count": 0,
                "recognized_episodes": [],
                "missing_episodes": [],
                "duplicate_episodes": [],
                "status": "already_archived",
                "status_detail": "外层仍有海报",
                "season_finished": True,
                "evidence": {
                    "source_root_followup": True,
                },
                "conflict": {},
            },
            # 5. 连载去重待播文案验证（不再出现重复括号）
            {
                "id": "r-air",
                "show_name": "雨季之后",
                "show_path": "/src/雨季之后",
                "tmdb_id": "1005",
                "season_number": 2,
                "season_path": "/src/雨季之后/Season 2",
                "total_episodes": 12,
                "local_episode_count": 6,
                "recognized_episodes": [1, 2, 3, 4, 5, 6],
                "missing_episodes": [],
                "duplicate_episodes": [],
                "status": "airing",
                "status_detail": "连载中",
                "season_finished": False,
                "evidence": {
                    "broadcast_evidence": {
                        "status": "airing",
                        "schedule_verified": True,
                        "aired_episodes": [1, 2, 3, 4, 5, 6],
                        "upcoming_episodes": [7, 8, 9, 10, 11, 12],
                        "next_episode_number": 7,
                        "next_air_date": "2026-12-18",
                    }
                },
                "conflict": {},
            },
        ]

        work_recs, counts = consolidate_seasons_to_work_records(records)
        by_id = {w["id"]: w for w in work_recs}

        # 分类与动作资格 100% 保持原契约
        self.assertEqual(by_id["r-period-tv"]["main_category"], "anomaly")
        self.assertEqual(by_id["r-period-tv"]["unit_kind"], "episode")
        self.assertEqual(by_id["r-period-tv"]["card_reason_code"], "broadcast_evidence_pending")

        self.assertEqual(by_id["r-inc"]["main_category"], "archive")
        self.assertEqual(by_id["r-inc"]["action_type"], "archive")
        cov_inc = by_id["r-inc"]["coverage_breakdown"]
        self.assertTrue(cov_inc["source_list_complete"])
        self.assertEqual(cov_inc["source_only_episodes"], [11, 12])
        self.assertEqual(cov_inc["overlap_episodes"], [9, 10])
        self.assertEqual(cov_inc["archive_only_episodes"], list(range(1, 9)))

        self.assertEqual(by_id["r-legacy-inc"]["main_category"], "archive")
        self.assertFalse(by_id["r-legacy-inc"]["coverage_breakdown"]["source_list_complete"])

        self.assertEqual(by_id["r-outer"]["main_category"], "review")
        self.assertTrue(by_id["r-outer"]["is_outer_root_followup"])
        self.assertEqual(by_id["r-outer"]["card_reason_code"], "source_root_followup")
        self.assertNotIn("源端已清理", by_id["r-outer"]["predicted_next_category_label"])

        self.assertEqual(by_id["r-air"]["main_category"], "airing")
        self.assertEqual(by_id["r-air"]["action_type"], "skip")
        self.assertNotIn("（6 集待播）", by_id["r-air"]["airing_view"]["card_summary"])
        self.assertIn("后续 6 集待播", by_id["r-air"]["airing_view"]["card_summary"])

    async def test_gap_fill_stage_breakdown_and_multi_dir_conflict(self) -> None:
        """P0 + D14: 补缺台账细分提交中/回执不明/已入队/待整理，且多目录缺口差异暴露 cross_dir_gap_conflict。"""
        async with self.Session() as db:
            t = Task(id="t-gap", name="Gap Test", source_path="/src", media_type="tv", status="completed")
            rec = SeasonRecord(
                id="rec-gap-1",
                task_id="t-gap",
                show_name="星河列车",
                show_path="/src/星河列车",
                tmdb_id="2001",
                season_number=3,
                season_path="/src/星河列车/Season 3",
                total_episodes=10,
                local_episode_count=5,
                recognized_episodes_json="[1,2,4,6,10]",
                missing_episodes_json="[3,5,7,8,9]",
                duplicate_episodes_json="[]",
                status="download_needed",
                status_detail="缺 5 集",
                season_finished=True,
                evidence_json="{}",
                conflict_json="{}",
                mapping_json="{}",
                last_checked_at=datetime.now(),
            )
            db.add_all([t, rec])
            await db.flush()

            id_key = build_identity_key("星河列车", "2001", 3)
            db.add_all([
                GapFillEpisode(
                    task_id="t-gap", season_path=rec.season_path, identity_key=id_key,
                    show_name="星河列车", season_number=3, episode_number=3,
                    state="intent_submitting", outcome_code="submitting", reason="正在提交",
                ),
                GapFillEpisode(
                    task_id="t-gap", season_path=rec.season_path, identity_key=id_key,
                    show_name="星河列车", season_number=3, episode_number=5,
                    state="submitted_unverified", outcome_code="timeout_unverified", reason="未收到回执",
                ),
                GapFillEpisode(
                    task_id="t-gap", season_path=rec.season_path, identity_key=id_key,
                    show_name="星河列车", season_number=3, episode_number=7,
                    state="queued", outcome_code="accepted", reason="已进下载队列",
                ),
                GapFillEpisode(
                    task_id="t-gap", season_path=rec.season_path, identity_key=id_key,
                    show_name="星河列车", season_number=3, episode_number=8,
                    state="transfer_pending", outcome_code="transfer_pending", reason="待整理入库",
                ),
                GapFillSeasonRun(
                    task_id="t-gap", season_path=rec.season_path, identity_key=id_key,
                    show_name="星河列车", season_number=3, outcome_status="partial",
                    target_episodes_json="[3,5,7,8]", accepted_episodes_json="[7,8]",
                    unverified_episodes_json="[3,5]", failed_episodes_json="{}",
                    summary_text="部分已提交",
                ),
            ])
            await db.commit()

            view = await compute_season_gap_fill_view(db, rec)
            self.assertEqual(view["submitting_episodes"], [3])
            self.assertEqual(view["receipt_unknown_episodes"], [5])
            self.assertEqual(view["in_queue_episodes"], [7])
            self.assertEqual(view["transfer_pending_episodes"], [8])
            self.assertEqual(view["actionable_missing_episodes"], [9])
            self.assertEqual(view["unsearched_episodes"], [9])
            self.assertTrue(view["has_unsearched_new_gap"])
            # 保持原有字段完全向后兼容
            self.assertEqual(view["pushed_episodes"], [3, 5, 7, 8])
            self.assertEqual(view["unverified_episodes"], [3, 5])
            self.assertEqual(view["queued_episodes"], [7, 8])

        # 多目录缺口不一致检查 (D14)
        multi_recs = [
            {
                "id": "md-1", "show_name": "多目录剧", "show_path": "/src/A/多目录剧", "tmdb_id": "3001",
                "season_number": 1, "season_path": "/src/A/多目录剧/Season 1", "total_episodes": 10,
                "recognized_episodes": [1, 2, 3, 4, 5, 6, 7, 8, 9], "missing_episodes": [10],
                "status": "download_needed", "season_finished": True, "evidence": {}, "conflict": {},
                "gap_fill_state": {"view_bucket": "pushed_pending", "pushed_episodes": [10], "actionable_missing_episodes": []},
            },
            {
                "id": "md-2", "show_name": "多目录剧", "show_path": "/src/B/多目录剧", "tmdb_id": "3001",
                "season_number": 1, "season_path": "/src/B/多目录剧/Season 1", "total_episodes": 10,
                "recognized_episodes": [1, 2, 3, 4], "missing_episodes": [5, 6, 7, 8, 9, 10],
                "status": "download_needed", "season_finished": True, "evidence": {}, "conflict": {},
                "gap_fill_state": {"view_bucket": "todo", "pushed_episodes": [], "actionable_missing_episodes": [5, 6, 7, 8, 9, 10]},
            },
        ]
        merged, _ = consolidate_seasons_to_work_records(multi_recs)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["gap_scope"], "primary_dir_only")
        self.assertTrue(merged[0]["cross_dir_gap_conflict"])
        self.assertEqual(len(merged[0]["cross_dir_gap_diff"]), 2)


if __name__ == "__main__":
    unittest.main()
