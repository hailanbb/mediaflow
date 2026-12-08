"""专项验收：媒体整理修复「跳过与搁置记录」批量删除与防回灌逻辑。"""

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

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from app.models.transfer_repair import TransferRepairBaseline, TransferRepairItem
from app.services.transfer_repair_service import (
    delete_repair_items_batch,
    get_or_create_baseline,
    get_repair_items,
    scan_new_failures,
)


class FakeMPClientForDelete:
    """模拟 MP：用于验证删除跳过/搁置记录后再次扫描不会回灌旧失败 ID。"""

    def __init__(self, history_records: list[dict], existing_files: list[str] | None = None) -> None:
        self.base_url = "https://mp.local.test"
        self.history_records = list(history_records)
        self.existing_files = set(existing_files or [])

    async def close(self) -> None:
        return None

    async def get_version(self) -> str:
        return "v2.15.6"

    async def get_transfer_queue(self):
        return []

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
        if norm == "/video/downloads/电影":
            entries = [
                {"name": "Alive.2026.mkv", "path": "/video/downloads/电影/Alive.2026.mkv", "type": "file", "size": 5_000_000_000}
            ]
            for f in self.existing_files:
                entries.append({"name": posixpath.basename(f), "path": f, "type": "file", "size": 2_000_000_000})
            return True, entries, ""
        return True, [], ""


class TestTransferRepairSkippedBatchDelete(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.session_factory = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)

    async def asyncTearDown(self) -> None:
        await self.engine.dispose()

    async def _seed_baseline(self, db: AsyncSession, baseline_id: int = 1000, last_scanned: int = 1050) -> TransferRepairBaseline:
        b = TransferRepairBaseline(
            mp_origin="https://mp.local.test",
            baseline_history_id=baseline_id,
            baseline_status="active",
            last_scanned_history_id=last_scanned,
            config_json=json.dumps(
                {
                    "scan_cursor": {
                        "latest_checked_id": last_scanned,
                        "pending_gaps": [],
                        "seen_history_ids": [],
                        "last_total": 0,
                        "last_head_only": False,
                    }
                },
                ensure_ascii=False,
            ),
        )
        db.add(b)
        await db.commit()
        return b

    async def _add_item(
        self,
        db: AsyncSession,
        *,
        item_id: str,
        status: str,
        history_id: int,
        is_protected: bool = False,
        skip_reason: str | None = None,
    ) -> TransferRepairItem:
        it = TransferRepairItem(
            id=item_id,
            source_path=f"/video/downloads/电影/{item_id}.mkv",
            file_basename=f"{item_id}.mkv",
            src_storage="local",
            latest_history_id=history_id,
            mp_history_ids_json=json.dumps([history_id]),
            title=item_id,
            media_type="movie",
            status=status,
            is_protected=is_protected,
            skip_reason=skip_reason,
            raw_error=f"/video/downloads/电影/{item_id}.mkv 不存在" if status == "skipped" else "copy 失败",
        )
        db.add(it)
        return it

    async def test_01_delete_selected_only_allows_skipped_and_protected(self) -> None:
        """按勾选 item_ids 批量删除时，仅删 skipped/protected，误传 ready/verifying/resolved 必须自动忽略。"""
        async with self.session_factory() as db:
            await self._seed_baseline(db)
            await self._add_item(db, item_id="skip-1", status="skipped", history_id=1010, skip_reason="source_missing")
            await self._add_item(db, item_id="prot-1", status="protected", history_id=1011, is_protected=True)
            await self._add_item(db, item_id="ready-1", status="ready", history_id=1012)
            await self._add_item(db, item_id="ver-1", status="verifying", history_id=1013)
            await self._add_item(db, item_id="res-1", status="resolved", history_id=1014)
            await db.commit()

            res = await delete_repair_items_batch(
                db, item_ids=["skip-1", "prot-1", "ready-1", "ver-1", "res-1"]
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["deleted"], 2)
            self.assertEqual(res["skipped_deleted"], 1)
            self.assertEqual(res["protected_deleted"], 1)
            self.assertEqual(res["ignored"], 3)

            remaining_ids = {
                x.id for x in (await db.execute(select(TransferRepairItem))).scalars().all()
            }
            self.assertEqual(remaining_ids, {"ready-1", "ver-1", "res-1"})

    async def test_02_delete_all_scope_clears_over_50_without_affecting_other_tabs(self) -> None:
        """scope=skipped_and_protected 可一次性清空超过 50 条跳过/搁置记录，且保留待处理记录。"""
        async with self.session_factory() as db:
            await self._seed_baseline(db)
            for idx in range(70):
                await self._add_item(
                    db,
                    item_id=f"skip-{idx}",
                    status="skipped",
                    history_id=1100 + idx,
                    skip_reason="source_missing",
                )
            await self._add_item(db, item_id="prot-a", status="protected", history_id=1200, is_protected=True)
            await self._add_item(db, item_id="pending-keep", status="needs_confirmation", history_id=1201)
            await db.commit()

            before = await get_repair_items(db, tab="rules_records", group_by="none", limit=50)
            self.assertEqual(before["total"], 71)
            self.assertEqual(len(before["items"]), 50)

            res = await delete_repair_items_batch(db, scope="skipped_and_protected")
            self.assertTrue(res["ok"])
            self.assertEqual(res["deleted"], 71)
            self.assertEqual(res["skipped_deleted"], 70)
            self.assertEqual(res["protected_deleted"], 1)

            after = await get_repair_items(db, tab="rules_records", group_by="none", limit=200)
            self.assertEqual(after["total"], 0)
            self.assertEqual(after["items"], [])

            still = await db.get(TransferRepairItem, "pending-keep")
            self.assertIsNotNone(still)
            self.assertEqual(still.status, "needs_confirmation")

    async def test_03_deleted_history_ids_not_reimported_on_subsequent_scan(self) -> None:
        """删除跳过记录后，已删历史 ID 沉淀至 seen_history_ids，后续立即检查不会回灌旧失败，但新失败 ID 正常发现。"""
        async with self.session_factory() as db:
            await self._seed_baseline(db, baseline_id=1000, last_scanned=1000)
            mp = FakeMPClientForDelete(
                history_records=[
                    {
                        "id": 1005,
                        "status": False,
                        "title": "已删旧电影A",
                        "type": "电影",
                        "src": "/video/downloads/电影/OldA.mkv",
                        "src_storage": "local",
                        "errmsg": "/video/downloads/电影/OldA.mkv 不存在",
                        "date": "2026-12-08 22:07:20",
                    },
                    {
                        "id": 1006,
                        "status": False,
                        "title": "已删旧电影B",
                        "type": "电影",
                        "src": "/video/downloads/电影/OldB.mkv",
                        "src_storage": "local",
                        "errmsg": "/video/downloads/电影/OldB.mkv 不存在",
                        "date": "2026-12-08 22:07:21",
                    },
                ]
            )
            scan1 = await scan_new_failures(db, mp, max_pages=2, page_size=50)
            self.assertEqual(scan1["skipped_source_missing"], 2)

            del_res = await delete_repair_items_batch(db, scope="skipped_and_protected")
            self.assertEqual(del_res["deleted"], 2)

            # 再次扫描同一批 MP 历史：绝不应把 #1005 / #1006 重新拉回来
            scan2 = await scan_new_failures(db, mp, max_pages=2, page_size=50)
            self.assertEqual(scan2["new_failures_found"], 0)
            after_scan2 = await get_repair_items(db, tab="rules_records", group_by="none", limit=200)
            self.assertEqual(after_scan2["total"], 0)

            # 新增一条更大 ID 的真实失败：按 R33 正常被扫描发现
            mp.history_records.append(
                {
                    "id": 1009,
                    "status": False,
                    "title": "后续新失败电影",
                    "type": "电影",
                    "src": "/video/downloads/电影/NewFail.mkv",
                    "src_storage": "local",
                    "errmsg": "/video/downloads/电影/NewFail.mkv 不存在",
                    "date": "2026-12-08 23:05:00",
                }
            )
            scan3 = await scan_new_failures(db, mp, max_pages=2, page_size=50)
            self.assertEqual(scan3["new_failures_found"], 1)
            self.assertEqual(scan3["skipped_source_missing"], 1)

    async def test_04_empty_params_and_skipped_only_scope(self) -> None:
        """空参数返回校验提示；skipped_only 仅删除自动跳过项并保留手动搁置项。"""
        async with self.session_factory() as db:
            await self._seed_baseline(db)
            await self._add_item(db, item_id="skip-x", status="skipped", history_id=1301, skip_reason="source_missing")
            await self._add_item(db, item_id="prot-x", status="protected", history_id=1302, is_protected=True)
            await db.commit()

            bad = await delete_repair_items_batch(db)
            self.assertFalse(bad["ok"])
            self.assertEqual(bad["deleted"], 0)

            only_skip = await delete_repair_items_batch(db, scope="skipped_only")
            self.assertTrue(only_skip["ok"])
            self.assertEqual(only_skip["deleted"], 1)
            self.assertEqual(only_skip["skipped_deleted"], 1)
            self.assertEqual(only_skip["protected_deleted"], 0)
            self.assertIsNone(await db.get(TransferRepairItem, "skip-x"))
            self.assertIsNotNone(await db.get(TransferRepairItem, "prot-x"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
