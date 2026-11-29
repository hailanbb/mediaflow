"""v2.5.94 专项验收与回归测试（复现 TMDB 253797《幸福伽菜子的快乐杀手生活》）：
1. 在「待复核清理 → 确认归档目标」选择 TMDB 当前显示名称并执行「确认并合并目录」时，自动将归档库唯一旧异名目录（幸福加奈子）原地重命名为标准剧名（幸福伽菜子），完整保留库内既有 Season 1；
2. 当剧季已进入「齐全可归档」且归档库仍为旧异名目录时，归档预检明示「异名目录对齐 · 整季移入」，归档执行先原子重命名归档库旧目录再移入 Season 2，使 S01 与 S02 共处同一标准目录，彻底根治双目录分裂；
3. 安全红线：归档库已存在 >=2 个同 TMDB ID 目录或未确认异名目录时严格拦截（有意共存除外），绝不静默新建第二个同 ID 目录。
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
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

_TMP_V2594_DATA = tempfile.mkdtemp(prefix="mf-test-v2594-")
atexit.register(shutil.rmtree, _TMP_V2594_DATA, True)
os.environ.update(
    MF_DATA_DIR=_TMP_V2594_DATA,
    MF_SOURCE_ROOT="/115/Library_incs/nas",
    MF_ARCHIVE_ROOT="/115/Library_incs/nas.finish",
    MF_LIBRARY_ROOT="/115/Library_incs/nas.finish",
    MF_AUTH_TOKEN="fixture",
)

import test_v2551_review_closure as f
from tests.test_archiver import _FakeCD2
from app.api import archive
from app.core.directory_governance import (
    build_directory_group_target_options,
    build_physical_dir_entry,
)
from app.core.directory_merge import (
    build_directory_merge_plan,
    execute_directory_merge,
)
from app.models.directory_group import DirectoryGroup
from app.models.metadata_cache import MetadataCache


class _FakeCD2WithRename(_FakeCD2):
    """在 _FakeCD2 基础上支持目录级 rename_file（模拟 115 / CloudDrive2 原地重命名文件夹）。"""

    def __init__(self, tree: dict[str, list[dict]]):
        super().__init__(tree)
        self.rename_calls: list[tuple[str, str]] = []

    async def rename_file(self, file_path: str, new_name: str):
        norm_old = file_path.rstrip("/")
        parent = posixpath.dirname(norm_old)
        clean_new = new_name.strip().strip("/")
        norm_new = f"{parent}/{clean_new}"
        self.rename_calls.append((norm_old, clean_new))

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


class TestV2594AliasArchiveRenameAndMerge(unittest.TestCase):
    setUp = f.DatabaseRegression.setUp
    tearDown = f.DatabaseRegression.tearDown

    def _fake_settings(self):
        return type("S", (), {
            "source_root": "/115/Library_incs/nas",
            "archive_root": "/115/Library_incs/nas.finish",
            "library_root": "/115/Library_incs/nas.finish",
            "enable_multi_dir_governance": True,
            "cd2_url": "http://mock:19798",
            "cd2_token": "tok",
            "mp_url": "",
            "mp_token": "",
        })()

    def test_01_merge_execute_renames_existing_alias_archive_dir_to_tmdb_canonical(self):
        """场景 1：点击「确认并合并目录」选择 TMDB 正名时，原地把归档库『幸福加奈子』改名为『幸福伽菜子』并保留 S01。"""
        src_cat = "/115/Library_incs/nas/电视剧/日本剧集"
        arc_cat = "/115/Library_incs/nas.finish/电视剧/日本剧集"
        src_show = f"{src_cat}/幸福伽菜子的快乐杀手生活 (2025) [tmdbid=253797]"
        old_arc_show = f"{arc_cat}/幸福加奈子的快乐杀手生活 (2025) [tmdbid=253797]"
        new_arc_show = f"{arc_cat}/幸福伽菜子的快乐杀手生活 (2025) [tmdbid=253797]"

        cd2 = _FakeCD2WithRename({
            "/115/Library_incs/nas": [{"name": "电视剧", "path": "/115/Library_incs/nas/电视剧", "isDirectory": True}],
            src_cat: [{"name": posixpath.basename(src_show), "path": src_show, "isDirectory": True, "id": "sid_src"}],
            src_show: [
                {"name": "Season 2", "path": f"{src_show}/Season 2", "isDirectory": True},
                {"name": "tvshow.nfo", "path": f"{src_show}/tvshow.nfo", "isDirectory": False, "size": 3664},
            ],
            f"{src_show}/Season 2": [
                {"name": f"幸福伽菜子的快乐杀手生活 - S02E0{ep}.mkv", "path": f"{src_show}/Season 2/幸福伽菜子的快乐杀手生活 - S02E0{ep}.mkv", "isDirectory": False, "size": 800000}
                for ep in range(1, 6)
            ],
            arc_cat: [{"name": posixpath.basename(old_arc_show), "path": old_arc_show, "isDirectory": True, "id": "sid_arc_old"}],
            old_arc_show: [
                {"name": "Season 1", "path": f"{old_arc_show}/Season 1", "isDirectory": True},
                {"name": "tvshow.nfo", "path": f"{old_arc_show}/tvshow.nfo", "isDirectory": False, "size": 2681},
            ],
            f"{old_arc_show}/Season 1": [
                {"name": f"幸福加奈子的快乐杀手生活 - S01E0{ep}.mp4", "path": f"{old_arc_show}/Season 1/幸福加奈子的快乐杀手生活 - S01E0{ep}.mp4", "isDirectory": False, "size": 700000}
                for ep in range(1, 7)
            ],
        })

        entries = [
            build_physical_dir_entry(
                side="source", category="cat:电视剧/日本剧集", show_path=src_show,
                tmdb_id="253797", stable_id="sid_src", seasons=[2], episodes_by_season={"2": [1, 2, 3, 4, 5]},
            ),
            build_physical_dir_entry(
                side="archive", category="cat:电视剧/日本剧集", show_path=old_arc_show,
                tmdb_id="253797", stable_id="sid_arc_old", seasons=[1], episodes_by_season={"1": [1, 2, 3, 4, 5, 6]},
            ),
        ]
        opts = build_directory_group_target_options(
            entries,
            category="cat:电视剧/日本剧集",
            tmdb_id="253797",
            tmdb_meta={"name": "幸福伽菜子的快乐杀手生活", "first_air_date": "2025-02-28"},
            source_root="/115/Library_incs/nas",
            archive_root="/115/Library_incs/nas.finish",
        )
        self.assertEqual(opts["suggested_target_path"], new_arc_show)

        mc = MetadataCache(
            cache_key="tmdb_tv:253797",
            source="tmdb",
            media_id="253797",
            payload_json=json.dumps({"name": "幸福伽菜子的快乐杀手生活", "original_name": "幸せカナコの殺し屋生活", "first_air_date": "2025-02-28"}, ensure_ascii=False),
        )
        rec = f.SeasonRecord(
            id="rec_253797_s2",
            task_id="t",
            show_name=posixpath.basename(src_show),
            show_path=src_show,
            season_path=f"{src_show}/Season 2",
            tmdb_id="253797",
            season_number=2,
            total_episodes=5,
            local_episode_count=5,
            recognized_episodes_json="[1,2,3,4,5]",
            status="archive_ready",
            archive_target_path=f"{old_arc_show}/Season 2",
            season_finished=True,
        )
        grp = DirectoryGroup(
            id="grp_253797",
            task_id="t",
            tmdb_id="253797",
            category_key="cat:电视剧/日本剧集",
            group_kind="alias_dir_confirm",
            title="同 ID 异名目录",
            status="pending_confirm",
            paths_json=json.dumps(entries, ensure_ascii=False),
            evidence_json="{}",
        )
        self.session.add_all([mc, rec, grp])
        self.session.commit()

        s_cfg = self._fake_settings()
        with patch("app.core.directory_merge.get_settings", return_value=s_cfg), \
             patch("app.core.directory_governance.get_settings", return_value=s_cfg):
            plan = f.immediate(build_directory_merge_plan(
                self.db, "t", "grp_253797",
                target_path=new_arc_show,
                all_seasons=True,
                smart_collision=True,
                cd2_client=cd2,
            ))
            self.assertTrue(plan["can_execute"], plan)
            self.assertFalse(plan["align_only"])
            self.assertIsNotNone(plan["archive_dir_rename"])
            self.assertEqual(plan["archive_dir_rename"]["old_path"], old_arc_show)
            self.assertEqual(plan["archive_dir_rename"]["new_path"], new_arc_show)

            exec_res = f.immediate(execute_directory_merge(
                self.db, "t", "grp_253797",
                plan_id=plan["plan_id"],
                cd2_client=cd2,
            ))
            self.assertTrue(exec_res["ok"], exec_res)
            self.assertIn("重命名对齐为「幸福伽菜子的快乐杀手生活 (2025) [tmdbid=253797]」", exec_res["message"])

        arc_cat_names = [x["name"] for x in cd2.entries[arc_cat]]
        self.assertEqual(arc_cat_names, ["幸福伽菜子的快乐杀手生活 (2025) [tmdbid=253797]"])
        self.assertEqual(len(cd2.entries[f"{new_arc_show}/Season 1"]), 6)
        self.assertEqual(grp.status, "confirmed")
        self.assertEqual(grp.confirmed_target_path, new_arc_show)
        self.assertEqual(rec.archive_target_path, f"{new_arc_show}/Season 2")

    def test_02_archive_preview_and_execute_auto_renames_alias_archive_without_splitting_seasons(self):
        """场景 2：剧季已进『齐全可归档』而归档库仍为旧名『幸福加奈子』时，归档自动先改名对齐再移入 S02，S01+S02 合一。"""
        src_cat = "/115/Library_incs/nas/电视剧/日本剧集"
        arc_cat = "/115/Library_incs/nas.finish/电视剧/日本剧集"
        src_show = f"{src_cat}/幸福伽菜子的快乐杀手生活 (2025) [tmdbid=253797]"
        old_arc_show = f"{arc_cat}/幸福加奈子的快乐杀手生活 (2025) [tmdbid=253797]"
        new_arc_show = f"{arc_cat}/幸福伽菜子的快乐杀手生活 (2025) [tmdbid=253797]"

        cd2 = _FakeCD2WithRename({
            src_cat: [{"name": posixpath.basename(src_show), "path": src_show, "isDirectory": True}],
            src_show: [
                {"name": "Season 2", "path": f"{src_show}/Season 2", "isDirectory": True},
                {"name": "logo.png", "path": f"{src_show}/logo.png", "isDirectory": False, "size": 89048},
                {"name": "tvshow.nfo", "path": f"{src_show}/tvshow.nfo", "isDirectory": False, "size": 3664},
            ],
            f"{src_show}/Season 2": [
                {"name": f"幸福伽菜子的快乐杀手生活 - S02E0{ep}.mkv", "path": f"{src_show}/Season 2/幸福伽菜子的快乐杀手生活 - S02E0{ep}.mkv", "isDirectory": False, "size": 850000}
                for ep in range(1, 6)
            ],
            arc_cat: [{"name": posixpath.basename(old_arc_show), "path": old_arc_show, "isDirectory": True, "id": "sid_arc_old"}],
            old_arc_show: [
                {"name": "Season 1", "path": f"{old_arc_show}/Season 1", "isDirectory": True},
                {"name": "tvshow.nfo", "path": f"{old_arc_show}/tvshow.nfo", "isDirectory": False, "size": 2681},
            ],
            f"{old_arc_show}/Season 1": [
                {"name": f"幸福加奈子的快乐杀手生活 - S01E0{ep}.mp4", "path": f"{old_arc_show}/Season 1/幸福加奈子的快乐杀手生活 - S01E0{ep}.mp4", "isDirectory": False, "size": 700000}
                for ep in range(1, 7)
            ],
        })
        async def _noop():
            return None
        cd2.close = _noop

        entries = [
            {"side": "source", "norm_path": src_show, "raw_name": posixpath.basename(src_show), "tmdb_id": "253797", "seasons": [2]},
            {"side": "archive", "norm_path": old_arc_show, "raw_name": posixpath.basename(old_arc_show), "tmdb_id": "253797", "seasons": [1]},
        ]
        grp = DirectoryGroup(
            id="grp_253797",
            task_id="t",
            tmdb_id="253797",
            category_key="cat:电视剧/日本剧集",
            group_kind="alias_dir_confirm",
            title="同 ID 异名目录",
            status="confirmed",
            confirmation_mode="use_archive_target",
            confirmed_target_path=new_arc_show,
            paths_json=json.dumps(entries, ensure_ascii=False),
        )
        rec = f.SeasonRecord(
            id="rec_253797_s2",
            task_id="t",
            show_name=posixpath.basename(src_show),
            show_path=src_show,
            season_path=f"{src_show}/Season 2",
            tmdb_id="253797",
            season_number=2,
            total_episodes=5,
            local_episode_count=5,
            recognized_episodes_json="[1,2,3,4,5]",
            status="archive_ready",
            archive_target_path=f"{new_arc_show}/Season 2",
            season_finished=True,
            evidence_json=json.dumps({"directory_group": {"id": "grp_253797", "status": "confirmed", "confirmation_mode": "use_archive_target", "confirmed_target_path": new_arc_show}}, ensure_ascii=False),
        )
        self.session.add_all([grp, rec])
        self.session.commit()

        s_cfg = self._fake_settings()
        with patch.object(archive, "get_settings", return_value=s_cfg), \
             patch("app.core.directory_governance.get_settings", return_value=s_cfg), \
             patch.object(archive, "CloudDrive2Client", return_value=cd2):
            prev = f.immediate(archive.preview_archive(archive.ArchivePreviewRequest(season_record_ids=["rec_253797_s2"]), self.db))
            self.assertTrue(prev["ok"], prev)
            it = prev["items"][0]
            self.assertTrue(it["executable"])
            self.assertEqual(it["mode_label"], "异名目录对齐 · 整季移入")
            self.assertEqual(it["archive_alias_rename"]["old_path"], old_arc_show)
            self.assertEqual(it["archive_alias_rename"]["new_path"], new_arc_show)
            self.assertTrue(it["summary_lines"][0].startswith("↻ 【异名归档目录自动对齐】"))

            exec_res = f.immediate(archive.execute_archive(
                archive._ArchiveRequest(season_record_ids=["rec_253797_s2"], plan_id=prev["plan_id"]),
                self.db,
            ))
            self.assertTrue(exec_res.ok, exec_res.message)
            self.assertEqual(exec_res.summary["archived"], 1)

        arc_cat_dirs = [x["name"] for x in cd2.entries[arc_cat] if x.get("isDirectory")]
        self.assertEqual(arc_cat_dirs, ["幸福伽菜子的快乐杀手生活 (2025) [tmdbid=253797]"])
        self.assertEqual(len(cd2.entries[f"{new_arc_show}/Season 1"]), 6)
        self.assertEqual(len(cd2.entries[f"{new_arc_show}/Season 2"]), 5)
        arc_root_names = {x["name"] for x in cd2.entries[new_arc_show]}
        self.assertIn("logo.png", arc_root_names)
        self.assertEqual(rec.status, "archived")
        self.assertEqual([x for x in cd2.entries.get(src_cat, []) if x["name"] == posixpath.basename(src_show)], [])

    def test_03_archive_blocks_multi_archive_dirs_ambiguity(self):
        """场景 3：若归档库已同时存在 >=2 个同 TMDB ID 目录，严格硬拦截防止继续写入加剧混乱。"""
        src_cat = "/115/Library_incs/nas/电视剧/日本剧集"
        arc_cat = "/115/Library_incs/nas.finish/电视剧/日本剧集"
        src_show = f"{src_cat}/幸福伽菜子的快乐杀手生活 (2025) [tmdbid=253797]"
        arc_a = f"{arc_cat}/幸福加奈子的快乐杀手生活 (2025) [tmdbid=253797]"
        arc_b = f"{arc_cat}/幸福伽菜子的快乐杀手生活 (2025) [tmdbid=253797]"

        cd2 = _FakeCD2WithRename({
            src_show: [{"name": "Season 2", "path": f"{src_show}/Season 2", "isDirectory": True}],
            f"{src_show}/Season 2": [{"name": "S02E01.mkv", "path": f"{src_show}/Season 2/S02E01.mkv", "isDirectory": False, "size": 500}],
            arc_cat: [
                {"name": posixpath.basename(arc_a), "path": arc_a, "isDirectory": True},
                {"name": posixpath.basename(arc_b), "path": arc_b, "isDirectory": True},
            ],
            arc_a: [],
            arc_b: [],
        })
        async def _noop():
            return None
        cd2.close = _noop

        rec = f.SeasonRecord(
            id="rec_multi_arc",
            task_id="t",
            show_name=posixpath.basename(src_show),
            show_path=src_show,
            season_path=f"{src_show}/Season 2",
            tmdb_id="253797",
            season_number=2,
            total_episodes=1,
            local_episode_count=1,
            recognized_episodes_json="[1]",
            status="archive_ready",
            archive_target_path=f"{arc_b}/Season 2",
            season_finished=True,
        )
        self.session.add(rec)
        self.session.commit()

        s_cfg = self._fake_settings()
        with patch.object(archive, "get_settings", return_value=s_cfg), \
             patch("app.core.directory_governance.get_settings", return_value=s_cfg), \
             patch.object(archive, "CloudDrive2Client", return_value=cd2):
            prev = f.immediate(archive.preview_archive(archive.ArchivePreviewRequest(season_record_ids=["rec_multi_arc"]), self.db))
            self.assertFalse(prev["ok"])
            self.assertIn("多个同 TMDB ID (253797) 目录", prev["items"][0]["block_reason"])


if __name__ == "__main__":
    unittest.main()
