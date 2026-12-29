"""v2.6.48 Open API v1 · I02 批量工单方案 B（结构化错误明细 + 只读预校验全量收集 + 原子事务）专项验收。

完全离线，使用隔离 SQLite 数据库、ASGI 传输与内存 Mock，零外网调用。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from sqlalchemy import func, select

_TMP = tempfile.TemporaryDirectory(prefix="mf-2648-i02-", ignore_cleanup_errors=True)
os.environ.update(
    MEDIAFLOW_ISOLATED_TEST="1",
    MF_DATA_DIR=_TMP.name,
    MF_SOURCE_ROOT="/src",
    MF_ARCHIVE_ROOT="/arc",
    MF_LIBRARY_ROOT="/arc",
    MF_AUTH_TOKEN="",
    MF_OPEN_API_KEYS="",
    MF_OPEN_API_KEYS_FILE=str(Path(_TMP.name) / "open-keys.json"),
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import get_settings
from app.core.open_api_auth import reset_open_api_rate_limits
from app.database import async_session, engine, init_db
from app.main import app, file_handler, root_logger
from app.models.external_issue import (
    ExternalDirectoryIssue,
    ExternalIssueAlias,
    ExternalIssueJob,
    IssueSubmission,
)
from app.models.season import SeasonRecord
from app.models.task import Task
from app.services import open_issue_service as issues

BASE = "/api/open/v1"


def _key_entry(key: str, scopes: list[str] | None = None, **extra) -> dict:
    return {
        "key_id": key,
        "key_sha256": hashlib.sha256(key.encode("utf-8")).hexdigest(),
        "scopes": scopes or ["issue:submit", "read:all"],
        "read_qps": 200,
        **extra,
    }


class I02BatchValidationPlanBTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await init_db()
        reset_open_api_rate_limits()
        self._configure_keys()
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        )
        self.addAsyncCleanup(self.http.aclose)

    @staticmethod
    def _configure_keys():
        keys = [
            _key_entry("legacy_key", ["issue:submit", "read:all"]),
            _key_entry(
                "compat_key",
                ["issue:submit", "read:all"],
                issue_policy={
                    "mode": "show_tree_compat",
                    "allowed_prefixes": ["/arc/TV", "/src/TV"],
                    "allowed_zones": ["archive_root", "source_root"],
                },
            ),
            _key_entry(
                "strict_key",
                ["issue:submit", "read:all"],
                issue_policy={
                    "mode": "show_tree_strict",
                    "allowed_prefixes": ["/arc/TV"],
                    "allowed_zones": ["archive_root"],
                },
            ),
            _key_entry("readonly_key", ["read:all"]),
        ]
        os.environ["MF_OPEN_API_KEYS"] = json.dumps(keys)
        get_settings.cache_clear()

    @classmethod
    def tearDownClass(cls):
        asyncio.run(engine.dispose())
        root_logger.removeHandler(file_handler)
        file_handler.close()
        _TMP.cleanup()

    async def _db_counts(self) -> tuple[int, int, int, int]:
        async with async_session() as db:
            n_issues = int(await db.scalar(select(func.count()).select_from(ExternalDirectoryIssue)) or 0)
            n_aliases = int(await db.scalar(select(func.count()).select_from(ExternalIssueAlias)) or 0)
            n_jobs = int(await db.scalar(select(func.count()).select_from(ExternalIssueJob)) or 0)
            n_subs = int(await db.scalar(select(func.count()).select_from(IssueSubmission)) or 0)
            return n_issues, n_aliases, n_jobs, n_subs

    async def test_01_openapi_schema_backward_compatible_error_detail(self):
        r = await self.http.get(f"{BASE}/openapi.json", headers={"X-API-Key": "readonly_key"})
        self.assertEqual(r.status_code, 200, r.text)
        schema = r.json()
        self.assertEqual(schema["info"]["version"], "2.6.49")
        detail_schema = schema["components"]["schemas"]["OpenApiErrorDetail"]
        self.assertEqual(set(detail_schema.get("required") or []), {"field", "reason"})
        props = detail_schema["properties"]
        for k in ("field", "reason", "index", "code", "external_issue_id"):
            self.assertIn(k, props)

    async def test_02_422_validation_error_batch_item_and_global_boundaries(self):
        payload = {
            "items": [
                {"external_issue_id": "cd2s-0", "target": {"show_path": "/src/Show0"}},
                {"external_issue_id": "cd2s-1", "target": {"tmdb_id": 0}},
                {
                    "external_issue_id": "cd2s-2",
                    "target": {"tmdb_id": 0},
                    "symptom": {"summary": "a" * 1001},
                },
                {"external_issue_id": "   ", "target": None},
                {"external_issue_id": "x" * 129, "target": {"show_path": "/src/Show4"}},
                {"external_issue_id": "cd2s-5", "target": {"show_path": "/src/Show5", "bad_extra": 1}},
                "not-an-object",
                {"external_issue_id": "cd2s-7?token=SECRET_VALUE", "target": {"tmdb_id": 0}},
            ]
        }
        r = await self.http.post(
            f"{BASE}/issues/batch",
            headers={"X-API-Key": "legacy_key"},
            json=payload,
        )
        self.assertEqual(r.status_code, 422, r.text)
        body = r.json()
        self.assertEqual(body["error"]["code"], "VALIDATION_ERROR")
        details = body["error"]["details"]
        by_field = {d["field"]: d for d in details}

        # items[1]
        d1 = by_field["items.1.target.tmdb_id"]
        self.assertEqual(d1["index"], 1)
        self.assertEqual(d1["code"], "VALIDATION_ERROR")
        self.assertEqual(d1["external_issue_id"], "cd2s-1")

        # items[2] 同一条目多字段错误均带 index=2 和 external_issue_id
        d2_a = by_field["items.2.target.tmdb_id"]
        d2_b = by_field["items.2.symptom.summary"]
        self.assertEqual((d2_a["index"], d2_a["code"], d2_a["external_issue_id"]), (2, "VALIDATION_ERROR", "cd2s-2"))
        self.assertEqual((d2_b["index"], d2_b["code"], d2_b["external_issue_id"]), (2, "VALIDATION_ERROR", "cd2s-2"))

        # items[3] 空白 external_issue_id 不回显
        d3 = by_field["items.3.target"]
        self.assertEqual((d3["index"], d3["code"]), (3, "VALIDATION_ERROR"))
        self.assertNotIn("external_issue_id", d3)

        # items[4] 超长非法 external_issue_id 不回显
        d4 = by_field["items.4.external_issue_id"]
        self.assertEqual((d4["index"], d4["code"]), (4, "VALIDATION_ERROR"))
        self.assertNotIn("external_issue_id", d4)

        # items[5] extra_forbidden 替换字段名为 unknown_field 并保留下标
        d5 = by_field["items.5.target.unknown_field"]
        self.assertEqual((d5["index"], d5["code"], d5["external_issue_id"]), (5, "VALIDATION_ERROR", "cd2s-5"))

        # items[6] 非对象条目
        d6 = by_field["items.6"]
        self.assertEqual((d6["index"], d6["code"]), (6, "VALIDATION_ERROR"))
        self.assertNotIn("external_issue_id", d6)

        # items[7] 脱敏 external_issue_id
        d7 = by_field["items.7.target.tmdb_id"]
        self.assertEqual(d7["index"], 7)
        self.assertNotIn("SECRET_VALUE", d7["external_issue_id"])
        self.assertIn("token=***", d7["external_issue_id"])

        # 批次级 / 请求头级 422 绝不伪造 index 或 external_issue_id
        for bad_req, extra_hdrs, expected_field in [
            ({"items": []}, {}, "items"),
            ({"items": [{"target": {"show_path": "/src/S"}}], "extra_top": 1}, {}, "unknown_field"),
            ({"items": [{"target": {"show_path": "/src/S"}}]}, {"Idempotency-Key": "k" * 129}, "Idempotency-Key"),
        ]:
            rg = await self.http.post(
                f"{BASE}/issues/batch",
                headers={"X-API-Key": "legacy_key", **extra_hdrs},
                json=bad_req,
            )
            self.assertEqual(rg.status_code, 422)
            gd = rg.json()["error"]["details"]
            self.assertTrue(any(d["field"] == expected_field for d in gd), gd)
            for d in gd:
                self.assertNotIn("index", d)
                self.assertNotIn("external_issue_id", d)

        # I01 单条 422 不伪造 index
        r_single = await self.http.post(
            f"{BASE}/issues",
            headers={"X-API-Key": "legacy_key"},
            json={"external_issue_id": "s-1", "target": {"tmdb_id": 0}},
        )
        self.assertEqual(r_single.status_code, 422)
        for d in r_single.json()["error"]["details"]:
            self.assertNotIn("index", d)

    async def test_03_batch_business_errors_collect_all_and_atomic_rollback(self):
        # 预置两个不同剧根共享 tmdb_id=80808 以触发 TARGET_AMBIGUOUS
        async with async_session() as db:
            t = Task(id="task_ambig", name="seed", source_path="/src", status="completed")
            db.add(t)
            db.add(SeasonRecord(
                id="sr_amb_1",
                task_id="task_ambig",
                show_name="AmbA",
                show_path="/src/AmbA",
                season_path="/src/AmbA/Season 1",
                season_number=1,
                tmdb_id="80808",
                local_episode_count=10,
                status="archive_ready",
            ))
            db.add(SeasonRecord(
                id="sr_amb_2",
                task_id="task_ambig",
                show_name="AmbB",
                show_path="/src/AmbB",
                season_path="/src/AmbB/Season 1",
                season_number=1,
                tmdb_id="80808",
                local_episode_count=10,
                status="archive_ready",
            ))
            await db.commit()

        before_counts = await self._db_counts()
        with patch.object(issues, "_process_single_issue", new_callable=AsyncMock) as mock_bg:
            batch_items = [
                {"external_issue_id": "ok-0", "target": {"show_path": "/src/GoodA"}, "wait_seconds": 0},
                {"external_issue_id": "ok-1", "target": {"season_path": "/src/GoodB/Season 1"}, "wait_seconds": 0},
                {"external_issue_id": "bad-2", "target": {"show_path": "/outside/TV/Show-C"}, "wait_seconds": 0},
                {"external_issue_id": "bad-3", "target": {}, "wait_seconds": 0},
                {"external_issue_id": "bad-4", "target": {"tmdb_id": 99999}, "wait_seconds": 0},
                {"external_issue_id": "bad-5", "target": {"tmdb_id": 80808}, "wait_seconds": 0},
                {
                    "external_issue_id": "bad-6",
                    "target": {
                        "show_path": "/src/GoodB",
                        "season_path": "/src/GoodB/Season 1",
                        "season_number": 2,
                    },
                    "wait_seconds": 0,
                },
                {"external_issue_id": "ok-7", "target": {"show_path": "/src/GoodC"}, "wait_seconds": 0},
            ]
            r = await self.http.post(
                f"{BASE}/issues/batch",
                headers={"X-API-Key": "legacy_key", "Idempotency-Key": "mix-biz-1"},
                json={"items": batch_items},
            )
            self.assertEqual(r.status_code, 403, r.text)
            err = r.json()["error"]
            self.assertEqual(err["code"], "PATH_OUT_OF_SANDBOX")
            self.assertEqual(err["message"], "批次校验失败，5 个条目不符合受理条件")
            details = err["details"]
            self.assertEqual([d["index"] for d in details], [2, 3, 4, 5, 6])
            self.assertEqual(
                [(d["index"], d["code"], d["field"], d["external_issue_id"]) for d in details],
                [
                    (2, "PATH_OUT_OF_SANDBOX", "items.2.target.show_path", "bad-2"),
                    (3, "INVALID_ARGUMENT", "items.3.target", "bad-3"),
                    (4, "TARGET_NOT_FOUND", "items.4.target.tmdb_id", "bad-4"),
                    (5, "TARGET_AMBIGUOUS", "items.5.target.tmdb_id", "bad-5"),
                    (6, "INVALID_ARGUMENT", "items.6.target.season_number", "bad-6"),
                ],
            )
            self.assertEqual(await self._db_counts(), before_counts)
            mock_bg.assert_not_called()

            # 调整坏项顺序：404 在 403 之前 -> 顶层状态与错误码沿用首个业务错误 404 TARGET_NOT_FOUND
            r_order = await self.http.post(
                f"{BASE}/issues/batch",
                headers={"X-API-Key": "legacy_key"},
                json={
                    "items": [
                        {"external_issue_id": "f404", "target": {"tmdb_id": 99999}},
                        {"external_issue_id": "f403", "target": {"show_path": "/outside/Show"}},
                    ]
                },
            )
            self.assertEqual(r_order.status_code, 404)
            err_order = r_order.json()["error"]
            self.assertEqual(err_order["code"], "TARGET_NOT_FOUND")
            self.assertEqual([d["index"] for d in err_order["details"]], [0, 1])

            # 仅单个坏项时，details 返回结构化条目且无漏写
            r_one = await self.http.post(
                f"{BASE}/issues/batch",
                headers={"X-API-Key": "legacy_key"},
                json={
                    "items": [
                        {"target": {"show_path": "/src/GoodOnly"}},
                        {"target": {"show_path": "/outside/SingleBad"}},
                    ]
                },
            )
            self.assertEqual(r_one.status_code, 403)
            one_err = r_one.json()["error"]
            self.assertEqual(len(one_err["details"]), 1)
            self.assertEqual(one_err["details"][0]["index"], 1)
            self.assertEqual(one_err["details"][0]["code"], "PATH_OUT_OF_SANDBOX")
            self.assertEqual(one_err["details"][0]["field"], "items.1.target.show_path")
            self.assertNotIn("external_issue_id", one_err["details"][0])
            self.assertIn("/outside/SingleBad", one_err["message"])
            self.assertEqual(await self._db_counts(), before_counts)
            mock_bg.assert_not_called()

    async def test_04_show_tree_conflicts_multi_field_and_cd2spect_quarantine_resubmit(self):
        with patch.object(issues, "_process_single_issue", new_callable=AsyncMock) as mock_bg:
            # 1) 预先登记一条整剧工单 db-ext-1
            r_seed = await self.http.post(
                f"{BASE}/issues",
                headers={"X-API-Key": "compat_key", "Idempotency-Key": "seed-ext-1"},
                json={
                    "external_issue_id": "db-ext-1",
                    "target": {"show_path": "/arc/TV/ExistingShow (2025) [tmdbid=101]"},
                    "wait_seconds": 0,
                    "notify_webhook": False,
                },
            )
            self.assertEqual(r_seed.status_code, 202, r_seed.text)
            if issues._ISSUE_BG_TASKS:
                await asyncio.gather(*list(issues._ISSUE_BG_TASKS.values()), return_exceptions=True)
            mock_bg.reset_mock()

            counts_before = await self._db_counts()
            orig_items = [
                {
                    "external_issue_id": "intra-dup",
                    "target": {"show_path": "/arc/TV/ShowGoodA (2025) [tmdbid=102]"},
                    "wait_seconds": 0,
                    "notify_webhook": False,
                },
                {
                    "external_issue_id": "db-ext-1",
                    "target": {"show_path": "/arc/TV/ShowMutated (2025) [tmdbid=103]"},
                    "wait_seconds": 0,
                    "notify_webhook": False,
                },
                {
                    "external_issue_id": "intra-dup",
                    "target": {"show_path": "/arc/TV/ShowConflictB (2025) [tmdbid=104]"},
                    "wait_seconds": 0,
                    "notify_webhook": False,
                },
                {
                    "external_issue_id": "out-prefix",
                    "target": {"show_path": "/arc/Movies/NotTV (2025)"},
                    "wait_seconds": 0,
                    "notify_webhook": False,
                },
                {
                    "external_issue_id": "multi-err",
                    "target": {
                        "scope": "show_tree",
                        "season_path": "/arc/TV/BadScope/Season 1",
                        "season_number": 1,
                    },
                    "wait_seconds": 0,
                    "notify_webhook": False,
                },
                {
                    "external_issue_id": "good-last",
                    "target": {"show_path": "/arc/TV/ShowGoodC (2025) [tmdbid=105]"},
                    "wait_seconds": 0,
                    "notify_webhook": False,
                },
            ]
            r_bad = await self.http.post(
                f"{BASE}/issues/batch",
                headers={"X-API-Key": "compat_key", "Idempotency-Key": "cd2s-batch-1"},
                json={"items": orig_items},
            )
            self.assertEqual(r_bad.status_code, 409, r_bad.text)
            err = r_bad.json()["error"]
            self.assertEqual(err["code"], "IDEMPOTENCY_CONFLICT")
            self.assertEqual(err["message"], "批次校验失败，4 个条目不符合受理条件")
            details = err["details"]
            self.assertEqual(
                [(d["index"], d["code"], d["field"], d["external_issue_id"]) for d in details],
                [
                    (1, "IDEMPOTENCY_CONFLICT", "items.1.external_issue_id", "db-ext-1"),
                    (2, "IDEMPOTENCY_CONFLICT", "items.2.external_issue_id", "intra-dup"),
                    (3, "PATH_OUT_OF_SANDBOX", "items.3.target.show_path", "out-prefix"),
                    (4, "INVALID_ARGUMENT", "items.4.target.show_path", "multi-err"),
                    (4, "INVALID_ARGUMENT", "items.4.target.season_path", "multi-err"),
                    (4, "INVALID_ARGUMENT", "items.4.target.season_number", "multi-err"),
                ],
            )
            self.assertEqual(await self._db_counts(), counts_before)
            mock_bg.assert_not_called()

            # 2) 模拟 cd2spect 第七节推荐流程：按 index 去重暂缓坏项，使用新幂等键重提合格条目（保留原 external_issue_id）
            bad_indices = {d["index"] for d in details if "index" in d}
            self.assertEqual(bad_indices, {1, 2, 3, 4})
            remaining = [item for idx, item in enumerate(orig_items) if idx not in bad_indices]
            r_retry = await self.http.post(
                f"{BASE}/issues/batch",
                headers={"X-API-Key": "compat_key", "Idempotency-Key": "cd2s-batch-2"},
                json={"items": remaining},
            )
            self.assertEqual(r_retry.status_code, 202, r_retry.text)
            data = r_retry.json()["data"]
            self.assertEqual((data["accepted_count"], data["deduplicated_count"]), (2, 0))
            self.assertEqual([x["external_issue_id"] for x in data["items"]], ["intra-dup", "good-last"])
            if issues._BATCH_RUNNERS:
                await asyncio.gather(*list(issues._BATCH_RUNNERS), return_exceptions=True)

            # 3) 批内相同 external_issue_id 且内容完全一致 -> 合法幂等复用
            same_item = {
                "external_issue_id": "same-ext-ok",
                "target": {"show_path": "/arc/TV/SameShow (2025) [tmdbid=106]"},
                "wait_seconds": 0,
                "notify_webhook": False,
            }
            r_dup_ok = await self.http.post(
                f"{BASE}/issues/batch",
                headers={"X-API-Key": "compat_key", "Idempotency-Key": "cd2s-same-ext"},
                json={"items": [same_item, same_item]},
            )
            self.assertEqual(r_dup_ok.status_code, 202, r_dup_ok.text)
            dup_data = r_dup_ok.json()["data"]
            self.assertEqual((dup_data["accepted_count"], dup_data["deduplicated_count"]), (1, 1))
            self.assertEqual(dup_data["items"][0]["issue_id"], dup_data["items"][1]["issue_id"])
            if issues._BATCH_RUNNERS:
                await asyncio.gather(*list(issues._BATCH_RUNNERS), return_exceptions=True)

            # 4) show_tree_strict 模式未传 scope -> 定位到 items.0.target.scope
            r_strict = await self.http.post(
                f"{BASE}/issues/batch",
                headers={"X-API-Key": "strict_key"},
                json={
                    "items": [
                        {"external_issue_id": "st-0", "target": {"show_path": "/arc/TV/ShowX"}},
                        {"external_issue_id": "st-1", "target": {"scope": "show_tree", "show_path": "/arc/Movies/Out"}},
                    ]
                },
            )
            self.assertEqual(r_strict.status_code, 400, r_strict.text)
            sd = r_strict.json()["error"]["details"]
            self.assertEqual(
                [(d["index"], d["code"], d["field"], d["external_issue_id"]) for d in sd],
                [
                    (0, "INVALID_ARGUMENT", "items.0.target.scope", "st-0"),
                    (1, "PATH_OUT_OF_SANDBOX", "items.1.target.show_path", "st-1"),
                ],
            )

    async def test_05_global_errors_phase_precedence_i01_compat_and_concurrency(self):
        with patch.object(issues, "_process_single_issue", new_callable=AsyncMock):
            # 1) 阶段优先级：前项路径越界 + 后项 422 -> 先返回 422
            r_422_first = await self.http.post(
                f"{BASE}/issues/batch",
                headers={"X-API-Key": "legacy_key"},
                json={
                    "items": [
                        {"external_issue_id": "p-0", "target": {"show_path": "/outside/Show"}},
                        {"external_issue_id": "p-1", "target": {"tmdb_id": 0}},
                    ]
                },
            )
            self.assertEqual(r_422_first.status_code, 422)
            self.assertEqual(r_422_first.json()["error"]["details"][0]["index"], 1)

            # 2) 批次幂等键冲突（全局错误）优先于条目业务校验，且 details=[] 不伪造下标
            valid_payload = {"items": [{"target": {"show_path": "/src/IdemOk"}, "wait_seconds": 0}]}
            r_ok = await self.http.post(
                f"{BASE}/issues/batch",
                headers={"X-API-Key": "legacy_key", "Idempotency-Key": "global-idem-1"},
                json=valid_payload,
            )
            self.assertEqual(r_ok.status_code, 202, r_ok.text)
            if issues._BATCH_RUNNERS:
                await asyncio.gather(*list(issues._BATCH_RUNNERS), return_exceptions=True)

            r_idem_conflict = await self.http.post(
                f"{BASE}/issues/batch",
                headers={"X-API-Key": "legacy_key", "Idempotency-Key": "global-idem-1"},
                json={"items": [{"target": {"show_path": "/outside/ConflictButGlobal"}}]},
            )
            self.assertEqual(r_idem_conflict.status_code, 409)
            self.assertEqual(r_idem_conflict.json()["error"]["code"], "IDEMPOTENCY_CONFLICT")
            self.assertEqual(r_idem_conflict.json()["error"]["details"], [])

            # 3) 批次幂等冲突 + 422 -> 422 优先
            r_idem_422 = await self.http.post(
                f"{BASE}/issues/batch",
                headers={"X-API-Key": "legacy_key", "Idempotency-Key": "global-idem-1"},
                json={"items": [{"target": {"show_path": "/src/IdemOk"}, "symptom": {"summary": "z" * 1001}}]},
            )
            self.assertEqual(r_idem_422.status_code, 422)

            # 4) 空白 Idempotency-Key / 鉴权失败 / 缺少 Scope -> 全局错误 details=[] 不伪造下标
            r_empty_idem = await self.http.post(
                f"{BASE}/issues/batch",
                headers={"X-API-Key": "legacy_key", "Idempotency-Key": "   "},
                json=valid_payload,
            )
            self.assertEqual(r_empty_idem.status_code, 400)
            self.assertEqual(r_empty_idem.json()["error"]["details"], [])

            r_unauth = await self.http.post(f"{BASE}/issues/batch", json=valid_payload)
            self.assertEqual(r_unauth.status_code, 401)
            self.assertEqual(r_unauth.json()["error"]["details"], [])

            r_scope = await self.http.post(
                f"{BASE}/issues/batch",
                headers={"X-API-Key": "readonly_key"},
                json=valid_payload,
            )
            self.assertEqual(r_scope.status_code, 403)
            self.assertEqual(r_scope.json()["error"]["code"], "FORBIDDEN_SCOPE")
            self.assertEqual(r_scope.json()["error"]["details"], [])

            # 5) I01 单条业务错误：返回结构化 field/code/external_issue_id，绝不伪造 index
            r_i01 = await self.http.post(
                f"{BASE}/issues",
                headers={"X-API-Key": "legacy_key"},
                json={"external_issue_id": "i01-bad", "target": {"show_path": "/outside/Single"}},
            )
            self.assertEqual(r_i01.status_code, 403)
            i01_details = r_i01.json()["error"]["details"]
            self.assertEqual(len(i01_details), 1)
            self.assertEqual(i01_details[0]["field"], "target.show_path")
            self.assertEqual(i01_details[0]["code"], "PATH_OUT_OF_SANDBOX")
            self.assertEqual(i01_details[0]["external_issue_id"], "i01-bad")
            self.assertNotIn("index", i01_details[0])

            # 6) 并发竞态复验：两批同时提交相同 external_issue_id 但正文不同，一批 202、另一批 409 且带结构化明细且零残留
            batch_a = {
                "items": [
                    {
                        "external_issue_id": "race-good-a",
                        "target": {"show_path": "/arc/TV/RaceGoodA (2025) [tmdbid=201]"},
                        "wait_seconds": 0,
                        "notify_webhook": False,
                    },
                    {
                        "external_issue_id": "race-ext-shared",
                        "target": {"show_path": "/arc/TV/RaceTargetA (2025) [tmdbid=202]"},
                        "wait_seconds": 0,
                        "notify_webhook": False,
                    },
                ]
            }
            batch_b = {
                "items": [
                    {
                        "external_issue_id": "race-good-b",
                        "target": {"show_path": "/arc/TV/RaceGoodB (2025) [tmdbid=203]"},
                        "wait_seconds": 0,
                        "notify_webhook": False,
                    },
                    {
                        "external_issue_id": "race-ext-shared",
                        "target": {"show_path": "/arc/TV/RaceTargetB (2025) [tmdbid=204]"},
                        "wait_seconds": 0,
                        "notify_webhook": False,
                    },
                ]
            }
            res_a, res_b = await asyncio.gather(
                self.http.post(
                    f"{BASE}/issues/batch",
                    headers={"X-API-Key": "compat_key", "Idempotency-Key": "race-k-a"},
                    json=batch_a,
                ),
                self.http.post(
                    f"{BASE}/issues/batch",
                    headers={"X-API-Key": "compat_key", "Idempotency-Key": "race-k-b"},
                    json=batch_b,
                ),
            )
            if issues._BATCH_RUNNERS:
                await asyncio.gather(*list(issues._BATCH_RUNNERS), return_exceptions=True)

            statuses = sorted([res_a.status_code, res_b.status_code])
            self.assertEqual(statuses, [202, 409])
            loser = res_a if res_a.status_code == 409 else res_b
            loser_good_ext = "race-good-a" if loser is res_a else "race-good-b"
            loser_err = loser.json()["error"]
            self.assertEqual(loser_err["code"], "IDEMPOTENCY_CONFLICT")
            self.assertEqual(len(loser_err["details"]), 1)
            self.assertEqual(loser_err["details"][0]["index"], 1)
            self.assertEqual(loser_err["details"][0]["code"], "IDEMPOTENCY_CONFLICT")
            self.assertEqual(loser_err["details"][0]["field"], "items.1.external_issue_id")
            self.assertEqual(loser_err["details"][0]["external_issue_id"], "race-ext-shared")
            # 确认失败批次中的 race-good-* 完全回滚，未留下部分工单
            async with async_session() as db:
                self.assertIsNone(
                    await db.scalar(
                        select(ExternalDirectoryIssue).where(
                            ExternalDirectoryIssue.external_issue_id == loser_good_ext
                        )
                    )
                )

    async def test_06_20_item_scale_legacy_multi_error_and_non_poisoning(self):
        with patch.object(issues, "_process_single_issue", new_callable=AsyncMock) as mock_bg:
            # 1) 20 条上限批次：全部 20 条业务失败均一次性汇总且保持 0..19 顺序
            items_20 = [
                {
                    "external_issue_id": f"max-{i:02d}",
                    "target": {"show_path": f"/outside/Show-{i:02d}"} if i % 2 == 0 else {"tmdb_id": 90000 + i},
                    "wait_seconds": 0,
                }
                for i in range(20)
            ]
            r20 = await self.http.post(
                f"{BASE}/issues/batch",
                headers={"X-API-Key": "legacy_key"},
                json={"items": items_20},
            )
            self.assertEqual(r20.status_code, 403, r20.text)
            err20 = r20.json()["error"]
            self.assertEqual(err20["message"], "批次校验失败，20 个条目不符合受理条件")
            self.assertEqual([d["index"] for d in err20["details"]], list(range(20)))
            self.assertEqual([d["external_issue_id"] for d in err20["details"]], [f"max-{i:02d}" for i in range(20)])

            # 2) legacy 模式单条目多字段错误：同时传非法 expected_directory_id + 越界 season_path + 越界 show_path
            r_leg_multi = await self.http.post(
                f"{BASE}/issues/batch",
                headers={"X-API-Key": "legacy_key"},
                json={
                    "items": [
                        {
                            "external_issue_id": "leg-multi",
                            "target": {
                                "expected_directory_id": "dir-1",
                                "season_path": "/outside/S/Season 1",
                                "show_path": "/outside/S",
                            },
                        }
                    ]
                },
            )
            self.assertEqual(r_leg_multi.status_code, 400, r_leg_multi.text)
            lm_details = r_leg_multi.json()["error"]["details"]
            self.assertEqual(
                [(d["index"], d["code"], d["field"]) for d in lm_details],
                [
                    (0, "INVALID_ARGUMENT", "items.0.target.expected_directory_id"),
                    (0, "PATH_OUT_OF_SANDBOX", "items.0.target.season_path"),
                    (0, "PATH_OUT_OF_SANDBOX", "items.0.target.show_path"),
                ],
            )

            # 3) 前项因路径越界失败时，其 external_issue_id 不应污染后项同号合法条目
            r_np = await self.http.post(
                f"{BASE}/issues/batch",
                headers={"X-API-Key": "compat_key"},
                json={
                    "items": [
                        {"external_issue_id": "shared-np", "target": {"show_path": "/arc/Movies/Bad"}},
                        {"external_issue_id": "shared-np", "target": {"show_path": "/arc/TV/ValidShow (2025) [tmdbid=301]"}},
                    ]
                },
            )
            self.assertEqual(r_np.status_code, 403, r_np.text)
            np_details = r_np.json()["error"]["details"]
            self.assertEqual(len(np_details), 1)
            self.assertEqual(np_details[0]["index"], 0)
            self.assertEqual(np_details[0]["code"], "PATH_OUT_OF_SANDBOX")
            mock_bg.assert_not_called()


if __name__ == "__main__":
    unittest.main()
