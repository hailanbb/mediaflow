"""v2.6.2 第一批专项验收测试（对照《MediaFlow系统整体优化建议与验收方案-v2.6.1.md》第 1、2 项）：
1. 初检按已核实范围更新：
   - 已有两季记录的任务，根目录超时后完整保留两季记录与原核实时间，显示“本次初检未完成。1 个目录读取超时，已保留上次核实的 2 季。”并标明沿用上次结果的模块计数；
   - 两个子目录中仅一个超时：正常目录更新，超时目录保留上次结果；
   - 「重试此目录」成功后只读取并更新此前失败的范围（不重扫兄弟目录）；
   - 成功返回空列表 [] 时准确反映真实的空目录（季数归 0）。
2. 订阅补缺按种子回执和实际覆盖集号处理：
   - 只补 E08 时保留 E01–E07 的整理历史（仅清理明确落入 E08 的冲突记录）；
   - 三个种子分别被接收（E08）、拒绝（E09）、提交超时（E10）：逐个保存回执，仅已接收项 E08 进入对应集号历史处理，且存在超时待确认时不盲目换种；
   - 提交超时后若在队列中找到原任务（含当场复查或下次推送前复查），不再重复推送。
"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

_TMP_B1_DIR = tempfile.mkdtemp(prefix="mf-test-v262-b1-")
atexit.register(shutil.rmtree, _TMP_B1_DIR, True)
os.environ.update(
    MF_DATA_DIR=_TMP_B1_DIR,
    MF_SOURCE_ROOT="/src",
    MF_ARCHIVE_ROOT="/dst",
    MF_LIBRARY_ROOT="/dst",
    MF_AUTH_TOKEN="fixture",
)

import test_v2551_review_closure as f
from app.clients.moviepilot import MoviePilotClient
from app.models.task import Task
from app.services import subscription_governance_service as sgs
from app.services.task_service import execute_inspection, get_task_seasons, retry_task_directory_inspection


class _ScopedMockCD2:
    def __init__(self, tree: dict[str, list[dict]], fail_paths: dict[str, Exception] | None = None):
        self.tree = tree
        self.fail_paths = dict(fail_paths or {})
        self.read_calls: list[str] = []

    async def list_files(self, path: str, force_refresh: bool = False) -> list[dict]:
        norm = "/" + path.strip("/")
        self.read_calls.append(norm)
        if norm in self.fail_paths:
            raise self.fail_paths[norm]
        if norm not in self.tree:
            raise FileNotFoundError(norm)
        return [dict(x) for x in self.tree[norm]]

    async def close(self) -> None:
        pass


class _MockSubMP:
    """模拟 MoviePilot 客户端，复现按集号历史清理、三态回执与超时队列对账。"""

    def __init__(self):
        self.active_downloads: list[dict] = []
        self.download_history: list[dict] = []
        self.transfer_history: list[dict] = []
        self.deleted_history_ids: list[int] = []
        self.submit_calls: list[str] = []
        self.submit_behaviors: dict[str, object] = {}

    async def get_active_downloads(self) -> list[dict]:
        return list(self.active_downloads)

    async def get_download_history(self, page: int = 1, count: int = 50) -> list[dict]:
        return list(self.download_history)

    async def submit_download(self, media_info: dict, torrent_info: dict) -> dict:
        title = str(torrent_info.get("title") or "")
        self.submit_calls.append(title)
        beh = self.submit_behaviors.get(title)
        if callable(beh):
            return beh(media_info, torrent_info)
        if isinstance(beh, BaseException):
            raise beh
        if isinstance(beh, dict):
            return beh
        return {"success": True, "message": "已添加下载"}

    async def get_all_transfer_history_for_title(self, title: str) -> list[dict]:
        return [dict(r) for r in self.transfer_history if title in str(r.get("title") or "")]

    async def delete_transfer_history(
        self, record_id: int, delete_src: bool = False, delete_dest: bool = False
    ) -> bool:
        assert delete_src is False and delete_dest is False
        self.deleted_history_ids.append(int(record_id))
        self.transfer_history = [r for r in self.transfer_history if int(r.get("id") or 0) != int(record_id)]
        return True

    find_transfer_history = MoviePilotClient.find_transfer_history
    clear_transfer_history_for_episodes = MoviePilotClient.clear_transfer_history_for_episodes

    async def close(self) -> None:
        pass


class TestV262Batch1InspectionAndSubGap(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        f.DatabaseRegression.setUp(self)
        sess = self.session
        async def _del(obj):
            sess.delete(obj)
        async def _rb():
            sess.rollback()
        self.db.delete = _del
        self.db.rollback = _rb

    tearDown = f.DatabaseRegression.tearDown

    def _fake_settings(self):
        return SimpleNamespace(
            source_root="/src",
            archive_root="/dst",
            library_root="/dst",
            enable_multi_dir_governance=True,
            gap_fill_min_seeders=2,
            gap_fill_seeder_tier_ratio=0.10,
            gap_fill_min_seeder_slack=1,
            gap_fill_min_resolution="",
            gap_fill_require_chinese=False,
            cd2_url="http://mock:19798",
            cd2_token="tok",
            mp_url="http://mock:3001",
            mp_token="tok",
        )

    async def test_01_inspection_partial_failure_retains_verified_and_retry_updates_only_failed_scope(self):
        """优化项 1 全链路验收：根目录超时保留 2 季 -> 单子目录超时只更新另一目录 -> 重试仅扫失败目录 -> 真实空目录归 0。"""
        root_dir = "/src/tv"
        show_a = f"{root_dir}/ShowA (2025) [tmdbid=1001]"
        show_b = f"{root_dir}/ShowB (2025) [tmdbid=1002]"
        s1_a = f"{show_a}/Season 1"
        s1_b = f"{show_b}/Season 1"

        base_tree = {
            root_dir: [
                {"name": "ShowA (2025) [tmdbid=1001]", "path": show_a, "isDirectory": True, "size": 0},
                {"name": "ShowB (2025) [tmdbid=1002]", "path": show_b, "isDirectory": True, "size": 0},
            ],
            show_a: [{"name": "Season 1", "path": s1_a, "isDirectory": True, "size": 0}],
            show_b: [{"name": "Season 1", "path": s1_b, "isDirectory": True, "size": 0}],
            s1_a: [
                {"name": "ShowA.S01E01.mkv", "path": f"{s1_a}/ShowA.S01E01.mkv", "isDirectory": False, "size": 500},
            ],
            s1_b: [
                {"name": "ShowB.S01E01.mkv", "path": f"{s1_b}/ShowB.S01E01.mkv", "isDirectory": False, "size": 500},
            ],
            "/dst/tv": [],
        }

        async def _mock_meta(show_name, needed_seasons, tmdb_id_num, *args, **kwargs):
            return tmdb_id_num, {
                1: {
                    "total": 2,
                    "finished": True,
                    "broadcast_evidence": {"status": "finished", "schedule_verified": True},
                }
            }

        task = Task(id="t-scope-1", name="tv", source_path=root_dir, media_type="tv", status="pending")
        self.session.add(task)
        self.session.commit()

        s_cfg = self._fake_settings()
        with patch("app.config.get_settings", return_value=s_cfg), \
             patch("app.core.inspector._resolve_show_metadata", side_effect=_mock_meta):
            # Step 0: 首次正常初检，建立 2 条已核实季记录
            cd2_init = _ScopedMockCD2(base_tree)
            await execute_inspection(task.id, self.db, cd2_client=cd2_init, mp_client=AsyncMock(), tmdb_client=AsyncMock())
            rows_init = await get_task_seasons(task.id, None, self.db)
            self.assertEqual(len(rows_init), 2)
            orig_time = datetime(2026, 11, 30, 12, 0, 0)
            for r in rows_init:
                r.last_checked_at = orig_time
            self.session.commit()

            # Step 1: 模拟 CD2 根目录超时 -> 仍保留 2 季，显示读取失败与保留计数
            cd2_root_timeout = _ScopedMockCD2(base_tree, fail_paths={root_dir: TimeoutError("CD2 gRPC deadline exceeded")})
            await execute_inspection(task.id, self.db, cd2_client=cd2_root_timeout, mp_client=AsyncMock(), tmdb_client=AsyncMock())
            rows_after_root_fail = await get_task_seasons(task.id, None, self.db)
            self.assertEqual(len(rows_after_root_fail), 2, "根目录超时后必须完整保留原有 2 季记录")
            self.assertEqual(task.status, "failed")
            sum_1 = json.loads(task.summary_json)
            integ_1 = sum_1["inspection_integrity"]
            self.assertFalse(integ_1["complete"])
            self.assertTrue(integ_1["root_read_failed"])
            self.assertEqual(integ_1["retained_season_count"], 2)
            self.assertEqual(integ_1["banner_message"], "本次初检未完成。1 个目录读取超时，已保留上次核实的 2 季。")
            self.assertEqual(integ_1["retained_category_counts"].get("download"), 2)
            for r in rows_after_root_fail:
                self.assertEqual(r.last_checked_at, orig_time)

            # Step 2: ShowB 新增了 E02（变为 2/2 archive_ready），但 ShowA 目录超时 -> ShowB 更新，ShowA 保留原结果与核实时间
            tree_step2 = dict(base_tree)
            tree_step2[s1_b] = [
                {"name": "ShowB.S01E01.mkv", "path": f"{s1_b}/ShowB.S01E01.mkv", "isDirectory": False, "size": 500},
                {"name": "ShowB.S01E02.mkv", "path": f"{s1_b}/ShowB.S01E02.mkv", "isDirectory": False, "size": 500},
            ]
            cd2_partial = _ScopedMockCD2(tree_step2, fail_paths={show_a: TimeoutError("ShowA timeout")})
            await execute_inspection(task.id, self.db, cd2_client=cd2_partial, mp_client=AsyncMock(), tmdb_client=AsyncMock())
            rows_step2 = {r.tmdb_id: r for r in await get_task_seasons(task.id, None, self.db)}
            self.assertEqual(len(rows_step2), 2)
            self.assertEqual(rows_step2["1001"].status, "download_needed")
            self.assertEqual(rows_step2["1001"].last_checked_at, orig_time, "失败目录必须保留上次核实时间")
            self.assertEqual(rows_step2["1002"].status, "archive_ready", "正常子目录必须更新为最新状态")
            self.assertGreater(rows_step2["1002"].last_checked_at, orig_time)
            self.assertEqual(task.status, "partial")
            integ_2 = json.loads(task.summary_json)["inspection_integrity"]
            self.assertEqual(len(integ_2["failed_directories"]), 1)
            self.assertEqual(integ_2["failed_directories"][0]["path"], show_a)
            self.assertEqual(integ_2["retained_season_count"], 1)
            self.assertEqual(integ_2["verified_season_count"], 1)

            # Step 3: 点击「重试此目录」仅重试 ShowA（ShowA 也补齐了 E02）-> 只扫描 ShowA，不重读 ShowB，且任务恢复 completed
            tree_step3 = dict(tree_step2)
            tree_step3[s1_a] = [
                {"name": "ShowA.S01E01.mkv", "path": f"{s1_a}/ShowA.S01E01.mkv", "isDirectory": False, "size": 500},
                {"name": "ShowA.S01E02.mkv", "path": f"{s1_a}/ShowA.S01E02.mkv", "isDirectory": False, "size": 500},
            ]
            show_b_checked_at = rows_step2["1002"].last_checked_at
            cd2_retry = _ScopedMockCD2(tree_step3)
            await retry_task_directory_inspection(task.id, show_a, self.db, cd2_client=cd2_retry, mp_client=AsyncMock(), tmdb_client=AsyncMock())
            self.assertNotIn(show_b, cd2_retry.read_calls, "局部重试 ShowA 时绝不应重扫兄弟目录 ShowB")
            self.assertNotIn(s1_b, cd2_retry.read_calls)
            rows_step3 = {r.tmdb_id: r for r in await get_task_seasons(task.id, None, self.db)}
            self.assertEqual(rows_step3["1001"].status, "archive_ready")
            self.assertEqual(rows_step3["1002"].status, "archive_ready")
            self.assertEqual(rows_step3["1002"].last_checked_at, show_b_checked_at)
            self.assertEqual(task.status, "completed")
            integ_3 = json.loads(task.summary_json)["inspection_integrity"]
            self.assertTrue(integ_3["complete"])
            self.assertEqual(integ_3["failed_directories"], [])

            # Step 4: 模拟根目录成功返回真实空列表 [] -> 能够准确反映真实空目录（0 季）
            cd2_empty = _ScopedMockCD2({root_dir: [], "/dst/tv": []})
            await execute_inspection(task.id, self.db, cd2_client=cd2_empty, mp_client=AsyncMock(), tmdb_client=AsyncMock())
            rows_empty = await get_task_seasons(task.id, None, self.db)
            self.assertEqual(len(rows_empty), 0, "根目录读取成功且真实为空时应清空旧季记录")
            self.assertEqual(task.status, "completed")
            self.assertEqual(json.loads(task.summary_json)["total_seasons"], 0)

    async def test_02_subscription_gap_fill_episode_scoped_history_and_three_state_receipts(self):
        """优化项 2 全链路验收：只补 E08 保护 E01-E07 历史；三态种子回执（接收/拒绝/超时）；超时在队列找到后不再重复推送。"""
        sgs._memory_resource_cache = None
        sgs._memory_unified_snapshot = None

        mp = _MockSubMP()
        # 构造 MP 整理历史：含 E01-E07、E01、空集号整季记录、E08、E09、E10
        mp.transfer_history = [
            {"id": 1, "title": "测试剧集", "tmdbid": 5566, "seasons": "S01", "episodes": "E01-E07", "dest": "/dst/1-7"},
            {"id": 2, "title": "测试剧集", "tmdbid": 5566, "seasons": "S01", "episodes": "E01", "dest": "/dst/1"},
            {"id": 3, "title": "测试剧集", "tmdbid": 5566, "seasons": "S01", "episodes": "", "dest": "/dst/season"},
            {"id": 8, "title": "测试剧集", "tmdbid": 5566, "seasons": "S01", "episodes": "E08", "status": False, "dest": "/dst/8"},
            {"id": 9, "title": "测试剧集", "tmdbid": 5566, "seasons": "S01", "episodes": "E09", "dest": "/dst/9"},
            {"id": 10, "title": "测试剧集", "tmdbid": 5566, "seasons": "S01", "episodes": "E10", "dest": "/dst/10"},
        ]

        # 三个候选种子分别对应 E08 (接收)、E09 (拒绝)、E10 (提交超时且暂未出现在队列)
        t_e08 = "Test.Show.S01E08.1080p.WEB-DL"
        t_e09 = "Test.Show.S01E09.1080p.WEB-DL"
        t_e10 = "Test.Show.S01E10.1080p.WEB-DL"
        mp.submit_behaviors = {
            t_e08: {"success": True, "message": "已添加 E08"},
            t_e09: RuntimeError("站点种子已失效 (404)"),
            t_e10: TimeoutError("POST /api/v1/download/ timed out"),
        }

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        m_info = {"tmdb_id": 5566, "title": "测试剧集", "type": "电视剧", "year": "2025"}
        payloads = [
            {
                "media_info": m_info,
                "torrent_info": {"title": t_e08, "enclosure": "https://pt/8.torrent", "site_name": "观众"},
                "covered_episodes": [8],
                "is_season_pack": False,
            },
            {
                "media_info": m_info,
                "torrent_info": {"title": t_e09, "enclosure": "https://pt/9.torrent", "site_name": "观众"},
                "covered_episodes": [9],
                "is_season_pack": False,
            },
            {
                "media_info": m_info,
                "torrent_info": {"title": t_e10, "enclosure": "https://pt/10.torrent", "site_name": "观众"},
                "covered_episodes": [10],
                "is_season_pack": False,
            },
        ]

        audit_id = "audit-test-262"
        sgs._audit_jobs[audit_id] = {
            "audit_id": audit_id,
            "media_type": "tv",
            "status": "completed",
            "aborted": False,
            "total": 1,
            "processed": 1,
            "message": "done",
            "created_at": now_str,
            "items": [
                {
                    "id": 77,
                    "sub_id": 77,
                    "name": "测试剧集",
                    "year": "2025",
                    "media_type": "tv",
                    "season": 1,
                    "tmdb_id": 5566,
                    "total_episodes": 10,
                    "missing_episodes": [8, 9, 10],
                    "covered_episodes": [8, 9, 10],
                    "audit_status": "downloadable",
                    "checked_at": now_str,
                    "selected_torrents": [
                        {"title": t_e08, "site_name": "观众", "covered_episodes": [8]},
                        {"title": t_e09, "site_name": "观众", "covered_episodes": [9]},
                        {"title": t_e10, "site_name": "观众", "covered_episodes": [10]},
                    ],
                    "_selected_payloads": payloads,
                }
            ],
        }

        with patch.object(sgs, "MoviePilotClient", return_value=mp), \
             patch.object(sgs, "_audit_single_subscription_item", side_effect=AssertionError("存在已接收与待确认项时严禁触发全季换种重试")):
            res1 = await sgs.execute_batch_subscription_gap_fill(self.db, audit_id=audit_id, sub_ids=[77])

        # 断言 1：只有已接收项 E08 (id=8) 被清理，E01-E07 (id=1,2,3) 以及被拒 E09 (id=9)、超时 E10 (id=10) 历史全部保留！
        self.assertEqual(mp.deleted_history_ids, [8], f"只允许删除已接收的 E08 整理记录，实际删除: {mp.deleted_history_ids}")
        remaining_ids = sorted(int(r["id"]) for r in mp.transfer_history)
        self.assertEqual(remaining_ids, [1, 2, 3, 9, 10])

        # 断言 2：逐个保存并区分三态回执
        det1 = res1["details"][0]
        self.assertEqual(det1["status"], "partial")
        self.assertEqual(det1["accepted_episodes"], [8])
        self.assertEqual(det1["rejected_episodes"], [9])
        self.assertEqual(det1["unverified_episodes"], [10])
        receipt_by_ep = {r["covered_episodes"][0]: r["status"] for r in det1["torrent_receipts"]}
        self.assertEqual(receipt_by_ep, {8: "accepted", 9: "rejected", 10: "unverified"})

        # 断言 3：随后原超时任务 E10 实际已进入 MoviePilot 下载队列；再次触发复查推送（先把被拒 E09 移除仅测超时任务，或保留 E09 但验证 E10 绝不重复提交）
        mp.active_downloads = [
            {"title": t_e10, "tmdbid": 5566, "season": 1, "episodes": "E10", "state": "downloading", "enclosure": "https://pt/10.torrent"}
        ]
        mp.submit_calls.clear()
        # 移除被拒的 E09 以单独验证超时待确认请求在队列命中后零重复推送
        sgs._audit_jobs[audit_id]["items"][0]["_selected_payloads"] = []
        with patch.object(sgs, "MoviePilotClient", return_value=mp):
            res2 = await sgs.execute_batch_subscription_gap_fill(self.db, audit_id=audit_id, sub_ids=[77])

        self.assertEqual(mp.submit_calls, [], "超时后在队列找到原任务 E10 时，严禁重复调用 submit_download")
        self.assertEqual(res2["skipped_active_count"], 1)
        self.assertEqual(res2["details"][0]["status"], "already_queued")


if __name__ == "__main__":
    unittest.main()
