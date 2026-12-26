"""v2.6.46 开放网关与工单受理。使用隔离 SQLite、ASGI 和内存回调，禁止访问远端。"""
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
from unittest.mock import AsyncMock, patch

import httpx
from sqlalchemy import select, update

tmp = tempfile.TemporaryDirectory(prefix="mf-2646-api-", ignore_cleanup_errors=True)
os.environ.update(
    MEDIAFLOW_ISOLATED_TEST="1", MF_DATA_DIR=tmp.name, MF_SOURCE_ROOT="/source",
    MF_ARCHIVE_ROOT="/archive", MF_AUTH_TOKEN="", MF_OPEN_API_KEYS="",
    MF_OPEN_API_KEYS_FILE=str(Path(tmp.name) / "test-keys.json"),
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import get_settings
from app.core.open_api_auth import reset_open_api_rate_limits, scrub_nested_mapping
from app.database import async_session, engine, init_db
from app.main import app, file_handler, lifespan, root_logger
from app.models.external_issue import ExternalDirectoryIssue as Issue, IssueSubmission, OpenPtSearchJob
from app.services import open_issue_service as issues

BASE = "/api/open/v1"
CALLBACK = "https://notify.example.invalid/terminal"


def fixture(key, scope="issue:submit", **kwargs):
    return dict(key_id=key, key_sha256=hashlib.sha256(key.encode()).hexdigest(),
                scopes=[scope], read_qps=100, **kwargs)


def target(name="申请"):
    return {"target": {"season_path": f"/source/{name}/Season 0"}, "wait_seconds": 0}


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await init_db()
        reset_open_api_rate_limits()
        self.configure(fixture("alpha"), fixture("bravo"), fixture("viewer", "read:all"))
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")
        self.addAsyncCleanup(self.http.aclose)

    @staticmethod
    def configure(*keys):
        os.environ["MF_OPEN_API_KEYS"] = json.dumps(keys)
        get_settings.cache_clear()

    @classmethod
    def tearDownClass(cls):
        asyncio.run(engine.dispose())
        root_logger.removeHandler(file_handler)
        file_handler.close()
        tmp.cleanup()

    async def post(self, body, key="alpha", idem=None, batch=False):
        headers = {"X-API-Key": key}
        if idem is not None:
            headers["Idempotency-Key"] = idem
        return await self.http.post(BASE + ("/issues/batch" if batch else "/issues"), headers=headers, json=body)

    async def test_auth_precedes_parsing_and_counts_once(self):
        invalid = await self.http.post("/api/system/settings/open-keys", json={
            "name": "测试回调", "scopes": ["issue:submit"], "webhook_url": CALLBACK,
        })
        self.assertEqual(invalid.status_code, 400)
        self.assertFalse(Path(os.environ["MF_OPEN_API_KEYS_FILE"]).exists())
        self.configure()
        for path in ("/unknown", "/issues", "/openapi.json"):
            r = await self.http.post(BASE + path, content=b"{", headers={"Content-Type": "application/json"})
            self.assertEqual((r.status_code, r.json()["error"]["code"]), (503, "OPEN_API_DISABLED"))
        self.configure(fixture("bad", expires_at="bad"), fixture("viewer", "read:all", rate_limit={"read_qps": 1}))
        self.assertEqual((await self.post(target(), key="bad")).status_code, 401)
        with patch("app.core.open_api_auth.time") as clock:
            clock.monotonic.return_value = 120.0
            h = {"Authorization": "Bearer viewer", "X-Request-Id": "client-req-001"}
            first = await self.http.get(BASE + "/openapi.json", headers=h)
            self.assertEqual(first.status_code, 200)
            self.assertEqual(first.headers["cache-control"], "no-store")
            limit = await self.http.get(BASE + "/tasks", headers=h)
            self.assertEqual(limit.status_code, 429)
            self.assertEqual(limit.headers["retry-after"], "1")
            self.assertEqual(limit.json()["meta"]["request_id"], h["X-Request-Id"])
        schema = first.json()
        self.assertEqual(schema["info"]["version"], "2.6.46")
        self.assertEqual(len([op for path in schema["paths"].values() for op in path]), 18)
        self.assertEqual(schema["paths"]["/pt/sites"]["get"]["x-any-of-scopes"], ["pt:search", "read:all"])
        self.assertNotIn("external-issues", json.dumps(schema))
        def check_refs(value):
            if isinstance(value, list):
                for item in value:
                    check_refs(item)
            if isinstance(value, dict):
                if "$ref" in value:
                    node = schema
                    for part in value["$ref"].removeprefix("#/").split("/"):
                        node = node[part]
                for item in value.values():
                    check_refs(item)
        check_refs(schema)

    async def test_rollback_and_batch_identity(self):
        with patch.object(issues, "_process_single_issue", new_callable=AsyncMock) as inspect:
            valid = target("batch")
            bad = {"items": [valid, {"target": {"season_path": "/outside"}}]}
            self.assertEqual((await self.post({"target": {}})).status_code, 400)
            for field in ("webhook_url", "delete_files", "strategy"):
                self.assertEqual((await self.post(dict(valid, **{field: "not-allowed"}))).status_code, 422)
            self.assertEqual((await self.post(bad, batch=True, idem="same")).status_code, 403)
            async with async_session() as db:
                self.assertFalse(await db.scalar(select(Issue).where(Issue.season_path == valid["target"]["season_path"])))
            inspect.assert_not_called()
            payload = {"items": [valid, valid, target("batch02")]}
            r = await self.post(payload, batch=True, idem="same")
            self.assertEqual(r.status_code, 202, r.text)
            data = r.json()["data"]
            self.assertEqual((data["accepted_count"], data["deduplicated_count"]), (2, 1))
            self.assertEqual(data["items"][0]["issue_id"], data["items"][1]["issue_id"])
            await asyncio.gather(*issues._BATCH_RUNNERS)
            self.assertEqual(inspect.await_count, 2)
            self.assertEqual((await self.post(payload, batch=True, idem="same")).json()["data"]["accepted_count"], 0)
            mismatch = await self.post({"items": [valid]}, batch=True, idem="same")
            self.assertEqual(mismatch.status_code, 409)
            self.assertEqual(inspect.await_count, 2)

    async def test_parallel_single_registration_and_scoped_replay(self):
        body = target("parallel")
        with patch.object(issues, "_process_single_issue", new_callable=AsyncMock) as inspect:
            responses = await asyncio.gather(*(self.post(body, idem=f"one-{i % 2}") for i in range(6)))
            self.assertTrue(all(r.status_code == 202 for r in responses))
            paths = {r.headers["location"] for r in responses}
            self.assertEqual(len(paths), 1)
            inspect.assert_awaited_once()
            path = paths.pop()
            other = await self.post(body, key="bravo", idem="one-0")
            self.assertNotEqual(other.headers["location"], path)
            self.assertEqual((await self.http.get(path, headers={"X-API-Key": "bravo"})).status_code, 404)
            self.assertEqual((await self.http.get(path, headers={"X-API-Key": "viewer"})).status_code, 200)
            for key, total in [("alpha", 1), ("bravo", 1), ("viewer", 2)]:
                result = await self.http.get(BASE + "/issues", params=body["target"], headers={"X-API-Key": key})
                self.assertEqual(result.json()["meta"]["pagination"]["total"], total)
            async with async_session() as db:
                await db.execute(update(Issue).where(Issue.id == path.split("/")[-1]).values(status="resolved"))
                await db.commit()
            for i in (0, 1):
                replay = await self.post(body, idem=f"one-{i}")
                self.assertEqual(replay.status_code, 200)
                self.assertEqual(replay.json()["data"]["issue_id"], path.split("/")[-1])
            self.assertEqual((await self.post(dict(body, notify_webhook=False), idem="one-0")).status_code, 409)
            async with async_session() as db:
                await db.execute(update(IssueSubmission).values(created_at=datetime.now(timezone.utc)-timedelta(hours=25)))
                await db.commit()
            self.assertNotEqual((await self.post(body, idem="one-0")).headers["location"], path)

    async def test_single_delivery_no_db_lock_and_restart(self):
        self.configure(fixture("alpha", webhook_url=CALLBACK, webhook_secret="fixture"))
        async with async_session() as db:
            for suffix, state, delivery in [
                ("done", "resolved", "pending"), ("interrupted", "processing", "pending"),
                ("unknown", "failed", "sending"), ("waiting", "pending_internal", "pending"),
            ]:
                db.add(Issue(id="iss_"+suffix, api_key_id="alpha", webhook_target_url=CALLBACK,
                             status=state, webhook_status=delivery))
            db.add(OpenPtSearchJob(id="ptjob_queued", status="queued", api_key_id="alpha"))
            await db.commit()
        async def accept(url, body, headers):
            self.assertEqual(url, CALLBACK)
            async with async_session() as db:
                await db.execute(update(Issue).where(Issue.id == "iss_done").values(external_issue_id="receipt"))
                await db.commit()
            return httpx.Response(204)
        with patch("app.services.open_pt_search_service._send_webhook_http_post", side_effect=accept) as sink:
            await asyncio.wait_for(asyncio.gather(*(issues._maybe_fire_issue_webhook("iss_done") for _ in range(4))), 5)
            sink.assert_awaited_once()
            async with lifespan(app):
                for _ in range(150):
                    async with async_session() as db:
                        if (await db.get(Issue, "iss_interrupted")).webhook_status == "delivered":
                            break
                    await asyncio.sleep(0.02)
                self.assertEqual(sink.await_count, 2)
            async with async_session() as db:
                self.assertEqual((await db.get(Issue, "iss_interrupted")).webhook_status, "delivered")
                self.assertEqual((await db.get(Issue, "iss_done")).external_issue_id, "receipt")
                self.assertEqual((await db.get(Issue, "iss_unknown")).webhook_status, "failed")
                self.assertEqual((await db.get(Issue, "iss_waiting")).status, "pending_internal")
                self.assertEqual((await db.get(OpenPtSearchJob, "ptjob_queued")).status, "failed")

    def test_private_fields_and_urls(self):
        data = scrub_nested_mapping({
            "magnet": "private", "cookie": "private", "token": "private", "auth_token": "private",
            "notes": ["https://me:private@site.example/p?id=1&PassKey=private", "magnet:?xt=private",
                      "mp_token=private", "Bearer private", "Authorization=Bearer private"], "has_download_enclosure": True,
        })
        self.assertNotIn("private", str(data))
        self.assertTrue(data["has_download_enclosure"])


if __name__ == "__main__":
    unittest.main()
