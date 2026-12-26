"""共享测试向量：Python 内核必须给出规格里写的结果。

同一个 JSON 同时被网页端消费（web/tests/vectors-check.js），两边跑出不同
结果就说明实现跑偏了。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import imgtoolbox_core as core  # noqa: E402
from imgtoolbox_core import apply_rename_rules  # noqa: E402
from imgtoolbox_server import rename_rule_from  # noqa: E402

VECTOR_DIR = ROOT / "tests" / "vectors"


def load_cases() -> list[dict]:
    cases: list[dict] = []
    for path in sorted(VECTOR_DIR.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        cases.extend(data.get("cases", []))
    return cases


def input_name_and_dir(item) -> tuple[str, str]:
    """向量里的输入可以是字符串，也可以是 {name, dir} 对象。"""
    if isinstance(item, dict):
        return str(item.get("name", "")), str(item.get("dir", ""))
    return str(item), ""


def apply_python(case: dict) -> list:
    """按向量算一遍 Python 端的结果。"""
    params = case.get("params", {})
    rule = rename_rule_from(params)
    inputs = case["inputs"]
    total = len(inputs)
    if not case.get("fullName"):
        return [
            apply_rename_rules(name, index, total, rule)
            for index, name in enumerate(inputs)
        ]
    out = []
    for index, item in enumerate(inputs):
        name, folder = input_name_and_dir(item)
        stem, suffix = os.path.splitext(name)
        out.append(
            core.compute_rename_name(stem, suffix, folder, index, total, rule)
        )
    return out


class VectorTests(unittest.TestCase):
    def test_python_matches_every_python_vector(self) -> None:
        cases = load_cases()
        self.assertTrue(cases, "没有找到任何测试向量")
        checked = 0
        for case in cases:
            if "python" not in case.get("impls", []):
                continue
            got = apply_python(case)
            if case.get("expectError"):
                self.assertTrue(
                    any(value is None for value in got),
                    f"用例 {case['id']}（{case.get('desc', '')}）"
                    "本应报错却没有")
                continue
            self.assertEqual(
                got, case["expect"],
                f"用例 {case['id']}（{case.get('desc', '')}）结果不符")
            checked += 1
        self.assertGreater(checked, 0)

    def test_web_vectors_are_in_sync(self) -> None:
        # 网页端读的是生成的 JS，改了 JSON 没同步就会在这里暴露
        import os

        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        result = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "sync_vectors.py"), "--check"],
            capture_output=True, text=True,
            encoding="utf-8", errors="replace", env=env,
        )
        self.assertEqual(
            result.returncode, 0,
            (result.stdout or "") + (result.stderr or ""))

    def test_every_case_has_expected_shape(self) -> None:
        for case in load_cases():
            self.assertIn("id", case)
            self.assertIn("impls", case)
            self.assertIn("params", case)
            self.assertIn("inputs", case)
            if case.get("expectError"):
                continue
            self.assertIn("expect", case)
            self.assertEqual(len(case["inputs"]), len(case["expect"]))
            self.assertTrue(
                set(case["impls"]) <= {"python", "web"},
                case["id"])


if __name__ == "__main__":
    unittest.main()
