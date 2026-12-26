"""网页端 JS 的语法检查。

用 node --check 逐个检查 web/js 下的脚本：浏览器里一个文件的语法错误
只会让那个模块失效（页面看着还是正常的），很容易漏掉，这里挡住它。

没装 node 就跳过。
"""
from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB_JS = ROOT / "web" / "js"
NODE = shutil.which("node")


@unittest.skipIf(NODE is None, "没有 node，跳过 JS 语法检查")
class WebJsSyntaxTests(unittest.TestCase):
    def test_all_js_files_parse(self) -> None:
        scripts = sorted(WEB_JS.glob("*.js"))
        self.assertTrue(scripts, "web/js 下没有脚本？")
        for script in scripts:
            with self.subTest(script=script.name):
                result = subprocess.run(
                    [NODE, "--check", str(script)],
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace",
                )
                self.assertEqual(
                    result.returncode, 0,
                    f"{script.name} 语法错误：\n{result.stderr}")

    def test_inline_scripts_of_html_parse(self) -> None:
        import re

        for page in sorted((ROOT / "web").glob("*.html")):
            text = page.read_text(encoding="utf-8")
            for index, block in enumerate(
                    re.findall(r"<script>(.*?)</script>", text, re.S)):
                if not block.strip():
                    continue
                with self.subTest(page=page.name, block=index):
                    result = subprocess.run(
                        [NODE, "--check", "-"],
                        input=block, capture_output=True, text=True,
                        encoding="utf-8", errors="replace",
                    )
                    self.assertEqual(
                        result.returncode, 0,
                        f"{page.name} 第 {index + 1} 段内联脚本语法错误："
                        f"\n{result.stderr}")


if __name__ == "__main__":
    unittest.main()
