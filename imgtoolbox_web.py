#!/usr/bin/env python3
"""启动「网页前端 + Python 内核」组合。

用法：
    python imgtoolbox_web.py            # 起服务并打开浏览器
    python imgtoolbox_web.py --port 8765 --no-browser

打开后界面是网页版，处理由 Python 内核完成，因此拿到 ④ 重命名规则、
EXIF/ICC 透传、JPEG 原样直通入 PDF 等网页端做不到的能力。
"""
from __future__ import annotations

import argparse
import webbrowser

from imgtoolbox_server import create_server


def main() -> None:
    parser = argparse.ArgumentParser(
        description="ImgToolbox 网页前端 + Python 内核")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0, help="0 表示随机端口")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    server = create_server(args.host, args.port)
    host, port = server.server_address[:2]
    url = f"http://{host}:{port}/"
    print(f"ImgToolbox 已启动：{url}")
    print("处理由本地 Python 内核完成；按 Ctrl+C 退出。")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在退出…")
    finally:
        server.shutdown()
        server.server_close()
        server.store.cleanup()


if __name__ == "__main__":
    main()
