"""v2.6.30 PT 站点自动签到 (AutoSignIn) 连续 3 日健康分析与 /api/system/health 集成测试."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api.system import router as system_router
from app.services.pt_signin_service import evaluate_autosignin_pt_health

_test_app = FastAPI()
_test_app.include_router(system_router, prefix="/api/system")


def _make_dot_td(state: str, detail: str) -> dict:
    return {
        "component": "td",
        "props": {"class": "autosignin-dot-cell"},
        "content": [
            {
                "component": "span",
                "props": {
                    "class": f"autosignin-dot autosignin-dot--{state}",
                    "title": detail,
                },
                "content": [{"component": "VIcon", "props": {"size": "x-small"}, "text": "mdi-circle"}],
            }
        ],
    }


def _make_row(site_name: str, today_color: str, today_text: str, day_cells: list[tuple[str, str]]) -> dict:
    return {
        "component": "tr",
        "props": {},
        "content": [
            {
                "component": "td",
                "props": {},
                "content": [
                    {"component": "div", "props": {"class": "autosignin-site-name", "title": site_name}, "text": site_name},
                    {"component": "div", "props": {"class": "autosignin-site-meta"}, "text": "14 条记录"},
                ],
            },
            {
                "component": "td",
                "props": {"class": "autosignin-status-cell"},
                "content": [
                    {"component": "VChip", "props": {"color": today_color, "size": "x-small"}, "text": today_text}
                ],
            },
            *[_make_dot_td(st, det) for st, det in day_cells],
        ],
    }


def _make_section(title: str, dates: list[str], rows: list[dict]) -> dict:
    return {
        "component": "div",
        "props": {"class": "autosignin-section"},
        "content": [
            {
                "component": "div",
                "props": {"class": "autosignin-section-head"},
                "content": [
                    {"component": "span", "props": {"class": "autosignin-section-title"}, "text": title},
                ],
            },
            {
                "component": "div",
                "props": {"class": "autosignin-table-wrap"},
                "content": [
                    {
                        "component": "VTable",
                        "props": {"class": "autosignin-table"},
                        "content": [
                            {
                                "component": "thead",
                                "content": [
                                    {
                                        "component": "tr",
                                        "content": [
                                            {"component": "th", "text": "站点"},
                                            {"component": "th", "text": "今日"},
                                            *[{"component": "th", "text": d} for d in dates],
                                        ],
                                    }
                                ],
                            },
                            {"component": "tbody", "content": rows},
                        ],
                    }
                ],
            },
        ],
    }


class PtSigninHealthTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from datetime import datetime
        self.clock = patch("app.services.pt_signin_service._site_now", return_value=datetime(2026, 12, 9, 16))
        self.now_mock = self.clock.start()
        self.addCleanup(self.clock.stop)

    def _sample_sites(self) -> list[dict]:
        return [
            {"id": 14, "name": "馒头", "domain": "m-team.cc", "url": "https://api.m-team.cc", "is_active": True, "public": False, "pri": 9},
            {"id": 1, "name": "观众", "domain": "audiences.me", "url": "https://audiences.me", "is_active": True, "public": False, "pri": 8},
            {"id": 15, "name": "天空", "domain": "hdsky.me", "url": "https://hdsky.me", "is_active": True, "public": False, "pri": 5},
            {"id": 12, "name": "麒麟", "domain": "hdkyl.in", "url": "https://www.hdkyl.in", "is_active": True, "public": False, "pri": 4},
            {"id": 19, "name": "新站未满3天", "domain": "newpt.org", "url": "https://newpt.org", "is_active": True, "public": False, "pri": 6},
            {"id": 17, "name": "Nyaa", "domain": "nyaa.si", "url": "https://nyaa.si", "is_active": True, "public": True, "pri": 1},
            {"id": 18, "name": "动漫花园", "domain": "dmhy.org", "url": "https://dmhy.org", "is_active": True, "public": True, "pri": 1},
        ]

    def test_evaluate_pt_filtering_and_three_day_consecutive_rule(self):
        dates = ["12/9", "12/8", "12/7", "12/6"]
        sign_rows = [
            _make_row("馒头", "error", "Token登录态已失效", [("error", "12月9日 Token失效"), ("error", "12月8日 Token失效"), ("error", "12月7日 Token失效"), ("error", "12月6日 Token失效")]),
            _make_row("观众", "warning", "登录成功，签到未确认", [("warning", "12月9日 登录成功，签到未确认"), ("warning", "12月8日 登录成功，签到未确认"), ("warning", "12月7日 登录成功，签到未确认"), ("success", "12月6日 签到成功")]),
            _make_row("天空", "warning", "偶发单日抖动", [("warning", "12月9日 单日超时"), ("success", "12月8日 签到成功"), ("success", "12月7日 签到成功"), ("none", "12月6日 未记录")]),
            _make_row("麒麟", "success", "签到成功", [("success", "12月9日 签到成功"), ("success", "12月8日 签到成功"), ("success", "12月7日 签到成功"), ("success", "12月6日 签到成功")]),
            _make_row("新站未满3天", "success", "签到成功", [("success", "12月9日 签到成功"), ("success", "12月8日 签到成功"), ("none", "12月7日 未记录"), ("none", "12月6日 未记录")]),
            _make_row("Nyaa", "error", "公开站报错应被过滤", [("error", "12月9日 失败"), ("error", "12月8日 失败"), ("error", "12月7日 失败"), ("error", "12月6日 失败")]),
        ]
        login_rows = [
            _make_row("馒头", "error", "Token登录态已失效", [("error", "12月9日 模拟登录失败，Token失效"), ("error", "12月8日 失败"), ("error", "12月7日 失败"), ("error", "12月6日 失败")]),
            _make_row("观众", "success", "模拟登录成功", [("success", "12月9日 模拟登录成功"), ("success", "12月8日 模拟登录成功"), ("success", "12月7日 模拟登录成功"), ("success", "12月6日 模拟登录成功")]),
            _make_row("天空", "success", "模拟登录成功", [("success", "12月9日 模拟登录成功"), ("success", "12月8日 模拟登录成功"), ("success", "12月7日 模拟登录成功"), ("none", "12月6日 未记录")]),
            _make_row("麒麟", "success", "模拟登录成功", [("success", "12月9日 模拟登录成功"), ("success", "12月8日 模拟登录成功"), ("success", "12月7日 模拟登录成功"), ("success", "12月6日 模拟登录成功")]),
            _make_row("新站未满3天", "success", "模拟登录成功", [("success", "12月9日 模拟登录成功"), ("success", "12月8日 模拟登录成功"), ("none", "12月7日 未记录"), ("none", "12月6日 未记录")]),
        ]
        page = {
            "render_mode": "vuetify",
            "page": [
                {"component": "style", "text": ".autosignin-page{}"},
                {"component": "div", "props": {"class": "autosignin-page"}, "content": [_make_section("签到状态", dates, sign_rows), _make_section("登录状态", dates, login_rows)]},
            ],
        }
        cfg = {"enabled": True, "sign_sites": [14, 1, 15, 12, 19, 17, 18], "login_sites": [14, 1, 15, 12, 19]}

        res = evaluate_autosignin_pt_health(cfg, page, self._sample_sites())
        self.assertEqual(res["status"], "has_red")
        self.assertEqual(res["filtered_public_count"], 2)  # Nyaa 与 动漫花园 被识别为公开 BT 过滤剔除
        self.assertEqual(res["total_pt_sites"], 5)
        self.assertEqual(res["green_count"], 3)  # 麒麟(全绿)、天空(仅1日异常)、新站(近2日成功)均非连续3日异常
        self.assertEqual(res["red_count"], 2)    # 仅 观众、馒头 连续 3 日状态异常
        self.assertEqual(res["window_dates"], ["12/9", "12/8", "12/7"])

        # 仅返回连续 3 日状态异常的站点，按站点优先级排序（观众 pri=8, 馒头 pri=9）
        self.assertEqual([s["name"] for s in res["sites"]], ["观众", "馒头"])
        by_name = {s["name"]: s for s in res["sites"]}
        self.assertNotIn("Nyaa", by_name)
        self.assertNotIn("麒麟", by_name)
        self.assertNotIn("天空", by_name)
        self.assertNotIn("新站未满3天", by_name)

        self.assertEqual(by_name["观众"]["lamp"], "red")
        self.assertTrue(by_name["观众"]["consecutive_abnormal"])
        self.assertEqual(by_name["观众"]["abnormal_streak_days"], 3)
        self.assertIn("连续 3 日状态异常", by_name["观众"]["reason"])
        self.assertIn("签到未确认", by_name["观众"]["reason"])

        self.assertEqual(by_name["馒头"]["lamp"], "red")
        self.assertEqual(by_name["馒头"]["abnormal_streak_days"], 4)
        self.assertEqual(by_name["馒头"]["web_url"], "https://kp.m-team.cc")
        self.assertIn("连续 4 日状态异常", by_name["馒头"]["reason"])

    def test_pre_cron_morning_and_evening_shifts_window_when_today_all_none(self):
        from datetime import datetime
        dates = ["12/16", "12/15", "12/14", "12/13"]
        sign_rows = [
            _make_row("麒麟", "default", "未记录", [("none", "12月16日 未记录"), ("success", "12月15日 签到成功"), ("success", "12月14日 签到成功"), ("success", "12月13日 签到成功")]),
            _make_row("馒头", "default", "未记录", [("none", "12月16日 未记录"), ("error", "12月15日 Token失效"), ("error", "12月14日 Token失效"), ("error", "12月13日 Token失效")]),
        ]
        login_rows = [
            _make_row("麒麟", "default", "未记录", [("none", "12月16日 未记录"), ("success", "12月15日 模拟登录成功"), ("success", "12月14日 模拟登录成功"), ("success", "12月13日 模拟登录成功")]),
            _make_row("馒头", "default", "未记录", [("none", "12月16日 未记录"), ("error", "12月15日 模拟登录失败，Token失效"), ("error", "12月14日 模拟登录失败"), ("error", "12月13日 模拟登录失败")]),
        ]
        page = {"page": [_make_section("签到状态", dates, sign_rows), _make_section("登录状态", dates, login_rows)]}

        # 覆盖凌晨 (01:00) 与晚间定时任务执行前 (20:56，如 MP 默认随机排在 23:14)
        for hour in (1, 20):
            self.now_mock.return_value = datetime(2026, 12, 16, hour, 56)
            res = evaluate_autosignin_pt_health(
                {"enabled": True, "sign_sites": [12, 14], "login_sites": [12, 14]},
                page,
                self._sample_sites(),
            )
            self.assertTrue(res["today_pending"], f"hour={hour} 应识别今日批次待执行并顺延窗口")
            self.assertEqual(res["window_dates"], ["12/15", "12/14", "12/13"])
            self.assertEqual(res["total_pt_sites"], 2)
            self.assertEqual(res["green_count"], 1)
            self.assertEqual(res["red_count"], 1)
            self.assertEqual([s["name"] for s in res["sites"]], ["馒头"])
            self.assertIn("Token失效", res["sites"][0]["reason"])

        # 若连续两日（今日与昨日）全站均无记录且已过午后，不盲目顺延掩盖调度停摆
        dead_rows = [
            _make_row("麒麟", "default", "未记录", [("none", "12月16日 未记录"), ("none", "12月15日 未记录"), ("none", "12月14日 未记录"), ("success", "12月13日 签到成功")]),
        ]
        dead_page = {"page": [_make_section("签到状态", dates, dead_rows), _make_section("登录状态", dates, dead_rows)]}
        self.now_mock.return_value = datetime(2026, 12, 16, 20, 56)
        dead_res = evaluate_autosignin_pt_health({"enabled": True, "sign_sites": [12], "login_sites": [12]}, dead_page, self._sample_sites())
        self.assertFalse(dead_res["today_pending"])
        self.assertEqual(dead_res["window_dates"], ["12/16", "12/15", "12/14"])
        self.assertEqual(dead_res["red_count"], 1)

    async def test_system_health_pt_signin_and_neodb_scopes(self):
        import httpx
        from app.clients.neodb import NeoDBClient, reset_state_for_tests
        reset_state_for_tests()

        dates = ["12/9", "12/8", "12/7"]
        page = {
            "page": [
                _make_section("签到状态", dates, [_make_row("麒麟", "success", "签到成功", [("success", "12月9日 签到成功")] * 3)]),
                _make_section("登录状态", dates, [_make_row("麒麟", "success", "模拟登录成功", [("success", "12月9日 模拟登录成功")] * 3)]),
            ]
        }
        fake_mp = AsyncMock()
        fake_mp.get_system_info.return_value = {"version": "2.15.6", "online": True}
        fake_mp.get_plugin_config.return_value = {"enabled": True, "sign_sites": [12], "login_sites": [12]}
        fake_mp.get_plugin_page.return_value = page
        fake_mp.get_sites.return_value = [
            {"id": 12, "name": "麒麟", "domain": "hdkyl.in", "url": "https://www.hdkyl.in", "is_active": True, "public": False, "pri": 4}
        ]
        fake_mp.close = AsyncMock()

        with (patch("app.clients.moviepilot.MoviePilotClient", return_value=fake_mp),
              patch("app.api.system.get_settings") as settings):
            settings.return_value.mp_url = settings.return_value.mp_token = True
            settings.return_value.neodb_enabled = True
            async with AsyncClient(transport=ASGITransport(app=_test_app), base_url="http://test") as client:
                resp = await client.get("/api/system/health?force_refresh=true&scope=pt_signin")

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["services"]["pt_signin"], "online (1/1)")
        self.assertEqual(body["pt_signin_status"]["status"], "all_green")
        self.assertEqual(body["pt_signin_status"]["green_count"], 1)
        self.assertEqual(body["pt_signin_status"]["sites"], [])
        self.assertNotIn("cookie", json.dumps(body))

        # 验证 NeoDB check_health 与 /api/system/health?scope=neodb
        transport = httpx.MockTransport(
            lambda req: httpx.Response(302, headers={"Location": "/api/tv/season/67F0Uwvj534chx3MUEDmL2"})
        )
        async with httpx.AsyncClient(transport=transport) as mock_http:
            nd = NeoDBClient(base_url="https://neodb.social", enabled=True, client=mock_http)
            nd_res = await nd.check_health(force=True)
            self.assertTrue(nd_res["ok"])
            self.assertEqual(nd_res["status"], "online")

        fake_nd = AsyncMock()
        fake_nd.check_health.return_value = {
            "ok": True,
            "status": "online",
            "enabled": True,
            "base_url": "https://neodb.social",
            "latency_ms": 120,
            "reason": "公开元数据通道在线",
        }
        fake_nd.close = AsyncMock()
        with patch("app.clients.neodb.NeoDBClient", return_value=fake_nd):
            async with AsyncClient(transport=ASGITransport(app=_test_app), base_url="http://test") as client:
                nd_resp = await client.get("/api/system/health?force_refresh=true&scope=neodb")
        self.assertEqual(nd_resp.status_code, 200)
        nd_body = nd_resp.json()
        self.assertEqual(nd_body["services"]["neodb"], "online")
        self.assertTrue(nd_body["neodb_status"]["ok"])


if __name__ == "__main__":
    unittest.main()
