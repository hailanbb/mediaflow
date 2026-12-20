"""v2.5.95 专项验收与回归测试：
1. 系统版本号升级为 2.5.95，前端清理与归并预览文案去晦涩化、去冗余；
2. 复现 TMDB 326139《律政节拍：逆转法庭》：多目录归并 ([1, 2] + [3..9]) 后，自动将 TMDB 11 集（含无日期空壳 [10, 11]）与豆瓣 9 集收敛为 9 集完结，并当场重算 missing_episodes=[] 与 status="archive_ready"；
3. 源目录与五模块对账恒等式（compute_directory_reconciliation）及纯归并季数精确拆分。
"""

from __future__ import annotations

import atexit
import json
import os
import posixpath
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

_TMP_V2595_DATA = tempfile.mkdtemp(prefix="mf-test-v2595-")
atexit.register(shutil.rmtree, _TMP_V2595_DATA, True)
os.environ.update(
    MF_DATA_DIR=_TMP_V2595_DATA,
    MF_SOURCE_ROOT="/115/Library_incs/nas",
    MF_ARCHIVE_ROOT="/115/Library_incs/nas.finish",
    MF_LIBRARY_ROOT="/115/Library_incs/nas.finish",
    MF_AUTH_TOKEN="fixture",
)

import test_v2551_review_closure as f
from tests.test_archiver import _FakeCD2
from app.config import VERSION
from app.core.directory_governance import build_physical_dir_entry
from app.core.directory_merge import build_directory_merge_plan, execute_directory_merge
from app.core.inspector import _merge_season_sources
from app.core.season_classifier import consolidate_seasons_to_work_records
from app.models.directory_group import DirectoryGroup
from app.services.gap_fill_tracker import compute_directory_reconciliation


class _FakeCD2WithRename(_FakeCD2):
    """支持文件与目录原地重命名模拟。"""

    async def rename_file(self, file_path: str, new_name: str):
        norm_old = file_path.rstrip("/")
        parent = posixpath.dirname(norm_old)
        clean_new = new_name.strip().strip("/")
        norm_new = f"{parent}/{clean_new}"
        if parent not in self.entries:
            return {"success": False, "errorMessage": "parent not found"}
        hit = next((it for it in self.entries[parent] if it["path"].rstrip("/") == norm_old), None)
        if hit is None:
            return {"success": False, "errorMessage": "source not found"}
        hit["name"] = clean_new
        hit["path"] = norm_new
        remapped: dict[str, list[dict]] = {}
        for k in list(self.entries.keys()):
            if k == norm_old or k.startswith(norm_old + "/"):
                nk = norm_new + k[len(norm_old):]
                items = self.entries.pop(k)
                for it in items:
                    ip = it.get("path", "")
                    if ip == norm_old or ip.startswith(norm_old + "/"):
                        it["path"] = norm_new + ip[len(norm_old):]
                remapped[nk] = items
        self.entries.update(remapped)
        return {"success": True, "resultFilePaths": [norm_new]}


class TestV2595ReleaseSuite(unittest.TestCase):
    setUp = f.DatabaseRegression.setUp
    tearDown = f.DatabaseRegression.tearDown

    def _fake_settings(self):
        return SimpleNamespace(
            source_root="/115/Library_incs/nas",
            archive_root="/115/Library_incs/nas.finish",
            library_root="/115/Library_incs/nas.finish",
            enable_multi_dir_governance=True,
            cd2_url="http://mock:19798",
            cd2_token="tok",
            mp_url="",
            mp_token="",
        )

    def test_01_version_and_frontend_copy_polish(self):
        """校验版本号升级为 2.5.95，且前端清理与归并预览文案已去晦涩化、去冗余。"""
        self.assertGreaterEqual(tuple(int(x) for x in VERSION.split(".")), (2, 5, 95))
        root = Path(__file__).resolve().parent.parent
        html = (root / "frontend" / "index.html").read_text(encoding="utf-8")
        self.assertIn("先补移缺失字幕/海报至归档库，再清理源目录", html)
        self.assertNotIn("先保护独有资产，再移入回收站", html)
        self.assertNotIn("绝不生成「合并保留」目录", html)
        self.assertNotIn("taskDirectoryReconcileBar", html)
        self.assertIn("taskInspectionIntegrityCard", html)

    def test_02_directory_merge_recalculates_undated_tail_to_archive_ready(self):
        """复现 326139《律政节拍：逆转法庭》双源目录合并 ([1,2] + [3..9]) 后立即收敛为 9/9 archive_ready。"""
        src_cat = "/115/Library_incs/nas/电视剧/日本剧集"
        arc_cat = "/115/Library_incs/nas.finish/电视剧/日本剧集"
        dir_main = f"{src_cat}/律政节拍：逆转法庭 (2026) [tmdbid=326139]"
        dir_old = f"{src_cat}/律政节拍 逆转法庭 (2026) [tmdbid=326139]"
        s1_main = f"{dir_main}/Season 1"
        s1_old = f"{dir_old}/Season 1"
        dst_show = f"{arc_cat}/律政节拍：逆转法庭 (2026) [tmdbid=326139]"

        primary = {
            "total": 11,
            "finished": False,
            "season_year": "2026",
            "broadcast_evidence": {
                "status": "evidence_pending",
                "aired_episodes": list(range(1, 10)),
                "upcoming_episodes": [],
                "today_scheduled_episodes": [],
                "undated_episodes": [10, 11],
            },
        }
        secondary = {"total": 9, "finished": False, "bound": False, "douban_id": "38520915"}
        fused = _merge_season_sources(primary, secondary)

        cd2 = _FakeCD2WithRename({
            "/115/Library_incs/nas": [{"name": "电视剧", "path": "/115/Library_incs/nas/电视剧", "isDirectory": True}],
            src_cat: [
                {"id": "d-main", "name": posixpath.basename(dir_main), "path": dir_main, "isDirectory": True, "size": 0},
                {"id": "d-old", "name": posixpath.basename(dir_old), "path": dir_old, "isDirectory": True, "size": 0},
            ],
            arc_cat: [],
            dir_main: [{"id": "s1-main", "name": "Season 1", "path": s1_main, "isDirectory": True, "size": 0}],
            dir_old: [{"id": "s1-old", "name": "Season 1", "path": s1_old, "isDirectory": True, "size": 0}],
            s1_main: [
                {
                    "id": f"f-{ep}",
                    "name": f"律政节拍：逆转法庭 - S01E{ep:02d}.1080p.mkv",
                    "path": f"{s1_main}/律政节拍：逆转法庭 - S01E{ep:02d}.1080p.mkv",
                    "isDirectory": False,
                    "size": 1000 + ep,
                }
                for ep in range(3, 10)
            ],
            s1_old: [
                {
                    "id": f"f-{ep}",
                    "name": f"Legal.Beat.S01E{ep:02d}.1080p.mkv",
                    "path": f"{s1_old}/Legal.Beat.S01E{ep:02d}.1080p.mkv",
                    "isDirectory": False,
                    "size": 1000 + ep,
                }
                for ep in (1, 2)
            ],
        })

        old_ev = {
            "source_fusion": fused["source_fusion"],
            "broadcast_evidence": fused["broadcast_evidence"],
            "source_total_conflict": {
                "tmdb_total": 11,
                "douban_total": 9,
                "effective_total": 11,
                "tail_deferred": False,
            },
        }

        entries = [
            build_physical_dir_entry(
                side="source", category="cat:电视剧/日本剧集", show_path=dir_main,
                tmdb_id="326139", stable_id="d-main", seasons=[1], episodes_by_season={"1": [3, 4, 5, 6, 7, 8, 9]},
            ),
            build_physical_dir_entry(
                side="source", category="cat:电视剧/日本剧集", show_path=dir_old,
                tmdb_id="326139", stable_id="d-old", seasons=[1], episodes_by_season={"1": [1, 2]},
            ),
        ]

        rec_main = f.SeasonRecord(
            id="rec_326139_main",
            task_id="t",
            show_name=posixpath.basename(dir_main),
            show_path=dir_main,
            season_path=s1_main,
            archive_target_path=f"{dst_show}/Season 1",
            tmdb_id="326139",
            season_number=1,
            total_episodes=11,
            local_episode_count=7,
            season_finished=True,
            status="download_needed",
            status_detail="缺失 [1, 2, 10, 11]",
            recognized_episodes_json=json.dumps([3, 4, 5, 6, 7, 8, 9]),
            missing_episodes_json=json.dumps([1, 2, 10, 11]),
            duplicate_episodes_json="[]",
            evidence_json=json.dumps(old_ev, ensure_ascii=False),
            conflict_json="{}",
        )
        rec_old = f.SeasonRecord(
            id="rec_326139_old",
            task_id="t",
            show_name=posixpath.basename(dir_old),
            show_path=dir_old,
            season_path=s1_old,
            archive_target_path=f"{arc_cat}/{posixpath.basename(dir_old)}/Season 1",
            tmdb_id="326139",
            season_number=1,
            total_episodes=11,
            local_episode_count=2,
            season_finished=True,
            status="download_needed",
            status_detail="缺失 [3..11]",
            recognized_episodes_json=json.dumps([1, 2]),
            missing_episodes_json=json.dumps(list(range(3, 12))),
            duplicate_episodes_json="[]",
            evidence_json=json.dumps(old_ev, ensure_ascii=False),
            conflict_json="{}",
        )
        grp = DirectoryGroup(
            id="grp_326139",
            task_id="t",
            tmdb_id="326139",
            category_key="cat:电视剧/日本剧集",
            group_kind="source_multi_dir",
            title="同 ID 多源目录",
            status="pending_confirm",
            paths_json=json.dumps(entries, ensure_ascii=False),
            evidence_json="{}",
        )
        self.session.add_all([rec_main, rec_old, grp])
        self.session.commit()

        s_cfg = self._fake_settings()
        with patch("app.core.directory_merge.get_settings", return_value=s_cfg), \
             patch("app.core.directory_governance.get_settings", return_value=s_cfg):
            plan = f.immediate(build_directory_merge_plan(
                self.db, "t", "grp_326139",
                target_path=dst_show,
                all_seasons=True,
                smart_collision=True,
                cd2_client=cd2,
            ))
            self.assertTrue(plan["can_execute"], plan)
            exec_res = f.immediate(execute_directory_merge(
                self.db, "t", "grp_326139",
                plan_id=plan["plan_id"],
                cd2_client=cd2,
            ))
            self.assertTrue(exec_res["ok"], exec_res)

        self.assertEqual(rec_old.status, "source_absent")
        self.assertEqual(json.loads(rec_main.recognized_episodes_json), list(range(1, 10)))
        self.assertEqual(rec_main.total_episodes, 9)
        self.assertEqual(json.loads(rec_main.missing_episodes_json), [])
        self.assertEqual(rec_main.status, "archive_ready")

    def test_03_directory_reconciliation_invariants(self):
        """校验源目录数 = 活跃源目录 + 已结案终态目录 + 存量纯附件记录 + 跳过的纯空目录，且纯归并季数精确拆分。"""
        r_term = SimpleNamespace(
            id="s-term", task_id="t", show_name="A", show_path="/src/A", season_path="/src/A/Season 1",
            tmdb_id="1", season_number=1, status="archived", recognized_episodes_json="[1]",
            duplicate_episodes_json="[]", missing_episodes_json="[]", evidence_json="{}", conflict_json="{}",
        )
        r_legacy = SimpleNamespace(
            id="s-leg", task_id="t", show_name="B", show_path="/src/B", season_path="/src/B/Season 1",
            tmdb_id="2", season_number=1, status="verified_complete", recognized_episodes_json="[]",
            duplicate_episodes_json="[]", missing_episodes_json="[]", evidence_json="{}", conflict_json="{}",
        )
        r_dup1 = SimpleNamespace(
            id="s-d1", task_id="t", show_name="C", show_path="/src/C1", season_path="/src/C1/Season 1",
            tmdb_id="3", season_number=1, status="airing", recognized_episodes_json="[1]",
            duplicate_episodes_json="[]", missing_episodes_json="[]",
            evidence_json=json.dumps({"directory_group": {"id": "dg-c", "requires_confirm": True}}),
            conflict_json="{}",
        )
        r_dup2 = SimpleNamespace(
            id="s-d2", task_id="t", show_name="C", show_path="/src/C2", season_path="/src/C2/Season 1",
            tmdb_id="3", season_number=1, status="airing", recognized_episodes_json="[2]",
            duplicate_episodes_json="[]", missing_episodes_json="[]",
            evidence_json=json.dumps({"directory_group": {"id": "dg-c", "requires_confirm": True}}),
            conflict_json="{}",
        )
        all_rows = [r_term, r_legacy, r_dup1, r_dup2]
        active = [r_dup1, r_dup2]
        w_recs, counts = consolidate_seasons_to_work_records(active, {"dg-c"})
        stats = compute_directory_reconciliation(
            all_rows, active, w_recs, counts,
            prev_summary={"discovered_show_dirs": 4, "skipped_empty_dirs": 1},
        )
        self.assertEqual(stats["discovered_show_dirs"], 4)
        self.assertEqual(stats["source_dir_count"], 4)
        self.assertEqual(stats["skipped_empty_dirs"], 1)
        self.assertEqual(stats["active_source_dir_count"], 2)
        self.assertEqual(stats["terminal_dir_count"], 2)
        self.assertEqual(stats["legacy_sidecar_dir_count"], 1)
        self.assertEqual(stats["merged_extra_dir_count"], 1)
        self.assertEqual(stats["review_merge_only_seasons"], 1)


if __name__ == "__main__":
    unittest.main()
