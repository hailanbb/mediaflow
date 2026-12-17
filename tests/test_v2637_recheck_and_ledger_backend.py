"""v2.6.37 单季核对故障修复、共享构卡与实盘目录/清理审计后端全面验收 (R01-R04, L01-L05, L09, P01-P03, P06-P07)."""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

TMP_DIR = tempfile.mkdtemp(prefix="mf_v2637_backend_")
os.environ["MEDIAFLOW_ISOLATED_TEST"] = "1"
os.environ["MF_DATA_DIR"] = TMP_DIR
os.environ["MF_SOURCE_ROOT"] = "/115/Library_incs/nas"
os.environ["MF_ARCHIVE_ROOT"] = "/115/Library_incs/nas.finish"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.api import tasks as tasks_api  # noqa: E402
from app.core import inspector as inspector_mod  # noqa: E402
from app.core.inspector import SeasonDiagnosis  # noqa: E402
from app.database import async_session as AsyncSessionLocal, init_db  # noqa: E402
from app.models.directory_audit import (  # noqa: E402
    DirectoryCleanupAudit,
    SourceDirectoryLedger,
    record_directory_cleanup_audit,
)
from app.models.season import SeasonRecord  # noqa: E402
from app.models.task import Task  # noqa: E402
from app.services import directory_ledger_service as dls  # noqa: E402
from app.services import show_root_cleanup_service as srcs  # noqa: E402


class FakeCD2ForV2637:
    def __init__(self, tree):
        self.tree = {k.rstrip("/") or "/": v for k, v in tree.items()}
        self.deleted = []
        self.moved = []

    async def list_files(self, path, force_refresh=False):
        norm = path.rstrip("/") or "/"
        val = self.tree.get(norm)
        if isinstance(val, Exception):
            raise val
        if val is None:
            raise RuntimeError(f"not found: {norm}")
        out = []
        for entry in val:
            item = dict(entry)
            if "path" not in item and "name" in item:
                item["path"] = f"{norm}/{item['name']}" if norm != "/" else f"/{item['name']}"
            if "isDirectory" not in item:
                item["isDirectory"] = bool(item.get("is_dir", False))
            out.append(item)
        return out

    async def delete_file(self, path):
        self.deleted.append(path)
        return True

    async def delete_files(self, paths):
        self.deleted.extend(paths)
        return True

    async def move_files(self, paths, dest):
        self.moved.append((list(paths), dest))
        return True

    async def create_folder(self, parent, name):
        return f"{parent.rstrip('/')}/{name}"

    async def close(self):
        return None


class TestV2637RecheckAndLedgerBackend(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        asyncio.run(init_db())

    def test_r01_r02_r03_r04_single_season_recheck_full_lifecycle(self):
        """R01-R04: 无并发变动标准核对、单卡与完整列表逐字段一致、提交后构卡失败分离、只读单卡重载与采集失败脱敏。"""

        async def _run():
            s08_path = "/115/Library_incs/nas/电视剧/综艺/令人心动的offer (2019) [tmdbid=106621]/Season 8"
            s06_path = "/115/Library_incs/nas/电视剧/综艺/花儿与少年 (2014) [tmdbid=121876]/Season 6"
            async with AsyncSessionLocal() as db:
                task = Task(
                    id="task-v2637-recheck",
                    name="综艺实盘核对",
                    source_path="/115/Library_incs/nas/电视剧/综艺",
                    status="completed",
                    summary_json=json.dumps({"total_seasons": 2}),
                )
                db.add(task)
                s08 = SeasonRecord(
                    id="rec-s08",
                    task_id=task.id,
                    show_name="令人心动的offer",
                    show_path="/115/Library_incs/nas/电视剧/综艺/令人心动的offer (2019) [tmdbid=106621]",
                    season_path=s08_path,
                    season_number=8,
                    tmdb_id="106621",
                    status="period_review",
                    total_episodes=13,
                    local_episode_count=1,
                    recognized_episodes_json=json.dumps([1, 2, 3]),
                    missing_episodes_json=json.dumps([]),
                    duplicate_episodes_json=json.dumps([]),
                    evidence_json=json.dumps({
                        "test_marker": "before",
                        "source_only_episodes": [3],
                        "dual_archive_info": {
                            "primary_path": "/115/Library_incs/nas.finish/电视剧/综艺/令人心动的offer (2019) [tmdbid=106621]/Season 8",
                            "archived_episodes": [1, 2],
                        },
                        "broadcast_evidence": {
                            "status": "evidence_pending",
                            "schedule_verified": False,
                            "aired_episodes": [1, 2, 3],
                            "undated_episodes": [4, 5, 6, 7, 8, 9, 10, 11, 12, 13],
                            "last_aired_on": "2026-10-22",
                        },
                    }, ensure_ascii=False),
                )
                s06 = SeasonRecord(
                    id="rec-s06",
                    task_id=task.id,
                    show_name="花儿与少年",
                    show_path="/115/Library_incs/nas/电视剧/综艺/花儿与少年 (2014) [tmdbid=121876]",
                    season_path=s06_path,
                    season_number=6,
                    tmdb_id="121876",
                    status="archive_check",
                    total_episodes=23,
                    local_episode_count=1,
                    recognized_episodes_json=json.dumps([]),
                    missing_episodes_json=json.dumps([]),
                    duplicate_episodes_json=json.dumps([]),
                    evidence_json=json.dumps({
                        "test_marker": "before",
                        "video_file_count": 1,
                        "raw_tmdb_total": 23,
                        "douban_total": 13,
                        "source_total_conflict": {"tmdb_total": 23, "douban_total": 13},
                        "segment_integrity": {
                            "incomplete_episodes": {
                                "1": {
                                    "present_parts": [1],
                                    "sample_files": ["[花儿与少年 好友记] Divas Hit the Road.S06E01-Part1.mp4"],
                                }
                            }
                        },
                        "release_evidence": {
                            "dominant_release_title": "[花儿与少年 好友记] Divas Hit the Road",
                            "sample_files": ["[花儿与少年 好友记] Divas Hit the Road.S06E01-Part1.mp4"],
                        },
                    }, ensure_ascii=False),
                )
                db.add_all([s08, s06])
                await db.commit()

            async def _fake_run_inspection(**kwargs):
                only_path = kwargs.get("only_season_path")
                if only_path == s08_path:
                    diag = SeasonDiagnosis(
                        show_name="令人心动的offer",
                        show_path="/115/Library_incs/nas/电视剧/综艺/令人心动的offer (2019) [tmdbid=106621]",
                        season_path=s08_path,
                        season_number=8,
                        tmdb_id="106621",
                        status="period_review",
                        total_episodes=13,
                        local_episode_count=1,
                        recognized_episodes=[1, 2, 3],
                        missing_episodes=[],
                        duplicate_episodes=[],
                        status_detail="排期待更新",
                        evidence={
                            "test_marker": "after",
                            "source_only_episodes": [3],
                            "dual_archive_info": {
                                "primary_path": "/115/Library_incs/nas.finish/电视剧/综艺/令人心动的offer (2019) [tmdbid=106621]/Season 8",
                                "archived_episodes": [1, 2],
                            },
                            "broadcast_evidence": {
                                "status": "evidence_pending",
                                "schedule_verified": False,
                                "aired_episodes": [1, 2, 3],
                                "undated_episodes": [4, 5, 6, 7, 8, 9, 10, 11, 12, 13],
                                "last_aired_on": "2026-10-22",
                            },
                        },
                    )
                else:
                    diag = SeasonDiagnosis(
                        show_name="花儿与少年",
                        show_path="/115/Library_incs/nas/电视剧/综艺/花儿与少年 (2014) [tmdbid=121876]",
                        season_path=s06_path,
                        season_number=6,
                        tmdb_id="121876",
                        status="archive_check",
                        total_episodes=23,
                        local_episode_count=1,
                        recognized_episodes=[],
                        missing_episodes=[],
                        duplicate_episodes=[],
                        status_detail="源端仅见 Part1",
                        evidence={
                            "test_marker": "after",
                            "video_file_count": 1,
                            "raw_tmdb_total": 23,
                            "douban_total": 13,
                            "source_total_conflict": {"tmdb_total": 23, "douban_total": 13},
                            "segment_integrity": {
                                "incomplete_episodes": {
                                    "1": {
                                        "present_parts": [1],
                                        "sample_files": ["[花儿与少年 好友记] Divas Hit the Road.S06E01-Part1.mp4"],
                                    }
                                }
                            },
                            "release_evidence": {
                                "dominant_release_title": "[花儿与少年 好友记] Divas Hit the Road",
                                "sample_files": ["[花儿与少年 好友记] Divas Hit the Road.S06E01-Part1.mp4"],
                            },
                        },
                    )
                return SimpleNamespace(seasons=[diag], failed_directories=[])

            async def _make_job(jid: str, rec_id: str, mode: str):
                async with AsyncSessionLocal() as db_ver:
                    rec = await db_ver.get(SeasonRecord, rec_id)
                    ver = tasks_api._compute_recheck_input_version([rec])
                tasks_api._SEASON_RECHECK_JOBS[jid] = {
                    "job_id": jid,
                    "task_id": "task-v2637-recheck",
                    "record_ids": [rec_id],
                    "primary_record_id": rec_id,
                    "mode": mode,
                    "input_version": ver,
                    "status": "queued",
                    "commit_state": "not_committed",
                    "view_state": "pending",
                    "record_disposition": "pending",
                    "timings_ms": {},
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }

            # R01 + R02: 标准/仅文件/深度三模式均真正经过提交与单卡构建，且与完整列表逐字段一致
            with patch.object(inspector_mod, "run_inspection", side_effect=_fake_run_inspection), \
                 patch("app.clients.clouddrive2.CloudDrive2Client.close", new_callable=AsyncMock), \
                 patch("app.clients.moviepilot.MoviePilotClient.close", new_callable=AsyncMock), \
                 patch("app.clients.tmdb.TMDBClient.close", new_callable=AsyncMock):
                for mode in ("standard", "files_only", "deep"):
                    for rec_id in ("rec-s08", "rec-s06"):
                        jid = f"job-{mode}-{rec_id}"
                        await _make_job(jid, rec_id, mode)
                        await tasks_api._run_season_recheck_job(jid, session_factory=AsyncSessionLocal)
                        job = tasks_api._SEASON_RECHECK_JOBS[jid]
                        self.assertEqual(job["status"], "completed", f"{mode}/{rec_id}: {job}")
                        self.assertEqual(job["commit_state"], "saved")
                        self.assertEqual(job["view_state"], "ready")
                        self.assertEqual(job["record_disposition"], "updated")
                        self.assertIsNotNone(job["updated_record"])
                        self.assertIsNotNone(job["summary"])
                        if mode == "deep":
                            self.assertIn("first_result_ms", job["timings_ms"])

                        # 与完整列表逐字段对照 (R02)
                        async with AsyncSessionLocal() as db_check:
                            full_list = await tasks_api.get_task_seasons("task-v2637-recheck", db=db_check)
                            full_card = next(x for x in full_list if x["id"] == rec_id)
                            single_card = job["updated_record"]
                            for fld in (
                                "id", "task_id", "show_name", "season_number", "main_category",
                                "card_reason_code", "participating_record_ids", "last_checked_at",
                                "counts_by_source", "total_dir_count",
                            ):
                                self.assertEqual(single_card.get(fld), full_card.get(fld), f"{mode}/{rec_id} field {fld}")
                            self.assertEqual(full_card["evidence"]["test_marker"], "after")

                            # 独立只读单卡端点 (R03)
                            ro_resp = await tasks_api.get_single_work_season_card(
                                "task-v2637-recheck", record_id=rec_id, db=db_check
                            )
                            self.assertTrue(ro_resp["ok"])
                            self.assertEqual(ro_resp["disposition"], "updated")
                            self.assertEqual(ro_resp["updated_record"]["id"], full_card["id"])
                            self.assertEqual(ro_resp["updated_record"]["main_category"], full_card["main_category"])

                # R03: 提交后构卡失败 -> commit_state=saved, view_state=reload_required, 脱敏诊断无 Python 堆栈
                with patch.object(tasks_api, "_serialize_single_work_record", side_effect=RuntimeError("KeyError: 'best_rec' internal boom")):
                    jid = "job-post-commit-card-err"
                    await _make_job(jid, "rec-s08", "standard")
                    await tasks_api._run_season_recheck_job(jid, session_factory=AsyncSessionLocal)
                    job = tasks_api._SEASON_RECHECK_JOBS[jid]
                    self.assertEqual(job["status"], "completed")
                    self.assertEqual(job["commit_state"], "saved")
                    self.assertEqual(job["view_state"], "reload_required")
                    self.assertEqual(job["record_disposition"], "reload_required")
                    self.assertEqual(job["failed_step"], "serialize_card")
                    self.assertIn("本季核对结果已保存", job["message"])
                    self.assertNotIn("best_rec", job["message"])
                    self.assertNotIn("best_rec", json.dumps(job["diagnostic"], ensure_ascii=False))
                    self.assertIsNotNone(job["summary"])

            # R04: 取证阶段失败且未提交 -> commit_state=not_committed, failed_step=fetch_remote
            with patch.object(inspector_mod, "run_inspection", side_effect=RuntimeError("CD2 connection refused")), \
                 patch("app.clients.clouddrive2.CloudDrive2Client.close", new_callable=AsyncMock), \
                 patch("app.clients.moviepilot.MoviePilotClient.close", new_callable=AsyncMock), \
                 patch("app.clients.tmdb.TMDBClient.close", new_callable=AsyncMock):
                jid2 = "job-fetch-fail"
                await _make_job(jid2, "rec-s06", "standard")
                await tasks_api._run_season_recheck_job(jid2, session_factory=AsyncSessionLocal)
                job2 = tasks_api._SEASON_RECHECK_JOBS[jid2]
                self.assertEqual(job2["status"], "failed")
                self.assertEqual(job2["commit_state"], "not_committed")
                self.assertIn("fetch", job2["failed_step"])
                self.assertNotIn("Traceback", json.dumps(job2["diagnostic"], ensure_ascii=False))

        asyncio.run(_run())

    def test_l01_l02_l03_ledger_pagination_task_diff_and_incomplete_union(self):
        """L01-L03: 596 目录稳定分页 + 512 回执翻页 + 191 vs 188 任务差额 + 9 = 2 + 7 读取不全并集。"""

        async def _run():
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            async with AsyncSessionLocal() as db:
                variety_scope = "/115/Library_incs/nas/电视剧/综艺"
                other_scope = "/115/Library_incs/nas/动漫/国产动漫"
                rows = []
                for i in range(1, 189):
                    rows.append(SourceDirectoryLedger(
                        scope_root=variety_scope,
                        dir_path=f"{variety_scope}/综艺剧_{i:03d} (2025) [tmdbid={1000+i}]",
                        dir_name=f"综艺剧_{i:03d} (2025) [tmdbid={1000+i}]",
                        ledger_status="managed",
                        physical_season_count=1 if i != 1 else 37,  # 合计 224 物理季
                        video_file_count=14 if i != 1 else 17,     # 187*14 + 17 = 2635 视频
                        total_file_count=48 if i != 1 else 169,    # 187*48 + 169 = 9145 文件
                        checked_at=now - timedelta(hours=2),
                    ))
                # 3 个已核实不存在，合计 1 物理季、9 文件、0 视频 -> 精确解释 191 vs 188
                for k, (sc, fc) in enumerate([(1, 4), (0, 3), (0, 2)], start=1):
                    rows.append(SourceDirectoryLedger(
                        scope_root=variety_scope,
                        dir_path=f"{variety_scope}/已清理外壳_{k} (2024)",
                        dir_name=f"已清理外壳_{k} (2024)",
                        ledger_status="deleted_verified",
                        physical_season_count=0,
                        video_file_count=0,
                        total_file_count=0,
                        detail_json=json.dumps({
                            "prev_status": "attachment_shell",
                            "prev_counts": {"season_count": sc, "file_count": fc, "video_count": 0},
                        }),
                        checked_at=now - timedelta(minutes=30),
                        updated_at=now - timedelta(minutes=30),
                    ))
                # 其他范围补齐 408 个活跃目录（合计 188 + 408 = 596）：2 read_failed, 7 unscanned, 7 season_att_only, 392 managed
                for i in range(1, 3):
                    rows.append(SourceDirectoryLedger(
                        scope_root=other_scope, dir_path=f"{other_scope}/失败目录_{i:02d}",
                        dir_name=f"失败目录_{i:02d}", ledger_status="read_failed",
                        detail_json=json.dumps({"error": "CD2 timeout"}), checked_at=now - timedelta(days=3),
                    ))
                for i in range(1, 8):
                    rows.append(SourceDirectoryLedger(
                        scope_root=other_scope, dir_path=f"{other_scope}/未扫目录_{i:02d}",
                        dir_name=f"未扫目录_{i:02d}", ledger_status="unscanned",
                        checked_at=now - timedelta(days=2),
                    ))
                for i in range(1, 8):
                    rows.append(SourceDirectoryLedger(
                        scope_root=other_scope, dir_path=f"{other_scope}/无视频季_{i:02d}",
                        dir_name=f"无视频季_{i:02d}", ledger_status="season_attachment_only",
                        physical_season_count=1, video_file_count=0, total_file_count=5,
                        checked_at=now - timedelta(days=1),
                    ))
                for i in range(1, 393):
                    rows.append(SourceDirectoryLedger(
                        scope_root=other_scope, dir_path=f"{other_scope}/国漫_{i:03d} (2025)",
                        dir_name=f"国漫_{i:03d} (2025)", ledger_status="managed",
                        physical_season_count=1, video_file_count=10, total_file_count=20,
                        checked_at=now - timedelta(hours=5),
                    ))
                db.add_all(rows)

                # 512 条清理回执
                audits = []
                for i in range(1, 513):
                    audits.append(DirectoryCleanupAudit(
                        source_show_path=f"{other_scope}/历史剧_{i:04d}",
                        show_name=f"历史剧_{i:04d}",
                        action="show_root_cleanup",
                        root_state="root_cleaned" if i <= 458 else "root_retained_expected",
                        last_verified_at=now - timedelta(minutes=i),
                        detail_json=json.dumps({"reason": "legacy"}),
                    ))
                db.add_all(audits)

                # 综艺任务：摘要停留在 191 / 225 / 9154 / 2635
                t_var = Task(
                    id="task-variety-diff",
                    name="综艺",
                    source_path=variety_scope,
                    status="completed",
                    summary_json=json.dumps({
                        "top_level_dir_count": 191,
                        "physical_season_dir_count": 225,
                        "total_file_count": 9154,
                        "video_file_count": 2635,
                        "total_seasons": 222,
                    }),
                    updated_at=now - timedelta(hours=1),
                )
                db.add(t_var)
                await db.commit()

                # L01: 全局 596 项稳定分页无重复无遗漏 + 搜索第 596 项 + 512 回执翻页
                seen_paths = set()
                for page_idx in range(12):
                    res = await dls.query_directory_ledger_and_audits(
                        db, scope_root="", offset=page_idx * 50, limit=50
                    )
                    self.assertEqual(res["filtered_total"], 596)
                    for it in res["items"]:
                        self.assertNotIn(it["path"], seen_paths)
                        seen_paths.add(it["path"])
                self.assertEqual(len(seen_paths), 596)

                search_res = await dls.query_directory_ledger_and_audits(db, scope_root="", search="国漫_392")
                self.assertEqual(search_res["filtered_total"], 1)
                self.assertEqual(search_res["items"][0]["name"], "国漫_392 (2025)")

                aud_p3 = await dls.query_directory_ledger_and_audits(db, scope_root="", audit_offset=400, audit_limit=200)
                self.assertEqual(aud_p3["audit_total"], 512)
                self.assertEqual(len(aud_p3["audits"]), 112)

                # L03: incomplete = 9 = 2 read_failed + 7 unscanned
                inc = await dls.query_directory_ledger_and_audits(db, scope_root="", filter_status="incomplete")
                rf = await dls.query_directory_ledger_and_audits(db, scope_root="", filter_status="read_failed")
                un = await dls.query_directory_ledger_and_audits(db, scope_root="", filter_status="unscanned")
                self.assertEqual(inc["filtered_total"], 9)
                self.assertEqual(rf["filtered_total"], 2)
                self.assertEqual(un["filtered_total"], 7)

                # L02: 综艺任务 191 vs 188 差额精确对账
                var_res = await dls.query_directory_ledger_and_audits(
                    db, scope_root=variety_scope, task_id="task-variety-diff"
                )
                diff = var_res["task_ledger_diff"]
                self.assertIsNotNone(diff)
                self.assertEqual(diff["task_dir_count"], 191)
                self.assertEqual(diff["ledger_dir_count"], 188)
                self.assertEqual(diff["dir_delta"], -3)
                self.assertEqual(diff["season_dir_delta"], -1)
                self.assertEqual(diff["file_delta"], -9)
                self.assertEqual(diff["video_delta"], 0)
                self.assertTrue(diff["has_detailed_history"])
                self.assertEqual(len(diff["groups"]["removed"]), 3)

        asyncio.run(_run())

    def test_l04_l05_l09_inspect_complete_counts_rename_and_verified_empty(self):
        """L04/L05/L09: 120 项第 81 项视频完整计数+分页、子目录读失败显式报错、改名不重复计删除、合法空盘落 0。"""

        async def _run():
            show_path = "/115/Library_incs/nas/电视剧/测试长目录 (2025)"
            s1_path = f"{show_path}/Season 1"
            s2_path = f"{show_path}/Season 2"
            s1_files = []
            for idx in range(1, 121):
                if idx == 81:
                    s1_files.append({"name": "ep_081.mkv", "is_dir": False, "size": 500_000_000})
                else:
                    s1_files.append({"name": f"poster_{idx:03d}.jpg", "is_dir": False, "size": 1024})
            fake_cd2 = FakeCD2ForV2637({
                show_path: [
                    {"name": "Season 1", "is_dir": True},
                    {"name": "Season 2", "is_dir": True},
                ],
                s1_path: s1_files,
                s2_path: RuntimeError("CD2 read timeout on Season 2"),
                "/115/Library_incs/nas.finish/电视剧": [],
            })
            # 1) 第 1 页 (0..49)
            r1 = await dls.inspect_directory_contents(dir_path=show_path, child_offset=0, child_limit=50, cd2_client=fake_cd2)
            self.assertEqual(r1["summary"]["total_files"], 120)
            self.assertEqual(r1["summary"]["video_count"], 1)
            self.assertEqual(r1["completeness"], "partial_error")
            self.assertFalse(r1["read_complete"])
            self.assertEqual(len(r1["failed_subdirs"]), 1)
            s1_ent = next(e for e in r1["entries"] if e["name"] == "Season 1")
            self.assertEqual(s1_ent["total_children"], 120)
            self.assertEqual(len(s1_ent["children"]), 50)
            self.assertTrue(s1_ent["has_more"])
            self.assertFalse(any(k.get("kind") == "truncated" for k in s1_ent["children"]))

            # 2) 第 2 页 (50..99) 命中第 80 与第 81 项视频
            r2 = await dls.inspect_directory_contents(
                dir_path=show_path, child_offset=50, child_limit=50, subdir_path=s1_path, cd2_client=fake_cd2
            )
            s1_p2 = next(e for e in r2["entries"] if e["name"] == "Season 1")
            names_p2 = [k["name"] for k in s1_p2["children"]]
            self.assertIn("poster_080.jpg", names_p2)
            self.assertIn("ep_081.mkv", names_p2)

            # 3) 第 3 页 (100..119) 命中第 120 项
            r3 = await dls.inspect_directory_contents(
                dir_path=show_path, child_offset=100, child_limit=50, subdir_path=s1_path, cd2_client=fake_cd2
            )
            s1_p3 = next(e for e in r3["entries"] if e["name"] == "Season 1")
            self.assertEqual(len(s1_p3["children"]), 20)
            self.assertEqual(s1_p3["children"][-1]["name"], "poster_120.jpg")
            self.assertFalse(s1_p3["has_more"])

            # L09: 改名不重复计入 removed_dirs + 合法空盘落 0
            empty_scope = "/115/Library_incs/nas/电视剧/空分类测试"
            async with AsyncSessionLocal() as db:
                db.add(SourceDirectoryLedger(
                    scope_root=empty_scope,
                    dir_path=f"{empty_scope}/旧名剧",
                    dir_name="旧名剧",
                    cd2_id="cd2-same-id-99",
                    ledger_status="managed",
                    video_file_count=5,
                    total_file_count=10,
                ))
                await db.commit()
                sync_ren = await dls.sync_source_directory_ledger(
                    db,
                    scope_root=empty_scope,
                    ledger_payload={
                        "items": [{
                            "path": f"{empty_scope}/新名剧",
                            "name": "新名剧",
                            "cd2_id": "cd2-same-id-99",
                            "ledger_status": "managed",
                            "video_file_count": 5,
                            "total_file_count": 10,
                        }]
                    },
                )
                self.assertEqual(len(sync_ren["removed_dirs"]), 0, "按 cd2_id 匹配的改名不得重复计为删除")
                self.assertEqual(len(sync_ren["renamed_dirs"]), 1)

                # 清空后再次盘点 -> ledger_verified_empty=True
                await dls.sync_source_directory_ledger(
                    db, scope_root=empty_scope, ledger_payload={"items": []}
                )
                await db.commit()
                q_empty = await dls.query_directory_ledger_and_audits(db, scope_root=empty_scope)
                self.assertEqual(q_empty["counts"]["top_level_dir_count"], 0)
                self.assertTrue(q_empty["ledger_verified_empty"])

        asyncio.run(_run())

    def test_p01_p02_p03_p06_p07_cleanup_guards_and_audit_clearing(self):
        """P01-P03/P06-P07: 空壳预览 12 文件/全阻断原因/空选择拒绝、剧根快照漂移与归档消失阻断、回执时间线与安全清除。"""

        async def _run():
            scope = "/115/Library_incs/nas/电视剧/清理保护测试"
            ok_dir = f"{scope}/纯残壳12文件"
            sub_dir = f"{scope}/含字幕保护"
            twelve_nfo = [{"name": f"art_{i:02d}.jpg", "is_dir": False, "size": 200, "id": f"id-{i}"} for i in range(1, 13)]
            fake_cd2 = FakeCD2ForV2637({
                ok_dir: twelve_nfo,
                sub_dir: [
                    {"name": "ep1.ass", "is_dir": False, "size": 500, "id": "sub-1"},
                    {"name": "poster.jpg", "is_dir": False, "size": 200, "id": "art-1"},
                ],
                "/115/Library_incs/nas.finish/电视剧/清理保护测试": [],
            })

            # P02: 12 个文件完整列出，受保护项提供 all_block_reasons 且不进入 executable
            async with AsyncSessionLocal() as db:
                prev = await dls.build_empty_shell_cleanup_preview(
                    db, paths=[ok_dir, sub_dir], scope_root=scope, cd2_client=fake_cd2
                )
                self.assertEqual(prev["executable_count"], 1)
                self.assertEqual(prev["protected_count"], 1)
                self.assertEqual(prev["read_failed_count"], 0)
                ok_item = next(x for x in prev["items"] if x["path"] == ok_dir)
                self.assertEqual(len(ok_item["files_to_delete"]), 12)
                sub_item = next(x for x in prev["items"] if x["path"] == sub_dir)
                self.assertFalse(sub_item["executable"])
                self.assertTrue(len(sub_item["all_block_reasons"]) >= 1)

                # P01: 显式空数组 selected_paths=[] 必须拒绝执行
                rej = await dls.execute_empty_shell_cleanup_plan(
                    db, plan_id=prev["plan_id"], selected_paths=[], cd2_client=fake_cd2
                )
                self.assertFalse(rej["ok"])
                self.assertEqual(len(fake_cd2.deleted), 0)

            # P03: 剧根收尾执行前同名文件被替换（size 变化）-> 必须拦截
            src_show = f"{scope}/漂移测试剧 (2025) [tmdbid=99881]"
            arc_show = "/115/Library_incs/nas.finish/电视剧/清理保护测试/漂移测试剧 (2025) [tmdbid=99881]"
            drift_cd2 = FakeCD2ForV2637({
                src_show: [{"name": "poster.jpg", "is_dir": False, "size": 100, "id": "p1", "modified": "2026-01-01"}],
                arc_show: [
                    {"name": "Season 1", "is_dir": True},
                    {"name": "poster.jpg", "is_dir": False, "size": 100, "id": "ap1"},
                ],
                f"{arc_show}/Season 1": [{"name": "S01E01.mkv", "is_dir": False, "size": 1_000_000}],
            })
            async with AsyncSessionLocal() as db:
                sr_prev = await srcs.build_show_root_cleanup_preview(db, show_paths=[src_show], cd2_client=drift_cd2)
                self.assertEqual(sr_prev["executable_count"], 1)
                # 预览后同名替换 poster.jpg (size 100 -> 999)
                drift_cd2.tree[src_show] = [{"name": "poster.jpg", "is_dir": False, "size": 999, "id": "p2", "modified": "2026-01-02"}]
                sr_exec = await srcs.execute_show_root_cleanup_plan(
                    db, plan_id=sr_prev["plan_id"], selected_show_paths=[src_show], scope_root=scope, cd2_client=drift_cd2
                )
                self.assertEqual(sr_exec["cleaned_count"], 0)
                self.assertEqual(len(drift_cd2.deleted), 0)
                self.assertIn("变更", sr_exec["results"][0]["reason"])

            # P06 + P07: 事件时间线 + 旧记录 latest_only + 安全白名单/版本校验/预览先行清除
            clear_scope = "/115/Library_incs/nas/电视剧/回执清除测试"
            async with AsyncSessionLocal() as db:
                await record_directory_cleanup_audit(
                    db,
                    source_show_path=f"{clear_scope}/多次操作剧",
                    source_scope_root=clear_scope,
                    show_name="多次操作剧",
                    action="archive_season",
                    root_state="root_cleanup_pending",
                    detail={"reason": "首轮归档待收尾"},
                )
                await record_directory_cleanup_audit(
                    db,
                    source_show_path=f"{clear_scope}/多次操作剧",
                    source_scope_root=clear_scope,
                    show_name="多次操作剧",
                    action="show_root_cleanup",
                    root_state="root_cleaned",
                    detail={"reason": "外层已收尾"},
                )
                await record_directory_cleanup_audit(
                    db,
                    source_show_path=f"{clear_scope}/保留剧",
                    source_scope_root=clear_scope,
                    show_name="保留剧",
                    action="archive_season",
                    root_state="root_retained_expected",
                    detail={"reason": "还有 S02 正片"},
                )
                await record_directory_cleanup_audit(
                    db,
                    source_show_path=f"{clear_scope}/待收尾剧",
                    source_scope_root=clear_scope,
                    show_name="待收尾剧",
                    action="archive_season",
                    root_state="root_cleanup_pending",
                    detail={"reason": "等待收尾"},
                )
                await record_directory_cleanup_audit(
                    db,
                    source_show_path=f"{clear_scope}/失败剧",
                    source_scope_root=clear_scope,
                    show_name="失败剧",
                    action="show_root_cleanup",
                    root_state="cleanup_failed",
                    detail={"reason": "CD2 失败"},
                )
                await db.commit()

                q_aud = await dls.query_directory_ledger_and_audits(db, scope_root=clear_scope)
                multi = next(a for a in q_aud["audits"] if a["show_name"] == "多次操作剧")
                self.assertEqual(multi["history_mode"], "timeline")
                self.assertEqual(len(multi["events"]), 2)

                # dry_run 预览默认仅清 root_cleaned (1 条)，保留 retained + pending + failed (3 条，其中硬保护 2 条)
                dry = await dls.clear_completed_cleanup_audits(db, scope_root=clear_scope, keep_pending=False, dry_run=True)
                self.assertTrue(dry["dry_run"])
                self.assertEqual(dry["removable_count"], 1)
                self.assertEqual(dry["would_keep_count"], 3)
                self.assertEqual(dry["protected_count"], 2)

                # 版本不匹配拒绝执行
                bad_ver = await dls.clear_completed_cleanup_audits(
                    db, scope_root=clear_scope, dry_run=False, expected_audit_version="stale-version"
                )
                self.assertFalse(bad_ver["ok"])
                self.assertTrue(bad_ver["version_mismatch"])

                # 正确版本执行：即使 keep_pending=False，服务端硬白名单仍保留 pending & failed
                real_clr = await dls.clear_completed_cleanup_audits(
                    db, scope_root=clear_scope, keep_pending=False, dry_run=False,
                    expected_audit_version=dry["audit_version"],
                )
                self.assertTrue(real_clr["ok"])
                self.assertEqual(real_clr["deleted_count"], 1)
                self.assertEqual(real_clr["remaining_count"], 3)

        asyncio.run(_run())

    def test_empty_shell_and_cleanup_request_models_accept_null_scope(self):
        """回归：全局模式下前端或旧缓存传 scope_root=None / expected_audit_version=None 不触发 422。"""
        from app.api.archive import ShowRootCleanupExecuteRequest
        from app.api.tasks import (
            ClearCleanupAuditsRequest,
            DirectoryLedgerRefreshRequest,
            EmptyShellExecuteRequest,
            EmptyShellPreviewRequest,
        )

        p = EmptyShellPreviewRequest.model_validate({"paths": ["/115/src/empty"], "scope_root": None})
        self.assertIsNone(p.scope_root)
        e = EmptyShellExecuteRequest.model_validate({"plan_id": "plan-1", "selected_paths": ["/115/src/empty"], "scope_root": None})
        self.assertIsNone(e.scope_root)
        sr = ShowRootCleanupExecuteRequest.model_validate({"plan_id": "plan-2", "selected_show_paths": ["/115/src/show"], "scope_root": None})
        self.assertIsNone(sr.scope_root)
        r = DirectoryLedgerRefreshRequest.model_validate({"scope_root": None, "refresh_all_known": True})
        self.assertIsNone(r.scope_root)
        c = ClearCleanupAuditsRequest.model_validate({"scope_root": None, "expected_audit_version": None, "dry_run": False})
        self.assertIsNone(c.scope_root)
        self.assertIsNone(c.expected_audit_version)


if __name__ == "__main__":
    unittest.main()
