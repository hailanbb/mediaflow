"""v2.6.2 第二批交付验收测试套件：
- Item 3: 整理失败历史支持断点续扫（双游标持久化、扫描期间插入新失败翻页偏移、跨服务重启续扫、历史 ID 去重零重项）
- Item 4: 存储格式异常进入待核实（区分有效空列表、有效非空列表、未知结构、读取超时，记录存储+目录+原因并支持恢复重读）
"""

from __future__ import annotations

import os
import posixpath
import shutil
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock

# 隔离测试数据目录，严禁触碰生产 data/mediaflow.db
_TMP_TEST_DIR = tempfile.mkdtemp(prefix="mf_test_v262_batch2_")
os.environ["MF_DATA_DIR"] = _TMP_TEST_DIR

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.clients.moviepilot import MoviePilotClient
from app.database import Base
from app.services.transfer_repair_service import (
    get_or_create_baseline,
    get_repair_items,
    get_repair_summary,
    scan_new_failures,
)


class _FakeMPForBackfill:
    """按 ID 降序分页模拟 MoviePilot /api/v1/history/transfer 与 /api/v1/storage/list。"""

    def __init__(self, history_records: list[dict], existing_files: set[str]):
        self.origin = "http://mock-mp:3000"
        self.version = "v2.15.6"
        self.history_records = list(history_records)
        self.existing_files = set(existing_files)
        self.requested_pages: list[int] = []

    async def get_system_version(self) -> str:
        return self.version

    async def get_transfer_queue(self) -> list[dict]:
        return []

    async def get_transfer_history_paginated(self, status=None, title=None, page=1, count=50):
        if status is False and not title:
            self.requested_pages.append(int(page))
        rows = [
            r
            for r in self.history_records
            if (status is None or r.get("status") == status)
            and (not title or title in str(r.get("title") or ""))
        ]
        rows.sort(key=lambda r: int(r.get("id") or 0), reverse=True)
        start = (page - 1) * count
        end = start + count
        return {"total": len(rows), "list": rows[start:end]}

    async def list_storage_dir(self, storage: str, dir_path: str):
        norm_dir = posixpath.normpath(str(dir_path).replace("\\", "/"))
        entries = []
        for fpath in sorted(self.existing_files):
            if posixpath.dirname(fpath) == norm_dir:
                entries.append(
                    {
                        "name": posixpath.basename(fpath),
                        "path": fpath,
                        "type": "file",
                        "size": 600 * 1024 * 1024,
                        "storage": storage or "local",
                    }
                )
        return True, entries, ""


class TestV262Batch2TransferBackfillAndStorage(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.case_dir = tempfile.mkdtemp(prefix="mf_case_b2_", dir=_TMP_TEST_DIR)

    async def asyncTearDown(self):
        shutil.rmtree(self.case_dir, ignore_errors=True)

    async def test_item3_resume_backfill_with_mid_scan_insertion_and_restart(self):
        """验收第 3 项：每轮 2 页 × 每页 2 条，构造超限失败记录 + 两轮间插入新失败 + 模拟重启服务。"""
        db_file = os.path.join(self.case_dir, "restart_resume.db").replace("\\", "/")
        db_url = f"sqlite+aiosqlite:///{db_file}"

        engine1 = create_async_engine(db_url, echo=False)
        async with engine1.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_maker1 = async_sessionmaker(engine1, class_=AsyncSession, expire_on_commit=False)

        # 初始仅存在基线记录 #100
        base_rec = {
            "id": 100,
            "status": False,
            "title": "旧基线剧",
            "src": "/downloads/OldShow/OldShow.S01E01.mkv",
            "src_storage": "local",
            "errmsg": "旧错误",
        }
        files = {f"/downloads/ShowA/ShowA.S01E{ep:02d}.mkv" for ep in range(1, 10)}
        mp = _FakeMPForBackfill([base_rec], files)

        async with session_maker1() as db1:
            baseline = await get_or_create_baseline(db1, mp)
            self.assertEqual(baseline.baseline_history_id, 100)

            # 注入 6 条接管范围内失败记录 (#101..#106)，超过单轮上限 (2 页 × 2 条 = 4 条)
            for ep in range(1, 7):
                mp.history_records.append(
                    {
                        "id": 100 + ep,
                        "status": False,
                        "title": "断点测试剧",
                        "tmdbid": 88001,
                        "src": f"/downloads/ShowA/ShowA.S01E{ep:02d}.mkv",
                        "src_storage": "local",
                        "errmsg": "copy 失败",
                    }
                )

            mp.requested_pages.clear()
            r1 = await scan_new_failures(db1, mp, max_pages=2, page_size=2)
            self.assertEqual(r1["new_failures_found"], 4)
            self.assertEqual(r1["latest_checked_id"], 106)
            self.assertTrue(r1["backfill_active"])
            self.assertEqual(r1["backfill_cursor_id"], 103)
            self.assertEqual(r1["backfill_floor_id"], 100)
            self.assertEqual(mp.requested_pages, [1, 2])

        # 彻底销毁连接池模拟服务重启，并在两轮之间插入一条新失败 #107（导致 #103 下移到第 3 页、#101 下移到第 4 页）
        await engine1.dispose()
        mp.history_records.append(
            {
                "id": 107,
                "status": False,
                "title": "断点测试剧",
                "tmdbid": 88001,
                "src": "/downloads/ShowA/ShowA.S01E07.mkv",
                "src_storage": "local",
                "errmsg": "copy 失败",
            }
        )

        engine2 = create_async_engine(db_url, echo=False)
        session_maker2 = async_sessionmaker(engine2, class_=AsyncSession, expire_on_commit=False)
        try:
            async with session_maker2() as db2:
                # 重启后先核对仪表盘摘要能还原未完成的回补状态
                sum_before_r2 = await get_repair_summary(db2, mp)
                self.assertTrue(sum_before_r2["backfill_active"])
                self.assertEqual(sum_before_r2["backfill_cursor_id"], 103)

                # 第 2 轮：兼顾顶部新增 (#107) 与未扫完旧页 (第 3 页含 #103, #102；#103 自动去重)
                mp.requested_pages.clear()
                r2 = await scan_new_failures(db2, mp, max_pages=2, page_size=2)
                self.assertEqual(r2["new_head_failures_found"], 1)
                self.assertEqual(r2["backfill_failures_found"], 1)
                self.assertEqual(r2["new_failures_found"], 2)
                self.assertEqual(r2["latest_checked_id"], 107)
                self.assertTrue(r2["backfill_active"])
                self.assertEqual(r2["backfill_cursor_id"], 102)
                self.assertEqual(mp.requested_pages, [1, 3])

                # 第 3 轮：继续回补末页 (第 4 页含 #101, #100)，触达基线 #100 完成全部回补
                mp.requested_pages.clear()
                r3 = await scan_new_failures(db2, mp, max_pages=2, page_size=2)
                self.assertEqual(r3["new_head_failures_found"], 0)
                self.assertEqual(r3["backfill_failures_found"], 1)
                self.assertFalse(r3["backfill_active"])
                self.assertFalse(r3["truncated"])
                self.assertEqual(mp.requested_pages, [1, 4])

                pending = await get_repair_items(db2, tab="pending", limit=50)
                self.assertEqual(pending["total"], 7, "接管范围内 #101..#107 共 7 条记录必须全部可见且不漏末页")

                all_hist_ids = []
                for it in pending["items"]:
                    self.assertEqual(len(it["history_ids"]), 1, f"同一条历史严禁重复关联: {it}")
                    all_hist_ids.extend(it["history_ids"])

                self.assertEqual(sorted(all_hist_ids), [101, 102, 103, 104, 105, 106, 107])
                self.assertNotIn(100, all_hist_ids, "基线 #100 绝不能被导入")

                sum_after = await get_repair_summary(db2, mp)
                self.assertFalse(sum_after["backfill_active"])
                self.assertIn("历史回补已完成", sum_after["backfill_status_text"])
        finally:
            await engine2.dispose()

    async def test_item4_storage_list_formats_and_waiting_environment_recovery(self):
        """验收第 4 项：模拟有效空列表、有效非空列表、未知结构、读取超时及恢复后重读。"""
        engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        # 使用真实的 MoviePilotClient.list_storage_dir 解析逻辑（仅桩化底层 HTTP _post / _get）
        mp = MoviePilotClient.__new__(MoviePilotClient)
        mp.origin = "http://real-parser-mp:3000"
        mp.get_system_version = AsyncMock(return_value="v2.15.6")
        mp.get_transfer_queue = AsyncMock(return_value=[])

        history_rows = [
            {"id": 200, "status": False, "title": "基线", "src": "/base/b.mkv", "src_storage": "local", "errmsg": "基线"},
        ]

        async def _fake_history(status=None, title=None, page=1, count=50):
            rows = [
                r
                for r in history_rows
                if (status is None or r.get("status") == status)
                and (not title or title in str(r.get("title") or ""))
            ]
            rows.sort(key=lambda r: int(r.get("id") or 0), reverse=True)
            s = (page - 1) * count
            return {"total": len(rows), "list": rows[s : s + count]}

        mp.get_transfer_history_paginated = _fake_history

        # 按 (storage, norm_path_with_trailing_slash) 控制底层 /api/v1/storage/list 返回
        storage_raw_responses: dict[tuple[str, str], object] = {
            # 1) 有效空列表（含父目录也返回有效列表，代表目录确实为空）
            ("local", "/valid_empty/sub/"): [],
            ("local", "/valid_empty/"): [{"name": "sub", "path": "/valid_empty/sub", "type": "dir"}],
            # 2) 有效非空列表（带标准包装 {"success": True, "data": [...]})
            ("local", "/valid_nonempty/"): {
                "success": True,
                "data": [
                    {
                        "name": "GoodShow.S01E02.mkv",
                        "path": "/valid_nonempty/GoodShow.S01E02.mkv",
                        "type": "file",
                        "size": 700 * 1024 * 1024,
                        "storage": "local",
                    }
                ],
            },
            # 3) 未知字典结构（旧版会被误判为成功且文件数为 0！）
            ("u115", "/unknown_shape/show/"): {"unexpected_key": "gateway_html_or_schema_change"},
            # 4) 读取超时异常
            ("smb", "/timeout_dir/show/"): TimeoutError("ReadTimeout while listing smb share"),
        }

        async def _fake_post(api_path: str, json: dict | None = None, **kwargs):
            self.assertEqual(api_path, "/api/v1/storage/list")
            key = (str(json.get("storage") or "local"), str(json.get("path") or ""))
            outcome = storage_raw_responses.get(key, [])
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        mp._post = _fake_post

        # 先单测验证 list_storage_dir 对边界结构的严格区分
        ok_bad_data, _, err_bad_data = await mp.list_storage_dir("u115", "/unknown_shape/show")
        self.assertFalse(ok_bad_data)
        self.assertIn("无法识别的字典结构", err_bad_data)

        try:
            async with session_maker() as db:
                await get_or_create_baseline(db, mp)

                # 新增 4 条对应四种存储返回场景的失败记录
                history_rows.extend(
                    [
                        {
                            "id": 201,
                            "status": False,
                            "title": "空目录剧",
                            "tmdbid": 9001,
                            "src": "/valid_empty/sub/GoneShow.S01E01.mkv",
                            "src_storage": "local",
                            "errmsg": "源文件不存在",
                        },
                        {
                            "id": 202,
                            "status": False,
                            "title": "正常库存剧",
                            "tmdbid": 9002,
                            "src": "/valid_nonempty/GoodShow.S01E02.mkv",
                            "src_storage": "local",
                            "errmsg": "copy 失败",
                        },
                        {
                            "id": 203,
                            "status": False,
                            "title": "未知结构剧",
                            "tmdbid": 9003,
                            "src": "/unknown_shape/show/Mystery.S01E03.mkv",
                            "src_storage": "u115",
                            "errmsg": "copy 失败",
                        },
                        {
                            "id": 204,
                            "status": False,
                            "title": "超时剧",
                            "tmdbid": 9004,
                            "src": "/timeout_dir/show/Timeout.S01E04.mkv",
                            "src_storage": "smb",
                            "errmsg": "copy 失败",
                        },
                    ]
                )

                scan1 = await scan_new_failures(db, mp)
                self.assertEqual(scan1["new_failures_found"], 4)
                # 仅 #201（有效空列表）可按源缺失跳过；#203 与 #204 绝不跳过！
                self.assertEqual(scan1["skipped_source_missing"], 1)
                self.assertEqual(scan1["pending_new"], 3)

                pending_items = {it["title"]: it for it in (await get_repair_items(db, tab="pending"))["items"]}
                skipped_items = {it["title"]: it for it in (await get_repair_items(db, tab="rules_records"))["items"]}

                # 前两种：按实际库存处理
                self.assertIn("空目录剧", skipped_items)
                self.assertEqual(skipped_items["空目录剧"]["skip_reason"], "source_missing")
                self.assertIn("正常库存剧", pending_items)
                self.assertEqual(pending_items["正常库存剧"]["status"], "ready")

                # 后两种：进入 waiting_environment（显示待核实），记录存储、目录与失败原因，绝不跳过
                for title, expected_st, expected_dir, expected_err in [
                    ("未知结构剧", "u115", "/unknown_shape/show", "无法识别的字典结构"),
                    ("超时剧", "smb", "/timeout_dir/show", "TimeoutError"),
                ]:
                    self.assertIn(title, pending_items)
                    item = pending_items[title]
                    self.assertEqual(item["status"], "waiting_environment")
                    self.assertIsNone(item["skip_reason"])
                    self.assertIn("待核实", item["main_block_reason"])
                    self.assertIn(expected_st, item["main_block_reason"])
                    self.assertIn(expected_dir, item["main_block_reason"])
                    self.assertIn(expected_err, item["main_block_reason"])
                    sp = item["evidence"]["storage_probe"]
                    self.assertFalse(sp["storage_healthy"])
                    self.assertEqual(sp["checked_storage"], expected_st)
                    self.assertEqual(sp["checked_dir"], expected_dir)

                # 模拟两个异常存储恢复正常（u115 返回真实文件，smb 返回有效空目录）后自动重读恢复
                storage_raw_responses[("u115", "/unknown_shape/show/")] = [
                    {
                        "name": "Mystery.S01E03.mkv",
                        "path": "/unknown_shape/show/Mystery.S01E03.mkv",
                        "type": "file",
                        "size": 800 * 1024 * 1024,
                        "storage": "u115",
                    }
                ]
                storage_raw_responses[("smb", "/timeout_dir/show/")] = []
                storage_raw_responses[("smb", "/timeout_dir/")] = [
                    {"name": "show", "path": "/timeout_dir/show", "type": "dir"}
                ]

                scan2 = await scan_new_failures(db, mp)
                self.assertEqual(scan2["env_recovered"], 2)

                pending_after = {it["title"]: it for it in (await get_repair_items(db, tab="pending"))["items"]}
                skipped_after = {it["title"]: it for it in (await get_repair_items(db, tab="rules_records"))["items"]}
                self.assertEqual(pending_after["未知结构剧"]["status"], "ready")
                self.assertIn("超时剧", skipped_after)
                self.assertEqual(skipped_after["超时剧"]["skip_reason"], "source_missing")
        finally:
            await engine.dispose()


if __name__ == "__main__":
    unittest.main(verbosity=2)
