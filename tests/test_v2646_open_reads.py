"""v2.6.46 开放查询 R01–R09，使用临时数据库和进程内 HTTP。"""
import asyncio
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx

_TMP = TemporaryDirectory(prefix="mf-open-reads-")
_READ = "test-open-read-local"
os.environ.update(
    MEDIAFLOW_ISOLATED_TEST="1", MF_DATA_DIR=_TMP.name,
    MF_SOURCE_ROOT="/media/in", MF_ARCHIVE_ROOT="/media/out", MF_LIBRARY_ROOT="/media/out",
    MF_MP_URL="http://mp.invalid", MF_AUTH_TOKEN="",
    MF_OPEN_API_KEYS=json.dumps({"keys": [{
        "key_id": "qa_reads", "key_sha256": hashlib.sha256(_READ.encode()).hexdigest(),
        "enabled": True, "scopes": ["read:all"], "rate_limit": {"read_qps": 100},
    }]}),
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.database import async_session, engine, init_db
from app.main import app, file_handler, root_logger
from app.models.directory_audit import DirectoryCleanupAudit, SourceDirectoryLedger
from app.models.directory_group import DirectoryGroup
from app.models.gap_fill_site_rule import GapFillSiteRule
from app.models.manual_confirmation import ManualSeasonConfirmation
from app.models.season import SeasonRecord
from app.models.season_mapping import SeasonMapping
from app.models.task import Task
from app.models.transfer_repair import TransferRepairRule
from app.services.download_service import get_mp_instance_key

SHOW = "/media/in/剧集_100%/春天"
SEASON = SHOW + "/Season 0"
OLD = datetime(2026, 12, 20)
NEW = datetime(2026, 12, 21)


async def _seed():
    if Path(engine.url.database).resolve().parent != Path(_TMP.name).resolve():
        raise RuntimeError("测试未使用隔离数据库")
    await init_db()
    async with async_session() as db:
        db.add_all([
            Task(id="old", name="旧任务", source_path="/media/in", updated_at=OLD),
            Task(id="now", name="最新任务", source_path="/media/in", updated_at=NEW,
                 summary_json='{"total_seasons":2,"review_needed":1,"archive_check":0,"private":"LEAK"}'),
            Task(id="outside", name="LEAK", source_path="/media/in-old"),
        ])
        await db.flush()
        for rid, task, path, status, tid in (
            ("old", "old", SEASON + "/", "identity_review", "101"),
            ("current", "now", SEASON, "archive_ready", "202"),
            ("review", "now", "/media/in/剧集A100x/新剧/Season 1", "download_needed", "303"),
            ("hidden", "outside", "/media/in-old/LEAK/Season 0", "read_failed", "404"),
        ):
            db.add(SeasonRecord(
                id=rid, task_id=task, show_name=path.split("/")[-2],
                season_path=path, show_path=path.rstrip("/").rsplit("/", 1)[0],
                status=status, tmdb_id=tid, season_number=1 if rid == "review" else 0,
                total_episodes=1, local_episode_count=1, recognized_episodes_json="[1]",
                duplicate_episodes_json="[1]" if rid == "review" else "[]",
                updated_at=OLD if task == "old" else NEW,
                status_detail="passkey=LEAK", archive_target_path="/elsewhere/LEAK",
                evidence_json='{"unit_kind":"episode","broadcast_evidence":{"source_episodes":[1],"private":"LEAK"},'
                              '"unknown":"LEAK","source_total_conflict":true}',
                conflict_json='{"blocking":false,"unknown":"LEAK"}',
                mapping_json='{"source_season":0,"private":"LEAK"}',
            ))
        db.add_all([
            SeasonMapping(scope_key="m", source_tmdb_id=202, source_season=0, season_path=SEASON,
                          target_tmdb_id=303, target_season=2, evidence_note="LEAK"),
            SeasonMapping(scope_key="r", source_tmdb_id=202, source_season=3, mapping_kind="revoked"),
            ManualSeasonConfirmation(scope_key="c", tmdb_id="202", season_number=0, season_path=SEASON,
                                     confirmed_total_episodes=1, note="token=LEAK"),
            DirectoryGroup(id="g", task_id="now", tmdb_id="202", status="pending_confirm", updated_at=NEW,
                           paths_json=json.dumps([{"norm_path": SHOW, "side": "source", "private": "LEAK",
                                                   "episodes_by_season": {"0": [1], "other": ["LEAK"]}},
                                                  "/media/in-old/LEAK"])),
            GapFillSiteRule(id="site", category="anime", instance_key=get_mp_instance_key(),
                            selected_site_ids_json='[4,2,"LEAK"]', status="active"),
            TransferRepairRule(id="rule", scope_key="LEAK", show_title="春天", tmdb_id=202),
            SourceDirectoryLedger(id="ledger", scope_root="/media/in", dir_path=SHOW,
                                  ledger_status="managed", updated_at=OLD),
        ])
        for i in range(3):
            db.add(DirectoryCleanupAudit(
                id=f"a{i}", source_scope_root="/media/in", source_show_path=SHOW + str(i),
                updated_at=NEW, detail_json='{"deleted_files":["LEAK"]}' if i == 0 else '["LEAK"]',
            ))
        await db.commit()


def setUpModule():
    asyncio.run(_seed())


def tearDownModule():
    asyncio.run(engine.dispose())
    root_logger.removeHandler(file_handler)
    file_handler.close()
    _TMP.cleanup()


class TestOpenReads(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(
            base_url="http://test/api/open/v1/", transport=httpx.ASGITransport(app=app),
            headers={"X-API-Key": _READ},
        )
        self.addAsyncCleanup(self.client.aclose)

    async def query(self, route, **params):
        result = await self.client.get(route, params=params)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertNotIn("LEAK", result.text)
        return result.json()

    async def test_overview_and_task_allowlist(self):
        health = {"cd2": {"status": "online", "latency_ms": 18, "reason": "LEAK"}}
        with patch("app.api.system.get_health_meta_snapshot", return_value=health):
            overview = (await self.query("system/overview"))["data"]
        self.assertEqual(overview["runtime_status"], "running")
        self.assertEqual(overview["service_health"]["cd2"]["latency_ms"], 18)
        self.assertEqual(overview["service_health"]["tmdb"]["status"], "unknown")
        tasks = (await self.query("tasks"))["data"]
        self.assertEqual([row["id"] for row in tasks], ["now", "old"])
        self.assertEqual(tasks[0]["summary"]["review_needed"], 1)
        self.assertEqual(tasks[1]["summary"], {})

    async def test_latest_precedes_filters_and_module_routing(self):
        latest = await self.query("seasons", path_prefix="/media/in/剧集_100%")
        self.assertEqual([row["id"] for row in latest["data"]], ["current"])
        self.assertEqual((await self.query("seasons", status="identity_review"))["data"], [])
        old = await self.query("seasons", latest_only=False, status="identity_review")
        self.assertEqual(old["meta"]["pagination"]["total"], 1)
        self.assertEqual((await self.client.get("works/101")).status_code, 404)
        items = (await self.query("anomalies"))["data"]
        self.assertEqual({r["record_id"] for r in items}, {"review", "g"})
        self.assertEqual((await self.query("anomalies", kind="review_needed"))["data"][0]["record_id"], "review")
        self.assertEqual((await self.client.get("anomalies", params={"kind": "bad"})).status_code, 422)
        for route in ("seasons", "anomalies", "directory-ledger"):
            after = await self.query(route, updated_after="2026-12-21T08:00:01+08:00")
            self.assertEqual(after["meta"]["pagination"]["total"], 0)
            self.assertEqual((await self.client.get(route, params={"updated_after": "bad"})).status_code, 400)

    async def test_path_work_group_and_rules(self):
        for field, value in (("path", SEASON + "/"), ("season_path", SEASON), ("show_path", SHOW)):
            data = (await self.query("seasons/by-path", **{field: value}))["data"][0]
            self.assertEqual(data["season_number"], 0)
            self.assertEqual(data["effective_mapping"]["target_tmdb_id"], 303)
            self.assertEqual(data["manual_confirmation"]["confirmed_total_episodes"], 1)
            self.assertEqual(data["manual_confirmation"]["season_number"], 0)
            self.assertIsNone(data["manual_confirmation"]["confirmed_season_number"])
            self.assertEqual(data["evidence"]["broadcast_evidence"]["source_episodes"], [1])
            self.assertIsNone(data["archive_target_path"])
            self.assertEqual(data["conflict"], {"blocking": False})
        work = (await self.query("works/202"))["data"]
        self.assertEqual(len(work["seasons"]), 1)
        self.assertEqual(len(work["season_mappings"]), 1)
        groups = (await self.query("directory-groups", tmdb_id=202))["data"]
        self.assertEqual(work["directory_groups"], groups)
        self.assertEqual(groups[0]["paths"][0]["episodes_by_season"], {"0": [1]})
        rules = (await self.query("governance-rules"))["data"]
        self.assertEqual(rules["gap_fill_site_rules"][0]["selected_site_ids"], [4, 2])
        self.assertEqual(rules["transfer_repair_rules"][0]["id"], "rule")

    async def test_path_guards(self):
        for route, field in (("seasons", "path_prefix"), ("seasons/by-path", "path"),
                             ("directory-ledger", "scope_root")):
            for path in ("/media/in-old", "/media/in/../in", "/media/in/sub/.. ", "/media/in\\..\\secret", "relative"):
                reply = await self.client.get(route, params={field: path})
                self.assertEqual(reply.status_code, 403)
                self.assertEqual(reply.json()["error"]["code"], "PATH_OUT_OF_SANDBOX")
        both = await self.client.get("seasons/by-path", params={"path": SHOW, "show_path": SHOW})
        self.assertEqual(both.status_code, 400)

    async def test_audit_pagination_and_audits_without_ledgers(self):
        ids = []
        for page in (1, 2):
            result = await self.query("directory-ledger", page=page, page_size=2)
            self.assertEqual(result["meta"]["pagination"]["total"], 4)
            self.assertEqual(result["meta"]["pagination"]["has_next"], page == 1)
            ids.extend(row["id"] for row in result["data"]["audits"] + result["data"]["ledgers"])
        self.assertEqual(ids, ["a0", "a1", "a2", "ledger"])
        result = await self.query("directory-ledger", updated_after="2026-12-21T00:00:00Z")
        self.assertEqual(result["meta"]["pagination"]["total"], 3)
        self.assertEqual(result["data"]["audits"][0]["deleted_files_count"], 1)
        self.assertEqual(result["data"]["audits"][1]["deleted_files_count"], 0)


if __name__ == "__main__":
    unittest.main()
