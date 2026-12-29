"""v2.6.39 外部系统开放 API (/api/open/v1) 离线全链路验收测试。

覆盖范围：
1. OpenAPI 3.1 契约门禁、标准 data-meta / error-meta 信封、主应用 422 零污染与 Fail-Closed 503 保护；
2. API Key SHA-256 鉴权（X-API-Key & Bearer）、Scope 权限隔离、CIDR 白名单、内部 /api/* 严格隔离与全链路零凭据泄漏；
3. R01-R09 只读查询底座（跨任务最新记录去重、按路径反查、作品聚合、异常池、目录台账、规则与 updated_after 增量过滤）；
4. P01-P05 PT 站脱敏检索、非标分辨率（2025p/1012p）、4 层防噪声标题裁决器、asyncio.shield Singleflight 取消隔离、snapshot_id 翻页、慢查询转 202 与批量异步作业；
5. I01-I04 黑盒剧集目录异常工单（路径沙箱、无异常/自动强刷/自动补刮削直结、物理删改项转 pending_internal 零删盘、同路径归并、内部工作台结案联动钩子、静态 HMAC Webhook 与重启孤儿自愈）。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

_TMP_DIR = tempfile.mkdtemp(prefix="mf-test-open-v1-")
os.environ["MEDIAFLOW_ISOLATED_TEST"] = "1"
os.environ["MF_DATA_DIR"] = _TMP_DIR
os.environ["MF_SOURCE_ROOT"] = "/qa/src"
os.environ["MF_ARCHIVE_ROOT"] = "/qa/dst"
os.environ["MF_LIBRARY_ROOT"] = "/qa/dst"
os.environ["MF_MP_URL"] = "http://mp.local"
os.environ["MF_MP_TOKEN"] = "mp_super_secret_token_999"
os.environ["MF_CD2_URL"] = "http://cd2.local"
os.environ["MF_CD2_TOKEN"] = "cd2_super_secret_token_888"
os.environ["MF_TMDB_API_KEY"] = ""

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import httpx
from sqlalchemy import select

from app.config import get_settings
from app.core.open_api_auth import reset_open_api_rate_limits
from app.database import async_session, engine, init_db
from app.main import app, lifespan
from app.models.directory_audit import SourceDirectoryLedger
from app.models.directory_group import DirectoryGroup
from app.models.external_issue import ExternalDirectoryIssue, OpenPtSearchJob
from app.models.season import SeasonRecord
from app.models.task import Task
from app.services.open_issue_service import resolve_linked_external_issues
from app.services.open_pt_search_service import clear_open_pt_search_caches


def _sha256(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


RAW_KEY_READ = "mf_live_read_only_key_111111"
RAW_KEY_PT = "mf_live_pt_search_key_222222"
RAW_KEY_ISSUE = "mf_live_issue_submit_key_333333"
RAW_KEY_FULL = "mf_live_all_open_scopes_444444"
RAW_KEY_CIDR = "mf_live_cidr_restricted_555555"
RAW_KEY_EXPIRED = "mf_live_expired_key_666666"

TEST_KEYS_CONFIG = {
    "keys": [
        {
            "key_id": "reader_bot",
            "key_sha256": _sha256(RAW_KEY_READ),
            "scopes": ["read:all"],
            "enabled": True,
        },
        {
            "key_id": "pt_finder",
            "key_sha256": _sha256(RAW_KEY_PT),
            "scopes": ["pt:search"],
            "enabled": True,
            "rate_limit": {"read_qps": 50, "pt_live_per_minute": 5},
        },
        {
            "key_id": "emby_patrol",
            "key_sha256": _sha256(RAW_KEY_ISSUE),
            "scopes": ["issue:submit"],
            "enabled": True,
            "webhook_url": "http://webhook.receiver.local/hooks/mf",
            "webhook_secret": "wh_hmac_secret_xyz",
        },
        {
            "key_id": "open_suite_all",
            "key_sha256": _sha256(RAW_KEY_FULL),
            "scopes": ["read:all", "pt:search", "issue:submit"],
            "enabled": True,
        },
        {
            "key_id": "cidr_locked",
            "key_sha256": _sha256(RAW_KEY_CIDR),
            "scopes": ["read:all"],
            "enabled": True,
            "allowed_cidrs": ["10.88.0.0/16"],
        },
        {
            "key_id": "expired_bot",
            "key_sha256": _sha256(RAW_KEY_EXPIRED),
            "scopes": ["read:all"],
            "enabled": True,
            "expires_at": "2020-01-01T00:00:00Z",
        },
    ]
}


def _contains_key_recursive(obj, target_key: str) -> bool:
    if isinstance(obj, dict):
        if target_key in obj:
            return True
        return any(_contains_key_recursive(v, target_key) for v in obj.values())
    if isinstance(obj, list):
        return any(_contains_key_recursive(x, target_key) for x in obj)
    return False


class FakeCD2:
    def __init__(self, tree: dict[str, list[dict]]) -> None:
        self.tree = tree
        self.deleted: list[str] = []
        self.moved: list[tuple[str, str]] = []

    async def list_files(self, path: str, force_refresh: bool = False) -> list[dict]:
        norm = path.rstrip("/") or "/"
        if norm not in self.tree:
            raise FileNotFoundError(f"CD2 NOT_FOUND: {norm}")
        return list(self.tree[norm])

    async def delete_file(self, path: str) -> dict:
        self.deleted.append(path)
        return {"success": True}

    async def move_file(self, src: str, dst: str, **kwargs) -> dict:
        self.moved.append((src, dst))
        return {"success": True}

    async def close(self) -> None:
        pass


class TestOpenApiV1Suite(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await init_db()
        reset_open_api_rate_limits()
        clear_open_pt_search_caches()
        os.environ["MF_OPEN_API_KEYS"] = json.dumps(TEST_KEYS_CONFIG, ensure_ascii=False)
        os.environ["MF_AUTH_TOKEN"] = ""
        get_settings.cache_clear()

    async def asyncTearDown(self) -> None:
        reset_open_api_rate_limits()
        clear_open_pt_search_caches()

    @classmethod
    def tearDownClass(cls) -> None:
        asyncio.run(engine.dispose())

    def _client(self, client_ip: str = "127.0.0.1") -> httpx.AsyncClient:
        transport = httpx.ASGITransport(app=app, client=(client_ip, 54321), raise_app_exceptions=False)
        return httpx.AsyncClient(transport=transport, base_url="http://testserver")

    async def test_01_openapi_31_contract_and_envelopes(self) -> None:
        # 1. Fail-Closed: 未配置 MF_OPEN_API_KEYS 时访问任何开放端点（含 openapi.json）必返 503 error-meta 信封
        os.environ["MF_OPEN_API_KEYS"] = ""
        get_settings.cache_clear()
        async with self._client() as http:
            r_disabled = await http.get("/api/open/v1/openapi.json", headers={"X-API-Key": RAW_KEY_READ})
            self.assertEqual(r_disabled.status_code, 503)
            body_dis = r_disabled.json()
            self.assertIn("error", body_dis)
            self.assertIn("meta", body_dis)
            self.assertEqual(body_dis["error"]["code"], "OPEN_API_DISABLED")

        # 恢复配置后校验 OpenAPI 3.1.0 规范结构
        os.environ["MF_OPEN_API_KEYS"] = json.dumps(TEST_KEYS_CONFIG, ensure_ascii=False)
        get_settings.cache_clear()
        async with self._client() as http:
            r_schema = await http.get(
                "/api/open/v1/openapi.json",
                headers={"X-API-Key": RAW_KEY_READ, "X-Request-Id": "req_oas_check"},
            )
            self.assertEqual(r_schema.status_code, 200)
            schema = r_schema.json()
            self.assertEqual(schema.get("openapi"), "3.1.0")
            self.assertEqual(schema.get("jsonSchemaDialect"), "https://json-schema.org/draft/2020-12/schema")
            self.assertEqual(schema.get("servers", [{}])[0].get("url"), "/api/open/v1")

            # 严禁混入内部路由，严禁出现 OAS 3.0 废弃的 nullable 关键字
            paths = schema.get("paths") or {}
            self.assertFalse(any("/archive" in p or "/moviepilot" in p for p in paths))
            self.assertFalse(_contains_key_recursive(schema, "nullable"))

            # 校验 18 个固定 operationId 与 2 个顶层 webhooks
            op_ids = {
                op_obj.get("operationId")
                for p_obj in paths.values()
                if isinstance(p_obj, dict)
                for op_obj in p_obj.values()
                if isinstance(op_obj, dict) and op_obj.get("operationId")
            }
            expected_ops = {
                "getSystemOverview", "listTasks", "listSeasons", "getSeasonByPath",
                "getWorkByTmdbId", "listAnomalies", "listDirectoryLedger",
                "listDirectoryGroups", "getGovernanceRules",
                "createIssue", "createIssueBatch", "getIssue", "listIssues",
                "listPtSites", "searchPtResources", "createPtSearchJob",
                "getPtSearchJob", "analyzePtTorrents",
            }
            self.assertEqual(op_ids, expected_ops)
            self.assertNotIn("confirmIssue", op_ids)
            self.assertEqual(set((schema.get("webhooks") or {}).keys()), {"issueTerminalEvent", "ptSearchJobTerminalEvent"})
            sec_schemes = (schema.get("components") or {}).get("securitySchemes") or {}
            self.assertIn("ApiKeyHeader", sec_schemes)
            self.assertIn("BearerAuth", sec_schemes)

            # 校验开放子应用 422 返回标准 error-meta 信封，且不污染主应用既有 /api/* 的 422 格式
            r_val_open = await http.post(
                "/api/open/v1/pt/search",
                headers={"X-API-Key": RAW_KEY_PT, "X-Request-Id": "req_422_open"},
                json={"media_type": "tv", "tmdb_id": -9},
            )
            self.assertEqual(r_val_open.status_code, 422)
            err_open = r_val_open.json()
            self.assertEqual(err_open["error"]["code"], "VALIDATION_ERROR")
            self.assertEqual(err_open["meta"]["request_id"], "req_422_open")
            self.assertTrue(any(d["field"] == "tmdb_id" for d in err_open["error"]["details"]))

            r_val_internal = await http.post("/api/moviepilot/search-resources", json={"tmdb_id": -9})
            self.assertEqual(r_val_internal.status_code, 422)
            self.assertIn("detail", r_val_internal.json())

    async def test_02_auth_scopes_isolation_and_readonly_queries(self) -> None:
        # 构造跨两个 Task 的历史与最新剧季数据（含故意注入的私密字段验证脱敏）
        async with async_session() as db:
            old_t = Task(id="task_old_01", name="旧任务", source_path="/qa/src/动漫", status="completed")
            new_t = Task(id="task_new_02", name="新任务", source_path="/qa/src/动漫", status="completed",
                         summary_json=json.dumps({"total": 1, "mp_token": "LEAK_ME_NOT"}))
            db.add_all([old_t, new_t])
            await db.flush()

            db.add(SeasonRecord(
                id="rec_old", task_id=old_t.id, show_name="无职转生",
                show_path="/qa/src/动漫/无职转生 [tmdbid=94664]",
                season_path="/qa/src/动漫/无职转生 [tmdbid=94664]/Season 1",
                tmdb_id="94664", season_number=1, total_episodes=23, local_episode_count=20,
                recognized_episodes_json=json.dumps(list(range(1, 21))),
                missing_episodes_json="[21,22,23]", duplicate_episodes_json="[]",
                status="download_needed", status_detail="旧状态缺3集",
            ))
            db.add(SeasonRecord(
                id="rec_new", task_id=new_t.id, show_name="无职转生",
                show_path="/qa/src/动漫/无职转生 [tmdbid=94664]",
                season_path="/qa/src/动漫/无职转生 [tmdbid=94664]/Season 1",
                tmdb_id="94664", season_number=1, total_episodes=23, local_episode_count=24,
                recognized_episodes_json=json.dumps(list(range(1, 24))),
                missing_episodes_json="[]", duplicate_episodes_json="[5]",
                status="review_needed",
                status_detail="调试链接 https://pt.example/dl?id=1&passkey=SECRET_PK_777",
                evidence_json=json.dumps({
                    "unit_kind": "episode",
                    "enclosure": "https://pt.example/download.php?id=1&passkey=SECRET_PK_777",
                    "note": "url=https://pt.example/rss?rsskey=SECRET_RSS_888",
                }),
            ))
            db.add(DirectoryGroup(
                id="grp_94664", task_id=new_t.id, tmdb_id="94664",
                title="无职转生", status="pending_confirm", season_count=1,
                paths_json=json.dumps(["/qa/src/动漫/无职转生 [tmdbid=94664]"]),
            ))
            db.add(SourceDirectoryLedger(
                id="led_01", scope_root="/qa/src/动漫",
                dir_path="/qa/src/动漫/空壳作品", dir_name="空壳作品",
                ledger_status="empty_dir", video_file_count=0, total_file_count=0,
            ))
            await db.commit()

        # v2.6.42 起取消内部接口来源 IP 严格隔离拦截，但 /api/open/v1 仍强制执行单 Key CIDR 白名单与认证
        async with self._client(client_ip="203.0.113.55") as ext_http:
            r_internal_ok = await ext_http.get("/api/tasks/")
            self.assertEqual(r_internal_ok.status_code, 200)

            r_cidr_deny = await ext_http.get("/api/open/v1/system/overview", headers={"X-API-Key": RAW_KEY_CIDR})
            self.assertEqual(r_cidr_deny.status_code, 403)
            self.assertEqual(r_cidr_deny.json()["error"]["code"], "FORBIDDEN_SCOPE")

            r_bearer_ok = await ext_http.get(
                "/api/open/v1/system/overview",
                headers={"Authorization": f"Bearer {RAW_KEY_READ}"},
            )
            self.assertEqual(r_bearer_ok.status_code, 200)
            ov = r_bearer_ok.json()
            self.assertEqual(ov["data"]["caller_key_id"], "reader_bot")
            self.assertNotIn("mp_super_secret_token_999", json.dumps(ov))
            self.assertNotIn("cd2_super_secret_token_888", json.dumps(ov))

        async with self._client() as http:
            # 过期 Key 与越权 Scope 拦截
            self.assertEqual(
                (await http.get("/api/open/v1/system/overview", headers={"X-API-Key": RAW_KEY_EXPIRED})).status_code,
                401,
            )
            self.assertEqual(
                (await http.post("/api/open/v1/issues", headers={"X-API-Key": RAW_KEY_READ},
                                 json={"target": {"season_path": "/qa/src/动漫/A/Season 1"}})).status_code,
                403,
            )
            self.assertEqual(
                (await http.post("/api/open/v1/pt/search", headers={"X-API-Key": RAW_KEY_ISSUE},
                                 json={"media_type": "movie", "keyword": "Inception"})).status_code,
                403,
            )

            # R02-R09 查询与最新任务去重 + 敏感凭据彻底剥离核验
            hdr = {"X-API-Key": RAW_KEY_READ}
            r_tasks = await http.get("/api/open/v1/tasks", headers=hdr)
            self.assertEqual(r_tasks.status_code, 200)
            self.assertNotIn("LEAK_ME_NOT", r_tasks.text)

            r_seasons = await http.get("/api/open/v1/seasons?tmdb_id=94664", headers=hdr)
            self.assertEqual(r_seasons.status_code, 200)
            s_payload = r_seasons.json()
            self.assertEqual(s_payload["meta"]["pagination"]["total"], 1)
            self.assertEqual(s_payload["data"][0]["id"], "rec_new")
            self.assertNotIn("SECRET_PK_777", r_seasons.text)

            r_by_path = await http.get(
                "/api/open/v1/seasons/by-path",
                params={"path": "/qa/src/动漫/无职转生 [tmdbid=94664]/Season 1/"},
                headers=hdr,
            )
            self.assertEqual(r_by_path.status_code, 200)
            self.assertNotIn("SECRET_PK_777", r_by_path.text)
            self.assertNotIn("SECRET_RSS_888", r_by_path.text)
            self.assertNotIn("enclosure", r_by_path.json()["data"][0]["evidence"])

            r_work = await http.get("/api/open/v1/works/94664", headers=hdr)
            self.assertEqual(r_work.status_code, 200)
            self.assertEqual(len(r_work.json()["data"]["seasons"]), 1)
            self.assertEqual(len(r_work.json()["data"]["directory_groups"]), 1)

            r_anom = await http.get("/api/open/v1/anomalies", headers=hdr)
            self.assertEqual(r_anom.status_code, 200)
            kinds = {x["kind"] for x in r_anom.json()["data"]}
            self.assertTrue({"review_needed", "directory_group", "empty_shell"}.issubset(kinds))

            self.assertEqual((await http.get("/api/open/v1/directory-ledger", headers=hdr)).status_code, 200)
            self.assertEqual((await http.get("/api/open/v1/directory-groups", headers=hdr)).status_code, 200)
            self.assertEqual((await http.get("/api/open/v1/governance-rules", headers=hdr)).status_code, 200)

    async def test_03_pt_search_singleflight_snapshot_and_arbiter(self) -> None:
        async with self._client() as http:
            hdr = {"X-API-Key": RAW_KEY_PT}

            # 1. P05 纯离线标题解析裁决器：非标分辨率 2025p/1012p + 4 层防噪声 max_observed_episode + 冲突检测
            r_movie_an = await http.post(
                "/api/open/v1/pt/torrents/analyze",
                headers={"X-API-Key": RAW_KEY_READ},
                json={
                    "media_type": "movie",
                    "show_title": "The Piano Accident",
                    "year": "2025",
                    "torrents": [
                        {"title": "The Piano Accident 2025 2025p MUBI WEB-DL DDP 5.1 H 265-CHDWEB", "site_name": "彩虹岛"},
                        {"title": "The Piano Accident 2025 1012p MUBI WEB-DL DDP 5.1 H.264-CHDWEB", "site_name": "彩虹岛"},
                    ],
                },
            )
            self.assertEqual(r_movie_an.status_code, 200)
            m_items = r_movie_an.json()["data"]["items"]
            self.assertEqual([x["media_tags"]["resolution"] for x in m_items], ["2025p", "1012p"])
            self.assertEqual(m_items[0]["episode_scope"]["scope_kind"], "movie")

            r_tv_an = await http.post(
                "/api/open/v1/pt/torrents/analyze",
                headers=hdr,
                json={
                    "media_type": "tv",
                    "show_title": "无职转生",
                    "aliases": ["Mushoku Tensei"],
                    "tmdb_id": 94664,
                    "season": 1,
                    "year": "2021",
                    "expected_total_episodes": 23,
                    "torrents": [
                        {"title": "Mushoku.Tensei.S01.Complete.2160p.WEB-DL.DDP5.1.H265-GrpA", "subtitle": "无职转生 第一季 全23集 简繁中字", "site_name": "天空", "tmdb_id": 94664},
                        {"title": "Mushoku.Tensei.S01E01-E12.1080p.WEB-DL-GrpB", "subtitle": "第1-12集", "site_name": "观众", "tmdb_id": 94664},
                        {"title": "Mushoku.Tensei.S01.SP99.1080p.BDRip-GrpA", "subtitle": "番外花絮特典", "site_name": "天空", "tmdb_id": 94664},
                        {"title": "Mushoku.Tensei.S01-S02.Complete.1080p-GrpC", "subtitle": "全1-2季合集 全48集", "site_name": "观众", "tmdb_id": 94664},
                        {"title": "Other.Show.S01E88.1080p-GrpX", "subtitle": "异片噪声88集", "site_name": "观众", "tmdb_id": 999999},
                        {"title": "Mushoku.Tensei.S01E03.Complete.1080p-BadPack", "subtitle": "全23集", "site_name": "彩虹岛", "tmdb_id": 94664},
                    ],
                },
            )
            self.assertEqual(r_tv_an.status_code, 200)
            tv_data = r_tv_an.json()["data"]
            arb = tv_data["arbiter_summary"]
            self.assertTrue(arb["complete_pack_consensus"]["has_consensus"])
            self.assertEqual(arb["complete_pack_consensus"]["count"], 23)
            # 噪声 2160p / 2021 / 5.1 / SP99 / S01-S02(48) / 异片 E88 全部被过滤，最高正片集号精确为 23
            self.assertEqual(arb["max_observed_episode"], 23)
            self.assertEqual(tv_data["items"][0]["episode_scope"]["scope_kind"], "verified_season_pack")
            self.assertEqual(tv_data["items"][-1]["episode_scope"]["scope_kind"], "conflict")

            # 2. P02 显式空站点列表拦截 -> 400 INVALID_ARGUMENT
            r_empty_sites = await http.post(
                "/api/open/v1/pt/search",
                headers=hdr,
                json={"media_type": "tv", "tmdb_id": 94664, "site_policy": "explicit", "site_ids": []},
            )
            self.assertEqual(r_empty_sites.status_code, 400)
            self.assertEqual(r_empty_sites.json()["error"]["code"], "INVALID_ARGUMENT")

            # 3. 实时检索：验证 enclosure/passkey 彻底剥离、跨站去重与 snapshot_id 翻页零上游调用
            mock_mp_results = [
                {
                    "torrent_info": {
                        "title": "Mushoku.Tensei.S01.Complete.1080p.BDRip-GrpA",
                        "description": "无职转生 第一季 全23集 中字",
                        "site": 1,
                        "site_name": "天空",
                        "size": 21474836480,
                        "seeders": 30,
                        "enclosure": "https://hdsky.example/download.php?id=10&passkey=ULTRA_SECRET_PASSKEY",
                        "page_url": "https://hdsky.example/details.php?id=10&passkey=ULTRA_SECRET_PASSKEY&hit=1",
                    },
                    "media_info": {"tmdb_id": 94664, "title": "无职转生", "year": "2021", "type": "电视剧"},
                    "meta_info": {"begin_season": 1, "total_episode": 23},
                },
                {
                    "torrent_info": {
                        "title": "Mushoku.Tensei.S01.Complete.1080p.BDRip-GrpA",
                        "description": "无职转生 第一季 全23集 中字",
                        "site": 2,
                        "site_name": "观众",
                        "size": 21474836480,
                        "seeders": 45,
                        "enclosure": "https://aud.example/download.php?id=22&downhash=SECRET_DOWNHASH",
                        "page_url": "https://aud.example/details.php?id=22&token=SECRET_TOK",
                    },
                    "media_info": {"tmdb_id": 94664, "title": "无职转生", "year": "2021", "type": "电视剧"},
                    "meta_info": {"begin_season": 1, "total_episode": 23},
                },
                {
                    "torrent_info": {
                        "title": "Mushoku.Tensei.S01E05.1080p.WEB-DL-GrpB",
                        "description": "第5集",
                        "site": 3,
                        "site_name": "彩虹岛",
                        "size": 1073741824,
                        "seeders": 12,
                        "enclosure": "https://chd.example/dl?passkey=SECRET_CHD",
                    },
                    "media_info": {"tmdb_id": 94664, "title": "无职转生", "year": "2021", "type": "电视剧"},
                    "meta_info": {"begin_season": 1, "episode_list": [5]},
                },
            ]

            with patch("app.services.open_pt_search_service.MoviePilotClient") as MockMP:
                mp_inst = MockMP.return_value
                mp_inst.search_resources = AsyncMock(return_value=mock_mp_results)
                mp_inst.close = AsyncMock()

                r_p1 = await http.post(
                    "/api/open/v1/pt/search",
                    headers=hdr,
                    json={
                        "media_type": "tv",
                        "tmdb_id": 94664,
                        "season": 1,
                        "expected_total_episodes": 23,
                        "dedup_cross_site": True,
                        "page": 1,
                        "page_size": 1,
                    },
                )
                self.assertEqual(r_p1.status_code, 200)
                self.assertNotIn("ULTRA_SECRET_PASSKEY", r_p1.text)
                self.assertNotIn("SECRET_DOWNHASH", r_p1.text)
                self.assertNotIn("SECRET_TOK", r_p1.text)
                self.assertNotIn('"enclosure":', r_p1.text)
                self.assertNotIn("download.php", r_p1.text)
                p1_json = r_p1.json()
                self.assertEqual(p1_json["meta"]["pagination"]["total"], 2)  # 3 条跨站同种合并为 2 条
                self.assertTrue(p1_json["meta"]["pagination"]["has_next"])
                first_item = p1_json["data"]["items"][0]
                self.assertEqual(set(first_item["torrent"]["site_sources"]), {"天空", "观众"})
                self.assertEqual(first_item["torrent"]["seeders"], 45)
                snap_id = p1_json["data"]["snapshot_id"]
                self.assertTrue(snap_id.startswith("snap_"))
                self.assertEqual(mp_inst.search_resources.await_count, 1)

                # 使用 snapshot_id 翻第 2 页：零额外 MP 请求
                r_p2 = await http.post(
                    "/api/open/v1/pt/search",
                    headers=hdr,
                    json={"snapshot_id": snap_id, "dedup_cross_site": True, "page": 2, "page_size": 1},
                )
                self.assertEqual(r_p2.status_code, 200)
                self.assertEqual(mp_inst.search_resources.await_count, 1)
                self.assertEqual(r_p2.json()["data"]["items"][0]["episode_scope"]["episodes"], [5])

                # 过期/未知 snapshot_id 返 410
                r_snap_410 = await http.post(
                    "/api/open/v1/pt/search",
                    headers=hdr,
                    json={"snapshot_id": "snap_nonexistent_expired"},
                )
                self.assertEqual(r_snap_410.status_code, 410)

            # 4. Singleflight + asyncio.shield 取消隔离 & 慢查询平滑降级 202
            clear_open_pt_search_caches()
            gate = asyncio.Event()
            call_counter = 0

            async def _slow_search(**kwargs):
                nonlocal call_counter
                call_counter += 1
                await gate.wait()
                return mock_mp_results[:1]

            with patch("app.services.open_pt_search_service.MoviePilotClient") as MockSlowMP:
                slow_inst = MockSlowMP.return_value
                slow_inst.search_resources = AsyncMock(side_effect=_slow_search)
                slow_inst.close = AsyncMock()

                # 请求 A 等待 5s 后超时平滑转 202；请求 B 并发加入同一 Singleflight，随后 gate 放行，两者均成功且仅回源 1 次
                req_a = asyncio.create_task(
                    http.post(
                        "/api/open/v1/pt/search",
                        headers=hdr,
                        json={"media_type": "tv", "tmdb_id": 94664, "season": 1, "timeout_seconds": 5, "fallback_to_async": True},
                    )
                )
                await asyncio.sleep(0.1)
                req_b = asyncio.create_task(
                    http.post(
                        "/api/open/v1/pt/search",
                        headers=hdr,
                        json={"media_type": "tv", "tmdb_id": 94664, "season": 1, "timeout_seconds": 10},
                    )
                )
                resp_a = await req_a
                self.assertEqual(resp_a.status_code, 202)
                self.assertIn("/api/open/v1/pt/search/jobs/", resp_a.headers.get("Location", ""))
                fallback_job_id = resp_a.json()["data"]["job_id"]

                gate.set()
                resp_b = await req_b
                self.assertEqual(resp_b.status_code, 200)
                self.assertEqual(call_counter, 1)

                await asyncio.sleep(0.05)
                r_job = await http.get(f"/api/open/v1/pt/search/jobs/{fallback_job_id}", headers=hdr)
                self.assertEqual(r_job.status_code, 200)
                self.assertEqual(r_job.json()["data"]["status"], "completed")

            # 5. P01 站点脱敏目录 & P03 批量异步检索作业
            with patch("app.services.open_pt_search_service.MoviePilotClient") as MockSiteMP:
                site_inst = MockSiteMP.return_value
                site_inst.get_sites = AsyncMock(return_value=[
                    {"id": 1, "name": "天空", "domain": "hdsky.example", "url": "https://hdsky.example", "is_active": True, "public": False, "pri": 1, "comment": ""},
                ])
                site_inst.get_indexer_sites = AsyncMock(return_value={"ok": True, "value": [1], "error": None})
                site_inst.search_resources = AsyncMock(return_value=mock_mp_results[:1])
                site_inst.close = AsyncMock()

                r_sites = await http.get("/api/open/v1/pt/sites", headers=hdr)
                self.assertEqual(r_sites.status_code, 200)
                self.assertEqual(r_sites.json()["data"]["sites"][0]["name"], "天空")

                r_batch_job = await http.post(
                    "/api/open/v1/pt/search/jobs",
                    headers={**hdr, "Idempotency-Key": "idem_pt_batch_01"},
                    json={"queries": [{"media_type": "tv", "tmdb_id": 94664, "season": 1}], "notify_webhook": False},
                )
                self.assertEqual(r_batch_job.status_code, 202)
                b_job_id = r_batch_job.json()["data"]["job_id"]
                r_b_poll = None
                for _ in range(30):
                    r_b_poll = await http.get(f"/api/open/v1/pt/search/jobs/{b_job_id}", headers=hdr)
                    if r_b_poll.json()["data"]["is_terminal"]:
                        break
                    await asyncio.sleep(0.05)
                assert r_b_poll is not None
                self.assertEqual(r_b_poll.status_code, 200)
                self.assertEqual(r_b_poll.json()["data"]["status"], "completed")
                self.assertEqual(r_b_poll.json()["data"]["completed_queries"], 1)

    async def test_04_blackbox_issues_lifecycle_webhook_and_orphan_healing(self) -> None:
        hdr = {"X-API-Key": RAW_KEY_ISSUE}
        webhook_deliveries: list[tuple[dict, bytes]] = []

        async def _fake_webhook_post(url: str, body_bytes: bytes, headers: dict[str, str]):
            webhook_deliveries.append((dict(headers or {}), bytes(body_bytes or b"")))
            return httpx.Response(200, json={"ok": True})

        async with self._client() as http:
            # 1. 路径沙箱拦截：目录穿越、受管根外路径与根路径自身一律 403 PATH_OUT_OF_SANDBOX
            for bad_path in ("/qa/src/../etc/passwd", "/other/Show/Season 1", "/qa/src", "relative/Season 1"):
                r_bad = await http.post(
                    "/api/open/v1/issues",
                    headers=hdr,
                    json={"target": {"season_path": bad_path}},
                )
                self.assertEqual(r_bad.status_code, 403, f"expected 403 for {bad_path}")
                self.assertEqual(r_bad.json()["error"]["code"], "PATH_OUT_OF_SANDBOX")

            # 2. 已有逐集 NFO 与海报的归档季正常结案，旧单季请求不再隐式补刮。
            arc_season = "/qa/dst/电影剧集/测试剧 (2025) [tmdbid=50001]/Season 1"
            fake_cd2_scrape = FakeCD2({
                arc_season: [
                    {"name": "Test.S01E01.1080p.mkv", "path": f"{arc_season}/Test.S01E01.1080p.mkv", "size": 500_000, "isDirectory": False},
                    {"name": "Test.S01E02.1080p.mkv", "path": f"{arc_season}/Test.S01E02.1080p.mkv", "size": 500_000, "isDirectory": False},
                ]
            })
            for name in ("Test.S01E01.1080p.nfo", "Test.S01E02.1080p.nfo", "poster.jpg"):
                fake_cd2_scrape.tree[arc_season].append(
                    {"name": name, "path": f"{arc_season}/{name}", "size": 2048, "isDirectory": False})
            with (
                patch("app.services.open_issue_service.CloudDrive2Client", return_value=fake_cd2_scrape),
                patch("app.services.open_issue_service.MoviePilotClient") as MockMP,
                patch("app.services.open_pt_search_service._send_webhook_http_post", new=AsyncMock(side_effect=_fake_webhook_post)),
            ):
                mp_inst = MockMP.return_value
                async def _write_scrape_files(path):
                    for name in ("season.nfo", "season01-poster.jpg"):
                        fake_cd2_scrape.tree[path].append({
                            "name": name, "path": f"{path}/{name}", "size": 512, "isDirectory": False,
                        })
                    return {"success": True}

                mp_inst.scrape_media_path = AsyncMock(side_effect=_write_scrape_files)
                mp_inst.close = AsyncMock()

                r_scraped = await http.post(
                    "/api/open/v1/issues",
                    headers={**hdr, "Idempotency-Key": "idem_scrape_50001"},
                    json={
                        "external_issue_id": "EXT-50001",
                        "target": {"season_path": arc_season, "tmdb_id": 50001, "season_number": 1},
                        "symptom": {"category": "missing_metadata"},
                        "wait_seconds": 5,
                    },
                )
                self.assertEqual(r_scraped.status_code, 200)
                d_sc = r_scraped.json()["data"]
                self.assertEqual(d_sc["status"], "resolved")
                self.assertTrue(d_sc["is_terminal"])
                self.assertEqual(d_sc["storage_zone"], "archive_root")
                self.assertEqual(d_sc["result"]["resolution_code"], "NO_ISSUE_FOUND")
                mp_inst.scrape_media_path.assert_not_awaited()
                self.assertEqual(fake_cd2_scrape.deleted, [])

                # 校验同 Idempotency-Key 异参请求返回 409 IDEMPOTENCY_CONFLICT
                r_idem_conflict = await http.post(
                    "/api/open/v1/issues",
                    headers={**hdr, "Idempotency-Key": "idem_scrape_50001"},
                    json={
                        "external_issue_id": "EXT-OTHER",
                        "target": {"season_path": arc_season},
                    },
                )
                self.assertEqual(r_idem_conflict.status_code, 409)
                self.assertEqual(r_idem_conflict.json()["error"]["code"], "IDEMPOTENCY_CONFLICT")

            # 校验静态绑定的 HMAC-SHA256 Webhook 签名真伪
            self.assertEqual(len(webhook_deliveries), 1)
            wh_headers, wh_body = webhook_deliveries[0]
            self.assertEqual(wh_headers.get("X-MediaFlow-Event"), "issue.terminal")
            ts_val = wh_headers["X-MediaFlow-Timestamp"]
            expected_sig = "sha256=" + hmac.new(
                b"wh_hmac_secret_xyz", f"{ts_val}.".encode("utf-8") + wh_body, hashlib.sha256
            ).hexdigest()
            self.assertEqual(wh_headers.get("X-MediaFlow-Signature"), expected_sig)

            # 3. 源目录同集多版本副本：自动挂入托管任务并置为 pending_internal (202)，绝不自动删盘；
            #    同路径重复提单自动归并；待内部工作台处理完成后自动推进至 resolved (INTERNAL_HANDLED)！
            dup_season = "/qa/src/动漫/新番多版本 (2026) [tmdbid=70007]/Season 1"
            fake_cd2_dup = FakeCD2({
                dup_season: [
                    {"name": "DupShow.S01E01.1080p.BDRip.mkv", "path": f"{dup_season}/DupShow.S01E01.1080p.BDRip.mkv", "size": 900_000, "isDirectory": False},
                    {"name": "DupShow.S01E01.1080p.WEB-DL.mkv", "path": f"{dup_season}/DupShow.S01E01.1080p.WEB-DL.mkv", "size": 600_000, "isDirectory": False},
                    {"name": "tvshow.nfo", "path": f"{dup_season}/tvshow.nfo", "size": 512, "isDirectory": False},
                ]
            })
            webhook_deliveries.clear()
            with (
                patch("app.services.open_issue_service.CloudDrive2Client", return_value=fake_cd2_dup),
                patch("app.services.open_pt_search_service._send_webhook_http_post", new=AsyncMock(side_effect=_fake_webhook_post)),
            ):
                r_dup = await http.post(
                    "/api/open/v1/issues",
                    headers=hdr,
                    json={
                        "external_issue_id": "EXT-DUP-70007",
                        "target": {"season_path": dup_season, "tmdb_id": 70007, "season_number": 1},
                        "symptom": {"category": "duplicate_files", "episodes": [1]},
                        "wait_seconds": 5,
                    },
                )
                self.assertEqual(r_dup.status_code, 202)
                self.assertIn("/api/open/v1/issues/", r_dup.headers.get("Location", ""))
                dup_issue = r_dup.json()["data"]
                self.assertEqual(dup_issue["status"], "pending_internal")
                self.assertFalse(dup_issue["is_terminal"])
                self.assertEqual(fake_cd2_dup.deleted, [])
                # 中间非终态绝不触发 Webhook
                self.assertEqual(len(webhook_deliveries), 0)

                # 同路径再次巡检提单自动归并到同一活跃工单
                r_dup_again = await http.post(
                    "/api/open/v1/issues",
                    headers=hdr,
                    json={"target": {"season_path": dup_season}},
                )
                self.assertEqual(r_dup_again.status_code, 202)
                self.assertEqual(r_dup_again.json()["data"]["issue_id"], dup_issue["issue_id"])
                self.assertTrue(r_dup_again.json()["data"]["deduplicated"])

                # 模拟 MediaFlow 内部工作台已完成该季副本清理并触发结案联动钩子
                async with async_session() as db:
                    rec = await db.scalar(select(SeasonRecord).where(SeasonRecord.season_path == dup_season))
                    self.assertIsNotNone(rec)
                    assert rec is not None
                    rec.status = "archive_ready"
                    rec.local_episode_count = 1
                    rec.total_episodes = 1
                    rec.duplicate_episodes_json = "[]"
                    rec.missing_episodes_json = "[]"
                    await db.commit()
                    resolved_cnt = await resolve_linked_external_issues(
                        db,
                        season_paths=[dup_season],
                        summary_note="已完成同集重复版本清理并通过实盘复核",
                    )
                    self.assertEqual(resolved_cnt, 1)

                await asyncio.sleep(0.05)
                r_final = await http.get(
                    f"/api/open/v1/issues/{dup_issue['issue_id']}",
                    headers={"X-API-Key": RAW_KEY_READ},
                )
                self.assertEqual(r_final.status_code, 200)
                fin_data = r_final.json()["data"]
                self.assertEqual(fin_data["status"], "resolved")
                self.assertTrue(fin_data["is_terminal"])
                self.assertEqual(fin_data["result"]["resolution_code"], "INTERNAL_HANDLED")
                self.assertEqual(fin_data["result"]["after_season_status"], "archive_ready")
                self.assertEqual(len(webhook_deliveries), 1)

                # I02 批量提单 & I04 分页查询工单列表
                ok_season = "/qa/src/动漫/健康剧 (2026) [tmdbid=80008]/Season 1"
                fake_cd2_dup.tree[ok_season] = [
                    {"name": "Ok.S01E01.1080p.mkv", "path": f"{ok_season}/Ok.S01E01.1080p.mkv", "size": 500_000, "isDirectory": False},
                    {"name": "tvshow.nfo", "path": f"{ok_season}/tvshow.nfo", "size": 512, "isDirectory": False},
                ]
                r_batch_iss = await http.post(
                    "/api/open/v1/issues/batch",
                    headers=hdr,
                    json={"items": [{"external_issue_id": "EXT-BATCH-80008", "target": {"season_path": ok_season}}]},
                )
                self.assertEqual(r_batch_iss.status_code, 202)
                self.assertEqual(r_batch_iss.json()["data"]["accepted_count"], 1)
                batch_iid = r_batch_iss.json()["data"]["items"][0]["issue_id"]
                for _ in range(30):
                    r_chk = await http.get(f"/api/open/v1/issues/{batch_iid}", headers={"X-API-Key": RAW_KEY_READ})
                    if r_chk.json()["data"]["is_terminal"]:
                        break
                    await asyncio.sleep(0.05)

                r_list_iss = await http.get("/api/open/v1/issues?is_terminal=true", headers={"X-API-Key": RAW_KEY_READ})
                self.assertEqual(r_list_iss.status_code, 200)
                self.assertGreaterEqual(r_list_iss.json()["meta"]["pagination"]["total"], 2)

        # 4. 启动孤儿自愈：queued/processing 工单与 running 检索作业收敛为 failed，而 pending_internal 工单持久保留
        async with async_session() as db:
            db.add(ExternalDirectoryIssue(
                id="iss_orphan_proc",
                api_key_id="emby_patrol",
                storage_zone="source_root",
                show_path="/qa/src/动漫/OrphanA",
                season_path="/qa/src/动漫/OrphanA/Season 1",
                status="processing",
            ))
            db.add(ExternalDirectoryIssue(
                id="iss_keep_pending_internal",
                api_key_id="emby_patrol",
                storage_zone="source_root",
                show_path="/qa/src/动漫/KeepB",
                season_path="/qa/src/动漫/KeepB/Season 1",
                status="pending_internal",
            ))
            db.add(OpenPtSearchJob(
                id="ptjob_orphan_run",
                api_key_id="pt_finder",
                status="running",
                total_queries=2,
            ))
            await db.commit()

        async with lifespan(app):
            pass

        async with async_session() as db:
            healed_issue = await db.get(ExternalDirectoryIssue, "iss_orphan_proc")
            kept_issue = await db.get(ExternalDirectoryIssue, "iss_keep_pending_internal")
            healed_job = await db.get(OpenPtSearchJob, "ptjob_orphan_run")
            assert healed_issue and kept_issue and healed_job
            self.assertEqual(healed_issue.status, "failed")
            self.assertIn("SERVICE_RESTARTED", healed_issue.result_json or "")
            self.assertEqual(kept_issue.status, "pending_internal")
            self.assertEqual(healed_job.status, "failed")
            self.assertIn("SERVICE_RESTARTED", healed_job.error_message or "")

    async def test_05_v2640_open_key_admin_file_formats_and_webhook_guard(self) -> None:
        """v2.6.40: 数组/对象结构文件管理、自定义文件路径、一次性明文与 no-store、env 只读、并发 409、删除即失效与终态回调重检。"""
        from app.services.open_pt_search_service import deliver_static_webhook

        custom_file = Path(_TMP_DIR) / "custom_open_keys_arr.json"
        # 1. 数组格式文件 + 自定义路径 MF_OPEN_API_KEYS_FILE + 环境变量只读并存
        legacy_arr = [
            {
                "key_sha256": _sha256("legacy_arr_raw_01"),
                "scopes": ["read:all"],
                "enabled": True,
                "custom_meta": "keep-me",
            }
        ]
        custom_file.write_text(json.dumps(legacy_arr, ensure_ascii=False), encoding="utf-8")

        env_only = {
            "keys": [
                {
                    "key_id": "env_readonly_bot",
                    "key_sha256": _sha256("env_secret_raw_99"),
                    "scopes": ["read:all"],
                    "enabled": True,
                }
            ]
        }
        old_keys_env = os.environ.get("MF_OPEN_API_KEYS", "")
        old_file_env = os.environ.get("MF_OPEN_API_KEYS_FILE", "")
        os.environ["MF_OPEN_API_KEYS"] = json.dumps(env_only, ensure_ascii=False)
        os.environ["MF_OPEN_API_KEYS_FILE"] = str(custom_file)
        get_settings.cache_clear()

        try:
            async with self._client("127.0.0.1") as http:
                r_list = await http.get("/api/system/settings/open-keys")
                self.assertEqual(r_list.status_code, 200)
                list_data = r_list.json()
                self.assertEqual(list_data["file_format"], "array")
                self.assertEqual(Path(list_data["file_path"]).resolve(), custom_file.resolve())
                ver0 = list_data["version"]

                # 环境变量 Key 只读禁止启停/删除
                r_env_dis = await http.patch(
                    "/api/system/settings/open-keys/env_readonly_bot/state",
                    json={"enabled": False, "expected_version": ver0},
                )
                self.assertEqual(r_env_dis.status_code, 403)
                r_env_del = await http.delete(f"/api/system/settings/open-keys/env_readonly_bot?expected_version={ver0}")
                self.assertEqual(r_env_del.status_code, 403)

                # 创建并立即启用新 Key：返回 201 + Cache-Control: no-store + 一次性明文，且保持数组格式与未知字段
                r_create = await http.post(
                    "/api/system/settings/open-keys",
                    json={
                        "name": "自动化巡检",
                        "scopes": ["read:all", "pt:search", "issue:submit"],
                        "rate_limit": {"read_qps": 25, "pt_live_per_minute": 8},
                        "webhook_url": "http://hook.v2640.local/terminal",
                        "webhook_secret": "wh_sec_v2640_aaa",
                        "request_id": "req_create_v2640_1",
                        "expected_version": ver0,
                    },
                )
                self.assertEqual(r_create.status_code, 201)
                self.assertIn("no-store", r_create.headers.get("cache-control", "").lower())
                created = r_create.json()
                raw_secret = created["secret"]
                new_kid = created["key"]["key_id"]
                ver1 = created["version"]
                self.assertTrue(raw_secret.startswith("mfk_") and len(raw_secret) >= 40)

                # 落盘必须保持数组结构、无明文、固定了存量条目的 key_id 且保留 custom_meta
                disk_arr = json.loads(custom_file.read_text(encoding="utf-8"))
                self.assertIsInstance(disk_arr, list)
                self.assertEqual(len(disk_arr), 2)
                self.assertEqual(disk_arr[0]["custom_meta"], "keep-me")
                self.assertTrue(disk_arr[0].get("key_id"))
                self.assertNotIn(raw_secret, custom_file.read_text(encoding="utf-8"))

                # 并发版本冲突 -> 409
                r_stale = await http.patch(
                    f"/api/system/settings/open-keys/{new_kid}/state",
                    json={"enabled": False, "expected_version": ver0},
                )
                self.assertEqual(r_stale.status_code, 409)

                # 新建 Key 立即生效鉴权 /api/open/v1/system/overview
                r_open = await http.get("/api/open/v1/system/overview", headers={"X-API-Key": raw_secret})
                self.assertEqual(r_open.status_code, 200)

                # 列表与错误响应绝不回显明文 secret 或 webhook_secret
                r_list2 = await http.get("/api/system/settings/open-keys")
                self.assertNotIn(raw_secret, r_list2.text)
                self.assertNotIn("wh_sec_v2640_aaa", r_list2.text)

                # 终态 Webhook（issue.terminal & pt_search_job.terminal）含 HMAC 签名；目标变更/停用/删除立即止发
                sent_hooks: list[tuple[str, dict, bytes]] = []

                class _FakeResp:
                    status_code = 200

                class _FakeAsyncClient:
                    def __init__(self, *a, **kw):
                        pass

                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *a):
                        return False

                    async def post(self, url, content=b"", headers=None):
                        sent_hooks.append((url, dict(headers or {}), bytes(content)))
                        return _FakeResp()

                with patch("app.services.open_pt_search_service.httpx.AsyncClient", _FakeAsyncClient):
                    st_iss = await deliver_static_webhook(
                        new_kid,
                        "issue.terminal",
                        {"issue_id": "iss_1", "status": "resolved"},
                        expected_webhook_url="http://hook.v2640.local/terminal",
                    )
                    self.assertEqual(st_iss, "delivered")
                    st_job = await deliver_static_webhook(
                        new_kid,
                        "pt_search_job.terminal",
                        {"job_id": "job_1", "status": "completed"},
                        expected_webhook_url="http://hook.v2640.local/terminal",
                    )
                    self.assertEqual(st_job, "delivered")
                    self.assertEqual(len(sent_hooks), 2)
                    # 验证带时间戳的 HMAC-SHA256 签名正确
                    ts_hdr = sent_hooks[0][1].get("X-MediaFlow-Timestamp", "")
                    expected_sig = "sha256=" + hmac.new(
                        b"wh_sec_v2640_aaa", f"{ts_hdr}.".encode("utf-8") + sent_hooks[0][2], hashlib.sha256
                    ).hexdigest()
                    self.assertEqual(sent_hooks[0][1].get("X-MediaFlow-Signature"), expected_sig)

                    # 回调目标与当前配置不一致 -> 立即止发
                    st_mismatch = await deliver_static_webhook(
                        new_kid,
                        "issue.terminal",
                        {"issue_id": "iss_2"},
                        expected_webhook_url="http://hook.old.local/other",
                    )
                    self.assertEqual(st_mismatch, "skipped")
                    self.assertEqual(len(sent_hooks), 2)

                    # 停用 Key -> 鉴权立即 401 且回调立即止发
                    r_off = await http.patch(
                        f"/api/system/settings/open-keys/{new_kid}/state",
                        json={"enabled": False, "expected_version": ver1},
                    )
                    self.assertEqual(r_off.status_code, 200)
                    ver2 = r_off.json()["version"]
                    r_open_off = await http.get("/api/open/v1/system/overview", headers={"X-API-Key": raw_secret})
                    self.assertEqual(r_open_off.status_code, 401)
                    st_disabled = await deliver_static_webhook(
                        new_kid,
                        "issue.terminal",
                        {"issue_id": "iss_3"},
                        expected_webhook_url="http://hook.v2640.local/terminal",
                    )
                    self.assertEqual(st_disabled, "not_configured")

                    # 删除 Key -> 立即生效、无法再用且无残余回调
                    r_del = await http.delete(f"/api/system/settings/open-keys/{new_kid}?expected_version={ver2}")
                    self.assertEqual(r_del.status_code, 200)
                    r_open_del = await http.get("/api/open/v1/system/overview", headers={"X-API-Key": raw_secret})
                    self.assertEqual(r_open_del.status_code, 401)
                    st_deleted = await deliver_static_webhook(
                        new_kid,
                        "pt_search_job.terminal",
                        {"job_id": "job_2"},
                        expected_webhook_url="http://hook.v2640.local/terminal",
                    )
                    self.assertEqual(st_deleted, "not_configured")
        finally:
            os.environ["MF_OPEN_API_KEYS"] = old_keys_env
            if old_file_env:
                os.environ["MF_OPEN_API_KEYS_FILE"] = old_file_env
            else:
                os.environ.pop("MF_OPEN_API_KEYS_FILE", None)
            get_settings.cache_clear()


if __name__ == "__main__":
    unittest.main()
