"""v2.6.24 专项验收：copy 失败主动目标核查、预览与执行前目标防重拷去重。"""

from __future__ import annotations

import json
import os
import posixpath
import sys
import unittest
from pathlib import Path

os.environ["MEDIAFLOW_ISOLATED_TEST"] = "1"
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from app.models.transfer_repair import TransferRepairItem
from app.services.transfer_repair_service import (
    execute_repair_plans,
    get_or_create_baseline,
    get_repair_items,
    preview_repair_item,
    recheck_single_item,
    scan_new_failures,
)


class FakeMPClientV2624:
    """模拟 MoviePilot v2.15.6：支持 target-path、preview=True 落盘路径返回与队列状态。"""

    def __init__(
        self,
        *,
        history_records: list[dict] | None = None,
        storage_dirs: dict[tuple[str, str], list[dict]] | None = None,
        preview_target_map: dict[str, str] | None = None,
        queue_tasks: list[dict] | None = None,
    ) -> None:
        self.base_url = "https://mp.local.test"
        self.history_records = list(history_records or [])
        self.storage_dirs: dict[tuple[str, str], list[dict]] = {}
        for (st, dp), val in (storage_dirs or {}).items():
            self.storage_dirs[(st, posixpath.normpath(dp))] = val
        self.preview_target_map = {
            posixpath.normpath(k): posixpath.normpath(v)
            for k, v in (preview_target_map or {}).items()
        }
        self.queue_tasks = list(queue_tasks or [])
        self.manual_calls: list[dict] = []
        self.target_path_calls: list[str] = []

    async def close(self) -> None:
        return None

    async def get_version(self) -> str:
        return "v2.15.6"

    async def get_transfer_queue(self):
        return list(self.queue_tasks)

    async def get_transfer_history_paginated(self, page=1, count=50, status=None, title=None):
        rows = [
            r
            for r in self.history_records
            if (status is None or r.get("status") == status)
            and (not title or title in str(r.get("title") or ""))
        ]
        rows.sort(key=lambda r: int(r.get("id") or 0), reverse=True)
        s = (page - 1) * count
        return {"total": len(rows), "list": rows[s : s + count]}

    async def list_storage_dir(self, storage: str, dir_path: str):
        norm = posixpath.normpath(str(dir_path).replace("\\", "/"))
        key = (storage or "local", norm)
        if key not in self.storage_dirs:
            return (
                False,
                [],
                "HTTPStatusError: MoviePilot HTTP 500 (/api/v1/storage/list): Internal Server Error",
            )
        return True, list(self.storage_dirs[key]), ""

    async def get_manual_target_path(self, fileitem, storage="local"):
        path = fileitem.get("path") if isinstance(fileitem, dict) else str(fileitem)
        self.target_path_calls.append(posixpath.normpath(path))
        return {
            "success": True,
            "data": {
                "target_storage": "local",
                "target_path": "/video/link/电影/外语电影",
                "transfer_type": "copy",
                "scrape": True,
                "library_type_folder": False,
                "library_category_folder": True,
            },
        }

    async def manual_transfer_v2(self, payload: dict):
        self.manual_calls.append(dict(payload))
        src = posixpath.normpath(str((payload.get("fileitem") or {}).get("path") or ""))
        if payload.get("preview"):
            dest = self.preview_target_map.get(src, "")
            if dest:
                return {"success": True, "data": {"items": [{"success": True, "target": dest}]}}
            return {"success": True, "data": {"items": []}}
        return {"success": True, "data": {}}


class TestV2624TransferRepairCopyProbeAndMovieUX(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        self.db = self.Session()

    async def asyncTearDown(self) -> None:
        await self.db.close()
        await self.engine.dispose()

    async def test_01_copy_failed_movie_already_present_resolves_on_first_scan(self) -> None:
        """实盘回放《逃出布迪秀》#110203：copy 失败且无 dest_fileitem，但目标已完整落盘，首次扫描即自动结案。"""
        src_dir = "/video/downloads/电影/Buddy.2026.2160p.WEB-DL.DDP5.1.SDR.H265-AOC"
        src_file = f"{src_dir}/Buddy.2026.2160p.WEB-DL.DDP5.1.SDR.H265-AOC.mkv"
        dest_dir = "/video/link/电影/外语电影/逃出布迪秀 (2026) [tmdbid=1514026]"
        dest_file = f"{dest_dir}/逃出布迪秀 (2026) [tmdbid=1514026] - Buddy.2026.2160p.WEB-DL.DDP5.1.SDR.H265-AOC.mkv"
        size_bytes = 15219389233

        mp = FakeMPClientV2624(
            history_records=[
                {"id": 110200, "status": False, "title": "基线", "src": "/video/downloads/base.mkv"},
            ],
            storage_dirs={
                ("local", src_dir): [
                    {"name": posixpath.basename(src_file), "path": src_file, "type": "file", "size": size_bytes, "storage": "local"}
                ],
                ("local", dest_dir): [
                    {"name": posixpath.basename(dest_file), "path": dest_file, "type": "file", "size": size_bytes, "storage": "local"}
                ],
            },
            preview_target_map={src_file: dest_file},
        )
        await get_or_create_baseline(self.db, mp)
        mp.history_records.append(
            {
                "id": 110203,
                "status": False,
                "title": "逃出布迪秀",
                "type": "电影",
                "tmdbid": 1514026,
                "src": src_file,
                "src_storage": "local",
                "dest": "",
                "dest_storage": "",
                "mode": "copy",
                "errmsg": f"{src_file} copy 失败",
            }
        )

        scan_res = await scan_new_failures(self.db, mp)
        self.assertEqual(scan_res["resolved_verified"], 1)
        self.assertEqual(scan_res["pending_new"], 0)
        # 仅发起只读 preview=True，绝不触发真实整理
        self.assertEqual(len(mp.manual_calls), 1)
        self.assertTrue(mp.manual_calls[0]["preview"])
        self.assertIsNone(mp.manual_calls[0].get("logid"))

        resolved_items = (await get_repair_items(self.db, tab="resolved"))["items"]
        self.assertEqual(len(resolved_items), 1)
        self.assertEqual(resolved_items[0]["resolution_code"], "already_present_verified")
        self.assertEqual(resolved_items[0]["target_path"], dest_file)

    async def test_02_copy_failed_with_partial_target_blocks_as_conflict(self) -> None:
        """copy 失败且目标存在半截残缺文件（2GB vs 14GB）时，首次扫描即转为 conflict 防覆盖。"""
        src_dir = "/video/downloads/电影/PartialMovie.2026"
        src_file = f"{src_dir}/PartialMovie.2026.2160p.mkv"
        dest_dir = "/video/link/电影/外语电影/残缺电影 (2026) [tmdbid=999001]"
        dest_file = f"{dest_dir}/残缺电影 (2026).mkv"

        mp = FakeMPClientV2624(
            history_records=[
                {"id": 100, "status": False, "title": "基线", "src": "/video/downloads/base.mkv"},
            ],
            storage_dirs={
                ("local", src_dir): [
                    {"name": posixpath.basename(src_file), "path": src_file, "type": "file", "size": 14 * 1024**3, "storage": "local"}
                ],
                ("local", dest_dir): [
                    {"name": posixpath.basename(dest_file), "path": dest_file, "type": "file", "size": 2 * 1024**3, "storage": "local"}
                ],
            },
            preview_target_map={src_file: dest_file},
        )
        await get_or_create_baseline(self.db, mp)
        mp.history_records.append(
            {
                "id": 101,
                "status": False,
                "title": "残缺电影",
                "type": "电影",
                "tmdbid": 999001,
                "src": src_file,
                "src_storage": "local",
                "mode": "copy",
                "errmsg": f"{src_file} copy 失败",
            }
        )

        scan_res = await scan_new_failures(self.db, mp)
        self.assertEqual(scan_res["pending_new"], 1)
        items = (await get_repair_items(self.db, tab="pending"))["items"]
        self.assertEqual(items[0]["status"], "conflict")
        self.assertEqual(items[0]["target_path"], dest_file)
        self.assertIn("禁止自动覆盖", items[0]["main_block_reason"])

    async def test_03_copy_failed_missing_target_stays_ready_with_expected_path(self) -> None:
        """目标确实尚未落盘时保持 ready，并把预期目标路径写入 evidence.storage_probe.expected_target_path。"""
        src_dir = "/video/downloads/电影/FreshMovie.2026"
        src_file = f"{src_dir}/FreshMovie.2026.mkv"
        dest_parent = "/video/link/电影/外语电影"
        dest_dir = f"{dest_parent}/新片 (2026) [tmdbid=888002]"
        dest_file = f"{dest_dir}/新片 (2026).mkv"

        mp = FakeMPClientV2624(
            history_records=[{"id": 200, "status": False, "title": "基线", "src": "/video/downloads/base.mkv"}],
            storage_dirs={
                ("local", src_dir): [
                    {"name": posixpath.basename(src_file), "path": src_file, "type": "file", "size": 8 * 1024**3, "storage": "local"}
                ],
                # 父目录健康（含其它既有电影目录）且尚未创建该电影子目录 -> 命中 v2.6.17 祖先溯源 healthy=True, exists=False
                ("local", dest_parent): [
                    {"name": "其他电影 (2025)", "path": f"{dest_parent}/其他电影 (2025)", "type": "dir", "size": 0, "storage": "local"}
                ],
            },
            preview_target_map={src_file: dest_file},
        )
        await get_or_create_baseline(self.db, mp)
        mp.history_records.append(
            {
                "id": 201,
                "status": False,
                "title": "新片",
                "type": "电影",
                "tmdbid": 888002,
                "src": src_file,
                "src_storage": "local",
                "mode": "copy",
                "errmsg": f"{src_file} copy 失败",
            }
        )

        await scan_new_failures(self.db, mp)
        items = (await get_repair_items(self.db, tab="pending"))["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["status"], "ready")
        sp = items[0]["evidence"]["storage_probe"]
        self.assertEqual(sp.get("expected_target_path"), dest_file)

    async def test_04_copy_failed_skips_remote_preview_when_in_mp_queue(self) -> None:
        """若同作品已在 MP 活跃整理队列中，扫描期跳过只读 preview=True，严防 JobManager 并发锁。"""
        src_dir = "/video/downloads/电影/BusyMovie.2026"
        src_file = f"{src_dir}/BusyMovie.2026.mkv"
        dest_file = "/video/link/电影/外语电影/队列中电影 (2026)/队列中电影 (2026).mkv"

        mp = FakeMPClientV2624(
            history_records=[{"id": 300, "status": False, "title": "基线", "src": "/video/downloads/base.mkv"}],
            storage_dirs={
                ("local", src_dir): [
                    {"name": posixpath.basename(src_file), "path": src_file, "type": "file", "size": 9 * 1024**3, "storage": "local"}
                ],
            },
            preview_target_map={src_file: dest_file},
            queue_tasks=[
                {
                    "media": {"title": "队列中电影", "tmdb_id": 777003},
                    "season": "",
                    "tasks": [{"fileitem": {"path": src_file, "storage": "local"}, "state": "running"}],
                }
            ],
        )
        await get_or_create_baseline(self.db, mp)
        mp.history_records.append(
            {
                "id": 301,
                "status": False,
                "title": "队列中电影",
                "type": "电影",
                "tmdbid": 777003,
                "src": src_file,
                "src_storage": "local",
                "mode": "copy",
                "errmsg": f"{src_file} copy 失败",
            }
        )

        await scan_new_failures(self.db, mp)
        self.assertEqual(mp.manual_calls, [], "作品在 MP 活跃队列中时绝不能发起远程 preview=True")
        items = (await get_repair_items(self.db, tab="pending"))["items"]
        self.assertEqual(items[0]["status"], "ready")

    async def test_05_preview_and_execute_auto_resolve_or_block_existing_target(self) -> None:
        """单条预览与阶段 A 执行前均核查预测目标：完备则直接结案免重拷，残缺则拦截转 conflict。"""
        src_dir = "/video/downloads/电影/DirectCheck"
        src_ok = f"{src_dir}/Done.2026.mkv"
        src_bad = f"{src_dir}/Broken.2026.mkv"
        dest_dir = "/video/link/电影/外语电影/DirectCheck"
        dest_ok = f"{dest_dir}/Done (2026).mkv"
        dest_bad = f"{dest_dir}/Broken (2026).mkv"
        full_sz = 10 * 1024**3

        mp = FakeMPClientV2624(
            storage_dirs={
                ("local", src_dir): [
                    {"name": "Done.2026.mkv", "path": src_ok, "type": "file", "size": full_sz, "storage": "local"},
                    {"name": "Broken.2026.mkv", "path": src_bad, "type": "file", "size": full_sz, "storage": "local"},
                ],
                ("local", dest_dir): [
                    {"name": "Done (2026).mkv", "path": dest_ok, "type": "file", "size": full_sz, "storage": "local"},
                    {"name": "Broken (2026).mkv", "path": dest_bad, "type": "file", "size": 100 * 1024**2, "storage": "local"},
                ],
            },
            preview_target_map={src_ok: dest_ok, src_bad: dest_bad},
        )

        it_pv = TransferRepairItem(
            id="pv-done",
            source_path=src_ok,
            file_basename="Done.2026.mkv",
            file_size=full_sz,
            src_storage="local",
            latest_history_id=401,
            title="已完成电影",
            media_type="movie",
            tmdb_id=5001,
            status="ready",
            plan_json=json.dumps({"safe_to_execute": True}),
            plan_hash="h1",
        )
        it_exec_done = TransferRepairItem(
            id="exec-done",
            source_path=src_ok,
            file_basename="Done.2026.mkv",
            file_size=full_sz,
            src_storage="local",
            latest_history_id=402,
            title="已完成电影",
            media_type="movie",
            tmdb_id=5001,
            status="ready",
            plan_json=json.dumps({"safe_to_execute": True}),
            plan_hash="h2",
        )
        it_exec_bad = TransferRepairItem(
            id="exec-bad",
            source_path=src_bad,
            file_basename="Broken.2026.mkv",
            file_size=full_sz,
            src_storage="local",
            latest_history_id=403,
            title="残缺电影",
            media_type="movie",
            tmdb_id=5002,
            status="ready",
            plan_json=json.dumps({"safe_to_execute": True}),
            plan_hash="h3",
        )
        self.db.add_all([it_pv, it_exec_done, it_exec_bad])
        await self.db.commit()

        # 1) preview_repair_item 实盘核实目标已完备存在 -> 自动结案
        pv_res = await preview_repair_item(self.db, mp, "pv-done")
        self.assertTrue(pv_res["ok"])
        self.assertTrue(pv_res["resolved"])
        self.assertEqual(pv_res["status"], "resolved")
        self.assertEqual((await self.db.get(TransferRepairItem, "pv-done")).resolution_code, "already_present_verified")

        # 2) execute_repair_plans：完备项直接结案、残缺项转 conflict，均绝不发起正式提交（preview=False）
        mp.manual_calls.clear()
        exec_res = await execute_repair_plans(self.db, mp, ["exec-done", "exec-bad"])
        res_by_id = {r["id"]: r for r in exec_res["results"]}
        self.assertTrue(res_by_id["exec-done"]["ok"])
        self.assertEqual(res_by_id["exec-done"]["status"], "resolved")
        self.assertFalse(res_by_id["exec-bad"]["ok"])
        self.assertEqual(res_by_id["exec-bad"]["status"], "conflict")
        self.assertTrue(all(call.get("preview") is True for call in mp.manual_calls), "不应发起任何正式拷贝提交")

    async def test_06_recheck_single_item_probes_expected_target_for_copy_failed(self) -> None:
        """单条重诊断（点击「重新核实」）遇到 copy 失败且无 dest_fileitem 时，也能主动核实目标并结案。"""
        src_dir = "/video/downloads/电影/RecheckMovie"
        src_file = f"{src_dir}/RecheckMovie.2026.mkv"
        dest_dir = "/video/link/电影/外语电影/重核电影 (2026)"
        dest_file = f"{dest_dir}/重核电影 (2026).mkv"
        sz = 6 * 1024**3

        mp = FakeMPClientV2624(
            storage_dirs={
                ("local", src_dir): [
                    {"name": "RecheckMovie.2026.mkv", "path": src_file, "type": "file", "size": sz, "storage": "local"}
                ],
                ("local", dest_dir): [
                    {"name": "重核电影 (2026).mkv", "path": dest_file, "type": "file", "size": sz, "storage": "local"}
                ],
            },
            preview_target_map={src_file: dest_file},
        )
        it = TransferRepairItem(
            id="recheck-movie-1",
            source_path=src_file,
            file_basename="RecheckMovie.2026.mkv",
            file_size=sz,
            src_storage="local",
            latest_history_id=501,
            raw_error=f"{src_file} copy 失败",
            error_category="copy_failed",
            title="重核电影",
            mp_title="重核电影",
            media_type="movie",
            tmdb_id=6001,
            mp_mode="copy",
            status="ready",
            plan_json=json.dumps({"safe_to_execute": True}),
            plan_hash="h5",
        )
        self.db.add(it)
        await self.db.commit()

        rc = await recheck_single_item(self.db, mp, "recheck-movie-1")
        self.assertTrue(rc["ok"])
        self.assertEqual(rc["status"], "resolved")
        refreshed = await self.db.get(TransferRepairItem, "recheck-movie-1")
        self.assertEqual(refreshed.resolution_code, "already_present_verified")
        self.assertEqual(refreshed.target_path, dest_file)


if __name__ == "__main__":
    unittest.main(verbosity=2)
