"""v2.6.6 专项回归：CloudDrive2 Web UI (Leptos WASM) 真实路由 /?page=files&path= 与未创建/已清理目录智能降级测试."""

import json
from pathlib import Path
import re
import subprocess
import unittest


class Cd2DeepLinkRoutingTests(unittest.TestCase):
    def test_frontend_cd2_deeplink_uses_page_files_and_smart_fallbacks(self):
        html = Path("frontend/index.html").read_text(encoding="utf-8")
        self.assertIn("`/?page=files&path=${encodeURIComponent(cleanPath)}`"[1:-1], html)
        self.assertNotIn("`${base}/?path=${encodeURIComponent(cleanPath)}`", html)
        self.assertIn("function resolveCd2SeasonJumpTargets(item, ev = {})", html)

        # Slice the exact helper block from frontend/index.html and run it inside Node with URLSearchParams
        start = html.index("let configRoots =")
        end = html.index("// ── 3. 顶部健康状态指示器")
        js_slice = html[start:end]

        node_script = f"""
        function escapeHtml(s) {{ return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;'); }}
        {js_slice}
        configRoots.cd2_url = 'https://cd2.example.test:8920/';
        configRoots.archive_root = '/115/Library_incs/nas.finish';

        // 1. 常规源季目录 + 未归档目标路径：URL 必须包含 page=files&path=，且未归档路径自动回退至归档分类目录
        const u1 = buildCd2WebUrl('/115/Library_incs/nas/电视剧/综艺/一见你就笑 (2025) [tmdbid=289210]/Season 1/');
        const parsed1 = new URL(u1);
        const out = {{
          u1,
          p1_page: parsed1.searchParams.get('page'),
          p1_path: parsed1.searchParams.get('path'),
          t_unarchived: resolveCd2SeasonJumpTargets(
            {{
              pathA: '/115/Library_incs/nas/电视剧/综艺/一见你就笑 (2025) [tmdbid=289210]/Season 1',
              pathB: '/115/Library_incs/nas.finish/电视剧/综艺/一见你就笑 (2025) [tmdbid=289210]/Season 1',
              raw: {{ status: 'archive_ready', show_path: '/115/Library_incs/nas/电视剧/综艺/一见你就笑 (2025) [tmdbid=289210]' }}
            }},
            {{ dual_archive_info: {{ primary_path: '' }} }}
          ),
          t_shell: resolveCd2SeasonJumpTargets(
            {{
              pathA: '/115/Library_incs/nas/电视剧/综艺/17号音乐仓库 (2023) [tmdbid=224983]/Season 3',
              pathB: '/115/Library_incs/nas.finish/电视剧/综艺/17号音乐仓库 (2023) [tmdbid=224983]/Season 3',
              raw: {{ status: 'already_archived', show_path: '/115/Library_incs/nas/电视剧/综艺/17号音乐仓库 (2023) [tmdbid=224983]' }}
            }},
            {{
              source_season_cleanup: {{ verified: true }},
              dual_archive_info: {{ primary_path: '/115/Library_incs/nas.finish/电视剧/综艺/17号音乐仓库 (2023) [tmdbid=224983]/Season 3' }}
            }}
          ),
          t_gone: resolveCd2SeasonJumpTargets(
            {{
              pathA: '/115/Library_incs/nas/电视剧/综艺/你好，种地少年 (2023) [tmdbid=238136]/Season 3',
              pathB: '/115/Library_incs/nas.finish/电视剧/综艺/你好，种地少年 (2023) [tmdbid=238136]/Season 3',
              raw: {{ status: 'archived', show_path: '/115/Library_incs/nas/电视剧/综艺/你好，种地少年 (2023) [tmdbid=238136]' }}
            }},
            {{}}
          )
        }};
        console.log(JSON.stringify(out));
        """
        proc = subprocess.run(["node", "-e", node_script], capture_output=True, text=True, encoding="utf-8", check=True)
        res = json.loads(proc.stdout.strip())

        self.assertEqual(res["p1_page"], "files")
        self.assertEqual(res["p1_path"], "/115/Library_incs/nas/电视剧/综艺/一见你就笑 (2025) [tmdbid=289210]/Season 1")
        self.assertIn("/?page=files&path=", res["u1"])

        # 未归档：源直达 Season 1，归档回退至已存在的二级分类目录 /115/Library_incs/nas.finish/电视剧/综艺
        self.assertEqual(res["t_unarchived"]["srcPath"], "/115/Library_incs/nas/电视剧/综艺/一见你就笑 (2025) [tmdbid=289210]/Season 1")
        self.assertEqual(res["t_unarchived"]["srcLabel"], "直达源目录")
        self.assertEqual(res["t_unarchived"]["arcPath"], "/115/Library_incs/nas.finish/电视剧/综艺")
        self.assertEqual(res["t_unarchived"]["arcLabel"], "打开归档分类目录")

        # 外层空壳 + 已核实归档：源回退至剧集外层目录，归档直达已存在 Season 3
        self.assertEqual(res["t_shell"]["srcPath"], "/115/Library_incs/nas/电视剧/综艺/17号音乐仓库 (2023) [tmdbid=224983]")
        self.assertEqual(res["t_shell"]["srcLabel"], "直达源剧集目录")
        self.assertEqual(res["t_shell"]["arcPath"], "/115/Library_incs/nas.finish/电视剧/综艺/17号音乐仓库 (2023) [tmdbid=224983]/Season 3")
        self.assertEqual(res["t_shell"]["arcLabel"], "直达归档目录")

        # 已归档清理完毕：源回退至分类目录，归档直达目标季目录
        self.assertEqual(res["t_gone"]["srcPath"], "/115/Library_incs/nas/电视剧/综艺")
        self.assertEqual(res["t_gone"]["srcLabel"], "打开源分类目录")
        self.assertEqual(res["t_gone"]["arcPath"], "/115/Library_incs/nas.finish/电视剧/综艺/你好，种地少年 (2023) [tmdbid=238136]/Season 3")
        self.assertEqual(res["t_gone"]["arcLabel"], "直达归档目录")


if __name__ == "__main__":
    unittest.main()
