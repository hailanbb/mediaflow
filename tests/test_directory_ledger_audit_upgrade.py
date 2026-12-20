"""实盘目录与清理审计实用化升级回归测试 (全局聚合、透视内容、空壳安全清理、历史回执清理)."""

from __future__ import annotations

import os
import posixpath
import sys
import tempfile
import unittest
from pathlib import Path

_TMP_DATA_DIR = tempfile.mkdtemp(prefix="mf_test_ledger_audit_")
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

from app.database import Base  # noqa: E402
from app.models.directory_audit import (  # noqa: E402
    DirectoryCleanupAudit,
    SourceDirectoryLedger,
    record_directory_cleanup_audit,
)
from app.services.directory_ledger_service import (  # noqa: E402
    build_empty_shell_cleanup_preview,
    clear_completed_cleanup_audits,
    execute_empty_shell_cleanup_plan,
    inspect_directory_contents,
    query_directory_ledger_and_audits,
    refresh_all_known_directory_ledgers,
)


class FakeCD2Tree:
    """内存虚拟 CD2 网盘树，严禁非空目录直接删除，验证由内到外安全清理。"""

    def __init__(self) -> None:
        self.dirs: set[str] = {
            "/",
            "/115",
            "/115/Library_incs",
            "/115/Library_incs/nas",
            "/115/Library_incs/nas.finish",
        }
        self.files: dict[str, int] = {}
        self.list_calls: list[str] = []
        self.delete_calls: list[str] = []

    def mkdirs(self, path: str) -> None:
        norm = posixpath.normpath(path)
        cur = ""
        for p in [x for x in norm.strip("/").split("/") if x]:
            cur = f"{cur}/{p}"
            self.dirs.add(cur)

    def add_file(self, path: str, size: int = 1024) -> None:
        norm = posixpath.normpath(path)
        self.mkdirs(posixpath.dirname(norm))
        self.files[norm] = size

    async def list_files(self, path: str, force_refresh: bool = False) -> list[dict]:
        norm = posixpath.normpath(path)
        self.list_calls.append(norm)
        if norm not in self.dirs:
            raise FileNotFoundError(norm)
        out: list[dict] = []
        prefix = "/" if norm == "/" else f"{norm}/"
        seen: set[str] = set()
        for d in sorted(self.dirs):
            if d == norm or not d.startswith(prefix):
                continue
            rest = d[len(prefix) :]
            if "/" not in rest and rest not in seen:
                seen.add(rest)
                out.append({"name": rest, "path": d, "isDirectory": True, "size": 0, "id": f"d:{d}"})
        for fp, sz in sorted(self.files.items()):
            if not fp.startswith(prefix):
                continue
            rest = fp[len(prefix) :]
            if "/" not in rest and rest not in seen:
                seen.add(rest)
                out.append({"name": rest, "path": fp, "isDirectory": False, "size": sz, "id": f"f:{fp}"})
        return out

    async def delete_file(self, path: str) -> dict:
        norm = posixpath.normpath(path)
        self.delete_calls.append(norm)
        if norm in self.files:
            del self.files[norm]
            return {"success": True}
        if norm in self.dirs:
            has_child = any(d.startswith(norm + "/") for d in self.dirs) or any(
                f.startswith(norm + "/") for f in self.files
            )
            if has_child:
                return {"success": False, "errorMessage": f"非空目录禁止删除: {norm}"}
            self.dirs.discard(norm)
            return {"success": True}
        return {"success": True}

    async def close(self) -> None:
        return None


class TestDirectoryLedgerAuditUpgrade(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)

    async def asyncTearDown(self) -> None:
        await self.engine.dispose()

    async def test_prefix_aggregation_and_available_scopes(self) -> None:
        async with self.Session() as db:
            db.add_all(
                [
                    SourceDirectoryLedger(
                        id="l1",
                        scope_root="/115/Library_incs/nas/动漫/日韩动漫",
                        dir_path="/115/Library_incs/nas/动漫/日韩动漫/正常番 (2025) [tmdbid=1]",
                        dir_name="正常番 (2025) [tmdbid=1]",
                        ledger_status="managed",
                        physical_season_count=1,
                        video_file_count=12,
                        total_file_count=30,
                    ),
                    SourceDirectoryLedger(
                        id="l2",
                        scope_root="/115/Library_incs/nas/动漫/日韩动漫",
                        dir_path="/115/Library_incs/nas/动漫/日韩动漫/笨拙至极的前辈 (2025) [tmdbid=284433]",
                        dir_name="笨拙至极的前辈 (2025) [tmdbid=284433]",
                        ledger_status="season_attachment_only",
                        physical_season_count=1,
                        video_file_count=0,
                        total_file_count=20,
                    ),
                    SourceDirectoryLedger(
                        id="l3",
                        scope_root="/115/Library_incs/nas/电视剧/纪录片",
                        dir_path="/115/Library_incs/nas/电视剧/纪录片/马修派瑞 (2026) [tmdbid=333533]",
                        dir_name="马修派瑞 (2026) [tmdbid=333533]",
                        ledger_status="empty_dir",
                        physical_season_count=0,
                        video_file_count=0,
                        total_file_count=0,
                    ),
                ]
            )
            await db.commit()

            # 1. 传总根 /115/Library_incs/nas 必须聚合命中其下所有子分类（修复原严格相等查出 0 条的问题）
            root_view = await query_directory_ledger_and_audits(
                db, scope_root="/115/Library_incs/nas"
            )
            self.assertEqual(root_view["counts"]["top_level_dir_count"], 3)
            self.assertEqual(root_view["actionable_count"], 2)
            self.assertEqual(len(root_view["available_scopes"]), 2)
            self.assertTrue(all(it.get("scope_root") for it in root_view["items"]))

            # 2. 传空字符串同样聚合全部
            global_view = await query_directory_ledger_and_audits(db, scope_root="")
            self.assertEqual(global_view["counts"]["top_level_dir_count"], 3)

            # 3. 传具体子分类仅返回该子分类，同时仍保留 available_scopes 供快捷切换
            sub_view = await query_directory_ledger_and_audits(
                db, scope_root="/115/Library_incs/nas/电视剧/纪录片"
            )
            self.assertEqual(sub_view["counts"]["top_level_dir_count"], 1)
            self.assertEqual(sub_view["actionable_count"], 1)
            self.assertEqual(len(sub_view["available_scopes"]), 2)

    async def test_refresh_all_known_ledgers_avoids_scanning_root(self) -> None:
        cd2 = FakeCD2Tree()
        cd2.add_file("/115/Library_incs/nas/动漫/日韩动漫/新番 (2026) [tmdbid=10]/Season 1/E01.mkv", 50000)
        cd2.mkdirs("/115/Library_incs/nas/电视剧/纪录片/空壳剧 (2026) [tmdbid=20]/Season 1")

        async with self.Session() as db:
            db.add_all(
                [
                    SourceDirectoryLedger(
                        id="s1",
                        scope_root="/115/Library_incs/nas/动漫/日韩动漫",
                        dir_path="/115/Library_incs/nas/动漫/日韩动漫/旧番",
                        dir_name="旧番",
                        ledger_status="managed",
                    ),
                    SourceDirectoryLedger(
                        id="s2",
                        scope_root="/115/Library_incs/nas/电视剧/纪录片",
                        dir_path="/115/Library_incs/nas/电视剧/纪录片/旧纪录片",
                        dir_name="旧纪录片",
                        ledger_status="managed",
                    ),
                ]
            )
            await db.commit()

            res = await refresh_all_known_directory_ledgers(db, cd2_client=cd2)
            self.assertEqual(len(res["refreshed_scopes"]), 2)
            self.assertNotIn("/115/Library_incs/nas", cd2.list_calls)
            self.assertEqual(res["counts"]["top_level_dir_count"], 2)
            self.assertEqual(res["counts"]["season_attachment_only_count"], 1)

    async def test_inspect_and_empty_shell_cleanup_with_hard_guards(self) -> None:
        cd2 = FakeCD2Tree()
        # 1) 纯刮削残壳（含 Season 1 的 nfo 与 poster，无视频无字幕）
        shell_show = "/115/Library_incs/nas/动漫/日韩动漫/笨拙至极的前辈 (2025) [tmdbid=284433]"
        cd2.add_file(f"{shell_show}/tvshow.nfo", 512)
        cd2.add_file(f"{shell_show}/poster.jpg", 2048)
        cd2.add_file(f"{shell_show}/Season 1/S01E01.nfo", 300)
        # 2) 纯空目录（含空 Season 1）
        empty_show = "/115/Library_incs/nas/电视剧/纪录片/马修派瑞 (2026) [tmdbid=333533]"
        cd2.mkdirs(f"{empty_show}/Season 1")
        # 3) 含视频目录（必须硬阻断）
        video_show = "/115/Library_incs/nas/动漫/日韩动漫/有正片 (2026) [tmdbid=99]"
        cd2.add_file(f"{video_show}/Season 1/E01.mkv", 102400)
        # 4) 含外挂字幕目录（必须硬阻断）
        sub_show = "/115/Library_incs/nas/动漫/日韩动漫/有字幕 (2026) [tmdbid=100]"
        cd2.add_file(f"{sub_show}/Season 1/E01.ass", 1024)
        # 5) 含活跃下载临时文件（必须硬阻断）
        dl_show = "/115/Library_incs/nas/动漫/日韩动漫/下载中 (2026) [tmdbid=101]"
        cd2.add_file(f"{dl_show}/Season 1/E01.mkv.!qb", 4096)

        # 透视目录内容验证
        insp = await inspect_directory_contents(dir_path=shell_show, cd2_client=cd2)
        self.assertTrue(insp["ok"])
        self.assertEqual(insp["summary"]["video_count"], 0)
        self.assertEqual(insp["summary"]["scrape_asset_count"], 3)
        self.assertEqual(insp["summary"]["subdir_count"], 1)

        async with self.Session() as db:
            db.add_all(
                [
                    SourceDirectoryLedger(
                        id="l_shell",
                        scope_root="/115/Library_incs/nas/动漫/日韩动漫",
                        dir_path=shell_show,
                        dir_name="笨拙至极的前辈 (2025) [tmdbid=284433]",
                        ledger_status="season_attachment_only",
                    ),
                    SourceDirectoryLedger(
                        id="l_empty",
                        scope_root="/115/Library_incs/nas/电视剧/纪录片",
                        dir_path=empty_show,
                        dir_name="马修派瑞 (2026) [tmdbid=333533]",
                        ledger_status="season_attachment_only",
                    ),
                ]
            )
            await db.commit()

            prev = await build_empty_shell_cleanup_preview(
                db,
                paths=[
                    shell_show,
                    empty_show,
                    video_show,
                    sub_show,
                    dl_show,
                    "/115/Library_incs/nas/动漫",
                ],
                cd2_client=cd2,
            )
            self.assertTrue(prev["ok"])
            self.assertEqual(prev["executable_count"], 2)
            self.assertEqual(prev["blocked_count"], 4)
            by_path = {it["path"]: it for it in prev["items"]}
            self.assertEqual(by_path[shell_show]["shell_kind"], "scrape_only_shell")
            self.assertEqual(by_path[empty_show]["shell_kind"], "pure_empty")
            self.assertIn("视频文件", by_path[video_show]["block_reason"])
            self.assertIn("字幕", by_path[sub_show]["block_reason"])
            self.assertIn("活跃下载", by_path[dl_show]["block_reason"])
            self.assertIn("一级分类", by_path["/115/Library_incs/nas/动漫"]["block_reason"])

            # 模拟并发漂移：执行前在 empty_show 下新写入一个视频文件，必须阻断 empty_show 但正常清理 shell_show
            cd2.add_file(f"{empty_show}/Season 1/new_ep.mp4", 99999)
            exec_res = await execute_empty_shell_cleanup_plan(
                db, plan_id=prev["plan_id"], cd2_client=cd2
            )
            self.assertFalse(exec_res["ok"])
            self.assertTrue(exec_res["partial_success"])
            self.assertEqual(exec_res["total_count"], 2)
            self.assertEqual(exec_res["cleaned_count"], 1)
            self.assertNotIn(shell_show, cd2.dirs)
            self.assertIn(empty_show, cd2.dirs)

            # 校验账本状态更新为 deleted_verified 且写入审计回执
            lr_shell = await db.get(SourceDirectoryLedger, "l_shell")
            self.assertEqual(lr_shell.ledger_status, "deleted_verified")
            audits = list((await db.scalars(select(DirectoryCleanupAudit))).all())
            self.assertEqual(len(audits), 1)
            self.assertEqual(audits[0].action, "empty_shell_cleanup")
            self.assertEqual(audits[0].root_state, "root_cleaned")

    async def test_clear_completed_audits_preserves_pending(self) -> None:
        async with self.Session() as db:
            await record_directory_cleanup_audit(
                db,
                source_show_path="/115/Library_incs/nas/电视剧/纪录片/A",
                source_scope_root="/115/Library_incs/nas",
                show_name="A",
                action="archive_season",
                root_state="root_cleaned",
            )
            await record_directory_cleanup_audit(
                db,
                source_show_path="/115/Library_incs/nas/电视剧/纪录片/B",
                source_scope_root="/115/Library_incs/nas",
                show_name="B",
                action="archive_season",
                root_state="root_cleanup_pending",
            )
            await db.commit()

            clr = await clear_completed_cleanup_audits(db, scope_root="", keep_pending=True)
            self.assertEqual(clr["deleted_count"], 1)
            self.assertEqual(clr["remaining_count"], 1)
            rem = list((await db.scalars(select(DirectoryCleanupAudit))).all())
            self.assertEqual(rem[0].root_state, "root_cleanup_pending")

    async def test_internal_directory_ledger_http_routes_decommissioned_404(self) -> None:
        """v2.6.40: 已下线的 8 个内部实盘目录账本 HTTP 路由返回 404，保留孤儿目录组只读审计。"""
        import httpx
        from app.main import app

        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50001), raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
            removed = [
                ("GET", "/api/tasks/audit/directory-ledger"),
                ("POST", "/api/tasks/audit/directory-ledger/refresh"),
                ("GET", "/api/tasks/audit/directory-ledger/inspect?dir_path=/src/a"),
                ("POST", "/api/tasks/audit/directory-ledger/empty-shell/preview"),
                ("POST", "/api/tasks/audit/directory-ledger/empty-shell/execute"),
                ("POST", "/api/tasks/audit/directory-ledger/audits/clear"),
                ("GET", "/api/tasks/task_any/directory-ledger"),
                ("POST", "/api/tasks/task_any/directory-ledger/refresh"),
            ]
            for method, url in removed:
                resp = await http.request(method, url, json={} if method == "POST" else None)
                self.assertEqual(resp.status_code, 404, f"{method} {url} 应返回 404，实际 {resp.status_code}")


if __name__ == "__main__":
    unittest.main()
