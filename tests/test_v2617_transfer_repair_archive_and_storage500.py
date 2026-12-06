"""v2.6.17 媒体整理修复：存储 HTTP 500 父目录溯源、CD2 归档库跨库完备核验、提交后新失败即时回流与批量交互验收测试。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import posixpath
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

_TMP_DIR = tempfile.mkdtemp(prefix="mf_test_v2617_repair_")
os.environ["MF_DATA_DIR"] = _TMP_DIR

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import VERSION
from app.database import Base
from app.models.transfer_repair import TransferRepairItem
from app.services.transfer_repair_service import (
    _StorageProbeCache,
    execute_repair_plans,
    get_or_create_baseline,
    get_repair_summary,
    restore_repair_items_batch,
    scan_new_failures,
    scrape_repair_target,
    verify_inflight_items,
    verify_repair_item,
)


class MockMPWithStorage500:
    """高保真模拟 MoviePilot v2.15.6 /api/v1/storage/list 对不存在目录抛 HTTP 500 及后台失败历史。"""

    def __init__(self) -> None:
        self.origin = "http://mock-mp:3000"
        self.version = "v2.15.6"
        self.storage_dirs: dict[tuple[str, str], object] = {}
        self.list_calls: list[tuple[str, str]] = []
        self.history_records: list[dict] = []
        self.queue_items: list[dict] = []
        self.manual_calls: list[dict] = []

    async def get_system_version(self) -> str:
        return self.version

    async def get_transfer_queue(self) -> list[dict]:
        return self.queue_items

    async def get_transfer_history_paginated(self, status=None, title=None, page=1, count=50):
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
        self.list_calls.append(key)
        if key not in self.storage_dirs:
            return (
                False,
                [],
                "HTTPStatusError: MoviePilot HTTP 500 (/api/v1/storage/list): Internal Server Error",
            )
        val = self.storage_dirs[key]
        if isinstance(val, tuple):
            return val
        return True, list(val), ""

    async def get_manual_target_path(self, fileitem, storage="local"):
        return {
            "success": True,
            "data": {
                "target_storage": "local",
                "target_path": "/video/link/电视剧",
                "transfer_type": "copy",
                "scrape": True,
                "library_type_folder": False,
                "library_category_folder": True,
            },
        }

    async def manual_transfer_v2(self, payload: dict):
        self.manual_calls.append(dict(payload))
        return {"success": True, "data": {}}


class MockCD2Archive:
    """模拟 CloudDrive2 归档库（/115/Library_incs/nas.finish）跨分类目录树。"""

    def __init__(self, tree: dict[str, list[dict]]) -> None:
        self.tree = {posixpath.normpath(k): v for k, v in tree.items()}
        self.calls: list[str] = []

    async def list_files(self, dir_path: str, force_refresh: bool = False) -> list[dict]:
        norm = posixpath.normpath(dir_path)
        self.calls.append(norm)
        if norm not in self.tree:
            raise RuntimeError(f"CD2 path not found: {norm}")
        return list(self.tree[norm])


class TestV2617TransferRepairArchiveAndStorage500(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
        self.session_factory = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.db = self.session_factory()

    async def asyncTearDown(self) -> None:
        await self.db.close()
        await self.engine.dispose()

    async def test_storage_list_http500_ancestor_disambiguation(self):
        """验证 MP storage/list 对未创建季目录抛 HTTP 500 时回溯祖先判定健康不存在，同时保留真实故障拦截。"""
        self.assertGreaterEqual(tuple(int(x) for x in VERSION.split(".")), (2, 6, 17))
        mp = MockMPWithStorage500()
        # 1) 复刻《卡伦·里德》现场：剧集空壳目录存在（返回 []），上级分类目录有 2 个条目，但 Season 1 不存在抛 500
        show_shell = "/video/link/电视剧/纪录片/卡伦·里德的审判 (2026) [tmdbid=340615]"
        mp.storage_dirs[("local", "/video/link/电视剧/纪录片")] = [
            {"name": "卡伦·里德的审判 (2026) [tmdbid=340615]", "path": show_shell, "type": "dir"},
            {"name": "地球脉动 (2006) [tmdbid=1044]", "path": "/video/link/电视剧/纪录片/地球脉动 (2006) [tmdbid=1044]", "type": "dir"},
        ]
        mp.storage_dirs[("local", show_shell)] = []

        cache = _StorageProbeCache(mp)
        p1 = await cache.probe_file("local", f"{show_shell}/Season 1/Karen.S01E01.mkv")
        self.assertTrue(p1["healthy"], "未创建的 Season 1 抛 500 经祖先核实后绝不能误报存储不可达！")
        self.assertFalse(p1["exists"])
        calls_after_ep1 = len(mp.list_calls)

        # 同目录第 2、3 集直接命中缓存，零额外远程调用
        p2 = await cache.probe_file("local", f"{show_shell}/Season 1/Karen.S01E02.mkv")
        p3 = await cache.probe_file("local", f"{show_shell}/Season 1/Karen.S01E03.mkv")
        self.assertTrue(p2["healthy"] and not p2["exists"])
        self.assertTrue(p3["healthy"] and not p3["exists"])
        self.assertEqual(len(mp.list_calls), calls_after_ep1, "同季多集核查应复用已证实的不存在目录缓存")

        # 2) 全新剧集：连剧集根目录与 Season 1 均尚未创建（两级均抛 500），但分类目录健康且不含该剧根
        p_new = await cache.probe_file(
            "local",
            "/video/link/电视剧/纪录片/全新未建目录剧 (2026) [tmdbid=999999]/Season 1/New.S01E01.mkv",
        )
        self.assertTrue(p_new["healthy"])
        self.assertFalse(p_new["exists"])

        # 3) 真实目录异常：父目录明确包含 BrokenDir 子目录，但列举 BrokenDir 本身却抛 HTTP 500 -> 必须拦截为 unhealthy
        mp.storage_dirs[("local", "/video/link/电视剧/国产剧")] = [
            {"name": "BrokenDir", "path": "/video/link/电视剧/国产剧/BrokenDir", "type": "dir"},
        ]
        p_broken = await cache.probe_file("local", "/video/link/电视剧/国产剧/BrokenDir/Ep01.mkv")
        self.assertFalse(p_broken["healthy"], "父目录已存在该子目录却报 500 时必须保持待核实拦截！")
        self.assertIn("HTTP 500", p_broken["error"])

        # 4) 整条链路离线（祖先也全部 500 / 超时）-> 保持 unhealthy
        p_offline = await cache.probe_file("u115", "/offline_mount/电视剧/Show/Season 1/Ep01.mkv")
        self.assertFalse(p_offline["healthy"])

    async def test_cross_library_cd2_archive_auto_closes_in_scan_execute_and_verify(self):
        """验证已归档至 nas.finish 的剧集（含异名发布组 MWeb vs CatEDU、跨分类纪录片 vs 综艺）全链路自动结案。"""
        arc_root = "/115/Library_incs/nas.finish"
        cd2 = MockCD2Archive(
            {
                arc_root: [
                    {"name": "电视剧", "path": f"{arc_root}/电视剧", "isDirectory": True, "size": 0},
                ],
                f"{arc_root}/电视剧": [
                    {"name": "纪录片", "path": f"{arc_root}/电视剧/纪录片", "isDirectory": True, "size": 0},
                    {"name": "综艺", "path": f"{arc_root}/电视剧/综艺", "isDirectory": True, "size": 0},
                ],
                f"{arc_root}/电视剧/纪录片": [
                    {
                        "name": "卡伦·里德的审判：雪地警员死亡谜案 (2026) [tmdbid=340615]",
                        "path": f"{arc_root}/电视剧/纪录片/卡伦·里德的审判：雪地警员死亡谜案 (2026) [tmdbid=340615]",
                        "isDirectory": True,
                        "size": 0,
                    },
                    {
                        "name": "姐姐家的产地直送 (2024) [tmdbid=258932]",
                        "path": f"{arc_root}/电视剧/纪录片/姐姐家的产地直送 (2024) [tmdbid=258932]",
                        "isDirectory": True,
                        "size": 0,
                    },
                ],
                f"{arc_root}/电视剧/综艺": [
                    {
                        "name": "姐姐家的产地直送 (2024) [tmdbid=258932]",
                        "path": f"{arc_root}/电视剧/综艺/姐姐家的产地直送 (2024) [tmdbid=258932]",
                        "isDirectory": True,
                        "size": 0,
                    },
                ],
                f"{arc_root}/电视剧/纪录片/卡伦·里德的审判：雪地警员死亡谜案 (2026) [tmdbid=340615]": [
                    {
                        "name": "Season 1",
                        "path": f"{arc_root}/电视剧/纪录片/卡伦·里德的审判：雪地警员死亡谜案 (2026) [tmdbid=340615]/Season 1",
                        "isDirectory": True,
                        "size": 0,
                    },
                ],
                f"{arc_root}/电视剧/纪录片/卡伦·里德的审判：雪地警员死亡谜案 (2026) [tmdbid=340615]/Season 1": [
                    {
                        "name": "卡伦·里德的审判 - S01E01 - The.Trials.of.Karen.Read.S01E01.1080p.MWeb.mkv",
                        "path": f"{arc_root}/电视剧/纪录片/卡伦·里德的审判：雪地警员死亡谜案 (2026) [tmdbid=340615]/Season 1/卡伦·里德的审判 - S01E01 - The.Trials.of.Karen.Read.S01E01.1080p.MWeb.mkv",
                        "isDirectory": False,
                        "size": 1850 * 1024 * 1024,
                    },
                    {
                        "name": "卡伦·里德的审判 - S01E02.part1.mkv",
                        "path": f"{arc_root}/电视剧/纪录片/卡伦·里德的审判：雪地警员死亡谜案 (2026) [tmdbid=340615]/Season 1/卡伦·里德的审判 - S01E02.part1.mkv",
                        "isDirectory": False,
                        "size": 900 * 1024 * 1024,
                    },
                ],
                # 纪录片下仅有 Season 2，综艺下才有 Season 3（复刻真实双目录跨分类场景）
                f"{arc_root}/电视剧/纪录片/姐姐家的产地直送 (2024) [tmdbid=258932]": [
                    {
                        "name": "Season 2",
                        "path": f"{arc_root}/电视剧/纪录片/姐姐家的产地直送 (2024) [tmdbid=258932]/Season 2",
                        "isDirectory": True,
                        "size": 0,
                    },
                ],
                f"{arc_root}/电视剧/综艺/姐姐家的产地直送 (2024) [tmdbid=258932]": [
                    {
                        "name": "Season 3",
                        "path": f"{arc_root}/电视剧/综艺/姐姐家的产地直送 (2024) [tmdbid=258932]/Season 3",
                        "isDirectory": True,
                        "size": 0,
                    },
                ],
                f"{arc_root}/电视剧/综艺/姐姐家的产地直送 (2024) [tmdbid=258932]/Season 3": [
                    {
                        "name": "姐姐家的产地直送 - S03E10 - Fresh.off.the.Sea.S03E10.JKCT.mkv",
                        "path": f"{arc_root}/电视剧/综艺/姐姐家的产地直送 (2024) [tmdbid=258932]/Season 3/姐姐家的产地直送 - S03E10 - Fresh.off.the.Sea.S03E10.JKCT.mkv",
                        "isDirectory": False,
                        "size": 2400 * 1024 * 1024,
                    },
                ],
            }
        )

        mp = MockMPWithStorage500()
        mp.history_records = [
            {"id": 1000, "status": False, "title": "基线", "src": "/dl/base.mkv", "errmsg": "base"},
        ]
        dl_karen = "/video/downloads/电视剧/Karen.Read.CatEDU"
        dl_fresh = "/video/downloads/电视剧/Fresh.S03.JKCT"
        mp.storage_dirs[("local", dl_karen)] = [
            {"name": "Karen.Read.S01E01.CatEDU.mkv", "path": f"{dl_karen}/Karen.Read.S01E01.CatEDU.mkv", "type": "file", "size": 1900 * 1024 * 1024},
            {"name": "Karen.Read.S01E02.CatEDU.mkv", "path": f"{dl_karen}/Karen.Read.S01E02.CatEDU.mkv", "type": "file", "size": 1900 * 1024 * 1024},
        ]
        mp.storage_dirs[("local", dl_fresh)] = [
            {"name": "Fresh.S03E10.JKCT.mkv", "path": f"{dl_fresh}/Fresh.S03E10.JKCT.mkv", "type": "file", "size": 2450 * 1024 * 1024},
        ]
        mp.storage_dirs[("local", "/video/link/电视剧/纪录片")] = [
            {"name": "卡伦·里德的审判：雪地警员死亡谜案 (2026) [tmdbid=340615]", "type": "dir"},
        ]
        mp.storage_dirs[("local", "/video/link/电视剧/纪录片/卡伦·里德的审判：雪地警员死亡谜案 (2026) [tmdbid=340615]")] = []

        orig_init = _StorageProbeCache.__init__

        def _patched_init(cache_self, mp_client, *, cd2_client=None, archive_roots=None):
            orig_init(cache_self, mp_client, cd2_client=cd2, archive_roots=[arc_root])

        with patch.object(_StorageProbeCache, "__init__", _patched_init):
            await get_or_create_baseline(self.db, mp)
            # 1) 扫描阶段：S01E01（异名发布组已归档）与 S03E10（跨分类已归档）自动结案；
            #    S01E02 在归档库仅有 part1 分段，整集 E02 绝不能被误判为已完备归档！
            mp.history_records.extend(
                [
                    {
                        "id": 1001,
                        "status": False,
                        "title": "卡伦·里德的审判：雪地警员死亡谜案",
                        "tmdbid": 340615,
                        "seasons": "S01",
                        "episodes": "E01",
                        "src": f"{dl_karen}/Karen.Read.S01E01.CatEDU.mkv",
                        "src_storage": "local",
                        "errmsg": "copy 失败",
                    },
                    {
                        "id": 1002,
                        "status": False,
                        "title": "姐姐家的产地直送",
                        "tmdbid": 258932,
                        "seasons": "S03",
                        "episodes": "E10",
                        "src": f"{dl_fresh}/Fresh.S03E10.JKCT.mkv",
                        "src_storage": "local",
                        "errmsg": "copy 失败",
                    },
                    {
                        "id": 1003,
                        "status": False,
                        "title": "卡伦·里德的审判：雪地警员死亡谜案",
                        "tmdbid": 340615,
                        "seasons": "S01",
                        "episodes": "E02",
                        "src": f"{dl_karen}/Karen.Read.S01E02.CatEDU.mkv",
                        "src_storage": "local",
                        "errmsg": "copy 失败",
                    },
                ]
            )
            scan_res = await scan_new_failures(self.db, mp)
            self.assertEqual(scan_res["resolved_verified"], 2)
            self.assertEqual(scan_res["pending_new"], 1, "仅含 part1 的 S01E02 必须保持待处理，不得误结案")

            summary = await get_repair_summary(self.db, mp)
            self.assertEqual(summary["counts"]["already_archived_verified"], 2)
            self.assertEqual(summary["counts"]["already_present_verified"], 2)

            # 2) 执行前门禁：若待处理项随后被归档入 nas.finish，点击执行时免调 MP 直接结案
            cd2.tree[f"{arc_root}/电视剧/纪录片/卡伦·里德的审判：雪地警员死亡谜案 (2026) [tmdbid=340615]/Season 1"].append(
                {
                    "name": "卡伦·里德的审判 - S01E02 - Complete.mkv",
                    "path": f"{arc_root}/电视剧/纪录片/卡伦·里德的审判：雪地警员死亡谜案 (2026) [tmdbid=340615]/Season 1/卡伦·里德的审判 - S01E02 - Complete.mkv",
                    "isDirectory": False,
                    "size": 1820 * 1024 * 1024,
                }
            )
            rows = (await self.db.execute(TransferRepairItem.__table__.select())).mappings().all()
            ep2_id = next(r["id"] for r in rows if "S01E02" in r["file_basename"])
            mp.manual_calls.clear()
            exec_res = await execute_repair_plans(self.db, mp, [ep2_id])
            self.assertEqual(exec_res["results"][0]["status"], "resolved")
            self.assertEqual(mp.manual_calls, [], "已归档剧集执行前应短路结案，绝不向 MP 发起重复拷贝")

            # 3) 在途核验自愈：对历史遗留 verifying 且 MP 抛 Season 1 HTTP 500 的条目，verify-inflight 直接核实归档结案
            stuck = TransferRepairItem(
                id="stuck-karen-e1",
                source_path=f"{dl_karen}/Karen.Read.S01E01.Other.mkv",
                file_basename="Karen.Read.S01E01.Other.mkv",
                file_size=1900 * 1024 * 1024,
                src_storage="local",
                target_storage="local",
                target_path="/video/link/电视剧/纪录片/卡伦·里德的审判：雪地警员死亡谜案 (2026) [tmdbid=340615]/Season 1/卡伦 - S01E01.mkv",
                title="卡伦·里德的审判：雪地警员死亡谜案",
                media_type="tv",
                tmdb_id=340615,
                season_number=1,
                episode_numbers_json="[1]",
                status="verifying",
                verification_json=json.dumps({"note": "核验存储暂时不可达: HTTPStatusError: MoviePilot HTTP 500"}),
            )
            self.db.add(stuck)
            await self.db.commit()

            inf = await verify_inflight_items(self.db, mp)
            self.assertEqual(inf["resolved"], 1)
            self.assertEqual(inf["executing_remaining"], 0)
            self.assertEqual(stuck.status, "resolved")
            self.assertEqual(stuck.resolution_code, "already_archived_verified")
            self.assertNotIn("note", json.loads(stuck.verification_json))

            # 对归档结案项调用补刮削不会误打 MP 源端路径
            sc = await scrape_repair_target(self.db, mp, "stuck-karen-e1")
            self.assertTrue(sc["ok"])
            self.assertTrue(sc.get("already_archived"))

    async def test_post_submit_mp_failure_returns_to_pending_immediately(self):
        """验证提交后 MP 后台 worker 产生新失败记录（含 verify 先跑与 scan 先跑两种时序）均立即退回待处理。"""
        mp = MockMPWithStorage500()
        mp.storage_dirs[("local", "/video/link/电视剧/国产剧/新剧 [tmdbid=777]")] = []
        mp.storage_dirs[("local", "/video/link/电视剧/国产剧")] = [
            {"name": "新剧 [tmdbid=777]", "path": "/video/link/电视剧/国产剧/新剧 [tmdbid=777]", "type": "dir"},
        ]
        mp.storage_dirs[("local", "/dl")] = [
            {"name": "Show.S01E01.mkv", "path": "/dl/Show.S01E01.mkv", "type": "file", "size": 900 * 1024 * 1024},
            {"name": "Show.S01E02.mkv", "path": "/dl/Show.S01E02.mkv", "type": "file", "size": 900 * 1024 * 1024},
        ]
        mp.history_records = [
            {"id": 500, "status": False, "title": "基线", "src": "/dl/b.mkv", "errmsg": "base"},
        ]
        await get_or_create_baseline(self.db, mp)

        # 时序 1：verify_repair_item 先于 scan 运行，通过 find_subsequent_failure 捕获 #510 > pre_submit_history_id(501)
        now = datetime.now(timezone.utc)
        it1 = TransferRepairItem(
            id="fail-race-1",
            source_path="/dl/Show.S01E01.mkv",
            file_basename="Show.S01E01.mkv",
            src_storage="local",
            target_storage="local",
            target_path="/video/link/电视剧/国产剧/新剧 [tmdbid=777]/Season 1/Show - S01E01.mkv",
            latest_history_id=501,
            mp_history_ids_json="[501]",
            title="新剧",
            media_type="tv",
            tmdb_id=777,
            season_number=1,
            episode_numbers_json="[1]",
            status="verifying",
            submitted_at=now - timedelta(seconds=8),
            last_execution_json=json.dumps({"pre_submit_history_id": 501, "submitted_at": (now - timedelta(seconds=8)).isoformat()}),
        )
        # 时序 2：scan_new_failures 先运行已把 latest_history_id 更新为 511，verify 依赖 post_submit_failure 标记同样即时回流
        it2 = TransferRepairItem(
            id="fail-race-2",
            source_path="/dl/Show.S01E02.mkv",
            file_basename="Show.S01E02.mkv",
            src_storage="local",
            target_storage="local",
            target_path="/video/link/电视剧/国产剧/新剧 [tmdbid=777]/Season 1/Show - S01E02.mkv",
            latest_history_id=502,
            mp_history_ids_json="[502]",
            title="新剧",
            media_type="tv",
            tmdb_id=777,
            season_number=1,
            episode_numbers_json="[2]",
            status="verifying",
            submitted_at=now - timedelta(seconds=8),
        )
        self.db.add_all([it1, it2])
        await self.db.commit()

        mp.history_records.extend(
            [
                {
                    "id": 510,
                    "status": False,
                    "title": "新剧",
                    "src": "/dl/Show.S01E01.mkv",
                    "errmsg": "/dl/Show.S01E01.mkv copy 失败",
                    "date": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                },
                {
                    "id": 511,
                    "status": False,
                    "title": "新剧",
                    "src": "/dl/Show.S01E02.mkv",
                    "errmsg": "目标目录存在同名文件，当前设置为不覆盖",
                    "date": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                },
            ]
        )

        r1 = await verify_repair_item(self.db, mp, "fail-race-1")
        self.assertFalse(r1["ok"])
        self.assertEqual(it1.status, "waiting_environment")
        self.assertEqual(it1.latest_history_id, 510)
        self.assertIn("copy 失败", it1.main_block_reason)

        # 对 it2 先执行一次增量扫描，再执行核验
        await scan_new_failures(self.db, mp)
        self.assertEqual(it2.latest_history_id, 511)
        r2 = await verify_repair_item(self.db, mp, "fail-race-2")
        self.assertFalse(r2["ok"])
        self.assertEqual(it2.status, "conflict", "同名文件不覆盖报错必须直接归入 conflict 冲突保护")
        self.assertIn("同名文件", it2.main_block_reason)

    async def test_batch_restore_and_frontend_ux_contract(self):
        """验证批量退回空闲核验项、批量恢复跳过项与前端轻提示/快捷按钮契约。"""
        mp = MockMPWithStorage500()
        mp.queue_items = [
            {
                "media": {"title": "忙剧", "tmdb_id": 100},
                "season": "S01",
                "tasks": [{"fileitem": {"path": "/dl/busy.mkv", "storage": "local"}, "state": "running"}],
            }
        ]
        busy_it = TransferRepairItem(
            id="b-1",
            source_path="/dl/busy.mkv",
            file_basename="busy.mkv",
            title="忙剧",
            media_type="tv",
            tmdb_id=100,
            season_number=1,
            episode_numbers_json="[1]",
            status="verifying",
        )
        idle_it = TransferRepairItem(
            id="i-1",
            source_path="/dl/idle.mkv",
            file_basename="idle.mkv",
            title="闲剧",
            media_type="tv",
            tmdb_id=101,
            season_number=2,
            episode_numbers_json="[5]",
            status="verifying",
            plan_json=json.dumps({"safe_to_execute": True}),
        )
        skip_it = TransferRepairItem(
            id="s-1",
            source_path="/dl/skip.mkv",
            file_basename="skip.mkv",
            title="跳过剧",
            media_type="tv",
            tmdb_id=102,
            season_number=1,
            episode_numbers_json="[3]",
            status="skipped",
            skip_reason="source_missing",
        )
        self.db.add_all([busy_it, idle_it, skip_it])
        await self.db.commit()

        res_exec = await restore_repair_items_batch(self.db, mp, scope="stalled_executing")
        self.assertTrue(res_exec["ok"])
        self.assertEqual((res_exec["restored"], res_exec["busy"]), (1, 1))
        self.assertEqual(idle_it.status, "ready")
        self.assertEqual(busy_it.status, "verifying")

        res_skip = await restore_repair_items_batch(self.db, mp, scope="skipped_and_protected")
        self.assertEqual(res_skip["restored"], 1)
        self.assertEqual(skip_it.status, "ready")

        html = (Path(__file__).resolve().parents[1] / "frontend" / "index.html").read_text(encoding="utf-8")
        for marker in (
            "function showToast(",
            "归档库已入库(结案)",
            "一键整理全部就绪",
            "立即核验全部",
            "一键退回空闲项",
            "全部恢复待处理",
            "/api/moviepilot/transfer-repair/restore-batch",
        ):
            self.assertIn(marker, html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
