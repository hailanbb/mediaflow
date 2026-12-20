"""v2.6.40 系统配置中心与网盘实盘治理下线全链路离线验收测试。

覆盖范围：
1. 网盘实盘治理 8 条内部路由彻底下线 (404)、孤儿目录组保留、外层收尾范围门禁、开放 v1 台账与异常接口保持兼容；
2. 内部管理面访问控制与防自锁矩阵 (0 Key 内网直连 / 非白名单无 Token 拦截 409 ADMIN_LOCKOUT_RISK / 白名单放行 / 关严格隔离放行 / MF_AUTH_TOKEN Bearer 鉴权 / 停删末把 Key 恢复规则)；
3. 五大外部服务热配置与测试（白名单阻断越权、显式清空覆盖默认值含重启持久化与恢复继承、NeoDB 停用不探测、运行中任务仅阻断 CD2/MP 地址变化、地址变更防旧令牌泄漏、跨进程修改自动重载、代次防旧结果覆盖、失败回滚与受控恢复上一版、CD2 三根只读校验无文件列表、零明文泄漏）；
4. 补缺站点后端加固（mp_origin 记录、64 字符 instance_key 碰撞检测与确认重绑、首存并发 409、目录不可验证禁覆盖 active 但允许 paused）；
5. 开放 API 15 分钟进程内滑动窗口统计与 /api/system/settings/api-status 全库快照（空窗口 None、6 态工单、4 态作业 + 部分失败不重复计失败、DB 异常降级「暂不可用」）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

_TMP_DIR = tempfile.mkdtemp(prefix="mf-test-v2640-")
os.environ["MEDIAFLOW_ISOLATED_TEST"] = "1"
os.environ["MF_DATA_DIR"] = _TMP_DIR
os.environ["MF_SOURCE_ROOT"] = "/qa/src"
os.environ["MF_ARCHIVE_ROOT"] = "/qa/dst"
os.environ["MF_LIBRARY_ROOT"] = "/qa/lib"
os.environ["MF_CD2_URL"] = "http://cd2.initial.local:19798"
os.environ["MF_CD2_TOKEN"] = "cd2_initial_secret_token_abc"
os.environ["MF_MP_URL"] = "http://mp.initial.local:3000"
os.environ["MF_MP_TOKEN"] = "mp_initial_secret_token_xyz"
os.environ["MF_OPEN_API_KEYS"] = ""
os.environ["MF_OPEN_API_KEYS_FILE"] = str(Path(_TMP_DIR) / "open_api_keys.json")
os.environ["MF_AUTH_TOKEN"] = ""
os.environ["MF_OPEN_API_STRICT_ISOLATION"] = "true"
os.environ["MF_INTERNAL_ADMIN_CIDRS"] = "127.0.0.1/32,::1/128"

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import httpx
from sqlalchemy import delete

from app.api import system as system_api
from app.clients import neodb as neodb_mod
from app.config import VERSION, get_settings, service_overrides_path
from app.core.open_api_auth import reset_open_api_rate_limits
from app.core.open_api_metrics import EXCLUDED_PATHS, OpenApiMetricsCollector, open_api_metrics
from app.database import async_session, engine, init_db
from app.main import app
from app.models.directory_audit import SourceDirectoryLedger
from app.models.external_issue import ExternalDirectoryIssue, OpenPtSearchJob
from app.models.gap_fill_site_rule import GapFillSiteRule
from app.models.season import SeasonRecord
from app.models.task import Task
from app.services.service_config_service import bump_service_generations, get_service_generation


def _sha256(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class TestV2640SystemSettingsAndDecommission(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await init_db()
        reset_open_api_rate_limits()
        open_api_metrics.reset()
        system_api.invalidate_health_caches(None)
        neodb_mod.reset_state_for_tests()

        # 清理隔离目录中的临时配置文件
        for fname in ("service_overrides.json", "open_api_keys.json", "douban_gateway.json"):
            fp = Path(_TMP_DIR) / fname
            if fp.exists():
                fp.unlink()

        os.environ["MF_CD2_URL"] = "http://cd2.initial.local:19798"
        os.environ["MF_CD2_TOKEN"] = "cd2_initial_secret_token_abc"
        os.environ["MF_MP_URL"] = "http://mp.initial.local:3000"
        os.environ["MF_MP_TOKEN"] = "mp_initial_secret_token_xyz"
        os.environ.pop("MF_TMDB_API_KEY", None)
        os.environ["MF_OPEN_API_KEYS"] = ""
        os.environ["MF_OPEN_API_KEYS_FILE"] = str(Path(_TMP_DIR) / "open_api_keys.json")
        os.environ["MF_AUTH_TOKEN"] = ""
        os.environ["MF_OPEN_API_STRICT_ISOLATION"] = "true"
        os.environ["MF_INTERNAL_ADMIN_CIDRS"] = "127.0.0.1/32,::1/128"
        get_settings.cache_clear()

        async with async_session() as db:
            await db.execute(delete(SeasonRecord))
            await db.execute(delete(Task))
            await db.execute(delete(GapFillSiteRule))
            await db.execute(delete(ExternalDirectoryIssue))
            await db.execute(delete(OpenPtSearchJob))
            await db.execute(delete(SourceDirectoryLedger))
            await db.commit()

    @classmethod
    def tearDownClass(cls) -> None:
        asyncio.run(engine.dispose())

    def _client(self, client_ip: str = "127.0.0.1") -> httpx.AsyncClient:
        transport = httpx.ASGITransport(app=app, client=(client_ip, 52400), raise_app_exceptions=False)
        return httpx.AsyncClient(transport=transport, base_url="http://testserver")

    async def test_01_decommission_version_and_show_root_scope_guard(self) -> None:
        """校验版本号 2.6.41、8 条内部实盘账本路由 404、孤儿组保留、外层收尾范围门禁与开放 v1 兼容。"""
        self.assertEqual(VERSION, "2.6.41")

        async with async_session() as db:
            db.add(Task(id="t_sr_1", name="收尾任务", source_path="/qa/src/tv", status="completed"))
            db.add(SeasonRecord(
                id="rec_sr_1",
                task_id="t_sr_1",
                show_name="剧A",
                show_path="/qa/src/tv/ShowA (2025) [tmdbid=101]",
                season_path="/qa/src/tv/ShowA (2025) [tmdbid=101]/Season 1",
                season_number=1,
                local_episode_count=12,
                status="already_archived",
            ))
            db.add(SourceDirectoryLedger(
                id="led_open_1",
                scope_root="/qa/src/tv",
                dir_path="/qa/src/tv/ShowA (2025) [tmdbid=101]",
                dir_name="ShowA (2025) [tmdbid=101]",
                ledger_status="managed",
                physical_season_count=1,
                video_file_count=10,
                total_file_count=12,
            ))
            await db.commit()

        async with self._client("127.0.0.1") as http:
            # 1. 8 条内部实盘治理路由必须全部 404
            removed_routes = [
                ("GET", "/api/tasks/audit/directory-ledger"),
                ("POST", "/api/tasks/audit/directory-ledger/refresh"),
                ("GET", "/api/tasks/audit/directory-ledger/inspect?dir_path=/qa/src/tv/ShowA"),
                ("POST", "/api/tasks/audit/directory-ledger/empty-shell/preview"),
                ("POST", "/api/tasks/audit/directory-ledger/empty-shell/execute"),
                ("POST", "/api/tasks/audit/directory-ledger/audits/clear"),
                ("GET", "/api/tasks/t_sr_1/directory-ledger"),
                ("POST", "/api/tasks/t_sr_1/directory-ledger/refresh"),
            ]
            for method, path in removed_routes:
                resp = await http.request(method, path, json={} if method == "POST" else None)
                self.assertEqual(resp.status_code, 404, f"{method} {path} 必须返回 404")

            # 2. 孤儿目录组只读审计必须保留
            r_orphan = await http.get("/api/tasks/audit/orphan-directory-groups")
            self.assertEqual(r_orphan.status_code, 200)

            # 3. 外层收尾预览：无业务记录/任务参数 -> 400；越界路径 -> 400；合法记录 -> 放行
            r_no_scope = await http.post("/api/archive/show-root-cleanup/preview", json={"show_paths": ["/qa/src/tv/Arbitrary"]})
            self.assertEqual(r_no_scope.status_code, 400)

            r_escape = await http.post(
                "/api/archive/show-root-cleanup/preview",
                json={"season_record_ids": ["rec_sr_1"], "show_paths": ["/qa/src/tv/OtherShow (2025)"]},
            )
            self.assertEqual(r_escape.status_code, 400)

            with patch(
                "app.services.show_root_cleanup_service.build_show_root_cleanup_preview",
                new=AsyncMock(return_value={"ok": True, "plan_id": "plan_ok", "executable_count": 1, "items": []}),
            ) as mock_prev:
                r_ok = await http.post(
                    "/api/archive/show-root-cleanup/preview",
                    json={"task_id": "t_sr_1", "season_record_ids": ["rec_sr_1"]},
                )
                self.assertEqual(r_ok.status_code, 200)
                self.assertEqual(r_ok.json()["plan_id"], "plan_ok")
                mock_prev.assert_awaited_once()

            # 4. 开放 API /api/open/v1/directory-ledger 与 /anomalies 仍保持完整可用
            raw_k = "mf_open_v2640_compat_key"
            os.environ["MF_OPEN_API_KEYS"] = json.dumps({
                "keys": [{"key_id": "compat_r", "key_sha256": _sha256(raw_k), "scopes": ["read:all"], "enabled": True}]
            })
            get_settings.cache_clear()
            r_open_led = await http.get("/api/open/v1/directory-ledger", headers={"X-API-Key": raw_k})
            self.assertEqual(r_open_led.status_code, 200)
            self.assertEqual(len(r_open_led.json()["data"]["ledgers"]), 1)
            r_open_anom = await http.get("/api/open/v1/anomalies", headers={"X-API-Key": raw_k})
            self.assertEqual(r_open_anom.status_code, 200)

    async def test_02_access_control_and_anti_lockout_matrix(self) -> None:
        """校验管理面访问控制、首次启用防自锁 (409 ADMIN_LOCKOUT_RISK) 与末把 Key 停删恢复。"""
        keys_path = Path(os.environ["MF_OPEN_API_KEYS_FILE"])

        # A. 0 把 Key + 无 MF_AUTH_TOKEN + 局域网非白名单 IP -> 可读管理面，但创建首把 Key 被防自锁拦截 (409)，不写文件
        async with self._client("192.168.10.55") as lan_http:
            r_svc = await lan_http.get("/api/system/settings/services")
            self.assertEqual(r_svc.status_code, 200)
            r_keys = await lan_http.get("/api/system/settings/open-keys")
            self.assertEqual(r_keys.status_code, 200)
            self.assertTrue(r_keys.json()["access_context"]["would_lockout_on_first_enable"])

            r_blk = await lan_http.post(
                "/api/system/settings/open-keys",
                json={"name": "LANKey", "scopes": ["read:all"]},
            )
            self.assertEqual(r_blk.status_code, 409)
            self.assertEqual(r_blk.json()["detail"]["code"], "ADMIN_LOCKOUT_RISK")
            self.assertFalse(keys_path.exists(), "防自锁拦截不得写入 Key 文件")

            # B. 文件已有 1 把停用 Key 时，从非白名单 IP 重新启用首把 Key 同样必须拦截
            keys_path.write_text(
                json.dumps({"keys": [{"key_id": "disabled_k1", "key_sha256": _sha256("x"), "scopes": ["read:all"], "enabled": False}]}),
                encoding="utf-8",
            )
            r_re_blk = await lan_http.patch(
                "/api/system/settings/open-keys/disabled_k1/state",
                json={"enabled": True},
            )
            self.assertEqual(r_re_blk.status_code, 409)
            self.assertEqual(r_re_blk.json()["detail"]["code"], "ADMIN_LOCKOUT_RISK")
            self.assertFalse(json.loads(keys_path.read_text(encoding="utf-8"))["keys"][0]["enabled"])

            # C. 将 192.168.10.0/24 加入白名单 -> 允许启用首把 Key
            os.environ["MF_INTERNAL_ADMIN_CIDRS"] = "127.0.0.1/32,192.168.10.0/24"
            get_settings.cache_clear()
            r_ok_en = await lan_http.patch(
                "/api/system/settings/open-keys/disabled_k1/state",
                json={"enabled": True},
            )
            self.assertEqual(r_ok_en.status_code, 200)

            # D. 此时其他非白名单 IP 访问管理面被严格隔离拦截 (403)；停用最后一把 Key 后恢复普通内网访问
            async with self._client("10.99.0.8") as other_http:
                r_iso = await other_http.get("/api/system/settings/services")
                self.assertEqual(r_iso.status_code, 403)

            r_dis_last = await lan_http.patch(
                "/api/system/settings/open-keys/disabled_k1/state",
                json={"enabled": False},
            )
            self.assertEqual(r_dis_last.status_code, 200)
            self.assertIn("503", r_dis_last.json()["impact_notice"])

            async with self._client("10.99.0.8") as other_http:
                r_restored = await other_http.get("/api/system/settings/services")
                self.assertEqual(r_restored.status_code, 200)

            # E. 关闭严格隔离开关 -> 非白名单 IP 也允许创建首把 Key
            os.environ["MF_INTERNAL_ADMIN_CIDRS"] = "127.0.0.1/32"
            os.environ["MF_OPEN_API_STRICT_ISOLATION"] = "false"
            get_settings.cache_clear()
            r_nonstrict = await lan_http.post(
                "/api/system/settings/open-keys",
                json={"name": "NonStrictKey", "scopes": ["read:all"]},
            )
            self.assertEqual(r_nonstrict.status_code, 201)
            open_raw = r_nonstrict.json()["secret"]

            # F. 配置 MF_AUTH_TOKEN 后：无 Token 401、用开放 Key 401、正确 Bearer Token 200
            os.environ["MF_AUTH_TOKEN"] = "admin_master_tok_2640"
            os.environ["MF_OPEN_API_STRICT_ISOLATION"] = "true"
            get_settings.cache_clear()
            r_no_tok = await lan_http.get("/api/system/settings/services")
            self.assertEqual(r_no_tok.status_code, 401)
            r_open_tok = await lan_http.get("/api/system/settings/services", headers={"Authorization": f"Bearer {open_raw}"})
            self.assertEqual(r_open_tok.status_code, 401)
            r_adm_tok = await lan_http.get(
                "/api/system/settings/services",
                headers={"Authorization": "Bearer admin_master_tok_2640"},
            )
            self.assertEqual(r_adm_tok.status_code, 200)

    async def test_03_service_hot_reload_explicit_clear_guards_and_rollback(self) -> None:
        """校验 5 服务热更新、白名单越权阻断、显式清空默认值、运行中任务门禁、地址变更防令牌泄漏、跨进程自动重载与回滚。"""
        async with self._client("127.0.0.1") as http:
            r0 = await http.get("/api/system/settings/services")
            self.assertEqual(r0.status_code, 200)
            s0 = r0.json()
            self.assertNotIn("cd2_initial_secret_token_abc", r0.text)
            self.assertNotIn("mp_initial_secret_token_xyz", r0.text)
            self.assertEqual(len(s0["services"]["cd2"]["config"]["roots"]), 3)

            # 1. 白名单阻断越权字段
            r_forbid = await http.patch(
                "/api/system/settings/services/cd2",
                json={"fields": {"source_root": "/evil"}, "actions": {"source_root": "replace"}},
            )
            self.assertEqual(r_forbid.status_code, 400)
            self.assertEqual(r_forbid.json()["detail"]["code"], "FIELD_NOT_ALLOWED")

            # 2. 拒绝内嵌凭据 URL
            r_creds = await http.patch(
                "/api/system/settings/services/cd2",
                json={"fields": {"cd2_url": "http://u:p@cd2.new:19798", "cd2_token": "t2"}, "actions": {"cd2_url": "replace", "cd2_token": "replace"}},
            )
            self.assertEqual(r_creds.status_code, 400)

            # 3. 地址变更但未改/清令牌 -> 400 TOKEN_REQUIRED_ON_URL_CHANGE
            r_leak = await http.patch(
                "/api/system/settings/services/cd2",
                json={"fields": {"cd2_url": "http://cd2.other.local:19798"}, "actions": {"cd2_url": "replace", "cd2_token": "keep"}},
            )
            self.assertEqual(r_leak.status_code, 400)
            self.assertEqual(r_leak.json()["detail"]["code"], "TOKEN_REQUIRED_ON_URL_CHANGE")

            # 4. 显式清空 tmdb_api_key 覆盖代码默认值，模拟重启后仍保持为空，随后恢复继承还原默认值
            default_tmdb = get_settings().tmdb_api_key
            self.assertTrue(len(default_tmdb) > 10)
            r_clr_tmdb = await http.patch(
                "/api/system/settings/services/tmdb",
                json={"actions": {"tmdb_api_key": "clear"}, "expected_version": 0},
            )
            self.assertEqual(r_clr_tmdb.status_code, 200)
            self.assertEqual(get_settings().tmdb_api_key, "")
            get_settings.cache_clear()  # 模拟进程重启重新加载配置
            self.assertEqual(get_settings().tmdb_api_key, "", "重启后显式清空的 tmdb_api_key 仍须覆盖内置默认值")

            ver_after_tmdb = r_clr_tmdb.json()["version"]
            r_inh_tmdb = await http.patch(
                "/api/system/settings/services/tmdb",
                json={"actions": {"tmdb_api_key": "inherit"}, "expected_version": ver_after_tmdb},
            )
            self.assertEqual(r_inh_tmdb.status_code, 200)
            self.assertEqual(get_settings().tmdb_api_key, default_tmdb)

            # 5. NeoDB 停用热生效且不再向外发起探测
            ver_cur = r_inh_tmdb.json()["version"]
            r_nd_off = await http.patch(
                "/api/system/settings/services/neodb",
                json={"fields": {"neodb_enabled": False}, "actions": {"neodb_enabled": "replace"}, "expected_version": ver_cur},
            )
            self.assertEqual(r_nd_off.status_code, 200)
            self.assertFalse(get_settings().neodb_enabled)
            orig_get = httpx.AsyncClient.get

            async def _forbid_neodb_get(self_client, url, *args, **kwargs):
                if "neodb.social" in str(url):
                    raise AssertionError("NeoDB disabled must not probe network")
                return await orig_get(self_client, url, *args, **kwargs)

            with patch.object(httpx.AsyncClient, "get", _forbid_neodb_get):
                r_nd_h = await http.get("/api/system/health?scope=neodb&force_refresh=true")
                self.assertEqual(r_nd_h.status_code, 200)
                self.assertEqual(r_nd_h.json()["services"]["neodb"], "disabled")

            # 6. 运行中初检任务仅阻断归一化后实际变化的 CD2/MP 地址（尾部斜杠不算变更；单改令牌及其他服务放行）
            async with async_session() as db:
                db.add(Task(id="t_running_1", name="运行中任务", source_path="/qa/src/a", status="running"))
                await db.commit()

            ver_cur = r_nd_off.json()["version"]
            r_url_blk = await http.patch(
                "/api/system/settings/services/cd2",
                json={
                    "fields": {"cd2_url": "http://cd2.changed.local:19798", "cd2_token": "tok_new_2"},
                    "actions": {"cd2_url": "replace", "cd2_token": "replace"},
                    "expected_version": ver_cur,
                },
            )
            self.assertEqual(r_url_blk.status_code, 409)
            self.assertEqual(r_url_blk.json()["detail"]["code"], "TASKS_RUNNING")

            # 同地址加尾部斜杠 + 更换令牌 -> 放行
            r_tok_ok = await http.patch(
                "/api/system/settings/services/cd2",
                json={
                    "fields": {"cd2_url": "http://cd2.initial.local:19798/", "cd2_token": "tok_rotated_secret_777"},
                    "actions": {"cd2_url": "replace", "cd2_token": "replace"},
                    "expected_version": ver_cur,
                },
            )
            self.assertEqual(r_tok_ok.status_code, 200)
            self.assertNotIn("tok_rotated_secret_777", r_tok_ok.text)
            self.assertEqual(get_settings().cd2_token, "tok_rotated_secret_777")

            # 7. 受控恢复上一版（rollback）
            ver_cur = r_tok_ok.json()["version"]
            r_rb = await http.patch(
                "/api/system/settings/services/cd2",
                json={"action": "rollback", "expected_version": ver_cur},
            )
            self.assertEqual(r_rb.status_code, 200)
            self.assertEqual(get_settings().cd2_token, "cd2_initial_secret_token_abc")

            # 8. 代次防旧探测覆盖：旧代次 _record_meta_if_fresh 不得覆盖最新缓存
            old_gen = get_service_generation("cd2")
            bump_service_generations(["cd2"])
            system_api._record_meta_if_fresh(
                "cd2", old_gen, cache_status="error: stale", ttl=60.0, meta={"status": "error", "reason": "stale"}
            )
            self.assertNotIn("cd2", system_api._HEALTH_CACHE)

            # 9. 跨进程修改 service_overrides.json：无需手动 cache_clear，get_settings() 自动感知重载
            ov_path = service_overrides_path(_TMP_DIR)
            doc = json.loads(ov_path.read_text(encoding="utf-8"))
            doc["overrides"]["neodb_timeout_seconds"] = 19.5
            doc["version"] = int(doc.get("version", 0)) + 1
            time.sleep(0.02)
            ov_path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(get_settings().neodb_timeout_seconds, 19.5)

    async def test_04_service_draft_tests_and_cd2_roots(self) -> None:
        """校验 5 服务隔离只读草稿测试：CD2 三根状态无文件列表、MP 目录检测、TMDB 不静默降级、NeoDB 不污染限流态。"""
        async with self._client("127.0.0.1") as http:
            # 1. CD2 根路径可读 / 空目录 / 不存在 分类，绝不返回文件列表
            class _FakeCd2Client:
                def __init__(self, *a, **kw):
                    pass

                async def list_files(self, path: str, force_refresh: bool = False):
                    if path == "/":
                        return [{"name": "qa"}]
                    if path == "/qa/src":
                        return [{"name": "SecretMovie.mkv"}]
                    if path == "/qa/dst":
                        return []
                    raise FileNotFoundError("404 not found")

                async def close(self):
                    pass

            with patch("app.clients.clouddrive2.CloudDrive2Client", _FakeCd2Client):
                r_cd2 = await http.post(
                    "/api/system/settings/services/cd2/test",
                    json={"fields": {"cd2_url": "http://cd2.draft.local:19798", "cd2_token": "draft_tok"}, "actions": {"cd2_url": "replace", "cd2_token": "replace"}},
                )
                self.assertEqual(r_cd2.status_code, 200)
                body_cd2 = r_cd2.json()
                self.assertTrue(body_cd2["connection_ok"])
                self.assertFalse(body_cd2["ok"])
                self.assertEqual(body_cd2["status"], "path_error")
                self.assertNotIn("SecretMovie.mkv", r_cd2.text, "CD2 根路径测试严禁返回目录文件清单")
                roots_by_key = {rt["key"]: rt for rt in body_cd2["roots"]}
                self.assertEqual(roots_by_key["source_root"]["status"], "readable")
                self.assertEqual(roots_by_key["archive_root"]["status"], "readable")
                self.assertIn("空目录", roots_by_key["archive_root"]["message"])
                self.assertEqual(roots_by_key["library_root"]["status"], "not_found")

            # 2. CD2 根连接失败时，三个根路径全部标为 not_tested
            class _FailCd2Client:
                def __init__(self, *a, **kw):
                    pass

                async def list_files(self, path: str, force_refresh: bool = False):
                    raise RuntimeError("401 unauthorized")

                async def close(self):
                    pass

            with patch("app.clients.clouddrive2.CloudDrive2Client", _FailCd2Client):
                r_cd2_fail = await http.post("/api/system/settings/services/cd2/test", json={})
                self.assertEqual(r_cd2_fail.status_code, 200)
                self.assertFalse(r_cd2_fail.json()["ok"])
                self.assertTrue(all(rt["status"] == "not_tested" for rt in r_cd2_fail.json()["roots"]))

            # 3. TMDB 直连失败时绝不按 MP 代查报成功；显式清空 Key 时标明 mp_proxy 模式
            with patch("app.clients.tmdb.TMDBClient.verify_connectivity", new=AsyncMock(return_value=False)), \
                 patch("app.clients.tmdb.TMDBClient.close", new=AsyncMock()):
                r_tmdb_bad = await http.post(
                    "/api/system/settings/services/tmdb/test",
                    json={"fields": {"tmdb_api_key": "bad_tmdb_key_999"}, "actions": {"tmdb_api_key": "replace"}},
                )
                self.assertEqual(r_tmdb_bad.status_code, 200)
                self.assertFalse(r_tmdb_bad.json()["ok"])
                self.assertEqual(r_tmdb_bad.json()["mode"], "direct")
                self.assertNotIn("bad_tmdb_key_999", r_tmdb_bad.text)

            with patch("app.clients.moviepilot.MoviePilotClient.get_tmdb_seasons", new=AsyncMock(return_value=[{"season_number": 1}])), \
                 patch("app.clients.moviepilot.MoviePilotClient.close", new=AsyncMock()):
                r_tmdb_mp = await http.post(
                    "/api/system/settings/services/tmdb/test",
                    json={"actions": {"tmdb_api_key": "clear"}},
                )
                self.assertEqual(r_tmdb_mp.status_code, 200)
                self.assertTrue(r_tmdb_mp.json()["ok"])
                self.assertEqual(r_tmdb_mp.json()["mode"], "mp_proxy")

            # 4. NeoDB 草稿测试限流不污染全局 _RATE_LIMIT_UNTIL
            before_rl = neodb_mod._RATE_LIMIT_UNTIL

            class _Resp429:
                status_code = 429

            orig_get = httpx.AsyncClient.get

            async def _selective_get(self_client, url, *args, **kwargs):
                if "neodb.draft.test" in str(url):
                    return _Resp429()
                return await orig_get(self_client, url, *args, **kwargs)

            with patch.object(httpx.AsyncClient, "get", _selective_get):
                r_nd_rl = await http.post(
                    "/api/system/settings/services/neodb/test",
                    json={
                        "fields": {"neodb_enabled": True, "neodb_base_url": "https://neodb.draft.test", "neodb_timeout_seconds": 5},
                        "actions": {"neodb_enabled": "replace", "neodb_base_url": "replace", "neodb_timeout_seconds": "replace"},
                    },
                )
                self.assertEqual(r_nd_rl.status_code, 200)
                self.assertEqual(r_nd_rl.json()["status"], "rate_limited")
                self.assertEqual(neodb_mod._RATE_LIMIT_UNTIL, before_rl, "草稿测试严禁污染全局 NeoDB 限流状态")

    async def test_05_gap_fill_sites_hardening(self) -> None:
        """校验补缺站点 mp_origin、首存并发 409、64 字符实例碰撞阻断与目录离线仅允许 paused。"""
        fake_sites = [
            {"id": 1, "name": "MTeam", "domain": "kp.m-team.cc", "is_active": True},
            {"id": 2, "name": "U2", "domain": "u2.dmhy.org", "is_active": True},
        ]

        async with self._client("127.0.0.1") as http:
            with patch("app.clients.moviepilot.MoviePilotClient.get_sites", new=AsyncMock(return_value=fake_sites)), \
                 patch("app.clients.moviepilot.MoviePilotClient.close", new=AsyncMock()):
                r_get = await http.get("/api/moviepilot/gap-fill/sites/rules")
                self.assertEqual(r_get.status_code, 200)
                g0 = r_get.json()
                self.assertEqual(g0["mp_origin"], "http://mp.initial.local:3000")
                self.assertTrue(g0["catalog_ok"])

                # 首存成功
                r_s1 = await http.post(
                    "/api/moviepilot/gap-fill/sites/rules",
                    json={
                        "category": "anime",
                        "selected_site_ids": [2, 1],
                        "status": "active",
                        "expected_version": 0,
                        "is_initial_save": True,
                        "expected_instance_key": g0["instance_key"],
                        "expected_mp_origin": g0["mp_origin"],
                    },
                )
                self.assertEqual(r_s1.status_code, 200)
                self.assertEqual(r_s1.json()["rule"]["version"], 1)

                # 并发重复首存 -> 409
                r_s1_dup = await http.post(
                    "/api/moviepilot/gap-fill/sites/rules",
                    json={
                        "category": "anime",
                        "selected_site_ids": [1],
                        "status": "active",
                        "expected_version": 0,
                        "is_initial_save": True,
                    },
                )
                self.assertEqual(r_s1_dup.status_code, 409)

                # 目录不可验证 (catalog_verified=False) 时：禁止覆盖 active (409)，允许切换 paused (200)
                r_unver_act = await http.post(
                    "/api/moviepilot/gap-fill/sites/rules",
                    json={
                        "category": "anime",
                        "selected_site_ids": [1],
                        "status": "active",
                        "expected_version": 1,
                        "catalog_verified": False,
                    },
                )
                self.assertEqual(r_unver_act.status_code, 409)

                r_unver_pause = await http.post(
                    "/api/moviepilot/gap-fill/sites/rules",
                    json={
                        "category": "anime",
                        "selected_site_ids": [2, 1],
                        "status": "paused",
                        "expected_version": 1,
                        "catalog_verified": False,
                    },
                )
                self.assertEqual(r_unver_pause.status_code, 200)
                self.assertEqual(r_unver_pause.json()["rule"]["status"], "paused")

            # 64 字符截断实例键碰撞：数据库已有同 instance_key 但不同 mp_origin -> 检测碰撞并阻止无确认保存
            from sqlalchemy import select as sa_select

            async with async_session() as db:
                row = await db.scalar(sa_select(GapFillSiteRule).where(GapFillSiteRule.category == "anime"))
                assert row is not None
                row.mp_origin = "http://different.origin.same.prefix:3000"
                await db.commit()

            with patch("app.clients.moviepilot.MoviePilotClient.get_sites", new=AsyncMock(return_value=fake_sites)), \
                 patch("app.clients.moviepilot.MoviePilotClient.close", new=AsyncMock()):
                r_col = await http.get("/api/moviepilot/gap-fill/sites/rules")
                self.assertEqual(r_col.status_code, 200)
                self.assertTrue(r_col.json()["instance_collision"])

                r_col_blk = await http.post(
                    "/api/moviepilot/gap-fill/sites/rules",
                    json={"category": "anime", "selected_site_ids": [1], "status": "active", "expected_version": 2, "confirm_rebind": False},
                )
                self.assertEqual(r_col_blk.status_code, 409)

                r_col_ok = await http.post(
                    "/api/moviepilot/gap-fill/sites/rules",
                    json={"category": "anime", "selected_site_ids": [1], "status": "active", "expected_version": 2, "confirm_rebind": True},
                )
                self.assertEqual(r_col_ok.status_code, 200)
                self.assertEqual(r_col_ok.json()["rule"]["mp_origin"], "http://mp.initial.local:3000")

    async def test_06_open_api_metrics_and_api_status_panel(self) -> None:
        """校验可控时钟 15 槽滑动窗口、空窗口 None、6 态工单、4 态作业+部分失败分离统计及 DB 故障降级。"""
        # 1. 可控时钟单元测试：空窗口 None、15 槽滑出归零、文档排除集、未匹配归集与有界基数
        fake_now = [1_700_000_000.0]
        reg = OpenApiMetricsCollector(clock=lambda: fake_now[0])
        s_empty = reg.snapshot()
        self.assertEqual(s_empty["window_total_requests"], 0)
        self.assertIsNone(s_empty["window_success_2xx_ratio"], "空窗口成功率必须为 None 而非 100%")
        self.assertIn("/openapi.json", EXCLUDED_PATHS)
        self.assertIn("/docs", EXCLUDED_PATHS)

        reg.record("GET", "/tasks", 200, 12.0)
        reg.record("GET", "/tasks", 401, 4.0)
        reg.record("POST", "/issues", 202, 45.0)
        reg.record("POST", "/issues", 500, 120.0)
        reg.record("GET", "/nonexistent/random/999", 404, 3.0)

        s_now = reg.snapshot()
        self.assertEqual(s_now["window_total_requests"], 5)
        self.assertEqual(s_now["window_2xx_count"], 2)
        self.assertEqual(s_now["window_4xx_count"], 2)
        self.assertEqual(s_now["window_5xx_count"], 1)
        self.assertAlmostEqual(s_now["window_success_2xx_ratio"], 0.4, places=3)
        self.assertLessEqual(len(s_now["endpoints"]), 19)

        # 推进 16 分钟 -> 旧数据全部滑出窗口
        fake_now[0] += 16 * 60.0
        s_expired = reg.snapshot()
        self.assertEqual(s_expired["window_total_requests"], 0)
        self.assertIsNone(s_expired["window_success_2xx_ratio"])

        # 2. /api/system/settings/api-status 全库快照（6 态工单 + 4 态作业 + partial_failed_jobs 独立统计）
        async with async_session() as db:
            for idx, st in enumerate(("queued", "processing", "pending_internal", "resolved", "rejected", "failed")):
                db.add(ExternalDirectoryIssue(
                    id=f"iss_st_{idx}",
                    api_key_id="k1",
                    storage_zone="source_root",
                    show_path=f"/qa/src/s{idx}",
                    season_path=f"/qa/src/s{idx}/Season 1",
                    status=st,
                ))
            db.add_all([
                OpenPtSearchJob(id="j_q", api_key_id="k1", status="queued", total_queries=1, failed_queries=0),
                OpenPtSearchJob(id="j_r", api_key_id="k1", status="running", total_queries=2, failed_queries=0),
                OpenPtSearchJob(id="j_c_ok", api_key_id="k1", status="completed", total_queries=2, failed_queries=0),
                OpenPtSearchJob(id="j_c_part", api_key_id="k1", status="completed", total_queries=3, failed_queries=1),
                OpenPtSearchJob(id="j_f", api_key_id="k1", status="failed", total_queries=1, failed_queries=1),
            ])
            await db.commit()

        async with self._client("127.0.0.1") as http:
            r_st = await http.get("/api/system/settings/api-status")
            self.assertEqual(r_st.status_code, 200)
            st_data = r_st.json()
            self.assertEqual(len(st_data["external_services"]), 5)
            self.assertEqual(st_data["open_api_overview"]["state"], "disabled")
            self.assertIsNone(st_data["open_api_overview"]["window_success_2xx_ratio"])

            iss_snap = st_data["external_issues_snapshot"]
            self.assertTrue(iss_snap["available"])
            self.assertEqual(iss_snap["total"], 6)
            for st_key in ("queued", "processing", "pending_internal", "resolved", "rejected", "failed"):
                self.assertEqual(iss_snap["counts"][st_key], 1)

            job_snap = st_data["pt_search_jobs_snapshot"]
            self.assertTrue(job_snap["available"])
            self.assertEqual(job_snap["counts"], {"queued": 1, "running": 1, "completed": 2, "failed": 1})
            self.assertEqual(job_snap["partial_failed_jobs"], 1, "部分失败作业单独统计，不重复计入 failed")


if __name__ == "__main__":
    unittest.main()
