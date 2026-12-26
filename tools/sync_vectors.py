#!/usr/bin/env python3
"""把 tests/vectors/*.json 同步成网页端能直接 <script> 引入的 web/vectors.js。

浏览器在 file:// 下不能用 fetch 读本地 JSON（会被同源策略拦掉），所以网页端
读的是一份等价的 JS 文件。这份 JS 由本脚本生成，不要手改；改完 JSON 重新
跑一次即可，测试会检查两边是否同步。

用法：
    python tools/sync_vectors.py          # 生成
    python tools/sync_vectors.py --check  # 只检查是否已同步（不一致则退出码 1）
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VECTOR_DIR = ROOT / "tests" / "vectors"
TARGET = ROOT / "web" / "vectors.js"

HEADER = (
    "/* 由 tools/sync_vectors.py 从 tests/vectors/*.json 生成，请勿手改。\n"
    " * 改了 JSON 记得重新跑：python tools/sync_vectors.py\n"
    " */\n"
)


def collect() -> dict:
    """把所有向量文件按文件名收进一个对象。"""
    out: dict = {}
    if not VECTOR_DIR.is_dir():
        return out
    for path in sorted(VECTOR_DIR.glob("*.json")):
        out[path.stem] = json.loads(path.read_text(encoding="utf-8"))
    return out


def render() -> str:
    data = json.dumps(collect(), ensure_ascii=False, indent=2)
    return HEADER + "window.ITB_VECTORS = " + data + ";\n"


def main() -> int:
    text = render()
    if "--check" in sys.argv:
        current = TARGET.read_text(encoding="utf-8") if TARGET.is_file() else ""
        if current != text:
            print("web/vectors.js 与 tests/vectors/*.json 不同步，"
                  "请运行：python tools/sync_vectors.py")
            return 1
        print("web/vectors.js 已同步")
        return 0
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    TARGET.write_text(text, encoding="utf-8")
    print(f"已生成 {TARGET.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
