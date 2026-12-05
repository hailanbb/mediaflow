"""MediaFlow v2.6.12 综艺 228 目录核查闭环全场景验收测试 (A01–A11).

零生产数据库触碰、零本地端口占用，使用内存虚拟 CD2 网盘树与临时隔离 SQLite 库逐项验证：
- A01: 单季 period_ready 保留全部版本归档后自动同步缺失公共资产并回收空壳，父目录强刷确认；
- A02: S01、S02 同批预览与执行（含同批提交与按季串行提交），合并收尾一次，不因互见而永久跳过；
- A03: 仅选 S01 或 S02 失败时保留仍含其他季的剧根，回执记录 root_retained_expected；
- A04: 预览后新增视频、字幕、子目录或活跃下载临时文件时阻断删根，转入可见外层待收尾；
- A05: 归档成功但外层删除失败或父目录强刷仍可见时，不隐藏为终态 archived，保留“季已归档，外层待收尾”；
- A06: 15 个归档外壳候选核验与清理后，顶层实盘目录数由 228 精确变为 213；
- A07: 《导演竞技场》（无同分类归档）与《背包客》S01（归档仅 S02）及《半熟恋人》Specials 严格保护不误清；
- A08: 《死亡游戏》同 ID 祖孙嵌套路径对齐、展示同名附件字节差异，由内到外逐层收尾，保护异 ID 子作品；
- A09: 同 ID 两个《开播！短剧季》目录归并预览保留互补集与独立内容版本；
- A10: 扫描超时/读取失败绝不标空，目录数与季数严格分列，支持新增/移除差异对账；
- A11: 删除旧任务作废历史预览令牌、保留独立清理审计账本，并支持从实盘重建外层待办。
"""

from __future__ import annotations

import json
import os
import posixpath
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

_TMP_DATA_DIR = tempfile.mkdtemp(prefix="mf_test_v2612_")
os.environ["MF_DATA_DIR"] = _TMP_DATA_DIR
os.environ["MF_SOURCE_ROOT"] = "/115/Library_incs/nas"
os.environ["MF_ARCHIVE_ROOT"] = "/115/Library_incs/nas.finish"

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.config import get_settings  # noqa: E402

get_settings.cache_clear()

from sqlalchemy import select  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine  # noqa: E402

from app.api.archive import (  # noqa: E402
    ArchivePreviewRequest,
    _ArchiveRequest,
    execute_archive,
    preview_archive,
)
from app.api.tasks import delete_task  # noqa: E402
from app.core.directory_governance import (  # noqa: E402
    build_physical_dir_entry,
    classify_tmdb_directory_group,
    resolve_category_key,
    resolve_effective_top_show_path,
)
from app.core.directory_merge import build_directory_merge_plan  # noqa: E402
from app.core.inspector import compute_archive_target, run_inspection  # noqa: E402
from app.core.season_classifier import consolidate_seasons_to_work_records  # noqa: E402
from app.database import Base  # noqa: E402
from app.models.directory_audit import DirectoryCleanupAudit, SourceDirectoryLedger  # noqa: E402
from app.models.directory_group import DirectoryGroup  # noqa: E402
from app.models.season import SeasonRecord  # noqa: E402
from app.models.task import Task  # noqa: E402
from app.services.directory_ledger_service import (  # noqa: E402
    build_top_level_ledger_from_inspection,
    inspect_orphan_directory_groups,
    query_directory_ledger_and_audits,
    sync_source_directory_ledger,
)
from app.services.gap_fill_tracker import refresh_task_summary  # noqa: E402
from app.services.show_root_cleanup_service import (  # noqa: E402
    build_show_root_cleanup_preview,
    execute_show_root_cleanup_plan,
)


class FakeCD2Tree:
    """内存级可读写虚拟 CloudDrive2 文件树，精确模拟目录移动、文件移动、删除、强刷可见性与故障注入."""

    def __init__(self) -> None:
        self.dirs: set[str] = {"/", "/115", "/115/Library_incs", "/115/Library_incs/nas", "/115/Library_incs/nas.finish"}
        self.files: dict[str, int] = {}
        self.ids: dict[str, str] = {}
        self.fail_list_paths: set[str] = set()
        self.fail_move_paths: set[str] = set()
        self.fail_delete_paths: set[str] = set()
        self.ghost_visible_after_delete: set[str] = set()
        self.delete_calls: list[str] = []
        self.force_refresh_calls: list[str] = []
        self._seq = 1000

    def _alloc_id(self, path: str) -> str:
        if path not in self.ids:
            self._seq += 1
            self.ids[path] = f"cd2_{self._seq}"
        return self.ids[path]

    def mkdirs(self, path: str, cd2_id: str = "") -> None:
        norm = posixpath.normpath(path)
        parts = [p for p in norm.strip("/").split("/") if p]
        cur = ""
        for p in parts:
            cur = f"{cur}/{p}"
            self.dirs.add(cur)
            self._alloc_id(cur)
        if cd2_id:
            self.ids[norm] = cd2_id

    async def mkdir(self, dir_path: str) -> dict:
        self.mkdirs(dir_path)
        return {"success": True}

    def add_file(self, path: str, size: int = 1024) -> None:
        norm = posixpath.normpath(path)
        self.mkdirs(posixpath.dirname(norm))
        self.files[norm] = size
        self._alloc_id(norm)

    async def list_files(self, path: str, force_refresh: bool = False) -> list[dict]:
        norm = posixpath.normpath(path)
        if force_refresh:
            self.force_refresh_calls.append(norm)
        if norm in self.fail_list_paths:
            raise TimeoutError(f"CD2 读取超时: {norm}")
        if norm not in self.dirs and norm not in self.ghost_visible_after_delete:
            raise FileNotFoundError(norm)

        out: list[dict] = []
        seen_names: set[str] = set()
        prefix = "/" if norm == "/" else f"{norm}/"

        for d in sorted(self.dirs | self.ghost_visible_after_delete):
            if d == norm or not d.startswith(prefix):
                continue
            rest = d[len(prefix):]
            if "/" not in rest and rest not in seen_names:
                seen_names.add(rest)
                out.append({
                    "name": rest,
                    "path": d,
                    "isDirectory": True,
                    "size": 0,
                    "id": self._alloc_id(d),
                })

        for fp, sz in sorted(self.files.items()):
            if not fp.startswith(prefix):
                continue
            rest = fp[len(prefix):]
            if "/" not in rest and rest not in seen_names:
                seen_names.add(rest)
                out.append({
                    "name": rest,
                    "path": fp,
                    "isDirectory": False,
                    "size": sz,
                    "id": self._alloc_id(fp),
                })
        return out

    async def move_file(self, src: str, dst_parent: str, skip_existing: bool = True) -> dict:
        norm_src = posixpath.normpath(src)
        norm_dst_parent = posixpath.normpath(dst_parent)
        if norm_src in self.fail_move_paths:
            return {"success": False, "errorMessage": f"模拟移动失败: {norm_src}"}
        self.mkdirs(norm_dst_parent)
        base = posixpath.basename(norm_src)
        dst_path = posixpath.normpath(f"{norm_dst_parent}/{base}")

        if norm_src in self.files:
            if dst_path in self.files and skip_existing:
                return {"success": True}
            self.files[dst_path] = self.files.pop(norm_src)
            self._alloc_id(dst_path)
            return {"success": True}

        if norm_src in self.dirs:
            sub_dirs = [d for d in sorted(self.dirs) if d == norm_src or d.startswith(norm_src + "/")]
            sub_files = [f for f in sorted(self.files) if f.startswith(norm_src + "/")]
            for d in sub_dirs:
                rel = d[len(norm_src):]
                self.mkdirs(f"{dst_path}{rel}")
            for f in sub_files:
                rel = f[len(norm_src):]
                tf = f"{dst_path}{rel}"
                if tf not in self.files or not skip_existing:
                    self.files[tf] = self.files[f]
                    self._alloc_id(tf)
                del self.files[f]
            for d in reversed(sub_dirs):
                self.dirs.discard(d)
            return {"success": True}

        return {"success": False, "errorMessage": f"源不存在: {norm_src}"}

    async def delete_file(self, path: str) -> dict:
        norm = posixpath.normpath(path)
        self.delete_calls.append(norm)
        if norm in self.fail_delete_paths:
            return {"success": False, "errorMessage": f"模拟删除失败: {norm}"}
        if norm in self.files:
            del self.files[norm]
            return {"success": True}
        if norm in self.dirs:
            # 严禁静默递归删非空目录：若仍有子项则报错，方便检验“由内到外”契约
            has_child_dir = any(d.startswith(norm + "/") for d in self.dirs)
            has_child_file = any(f.startswith(norm + "/") for f in self.files)
            if has_child_dir or has_child_file:
                return {"success": False, "errorMessage": f"非空目录禁止直接递归删除: {norm}"}
            self.dirs.discard(norm)
            return {"success": True}
        return {"success": True}

    async def close(self) -> None:
        return None


class TestV2612DirectoryLedgerAndRootCleanup(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)

    async def asyncTearDown(self) -> None:
        await self.engine.dispose()

    async def test_a01_period_ready_preserves_versions_and_cleans_show_root(self) -> None:
        """A01: 单季 period_ready 保留全部内容版本并自动同步公共资产、清理空壳、强刷父目录."""
        cd2 = FakeCD2Tree()
        src_show = "/115/Library_incs/nas/电视剧/综艺/单排喜剧大赛 (2024) [tmdbid=280426]"
        src_s1 = f"{src_show}/Season 1"
        arc_cat = "/115/Library_incs/nas.finish/电视剧/综艺"
        cd2.mkdirs(arc_cat)
        cd2.add_file(f"{src_show}/poster.jpg", 191277)
        cd2.add_file(f"{src_show}/tvshow.nfo", 2384)
        cd2.add_file(f"{src_s1}/单排喜剧大赛.S01E01.Up.mp4", 500_000)
        cd2.add_file(f"{src_s1}/单排喜剧大赛.S01E02.Down.mp4", 300_000)
        arc_s1 = f"{arc_cat}/单排喜剧大赛 (2024) [tmdbid=280426]/Season 1"

        async def _mock_meta_a01(show_name, needed_seasons, tmdb_id_num, *args, **kwargs):
            return 280426, {
                1: {
                    "total": 2,
                    "finished": True,
                    "parts": {1: [1, 2]},
                    "ordinals": {1: "第1期上", 2: "第1期下"},
                    "broadcast_evidence": {"status": "finished", "schedule_verified": True},
                }
            }

        async with self.Session() as db:
            t = Task(id="t_a01", name="综艺", source_path="/115/Library_incs/nas/电视剧/综艺", media_type="tv", status="completed")
            rec = SeasonRecord(
                id="r_a01",
                task_id="t_a01",
                show_name="单排喜剧大赛 (2024) [tmdbid=280426]",
                show_path=src_show,
                tmdb_id="280426",
                season_number=1,
                season_path=src_s1,
                archive_target_path=arc_s1,
                total_episodes=1,
                local_episode_count=2,
                recognized_episodes_json="[1]",
                missing_episodes_json="[]",
                duplicate_episodes_json="[]",
                status="period_ready",
                season_finished=True,
                evidence_json=json.dumps({"broadcast_evidence": {"status": "finished"}}),
            )
            db.add_all([t, rec])
            await db.commit()

            with (
                patch("app.api.archive.CloudDrive2Client", return_value=cd2),
                patch("app.core.inspector._resolve_show_metadata", side_effect=_mock_meta_a01),
            ):
                prev = await preview_archive(ArchivePreviewRequest(season_record_ids=["r_a01"], task_id="t_a01"), db)
                self.assertTrue(prev["ok"])
                self.assertTrue(prev["items"][0]["will_cleanup_show_root"])

                res = await execute_archive(_ArchiveRequest(season_record_ids=["r_a01"], plan_id=prev["plan_id"]), db)
                self.assertTrue(res.ok)
                r0 = res.results[0]
                self.assertEqual(r0["outcome"], "archived")
                self.assertEqual(r0["season_state"], "season_archived")
                self.assertEqual(r0["root_state"], "root_cleaned")

            arc_show = f"{arc_cat}/单排喜剧大赛 (2024) [tmdbid=280426]"
            self.assertIn(f"{arc_show}/Season 1/单排喜剧大赛.S01E01.Up.mp4", cd2.files)
            self.assertIn(f"{arc_show}/Season 1/单排喜剧大赛.S01E02.Down.mp4", cd2.files)
            self.assertIn(f"{arc_show}/poster.jpg", cd2.files)
            self.assertNotIn(src_show, cd2.dirs)
            self.assertIn("/115/Library_incs/nas/电视剧/综艺", cd2.force_refresh_calls)

    async def test_a02_a03_multi_season_batch_and_partial_selection(self) -> None:
        """A02 & A03: S01/S02 同批预览不互锁；仅执行 S01 时保留剧根(A03)，继续执行 S02 后合并收尾一次(A02)."""
        cd2 = FakeCD2Tree()
        src_show = "/115/Library_incs/nas/电视剧/综艺/势均力敌的我们 (2024) [tmdbid=254532]"
        arc_cat = "/115/Library_incs/nas.finish/电视剧/综艺"
        cd2.mkdirs(arc_cat)
        cd2.add_file(f"{src_show}/poster.jpg", 398644)
        cd2.add_file(f"{src_show}/Season 1/Show.S01E01.mp4", 100_000)
        cd2.add_file(f"{src_show}/Season 2/Show.S02E01.mp4", 100_000)

        async with self.Session() as db:
            t = Task(id="t_a02", name="综艺", source_path="/115/Library_incs/nas/电视剧/综艺", media_type="tv", status="completed")
            r1 = SeasonRecord(
                id="r_s1", task_id="t_a02", show_name="势均力敌的我们 (2024) [tmdbid=254532]",
                show_path=src_show, tmdb_id="254532", season_number=1, season_path=f"{src_show}/Season 1",
                total_episodes=1, local_episode_count=1, recognized_episodes_json="[1]", missing_episodes_json="[]",
                duplicate_episodes_json="[]", status="archive_ready", season_finished=True,
                evidence_json=json.dumps({"broadcast_evidence": {"status": "finished"}}),
            )
            r2 = SeasonRecord(
                id="r_s2", task_id="t_a02", show_name="势均力敌的我们 (2024) [tmdbid=254532]",
                show_path=src_show, tmdb_id="254532", season_number=2, season_path=f"{src_show}/Season 2",
                total_episodes=1, local_episode_count=1, recognized_episodes_json="[1]", missing_episodes_json="[]",
                duplicate_episodes_json="[]", status="archive_ready", season_finished=True,
                evidence_json=json.dumps({"broadcast_evidence": {"status": "finished"}}),
            )
            db.add_all([t, r1, r2])
            await db.commit()

            with patch("app.api.archive.CloudDrive2Client", return_value=cd2):
                prev = await preview_archive(ArchivePreviewRequest(season_record_ids=["r_s1", "r_s2"], task_id="t_a02"), db)
                self.assertTrue(prev["ok"])
                self.assertEqual(len(prev["show_root_plans"]), 1)
                self.assertTrue(prev["show_root_plans"][0]["will_cleanup_show_root"])
                self.assertTrue(all(it["will_cleanup_show_root"] for it in prev["items"]))

                # A03: 仅先执行 S01，S02 仍在源端 -> 剧根安全保留，root_state 为 root_retained_expected
                res_s1 = await execute_archive(_ArchiveRequest(season_record_ids=["r_s1"], plan_id=prev["plan_id"]), db)
                self.assertTrue(res_s1.ok)
                self.assertEqual(res_s1.results[0]["root_state"], "root_retained_expected")
                self.assertIn(src_show, cd2.dirs)
                self.assertIn(f"{src_show}/poster.jpg", cd2.files)

                # A02: 接着执行同计划下的 S02 -> 全部批次季均已到位，自动同步公共资产并清理空剧根一次
                res_s2 = await execute_archive(_ArchiveRequest(season_record_ids=["r_s2"], plan_id=prev["plan_id"]), db)
                self.assertTrue(res_s2.ok)
                self.assertEqual(res_s2.results[0]["root_state"], "root_cleaned")
                self.assertNotIn(src_show, cd2.dirs)

    async def test_a04_a05_post_preview_drift_and_ghost_parent_keep_visible_todo(self) -> None:
        """A04 & A05: 预览后新写入下载临时文件/字幕或父目录仍可见时，阻断删根且不隐藏在 archived 终态."""
        cd2 = FakeCD2Tree()
        src_show1 = "/115/Library_incs/nas/电视剧/综艺/喜人奇妙夜 (2024) [tmdbid=250001]"
        src_show2 = "/115/Library_incs/nas/电视剧/综艺/脱口秀和Ta的朋友们 (2024) [tmdbid=250002]"
        arc_cat = "/115/Library_incs/nas.finish/电视剧/综艺"
        cd2.mkdirs(arc_cat)
        cd2.add_file(f"{src_show1}/poster.jpg", 1000)
        cd2.add_file(f"{src_show1}/Season 1/S01E01.mp4", 50_000)
        cd2.add_file(f"{src_show2}/poster.jpg", 1000)
        cd2.add_file(f"{src_show2}/Season 1/S01E01.mp4", 50_000)
        cd2.ghost_visible_after_delete.add(src_show2)

        async with self.Session() as db:
            t = Task(id="t_a04", name="综艺", source_path="/115/Library_incs/nas/电视剧/综艺", media_type="tv", status="completed")
            r1 = SeasonRecord(
                id="r_drift", task_id="t_a04", show_name="喜人奇妙夜 (2024) [tmdbid=250001]",
                show_path=src_show1, tmdb_id="250001", season_number=1, season_path=f"{src_show1}/Season 1",
                total_episodes=1, local_episode_count=1, recognized_episodes_json="[1]", missing_episodes_json="[]",
                duplicate_episodes_json="[]", status="archive_ready", season_finished=True,
                evidence_json=json.dumps({"broadcast_evidence": {"status": "finished"}}),
            )
            r2 = SeasonRecord(
                id="r_ghost", task_id="t_a04", show_name="脱口秀和Ta的朋友们 (2024) [tmdbid=250002]",
                show_path=src_show2, tmdb_id="250002", season_number=1, season_path=f"{src_show2}/Season 1",
                total_episodes=1, local_episode_count=1, recognized_episodes_json="[1]", missing_episodes_json="[]",
                duplicate_episodes_json="[]", status="archive_ready", season_finished=True,
                evidence_json=json.dumps({"broadcast_evidence": {"status": "finished"}}),
            )
            db.add_all([t, r1, r2])
            await db.commit()

            with patch("app.api.archive.CloudDrive2Client", return_value=cd2):
                prev = await preview_archive(ArchivePreviewRequest(season_record_ids=["r_drift", "r_ghost"], task_id="t_a04"), db)
                # A04: 预览后在剧根新写入活跃下载临时文件 .!qB
                cd2.add_file(f"{src_show1}/new_ep.mp4.!qB", 2048)

                res = await execute_archive(_ArchiveRequest(season_record_ids=["r_drift", "r_ghost"], plan_id=prev["plan_id"]), db)
                by_id = {x["season_record_id"]: x for x in res.results}
                self.assertEqual(by_id["r_drift"]["outcome"], "archived_pending_cleanup")
                self.assertEqual(by_id["r_drift"]["root_state"], "root_cleanup_pending")
                self.assertIn(f"{src_show1}/new_ep.mp4.!qB", cd2.files)

                # A05: 父目录强读仍可见时不报全部完成，状态转为 already_archived 并留在五模块待复核清理可见
                self.assertEqual(by_id["r_ghost"]["outcome"], "archived_pending_cleanup")
                self.assertEqual(by_id["r_ghost"]["root_state"], "root_cleanup_pending")

            rec1 = await db.get(SeasonRecord, "r_drift")
            rec2 = await db.get(SeasonRecord, "r_ghost")
            self.assertEqual(rec1.status, "already_archived")
            self.assertEqual(rec2.status, "already_archived")
            self.assertIn("季已归档，外层待收尾", rec2.status_detail)
            work_recs, counts = consolidate_seasons_to_work_records([rec1, rec2])
            self.assertEqual(counts["review"], 2)

    async def test_a06_a07_fifteen_shells_228_to_213_and_boundary_protection(self) -> None:
        """A06 & A07: 模拟 228 个顶层目录，15 个候选清理后变为 213；《导演竞技场》《背包客》S01 与《半熟恋人》Specials 受保护."""
        cd2 = FakeCD2Tree()
        src_cat = "/115/Library_incs/nas/电视剧/综艺"
        arc_cat = "/115/Library_incs/nas.finish/电视剧/综艺"
        cd2.mkdirs(src_cat)
        cd2.mkdirs(arc_cat)

        # 210 个有视频目录（含 1 个《半熟恋人》Specials 加更 vs 归档 Season 0 先导）
        for i in range(1, 210):
            sp = f"{src_cat}/节目_{i:03d} (2025) [tmdbid={10000 + i}]"
            cd2.add_file(f"{sp}/Season 1/S01E01.mp4", 80_000)
        banshu_src = f"{src_cat}/半熟恋人 (2021) [tmdbid=154000]"
        cd2.add_file(f"{banshu_src}/Specials/半熟恋人.VIP加更.S00E01.mp4", 60_000)
        banshu_arc = f"{arc_cat}/半熟恋人 (2021) [tmdbid=154000]"
        cd2.add_file(f"{banshu_arc}/Season 0/半熟恋人.S04E00.先导片.mp4", 50_000)

        # 15 个归档已有视频的纯刮削外壳候选
        candidate_shells = []
        for idx in range(1, 16):
            tid = 290000 + idx
            sh = f"{src_cat}/外壳候选_{idx:02d} (2025) [tmdbid={tid}]"
            arc_sh = f"{arc_cat}/外壳候选_{idx:02d} (2025) [tmdbid={tid}]"
            cd2.add_file(f"{sh}/poster.jpg", 1200)
            cd2.add_file(f"{sh}/tvshow.nfo", 500)
            cd2.add_file(f"{arc_sh}/Season 1/S01E01.mp4", 90_000)
            candidate_shells.append(sh)

        # B: 《导演竞技场》纯刮削但同分类归档无匹配
        director_shell = f"{src_cat}/导演竞技场 (2026) [tmdbid=319608]"
        cd2.add_file(f"{director_shell}/poster.jpg", 248607)
        cd2.add_file(f"{director_shell}/tvshow.nfo", 3077)

        # C: 《死亡游戏》同 ID 嵌套（先留在盘上以验证 15 候选清理后 228 -> 213）
        death_outer = f"{src_cat}/死亡游戏 (2026) [tmdbid=312586]"
        death_inner = f"{death_outer}/데스게임 (2026) [tmdbid=312586]"
        cd2.add_file(f"{death_outer}/tvshow.nfo", 3821)
        cd2.add_file(f"{death_inner}/tvshow.nfo", 2464)
        cd2.add_file(f"{death_inner}/Season 2/season.nfo", 848)
        cd2.add_file(f"{arc_cat}/死亡游戏 (2026) [tmdbid=312586]/Season 2/S02E01.mp4", 90_000)

        # D: 《背包客》源 S01 仅附件，归档仅 S02
        backpacker_src = f"{src_cat}/背包客 (2022) [tmdbid=202857]"
        cd2.add_file(f"{backpacker_src}/Season 1/season.nfo", 600)
        cd2.add_file(f"{arc_cat}/背包客 (2022) [tmdbid=202857]/Season 2/S02E01.mp4", 90_000)

        top_before = await cd2.list_files(src_cat, force_refresh=True)
        self.assertEqual(len(top_before), 228)

        async with self.Session() as db:
            # 验证 A07：把 15 个候选 + 《导演竞技场》 + 《背包客》一并送入预览，后两者必须被精确阻断
            prev = await build_show_root_cleanup_preview(
                db,
                show_paths=candidate_shells + [director_shell, backpacker_src],
                cd2_client=cd2,
            )
            self.assertEqual(prev["executable_count"], 15)
            self.assertEqual(prev["blocked_count"], 2)
            self.assertIn(director_shell, prev["blocked_paths"])
            self.assertIn(backpacker_src, prev["blocked_paths"])

            exec_res = await execute_show_root_cleanup_plan(
                db,
                plan_id=prev["plan_id"],
                cd2_client=cd2,
            )
            self.assertTrue(exec_res["ok"])
            self.assertEqual(exec_res["cleaned_count"], 15)

        top_after = await cd2.list_files(src_cat, force_refresh=True)
        self.assertEqual(len(top_after), 213)
        self.assertIn(director_shell, cd2.dirs)
        self.assertIn(backpacker_src, cd2.dirs)

        # 验证《半熟恋人》Specials 不会被归档 Season 0 两个先导误判为 already_archived
        async def _mock_meta(show_name, needed_seasons, tmdb_id_num, *args, **kwargs):
            return tmdb_id_num, {0: {"total": 1, "finished": True, "broadcast_evidence": {"status": "finished", "schedule_verified": True}}}

        with patch("app.core.inspector._resolve_show_metadata", side_effect=_mock_meta):
            insp_banshu = await run_inspection(
                "t_banshu", banshu_src, cd2_client=cd2, tmdb_client=AsyncMock(),
                archive_root="/115/Library_incs/nas.finish", global_source_root="/115/Library_incs/nas",
            )
        self.assertEqual(len(insp_banshu.seasons), 1)
        self.assertNotEqual(insp_banshu.seasons[0].status, "already_archived")

    async def test_a08_death_game_nested_same_id_aligns_and_cleans_inner_to_outer(self) -> None:
        """A08: 《死亡游戏》同 ID 嵌套对齐顶层路径与分类键、展示附件字节差异、由内到外逐层清理且保护异 ID 子目录."""
        src_root = "/115/Library_incs/nas"
        arc_root = "/115/Library_incs/nas.finish"
        src_cat = f"{src_root}/电视剧/综艺"
        arc_cat = f"{arc_root}/电视剧/综艺"
        outer_p = f"{src_cat}/死亡游戏 (2026) [tmdbid=312586]"
        inner_p = f"{outer_p}/데스게임 (2026) [tmdbid=312586]"
        season_p = f"{inner_p}/Season 2"

        self.assertEqual(resolve_effective_top_show_path(inner_p, src_root, arc_root), outer_p)
        self.assertEqual(resolve_category_key(inner_p, src_root, arc_root), "cat:电视剧/综艺")
        self.assertEqual(
            compute_archive_target(inner_p, season_p, arc_root, src_root),
            f"{arc_cat}/死亡游戏 (2026) [tmdbid=312586]/Season 2",
        )

        cd2 = FakeCD2Tree()
        cd2.add_file(f"{outer_p}/clearlogo.png", 10883)
        cd2.add_file(f"{outer_p}/tvshow.nfo", 3821)
        cd2.add_file(f"{inner_p}/poster.jpg", 215557)
        cd2.add_file(f"{inner_p}/tvshow.nfo", 2464)
        cd2.add_file(f"{season_p}/season.nfo", 848)
        cd2.add_file(f"{arc_cat}/死亡游戏 (2026) [tmdbid=312586]/Season 2/S02E01.mp4", 90_000)

        async def _mock_meta(show_name, needed_seasons, tmdb_id_num, *args, **kwargs):
            return 312586, {2: {"total": 9, "finished": True, "broadcast_evidence": {"status": "finished", "schedule_verified": True}}}

        with patch("app.core.inspector._resolve_show_metadata", side_effect=_mock_meta):
            insp = await run_inspection(
                "t_death", src_cat, cd2_client=cd2, tmdb_client=AsyncMock(),
                archive_root=arc_root, global_source_root=src_root,
            )
        self.assertEqual(len(insp.seasons), 1)
        diag = insp.seasons[0]
        self.assertEqual(diag.show_path, outer_p)
        self.assertEqual(diag.status, "already_archived")
        self.assertTrue(diag.evidence["nested_hierarchy"]["is_nested_same_id"])
        self.assertEqual(diag.evidence["nested_hierarchy"]["inner_show_path"], inner_p)

        async with self.Session() as db:
            # 先验证若外层含有不同 ID 子作品时必须阻断保护
            other_sub = f"{outer_p}/其他独立作品 (2026) [tmdbid=999999]"
            cd2.add_file(f"{other_sub}/poster.jpg", 500)
            prev_blocked = await build_show_root_cleanup_preview(db, show_paths=[outer_p], cd2_client=cd2)
            self.assertEqual(prev_blocked["blocked_count"], 1)
            del cd2.files[f"{other_sub}/poster.jpg"]
            cd2.dirs.discard(other_sub)

            prev_ok = await build_show_root_cleanup_preview(db, show_paths=[outer_p], cd2_client=cd2)
            self.assertTrue(prev_ok["ok"])
            it0 = prev_ok["items"][0]
            self.assertTrue(it0["is_nested_same_id"])
            self.assertTrue(any(d["name"] == "tvshow.nfo" and d["primary_size"] == 3821 and d["secondary_size"] == 2464 for d in it0["attachment_diffs"]))

            exec_ok = await execute_show_root_cleanup_plan(db, plan_id=prev_ok["plan_id"], cd2_client=cd2)
            self.assertTrue(exec_ok["ok"])

        # 验证严格由内到外顺序：Season 2 -> inner -> outer，且缺失资产已迁至归档剧根
        del_dirs = [p for p in cd2.delete_calls if p in (season_p, inner_p, outer_p)]
        self.assertEqual(del_dirs, [season_p, inner_p, outer_p])
        self.assertIn(f"{arc_cat}/死亡游戏 (2026) [tmdbid=312586]/clearlogo.png", cd2.files)
        self.assertIn(f"{arc_cat}/死亡游戏 (2026) [tmdbid=312586]/poster.jpg", cd2.files)
        self.assertEqual(cd2.files[f"{arc_cat}/死亡游戏 (2026) [tmdbid=312586]/tvshow.nfo"], 3821)

    async def test_a09_same_id_two_short_drama_dirs_merge_preserves_complementary_and_versions(self) -> None:
        """A09: 同 ID 两个《开播！短剧季》生成归并预览，完整保留互补集与独立内容版本."""
        cd2 = FakeCD2Tree()
        src_cat = "/115/Library_incs/nas/电视剧/综艺"
        dir_a = f"{src_cat}/开播！短剧季 (2024) [tmdbid=258532]"
        dir_b = f"{src_cat}/开播吧！短剧季 (2024) [tmdbid=258532]"
        cd2.add_file(f"{dir_a}/Season 1/开播！短剧季 - S01E01 - 第1期.mp4", 200_000)
        cd2.add_file(f"{dir_a}/Season 1/开播！短剧季 - S01E02 - 第2期.mp4", 200_000)
        cd2.add_file(f"{dir_b}/Season 1/开播吧！短剧季 - S01E02 - 第2期加更版.mp4", 150_000)
        cd2.add_file(f"{dir_b}/Season 1/开播吧！短剧季 - S01E03 - 第3期.mp4", 210_000)

        entries = [
            build_physical_dir_entry(side="source", category="cat:电视剧/综艺", show_path=dir_a, tmdb_id="258532", seasons=[1], episodes_by_season={"1": [1, 2]}),
            build_physical_dir_entry(side="source", category="cat:电视剧/综艺", show_path=dir_b, tmdb_id="258532", seasons=[1], episodes_by_season={"1": [2, 3]}),
        ]
        grp_info = classify_tmdb_directory_group(
            entries,
            tmdb_meta={"name": "开播！短剧季", "first_air_date": "2024-10-13"},
            source_root="/115/Library_incs/nas",
            archive_root="/115/Library_incs/nas.finish",
        )
        self.assertIsNotNone(grp_info)

        async with self.Session() as db:
            t = Task(id="t_a09", name="综艺", source_path=src_cat, media_type="tv", status="completed")
            dg = DirectoryGroup(
                id="dg_258532",
                task_id="t_a09",
                category_key="cat:电视剧/综艺",
                tmdb_id="258532",
                group_kind=grp_info["group_kind"],
                title="开播！短剧季",
                paths_json=json.dumps(entries, ensure_ascii=False),
                paths_signature=grp_info["paths_signature"],
                status="pending_confirm",
                evidence_json=json.dumps({"canonical_tmdb_title": "开播！短剧季", "canonical_tmdb_year": "2024"}, ensure_ascii=False),
            )
            db.add_all([t, dg])
            await db.commit()

            m_plan = await build_directory_merge_plan(
                db, "t_a09", "dg_258532",
                all_seasons=True, auto_canonical_target=True, smart_collision=True,
                cd2_client=cd2,
            )
            self.assertTrue(m_plan["can_execute"])
            self.assertEqual(m_plan["source_target_show_path"], dir_a)
            moved_srcs = {x["source_path"] for x in m_plan["files_to_move"]}
            self.assertIn(f"{dir_b}/Season 1/开播吧！短剧季 - S01E02 - 第2期加更版.mp4", moved_srcs)
            self.assertIn(f"{dir_b}/Season 1/开播吧！短剧季 - S01E03 - 第3期.mp4", moved_srcs)

    async def test_a10_a11_ledger_diffs_read_failure_and_task_deletion_continuity(self) -> None:
        """A10 & A11: 读失败绝不标空、目录数与季数分离、删除旧任务作废预览令牌但保留审计并可从实盘重建."""
        cd2 = FakeCD2Tree()
        src_cat = "/115/Library_incs/nas/电视剧/综艺"
        arc_cat = "/115/Library_incs/nas.finish/电视剧/综艺"
        dir_ok = f"{src_cat}/正常节目 (2025) [tmdbid=300001]"
        dir_fail = f"{src_cat}/超时目录 (2025) [tmdbid=300002]"
        dir_shell = f"{src_cat}/待收尾外壳 (2025) [tmdbid=300003]"
        cd2.add_file(f"{dir_ok}/Season 1/S01E01.mp4", 100_000)
        cd2.add_file(f"{dir_ok}/Season 2/S02E01.mp4", 100_000)
        cd2.mkdirs(dir_fail, cd2_id="cd2_fail_node")
        cd2.fail_list_paths.add(dir_fail)
        cd2.add_file(f"{dir_shell}/poster.jpg", 900)
        cd2.add_file(f"{arc_cat}/待收尾外壳 (2025) [tmdbid=300003]/Season 1/S01E01.mp4", 95_000)

        async def _mock_meta(show_name, needed_seasons, tmdb_id_num, *args, **kwargs):
            return tmdb_id_num, {sn: {"total": 1, "finished": True, "broadcast_evidence": {"status": "finished", "schedule_verified": True}} for sn in needed_seasons}

        with patch("app.core.inspector._resolve_show_metadata", side_effect=_mock_meta):
            insp = await run_inspection(
                "t_a10", src_cat, cd2_client=cd2, tmdb_client=AsyncMock(),
                archive_root="/115/Library_incs/nas.finish", global_source_root="/115/Library_incs/nas",
            )

        async with self.Session() as db:
            t = Task(id="t_a10", name="综艺", source_path=src_cat, media_type="tv", status="partial")
            # 模拟一条存量孤儿 DirectoryGroup 以验证只读核查不误删
            orphan_dg = DirectoryGroup(
                id="orphan_dg_1", task_id="deleted_old_task", category_key="cat:电视剧/综艺",
                tmdb_id="888888", group_kind="same_id_multi_source", title="旧组",
                paths_json="[]", paths_signature="sig", status="pending_confirm",
            )
            db.add_all([t, orphan_dg])
            await db.flush()

            diffs1 = await sync_source_directory_ledger(
                db, scope_root=src_cat,
                ledger_payload={"root_read_failed": False, "items": insp.top_level_ledger},
                origin_task_id="t_a10",
            )
            self.assertEqual(len(diffs1["added_dirs"]), 3)

            view1 = await query_directory_ledger_and_audits(db, scope_root=src_cat)
            by_path = {it["path"]: it for it in view1["items"]}
            # A10: 超时目录必须标为 read_failed，绝不标为 empty_dir；顶层目录数(3) 与作品季数(3季: 正常节目S1+S2 + 外壳S1) 分离
            self.assertEqual(by_path[dir_fail]["ledger_status"], "read_failed")
            self.assertEqual(view1["counts"]["top_level_dir_count"], 3)
            self.assertEqual(view1["counts"]["read_failed_count"], 1)
            self.assertEqual(view1["counts"]["physical_season_dir_count"], 2)

            # 生成基于 t_a10 的剧根收尾预览令牌，并写入一条外层待收尾审计记录
            prev_old = await build_show_root_cleanup_preview(db, task_id="t_a10", show_paths=[dir_shell], cd2_client=cd2)
            old_plan_id = prev_old["plan_id"]
            self.assertTrue(bool(old_plan_id))

            db.add(DirectoryCleanupAudit(
                id="aud_1", source_show_path=dir_shell, source_scope_root=src_cat,
                show_name="待收尾外壳", tmdb_id="300003", action="archive_season",
                season_state="season_archived", root_state="root_cleanup_pending",
                archive_target_path=f"{arc_cat}/待收尾外壳 (2025) [tmdbid=300003]",
                origin_task_id="t_a10",
            ))
            await db.commit()

            # A11: 删除任务 t_a10 -> 旧预览令牌立即失效不可执行，但独立账本与审计回执完整保留
            del_resp = await delete_task("t_a10", db)
            self.assertTrue(del_resp.ok)

            stale_exec = await execute_show_root_cleanup_plan(db, plan_id=old_plan_id, cd2_client=cd2)
            self.assertFalse(stale_exec["ok"])
            self.assertIn(dir_shell, cd2.dirs)

            after_del_view = await query_directory_ledger_and_audits(db, scope_root=src_cat)
            self.assertEqual(after_del_view["counts"]["top_level_dir_count"], 3)
            self.assertEqual(after_del_view["pending_root_audit_count"], 1)

            # 验证只读孤儿目录组核查准确识别且不改写数据库
            hygiene = await inspect_orphan_directory_groups(db)
            self.assertEqual(hygiene["orphan_directory_group_count"], 1)
            self.assertTrue(hygiene["read_only_verified"])

            # 重新盘点并生成新预览后可正常执行收尾
            fresh_prev = await build_show_root_cleanup_preview(db, show_paths=[dir_shell], cd2_client=cd2)
            self.assertNotEqual(fresh_prev["plan_id"], old_plan_id)
            fresh_exec = await execute_show_root_cleanup_plan(db, plan_id=fresh_prev["plan_id"], cd2_client=cd2)
            self.assertTrue(fresh_exec["ok"])
            self.assertNotIn(dir_shell, cd2.dirs)


if __name__ == "__main__":
    unittest.main()
