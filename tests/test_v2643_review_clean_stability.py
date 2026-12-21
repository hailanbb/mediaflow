"""MediaFlow v2.6.43 待复核清理反复暂缓根治与对象对齐闭环全场景离线验收测试.

覆盖《MediaFlow待复核清理反复暂缓问题核查与解决方案-v2.6.42-2026-12-21.md》全部验收门槛：
1. 16 组主测试（01-16）与 2 组补充验证（04+滞留旧路径 NFO、15 物理对象标记验证零误删）；
2. 六组 128 种 (1) 交换 × 正倒序组合真实模拟删除，逐一断言仅删 B 组、A1..A10 全部留存；
3. 同分候选乱序、多完整组同分确定性排序；
4. 明确手选非推荐版本与同组保留两份不回退默认推荐且合理保留待复核状态；
5. 缺 ID/重复 ID/字段忽有忽无、连载/临时写入/总集数/旧计划结构与规则版本拦截；
6. 只读 POST /api/archive/clean-check 零删除且不流转状态；
7. 写前易变同名组首删复核、目标已不在不计成功不级联删附件、并发写入即时停机与诚实部分执行回执；
8. 推荐批处理复用同一校验标准并拒绝缺少新结构版本的旧批次计划。
"""

from __future__ import annotations

import copy
import json
import os
import posixpath
import random
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_TEMP_DIR = tempfile.TemporaryDirectory(prefix="mf-v2643-clean-")
os.environ.update(
    MEDIAFLOW_ISOLATED_TEST="1",
    MF_DATA_DIR=_TEMP_DIR.name,
    MF_SOURCE_ROOT="/115/Library_incs/nas/电视剧/欧美剧集",
    MF_ARCHIVE_ROOT="/115/Library_incs/nas.finish/电视剧/欧美剧集",
    MF_LIBRARY_ROOT="/115/Library_incs/nas.finish/电视剧/欧美剧集",
    MF_CD2_URL="",
    MF_CD2_TOKEN="",
    MF_MP_URL="",
    MF_MP_TOKEN="",
    MF_TMDB_API_KEY="",
)

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

import app.models  # noqa: F401
from app.api import archive
from app.core.review_engine import (
    CLEAN_PLAN_SCHEMA_VERSION,
    REVIEW_RULES_VERSION,
    generate_review_clean_plan,
    verify_confirmed_clean_plan,
)
from app.database import Base
from app.models.operation import OperationLog
from app.models.season import SeasonRecord
from app.models.task import Task
from test_v2551_review_closure import ImmediateDB

SHOW_ROOT = "/115/Library_incs/nas/电视剧/欧美剧集/小镇杀机 (2024) [tmdbid=241549]"
SEASON_PATH = f"{SHOW_ROOT}/Season 2"
ARCHIVE_PATH = "/115/Library_incs/nas.finish/电视剧/欧美剧集/小镇杀机 (2024) [tmdbid=241549]/Season 2"
DUP_EPS = (2, 3, 4, 5, 6, 10)
DEFAULT_SIZE = 1_073_741_824
DEFAULT_MOD = "2026-12-21T11:30:00"


def _make_entry(
    name: str,
    file_id: str,
    *,
    size: int = DEFAULT_SIZE,
    modified: str = DEFAULT_MOD,
    phys_tag: str = "",
) -> dict:
    item = {
        "id": file_id,
        "name": name,
        "path": f"{SEASON_PATH}/{name}",
        "size": size,
        "modified": modified,
        "isDirectory": False,
    }
    if phys_tag:
        item["_phys_tag"] = phys_tag
    return item


def _build_demo_s02_files(*, include_b2_nfo: bool = False) -> list[dict]:
    files: list[dict] = []
    for ep in range(1, 11):
        base_name = f"Demo.S02E{ep:02d}.1080p.WEB-DL.AVC-CHDWEB.mkv"
        files.append(_make_entry(base_name, f"A{ep}", phys_tag=f"PHYS_A{ep}"))
        if ep in DUP_EPS:
            dup_name = f"Demo.S02E{ep:02d}.1080p.WEB-DL.AVC-CHDWEB(1).mkv"
            files.append(_make_entry(dup_name, f"B{ep}", phys_tag=f"PHYS_B{ep}"))
    if include_b2_nfo:
        files.append(_make_entry("Demo.S02E02.1080p.WEB-DL.AVC-CHDWEB(1).nfo", "NFO_B2", size=2048, phys_tag="PHYS_NFO_B2"))
    return files


def _swap_ep_names(files: list[dict], ep: int) -> list[dict]:
    out = [dict(f) for f in files]
    n_plain = f"Demo.S02E{ep:02d}.1080p.WEB-DL.AVC-CHDWEB.mkv"
    n_dup = f"Demo.S02E{ep:02d}.1080p.WEB-DL.AVC-CHDWEB(1).mkv"
    i_plain = next(i for i, f in enumerate(out) if f["name"] == n_plain)
    i_dup = next(i for i, f in enumerate(out) if f["name"] == n_dup)
    out[i_plain]["name"], out[i_dup]["name"] = n_dup, n_plain
    out[i_plain]["path"], out[i_dup]["path"] = f"{SEASON_PATH}/{n_dup}", f"{SEASON_PATH}/{n_plain}"
    return out


class _ScriptedCD2:
    """支持分阶段快照、写前注入、模拟物理对象追踪与删除计数校验的离线模拟 CD2。"""

    def __init__(
        self,
        initial_files: list[dict],
        *,
        on_list_hook=None,
        on_delete_hook=None,
    ):
        self.files = [dict(f) for f in initial_files]
        self.on_list_hook = on_list_hook
        self.on_delete_hook = on_delete_hook
        self.list_calls = 0
        self.delete_calls: list[dict] = []

    def set_files(self, new_files: list[dict]) -> None:
        self.files = [dict(f) for f in new_files]

    async def list_files(self, path: str, force_refresh: bool = False) -> list[dict]:
        self.list_calls += 1
        if self.on_list_hook is not None:
            self.on_list_hook(self, self.list_calls, path)
        if path.rstrip("/") != SEASON_PATH.rstrip("/"):
            return []
        # 仅对外暴露真实 CD2 字段（隐藏仅测试可见的 _phys_tag）
        return [{k: v for k, v in f.items() if not k.startswith("_")} for f in self.files]

    async def delete_file(self, path: str) -> dict:
        if self.on_delete_hook is not None:
            hook_res = self.on_delete_hook(self, path)
            if hook_res is not None:
                return hook_res
        hit = next((f for f in self.files if f["path"] == path), None)
        if hit is None:
            return {"success": False, "errorMessage": "not found"}
        self.files.remove(hit)
        self.delete_calls.append({
            "path": path,
            "id": hit.get("id", ""),
            "phys_tag": hit.get("_phys_tag", ""),
        })
        return {"success": True}

    async def close(self) -> None:
        return None


class ReviewCleanStabilityV2643Tests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self.session = Session(self.engine, expire_on_commit=False)
        self.db = ImmediateDB(self.session)
        self.addCleanup(self.engine.dispose)
        self.addCleanup(self.session.close)

    def _seed_record(self, rec_id: str = "rec_s02", *, status: str = "review_needed", season_finished: bool = True) -> SeasonRecord:
        if self.session.get(Task, "task_s02") is None:
            self.session.add(Task(id="task_s02", name="欧美剧初检", source_path="/115/Library_incs/nas/电视剧/欧美剧集", status="completed"))
        rec = SeasonRecord(
            id=rec_id,
            task_id="task_s02",
            tmdb_id="241549",
            show_name="小镇杀机",
            show_path=SHOW_ROOT,
            season_number=2,
            season_path=SEASON_PATH,
            archive_target_path=ARCHIVE_PATH,
            status=status,
            total_episodes=10,
            season_finished=season_finished,
            local_episode_count=16,
            recognized_episodes_json=json.dumps(list(range(1, 11))),
            duplicate_episodes_json=json.dumps(list(DUP_EPS)),
            missing_episodes_json="[]",
            evidence_json="{}",
        )
        self.session.add(rec)
        self.session.commit()
        return rec

    async def _preview_and_execute(
        self,
        initial_files: list[dict],
        mutate_after_preview=None,
        *,
        manual_overrides: dict | None = None,
        binding_enabled: bool = True,
        rec_id: str = "rec_s02",
    ):
        rec = self._seed_record(rec_id=rec_id)
        cd2 = _ScriptedCD2(initial_files)
        fake_settings = SimpleNamespace(
            source_root="/115/Library_incs/nas/电视剧/欧美剧集",
            archive_root="/115/Library_incs/nas.finish/电视剧/欧美剧集",
            mp_url="",
            mp_token="",
            clean_object_binding_enabled=binding_enabled,
        )
        req_prev = archive._ArchiveRequest(
            season_record_ids=[rec.id],
            strategy="consistency_first",
            manual_keep_overrides={rec.id: manual_overrides} if manual_overrides else None,
        )
        with patch.object(archive, "CloudDrive2Client", return_value=cd2), \
             patch.object(archive, "get_settings", return_value=fake_settings):
            prev_resp = await archive.clean_duplicates_preview(req_prev, self.db)
            prev = prev_resp.previews[0]
            if mutate_after_preview is not None:
                mutate_after_preview(cd2, prev, rec)
            if not prev.plan_id:
                return prev, None, cd2, rec
            res = await archive.clean_duplicates(
                archive._ArchiveRequest(season_record_ids=[rec.id], plan_id=prev.plan_id),
                self.db,
            )
        return prev, res, cd2, rec

    # ── 1. 16 组主测试 + 2 组补充验证 ─────────────────────────────────────────

    async def test_case01_no_change_succeeds(self):
        prev, res, cd2, rec = await self._preview_and_execute(_build_demo_s02_files(), rec_id="r01")
        self.assertTrue(prev.can_clean)
        self.assertEqual(prev.to_delete_video_count, 6)
        self.assertEqual(prev.to_delete_companion_count, 0)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.deleted_videos, 6)
        self.assertEqual({d["id"] for d in cd2.delete_calls}, {f"B{ep}" for ep in DUP_EPS})
        self.assertEqual({f["id"] for f in cd2.files}, {f"A{ep}" for ep in range(1, 11)})
        self.assertEqual(rec.status, "archive_ready")

    async def test_case02_reversed_order_succeeds(self):
        prev, res, cd2, rec = await self._preview_and_execute(
            _build_demo_s02_files(),
            mutate_after_preview=lambda cd2, *_: cd2.set_files(list(reversed(cd2.files))),
            rec_id="r02",
        )
        self.assertTrue(res.ok, res.message)
        self.assertEqual(len(cd2.delete_calls), 6)
        self.assertEqual({f["id"] for f in cd2.files}, {f"A{ep}" for ep in range(1, 11)})

    async def test_case03_e02_suffix_swap_binds_stable_id_and_rollback_switch_blocks(self):
        # 3A. 默认开启对象绑定：A2 留在新路径，B2 在新路径被安全删除，且不误标为人工覆盖
        _, res, cd2, rec = await self._preview_and_execute(
            _build_demo_s02_files(),
            mutate_after_preview=lambda cd2, *_: cd2.set_files(_swap_ep_names(cd2.files, 2)),
            binding_enabled=True,
            rec_id="r03a",
        )
        self.assertTrue(res.ok, res.message)
        self.assertEqual({d["id"] for d in cd2.delete_calls}, {f"B{ep}" for ep in DUP_EPS})
        b2_del = next(d for d in cd2.delete_calls if d["id"] == "B2")
        self.assertEqual(posixpath.basename(b2_del["path"]), "Demo.S02E02.1080p.WEB-DL.AVC-CHDWEB.mkv")
        self.assertEqual({f["id"] for f in cd2.files}, {f"A{ep}" for ep in range(1, 11)})
        self.assertEqual(rec.status, "archive_ready")
        clean_logs = list(self.session.scalars(select(OperationLog).where(OperationLog.season_record_id == "r03a", OperationLog.action == "clean_duplicate")).all())
        self.assertEqual(len(clean_logs), 1)
        log_detail = json.loads(clean_logs[0].detail_json)
        self.assertFalse(log_detail["has_manual_override"])
        self.assertTrue(log_detail["bound_from_confirmed_plan"])

        # 3B. 关闭独立开关：立即安全回退拦截并返回 selection_flipped + duplicate_suffix_swap 逐集诊断
        prev_off, res_off, cd2_off, rec_off = await self._preview_and_execute(
            _build_demo_s02_files(),
            mutate_after_preview=lambda cd2, *_: cd2.set_files(_swap_ep_names(cd2.files, 2)),
            binding_enabled=False,
            rec_id="r03b",
        )
        self.assertFalse(res_off.ok)
        self.assertEqual(res_off.outcome, "skipped")
        self.assertEqual(res_off.reason_code, "selection_flipped")
        self.assertEqual(res_off.stage, "before_delete")
        self.assertEqual(res_off.deleted_videos, 0)
        self.assertEqual(len(cd2_off.delete_calls), 0)
        self.assertEqual(rec_off.status, "review_needed")
        a2_ch = next(ch for ch in res_off.changes if ch["object_label"] == "A2")
        self.assertEqual(a2_ch["confirmed_role"], "keep")
        self.assertEqual(a2_ch["recomputed_role"], "delete")
        self.assertEqual(a2_ch["flip_basis"], "duplicate_suffix_swap")
        # 核验单独记录 clean_diagnostic 且不含原始 plan_id 与完整路径
        diag_logs = list(self.session.scalars(select(OperationLog).where(OperationLog.season_record_id == "r03b", OperationLog.action == "clean_diagnostic")).all())
        self.assertEqual(len(diag_logs), 1)
        self.assertNotIn(prev_off.plan_id, diag_logs[0].detail_json)
        self.assertNotIn(SEASON_PATH, diag_logs[0].detail_json)

    async def test_case04_manual_keep_and_supplementary_stale_nfo_blocks(self):
        gid_e02 = "ep:2|seg:none|kind:regular|ver:standard"
        # 4A. 无附件时手选 A2 + 交换 -> 成功保留 A2、删除 B2
        _, res, cd2, _ = await self._preview_and_execute(
            _build_demo_s02_files(),
            mutate_after_preview=lambda cd2, *_: cd2.set_files(_swap_ep_names(cd2.files, 2)),
            manual_overrides={gid_e02: ["A2"]},
            rec_id="r04a",
        )
        self.assertTrue(res.ok, res.message)
        self.assertEqual({f["id"] for f in cd2.files}, {f"A{ep}" for ep in range(1, 11)})

        # 4B 补充验证：B2 的 NFO 仍留在旧路径 Foo(1).nfo，A2/B2 交换后该 NFO 改挂 A2 -> 必须 attachment_changed 零删除
        _, res_nfo, cd2_nfo, rec_nfo = await self._preview_and_execute(
            _build_demo_s02_files(include_b2_nfo=True),
            mutate_after_preview=lambda cd2, *_: cd2.set_files(_swap_ep_names(cd2.files, 2)),
            manual_overrides={gid_e02: ["A2"]},
            rec_id="r04b",
        )
        self.assertFalse(res_nfo.ok)
        self.assertEqual(res_nfo.reason_code, "attachment_changed")
        self.assertEqual(len(cd2_nfo.delete_calls), 0)
        self.assertEqual(rec_nfo.status, "review_needed")
        self.assertTrue(any(ch["kind"] == "companion" and ch["episodes"] == [2] for ch in res_nfo.changes))

    async def test_case05_missing_id_retries_once_and_blocks_if_still_empty(self):
        def _drop_a2_id(cd2, *_):
            for f in cd2.files:
                if f["id"] == "A2":
                    f["id"] = ""

        _, res, cd2, _ = await self._preview_and_execute(_build_demo_s02_files(), mutate_after_preview=_drop_a2_id, rec_id="r05")
        self.assertFalse(res.ok)
        self.assertEqual(res.reason_code, "identity_unverified")
        self.assertEqual(len(cd2.delete_calls), 0)
        # 确认做了一次有限的只读复查（1次预览 + 1次初查 + 1次复查 = 3次 list_files）
        self.assertEqual(cd2.list_calls, 3)
        self.assertTrue(any("id" in ch.get("missing_fields", []) and ch["episodes"] == [2] for ch in res.changes))

    async def test_case06_missing_modified_blocks_metadata_incomplete(self):
        def _drop_a2_mod(cd2, *_):
            for f in cd2.files:
                if f["id"] == "A2":
                    f["modified"] = ""

        _, res, cd2, _ = await self._preview_and_execute(_build_demo_s02_files(), mutate_after_preview=_drop_a2_mod, rec_id="r06")
        self.assertFalse(res.ok)
        self.assertEqual(res.reason_code, "metadata_incomplete")
        self.assertEqual(len(cd2.delete_calls), 0)
        self.assertEqual(cd2.list_calls, 3)
        self.assertTrue(any("modified" in ch.get("missing_fields", []) and ch["episodes"] == [2] for ch in res.changes))

    async def test_case07_modified_plus_1s_blocks_object_changed(self):
        def _bump_mod(cd2, *_):
            for f in cd2.files:
                if f["id"] == "A2":
                    f["modified"] = "2026-12-21T11:30:01"

        _, res, cd2, _ = await self._preview_and_execute(_build_demo_s02_files(), mutate_after_preview=_bump_mod, rec_id="r07")
        self.assertFalse(res.ok)
        self.assertEqual(res.reason_code, "object_changed")
        self.assertEqual(len(cd2.delete_calls), 0)
        self.assertTrue(any("modified" in ch["changed_fields"] and ch["episodes"] == [2] for ch in res.changes))

    async def test_case08_e01_size_plus_1b_blocks_object_changed(self):
        def _bump_e01(cd2, *_):
            for f in cd2.files:
                if f["id"] == "A1":
                    f["size"] += 1

        _, res, cd2, _ = await self._preview_and_execute(_build_demo_s02_files(), mutate_after_preview=_bump_e01, rec_id="r08")
        self.assertFalse(res.ok)
        self.assertEqual(res.reason_code, "object_changed")
        self.assertEqual(len(cd2.delete_calls), 0)
        self.assertTrue(any("size" in ch["changed_fields"] and ch["episodes"] == [1] for ch in res.changes))

    async def test_case09_b2_replaced_id_same_path_blocks_object_changed(self):
        def _replace_b2(cd2, *_):
            for f in cd2.files:
                if f["id"] == "B2":
                    f["id"] = "B2_REPLACED"

        _, res, cd2, _ = await self._preview_and_execute(_build_demo_s02_files(), mutate_after_preview=_replace_b2, rec_id="r09")
        self.assertFalse(res.ok)
        self.assertEqual(res.reason_code, "object_changed")
        self.assertEqual(len(cd2.delete_calls), 0)
        self.assertTrue(any("id" in ch["changed_fields"] and ch["episodes"] == [2] for ch in res.changes))

    async def test_case10_e03_added_third_video_blocks_object_changed(self):
        def _add_e03(cd2, *_):
            cd2.files.append(_make_entry("Demo.S02E03.1080p.WEB-DL.AVC-CHDWEB(2).mkv", "C3"))

        _, res, cd2, _ = await self._preview_and_execute(_build_demo_s02_files(), mutate_after_preview=_add_e03, rec_id="r10")
        self.assertFalse(res.ok)
        self.assertEqual(res.reason_code, "object_changed")
        self.assertEqual(len(cd2.delete_calls), 0)
        self.assertTrue(any("added" in ch["changed_fields"] and ch["episodes"] == [3] for ch in res.changes))

    async def test_case11_b2_nfo_disappeared_blocks_attachment_changed(self):
        def _drop_nfo(cd2, *_):
            cd2.files = [f for f in cd2.files if f["id"] != "NFO_B2"]

        _, res, cd2, _ = await self._preview_and_execute(_build_demo_s02_files(include_b2_nfo=True), mutate_after_preview=_drop_nfo, rec_id="r11")
        self.assertFalse(res.ok)
        self.assertEqual(res.reason_code, "attachment_changed")
        self.assertEqual(len(cd2.delete_calls), 0)

    async def test_case12_b2_nfo_size_plus_1b_blocks_attachment_changed(self):
        def _grow_nfo(cd2, *_):
            for f in cd2.files:
                if f["id"] == "NFO_B2":
                    f["size"] += 1

        _, res, cd2, _ = await self._preview_and_execute(_build_demo_s02_files(include_b2_nfo=True), mutate_after_preview=_grow_nfo, rec_id="r12")
        self.assertFalse(res.ok)
        self.assertEqual(res.reason_code, "attachment_changed")
        self.assertEqual(len(cd2.delete_calls), 0)

    async def test_case13_added_independent_subtitle_preserved_and_clean_succeeds(self):
        def _add_srt(cd2, *_):
            cd2.files.append(_make_entry("Demo.S02E02.1080p.WEB-DL.AVC-CHDWEB.zh.srt", "SUB_E02", size=50_000))

        _, res, cd2, _ = await self._preview_and_execute(_build_demo_s02_files(), mutate_after_preview=_add_srt, rec_id="r13")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(len(cd2.delete_calls), 6)
        self.assertEqual(len(cd2.files), 11)
        self.assertTrue(any(f["id"] == "SUB_E02" for f in cd2.files))

    async def test_case14_equal_score_non_suffix_tie_order_independent(self):
        files = _build_demo_s02_files()
        files = [f for f in files if f["id"] not in ("A2", "B2")]
        files.append(_make_entry("Alpha.S02E02.1080p.WEB-DL.AVC-CHDWEB.mkv", "A2"))
        files.append(_make_entry("Beta.S02E02.1080p.WEB-DL.AVC-CHDWEB.mkv", "B2"))

        prev, res, cd2, _ = await self._preview_and_execute(
            files,
            mutate_after_preview=lambda cd2, *_: cd2.set_files(list(reversed(cd2.files))),
            rec_id="r14",
        )
        self.assertTrue(prev.can_clean)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(len(cd2.delete_calls), 6)
        self.assertIn("A2", {f["id"] for f in cd2.files})
        self.assertNotIn("B2", {f["id"] for f in cd2.files})

    async def test_case15_and_case16_missing_id_same_basename_never_deletes(self):
        for case_tag, b2_extra_bytes in (("r15", 0), ("r16", 50)):
            files = _build_demo_s02_files()
            for f in files:
                if f["id"] == "A2":
                    f["id"] = ""
                elif f["id"] == "B2":
                    f["id"] = ""
                    f["size"] += b2_extra_bytes
            prev, res, cd2, _ = await self._preview_and_execute(
                files,
                mutate_after_preview=lambda cd2, *_: cd2.set_files(_swap_ep_names(cd2.files, 2)),
                rec_id=case_tag,
            )
            self.assertFalse(prev.can_clean, f"{case_tag} 缺 ID 同名副本必须禁止自动删除")
            self.assertTrue(prev.identity_unverified)
            self.assertEqual(prev.reason_code, "identity_unverified")
            self.assertEqual(prev.plan_id, "")
            self.assertEqual(len(cd2.delete_calls), 0)
            self.assertEqual({f["_phys_tag"] for f in cd2.files if f["_phys_tag"] in ("PHYS_A2", "PHYS_B2")}, {"PHYS_A2", "PHYS_B2"})
            # 仍可稳定展示 E02 决策组
            self.assertTrue(any(dg["episodes"] == [2] and dg["identity_unverified"] for dg in prev.decision_groups))

    # ── 2. 128 组真实模拟删除矩阵 ─────────────────────────────────────────────

    async def test_128_swap_and_order_permutations_real_simulated_deletions(self):
        base_files = _build_demo_s02_files()
        expected_keep = {f"A{ep}" for ep in range(1, 11)}
        expected_del = {f"B{ep}" for ep in DUP_EPS}
        fake_settings = SimpleNamespace(
            source_root="/115/Library_incs/nas/电视剧/欧美剧集",
            archive_root="/115/Library_incs/nas.finish/电视剧/欧美剧集",
            mp_url="",
            mp_token="",
            clean_object_binding_enabled=True,
        )

        passed = 0
        for mask in range(64):
            for reverse_order in (False, True):
                rec_id = f"perm_{mask}_{int(reverse_order)}"
                rec = self._seed_record(rec_id=rec_id)
                cd2 = _ScriptedCD2(base_files)
                with patch.object(archive, "CloudDrive2Client", return_value=cd2), \
                     patch.object(archive, "get_settings", return_value=fake_settings):
                    prev = (await archive.clean_duplicates_preview(
                        archive._ArchiveRequest(season_record_ids=[rec.id], strategy="consistency_first"),
                        self.db,
                    )).previews[0]
                    mutated = [dict(f) for f in base_files]
                    for bit_idx, ep in enumerate(DUP_EPS):
                        if mask & (1 << bit_idx):
                            mutated = _swap_ep_names(mutated, ep)
                    if reverse_order:
                        mutated = list(reversed(mutated))
                    cd2.set_files(mutated)
                    res = await archive.clean_duplicates(
                        archive._ArchiveRequest(season_record_ids=[rec.id], plan_id=prev.plan_id),
                        self.db,
                    )
                self.assertTrue(res.ok, f"mask={mask} rev={reverse_order} failed: {res.message}")
                self.assertEqual(res.deleted_videos, 6)
                self.assertEqual({d["id"] for d in cd2.delete_calls}, expected_del)
                self.assertEqual({f["id"] for f in cd2.files}, expected_keep)
                self.assertEqual(rec.status, "archive_ready")
                passed += 1
        self.assertEqual(passed, 128)

    # ── 3. 随机乱序 & 多完整组同分确定性排序 ───────────────────────────────────

    def test_random_shuffle_and_tied_complete_groups_are_deterministic(self):
        files_two_complete = [
            _make_entry(f"Alpha.S02E{ep:02d}.1080p.WEB-DL.AVC-GrpA.mkv", f"GA_{ep}") for ep in range(1, 5)
        ] + [
            _make_entry(f"Beta.S02E{ep:02d}.1080p.WEB-DL.AVC-GrpB.mkv", f"GB_{ep}") for ep in range(1, 5)
        ]
        baseline = generate_review_clean_plan(files_two_complete, season_number=2, total_episodes=4)
        base_keep = [k["file_id"] for k in baseline["to_keep"]]
        base_del = [d["file_id"] for d in baseline["to_delete"]]
        rng = random.Random(20261221)
        for _ in range(25):
            shuffled = list(files_two_complete)
            rng.shuffle(shuffled)
            cur = generate_review_clean_plan(shuffled, season_number=2, total_episodes=4)
            self.assertEqual([k["file_id"] for k in cur["to_keep"]], base_keep)
            self.assertEqual([d["file_id"] for d in cur["to_delete"]], base_del)

    # ── 4. 手选非推荐版本 & 同组保留两份 ────────────────────────────────────────

    async def test_manual_non_recommended_and_keep_both_preserved(self):
        gid_e02 = "ep:2|seg:none|kind:regular|ver:standard"
        # 4.1 明确手选非推荐版本 B2，即使 E02 发生 (1) 交换也绝不回退到默认推荐 A2
        _, res_b2, cd2_b2, _ = await self._preview_and_execute(
            _build_demo_s02_files(),
            mutate_after_preview=lambda cd2, *_: cd2.set_files(_swap_ep_names(cd2.files, 2)),
            manual_overrides={gid_e02: ["B2"]},
            rec_id="man_b2",
        )
        self.assertTrue(res_b2.ok, res_b2.message)
        self.assertIn("B2", {f["id"] for f in cd2_b2.files})
        self.assertNotIn("A2", {f["id"] for f in cd2_b2.files})

        # 4.2 同组明确保留两份 (A2 + B2)，删除其余 5 集副本 -> A2/B2 均留存，季仍留在 review_needed 不越级归档
        _, res_both, cd2_both, rec_both = await self._preview_and_execute(
            _build_demo_s02_files(),
            mutate_after_preview=lambda cd2, *_: cd2.set_files(_swap_ep_names(cd2.files, 3)),
            manual_overrides={gid_e02: ["A2", "B2"]},
            rec_id="man_both",
        )
        self.assertTrue(res_both.ok, res_both.message)
        self.assertEqual(res_both.deleted_videos, 5)
        kept_ids = {f["id"] for f in cd2_both.files}
        self.assertTrue({"A2", "B2"}.issubset(kept_ids))
        self.assertEqual(rec_both.status, "review_needed")

    # ── 5. 重复 ID / 临时写入 / 连载保护变化 / 旧版结构拒绝 ─────────────────────

    async def test_duplicate_id_temp_write_airing_and_old_schema_blocked(self):
        # 5.1 重复 ID
        dup_id_files = _build_demo_s02_files()
        for f in dup_id_files:
            if f["id"] == "B2":
                f["id"] = "A2"
        prev_dup, _, cd2_dup, _ = await self._preview_and_execute(dup_id_files, rec_id="dup_id")
        self.assertFalse(prev_dup.can_clean)
        self.assertEqual(prev_dup.reason_code, "identity_unverified")
        self.assertEqual(len(cd2_dup.delete_calls), 0)

        # 5.2 临时写入文件出现
        _, res_tmp, cd2_tmp, _ = await self._preview_and_execute(
            _build_demo_s02_files(),
            mutate_after_preview=lambda cd2, *_: cd2.files.append(_make_entry("Demo.S02E05.1080p.mkv.downloading", "TMP5", size=4096)),
            rec_id="tmp_wr",
        )
        self.assertFalse(res_tmp.ok)
        self.assertEqual(res_tmp.reason_code, "protection_changed")
        self.assertEqual(len(cd2_tmp.delete_calls), 0)

        # 5.3 旧结构计划（缺少 plan_schema_version / confirmed_objects）被直接拒绝
        rec_old = self._seed_record(rec_id="old_schema")
        cd2_old = _ScriptedCD2(_build_demo_s02_files())
        with patch.object(archive, "CloudDrive2Client", return_value=cd2_old):
            prev_old = (await archive.clean_duplicates_preview(archive._ArchiveRequest(season_record_ids=[rec_old.id]), self.db)).previews[0]
            self.assertTrue(prev_old.plan_id)
            stored = await archive.media_plans.load_plan(self.db, prev_old.plan_id, "clean_preview")
            stored.pop("plan_schema_version", None)
            stored.pop("confirmed_objects", None)
            with patch.object(archive.media_plans, "load_plan", return_value=stored):
                res_old = await archive.clean_duplicates(archive._ArchiveRequest(season_record_ids=[rec_old.id], plan_id=prev_old.plan_id), self.db)
        self.assertFalse(res_old.ok)
        self.assertEqual(res_old.reason_code, "plan_expired")
        self.assertEqual(len(cd2_old.delete_calls), 0)

        # 5.4 连载保护变化（预览时非连载，执行前变为 airing）
        def _turn_airing(_cd2, _prev, rec_row):
            rec_row.status = "airing"
            rec_row.season_finished = False
            self.session.commit()

        _, res_air, cd2_air, _ = await self._preview_and_execute(_build_demo_s02_files(), mutate_after_preview=_turn_airing, rec_id="air_chg")
        self.assertFalse(res_air.ok)
        self.assertEqual(res_air.reason_code, "protection_changed")
        self.assertEqual(len(cd2_air.delete_calls), 0)

    # ── 6. 只读 POST /api/archive/clean-check 零删除且不改状态 ──────────────────

    async def test_clean_check_endpoint_is_strictly_readonly(self):
        rec = self._seed_record(rec_id="chk_ro")
        cd2 = _ScriptedCD2(_build_demo_s02_files())
        with patch.object(archive, "CloudDrive2Client", return_value=cd2):
            prev = (await archive.clean_duplicates_preview(archive._ArchiveRequest(season_record_ids=[rec.id]), self.db)).previews[0]
            # 稳定状态核对
            ok_chk = await archive.clean_duplicates_check(
                archive.CleanCheckRequest(plan_id=prev.plan_id, season_record_id=rec.id),
                self.db,
            )
            self.assertTrue(ok_chk.ok)
            self.assertEqual(ok_chk.outcome, "verified")
            self.assertEqual(ok_chk.stage, "check_only")
            self.assertEqual(ok_chk.deleted_videos, 0)
            self.assertEqual(len(cd2.delete_calls), 0)
            self.assertEqual(rec.status, "review_needed")

            # 注入 E01 大小变化 -> clean-check 返回逐集差异且仍零删除
            cd2.files[0]["size"] += 1
            diff_chk = await archive.clean_duplicates_check(
                archive.CleanCheckRequest(plan_id=prev.plan_id, season_record_id=rec.id),
                self.db,
            )
            self.assertFalse(diff_chk.ok)
            self.assertEqual(diff_chk.reason_code, "object_changed")
            self.assertEqual(diff_chk.deleted_videos, 0)
            self.assertEqual(len(cd2.delete_calls), 0)
            self.assertEqual(rec.status, "review_needed")

    # ── 7. 写前首删复核、目标消失不计成功与并发写入停机部分回执 ──────────────────

    async def test_prewrite_recheck_target_missing_and_midwrite_halt_honest_receipt(self):
        # 7A. 预检通过后、第一次调用 delete_file 前 E02 再次交换 (1) -> 写前复核解析 B2 新路径，A2 完整留存
        rec_a = self._seed_record(rec_id="prew_swap")
        swapped_before_write = {"done": False}

        def _swap_right_after_precheck(cd2_inst, call_no, _path):
            # 第1次=preview，第2次=execute precheck，第3次=首次易变组写前复核（就在此时交换！）
            if call_no == 3 and not swapped_before_write["done"]:
                swapped_before_write["done"] = True
                cd2_inst.set_files(_swap_ep_names(cd2_inst.files, 2))

        cd2_a = _ScriptedCD2(_build_demo_s02_files(), on_list_hook=_swap_right_after_precheck)
        with patch.object(archive, "CloudDrive2Client", return_value=cd2_a):
            prev_a = (await archive.clean_duplicates_preview(archive._ArchiveRequest(season_record_ids=[rec_a.id]), self.db)).previews[0]
            res_a = await archive.clean_duplicates(archive._ArchiveRequest(season_record_ids=[rec_a.id], plan_id=prev_a.plan_id), self.db)
        self.assertTrue(res_a.ok, res_a.message)
        self.assertEqual({d["id"] for d in cd2_a.delete_calls}, {f"B{ep}" for ep in DUP_EPS})
        self.assertEqual({f["id"] for f in cd2_a.files}, {f"A{ep}" for ep in range(1, 11)})

        # 7B. 删除第一个易变目标前该目标 ID 突然消失 -> 绝不计入 deleted_videos，且绝不级联删除它的 NFO
        rec_b = self._seed_record(rec_id="prew_missing")
        vanished = {"done": False}

        def _vanish_b2_before_delete(cd2_inst, call_no, _path):
            if call_no == 3 and not vanished["done"]:
                vanished["done"] = True
                cd2_inst.files = [f for f in cd2_inst.files if f["id"] != "B2"]

        cd2_b = _ScriptedCD2(_build_demo_s02_files(include_b2_nfo=True), on_list_hook=_vanish_b2_before_delete)
        with patch.object(archive, "CloudDrive2Client", return_value=cd2_b):
            prev_b = (await archive.clean_duplicates_preview(archive._ArchiveRequest(season_record_ids=[rec_b.id]), self.db)).previews[0]
            res_b = await archive.clean_duplicates(archive._ArchiveRequest(season_record_ids=[rec_b.id], plan_id=prev_b.plan_id), self.db)
        self.assertFalse(res_b.ok)
        self.assertEqual(res_b.target_missing_count, 1)
        # B2 的 NFO 必须未被删除！
        self.assertNotIn("NFO_B2", {d["id"] for d in cd2_b.delete_calls})
        self.assertTrue(any(f["id"] == "NFO_B2" for f in cd2_b.files))
        # B2 本身不能被计入 deleted_videos
        self.assertNotIn("B2", {d["id"] for d in cd2_b.delete_calls})

        # 7C. 写入开始删除 1 项后出现并发 .downloading 文件 -> 立即停下剩余项，返回诚实 partial，绝不宣称“未删除”
        rec_c = self._seed_record(rec_id="prew_halt")
        injected = {"done": False}

        def _inject_tmp_after_first_delete(cd2_inst, _path):
            if len(cd2_inst.delete_calls) == 0 and not injected["done"]:
                injected["done"] = True
                # 先让第 1 项删除成功，再在目录中塞入并发写入临时文件
                hit = next(f for f in cd2_inst.files if f["path"] == _path)
                cd2_inst.files.remove(hit)
                cd2_inst.delete_calls.append({"path": _path, "id": hit.get("id", ""), "phys_tag": hit.get("_phys_tag", "")})
                cd2_inst.files.append(_make_entry("Demo.S02E04.1080p.mkv.downloading", "TMP_LIVE", size=1234))
                return {"success": True}
            return None

        cd2_c = _ScriptedCD2(_build_demo_s02_files(), on_delete_hook=_inject_tmp_after_first_delete)
        with patch.object(archive, "CloudDrive2Client", return_value=cd2_c):
            prev_c = (await archive.clean_duplicates_preview(archive._ArchiveRequest(season_record_ids=[rec_c.id]), self.db)).previews[0]
            res_c = await archive.clean_duplicates(archive._ArchiveRequest(season_record_ids=[rec_c.id], plan_id=prev_c.plan_id), self.db)
        self.assertFalse(res_c.ok)
        self.assertEqual(res_c.outcome, "partial")
        self.assertEqual(res_c.deleted_videos, 1)
        self.assertGreaterEqual(res_c.remaining_count, 1)
        self.assertEqual(res_c.next_action, "reconcile_remaining")
        self.assertNotIn("未删除", res_c.message)

    # ── 8. 推荐批处理统一保护标准 & 拒绝旧版批次计划 ────────────────────────────

    async def test_recommended_batch_rejects_old_schema_and_uses_same_verification(self):
        rec = self._seed_record(rec_id="rec_batch")
        # 8A. 拒绝旧规则/缺少 plan_schema_version 的未完成推荐批次
        old_pid = "plan_rec_legacy_v2642"
        archive._RECOMMENDED_BATCH_PLANS[old_pid] = {
            "task_id": "task_s02",
            "rules_version": "v2.6.25",
            "clean_items": [{"season_record_id": rec.id, "show_name": "小镇杀机", "season_number": 2, "season_path": SEASON_PATH, "file_fingerprints": {"a": {"id": "1", "size": 1, "modified": ""}}}],
            "scope_record_ids": [rec.id],
        }
        self.addCleanup(lambda: archive._RECOMMENDED_BATCH_PLANS.pop(old_pid, None))
        res_legacy = await archive._run_recommended_batch_plan(
            archive.RecommendedExecuteRequest(task_id="task_s02", plan_id=old_pid),
            self.db,
        )
        self.assertFalse(res_legacy["ok"])
        self.assertTrue(res_legacy["needs_repreview"])
        self.assertEqual(res_legacy["reason_code"], "plan_expired")

        # 8B. 推荐批处理构建计划：缺 ID 同名副本被归入 skipped_items，不可绕过单季限制
        no_id_files = _build_demo_s02_files()
        for f in no_id_files:
            if f["id"] in ("A2", "B2"):
                f["id"] = ""
        cd2_noid = _ScriptedCD2(no_id_files)
        with patch.object(archive, "CloudDrive2Client", return_value=cd2_noid):
            plan_noid = await archive.build_recommended_batch_plan(
                archive.RecommendedPlanRequest(task_id="task_s02", mode="all"),
                self.db,
            )
        self.assertEqual(len(plan_noid["clean_items"]), 0)
        self.assertTrue(any(s.get("reason_code") == "identity_unverified" for s in plan_noid["skipped_items"]))

        # 8C. 推荐批处理正常预览 + 执行前 E01 大小变化 -> _check_one_fp 返回结构化 object_changed 零删除
        cd2_ok = _ScriptedCD2(_build_demo_s02_files())
        with patch.object(archive, "CloudDrive2Client", return_value=cd2_ok):
            batch_plan = await archive.build_recommended_batch_plan(
                archive.RecommendedPlanRequest(task_id="task_s02", mode="all"),
                self.db,
            )
            self.assertEqual(batch_plan["rules_version"], REVIEW_RULES_VERSION)
            self.assertEqual(batch_plan["plan_schema_version"], CLEAN_PLAN_SCHEMA_VERSION)
            self.assertEqual(len(batch_plan["clean_items"]), 1)

            cd2_ok.files[0]["size"] += 1
            res_changed = await archive._run_recommended_batch_plan(
                archive.RecommendedExecuteRequest(task_id="task_s02", plan_id=batch_plan["plan_id"]),
                self.db,
            )
            self.assertFalse(res_changed["ok"])
            self.assertTrue(res_changed["needs_repreview"])
            self.assertEqual(res_changed["changed_seasons"][0]["reason_code"], "object_changed")
            self.assertEqual(len(cd2_ok.delete_calls), 0)

            # 8D. 恢复 E01 大小并交换 E02 (1) 后缀 -> 推荐批处理同样通过稳定 ID 对齐完成清理，保留 A1..A10
            cd2_ok.set_files(_swap_ep_names(_build_demo_s02_files(), 2))
            res_batch_ok = await archive._run_recommended_batch_plan(
                archive.RecommendedExecuteRequest(task_id="task_s02", plan_id=batch_plan["plan_id"]),
                self.db,
            )
            self.assertTrue(res_batch_ok["ok"], res_batch_ok)
            self.assertEqual({d["id"] for d in cd2_ok.delete_calls}, {f"B{ep}" for ep in DUP_EPS})
            self.assertEqual({f["id"] for f in cd2_ok.files}, {f"A{ep}" for ep in range(1, 11)})

    # ── 9. 真实 Emby 刮削目录（含单集 .nfo 与 -thumb.jpg）下 CD2 同名 (1) 交换一步直清 ──

    async def test_emby_scraped_nfo_and_thumb_survive_cd2_dup_suffix_swap_without_false_pause(self):
        """复现真实 115 + Emby 刮削场景：每集均有标准名 .nfo / -thumb.jpg，当 6 组重复视频发生 (1) 交换时，
        一步直接确认清理成功（无论删除后 CD2 立即收缩 (1) 还是延迟收缩），零误拦、零误删刮削文件。
        """
        def _build_with_emby_scrapes() -> list[dict]:
            items = _build_demo_s02_files()
            for ep in range(1, 11):
                stem = f"Demo.S02E{ep:02d}.1080p.WEB-DL.AVC-CHDWEB"
                items.append(_make_entry(f"{stem}.nfo", f"NFO_{ep}", size=2400))
                items.append(_make_entry(f"{stem}-thumb.jpg", f"THUMB_{ep}", size=180_000))
            items.append(_make_entry("season.nfo", "SEASON_NFO", size=1200))
            items.append(_make_entry("poster.jpg", "POSTER_JPG", size=450_000))
            return items

        # 9A. 全部 6 个重复集同时发生 (1) 交换，且删除后 CD2 延迟收缩（保留视频仍暂带 (1) 后缀）
        def _swap_all_six(cd2_inst, *_):
            cur = [dict(f) for f in cd2_inst.files]
            for ep in DUP_EPS:
                cur = _swap_ep_names(cur, ep)
            cd2_inst.set_files(cur)

        prev_a, res_a, cd2_a, rec_a = await self._preview_and_execute(
            _build_with_emby_scrapes(),
            mutate_after_preview=_swap_all_six,
            rec_id="emby_swap_delayed_shrink",
        )
        self.assertTrue(prev_a.can_clean)
        self.assertEqual(prev_a.to_delete_video_count, 6)
        self.assertEqual(prev_a.to_delete_companion_count, 0)
        self.assertTrue(res_a.ok, f"带 Emby NFO/thumb 时 (1) 交换不得触发假暂缓: {res_a.message} / {res_a.warnings}")
        self.assertEqual(res_a.deleted_videos, 6)
        self.assertEqual(res_a.deleted_companions, 0)
        self.assertEqual({d["id"] for d in cd2_a.delete_calls}, {f"B{ep}" for ep in DUP_EPS})
        surviving_ids_a = {f["id"] for f in cd2_a.files}
        self.assertTrue({f"A{ep}" for ep in range(1, 11)}.issubset(surviving_ids_a))
        self.assertTrue({f"NFO_{ep}" for ep in range(1, 11)}.issubset(surviving_ids_a))
        self.assertTrue({f"THUMB_{ep}" for ep in range(1, 11)}.issubset(surviving_ids_a))
        self.assertEqual(rec_a.status, "archive_ready")

        # 9B. 全部 6 个重复集发生 (1) 交换，且每次删除后 CD2 立即将剩余唯一视频从 (1).mkv 收缩回标准名 .mkv
        rec_b = self._seed_record(rec_id="emby_swap_immediate_shrink")

        def _shrink_on_delete(cd2_inst: _ScriptedCD2, path: str):
            hit = next((f for f in cd2_inst.files if f["path"] == path), None)
            if hit is None:
                return {"success": False}
            cd2_inst.files.remove(hit)
            cd2_inst.delete_calls.append({"path": path, "id": hit.get("id", ""), "phys_tag": hit.get("_phys_tag", "")})
            # 若同基础名仅剩 1 份带 (1) 的视频，模拟 CD2 自动去掉 (1) 后缀
            base_no_dup = archive._strip_cd2_dup_suffix(path)
            siblings = [f for f in cd2_inst.files if archive._strip_cd2_dup_suffix(f["path"]) == base_no_dup]
            if len(siblings) == 1 and siblings[0]["path"] != base_no_dup:
                siblings[0]["path"] = base_no_dup
                siblings[0]["name"] = posixpath.basename(base_no_dup)
            return {"success": True}

        cd2_b = _ScriptedCD2(_build_with_emby_scrapes(), on_delete_hook=_shrink_on_delete)
        with patch.object(archive, "CloudDrive2Client", return_value=cd2_b):
            prev_b = (await archive.clean_duplicates_preview(archive._ArchiveRequest(season_record_ids=[rec_b.id]), self.db)).previews[0]
            _swap_all_six(cd2_b)
            res_b = await archive.clean_duplicates(archive._ArchiveRequest(season_record_ids=[rec_b.id], plan_id=prev_b.plan_id), self.db)
        self.assertTrue(res_b.ok, res_b.message)
        self.assertEqual({d["id"] for d in cd2_b.delete_calls}, {f"B{ep}" for ep in DUP_EPS})
        self.assertTrue(all("(1)" not in f["name"] for f in cd2_b.files))
        self.assertEqual(rec_b.status, "archive_ready")


if __name__ == "__main__":
    unittest.main(verbosity=2)
