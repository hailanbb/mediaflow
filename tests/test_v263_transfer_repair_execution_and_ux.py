"""v2.6.3 媒体整理修复两阶段异步投递、MP JobManager 防丢单、队列核验、恢复待处理与前端交互回归测试。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import posixpath
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

_TMP_DIR = tempfile.mkdtemp(prefix="mf_test_v263_repair_")
os.environ["MF_DATA_DIR"] = _TMP_DIR

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.clients.moviepilot import MoviePilotClient
from app.config import VERSION
from app.core.transfer_repair import parse_mp_preview_response
from app.database import Base
from app.models.transfer_repair import TransferRepairItem
from app.services.transfer_repair_service import (
    execute_repair_plans,
    get_or_create_baseline,
    restore_repair_item,
    update_item_plan_choice,
    verify_inflight_items,
    verify_repair_item,
)


class JobManagerAwareMockMP:
    """高保真复刻 MoviePilot v2.15.6 JobManager._job_view 同季作业驻留与队列去重行为。"""

    def __init__(self, *, src_dir: str, files: list[str], initial_queue: list[dict] | None = None):
        self.origin = "http://mock-mp:3000"
        self.version = "v2.15.6"
        self.src_dir = src_dir
        self.storage_dirs: dict[tuple[str, str], list[dict]] = {
            ("local", posixpath.normpath(src_dir)): [
                {
                    "name": fn,
                    "path": f"{src_dir}/{fn}",
                    "type": "file",
                    "size": 5 * 1024 * 1024 * 1024,
                    "storage": "local",
                }
                for fn in files
            ],
            ("local", "/video/link/电视剧/综艺/密室大逃脱 (2019) [tmdbid=89861]/Season 7"): [],
        }
        self.queue_items: list[dict] = list(initial_queue or [])
        # key: (tmdbid, season) -> set of source paths still in _job_view
        self.job_view: dict[tuple[int, int], set[str]] = {}
        self.active_running: dict[tuple[int, int], set[str]] = {}
        for grp in self.queue_items:
            tid = int((grp.get("media") or {}).get("tmdb_id") or 89861)
            s_num = int(str(grp.get("season") or "7").replace("S", ""))
            for t in grp.get("tasks") or []:
                p = (t.get("fileitem") or {}).get("path") or ""
                if p:
                    self.job_view.setdefault((tid, s_num), set()).add(p)
                    self.active_running.setdefault((tid, s_num), set()).add(p)
        self.enqueued_paths: list[str] = []
        self.dropped_paths: list[str] = []
        self.calls: list[dict] = []
        self.target_path_calls: int = 0

    async def get_system_version(self) -> str:
        return self.version

    async def get_transfer_queue(self) -> list[dict]:
        return self.queue_items

    async def get_transfer_history_paginated(self, status=None, title=None, page=1, count=50):
        return {"total": 0, "list": []}

    async def list_storage_dir(self, storage: str, dir_path: str):
        norm = posixpath.normpath(str(dir_path).replace("\\", "/"))
        return True, list(self.storage_dirs.get((storage or "local", norm), [])), ""

    async def get_manual_target_path(self, fileitem, storage="local"):
        self.target_path_calls += 1
        return {
            "success": True,
            "data": {
                "target_storage": "local",
                "target_path": "/video/link/电视剧",
                "transfer_type": "copy",
            },
        }

    async def manual_transfer_v2(self, payload: dict):
        self.calls.append(dict(payload))
        fi = payload.get("fileitem") or {}
        src_path = fi.get("path") or ""
        key = (int(payload.get("tmdbid") or 0), int(payload.get("season") or 0))
        ep_num = int(str(payload.get("episode_detail") or "1").split(",")[0].split("-")[0])

        # MP JobManager.add_task: 同一路径已存在于 _job_view 则跳过并返回 False
        seen = self.job_view.setdefault(key, set())
        if src_path in seen:
            if not payload.get("preview"):
                # MP do_transfer 在任务被跳过时仍返回 HTTP 200 {"success": True, "data": {}}！
                self.dropped_paths.append(src_path)
                return {"success": True, "data": {}}
            return {"success": False, "message": "预览重复"}

        seen.add(src_path)
        if payload.get("preview"):
            # MP 预览结束时调用 try_remove_job：仅当同季无任何运行/排队中任务时才清空 _job_view！
            if not self.active_running.get(key):
                self.job_view.pop(key, None)
            dest = (
                f"/video/link/电视剧/综艺/密室大逃脱 (2019) [tmdbid=89861]/Season 7/"
                f"密室大逃脱 - S07E{ep_num:02d} - {posixpath.basename(src_path)}"
            )
            return {
                "success": True,
                "data": {
                    "items": [
                        {
                            "source": src_path,
                            "target": dest,
                            "target_dir": "/video/link/电视剧/综艺/密室大逃脱 (2019) [tmdbid=89861]",
                            "success": True,
                        }
                    ]
                },
            }

        # 正式异步入队
        self.active_running.setdefault(key, set()).add(src_path)
        self.enqueued_paths.append(src_path)
        self.queue_items = [
            {
                "media": {"title": "密室大逃脱", "tmdb_id": key[0]},
                "season": f"S{key[1]:02d}",
                "tasks": [
                    {"fileitem": {"path": p, "storage": "local", "size": 100}, "state": "waiting"}
                    for p in self.enqueued_paths
                ],
            }
        ]
        return {"success": True, "data": {}}


class TestV263TransferRepair(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
        self.session_factory = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.db = self.session_factory()

    async def asyncTearDown(self):
        await self.db.close()
        await self.engine.dispose()

    async def test_two_phase_batch_prevents_jobmanager_silent_drop_and_uses_background_query(self):
        """复刻《密室大逃脱 第7季》多集同季批量整理：全量先预览再入队，零静默丢单且提取真实 target 文件路径。"""
        self.assertGreaterEqual(tuple(int(x) for x in VERSION.split(".")), (2, 6, 3))
        src_dir = "/video/downloads/电视剧/Great.Escape.S07"
        files = [f"Great.Escape.S07.2025070{i}.mp4" for i in (2, 3, 4)]
        mp = JobManagerAwareMockMP(src_dir=src_dir, files=files)
        await get_or_create_baseline(self.db, mp)

        ids = []
        for idx, fn in enumerate(files, start=1):
            iid = f"ge-{idx}"
            ids.append(iid)
            self.db.add(
                TransferRepairItem(
                    id=iid,
                    source_path=f"{src_dir}/{fn}",
                    file_basename=fn,
                    file_size=5 * 1024 * 1024 * 1024,
                    src_storage="local",
                    latest_history_id=108070 + idx,
                    title="密室大逃脱",
                    media_type="tv",
                    tmdb_id=89861,
                    season_number=7,
                    episode_numbers_json=json.dumps([idx]),
                    status="ready",
                    plan_json=json.dumps({"safe_to_execute": True, "episode_detail": str(idx)}),
                    plan_hash=f"h{idx}",
                )
            )
        await self.db.commit()

        res = await execute_repair_plans(self.db, mp, ids)
        self.assertEqual(len(res["results"]), 3)
        self.assertTrue(all(r["ok"] for r in res["results"]))
        self.assertEqual(mp.dropped_paths, [], "同季多集批量提交绝不能触发 MP JobManager 静默丢单！")
        self.assertEqual(len(mp.enqueued_paths), 3)
        self.assertEqual(mp.target_path_calls, 1, "同目录多集应共享一次 target-path 查询")

        # 确认调用顺序：前 3 次全为 preview=True，后 3 次全为 preview=False & background=True
        self.assertEqual([bool(c.get("preview")) for c in mp.calls], [True, True, True, False, False, False])
        self.assertTrue(all(bool(c.get("background")) for c in mp.calls[3:]))

        # 确认 item.target_path 保存了 MP preview.items[].target 的真实文件路径而非目录
        it1 = await self.db.get(TransferRepairItem, "ge-1")
        self.assertIn("S07E01", it1.target_path)
        ver1 = json.loads(it1.verification_json or "{}")
        self.assertTrue(ver1.get("in_mp_queue"))

        # 验证 MoviePilotClient.manual_transfer_v2 将 background=true 放在 URL query params 中
        client = MoviePilotClient()
        try:
            client._post = AsyncMock(return_value={"success": True})
            client.require_preservation = AsyncMock()
            safe = {"preview": False, "background": True, "fileitem": {},
                    "transfer_type": "copy", "from_history": False, "reorganize": False}
            await client.manual_transfer_v2(safe)
            client._post.assert_awaited_once_with(
                "/api/v1/transfer/manual",
                json=safe,
                params={"background": "true"},
            )
            client._post.reset_mock()
            await client.manual_transfer_v2({"preview": True, "background": False, "fileitem": {}})
            client._post.assert_awaited_once_with(
                "/api/v1/transfer/manual",
                json={"preview": True, "background": False, "fileitem": {}},
                params=None,
            )
        finally:
            await client.close()

    async def test_same_season_already_busy_in_mp_queue_skips_poisoning_preview(self):
        """当同季另一集已在 MP 整理队列运行时，提交新集必须跳过污染 _job_view 的远程预览直接入队。"""
        src_dir = "/video/downloads/电视剧/Great.Escape.S07"
        mp = JobManagerAwareMockMP(
            src_dir=src_dir,
            files=["ep1.mp4", "ep2.mp4"],
            initial_queue=[
                {
                    "media": {"title": "密室大逃脱", "tmdb_id": 89861},
                    "season": "S07",
                    "tasks": [{"fileitem": {"path": f"{src_dir}/ep1.mp4", "storage": "local"}, "state": "running"}],
                }
            ],
        )
        await get_or_create_baseline(self.db, mp)
        self.db.add(
            TransferRepairItem(
                id="ge-ep2",
                source_path=f"{src_dir}/ep2.mp4",
                file_basename="ep2.mp4",
                file_size=5 * 1024 * 1024 * 1024,
                src_storage="local",
                latest_history_id=108088,
                title="密室大逃脱",
                media_type="tv",
                tmdb_id=89861,
                season_number=7,
                episode_numbers_json="[2]",
                status="ready",
                plan_json=json.dumps({"safe_to_execute": True, "episode_detail": "2"}),
                plan_hash="hep2",
            )
        )
        await self.db.commit()

        res = await execute_repair_plans(self.db, mp, ["ge-ep2"])
        self.assertTrue(res["results"][0]["ok"])
        self.assertEqual(mp.dropped_paths, [])
        self.assertEqual(mp.enqueued_paths, [f"{src_dir}/ep2.mp4"])
        self.assertEqual([bool(c.get("preview")) for c in mp.calls], [False])

    async def test_restore_protected_and_idle_verifying_preserves_confirmed_episodes(self):
        """恢复已搁置保护项（Part01/Part02）及脱离 MP 队列的假死核验项，完整保留已填季集并同步 episode_detail。"""
        src_dir = "/video/downloads/电视剧/Great.Escape.S07"
        mp = JobManagerAwareMockMP(src_dir=src_dir, files=["part1.mp4", "stale.mp4"])

        # 1. 测试 update_item_plan_choice 同步刷新 episode_detail
        p1 = TransferRepairItem(
            id="part-1",
            source_path=f"{src_dir}/part1.mp4",
            file_basename="part1.mp4",
            src_storage="local",
            title="密室大逃脱",
            media_type="tv",
            tmdb_id=89861,
            season_number=7,
            episode_numbers_json="[]",
            status="needs_confirmation",
            plan_json=json.dumps({"episode_detail": "7", "safe_to_execute": False}),
        )
        stale = TransferRepairItem(
            id="stale-1",
            source_path=f"{src_dir}/stale.mp4",
            file_basename="stale.mp4",
            src_storage="local",
            title="密室大逃脱",
            media_type="tv",
            tmdb_id=89861,
            season_number=7,
            episode_numbers_json="[3]",
            status="verifying",
            submitted_at=datetime.now(timezone.utc) - timedelta(minutes=20),
            # 模拟旧版把目录当成 target_path，而真实文件路径在 preview.items[0].target
            target_path="/video/link/电视剧",
            preview_json=json.dumps({
                "ok": True,
                "target_path": "/video/link/电视剧",
                "items": [{
                    "target": "/video/link/电视剧/综艺/密室大逃脱 (2019) [tmdbid=89861]/Season 7/密室大逃脱 - S07E03 - stale.mp4",
                    "success": True,
                }],
            }),
            plan_json=json.dumps({"episode_detail": "7", "safe_to_execute": True}),
        )
        self.db.add_all([p1, stale])
        await self.db.commit()

        await update_item_plan_choice(
            self.db,
            "part-1",
            {"title": "密室大逃脱", "media_type": "tv", "tmdb_id": 89861, "season_number": 7, "episode_numbers": [11]},
        )
        self.assertEqual(json.loads(p1.plan_json)["episode_detail"], "11")

        # 模拟被设置保护后通过 restore_repair_item 恢复
        p1.is_protected = True
        p1.status = "protected"
        await self.db.commit()
        r_p1 = await restore_repair_item(self.db, mp, "part-1")
        self.assertTrue(r_p1["ok"])
        self.assertEqual((p1.status, p1.is_protected, json.loads(p1.episode_numbers_json)), ("ready", False, [11]))

        # 2. 脱离队列且未落地的 stale 核验项：verify-inflight 标注 in_mp_queue=False，restore 退回 ready
        inf = await verify_inflight_items(self.db, mp)
        self.assertEqual(inf["verified"], 1)
        self.assertIs(json.loads(stale.verification_json)["in_mp_queue"], False)

        r_stale = await restore_repair_item(self.db, mp, "stale-1")
        self.assertTrue(r_stale["ok"])
        self.assertEqual(stale.status, "ready")
        self.assertEqual(json.loads(stale.plan_json)["episode_detail"], "3")

        # 3. 若文件已在目标目录真实落地，即使旧 target_path 是目录也能从 preview.items[].target 自愈核验结案！
        stale.status = "verifying"
        mp.storage_dirs[("local", "/video/link/电视剧/综艺/密室大逃脱 (2019) [tmdbid=89861]/Season 7")] = [
            {
                "name": "密室大逃脱 - S07E03 - stale.mp4",
                "path": "/video/link/电视剧/综艺/密室大逃脱 (2019) [tmdbid=89861]/Season 7/密室大逃脱 - S07E03 - stale.mp4",
                "type": "file",
                "size": 5 * 1024 * 1024 * 1024,
                "storage": "local",
            }
        ]
        await self.db.commit()
        v_ok = await verify_repair_item(self.db, mp, "stale-1")
        self.assertTrue(v_ok["ok"])
        self.assertEqual(stale.status, "resolved")

    def test_preview_parser_and_frontend_ux_contract(self):
        """校验 MP target 字段解析，以及前端移除行尾保护图标、补齐恢复待处理与自动轮询契约。"""
        parsed = parse_mp_preview_response(
            {"success": True, "data": {"items": [{"target": "/video/link/TV/S07E01.mp4", "success": True}]}},
            expected_source_path="/src/a.mp4",
        )
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["target_path"], "/video/link/TV/S07E01.mp4")

        html = (Path(__file__).resolve().parents[1] / "frontend" / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("保护此项", html, "单行末尾易误触的『保护此项』图标必须移除")
        card_start = html.index("function renderTransferRepairItemCard(")
        card_end = html.index("function renderRulesAndRecords(", card_start)
        card_fn_body = html[card_start:card_end]
        self.assertNotIn("fa-shield-halved", card_fn_body)
        self.assertNotIn("toggleRepairItemProtect", card_fn_body)
        self.assertIn("恢复待处理", html)
        self.assertIn("退回待处理", html)
        self.assertIn("/api/moviepilot/transfer-repair/verify-inflight", html)
        self.assertIn("/api/moviepilot/transfer-repair/items/${itemId}/restore", html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
