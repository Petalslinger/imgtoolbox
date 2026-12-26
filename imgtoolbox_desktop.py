#!/usr/bin/env python3
"""桌面模式：网页前端 + Python 内核，能把结果写回磁盘。

和 `imgtoolbox_web.py` 的区别只有一个：多了一个「选择文件夹」的能力。
浏览器本身拿不到本地路径，所以由这个启动器在**主线程**弹原生对话框，
前端通过 `/api/pick-folder` 拿到路径；之后执行时结果直接写回那个文件夹
（保留导入时的相对目录结构），而不是打包成 ZIP 下载。

用法：
    python imgtoolbox_desktop.py
    python imgtoolbox_desktop.py --output D:\相册\成品
"""
from __future__ import annotations

import argparse
import queue
import threading
import tkinter as tk
import webbrowser
from tkinter import filedialog

from imgtoolbox_server import create_server


def main() -> None:
    parser = argparse.ArgumentParser(description="ImgToolbox 桌面模式")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0, help="0 表示随机端口")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--output", default="", help="默认的输出文件夹")
    args = parser.parse_args()

    root = tk.Tk()
    root.withdraw()

    # 服务线程把「选文件夹」的请求放进队列，主线程弹窗后回填结果
    picks: queue.Queue = queue.Queue()

    def on_pick_folder() -> str:
        result: queue.Queue = queue.Queue()
        picks.put(result)
        return result.get()

    def serve_picks() -> None:
        try:
            result = picks.get_nowait()
        except queue.Empty:
            result = None
        if result is not None:
            folder = filedialog.askdirectory(
                title="选择输出文件夹", mustexist=False)
            result.put(folder or "")
        root.after(60, serve_picks)

    server = create_server(
        args.host,
        args.port,
        on_pick_folder=on_pick_folder,
        output_root=args.output,
    )
    host, port = server.server_address[:2]
    url = f"http://{host}:{port}/"
    print(f"ImgToolbox 桌面模式已启动：{url}")
    print("页面里点「输出文件夹…」可选择落盘位置；按 Ctrl+C 退出。")
    if not args.no_browser:
        webbrowser.open(url)

    threading.Thread(target=server.serve_forever, daemon=True).start()
    root.after(60, serve_picks)
    try:
        root.mainloop()
    except KeyboardInterrupt:
        print("\n正在退出…")
    finally:
        server.shutdown()
        server.server_close()
        server.store.cleanup()


if __name__ == "__main__":
    main()
