"""v2.6.19 订阅治理专项验收测试：
1. 历史已删任务遗留的孤儿 DirectoryGroup（task_id 不在 tasks 表）不再误拦单条与批量「退订+删源」；
2. 存活任务的 pending_confirm DirectoryGroup 经 CD2 实盘复核仅剩唯一目录（另一异名/重复目录已合并移除）时自动解除阻塞；
3. 存活任务且 CD2 实盘仍存在 >=2 个冲突目录（或 CD2 读取异常）时，严格保持 409 拦截与 0 删源；
4. 资源核验 4 小时过期后，批量重查优先排列过期/待核实条目，且前端在过期提示栏内联、单卡右侧（含电影）、分类顶栏及结果弹窗均提供「重新查询所选站点」按钮。
"""

from __future__ import annotations

import atexit
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

_TMP_DIR = tempfile.mkdtemp(prefix="mf_test_v2619_")
os.environ["MF_DATA_DIR"] = _TMP_DIR
os.environ["MEDIAFLOW_ISOLATED_TEST"] = "1"

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.config import get_settings  # noqa: E402

get_settings.cache_clear()

from app.database import Base, async_session, engine  # noqa: E402
from app.models.directory_group import DirectoryGroup  # noqa: E402
from app.models.task import Task  # noqa: E402
from app.services.subscription_cd2_index import save_cd2_snapshot  # noqa: E402
from app.services.subscription_governance_service import (  # noqa: E402
    _store_item_in_resource_cache,
    save_resource_audit_cache,
    start_batch_resource_audit,
)
from app.services.subscription_service import (  # noqa: E402
    cleanup_subscription_source_season,
    execute,
    preview,
)


atexit.register(lambda: shutil.rmtree(_TMP_DIR, ignore_errors=True))


class TestV2619OrphanGroupAndSiteRecheck(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)
        import app.services.subscription_cd2_index as cd2_idx
        import app.services.subscription_governance_service as gov_svc

        cd2_idx._memory_snapshot = None
        gov_svc._memory_resource_cache = None
        gov_svc._memory_unified_snapshot = None
        gov_svc._audit_jobs.clear()

    def _build_mishi_fs_and_mocks(self, *, include_second_dir: bool = False):
        cat_dir = "/nas/电视剧/综艺"
        show_a = f"{cat_dir}/密室大逃脱 大神版 (2019) [tmdbid=109096]"
        show_b = f"{cat_dir}/密室大逃脱大神版 (2019) [tmdbid=109096]"
        s7_dir = f"{show_a}/Season 7"

        cat_entries = [{"name": "密室大逃脱 大神版 (2019) [tmdbid=109096]", "path": show_a, "isDirectory": True}]
        if include_second_dir:
            cat_entries.append({"name": "密室大逃脱大神版 (2019) [tmdbid=109096]", "path": show_b, "isDirectory": True})

        fs_tree: dict[str, list[dict]] = {
            cat_dir: cat_entries,
            show_a: [
                {"name": "Season 7", "path": s7_dir, "isDirectory": True},
                {"name": "tvshow.nfo", "path": f"{show_a}/tvshow.nfo", "size": 500, "id": "n1", "modified": "t1", "isDirectory": False},
            ],
            s7_dir: [
                {"name": "密室大逃脱 大神版 - S07E01.mp4", "path": f"{s7_dir}/密室大逃脱 大神版 - S07E01.mp4", "size": 5000, "id": "v1", "modified": "t1", "isDirectory": False},
            ],
        }
        if include_second_dir:
            fs_tree[show_b] = [{"name": "Season 7", "path": f"{show_b}/Season 7", "isDirectory": True}]

        deleted: list[str] = []

        async def _list_files(path: str, force_refresh: bool = False):
            return [dict(x) for x in fs_tree.get(path, [])]

        async def _get_file_info(path: str):
            parent = path.rsplit("/", 1)[0]
            for it in fs_tree.get(parent, []):
                if it["path"] == path:
                    return dict(it)
            return None

        async def _delete_file(path: str):
            deleted.append(path)
            fs_tree.pop(path, None)
            parent = path.rsplit("/", 1)[0]
            if parent in fs_tree:
                fs_tree[parent] = [x for x in fs_tree[parent] if x["path"] != path]
            return {"success": True}

        disk = AsyncMock()
        disk.list_files = AsyncMock(side_effect=_list_files)
        disk.get_file_info = AsyncMock(side_effect=_get_file_info)
        disk.delete_file = AsyncMock(side_effect=_delete_file)

        sub_1862 = {
            "id": 1862, "name": "密室大逃脱 大神版", "type": "电视剧", "season": 7, "tmdbid": 109096,
            "total_episode": 14, "completed_episode": 12, "lack_episode": 2, "state": "R",
        }
        mp = AsyncMock()
        mp.list_subscriptions = AsyncMock(return_value=[sub_1862])
        mp.search_resources = AsyncMock(return_value=[])
        mp.get_active_downloads = AsyncMock(return_value=[])
        mp.get_transfer_queue = AsyncMock(return_value=[])
        mp.delete_subscription = AsyncMock(return_value={})

        paths_json = json.dumps([
            {"side": "source", "category": "cat:电视剧/综艺", "norm_path": show_a, "tmdb_id": "109096"},
            {"side": "source", "category": "cat:电视剧/综艺", "norm_path": show_b, "tmdb_id": "109096"},
        ], ensure_ascii=False)

        fake_settings = type("Settings", (), {
            "source_root": "/nas",
            "archive_root": "/nas.finish",
            "library_root": "/nas.finish",
            "enable_multi_dir_governance": True,
        })()
        return s7_dir, show_a, paths_json, disk, mp, sub_1862, fake_settings, deleted

    async def test_01_orphan_directory_group_never_blocks_unsubscribe_cleanup(self) -> None:
        """回放 TMDB 109096 孤儿 DirectoryGroup（原 Task 已删）：单条预览与执行直接通过并清理源季与剧根。"""
        s7_dir, show_a, paths_json, disk, mp, _, fake_settings, deleted = self._build_mishi_fs_and_mocks(include_second_dir=False)

        with patch("app.services.subscription_service.get_settings", return_value=fake_settings):
            async with async_session() as db:
                # 插入归属已删除任务 deleted-task-01 的孤儿 pending_confirm 记录
                db.add(DirectoryGroup(
                    id="grp-orphan-109096",
                    task_id="deleted-task-01",
                    tmdb_id="109096",
                    category_key="cat:电视剧/综艺",
                    group_kind="multi_source_dirs",
                    title="同一作品有多个目录",
                    paths_signature="sig1",
                    paths_json=paths_json,
                    status="pending_confirm",
                ))
                await db.commit()
                await save_cd2_snapshot(
                    db,
                    {"version": 1, "tv_scanned_ok": True, "tv_by_key": {"109096:7": {"season": 7, "paths": [s7_dir]}}},
                )

                plan = await preview(db, mp, disk, 1862, True, f"cd2:{s7_dir}")
                self.assertEqual(plan["path"], s7_dir)
                out = await execute(db, mp, disk, plan["operation_id"])
                self.assertTrue(out["ok"], out)
                self.assertTrue(out["show_dir_deleted"])
                self.assertIn(show_a, deleted)

    async def test_02_active_task_resolved_on_cd2_allows_cleanup_while_real_conflict_blocks(self) -> None:
        """存活任务下：若网盘另一目录已合并消失（仅剩 1 个目录）自动放行；若网盘仍存 >=2 个冲突目录则严格 409 拦截。"""
        # 1) 存活任务，但网盘上第二目录已不存在（仅剩唯一目录）-> 放行批量删源
        s7_dir, show_a, paths_json, disk, _, sub_1862, fake_settings, deleted = self._build_mishi_fs_and_mocks(include_second_dir=False)
        with patch("app.services.subscription_service.get_settings", return_value=fake_settings):
            async with async_session() as db:
                db.add(Task(id="live-task-1", name="综艺", source_path="/nas/电视剧/综艺", status="completed"))
                db.add(DirectoryGroup(
                    id="grp-resolved-109096",
                    task_id="live-task-1",
                    tmdb_id="109096",
                    category_key="cat:电视剧/综艺",
                    group_kind="multi_source_dirs",
                    title="同一作品有多个目录",
                    paths_signature="sig2",
                    paths_json=paths_json,
                    status="pending_confirm",
                ))
                await db.commit()
                await save_cd2_snapshot(
                    db,
                    {"version": 1, "tv_scanned_ok": True, "tv_by_key": {"109096:7": {"season": 7, "paths": [s7_dir]}}},
                )
                c_res = await cleanup_subscription_source_season(db, disk, sub_1862)
                self.assertEqual(c_res["status"], "cleaned")
                self.assertTrue(c_res["show_dir_deleted"])
                self.assertIn(show_a, deleted)

        # 2) 存活任务，且网盘上两个同 TMDB 目录均真实存在 -> 严格 409 拦截，0 删除
        s7_dir2, _, paths_json2, disk2, mp2, sub2, fake_settings2, deleted2 = self._build_mishi_fs_and_mocks(include_second_dir=True)
        with patch("app.services.subscription_service.get_settings", return_value=fake_settings2):
            async with async_session() as db:
                db.add(DirectoryGroup(
                    id="grp-real-conflict-109096",
                    task_id="live-task-1",
                    tmdb_id="109096",
                    category_key="cat:电视剧/综艺",
                    group_kind="multi_source_dirs",
                    title="同一作品有多个目录",
                    paths_signature="sig3",
                    paths_json=paths_json2,
                    status="pending_confirm",
                ))
                await db.commit()
                await save_cd2_snapshot(
                    db,
                    {"version": 1, "tv_scanned_ok": True, "tv_by_key": {"109096:7": {"season": 7, "paths": [s7_dir2]}}},
                )
                with self.assertRaises(HTTPException) as ctx:
                    await preview(db, mp2, disk2, 1862, True, f"cd2:{s7_dir2}")
                self.assertEqual(ctx.exception.status_code, 409)
                self.assertIn("109096", str(ctx.exception.detail))

                batch_res = await cleanup_subscription_source_season(db, disk2, sub2)
                self.assertEqual(batch_res["status"], "skipped")
                self.assertEqual(deleted2, [])

    async def test_03_expired_resource_priority_and_recheck_buttons_contract(self) -> None:
        """验证 4h 过期条目在批量重查中自动排最前，且前端提供完整的「重新查询所选站点」交互入口。"""
        sub_fresh = {
            "id": 3001, "name": "新鲜缓存剧", "year": "2025", "type": "电视剧", "season": 1,
            "tmdbid": 50001, "total_episode": 10, "completed_episode": 5, "lack_episode": 5,
            "state": "P", "username": "豆瓣榜单", "date": "2025-01-01 00:00:00", "last_update": "2025-06-01 00:00:00",
        }
        sub_expired = {
            "id": 1862, "name": "密室大逃脱 大神版", "year": "2019", "type": "电视剧", "season": 7,
            "tmdbid": 109096, "total_episode": 14, "completed_episode": 12, "lack_episode": 2,
            "state": "R", "username": "豆瓣榜单", "date": "2025-01-01 00:00:00", "last_update": "2025-06-01 00:00:00",
        }
        fake_mp = AsyncMock()
        fake_mp.list_subscriptions = AsyncMock(return_value=[sub_fresh, sub_expired])
        fake_mp.close = AsyncMock()

        from datetime import datetime
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        with (
            patch("app.services.subscription_governance_service.MoviePilotClient", return_value=fake_mp),
            patch("app.services.subscription_governance_service._run_batch_audit_worker", new=AsyncMock()),
        ):
            async with async_session() as db:
                await save_cd2_snapshot(
                    db,
                    {
                        "version": 1,
                        "tv_scanned_ok": True,
                        "tv_by_key": {
                            "50001:1": {"season": 1, "source_count": 5, "total_count": 5, "merged_episodes": [1, 2, 3, 4, 5], "paths": ["/nas/a/Season 1"]},
                            "109096:7": {"season": 7, "source_count": 12, "total_count": 12, "merged_episodes": list(range(1, 13)), "paths": ["/nas/b/Season 7"]},
                        },
                    },
                )
                cache_dict: dict = {}
                _store_item_in_resource_cache(
                    cache_dict,
                    {"id": 3001, "media_type": "tv", "tmdb_id": 50001, "season": 1, "audit_status": "no_resource", "checked_at": now_str},
                )
                # 过期缓存（2020 年）-> _lookup_item_in_resource_cache 会判定为 unchecked（资源核验已过期）
                _store_item_in_resource_cache(
                    cache_dict,
                    {"id": 1862, "media_type": "tv", "tmdb_id": 109096, "season": 7, "audit_status": "no_resource", "checked_at": "2020-01-01 00:00:00"},
                )
                await save_resource_audit_cache(db, cache_dict)
                import app.services.subscription_governance_service as gov_svc
                await start_batch_resource_audit(db, async_session, media_type="tv", bucket="partial_stalled", limit=1)
                # limit=1 时，必须优先选中已过期的 1862 而非新鲜的 3001
                worker_args = gov_svc._run_batch_audit_worker.call_args[0]
                picked_subs = worker_args[3]
                self.assertEqual(len(picked_subs), 1)
                self.assertEqual(picked_subs[0]["id"], 1862)

        html = (ROOT_DIR / "frontend" / "index.html").read_text(encoding="utf-8")
        self.assertIn("openStalledRecheckModal", html)
        self.assertIn("重新查询所选站点", html)
        self.assertIn("🔄 重查站点", html)
        self.assertIn("s.media_type === 'movie'", html)


if __name__ == "__main__":
    unittest.main()
