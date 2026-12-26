"""专项验收测试：CD2 外网/浏览器直达地址 (cd2_web_url)、外网自动推断、热保存同步与系统品牌图标对外抓取。"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

_TMP_DIR = tempfile.mkdtemp(prefix="mf-test-cd2-icon-")
os.environ["MEDIAFLOW_ISOLATED_TEST"] = "1"
os.environ["MF_DATA_DIR"] = _TMP_DIR
os.environ["MF_SOURCE_ROOT"] = "/qa/src"
os.environ["MF_ARCHIVE_ROOT"] = "/qa/dst"
os.environ["MF_LIBRARY_ROOT"] = "/qa/lib"
os.environ["MF_CD2_URL"] = "http://192.168.0.10:19798"
os.environ["MF_CD2_WEB_URL"] = ""
os.environ["MF_CD2_TOKEN"] = "cd2_secret_token_for_cd2_web_test"
os.environ["MF_MP_URL"] = "http://192.168.0.10:3000"
os.environ["MF_MP_TOKEN"] = "mp_secret_token_for_cd2_web_test"
os.environ["MF_AUTH_TOKEN"] = ""

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import httpx
from sqlalchemy import delete

from app.api import system as system_api
from app.config import get_settings
from app.database import async_session, engine, init_db
from app.main import app
from app.models.task import Task


class TestCd2WebUrlAndBrandIcon(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await init_db()
        system_api.invalidate_health_caches(None)
        for fname in ("service_overrides.json", "open_api_keys.json", "douban_gateway.json"):
            fp = Path(_TMP_DIR) / fname
            if fp.exists():
                fp.unlink()
        os.environ["MF_CD2_URL"] = "http://192.168.0.10:19798"
        os.environ["MF_CD2_WEB_URL"] = ""
        os.environ["MF_CD2_TOKEN"] = "cd2_secret_token_for_cd2_web_test"
        os.environ["MF_AUTH_TOKEN"] = ""
        get_settings.cache_clear()
        async with async_session() as db:
            await db.execute(delete(Task))
            await db.commit()

    @classmethod
    def tearDownClass(cls) -> None:
        asyncio.run(engine.dispose())

    def _client(self) -> httpx.AsyncClient:
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 52500), raise_app_exceptions=False)
        return httpx.AsyncClient(transport=transport, base_url="http://testserver")

    async def test_01_backend_cd2_web_url_hot_config_rollback_and_guards(self) -> None:
        """验证 cd2_web_url 环境变量、热保存、运行中任务放行、免重填令牌、URL 校验与一键回滚。"""
        async with self._client() as http:
            # 1. 初始 /version 与 /config/roots 返回 cd2_url 与空的 cd2_web_url，且零凭据泄露
            r_ver = await http.get("/api/system/version")
            self.assertEqual(r_ver.status_code, 200)
            self.assertEqual(r_ver.json()["version"], "2.6.46")
            self.assertEqual(r_ver.json()["cd2_url"], "http://192.168.0.10:19798")
            self.assertEqual(r_ver.json()["cd2_web_url"], "")
            self.assertNotIn("cd2_secret_token", r_ver.text)

            r_roots = await http.get("/api/system/config/roots")
            self.assertEqual(r_roots.status_code, 200)
            self.assertEqual(r_roots.json()["cd2_url"], "http://192.168.0.10:19798")
            self.assertEqual(r_roots.json()["cd2_web_url"], "")
            self.assertNotIn("cd2_secret_token", r_roots.text)

            # 2. 即使存在运行中初检任务，仅修改 cd2_web_url 也不应被 409 TASKS_RUNNING 拦截，且无需重填 cd2_token
            async with async_session() as db:
                db.add(Task(id="t_running_cd2_web", name="运行中任务", source_path="/qa/src/tv", status="running"))
                await db.commit()

            r_set_web = await http.patch(
                "/api/system/settings/services/cd2",
                json={
                    "fields": {"cd2_web_url": "https://cd2.example.com/"},
                    "actions": {"cd2_url": "keep", "cd2_web_url": "replace", "cd2_token": "keep"},
                    "expected_version": 0,
                },
            )
            self.assertEqual(r_set_web.status_code, 200, r_set_web.text)
            body = r_set_web.json()
            self.assertEqual(body["service_state"]["config"]["cd2_web_url"], "https://cd2.example.com")
            self.assertEqual(body["service_state"]["config"]["cd2_url"], "http://192.168.0.10:19798")
            self.assertFalse(body["url_changed"])

            # /version、/config/roots 与模拟进程重启后均应持久化生效
            self.assertEqual((await http.get("/api/system/version")).json()["cd2_web_url"], "https://cd2.example.com")
            self.assertEqual((await http.get("/api/system/config/roots")).json()["cd2_web_url"], "https://cd2.example.com")
            get_settings.cache_clear()
            self.assertEqual(get_settings().cd2_web_url, "https://cd2.example.com")

            # 3. 安全校验：拒绝非 HTTP(S) 协议和内嵌凭据
            r_xss = await http.patch(
                "/api/system/settings/services/cd2",
                json={"fields": {"cd2_web_url": "javascript:alert(1)"}, "actions": {"cd2_web_url": "replace"}},
            )
            self.assertEqual(r_xss.status_code, 400)
            r_cred = await http.patch(
                "/api/system/settings/services/cd2",
                json={"fields": {"cd2_web_url": "https://user:pass@cd2.example.com"}, "actions": {"cd2_web_url": "replace"}},
            )
            self.assertEqual(r_cred.status_code, 400)

            # 4. 草稿测试只校验 cd2_web_url 格式并给出说明，不会向外网地址发起后端请求（防无回环 NAT 误报）
            with patch(
                "app.services.service_config_service.probe_cd2_with_roots",
                new=AsyncMock(return_value={"ok": True, "connection_ok": True, "status": "online", "latency_ms": 12, "message": "ok", "roots": []}),
            ):
                r_test = await http.post(
                    "/api/system/settings/services/cd2/test",
                    json={"fields": {"cd2_web_url": "https://cd2.sub.example.com:8443/cd2/"}, "actions": {"cd2_web_url": "replace"}},
                )
                self.assertEqual(r_test.status_code, 200)
                self.assertEqual(r_test.json()["cd2_web_url"], "https://cd2.sub.example.com:8443/cd2")
                self.assertIn("试开网页端", r_test.json()["cd2_web_url_note"])

            # 5. 支持 clear 与 rollback
            ver1 = body["version"]
            r_clr = await http.patch(
                "/api/system/settings/services/cd2",
                json={"actions": {"cd2_web_url": "clear"}, "expected_version": ver1},
            )
            self.assertEqual(r_clr.status_code, 200)
            self.assertEqual(r_clr.json()["service_state"]["config"]["cd2_web_url"], "")

            ver2 = r_clr.json()["version"]
            r_rb = await http.patch(
                "/api/system/settings/services/cd2",
                json={"action": "rollback", "expected_version": ver2},
            )
            self.assertEqual(r_rb.status_code, 200)
            self.assertEqual(r_rb.json()["service_state"]["config"]["cd2_web_url"], "https://cd2.example.com")

            # 6. 支持 inherit 恢复环境变量 MF_CD2_WEB_URL
            os.environ["MF_CD2_WEB_URL"] = "https://env-cd2.example.org:9798/"
            get_settings.cache_clear()
            ver3 = r_rb.json()["version"]
            r_inh = await http.patch(
                "/api/system/settings/services/cd2",
                json={"actions": {"cd2_web_url": "inherit"}, "expected_version": ver3},
            )
            self.assertEqual(r_inh.status_code, 200)
            self.assertEqual(r_inh.json()["service_state"]["config"]["cd2_web_url"], "https://env-cd2.example.org:9798")

    def test_02_frontend_all_cd2_links_wan_explicit_fallback_and_hotsync(self) -> None:
        """在 Node 中实跑 frontend/index.html 真实代码，覆盖外网显式配置、自动推断、多机内网保留与热保存即时刷新。"""
        html = (PROJECT_ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
        start = html.index("let configRoots =")
        end = html.index("// ── 3. 顶部健康状态指示器")
        js_slice = html[start:end]

        s14_start = html.index("// ── 14. 独立「外层收尾」")
        s14_end = html.index("// ── v2.6.25 超范围尾集迁入 Season 0")
        syscfg_slice = html[s14_start:s14_end]

        node_script = f"""
        const assert = require('node:assert/strict');
        const escapeHtml = (s) => String(s ?? '').replace(/[&<>"']/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]));
        const escapeJsAttr = (s) => String(s ?? '').replace(/\\\\/g, '\\\\\\\\').replace(/'/g, "\\\\'");
        const els = new Map();
        const mkEl = (id) => {{
          const cls = new Set(['hidden']);
          return {{
            id, innerHTML: '', textContent: '', value: '', href: '',
            classList: {{
              add(...cs) {{ cs.forEach(c => cls.add(c)); }},
              remove(...cs) {{ cs.forEach(c => cls.delete(c)); }},
              contains(c) {{ return cls.has(c); }},
            }},
            setAttribute() {{}}, removeAttribute() {{}}, getAttribute() {{ return null; }},
            hasAttribute() {{ return false; }},
          }};
        }};
        global.document = {{
          visibilityState: 'visible',
          getElementById: (id) => {{ if (!els.has(id)) els.set(id, mkEl(id)); return els.get(id); }},
          querySelectorAll: () => [],
          addEventListener: () => {{}},
        }};
        global.sessionStorage = {{ getItem: () => null, setItem: () => {{}}, removeItem: () => {{}} }};
        global.localStorage = {{ getItem: () => null, setItem: () => {{}}, removeItem: () => {{}} }};
        global.window = {{
          location: {{ protocol: 'https:', hostname: 'mf.example.com', port: '' }},
          addEventListener: () => {{}},
        }};
        global.currentTaskId = 't1';
        let rerenderCount = 0;
        global.renderEpisodesList = () => {{ rerenderCount += 1; }};
        global.checkHealth = async () => {{}};
        global.api = async (url, opts = {{}}) => {{
          if (url === '/api/system/settings/services/cd2' && opts.method === 'PATCH') {{
            const body = JSON.parse(opts.body);
            return {{
              ok: true, service: 'cd2', version: 2, url_changed: false,
              service_state: {{
                has_previous: true,
                config: {{
                  cd2_url: 'http://192.168.0.10:19798',
                  cd2_web_url: body.action === 'rollback' ? '' : (body.fields?.cd2_web_url || ''),
                  has_cd2_token: true, roots: [],
                }},
              }},
            }};
          }}
          if (url.startsWith('/api/system/health')) return {{ ok: true, services: {{ cd2: 'online' }} }};
          if (url === '/api/system/settings/services') {{
            return {{
              ok: true, running_tasks: {{ active: false }},
              services: {{
                cd2: {{ id: 'cd2', name: 'CD2', display_name: 'CloudDrive2', config: {{ cd2_url: configRoots.cd2_url, cd2_web_url: configRoots.cd2_web_url, has_cd2_token: true, roots: [] }}, saved_version: 1, has_previous: true, health: {{ status: 'online' }} }},
              }},
            }};
          }}
          return {{ ok: true }};
        }};

        {js_slice}
        {syscfg_slice}

        const sampleItem = {{
          pathA: '/115/Library_incs/nas/电视剧/测试剧 (2025) [tmdbid=1]/Season 1',
          pathB: '/115/Library_incs/nas.finish/电视剧/测试剧 (2025) [tmdbid=1]/Season 1',
          raw: {{ status: 'archive_ready', show_path: '/115/Library_incs/nas/电视剧/测试剧 (2025) [tmdbid=1]' }},
        }};

        // 1. 外网 HTTPS 访问 + 未配 cd2_web_url + 后端为内网 192.168.0.10:19798 -> 自动按外网域名推断，并显示提示条
        configRoots.cd2_url = 'http://192.168.0.10:19798';
        configRoots.cd2_web_url = '';
        refreshCd2WebUrlNotice();
        assert.equal(document.getElementById('cd2WanFallbackNotice').classList.contains('hidden'), false);
        const wanBar = renderSeasonCardPathsBar(sampleItem, {{}});
        assert(wanBar.includes('https://mf.example.com:19798/?page=files&amp;path='), '卡片源端/归档分类链接必须不再指向 192.168.0.10');
        assert(!wanBar.includes('192.168.0.10'), '外网访问不得再输出局域网 IP 链接');
        const wanBtn = renderCd2DirJumpBtn(sampleItem.pathA, '直达源目录');
        assert(wanBtn.includes('https://mf.example.com:19798/?page=files&amp;path='), '直达源目录按钮必须替换局域网 IP');

        // 2. Tailscale CGNAT (100.88.1.5) & 公网 IPv6 自动推断
        const tsUrl = buildCd2WebUrl(sampleItem.pathA, {{ location: {{ protocol: 'http:', hostname: '100.88.1.5', port: '5216' }} }});
        assert(tsUrl.startsWith('http://100.88.1.5:19798/?page=files&path='));
        const v6Url = buildCd2WebUrl(sampleItem.pathA, {{ location: {{ protocol: 'https:', hostname: '240e:1234::1', port: '5216' }} }});
        assert(v6Url.startsWith('https://[240e:1234::1]:19798/?page=files&path='));

        // 3. Docker 内部地址 (clouddrive2 / 127.0.0.1 / 172.17.0.1) 在局域网其他电脑访问时自动替换为宿主机 IP
        for (const dockerUrl of ['http://clouddrive2:19798', 'http://127.0.0.1:19798', 'http://172.17.0.1:19798']) {{
          const u = buildCd2WebUrl(sampleItem.pathA, {{
            roots: {{ cd2_url: dockerUrl, cd2_web_url: '' }},
            location: {{ protocol: 'http:', hostname: '192.168.0.50', port: '5216' }},
          }});
          assert(u.startsWith('http://192.168.0.50:19798/?page=files&path='), `Docker URL ${{dockerUrl}} should infer LAN host`);
        }}

        // 4. 局域网多机直访 (192.168.0.10 访问 192.168.0.20) 保留真实内网地址，且不弹出外网提示条
        window.location = {{ protocol: 'http:', hostname: '192.168.0.10', port: '5216' }};
        configRoots.cd2_url = 'http://192.168.0.20:19798';
        configRoots.cd2_web_url = '';
        refreshCd2WebUrlNotice();
        assert.equal(document.getElementById('cd2WanFallbackNotice').classList.contains('hidden'), true);
        assert(buildCd2WebUrl(sampleItem.pathA).startsWith('http://192.168.0.20:19798/?page=files&path='));

        // 5. 显式配置 cd2_web_url（含子路径反代）始终精确生效，且隐藏外网推断提示条
        window.location = {{ protocol: 'https:', hostname: 'mf.example.com', port: '' }};
        configRoots.cd2_url = 'http://192.168.0.10:19798';
        configRoots.cd2_web_url = 'https://cd2.custom.example.com/cd2/';
        refreshCd2WebUrlNotice();
        assert.equal(document.getElementById('cd2WanFallbackNotice').classList.contains('hidden'), true);
        const explicitBar = renderSeasonCardPathsBar(sampleItem, {{}});
        assert(explicitBar.includes('https://cd2.custom.example.com/cd2/?page=files&amp;path='));
        assert(explicitBar.includes('归档目标 · 打开分类'));

        // 6. 系统配置热保存 cd2_web_url 后，立即同步 configRoots 并触发卡片重绘
        (async () => {{
          configRoots.cd2_web_url = '';
          _sysCfgState.servicesData = await api('/api/system/settings/services');
          onSysCfgServiceFieldChange('cd2', 'cd2_web_url', 'https://cd2-saved.example.com', 'replace');
          const beforeRerender = rerenderCount;
          await saveSysCfgService('cd2');
          assert.equal(configRoots.cd2_web_url, 'https://cd2-saved.example.com');
          assert(rerenderCount > beforeRerender, '保存 CD2 网页直达地址后必须立即刷新已渲染卡片');
          console.log('NODE_CD2_WEB_OK');
        }})().catch(err => {{ console.error(err); process.exit(1); }});
        """
        proc = subprocess.run(["node", "-"], input=node_script, capture_output=True, text=True, encoding="utf-8", check=False)
        self.assertEqual(proc.returncode, 0, f"Node stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}")
        self.assertIn("NODE_CD2_WEB_OK", proc.stdout)

    async def test_03_brand_icons_and_manifest_publicly_fetchable_with_auth_enabled(self) -> None:
        """验证全部标准图标/清单路由在开启 MF_AUTH_TOKEN 鉴权下仍可被第三方工具直接 200 抓取，且文件格式合法。"""
        os.environ["MF_AUTH_TOKEN"] = "strict_admin_token_2645"
        get_settings.cache_clear()

        async with self._client() as http:
            # 普通业务接口此时必须 401，确认鉴权处于开启状态
            self.assertEqual((await http.get("/api/tasks/")).status_code, 401)

            # 1. 首页 HTML 声明全部标准图标元信息且移除旧 emoji 图标
            r_home = await http.get("/")
            self.assertEqual(r_home.status_code, 200)
            html = r_home.text
            self.assertNotIn("🎬</text>", html)
            for marker in (
                'href="/favicon.ico"',
                'href="/static/assets/icon.svg',
                'href="/static/assets/favicon-32x32.png',
                'href="/static/assets/icon-192.png',
                'href="/apple-touch-icon.png"',
                'href="/site.webmanifest"',
                'property="og:image" content="/static/assets/icon-512.png"',
            ):
                self.assertIn(marker, html, f"首页缺少图标声明: {marker}")

            # 2. /favicon.ico 魔数校验 (ICO header 00 00 01 00)
            r_ico = await http.get("/favicon.ico")
            self.assertEqual(r_ico.status_code, 200)
            self.assertIn("icon", r_ico.headers.get("content-type", "").lower())
            self.assertEqual(r_ico.content[:4], b"\x00\x00\x01\x00")
            ico_count = struct.unpack("<H", r_ico.content[4:6])[0]
            self.assertGreaterEqual(ico_count, 3, "favicon.ico 应包含多尺寸图标帧")

            # 3. /favicon.svg 与 /static/assets/icon.svg
            for svg_path in ("/favicon.svg", "/static/assets/icon.svg"):
                r_svg = await http.get(svg_path)
                self.assertEqual(r_svg.status_code, 200, svg_path)
                self.assertIn("svg", r_svg.headers.get("content-type", "").lower())
                self.assertIn("<svg", r_svg.text)
                self.assertIn("MediaFlow", r_svg.text)

            # 4. PNG 图标端点校验（魔数 + 尺寸）
            png_magic = b"\x89PNG\r\n\x1a\n"
            png_checks = [
                ("/favicon.png", 192),
                ("/icon.png", 192),
                ("/logo.png", 192),
                ("/apple-touch-icon.png", 180),
                ("/apple-touch-icon-precomposed.png", 180),
                ("/static/assets/favicon-32x32.png", 32),
                ("/static/assets/icon-192.png", 192),
                ("/static/assets/icon-512.png", 512),
            ]
            for path, expected_px in png_checks:
                r_png = await http.get(path)
                self.assertEqual(r_png.status_code, 200, path)
                self.assertEqual(r_png.content[:8], png_magic, f"{path} 不是合法 PNG")
                w, h = struct.unpack(">II", r_png.content[16:24])
                self.assertEqual((w, h), (expected_px, expected_px), f"{path} 尺寸应为 {expected_px}x{expected_px}")

            # 5. Web App Manifest (/site.webmanifest & /manifest.json) 且其引用的每个图标均可访问
            for m_path in ("/site.webmanifest", "/manifest.json"):
                r_man = await http.get(m_path)
                self.assertEqual(r_man.status_code, 200, m_path)
                data = r_man.json()
                self.assertEqual(data["short_name"], "MediaFlow")
                self.assertGreaterEqual(len(data["icons"]), 3)
                for ic in data["icons"]:
                    r_ic = await http.get(ic["src"])
                    self.assertEqual(r_ic.status_code, 200, f"manifest 引用图标不可访问: {ic['src']}")


if __name__ == "__main__":
    unittest.main()
