"""v2.6.48 单管理员 (admin) Web 登录、首次访问设密、24h/30d 会话保持、修改密码、防爆破、CSRF 与 CLI 重置全链路离线验收。"""

from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

_TMP = tempfile.TemporaryDirectory(prefix="mf-2648-auth-", ignore_cleanup_errors=True)
os.environ.update(
    MEDIAFLOW_ISOLATED_TEST="1",
    MF_WEB_AUTH_ENABLED="true",
    MF_DATA_DIR=_TMP.name,
    MF_SOURCE_ROOT="/src",
    MF_ARCHIVE_ROOT="/arc",
    MF_LIBRARY_ROOT="/arc",
    MF_CD2_URL="http://192.168.1.10:19798",
    MF_CD2_WEB_URL="https://cd2.example.com",
    MF_CD2_TOKEN="cd2-secret-2648",
    MF_MP_URL="",
    MF_MP_TOKEN="",
    MF_AUTH_TOKEN="",
    MF_TMDB_API_KEY="",
    MF_OPEN_API_KEYS="",
    MF_OPEN_API_KEYS_FILE=str(Path(_TMP.name) / "open_api_keys.json"),
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx

from app.config import VERSION, get_settings
from app.core.open_api_auth import reset_open_api_rate_limits
from app.database import engine, init_db
from app.main import app
from app.services.admin_auth_service import (
    MF_SESSION_COOKIE,
    _cli_main,
    admin_auth_file_path,
    invalidate_admin_auth_cache,
    reset_login_rate_limits,
)


class TestV2648AdminAuth(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        get_settings.cache_clear()
        asyncio.run(init_db())

    @classmethod
    def tearDownClass(cls) -> None:
        asyncio.run(engine.dispose())

    def setUp(self) -> None:
        auth_file = admin_auth_file_path(_TMP.name)
        if auth_file.exists():
            auth_file.unlink()
        keys_file = Path(_TMP.name) / "open_api_keys.json"
        if keys_file.exists():
            keys_file.unlink()
        os.environ["MF_WEB_AUTH_ENABLED"] = "true"
        os.environ["MF_AUTH_TOKEN"] = ""
        os.environ["MF_TRUSTED_ORIGINS"] = ""
        get_settings.cache_clear()
        invalidate_admin_auth_cache()
        reset_login_rate_limits()
        reset_open_api_rate_limits()

    def _client(self, ip: str = "127.0.0.1") -> httpx.AsyncClient:
        transport = httpx.ASGITransport(app=app, client=(ip, 52648), raise_app_exceptions=False)
        return httpx.AsyncClient(transport=transport, base_url="http://testserver")

    async def test_01_uninitialized_gate_public_assets_and_bypass_defenses(self) -> None:
        """首次未设密时：公开资源与图标可读，内部业务接口 401，版本接口脱敏 CD2 地址，静态后缀绕过拦截。"""
        self.assertEqual(VERSION, "2.6.50")
        async with self._client() as http:
            # 1. 首页、图标、就绪探针与认证状态均免登录可访问
            for pub_path in (
                "/",
                "/favicon.ico",
                "/favicon.svg",
                "/favicon.png",
                "/apple-touch-icon.png",
                "/site.webmanifest",
                "/api/system/ready",
            ):
                resp = await http.get(pub_path)
                self.assertEqual(resp.status_code, 200, f"{pub_path} 应免登录返回 200")

            # 2. 未登录时 /api/system/version 返回版本号，但隐藏 cd2_url / cd2_web_url
            r_ver = await http.get("/api/system/version")
            self.assertEqual(r_ver.status_code, 200)
            ver_body = r_ver.json()
            self.assertEqual(ver_body["version"], "2.6.50")
            self.assertEqual(ver_body["cd2_url"], "")
            self.assertEqual(ver_body["cd2_web_url"], "")

            # 3. 认证状态明确提示启用门禁且尚未初始化
            r_st = await http.get("/api/auth/status")
            self.assertEqual(r_st.status_code, 200)
            st = r_st.json()
            self.assertTrue(st["auth_enabled"])
            self.assertFalse(st["initialized"])
            self.assertFalse(st["authenticated"])
            self.assertIsNone(st["username"])

            # 4. 内部业务与系统敏感接口全部 401 Fail-Closed
            for protected in (
                "/api/tasks/",
                "/api/system/health",
                "/api/system/config/roots",
                "/api/system/settings/services",
                "/api/system/logs",
            ):
                r_p = await http.get(protected)
                self.assertEqual(r_p.status_code, 401, f"{protected} 未登录必须拦截为 401")
                self.assertTrue(r_p.json().get("auth_required"))
                self.assertFalse(r_p.json().get("initialized"))

            # 5. 动态 API 路由伪装静态后缀不得绕过鉴权
            r_bypass_js = await http.post("/api/moviepilot/transfer-repair/fake_item.js")
            self.assertEqual(r_bypass_js.status_code, 401)
            r_bypass_png = await http.get("/api/tasks/fake_task.png")
            self.assertEqual(r_bypass_png.status_code, 401)

            # 6. 未设密前直接调用 /api/auth/login 返回 409 提示先初始化
            r_login_early = await http.post(
                "/api/auth/login",
                json={"username": "admin", "password": "SomePassword123"},
            )
            self.assertEqual(r_login_early.status_code, 409)

    async def test_02_initial_setup_single_admin_and_hash_persistence(self) -> None:
        """首次设密校验：固定用户名 admin、密码强度、落盘无明文、默认 24h 会话与防重复初始化。"""
        async with self._client() as http:
            # 拒绝非 admin 用户名
            r_user = await http.post(
                "/api/auth/setup",
                json={"username": "other_user", "password": " InitPass#2026 "},
            )
            self.assertEqual(r_user.status_code, 400)

            # 拒绝少于 6 位或纯空白或确认不一致
            for bad_payload in (
                {"username": "admin", "password": "12345", "confirm_password": "12345"},
                {"username": "admin", "password": "        ", "confirm_password": "        "},
                {"username": "admin", "password": "ValidPassword1", "confirm_password": "ValidPassword2"},
            ):
                r_bad = await http.post("/api/auth/setup", json=bad_payload)
                self.assertEqual(r_bad.status_code, 400)

            # 正常初始化（不勾选记住我 -> 默认 24 小时 = 86400 秒）
            plain_pwd = "MyAdmin@2026!"
            r_ok = await http.post(
                "/api/auth/setup",
                json={
                    "username": "admin",
                    "password": plain_pwd,
                    "confirm_password": plain_pwd,
                    "remember_me": False,
                },
            )
            self.assertEqual(r_ok.status_code, 200, r_ok.text)
            set_cookie = r_ok.headers.get("set-cookie", "")
            self.assertIn(f"{MF_SESSION_COOKIE}=", set_cookie)
            self.assertIn("HttpOnly", set_cookie)
            self.assertIn("Max-Age=86400", set_cookie)

            # 检查磁盘文件不包含明文密码
            auth_file = admin_auth_file_path(_TMP.name)
            self.assertTrue(auth_file.is_file())
            raw_disk = auth_file.read_text(encoding="utf-8")
            self.assertNotIn(plain_pwd, raw_disk)
            disk_obj = json.loads(raw_disk)
            self.assertEqual(disk_obj["username"], "admin")
            self.assertTrue(disk_obj["initialized"])
            self.assertTrue(disk_obj["password_hash"])
            self.assertTrue(disk_obj["password_salt"])

            # 已初始化后再次调用 /api/auth/setup 必须 409 拒绝覆盖
            async with self._client(ip="10.0.0.8") as attacker:
                r_dup = await attacker.post(
                    "/api/auth/setup",
                    json={"username": "admin", "password": "AttackerPassword99"},
                )
                self.assertEqual(r_dup.status_code, 409)

            # 携带刚签发的 Cookie 可正常访问受保护接口，且 /api/system/version 恢复返回 CD2 地址
            r_tasks = await http.get("/api/tasks/")
            self.assertEqual(r_tasks.status_code, 200)
            r_ver = await http.get("/api/system/version")
            self.assertEqual(r_ver.json()["cd2_web_url"], "https://cd2.example.com")

    async def test_03_login_remember_me_30d_https_cookie_and_rate_limit(self) -> None:
        """测试登录：24h vs 30d 记住我、HTTPS Secure 属性、错误凭据 401 与连续失败 429 防爆破限流。"""
        async with self._client() as setup_http:
            await setup_http.post(
                "/api/auth/setup",
                json={"username": "admin", "password": "CorrectPassword#1"},
            )

        # 1. 勾选“记住我”且经 HTTPS 反代访问 -> Max-Age=2592000 (30 天) + Secure
        async with self._client(ip="192.168.1.20") as https_client:
            r_rem = await https_client.post(
                "/api/auth/login",
                headers={"X-Forwarded-Proto": "https"},
                json={"username": "admin", "password": "CorrectPassword#1", "remember_me": True},
            )
            self.assertEqual(r_rem.status_code, 200)
            cookie_hdr = r_rem.headers.get("set-cookie", "")
            self.assertIn("Max-Age=2592000", cookie_hdr)
            self.assertIn("Secure", cookie_hdr)
            self.assertTrue(r_rem.json()["remember_me"])

        # 2. 非 admin 用户名或错误密码统一返回 401，连续 8 次失败后第 9 次触发 429 锁定
        async with self._client(ip="192.168.1.99") as brute_client:
            r_wrong_user = await brute_client.post(
                "/api/auth/login",
                json={"username": "root", "password": "CorrectPassword#1"},
            )
            self.assertEqual(r_wrong_user.status_code, 401)
            for _ in range(7):
                r_fail = await brute_client.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": "WrongPassword"},
                )
                self.assertEqual(r_fail.status_code, 401)

            # 第 9 次（即使输入正确密码）仍在锁定期内，返回 429 + Retry-After
            r_locked = await brute_client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "CorrectPassword#1"},
            )
            self.assertEqual(r_locked.status_code, 429)
            self.assertIn("Retry-After", r_locked.headers)

        # 3. 其他正常 IP 不受暴力破解源 IP 影响
        async with self._client(ip="192.168.1.21") as normal_client:
            r_normal = await normal_client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "CorrectPassword#1"},
            )
            self.assertEqual(r_normal.status_code, 200)

    async def test_04_change_password_epoch_invalidation_logout_revocation_and_csrf(self) -> None:
        """修改密码后其他设备会话立即失效、本机自动续期、退出登录吊销令牌防重放、跨站 CSRF 拦截。"""
        async with self._client(ip="192.168.1.31") as dev_a, self._client(ip="192.168.1.32") as dev_b:
            await dev_a.post(
                "/api/auth/setup",
                json={"username": "admin", "password": "InitialPassword#1", "remember_me": True},
            )
            r_login_b = await dev_b.post(
                "/api/auth/login",
                json={"username": "admin", "password": "InitialPassword#1", "remember_me": False},
            )
            self.assertEqual(r_login_b.status_code, 200)
            self.assertEqual((await dev_b.get("/api/tasks/")).status_code, 200)

            # 1. 跨站 CSRF 写请求必须被 403 拦截（即使携带合法 Cookie）
            r_csrf = await dev_a.post(
                "/api/auth/change-password",
                headers={"Origin": "https://evil-attacker.example"},
                json={"current_password": "InitialPassword#1", "new_password": "HackedPassword#9"},
            )
            self.assertEqual(r_csrf.status_code, 403)
            r_csrf_sec = await dev_a.post(
                "/api/tasks/",
                headers={"Sec-Fetch-Site": "cross-site"},
                json={"name": "csrf", "source_path": "/src/tv"},
            )
            self.assertEqual(r_csrf_sec.status_code, 403)

            # 2. 修改密码参数校验：当前密码错误、新旧密码相同、确认密码不一致均返回 400
            self.assertEqual(
                (
                    await dev_a.post(
                        "/api/auth/change-password",
                        json={"current_password": "WrongOldPassword", "new_password": "UpdatedPassword#2"},
                    )
                ).status_code,
                400,
            )
            self.assertEqual(
                (
                    await dev_a.post(
                        "/api/auth/change-password",
                        json={"current_password": "InitialPassword#1", "new_password": "InitialPassword#1"},
                    )
                ).status_code,
                400,
            )
            self.assertEqual(
                (
                    await dev_a.post(
                        "/api/auth/change-password",
                        json={
                            "current_password": "InitialPassword#1",
                            "new_password": "UpdatedPassword#2",
                            "confirm_password": "MismatchPassword#2",
                        },
                    )
                ).status_code,
                400,
            )

            # 3. 设备 A 成功修改密码：设备 A 保留 30d remember_me 并无缝续期，设备 B 的旧会话立即 401 失效
            r_chg = await dev_a.post(
                "/api/auth/change-password",
                json={
                    "current_password": "InitialPassword#1",
                    "new_password": "UpdatedPassword#2",
                    "confirm_password": "UpdatedPassword#2",
                },
            )
            self.assertEqual(r_chg.status_code, 200, r_chg.text)
            self.assertTrue(r_chg.json()["remember_me"])
            self.assertIn("Max-Age=2592000", r_chg.headers.get("set-cookie", ""))
            self.assertEqual((await dev_a.get("/api/tasks/")).status_code, 200)

            r_b_after = await dev_b.get("/api/tasks/")
            self.assertEqual(r_b_after.status_code, 401)
            self.assertTrue(r_b_after.json()["initialized"])

            # 4. 旧密码无法再登录，新密码可正常登录
            self.assertEqual(
                (
                    await dev_b.post(
                        "/api/auth/login",
                        json={"username": "admin", "password": "InitialPassword#1"},
                    )
                ).status_code,
                401,
            )
            self.assertEqual(
                (
                    await dev_b.post(
                        "/api/auth/login",
                        json={"username": "admin", "password": "UpdatedPassword#2"},
                    )
                ).status_code,
                200,
            )

            # 5. 主动退出登录吊销 jti：即使客户端强行重放退出前备份的 Cookie 字符串也必须 401
            captured_cookie = dev_b.cookies.get(MF_SESSION_COOKIE)
            self.assertTrue(captured_cookie)
            r_logout = await dev_b.post("/api/auth/logout", json={})
            self.assertEqual(r_logout.status_code, 200)

            async with self._client(ip="192.168.1.33") as replay_client:
                replay_client.cookies.set(MF_SESSION_COOKIE, str(captured_cookie))
                r_replay = await replay_client.get("/api/tasks/")
                self.assertEqual(r_replay.status_code, 401)

    async def test_05_open_api_isolation_bearer_compat_cli_hot_reset_and_corrupt_guard(self) -> None:
        """验证 /api/open/v1 双向隔离、MF_AUTH_TOKEN 兼容、mf 面板 CLI 免重启热改密与损坏文件 Fail-Closed。"""
        async with self._client() as web_client, self._client(ip="10.0.0.50") as ext_client:
            await web_client.post(
                "/api/auth/setup",
                json={"username": "admin", "password": "WebAdminPassword#1"},
            )
            r_create_key = await web_client.post(
                "/api/system/settings/open-keys",
                json={"name": "cd2spect-probe", "scopes": ["read:all"]},
            )
            self.assertEqual(r_create_key.status_code, 201, r_create_key.text)
            open_secret = r_create_key.json()["secret"]

            # 开放 API Key 可访问 /api/open/v1，但绝不可访问内部管理接口
            r_open_ok = await ext_client.get(
                "/api/open/v1/system/overview",
                headers={"Authorization": f"Bearer {open_secret}"},
            )
            self.assertEqual(r_open_ok.status_code, 200)
            self.assertEqual(r_open_ok.json()["data"]["version"], "2.6.50")

            r_open_to_internal = await ext_client.get(
                "/api/tasks/",
                headers={"Authorization": f"Bearer {open_secret}"},
            )
            self.assertEqual(r_open_to_internal.status_code, 401)

            # 管理员 Web Cookie 不可越界充当 /api/open/v1 凭证
            r_cookie_to_open = await web_client.get("/api/open/v1/system/overview")
            self.assertEqual(r_cookie_to_open.status_code, 401)

            # 2. 服务器 CLI 热重置密码（模拟 mf.sh 选项 10）：无需重启进程，旧 Web 会话立即失效，新密码即刻可登
            with patch("sys.stdin", io.StringIO("CliResetPassword#2026\n")):
                rc = _cli_main(["--data-dir", _TMP.name, "set-password", "--stdin"])
            self.assertEqual(rc, 0)

            self.assertEqual((await web_client.get("/api/tasks/")).status_code, 401)
            r_cli_login = await web_client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "CliResetPassword#2026"},
            )
            self.assertEqual(r_cli_login.status_code, 200)
            self.assertEqual((await web_client.get("/api/tasks/")).status_code, 200)

            # 3. 损坏凭证文件 Fail-Closed：禁止未授权 /setup 覆盖抢占，直到 CLI 修复
            auth_path = admin_auth_file_path(_TMP.name)
            auth_path.write_text("{broken-json", encoding="utf-8")
            self.assertEqual((await web_client.get("/api/tasks/")).status_code, 401)
            st_corrupt = (await ext_client.get("/api/auth/status")).json()
            self.assertTrue(st_corrupt["corrupted"])
            self.assertTrue(st_corrupt["initialized"])
            r_takeover = await ext_client.post(
                "/api/auth/setup",
                json={"username": "admin", "password": "TakeoverAttempt#1"},
            )
            self.assertEqual(r_takeover.status_code, 500)

            # CLI reset-to-setup 一键恢复为首次设密态
            rc_reset = _cli_main(["--data-dir", _TMP.name, "reset-to-setup"])
            self.assertEqual(rc_reset, 0)
            st_recovered = (await ext_client.get("/api/auth/status")).json()
            self.assertFalse(st_recovered["corrupted"])
            self.assertFalse(st_recovered["initialized"])

        # 4. 兼容配置了 MF_AUTH_TOKEN 的自动化脚本 Bearer 鉴权
        os.environ["MF_AUTH_TOKEN"] = "script-bearer-token-2648"
        get_settings.cache_clear()
        async with self._client(ip="127.0.0.1") as script_client:
            r_bearer = await script_client.get(
                "/api/tasks/",
                headers={"Authorization": "Bearer script-bearer-token-2648"},
            )
            self.assertEqual(r_bearer.status_code, 200)

    async def test_06_reverse_proxy_nonstandard_port_csrf_and_cors_hardening(self) -> None:
        """覆盖 HTTPS/HTTP 反向代理非标准端口、Host 改写、Forwarded 头、MF_TRUSTED_ORIGINS 与跨站防御边界。"""
        # 1. HTTPS 非标准端口反代 + Host 被改写为内网地址（无 X-Forwarded-Host），浏览器发送 Sec-Fetch-Site: same-origin
        async with self._client(ip="10.0.0.60") as https_proxy_setup:
            r_setup = await https_proxy_setup.post(
                "/api/auth/setup",
                headers={
                    "Host": "127.0.0.1:5216",
                    "Origin": "https://mf.77582020.xyz:8920",
                    "Referer": "https://mf.77582020.xyz:8920/",
                    "Sec-Fetch-Site": "same-origin",
                    "X-Forwarded-Proto": "https",
                },
                json={
                    "username": "admin",
                    "password": "ProxyAdmin#2026",
                    "confirm_password": "ProxyAdmin#2026",
                    "remember_me": False,
                },
            )
            self.assertEqual(r_setup.status_code, 200, r_setup.text)
            set_cookie_hdr = r_setup.headers.get("set-cookie", "")
            self.assertIn("Secure", set_cookie_hdr)
            session_cookie_val = r_setup.cookies.get(MF_SESSION_COOKIE)
            self.assertTrue(session_cookie_val)

            # 登录后继续经反代执行写操作（SSL 卸载后回源 HTTP，且 Host 丢弃 :8920 端口）
            r_create_key = await https_proxy_setup.post(
                "/api/system/settings/open-keys",
                headers={
                    "Host": "mf.77582020.xyz",
                    "Origin": "https://mf.77582020.xyz:8920",
                    "Sec-Fetch-Site": "same-origin",
                    "Cookie": f"{MF_SESSION_COOKIE}={session_cookie_val}",
                },
                json={"name": "proxy-test-key", "scopes": ["read:all"]},
            )
            self.assertEqual(r_create_key.status_code, 201, r_create_key.text)

        # 2. 明文 HTTP 非标准端口反代（无 Sec-Fetch-Site）：Nginx 丢端口 Host: $host 或端口映射 Host: domain:5216
        async with self._client(ip="10.0.0.61") as http_proxy_client:
            r_http_strip_port = await http_proxy_client.post(
                "/api/auth/login",
                headers={
                    "Host": "mf.77582020.xyz",
                    "Origin": "http://mf.77582020.xyz:8920",
                },
                json={"username": "admin", "password": "ProxyAdmin#2026"},
            )
            self.assertEqual(r_http_strip_port.status_code, 200, r_http_strip_port.text)

            r_http_mapped_port = await http_proxy_client.post(
                "/api/auth/logout",
                headers={
                    "Host": "mf.77582020.xyz:5216",
                    "Origin": "http://mf.77582020.xyz:8920",
                },
                json={},
            )
            self.assertEqual(r_http_mapped_port.status_code, 200, r_http_mapped_port.text)

        # 3. RFC 7239 Forwarded 头（含 proto=https 与引号包裹的 host:port）与 X-Original-Host / IPv6
        async with self._client(ip="10.0.0.62") as fwd_client:
            r_fwd = await fwd_client.post(
                "/api/auth/login",
                headers={
                    "Host": "127.0.0.1:5216",
                    "Forwarded": 'for=192.0.2.60;proto=https;host="mf.77582020.xyz:8920"',
                    "Origin": "https://mf.77582020.xyz:8920",
                },
                json={"username": "admin", "password": "ProxyAdmin#2026"},
            )
            self.assertEqual(r_fwd.status_code, 200, r_fwd.text)
            self.assertIn("Secure", r_fwd.headers.get("set-cookie", ""))

            r_orig_host = await fwd_client.post(
                "/api/auth/logout",
                headers={
                    "Host": "127.0.0.1:5216",
                    "X-Original-Host": "proxy-alt.example.com",
                    "Origin": "http://proxy-alt.example.com:8920",
                },
                json={},
            )
            self.assertEqual(r_orig_host.status_code, 200, r_orig_host.text)

            r_ipv6 = await fwd_client.post(
                "/api/auth/login",
                headers={
                    "Host": "[::1]:5216",
                    "Origin": "http://[::1]:8920",
                },
                json={"username": "admin", "password": "ProxyAdmin#2026"},
            )
            self.assertEqual(r_ipv6.status_code, 200, r_ipv6.text)

        # 4. 极端明文 HTTP（无 Sec-Fetch-Site，Host 被改写为 127.0.0.1 且无任何代理头）：默认拦截，配置 MF_TRUSTED_ORIGINS 后放行
        async with self._client(ip="10.0.0.63") as strict_client:
            r_blocked = await strict_client.post(
                "/api/auth/login",
                headers={
                    "Host": "127.0.0.1:5216",
                    "Origin": "http://mf.77582020.xyz:8920",
                },
                json={"username": "admin", "password": "ProxyAdmin#2026"},
            )
            self.assertEqual(r_blocked.status_code, 403)

            os.environ["MF_TRUSTED_ORIGINS"] = "http://mf.77582020.xyz:8920"
            get_settings.cache_clear()
            r_allowed = await strict_client.post(
                "/api/auth/login",
                headers={
                    "Host": "127.0.0.1:5216",
                    "Origin": "http://mf.77582020.xyz:8920",
                },
                json={"username": "admin", "password": "ProxyAdmin#2026"},
            )
            self.assertEqual(r_allowed.status_code, 200, r_allowed.text)

            # 精确 Origin 白名单不放行同域其他端口
            r_wrong_port = await strict_client.post(
                "/api/auth/logout",
                headers={
                    "Host": "127.0.0.1:5216",
                    "Origin": "http://mf.77582020.xyz:9999",
                },
                json={},
            )
            self.assertEqual(r_wrong_port.status_code, 403)

        os.environ["MF_TRUSTED_ORIGINS"] = ""
        get_settings.cache_clear()

        # 5. 跨站攻击与伪装全拦截（same-site / cross-site / null origin / 子域伪装 / 后缀拼接 / userinfo / 无通配 CORS）
        async with self._client(ip="10.0.0.64") as attack_client:
            for hdrs in (
                {"Host": "mf.77582020.xyz", "Origin": "https://mf.77582020.xyz:8920", "Sec-Fetch-Site": "cross-site"},
                {"Host": "mf.77582020.xyz", "Origin": "https://other.77582020.xyz", "Sec-Fetch-Site": "same-site"},
                {"Host": "mf.77582020.xyz", "Origin": "null", "Sec-Fetch-Site": "same-origin"},
                {"Host": "mf.77582020.xyz", "Origin": "https://evil.77582020.xyz"},
                {"Host": "mf.77582020.xyz", "Origin": "https://mf.77582020.xyz.evil.com"},
                {"Host": "mf.77582020.xyz", "Origin": "http://mf.77582020.xyz@evil.com"},
            ):
                r_atk = await attack_client.post(
                    "/api/auth/login",
                    headers=hdrs,
                    json={"username": "admin", "password": "ProxyAdmin#2026"},
                )
                self.assertEqual(r_atk.status_code, 403, f"恶意来源必须 403 拦截: {hdrs}")

            # 确认默认不向任意外部 Origin 返回通配 Access-Control-Allow-Origin
            r_cors = await attack_client.get(
                "/api/auth/status",
                headers={"Origin": "https://evil-attacker.example"},
            )
            self.assertNotIn("access-control-allow-origin", {k.lower() for k in r_cors.headers.keys()})


if __name__ == "__main__":
    unittest.main(verbosity=2)
