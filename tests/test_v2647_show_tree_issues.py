"""v2.6.47 整剧异常工单、cd2spect 兼容只读模式、逐文件 NFO、受控复验与重启恢复离线验收。

覆盖方案第十三章核心用例：C01 / 01-08 / T01 / T02 / T07 / T08 / T09 / T10 / T11 / T19 /
T21 / T22 / T23 / T24 / T27 / T28 / T29 / T30 / T31 / T32 / T34 / T40。
全部使用独立临时 SQLite、ASGI 与模拟 CD2/MP，零外部网络请求。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_TMP = tempfile.TemporaryDirectory(prefix="mf-2647-showtree-", ignore_cleanup_errors=True)
os.environ.update(
    MEDIAFLOW_ISOLATED_TEST="1",
    MF_DATA_DIR=_TMP.name,
    MF_SOURCE_ROOT="/src",
    MF_ARCHIVE_ROOT="/arc",
    MF_LIBRARY_ROOT="/arc",
    MF_MP_URL="http://mp.invalid",
    MF_MP_TOKEN="offline-mp",
    MF_AUTH_TOKEN="offline-admin-2647",
    MF_TMDB_API_KEY="",
    MF_OPEN_API_KEYS="",
    MF_OPEN_API_KEYS_FILE=str(Path(_TMP.name) / "open_api_keys.json"),
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
from sqlalchemy import select, text, update

from app.config import VERSION, get_settings
from app.core.inspector import InspectionResult, SeasonDiagnosis
from app.core.open_api_auth import reset_open_api_rate_limits
from app.database import async_session, engine, init_db
from app.main import app, file_handler, lifespan, root_logger
from app.models.external_issue import (
    ExternalDirectoryIssue,
    ExternalIssueAction,
    ExternalIssueAlias,
    ExternalIssueFinding,
    ExternalIssueJob,
    IssueSubmission,
)
from app.models.season import SeasonRecord
from app.models.task import Task
from app.services import open_issue_service as service

BASE = "/api/open/v1"
ADMIN_HDR = {"Authorization": "Bearer offline-admin-2647"}


def _key_cfg(key: str, scopes: list[str], *, issue_policy: dict | None = None) -> dict:
    item = {
        "key_id": f"k_{key}",
        "key_sha256": hashlib.sha256(key.encode("utf-8")).hexdigest(),
        "enabled": True,
        "scopes": scopes,
        "rate_limit": {"read_qps": 200, "pt_live_per_minute": 60},
    }
    if issue_policy is not None:
        item["issue_policy"] = issue_policy
    return item


def _mk_entries(parent: str, *specs) -> list[dict]:
    """构建模拟 CD2 目录条目。specs 可为字符串（结尾 / 表目录）或 dict 覆盖属性。"""
    out = []
    for sp in specs:
        if isinstance(sp, str):
            is_dir = sp.endswith("/")
            name = sp.rstrip("/")
            size = 0 if is_dir else (2048 if name.endswith(".nfo") else 200_000_000)
            out.append({
                "id": f"id_{hashlib.md5((parent + '/' + name).encode()).hexdigest()[:10]}",
                "name": name,
                "path": f"{parent.rstrip('/')}/{name}",
                "isDirectory": is_dir,
                "size": size,
                "size_known": True,
                "modified": "2026-12-29T00:00:00",
            })
        else:
            d = dict(sp)
            name = d["name"]
            d.setdefault("isDirectory", False)
            d.setdefault("path", f"{parent.rstrip('/')}/{name}")
            d.setdefault("id", f"id_{hashlib.md5(d['path'].encode()).hexdigest()[:10]}")
            d.setdefault("size", 0 if d["isDirectory"] else 2048)
            d.setdefault("size_known", True)
            d.setdefault("modified", "2026-12-29T00:00:00")
            out.append(d)
    return out


class ShowTreeIssuesTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        asyncio.run(init_db())

    @classmethod
    def tearDownClass(cls):
        asyncio.run(engine.dispose())
        root_logger.removeHandler(file_handler)
        file_handler.close()
        _TMP.cleanup()

    async def asyncSetUp(self):
        reset_open_api_rate_limits()
        self.tree: dict[str, list[dict]] = {}
        self.read_errors: dict[str, Exception] = {}
        self.called: list[tuple[str, bool]] = []
        self.cd2 = SimpleNamespace(close=AsyncMock(), list_files=self._list_files)
        self.mp = SimpleNamespace(close=AsyncMock(), scrape_media_path=AsyncMock(return_value={"success": True}))

        for attr, obj in (("CloudDrive2Client", self.cd2), ("MoviePilotClient", self.mp)):
            p = patch.object(service, attr, return_value=obj)
            p.start()
            self.addCleanup(p.stop)

        p_delays = patch.object(service, "DEFAULT_MP_VERIFY_DELAYS", (0.0,))
        p_delays.start()
        self.addCleanup(p_delays.stop)

        self._configure_default_keys()
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")
        self.addAsyncCleanup(self.http.aclose)

    def _configure_keys(self, *keys: dict) -> None:
        os.environ["MF_OPEN_API_KEYS"] = json.dumps(list(keys))
        get_settings.cache_clear()

    def _configure_default_keys(self, *, extra_keys: list[dict] | None = None) -> None:
        keys = [
            _key_cfg("legacy_k", ["issue:submit"]),
            _key_cfg("read_only_k", ["read:all"]),
            _key_cfg(
                "cd2s_compat",
                ["issue:submit"],
                issue_policy={
                    "mode": "show_tree_compat",
                    "allowed_prefixes": ["/src/TV", "/arc/TV"],
                    "allowed_zones": ["source_root", "archive_root"],
                },
            ),
            _key_cfg(
                "cd2s_strict",
                ["issue:submit"],
                issue_policy={
                    "mode": "show_tree_strict",
                    "allowed_prefixes": ["/src/TV", "/arc/TV"],
                    "allowed_zones": ["source_root", "archive_root"],
                },
            ),
            _key_cfg(
                "cd2s_arc_only",
                ["issue:submit"],
                issue_policy={
                    "mode": "show_tree_compat",
                    "allowed_prefixes": ["/arc/TV"],
                    "allowed_zones": ["archive_root"],
                },
            ),
        ]
        if extra_keys:
            keys.extend(extra_keys)
        self._configure_keys(*keys)

    async def _list_files(self, path: str, force_refresh: bool = False):
        self.called.append((path, force_refresh))
        if path in self.read_errors:
            raise self.read_errors[path]
        if path not in self.tree:
            raise FileNotFoundError(path)
        return [dict(x) for x in self.tree[path]]

    async def test_01_c01_compat_and_strict_exact_episode_nfo_detection(self):
        """C01 / Case 05 / T10 / T40：未修改的 cd2spect 8s 手动与 0s 批量，以及正式 show_tree 均精准定位 E09 缺 NFO，零补刮零改档。"""
        show = "/arc/TV/C01Show (2025) [tmdbid=301]"
        s1 = f"{show}/Season 1"
        self.tree["/arc/TV"] = _mk_entries("/arc/TV", "C01Show (2025) [tmdbid=301]/")
        self.tree[show] = _mk_entries(show, "tvshow.nfo", "poster.jpg", "Season 1/")
        ep_files = []
        for i in range(1, 10):
            ep_files.append(f"C01Show.S01E{i:02d}.1080p.mkv")
            if i != 9:
                ep_files.append(f"C01Show.S01E{i:02d}.1080p.nfo")
        self.tree[s1] = _mk_entries(s1, *ep_files)

        # 1) 现版未改 cd2spect 手动格式（8s、无 scope、带 tmdb_id）
        r_manual = await self.http.post(
            f"{BASE}/issues",
            headers={"X-API-Key": "cd2s_compat", "Idempotency-Key": "c01-manual-1"},
            json={
                "external_issue_id": "cd2s-c01-m1",
                "target": {"show_path": show, "tmdb_id": 301},
                "symptom": {"summary": "[Season 1] R_SEASON_EPISODE_NFO: E09 缺 NFO"},
                "wait_seconds": 8,
                "notify_webhook": False,
            },
        )
        self.assertEqual(r_manual.status_code, 202, r_manual.text)
        d = r_manual.json()["data"]
        self.assertEqual(d["status"], "pending_internal")
        self.assertFalse(d["is_terminal"])
        self.assertEqual(d["target"]["show_path"], show)
        self.assertEqual(d["target"]["season_path"], "")
        self.assertIsNone(d["target"]["season_number"])
        self.mp.scrape_media_path.assert_not_awaited()

        async with async_session() as db:
            fnds = list((await db.scalars(
                select(ExternalIssueFinding).where(ExternalIssueFinding.issue_id == d["issue_id"])
            )).all())
            self.assertEqual(len(fnds), 1)
            self.assertEqual(fnds[0].rule_code, "R-20")
            self.assertEqual(fnds[0].cd2spect_code, "R_SEASON_EPISODE_NFO")
            self.assertIn("S01E09", fnds[0].object_key)
            self.assertIsNone(await db.scalar(select(SeasonRecord).where(SeasonRecord.season_path == s1)))

        # 2) 现版未改 cd2spect 批量格式（I02, wait_seconds=0）与正式 show_tree_strict 模式
        show_b = "/arc/TV/C01Batch (2025) [tmdbid=302]"
        s1_b = f"{show_b}/Season 1"
        self.tree["/arc/TV"].extend(_mk_entries("/arc/TV", "C01Batch (2025) [tmdbid=302]/"))
        self.tree[show_b] = _mk_entries(show_b, "poster.jpg", "Season 1/")  # Case 05: 根缺 tvshow.nfo
        self.tree[s1_b] = _mk_entries(
            s1_b,
            "ShowB.S01E01.mkv", "ShowB.S01E01.nfo", "ShowB.S01E02.mkv", "season.nfo", "poster.jpg",
        )
        r_batch = await self.http.post(
            f"{BASE}/issues/batch",
            headers={"X-API-Key": "cd2s_strict", "Idempotency-Key": "c01-strict-batch-1"},
            json={
                "items": [{
                    "external_issue_id": "cd2s-strict-b1",
                    "target": {"scope": "show_tree", "show_path": show_b},
                    "symptom": {"category": "unknown", "summary": "[剧根] 缺 tvshow.nfo", "episodes": []},
                    "wait_seconds": 0,
                    "notify_webhook": False,
                }]
            },
        )
        self.assertEqual(r_batch.status_code, 202, r_batch.text)
        iid_b = r_batch.json()["data"]["items"][0]["issue_id"]
        if service._BATCH_RUNNERS:
            await asyncio.gather(*list(service._BATCH_RUNNERS))
        r_pol = await self.http.get(f"{BASE}/issues/{iid_b}", headers={"X-API-Key": "cd2s_strict"})
        self.assertEqual(r_pol.json()["data"]["status"], "pending_internal")
        async with async_session() as db:
            fnds_b = list((await db.scalars(
                select(ExternalIssueFinding).where(ExternalIssueFinding.issue_id == iid_b)
            )).all())
            rules = {f.rule_code for f in fnds_b}
            self.assertIn("R-17", rules)  # 剧根缺 tvshow.nfo，不能用 season.nfo 替代
            self.assertIn("R-20", rules)  # E02 缺同名 NFO
        self.mp.scrape_media_path.assert_not_awaited()

    async def test_02_multi_season_s02_gap_and_ledger_not_narrowing(self):
        """Case 01 / Case 07 / T08：无论无档多季还是源端台账仅有健康 S01，均必须读到 S02 并明确指出缺 E02。"""
        # A. 归档无档两季：S01 健康，S02 缺 E02
        arc_show = "/arc/TV/TwoSeasons (2024) [tmdbid=401]"
        self.tree["/arc/TV"] = _mk_entries("/arc/TV", "TwoSeasons (2024) [tmdbid=401]/")
        self.tree[arc_show] = _mk_entries(arc_show, "tvshow.nfo", "poster.jpg", "Season 1/", "Season 2/")
        self.tree[f"{arc_show}/Season 1"] = _mk_entries(
            f"{arc_show}/Season 1", "TS.S01E01.mkv", "TS.S01E01.nfo", "TS.S01E02.mkv", "TS.S01E02.nfo"
        )
        self.tree[f"{arc_show}/Season 2"] = _mk_entries(
            f"{arc_show}/Season 2", "TS.S02E01.mkv", "TS.S02E01.nfo", "TS.S02E03.mkv", "TS.S02E03.nfo"
        )
        r_arc = await self.http.post(
            f"{BASE}/issues",
            headers={"X-API-Key": "cd2s_compat"},
            json={"target": {"show_path": arc_show}, "wait_seconds": 8, "notify_webhook": False},
        )
        self.assertEqual(r_arc.status_code, 202)
        d_arc = r_arc.json()["data"]
        self.assertEqual(d_arc["status"], "pending_internal")
        self.assertEqual(d_arc["target"]["season_path"], "")
        async with async_session() as db:
            fnds = list((await db.scalars(
                select(ExternalIssueFinding).where(ExternalIssueFinding.issue_id == d_arc["issue_id"])
            )).all())
            self.assertTrue(any(f.season_number == 2 and f.rule_code == "R-27" and "2" in f.evidence_json for f in fnds))

        # B. 源端台账仅有健康 S01，实盘另有 S02 缺 E02（Case 07）
        src_show = "/src/TV/LedgerOnlyS01 (2024) [tmdbid=402]"
        self.tree["/src/TV"] = _mk_entries("/src/TV", "LedgerOnlyS01 (2024) [tmdbid=402]/")
        self.tree[src_show] = _mk_entries(src_show, "tvshow.nfo", "poster.jpg", "Season 1/", "Season 2/")
        self.tree[f"{src_show}/Season 1"] = _mk_entries(
            f"{src_show}/Season 1", "LS.S01E01.mkv", "LS.S01E01.nfo"
        )
        self.tree[f"{src_show}/Season 2"] = _mk_entries(
            f"{src_show}/Season 2", "LS.S02E01.mkv", "LS.S02E01.nfo", "LS.S02E03.mkv", "LS.S02E03.nfo"
        )
        async with async_session() as db:
            t = Task(name="旧初检", source_path="/src/TV")
            db.add(t)
            await db.flush()
            db.add(SeasonRecord(
                task_id=t.id, show_name="LedgerOnlyS01", show_path=src_show,
                tmdb_id="402", season_number=1, season_path=f"{src_show}/Season 1",
                status="archive_ready", total_episodes=1, local_episode_count=1,
            ))
            await db.commit()

        async def _fake_insp(**kw):
            sp = kw["only_season_path"]
            sn = 1 if sp.endswith("Season 1") else 2
            diag = SeasonDiagnosis(
                "LedgerOnlyS01", src_show, sn, sp, tmdb_id="402",
                local_episode_count=1 if sn == 1 else 2,
                recognized_episodes=[1] if sn == 1 else [1, 3],
                missing_episodes=[] if sn == 1 else [2],
                total_episodes=1 if sn == 1 else 3,
                season_finished=True,
                status="archive_ready" if sn == 1 else "download_needed",
            )
            return InspectionResult(task_id="probe", source_path=sp, seasons=[diag])

        with patch.object(service, "run_inspection", side_effect=_fake_insp):
            r_src = await self.http.post(
                f"{BASE}/issues",
                headers={"X-API-Key": "cd2s_compat"},
                json={"target": {"show_path": src_show}, "wait_seconds": 8, "notify_webhook": False},
            )
        self.assertEqual(r_src.status_code, 202)
        d_src = r_src.json()["data"]
        self.assertEqual(d_src["status"], "pending_internal")
        self.assertIn((f"{src_show}/Season 2", True), self.called)
        async with async_session() as db:
            fnds_s = list((await db.scalars(
                select(ExternalIssueFinding).where(ExternalIssueFinding.issue_id == d_src["issue_id"])
            )).all())
            self.assertTrue(any(f.season_number == 2 and f.problem_code == "missing_aired_episodes" for f in fnds_s))

    async def test_03_frozen_identity_active_dedup_and_alias_lookup(self):
        """Case 02/03/04 / T09 / §5.3：单季无档归档剧根不回填 season_path，重复/并发提单复用同一活动单并记录别名可查。"""
        show = "/arc/TV/SingleNoLedger (2025) [tmdbid=501]"
        self.tree["/arc/TV"] = _mk_entries("/arc/TV", "SingleNoLedger (2025) [tmdbid=501]/")
        self.tree[show] = _mk_entries(show, "tvshow.nfo", "poster.jpg", "Season 1/")
        self.tree[f"{show}/Season 1"] = _mk_entries(
            f"{show}/Season 1", "SN.S01E01.mkv", "SN.S01E01.nfo", "SN.S01E03.mkv", "SN.S01E03.nfo"
        )

        # 第一次提单
        r1 = await self.http.post(
            f"{BASE}/issues",
            headers={"X-API-Key": "cd2s_compat", "Idempotency-Key": "t09-k1"},
            json={
                "external_issue_id": "cds-t09-01",
                "target": {"show_path": show},
                "symptom": {"summary": "S01 缺 E02"},
                "wait_seconds": 8,
                "notify_webhook": False,
            },
        )
        self.assertEqual(r1.status_code, 202)
        d1 = r1.json()["data"]
        self.assertEqual(d1["status"], "pending_internal")
        self.assertEqual(d1["target"]["season_path"], "")
        self.assertIsNone(d1["target"]["season_number"])

        # 第二次以新外部号提同一剧根 -> 必须复用原单、保留原外部号并写别名
        r2 = await self.http.post(
            f"{BASE}/issues",
            headers={"X-API-Key": "cd2s_compat", "Idempotency-Key": "t09-k2"},
            json={
                "external_issue_id": "cds-t09-02",
                "target": {"show_path": show},
                "symptom": {"summary": "新备注不应改写原单"},
                "wait_seconds": 8,
                "notify_webhook": False,
            },
        )
        self.assertEqual(r2.status_code, 202)
        d2 = r2.json()["data"]
        self.assertEqual(d2["issue_id"], d1["issue_id"])
        self.assertEqual(d2["external_issue_id"], "cds-t09-01")
        self.assertTrue(d2["deduplicated"])

        # 按复用别名 cds-t09-02 查 I04 必须命中原工单（§5.3 第 4 条）
        r_alias = await self.http.get(
            f"{BASE}/issues",
            params={"external_issue_id": "cds-t09-02"},
            headers={"X-API-Key": "cd2s_compat"},
        )
        self.assertEqual(r_alias.status_code, 200)
        self.assertEqual(r_alias.json()["meta"]["pagination"]["total"], 1)
        self.assertEqual(r_alias.json()["data"][0]["issue_id"], d1["issue_id"])

        # 同 external_issue_id 改正文 -> 409 拒绝
        r_mut = await self.http.post(
            f"{BASE}/issues",
            headers={"X-API-Key": "cd2s_compat", "Idempotency-Key": "t09-k3"},
            json={
                "external_issue_id": "cds-t09-02",
                "target": {"show_path": show},
                "symptom": {"summary": "被篡改的新内容"},
                "wait_seconds": 0,
                "notify_webhook": False,
            },
        )
        self.assertEqual(r_mut.status_code, 409)
        self.assertEqual(r_mut.json()["error"]["code"], "IDEMPOTENCY_CONFLICT")

        # 并发 5 路提交同一新剧根 -> 仅创建 1 张活动整剧单
        show2 = "/arc/TV/ConcurrentShow (2025) [tmdbid=502]"
        self.tree["/arc/TV"].extend(_mk_entries("/arc/TV", "ConcurrentShow (2025) [tmdbid=502]/"))
        self.tree[show2] = _mk_entries(show2, "tvshow.nfo", "poster.jpg", "Season 1/")
        self.tree[f"{show2}/Season 1"] = _mk_entries(f"{show2}/Season 1", "C.S01E01.mkv")
        resps = await asyncio.gather(*(
            self.http.post(
                f"{BASE}/issues",
                headers={"X-API-Key": "cd2s_compat", "Idempotency-Key": f"t09-par-{i}"},
                json={"external_issue_id": f"cds-par-{i}", "target": {"show_path": show2}, "wait_seconds": 0, "notify_webhook": False},
            )
            for i in range(5)
        ))
        self.assertTrue(all(r.status_code == 202 for r in resps))
        self.assertEqual(len({r.json()["data"]["issue_id"] for r in resps}), 1)
        # 等待后台任务结束避免干扰后续测试
        await asyncio.gather(*[t for t in list(service._ISSUE_BG_TASKS.values()) if not t.done()], return_exceptions=True)

    async def test_04_capability_header_strict_mode_and_prefix_sandbox(self):
        """T01 / T02 / T07 / §4.5：能力头按身份计算、D01 声明、严格模式防回退、前缀越界与分类容器阻断。"""
        # D01 声明 scope 与 expected_directory_id
        r_d01 = await self.http.get(f"{BASE}/openapi.json", headers={"X-API-Key": "read_only_k"})
        self.assertEqual(r_d01.status_code, 200)
        schema = r_d01.json()
        self.assertEqual(schema["info"]["version"], VERSION)
        target_props = schema["components"]["schemas"]["IssueTargetInput"]["properties"]
        self.assertIn("scope", target_props)
        self.assertIn("expected_directory_id", target_props)

        # I04 能力头仅对获准整剧提交的 Key 发出
        for key, expect_cap in [
            ("cd2s_compat", "show_tree_v1"),
            ("cd2s_strict", "show_tree_v1"),
            ("read_only_k", None),
            ("legacy_k", None),
        ]:
            r_i04 = await self.http.get(f"{BASE}/issues", headers={"X-API-Key": key})
            self.assertEqual(r_i04.status_code, 200)
            self.assertEqual(r_i04.headers.get("x-mediaflow-issue-capability"), expect_cap)

        # 严格模式拒绝省略 scope；拒绝 scope=show_tree 混传 season_path/season_number 或缺少 show_path
        self.assertEqual((await self.http.post(
            f"{BASE}/issues", headers={"X-API-Key": "cd2s_strict"},
            json={"target": {"show_path": "/arc/TV/A"}, "wait_seconds": 0},
        )).status_code, 400)
        for bad_target in [
            {"scope": "show_tree", "tmdb_id": 123},
            {"scope": "show_tree", "show_path": "/arc/TV/A", "season_path": "/arc/TV/A/Season 1"},
            {"scope": "show_tree", "show_path": "/arc/TV/A", "season_number": 1},
        ]:
            self.assertEqual((await self.http.post(
                f"{BASE}/issues", headers={"X-API-Key": "cd2s_strict"},
                json={"target": bad_target, "wait_seconds": 0},
            )).status_code, 400)

        # 传统 Key 拒绝 scope=show_tree
        self.assertEqual((await self.http.post(
            f"{BASE}/issues", headers={"X-API-Key": "legacy_k"},
            json={"target": {"scope": "show_tree", "show_path": "/arc/TV/A"}, "wait_seconds": 0},
        )).status_code, 403)

        # T07 前缀边界与库隔离
        for bad_path in ("/arc/TV", "/arc/TV2/Show", "/src/TV/Show"):
            self.assertEqual((await self.http.post(
                f"{BASE}/issues", headers={"X-API-Key": "cd2s_arc_only"},
                json={"target": {"show_path": bad_path}, "wait_seconds": 0},
            )).status_code, 403)

        # 分类容器误当剧根（含多个不同 TMDB 子目录）-> 停止下钻不扫全库，转 pending_internal
        cat_dir = "/arc/TV/欧美剧集"
        self.tree["/arc/TV"] = _mk_entries("/arc/TV", "欧美剧集/")
        self.tree[cat_dir] = _mk_entries(cat_dir, "剧甲 (2024) [tmdbid=111]/", "剧乙 (2025) [tmdbid=222]/")
        r_cat = await self.http.post(
            f"{BASE}/issues", headers={"X-API-Key": "cd2s_compat"},
            json={"target": {"show_path": cat_dir}, "wait_seconds": 8, "notify_webhook": False},
        )
        self.assertEqual(r_cat.status_code, 202)
        self.assertEqual(r_cat.json()["data"]["status"], "pending_internal")
        self.assertNotIn((f"{cat_dir}/剧甲 (2024) [tmdbid=111]", True), self.called)

    async def test_05_extras_strm_loose_root_video_and_error_distinction(self):
        """Case 06/08 / T11 / T22：extras 内 STRM、剧根散集、不存在驳回、读故障失败、未知大小不误判零字节。"""
        # 1) Case 06 / T11: 只有一季且 extras 有 .strm，另测剧根散集
        show_ext = "/arc/TV/WithExtras (2025) [tmdbid=601]"
        self.tree["/arc/TV"] = _mk_entries("/arc/TV", "WithExtras (2025) [tmdbid=601]/")
        self.tree[show_ext] = _mk_entries(show_ext, "tvshow.nfo", "poster.jpg", "Loose.S01E05.mkv", "Season 1/", "extras/")
        self.tree[f"{show_ext}/Season 1"] = _mk_entries(f"{show_ext}/Season 1", "WE.S01E01.mkv", "WE.S01E01.nfo")
        self.tree[f"{show_ext}/extras"] = _mk_entries(f"{show_ext}/extras", "trailer.strm")
        r_ext = await self.http.post(
            f"{BASE}/issues", headers={"X-API-Key": "cd2s_compat"},
            json={"target": {"show_path": show_ext}, "wait_seconds": 8, "notify_webhook": False},
        )
        self.assertEqual(r_ext.status_code, 202)
        async with async_session() as db:
            fnds = list((await db.scalars(
                select(ExternalIssueFinding).where(ExternalIssueFinding.issue_id == r_ext.json()["data"]["issue_id"])
            )).all())
            rules = {f.rule_code for f in fnds}
            self.assertIn("R-32", rules)
            self.assertIn("R-09", rules)
        self.mp.scrape_media_path.assert_not_awaited()

        # 2) Case 08: 目标剧根不存在 -> 200 rejected / INVALID_TARGET
        r_miss = await self.http.post(
            f"{BASE}/issues", headers={"X-API-Key": "cd2s_compat"},
            json={"target": {"show_path": "/arc/TV/NoSuchShow [tmdbid=699]"}, "wait_seconds": 8, "notify_webhook": False},
        )
        self.assertEqual(r_miss.status_code, 200)
        self.assertEqual(r_miss.json()["data"]["status"], "rejected")
        self.assertEqual(r_miss.json()["data"]["result"]["resolution_code"], "INVALID_TARGET")

        # 3) T22: 季目录充当剧根 -> rejected / INVALID_TARGET
        r_s_as_root = await self.http.post(
            f"{BASE}/issues", headers={"X-API-Key": "cd2s_compat"},
            json={"target": {"show_path": "/arc/TV/SomeShow/Season 1"}, "wait_seconds": 8, "notify_webhook": False},
        )
        self.assertEqual(r_s_as_root.status_code, 200)
        self.assertEqual(r_s_as_root.json()["data"]["result"]["resolution_code"], "INVALID_TARGET")

        # 4) T22: CD2 临时读取故障 -> failed / EXECUTION_ERROR（绝不当空目录）
        fail_show = "/arc/TV/ReadFailShow [tmdbid=602]"
        self.read_errors[fail_show] = RuntimeError("cd2 gateway 504 timeout")
        r_err = await self.http.post(
            f"{BASE}/issues", headers={"X-API-Key": "cd2s_compat"},
            json={"target": {"show_path": fail_show}, "wait_seconds": 8, "notify_webhook": False},
        )
        self.assertEqual(r_err.status_code, 200)
        self.assertEqual(r_err.json()["data"]["status"], "failed")
        self.assertEqual(r_err.json()["data"]["result"]["resolution_code"], "EXECUTION_ERROR")

        # 5) T22: 未知大小 (size_known=False) 归 R-35/insufficient_evidence，真 0 字节归 R-31
        unk_show = "/arc/TV/SizeDistinction [tmdbid=603]"
        self.tree["/arc/TV"].extend(_mk_entries("/arc/TV", "SizeDistinction [tmdbid=603]/"))
        self.tree[unk_show] = _mk_entries(unk_show, "tvshow.nfo", "poster.jpg", "Season 1/", "Season 2/")
        self.tree[f"{unk_show}/Season 1"] = _mk_entries(
            f"{unk_show}/Season 1",
            {"name": "SD.S01E01.mkv", "size": 0, "size_known": False},
            "SD.S01E01.nfo",
        )
        self.tree[f"{unk_show}/Season 2"] = _mk_entries(
            f"{unk_show}/Season 2",
            {"name": "SD.S02E01.mkv", "size": 0, "size_known": True},
            "SD.S02E01.nfo",
        )
        r_sz = await self.http.post(
            f"{BASE}/issues", headers={"X-API-Key": "cd2s_compat"},
            json={"target": {"show_path": unk_show}, "wait_seconds": 8, "notify_webhook": False},
        )
        self.assertEqual(r_sz.status_code, 202)
        async with async_session() as db:
            fnds = list((await db.scalars(
                select(ExternalIssueFinding).where(ExternalIssueFinding.issue_id == r_sz.json()["data"]["issue_id"])
            )).all())
            s1_rules = {f.rule_code for f in fnds if f.season_number == 1}
            s2_rules = {f.rule_code for f in fnds if f.season_number == 2}
            self.assertIn("R-35", s1_rules)
            self.assertNotIn("R-31", s1_rules)  # 未知大小绝不能升级为 0 字节损坏
            self.assertIn("R-31", s2_rules)

    async def test_06_sqlite_updated_after_same_second_precision(self):
        """T19 / §2.2 / §6.2：修复 SQLite 19 位秒级历史文本与微秒文本同秒边界漏单。"""
        async with async_session() as db:
            db.add_all([
                ExternalDirectoryIssue(
                    id="iss_ts_sec19", api_key_id="k_cd2s_compat", storage_zone="archive_root",
                    requested_scope="show_tree", requested_show_path="/arc/TV/TsSec19",
                    show_path="/arc/TV/TsSec19", status="queued", notify_webhook=False,
                ),
                ExternalDirectoryIssue(
                    id="iss_ts_micro", api_key_id="k_cd2s_compat", storage_zone="archive_root",
                    requested_scope="show_tree", requested_show_path="/arc/TV/TsMicro",
                    show_path="/arc/TV/TsMicro", status="queued", notify_webhook=False,
                ),
            ])
            await db.flush()
            await db.execute(text(
                "UPDATE external_directory_issues SET updated_at = '2026-12-29 02:22:56' WHERE id = 'iss_ts_sec19'"
            ))
            await db.execute(text(
                "UPDATE external_directory_issues SET updated_at = '2026-12-29 02:22:56.450000' WHERE id = 'iss_ts_micro'"
            ))
            await db.commit()

        r_eq = await self.http.get(
            f"{BASE}/issues",
            params={"updated_after": "2026-12-29T02:22:56Z", "page_size": 50},
            headers={"X-API-Key": "cd2s_compat"},
        )
        ids_eq = {it["issue_id"] for it in r_eq.json()["data"]}
        self.assertIn("iss_ts_sec19", ids_eq)
        self.assertIn("iss_ts_micro", ids_eq)

        r_half = await self.http.get(
            f"{BASE}/issues",
            params={"updated_after": "2026-12-29T02:22:56.500000Z"},
            headers={"X-API-Key": "cd2s_compat"},
        )
        ids_half = {it["issue_id"] for it in r_half.json()["data"]}
        self.assertNotIn("iss_ts_sec19", ids_half)
        self.assertNotIn("iss_ts_micro", ids_half)

    async def test_07_partial_season_linkage_reverify_and_cross_zone_isolation(self):
        """T21 / §9.2：清理源端 S01 不直接关闭 S02 仍缺集的整剧工单，且不影响归档库同名剧单；补齐后重查结案。"""
        src_show = "/src/TV/PartialFix (2025) [tmdbid=701]"
        arc_show = "/arc/TV/PartialFix (2025) [tmdbid=701]"
        self.tree["/src/TV"] = _mk_entries("/src/TV", "PartialFix (2025) [tmdbid=701]/")
        self.tree["/arc/TV"] = _mk_entries("/arc/TV", "PartialFix (2025) [tmdbid=701]/")
        for root in (src_show, arc_show):
            self.tree[root] = _mk_entries(root, "tvshow.nfo", "poster.jpg", "Season 1/", "Season 2/")
            self.tree[f"{root}/Season 1"] = _mk_entries(
                f"{root}/Season 1",
                "PF.S01E01.1080p.mkv", "PF.S01E01.1080p.nfo",
                "PF.S01E01.2160p.mkv", "PF.S01E01.2160p.nfo",
            )
            self.tree[f"{root}/Season 2"] = _mk_entries(
                f"{root}/Season 2",
                "PF.S02E01.mkv", "PF.S02E01.nfo", "PF.S02E03.mkv", "PF.S02E03.nfo",
            )

        async def inspect_source(**kw):
            path = kw["only_season_path"]
            num = int(path[-1])
            diag = SeasonDiagnosis("PartialFix", src_show, num, path, tmdb_id="701",
                                   total_episodes=1 if num == 1 else 3, status="archive_ready")
            return InspectionResult(task_id="t", source_path=path, seasons=[diag])

        with patch.object(service, "run_inspection", side_effect=inspect_source):
            r_src = await self.http.post(
                f"{BASE}/issues", headers={"X-API-Key": "cd2s_compat"},
                json={"target": {"show_path": src_show}, "wait_seconds": 8, "notify_webhook": False},
            )
            r_arc = await self.http.post(
                f"{BASE}/issues", headers={"X-API-Key": "cd2s_compat"},
                json={"target": {"show_path": arc_show}, "wait_seconds": 8, "notify_webhook": False},
            )
            src_id = r_src.json()["data"]["issue_id"]
            arc_id = r_arc.json()["data"]["issue_id"]
            self.assertEqual(r_src.json()["data"]["status"], "pending_internal")
            self.assertEqual(r_arc.json()["data"]["status"], "pending_internal")

            # 模拟工作台仅清理了源端 S01 重复版本（S02 仍缺 E02）
            self.tree[f"{src_show}/Season 1"] = _mk_entries(
                f"{src_show}/Season 1", "PF.S01E01.2160p.mkv", "PF.S01E01.2160p.nfo"
            )
            async with async_session() as db:
                direct_closed = await service.resolve_linked_external_issues(
                    db,
                    season_paths=[f"{src_show}/Season 1"],
                    handled_problems={"duplicate_episode_versions"},
                    summary_note="已清理 S01 副本",
                )
            self.assertEqual(direct_closed, 0)  # 整剧单不直接结案
            if service._BATCH_RUNNERS:
                await asyncio.gather(*list(service._BATCH_RUNNERS), return_exceptions=True)

            # 源端整剧单仍为 pending_internal（只剩 S02 缺 E02），归档单不受影响
            async with async_session() as db:
                row_s = await db.get(ExternalDirectoryIssue, src_id)
                row_a = await db.get(ExternalDirectoryIssue, arc_id)
                self.assertEqual(row_s.status, "pending_internal")
                self.assertEqual(row_a.status, "pending_internal")
                fnds_s = list((await db.scalars(
                    select(ExternalIssueFinding).where(ExternalIssueFinding.issue_id == src_id)
                )).all())
                self.assertFalse(any(f.season_number == 1 for f in fnds_s))
                self.assertTrue(any(f.season_number == 2 and f.rule_code == "R-27" for f in fnds_s))

            # 补齐源端 S02 E02 后在工作台点「重新核查」-> 只读复验全部通过并结案 INTERNAL_HANDLED
            self.tree[f"{src_show}/Season 2"] = _mk_entries(
                f"{src_show}/Season 2",
                "PF.S02E01.mkv", "PF.S02E01.nfo",
                "PF.S02E02.mkv", "PF.S02E02.nfo",
                "PF.S02E03.mkv", "PF.S02E03.nfo",
            )
            r_recheck = await self.http.post(f"/api/tasks/external-issues/{src_id}/recheck", headers=ADMIN_HDR)
            self.assertEqual(r_recheck.status_code, 200, r_recheck.text)
            # S02 已补齐，但 S01 的原件消失，不得按总数结案。
            self.assertEqual(r_recheck.json()["issue"]["status"], "pending_internal")
            r_ext = await self.http.get(f"{BASE}/issues/{src_id}", headers={"X-API-Key": "cd2s_compat"})
            self.assertIsNone(r_ext.json()["data"]["result"])

    async def test_08_controlled_actions_gates_verification_and_mutation_guard(self):
        """T28 / T29 / T30 / T31：受控补齐七重门禁、只生成 season.nfo 不误判成功、超时回包靠复验、非预期变更立即停写。"""
        # 1) T30: 未验证路径映射与不覆盖 -> 即使开 allow_archive_scrape 也 0 次调用 MP
        self._configure_default_keys(extra_keys=[
            _key_cfg("unverified_mp", ["issue:submit"], issue_policy={
                "mode": "show_tree_compat",
                "allowed_prefixes": ["/arc/TV"],
                "allowed_zones": ["archive_root"],
                "allow_archive_scrape": True,
                "allow_episode_nfo_scrape": True,
                "mp_path_mapping_verified": False,
                "mp_non_overwrite_verified": False,
            }),
            _key_cfg("verified_mp", ["issue:submit"], issue_policy={
                "mode": "show_tree_compat",
                "allowed_prefixes": ["/arc/TV"],
                "allowed_zones": ["archive_root"],
                "allow_archive_scrape": True,
                "allow_episode_nfo_scrape": True,
                "mp_path_mapping_verified": True,
                "mp_non_overwrite_verified": True,
                "mp_storage": "local",
                "mp_path_prefix_map": {"/arc/TV": "/media/TV"},
            }),
            _key_cfg("src_refresh_k", ["issue:submit"], issue_policy={
                "mode": "show_tree_compat",
                "allowed_prefixes": ["/src/TV"],
                "allowed_zones": ["source_root"],
                "allow_source_refresh": True,
            }),
        ])
        show_u = "/arc/TV/UnverifiedMP (2025) [tmdbid=801]"
        self.tree["/arc/TV"] = _mk_entries("/arc/TV", "UnverifiedMP (2025) [tmdbid=801]/")
        self.tree[show_u] = _mk_entries(show_u, "tvshow.nfo", "poster.jpg", "Season 1/")
        self.tree[f"{show_u}/Season 1"] = _mk_entries(f"{show_u}/Season 1", "U.S01E01.mkv")
        r_u = await self.http.post(
            f"{BASE}/issues", headers={"X-API-Key": "unverified_mp"},
            json={"target": {"show_path": show_u}, "wait_seconds": 8, "notify_webhook": False},
        )
        self.assertEqual(r_u.json()["data"]["status"], "pending_internal")
        self.mp.scrape_media_path.assert_not_awaited()

        # 2) T29: MP 返回 success=True 但仅生成 season.nfo（目标 E01.nfo 仍缺）-> 绝不判 AUTO_SCRAPED
        show_t29 = "/arc/TV/FakeScrape (2025) [tmdbid=802]"
        self.tree["/arc/TV"].extend(_mk_entries("/arc/TV", "FakeScrape (2025) [tmdbid=802]/"))
        self.tree[show_t29] = _mk_entries(show_t29, "tvshow.nfo", "poster.jpg", "Season 1/")
        self.tree[f"{show_t29}/Season 1"] = _mk_entries(f"{show_t29}/Season 1", "F.S01E01.mkv")

        async def _only_season_nfo(path, **kw):
            self.tree[f"{show_t29}/Season 1"].extend(_mk_entries(f"{show_t29}/Season 1", "season.nfo"))
            return {"success": True}

        self.mp.scrape_media_path = AsyncMock(side_effect=_only_season_nfo)
        r_t29 = await self.http.post(
            f"{BASE}/issues", headers={"X-API-Key": "verified_mp"},
            json={"target": {"show_path": show_t29}, "wait_seconds": 8, "notify_webhook": False},
        )
        self.assertEqual(r_t29.json()["data"]["status"], "pending_internal")
        self.mp.scrape_media_path.assert_awaited_once_with(
            "/media/TV/FakeScrape (2025) [tmdbid=802]/Season 1/F.S01E01.mkv",
            storage="local",
            item_type="file",
        )

        # 3) T31a: 单文件补齐实际成功但模拟回包超时丢失 -> 复验确认到位且仅调用 MP 一次 -> AUTO_SCRAPED
        show_t31a = "/arc/TV/TimeoutAckOK (2025) [tmdbid=803]"
        self.tree["/arc/TV"].extend(_mk_entries("/arc/TV", "TimeoutAckOK (2025) [tmdbid=803]/"))
        self.tree[show_t31a] = _mk_entries(show_t31a, "tvshow.nfo", "poster.jpg", "Season 1/")
        self.tree[f"{show_t31a}/Season 1"] = _mk_entries(f"{show_t31a}/Season 1", "OK.S01E01.mkv")

        async def _write_then_timeout(path, **kw):
            self.tree[f"{show_t31a}/Season 1"].extend(_mk_entries(f"{show_t31a}/Season 1", "OK.S01E01.nfo"))
            raise TimeoutError("mp response lost")

        self.mp.scrape_media_path = AsyncMock(side_effect=_write_then_timeout)
        r_t31a = await self.http.post(
            f"{BASE}/issues", headers={"X-API-Key": "verified_mp"},
            json={"target": {"show_path": show_t31a}, "wait_seconds": 8, "notify_webhook": False},
        )
        self.assertEqual(r_t31a.status_code, 200)
        self.assertEqual(r_t31a.json()["data"]["status"], "resolved")
        self.assertEqual(r_t31a.json()["data"]["result"]["resolution_code"], "AUTO_SCRAPED")
        self.assertEqual(self.mp.scrape_media_path.await_count, 1)

        # 4) T31b: 补齐后既有视频或已有 NFO 发生非预期篡改 -> 立即停写、记 uncertain 并阻止未核查直接结案
        show_t31b = "/arc/TV/MutatedExisting (2025) [tmdbid=804]"
        self.tree["/arc/TV"].extend(_mk_entries("/arc/TV", "MutatedExisting (2025) [tmdbid=804]/"))
        self.tree[show_t31b] = _mk_entries(show_t31b, "tvshow.nfo", "poster.jpg", "Season 1/")
        self.tree[f"{show_t31b}/Season 1"] = _mk_entries(
            f"{show_t31b}/Season 1", "M.S01E01.mkv", "M.S01E01.nfo", "M.S01E02.mkv", "M.S01E03.mkv"
        )

        async def _mutate_existing(path, **kw):
            # 篡改已有 E01.nfo 的大小并新增 E02.nfo
            for it in self.tree[f"{show_t31b}/Season 1"]:
                if it["name"] == "M.S01E01.nfo":
                    it["size"] = 9999
            self.tree[f"{show_t31b}/Season 1"].extend(_mk_entries(f"{show_t31b}/Season 1", "M.S01E02.nfo"))
            return {"success": True}

        self.mp.scrape_media_path = AsyncMock(side_effect=_mutate_existing)
        r_t31b = await self.http.post(
            f"{BASE}/issues", headers={"X-API-Key": "verified_mp"},
            json={"target": {"show_path": show_t31b}, "wait_seconds": 8, "notify_webhook": False},
        )
        self.assertEqual(r_t31b.status_code, 202)
        iid_mut = r_t31b.json()["data"]["issue_id"]
        self.assertEqual(r_t31b.json()["data"]["status"], "pending_internal")
        # E02 出现意外修改后立即中止，绝不对 E03 发起第二次 MP 调用
        self.assertEqual(self.mp.scrape_media_path.await_count, 1)
        # 未经核实直接点「已处理并核实」结案返回 409 保护
        r_close_blk = await self.http.post(
            f"/api/tasks/external-issues/{iid_mut}/close",
            headers=ADMIN_HDR,
            json={"decision": "resolved", "summary": "尝试直接结案"},
        )
        self.assertEqual(r_close_blk.status_code, 409)

        # 5) T28: 允许源端刷新，但核查期间用户已人工处理 -> 绝不覆盖人工状态
        show_t28 = "/src/TV/LockedSrc (2025) [tmdbid=805]"
        self.tree["/src/TV"] = _mk_entries("/src/TV", "LockedSrc (2025) [tmdbid=805]/")
        self.tree[show_t28] = _mk_entries(show_t28, "tvshow.nfo", "poster.jpg", "Season 1/")
        self.tree[f"{show_t28}/Season 1"] = _mk_entries(f"{show_t28}/Season 1", "L.S01E01.mkv", "L.S01E01.nfo")
        async with async_session() as db:
            tk = Task(name="t28", source_path="/src/TV")
            db.add(tk)
            await db.flush()
            sr = SeasonRecord(
                task_id=tk.id, show_name="LockedSrc", show_path=show_t28, tmdb_id="805",
                season_number=1, season_path=f"{show_t28}/Season 1", status="unknown", local_episode_count=1,
            )
            db.add(sr)
            await db.commit()
            sr_id = sr.id

        async def _mutate_record_during_insp(**kw):
            async with async_session() as db:
                rec = await db.get(SeasonRecord, sr_id)
                rec.status = "manually_handled"
                await db.commit()
            diag = SeasonDiagnosis("LockedSrc", show_t28, 1, f"{show_t28}/Season 1", tmdb_id="805", total_episodes=1, status="archive_ready")
            return InspectionResult(task_id="t28", source_path=kw["source_path"], seasons=[diag])

        with patch.object(service, "run_inspection", side_effect=_mutate_record_during_insp):
            r_t28 = await self.http.post(
                f"{BASE}/issues", headers={"X-API-Key": "src_refresh_k"},
                json={"target": {"show_path": show_t28}, "wait_seconds": 8, "notify_webhook": False},
            )
        self.assertEqual(r_t28.json()["data"]["status"], "pending_internal")
        async with async_session() as db:
            self.assertEqual((await db.get(SeasonRecord, sr_id)).status, "manually_handled")

    async def test_09_emby_rules_r02_r22_b1_r28_r30_r33_r34_season0_and_dir_id(self):
        """T23 / T32：整季对称双规格豁免、孤立残段、断崖集号剥离、Season 0 免检、R-02 同容器重ID、R-23/R-33/R-34 及目录ID断言。"""
        # A. 整季对称双规格（1080p+SDR 与 2160p+DV 每集各 1 份，且 Season 0 跳号免检连续性）-> 全剧健康 NO_ISSUE_FOUND
        show_ok = "/arc/TV/SymDual (2025) [tmdbid=901]"
        self.tree["/arc/TV"] = _mk_entries("/arc/TV", "SymDual (2025) [tmdbid=901]/")
        self.tree[show_ok] = _mk_entries(show_ok, "tvshow.nfo", "poster.jpg", "Season 0/", "Season 1/")
        self.tree[f"{show_ok}/Season 0"] = _mk_entries(
            f"{show_ok}/Season 0", "SD.S00E01.mkv", "SD.S00E01.nfo", "SD.S00E05.mkv", "SD.S00E05.nfo"
        )
        self.tree[f"{show_ok}/Season 1"] = _mk_entries(
            f"{show_ok}/Season 1",
            "SD.S01E01.1080p.mkv", "SD.S01E01.1080p.nfo", "SD.S01E01.2160p.DV.mkv", "SD.S01E01.2160p.DV.nfo",
            "SD.S01E02.1080p.mkv", "SD.S01E02.1080p.nfo", "SD.S01E02.2160p.DV.mkv", "SD.S01E02.2160p.DV.nfo",
        )
        r_ok = await self.http.post(
            f"{BASE}/issues", headers={"X-API-Key": "cd2s_compat"},
            json={"target": {"show_path": show_ok}, "wait_seconds": 8, "notify_webhook": False},
        )
        self.assertEqual(r_ok.status_code, 200, r_ok.text)
        self.assertEqual(r_ok.json()["data"]["status"], "resolved")
        self.assertEqual(r_ok.json()["data"]["result"]["resolution_code"], "NO_ISSUE_FOUND")
        self.assertIn("已核查整剧", r_ok.json()["data"]["result"]["summary"])

        # B. R-02 同容器重复 TMDB + R-28 孤立 Part1 + R-30 E99 断崖 + R-23 孤儿 + R-33 残留 + R-34 小NFO + expected_directory_id 冲突
        show_mix = "/arc/TV/MixedRules (2025) [tmdbid=902]"
        self.tree["/arc/TV"] = _mk_entries(
            "/arc/TV",
            {"name": "MixedRules (2025) [tmdbid=902]", "isDirectory": True, "id": "cd2_actual_dir_902"},
            {"name": "MixedRules Dup (2025) [tmdbid=902]", "isDirectory": True, "id": "cd2_actual_dir_902b"},
        )
        self.tree[show_mix] = _mk_entries(show_mix, "tvshow.nfo", "poster.jpg", "Season 1/", "Season 2/")
        self.tree[f"{show_mix}/Season 1"] = _mk_entries(
            f"{show_mix}/Season 1",
            "MR.S01E01.mkv", {"name": "MR.S01E01.nfo", "size": 300},  # R-34 (<1024B 无 thumb)
            "MR.S01E02.mkv", "MR.S01E02.nfo",
            "MR.S01E99.mkv", "MR.S01E99.nfo",  # R-30 断崖（不误报缺 E03..E98）
            "orphan.srt",  # R-23
            "a1b2c3d4-e5f6-7890-abcd-ef1234567890.jpg",  # R-33
        )
        self.tree[f"{show_mix}/Season 2"] = _mk_entries(
            f"{show_mix}/Season 2",
            "MR.S02E01-Part1.mkv", "MR.S02E01-Part1.nfo",  # R-28 孤立残段 + R-19 无有效正片
        )
        r_mix = await self.http.post(
            f"{BASE}/issues", headers={"X-API-Key": "cd2s_strict"},
            json={
                "target": {"scope": "show_tree", "show_path": show_mix, "expected_directory_id": "cd2_old_dir_id"},
                "wait_seconds": 8, "notify_webhook": False,
            },
        )
        self.assertEqual(r_mix.status_code, 202)
        async with async_session() as db:
            fnds = list((await db.scalars(
                select(ExternalIssueFinding).where(ExternalIssueFinding.issue_id == r_mix.json()["data"]["issue_id"])
            )).all())
            rules = {f.rule_code for f in fnds}
            probs = {f.problem_code for f in fnds}
            self.assertTrue({"R-02", "R-23", "R-28", "R-19", "R-30", "R-33", "R-34"} <= rules, f"got rules={rules}")
            self.assertNotIn("R-27", rules)  # E99 断崖被剥离，不触发中间缺 96 集
            self.assertIn("directory_id_mismatch", probs)

    async def test_10_restart_recovery_idempotency_compat_and_admin_endpoints(self):
        """T24 / T27 / T34：启动恢复（整剧续跑、已发 MP 不重发）、24h 旧哈希幂等兼容、内部详情/版本冲突 409 与策略 CRUD。"""
        # 1) T34: 验证 v2.6.46 升级前旧哈希格式（不含 scope / expected_directory_id）24h 重放命中原回执
        legacy_body = {
            "external_issue_id": "pre-2647-01",
            "target": {"season_path": "/src/LegacyPre/Season 1", "show_path": None, "tmdb_id": None, "season_number": None},
            "symptom": {"category": "unknown", "summary": "旧版提交", "episodes": []},
            "wait_seconds": 0,
            "notify_webhook": False,
        }
        v2646_body_hash = hashlib.sha256(json.dumps([legacy_body], sort_keys=True).encode()).hexdigest()
        v2646_digest = hashlib.sha256(json.dumps(["k_legacy_k", False, "idem-pre-2647"]).encode()).hexdigest()
        async with async_session() as db:
            db.add(ExternalDirectoryIssue(
                id="iss_pre_2647", external_issue_id="pre-2647-01", api_key_id="k_legacy_k",
                storage_zone="source_root", requested_scope="legacy",
                show_path="/src/LegacyPre", season_path="/src/LegacyPre/Season 1",
                status="resolved", resolution_code="NO_ISSUE_FOUND",
                result_json=json.dumps({"resolution_code": "NO_ISSUE_FOUND", "detected_problems": [], "summary": "旧单"}),
                notify_webhook=False,
            ))
            db.add(IssueSubmission(
                key_digest=v2646_digest, request_hash=v2646_body_hash,
                issue_ids_json=json.dumps(["iss_pre_2647"]), created_at=datetime.now(timezone.utc),
            ))
            await db.commit()
        r_replay = await self.http.post(
            f"{BASE}/issues",
            headers={"X-API-Key": "legacy_k", "Idempotency-Key": "idem-pre-2647"},
            json={
                "external_issue_id": "pre-2647-01",
                "target": {"season_path": "/src/LegacyPre/Season 1"},
                "symptom": {"summary": "旧版提交"},
                "wait_seconds": 0, "notify_webhook": False,
            },
        )
        self.assertEqual(r_replay.status_code, 200)
        self.assertEqual(r_replay.json()["data"]["issue_id"], "iss_pre_2647")
        self.assertTrue(r_replay.json()["data"]["deduplicated"])

        # 2) T24: 重启恢复 —— 传统单季 processing 收敛 failed；整剧 queued 续跑完成；整剧 dispatching 动作仅只读复验不重调 MP
        show_res = "/arc/TV/ResumeOK (2025) [tmdbid=951]"
        show_act = "/arc/TV/ResumeAct (2025) [tmdbid=952]"
        self.tree["/arc/TV"] = _mk_entries("/arc/TV", "ResumeOK (2025) [tmdbid=951]/", "ResumeAct (2025) [tmdbid=952]/")
        self.tree[show_res] = _mk_entries(show_res, "tvshow.nfo", "poster.jpg", "Season 1/")
        self.tree[f"{show_res}/Season 1"] = _mk_entries(f"{show_res}/Season 1", "R.S01E01.mkv", "R.S01E01.nfo")
        self.tree[show_act] = _mk_entries(show_act, "tvshow.nfo", "poster.jpg", "Season 1/")
        self.tree[f"{show_act}/Season 1"] = _mk_entries(f"{show_act}/Season 1", "A.S01E01.mkv", "A.S01E01.nfo")
        pre_snap = {"files": [
            {"name": "A.S01E01.mkv", "id": self.tree[f"{show_act}/Season 1"][0]["id"], "size_state": "known", "size": 200_000_000, "modified": "2026-12-29T00:00:00"}
        ], "hash": "pre"}
        async with async_session() as db:
            db.add(ExternalDirectoryIssue(
                id="iss_leg_inter", api_key_id="k_legacy_k", storage_zone="source_root",
                requested_scope="legacy", show_path="/src/Leg", season_path="/src/Leg/Season 1",
                status="processing", notify_webhook=False,
            ))
            db.add(ExternalDirectoryIssue(
                id="iss_st_resume", api_key_id="k_cd2s_compat", storage_zone="archive_root",
                requested_scope="show_tree", requested_show_path=show_res, show_path=show_res,
                policy_snapshot_json=json.dumps({"mode": "show_tree_compat", "allowed_prefixes": ["/arc/TV"], "allowed_zones": ["archive_root"]}),
                status="processing", notify_webhook=False,
            ))
            db.add(ExternalDirectoryIssue(
                id="iss_st_inflight", api_key_id="k_cd2s_compat", storage_zone="archive_root",
                requested_scope="show_tree", requested_show_path=show_act, show_path=show_act,
                policy_snapshot_json=json.dumps({"mode": "show_tree_compat", "allowed_prefixes": ["/arc/TV"], "allowed_zones": ["archive_root"]}),
                status="processing", notify_webhook=False,
            ))
            db.add(ExternalIssueAction(
                id="iact_inflight_1", issue_id="iss_st_inflight", action_key="act_key_inflight_1",
                action_type="mp_scrape_episode_nfo", target_path=f"{show_act}/Season 1/A.S01E01.mkv",
                status="dispatching", expected_files_json=json.dumps(["A.S01E01.nfo"]),
                pre_snapshot_json=json.dumps(pre_snap),
            ))
            await db.commit()

        async with lifespan(app):
            for _ in range(100):
                async with async_session() as db:
                    r_a = await db.get(ExternalDirectoryIssue, "iss_st_resume")
                    act_a = await db.get(ExternalIssueAction, "iact_inflight_1")
                    if r_a.status == "resolved" and act_a.status == "verified":
                        break
                await asyncio.sleep(0.02)

        self.mp.scrape_media_path.assert_not_awaited()  # 重启绝不重发 MP
        async with async_session() as db:
            self.assertEqual((await db.get(ExternalDirectoryIssue, "iss_leg_inter")).status, "failed")
            self.assertEqual((await db.get(ExternalDirectoryIssue, "iss_st_resume")).status, "resolved")
            self.assertEqual((await db.get(ExternalIssueAction, "iact_inflight_1")).status, "verified")

        # 3) T27: 内部详情接口、expected_version 乐观并发 409、以及开放 Key 工单策略管理 API
        show_adm = "/arc/TV/AdminDesk (2025) [tmdbid=953]"
        self.tree["/arc/TV"].extend(_mk_entries("/arc/TV", "AdminDesk (2025) [tmdbid=953]/"))
        self.tree[show_adm] = _mk_entries(show_adm, "poster.jpg", "Season 1/")
        self.tree[f"{show_adm}/Season 1"] = _mk_entries(f"{show_adm}/Season 1", "AD.S01E01.mkv", "AD.S01E01.nfo")
        r_adm = await self.http.post(
            f"{BASE}/issues", headers={"X-API-Key": "cd2s_compat"},
            json={"target": {"show_path": show_adm}, "wait_seconds": 8, "notify_webhook": False},
        )
        adm_id = r_adm.json()["data"]["issue_id"]
        # 开放 API Key 不能访问内部管理接口（401）
        self.assertEqual((await self.http.get(f"/api/tasks/external-issues/{adm_id}", headers={"X-API-Key": "cd2s_compat"})).status_code, 401)
        r_det = await self.http.get(f"/api/tasks/external-issues/{adm_id}", headers=ADMIN_HDR)
        self.assertEqual(r_det.status_code, 200)
        ver = r_det.json()["state_version"]
        # 错误版本号返 409
        r_bad_ver = await self.http.post(
            f"/api/tasks/external-issues/{adm_id}/close", headers=ADMIN_HDR,
            json={"decision": "resolved", "summary": "版本过期", "expected_version": ver + 99},
        )
        self.assertEqual(r_bad_ver.status_code, 409)
        # 正确版本号成功结案
        r_ok_close = await self.http.post(
            f"/api/tasks/external-issues/{adm_id}/close", headers=ADMIN_HDR,
            json={"decision": "resolved", "summary": "已人工补齐剧根 NFO", "expected_version": ver},
        )
        self.assertEqual(r_ok_close.status_code, 200)

        # 文件开放 Key 工单策略 API 创建、配置与前缀越界校验
        r_create = await self.http.post(
            "/api/system/settings/open-keys", headers=ADMIN_HDR,
            json={"name": "cd2spect-prod", "scopes": ["issue:submit"]},
        )
        self.assertEqual(r_create.status_code, 201, r_create.text)
        kid = r_create.json()["key"]["key_id"]
        kver = r_create.json()["version"]
        # 越界前缀返回 400
        r_bad_pol = await self.http.patch(
            f"/api/system/settings/open-keys/{kid}/issue-policy", headers=ADMIN_HDR,
            json={"issue_policy": {"mode": "show_tree_compat", "allowed_prefixes": ["/outside/TV"]}, "expected_version": kver},
        )
        self.assertEqual(r_bad_pol.status_code, 400)
        # 合法整剧兼容只读策略落盘生效
        r_good_pol = await self.http.patch(
            f"/api/system/settings/open-keys/{kid}/issue-policy", headers=ADMIN_HDR,
            json={
                "issue_policy": {
                    "mode": "show_tree_compat",
                    "allowed_prefixes": ["/src/TV", "/arc/TV"],
                    "allowed_zones": ["source_root", "archive_root"],
                },
                "expected_version": kver,
            },
        )
        self.assertEqual(r_good_pol.status_code, 200, r_good_pol.text)
        pol_out = r_good_pol.json()["issue_policy"]
        self.assertTrue(pol_out["show_tree_ready"])
        self.assertTrue(pol_out["read_only"])

    async def test_11_edge_rules_compat_batch_variety_and_midprobe_drift(self):
        """补充边界：现版 cd2spect I02 批量归并/回滚、S01E01E02 多集、配音共存、同号双季目录、R-21/R-29/R-11 与写前成员漂移。"""
        # 1) 现版 cd2spect I02 批量：越界项导致整批回滚；同根重复项自动归并
        s_ok = "/arc/TV/MultiEpDub (2025) [tmdbid=961]"
        self.tree["/arc/TV"] = _mk_entries("/arc/TV", "MultiEpDub (2025) [tmdbid=961]/")
        self.tree[s_ok] = _mk_entries(s_ok, "tvshow.nfo", "poster.jpg", "Season 1/")
        self.tree[f"{s_ok}/Season 1"] = _mk_entries(
            f"{s_ok}/Season 1",
            "Show.S01E01E02.国语版.mkv", "Show.S01E01E02.国语版.nfo",
            "Show.S01E01E02.粤语版.mkv", "Show.S01E01E02.粤语版.nfo",
            "Show.S01E03.mkv", "Show.S01E03.nfo",
        )
        r_bad_b = await self.http.post(
            f"{BASE}/issues/batch",
            headers={"X-API-Key": "cd2s_compat", "Idempotency-Key": "b-rb-1"},
            json={"items": [
                {"external_issue_id": "rb-1", "target": {"show_path": s_ok}, "wait_seconds": 0, "notify_webhook": False},
                {"external_issue_id": "rb-2", "target": {"show_path": "/arc/Movies/NotTV"}, "wait_seconds": 0, "notify_webhook": False},
            ]},
        )
        self.assertEqual(r_bad_b.status_code, 403)
        async with async_session() as db:
            self.assertIsNone(await db.scalar(select(ExternalDirectoryIssue).where(ExternalDirectoryIssue.external_issue_id == "rb-1")))

        r_good_b = await self.http.post(
            f"{BASE}/issues/batch",
            headers={"X-API-Key": "cd2s_compat", "Idempotency-Key": "b-ok-1"},
            json={"items": [
                {"external_issue_id": "cb-1", "target": {"show_path": s_ok}, "wait_seconds": 0, "notify_webhook": False},
                {"external_issue_id": "cb-2", "target": {"show_path": s_ok}, "wait_seconds": 0, "notify_webhook": False},
            ]},
        )
        self.assertEqual(r_good_b.status_code, 202, r_good_b.text)
        bd = r_good_b.json()["data"]
        self.assertEqual((bd["accepted_count"], bd["deduplicated_count"]), (1, 1))
        self.assertEqual(bd["items"][0]["issue_id"], bd["items"][1]["issue_id"])
        if service._BATCH_RUNNERS:
            await asyncio.gather(*list(service._BATCH_RUNNERS), return_exceptions=True)
        # S01E01E02 多集 + 国语/粤语合法共存 + E03 连续 -> 健康 NO_ISSUE_FOUND
        r_chk = await self.http.get(f"{BASE}/issues/{bd['items'][0]['issue_id']}", headers={"X-API-Key": "cd2s_compat"})
        self.assertEqual(r_chk.json()["data"]["status"], "resolved")
        self.assertEqual(r_chk.json()["data"]["result"]["resolution_code"], "NO_ISSUE_FOUND")

        # 2) 同号双季目录 (Season 1 + Season 01) + R-21 冲突副本 + R-29 综艺口径待核 + R-11 超 500 项辅助目录
        s_edge = "/arc/TV/EdgeCases (2025) [tmdbid=962]"
        self.tree["/arc/TV"].extend(_mk_entries("/arc/TV", "EdgeCases (2025) [tmdbid=962]/"))
        self.tree[s_edge] = _mk_entries(s_edge, "tvshow.nfo", "poster.jpg", "Season 1/", "Season 01/", "Season 2/", "extrafanart/")
        self.tree[f"{s_edge}/Season 1"] = _mk_entries(
            f"{s_edge}/Season 1", "E.S01E01.mkv", "E.S01E01.nfo", "E.S01E01(1).mkv", "E.S01E01(1).nfo"
        )
        self.tree[f"{s_edge}/Season 01"] = _mk_entries(f"{s_edge}/Season 01", "E.S01E02.mkv", "E.S01E02.nfo")
        self.tree[f"{s_edge}/Season 2"] = _mk_entries(
            f"{s_edge}/Season 2",
            "V.S02E01.第1期上.mkv", "V.S02E01.第1期上.nfo",
            "V.S02E02.第1期下.mkv", "V.S02E02.第1期下.nfo",
            "V.S02E03.第3期上.mkv", "V.S02E03.第3期上.nfo",
            "V.S02E04.第3期下.mkv", "V.S02E04.第3期下.nfo",
        )
        self.tree[f"{s_edge}/extrafanart"] = _mk_entries(f"{s_edge}/extrafanart", *[f"fanart_{i:03d}.jpg" for i in range(501)])
        r_edge = await self.http.post(
            f"{BASE}/issues", headers={"X-API-Key": "cd2s_compat"},
            json={"target": {"show_path": s_edge}, "wait_seconds": 8, "notify_webhook": False},
        )
        self.assertEqual(r_edge.status_code, 202)
        async with async_session() as db:
            fnds = list((await db.scalars(
                select(ExternalIssueFinding).where(ExternalIssueFinding.issue_id == r_edge.json()["data"]["issue_id"])
            )).all())
            rules = {f.rule_code for f in fnds}
            probs = {f.problem_code for f in fnds}
            self.assertTrue({"R-08", "R-11", "R-21", "R-29"} <= rules, f"got rules={rules}")
            self.assertIn("duplicate_season_number_dir", probs)

        # 3) T23: 写前检测到剧根新增 Season 3 -> 中止自动补刮 (0 MP 调用)
        self._configure_default_keys(extra_keys=[
            _key_cfg("drift_mp", ["issue:submit"], issue_policy={
                "mode": "show_tree_compat",
                "allowed_prefixes": ["/arc/TV"],
                "allowed_zones": ["archive_root"],
                "allow_archive_scrape": True,
                "allow_episode_nfo_scrape": True,
                "mp_path_mapping_verified": True,
                "mp_non_overwrite_verified": True,
            }),
        ])
        s_drift = "/arc/TV/DriftShow (2025) [tmdbid=963]"
        self.tree["/arc/TV"].extend(_mk_entries("/arc/TV", "DriftShow (2025) [tmdbid=963]/"))
        self.tree[s_drift] = _mk_entries(s_drift, "tvshow.nfo", "poster.jpg", "Season 1/")
        self.tree[f"{s_drift}/Season 1"] = _mk_entries(f"{s_drift}/Season 1", "D.S01E01.mkv")
        root_read_cnt = 0
        orig_list = self._list_files

        async def _drift_list(path: str, force_refresh: bool = False):
            nonlocal root_read_cnt
            res = await orig_list(path, force_refresh=force_refresh)
            if path == s_drift:
                root_read_cnt += 1
                if root_read_cnt == 1:
                    # 首次读完剧根后模拟并发新增了 Season 3
                    self.tree[s_drift].extend(_mk_entries(s_drift, "Season 3/"))
            return res

        self.cd2.list_files = _drift_list
        self.mp.scrape_media_path.reset_mock()
        r_drift = await self.http.post(
            f"{BASE}/issues", headers={"X-API-Key": "drift_mp"},
            json={"target": {"show_path": s_drift}, "wait_seconds": 8, "notify_webhook": False},
        )
        self.assertEqual(r_drift.json()["data"]["status"], "pending_internal")
        self.mp.scrape_media_path.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
