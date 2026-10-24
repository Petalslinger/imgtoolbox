#!/usr/bin/env python3
"""ImgToolbox —— 批量重命名 / 批量改分辨率 / 合成 PDF。

GUI 用标准库 tkinter，图像用 Pillow，PDF 用 reportlab。
只处理 JPG / PNG；源文件只读，处理结果写入输出文件夹。

运行：  python imgtoolbox.py
依赖：  pip install -r requirements.txt

核心逻辑在 ``imgtoolbox_core.py``，本文件只负责界面与任务调度。
"""
from __future__ import annotations

import queue
import sys
import threading
import traceback
from dataclasses import dataclass, replace
from pathlib import Path
from tkinter import filedialog, font as tkfont, messagebox, ttk
import tkinter as tk

from imgtoolbox_core import (
    DEFAULT_TEMPLATE,
    HANDLED_DIR_NAME,
    QUALITY_DEFAULT,
    QUALITY_MAX,
    QUALITY_MIN,
    ImageToolboxError,
    Photo,
    PlanItem,
    ResizeSpec,
    build_pdf,
    collect_images,
    plan_counts,
    plan_outputs,
    path_key,
    process_photo,
    read_photo,
    validate_resize_spec,
    validate_template,
)

IMAGE_FILETYPES = [
    ("图片", "*.jpg *.jpeg *.png"),
    ("所有文件", "*.*"),
]

# 图片解码/缩放/编码是 CPU 密集操作，Pillow 的 C 层会释放 GIL，
# 所以用线程池并行处理多张图片即可吃到多核。按要求固定 8 个。
PROCESS_WORKERS = 8

SORT_CHOICES = {
    "文件名（自然排序）": "name",
    "修改时间": "modified",
    "拍摄时间": "taken",
}

RESIZE_CHOICES = {
    "不缩放": "none",
    "限制宽度": "width",
    "按百分比": "percent",
}

FORMAT_CHOICES = {
    "保持原格式": "keep",
    "转成 JPEG": "jpeg",
    "转成 PNG": "png",
}


def enable_high_dpi_awareness() -> None:
    """让 Windows 按真实像素渲染，避免整个窗口被系统拉伸导致文字模糊。

    必须在创建 ``tk.Tk()`` 之前调用。
    """
    if sys.platform != "win32":
        return

    try:
        import ctypes
    except ImportError:
        return

    user32 = ctypes.windll.user32

    # Windows 10 1703+：per-monitor v2
    try:
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = ctypes.c_bool
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except (AttributeError, OSError):
        pass

    # Windows 8.1+：per-monitor
    try:
        shcore = ctypes.windll.shcore
        shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
        shcore.SetProcessDpiAwareness.restype = ctypes.c_long
        if shcore.SetProcessDpiAwareness(2) == 0:
            return
    except (AttributeError, OSError):
        pass

    # 老系统：system DPI aware
    try:
        user32.SetProcessDPIAware()
    except (AttributeError, OSError):
        pass


def detect_dpi(root: tk.Tk) -> float:
    """返回窗口所在显示器的 DPI。"""
    if sys.platform == "win32":
        try:
            import ctypes
            user32 = ctypes.windll.user32

            hwnd = root.winfo_id()
            if hwnd:
                dpi = int(user32.GetDpiForWindow(ctypes.c_void_p(hwnd)))
                if dpi > 0:
                    return float(dpi)

            dpi = int(user32.GetDpiForSystem())
            if dpi > 0:
                return float(dpi)
        except (AttributeError, OSError, tk.TclError, ValueError):
            pass

    try:
        dpi = float(root.winfo_fpixels("1i"))
    except tk.TclError:
        dpi = 96.0
    return dpi if dpi > 0 else 96.0


def ui_scale_for_dpi(dpi: float) -> float:
    """96 DPI 为 1.0；高 DPI 时放大界面尺寸。"""
    return max(1.0, min(3.0, dpi / 96.0))


@dataclass(frozen=True)
class RunSettings:
    template: str
    start_index: int
    sort_mode: str
    spec: ResizeSpec
    out_dir: Path | None          # None = 每张图所在文件夹/handled
    out_format: str
    quality: int
    overwrite: bool
    pdf_enabled: bool
    pdf_path: Path | None         # None = 执行时根据输出位置自动决定


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.photos: list[Photo] = []
        self.plan: list[PlanItem] | None = None
        self.busy = False
        self.cancel_event: threading.Event | None = None
        self.events: queue.Queue[tuple] = queue.Queue()
        self._closed = False
        self._poll_id: str | None = None
        self._busy_widgets: list[tk.Widget] = []

        # DPI：字体按真实 DPI 放大，窗口/列宽等像素尺寸同步放大
        self.ui_scale = ui_scale_for_dpi(detect_dpi(root))
        try:
            root.tk.call(
                "tk", "scaling", self.ui_scale * 96.0 / 72.0)
        except tk.TclError:
            pass

        self.style = ttk.Style(root)
        rowheight = (
            tkfont.nametofont("TkDefaultFont").metrics("linespace")
            + self._px(4)
        )
        self.style.configure("Treeview", rowheight=rowheight)

        root.title("ImgToolbox — 图片批量处理")

        screen_width = root.winfo_screenwidth()
        screen_height = root.winfo_screenheight()
        width = min(
            self._px(1180),
            max(self._px(800), screen_width - self._px(40)),
        )
        height = min(
            self._px(780),
            max(self._px(600), screen_height - self._px(40)),
        )
        root.geometry(f"{width}x{height}")
        root.minsize(
            min(self._px(940), width),
            min(self._px(740), height),
        )
        root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._build_toolbar()
        self._build_body()
        self._build_status()

        self._poll_id = root.after(80, self._poll_events)

    def _px(self, value: float) -> int:
        """把 96 DPI 下的设计像素换算成当前 DPI 的像素。"""
        return int(round(value * self.ui_scale))

    def _pad(self, *values: float) -> tuple[int, ...]:
        return tuple(self._px(value) for value in values)

    # ------------------------------------------------------------ 布局

    def _build_toolbar(self) -> None:
        bar = ttk.Frame(
            self.root, padding=self._pad(10, 8, 10, 4))
        bar.pack(side="top", fill="x")

        buttons = [
            ("添加文件", self.add_files),
            ("添加文件夹", self.add_folder),
            ("移除选中", self.remove_selected),
            ("清空", self.clear),
        ]
        for index, (text, command) in enumerate(buttons):
            button = ttk.Button(bar, text=text, command=command)
            button.pack(
                side="left",
                padx=(0 if index == 0 else self._px(8), 0),
            )
            self._busy_widgets.append(button)

        ttk.Label(
            bar,
            text="源文件只读；结果按模板写入输出文件夹",
            foreground="#666",
        ).pack(side="right")

    def _build_body(self) -> None:
        body = ttk.PanedWindow(self.root, orient="horizontal")
        body.pack(
            side="top", fill="both", expand=True,
            padx=self._px(10), pady=self._px(6))

        left = ttk.Frame(body)
        right = ttk.Frame(body)
        body.add(left, weight=4)
        body.add(right, weight=2)

        left.columnconfigure(0, weight=1)
        left.rowconfigure(0, weight=1)

        columns = ("file", "size", "new", "status")
        self.tree = ttk.Treeview(
            left, columns=columns, show="headings", selectmode="extended")
        for key, title, width, stretch in (
            ("file", "源文件", 300, True),
            ("size", "尺寸", 100, False),
            ("new", "输出文件名", 260, True),
            ("status", "状态", 120, False),
        ):
            self.tree.heading(key, text=title)
            self.tree.column(
                key, width=self._px(width), anchor="w", stretch=stretch)

        self.tree.tag_configure("ok", foreground="#166534")
        self.tree.tag_configure("bad", foreground="#b91c1c")
        self.tree.grid(row=0, column=0, sticky="nsew")
        self.tree.bind("<<TreeviewSelect>>", self._show_selected_detail)
        self.tree.bind("<Delete>", lambda _event: self.remove_selected())

        vertical = ttk.Scrollbar(
            left, orient="vertical", command=self.tree.yview)
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal = ttk.Scrollbar(
            left, orient="horizontal", command=self.tree.xview)
        horizontal.grid(row=1, column=0, sticky="ew")
        self.tree.configure(
            yscrollcommand=vertical.set, xscrollcommand=horizontal.set)

        self.detail_var = tk.StringVar(value="预览后会在这里显示完整路径和提示")
        ttk.Label(
            left, textvariable=self.detail_var, foreground="#555",
            anchor="w", padding=self._pad(2, 6, 2, 2),
        ).grid(row=2, column=0, columnspan=2, sticky="ew")

        self._build_settings(right)

    def _build_settings(self, parent: ttk.Frame) -> None:
        parent.columnconfigure(0, weight=1)

        self.template_var = tk.StringVar(value=DEFAULT_TEMPLATE)
        self.start_var = tk.StringVar(value="1")
        self.sort_var = tk.StringVar(value=next(iter(SORT_CHOICES)))
        self.resize_mode_var = tk.StringVar(value="限制宽度")
        self.resize_value_var = tk.StringVar(value="1920")
        self.resize_hint_var = tk.StringVar()
        self.quality_var = tk.DoubleVar(value=QUALITY_DEFAULT)
        self.quality_value_var = tk.StringVar(value=str(QUALITY_DEFAULT))
        self.format_var = tk.StringVar(value="保持原格式")
        self.out_dir_var = tk.StringVar(value="")
        self.overwrite_var = tk.BooleanVar(value=False)
        self.pdf_enabled_var = tk.BooleanVar(value=False)
        self.pdf_path_var = tk.StringVar(value="")

        self.quality_var.trace_add("write", self._on_quality_changed)
        self.resize_mode_var.trace_add("write", self._update_resize_hint)
        self._update_resize_hint()

        row = 0
        row = self._section(parent, "重命名（另存副本）", row)

        ttk.Label(parent, text="模板").grid(row=row, column=0, sticky="w")
        row += 1
        ttk.Entry(parent, textvariable=self.template_var).grid(
            row=row, column=0, sticky="ew")
        row += 1
        ttk.Label(
            parent,
            text="可用：{name} {ext} {n:000} {date:%Y%m%d} "
                 "{exifdate} {w} {h}",
            foreground="#666",
        ).grid(row=row, column=0, sticky="w")
        row += 1

        line = ttk.Frame(parent)
        line.grid(row=row, column=0, sticky="ew", pady=(8, 0))
        line.columnconfigure(1, weight=1)
        ttk.Label(line, text="起始序号").grid(row=0, column=0, sticky="w")
        ttk.Entry(line, textvariable=self.start_var, width=10).grid(
            row=0, column=1, sticky="w", padx=(6, 0))
        ttk.Label(line, text="排序").grid(
            row=1, column=0, sticky="w", pady=(6, 0))
        ttk.Combobox(
            line, textvariable=self.sort_var, state="readonly",
            values=tuple(SORT_CHOICES), width=18,
        ).grid(row=1, column=1, sticky="w", padx=(6, 0), pady=(6, 0))
        row += 1

        row = self._section(parent, "缩放", row)

        ttk.Label(parent, text="模式").grid(row=row, column=0, sticky="w")
        row += 1
        ttk.Combobox(
            parent, textvariable=self.resize_mode_var, state="readonly",
            values=tuple(RESIZE_CHOICES),
        ).grid(row=row, column=0, sticky="ew")
        row += 1

        ttk.Label(parent, text="数值").grid(
            row=row, column=0, sticky="w", pady=(6, 0))
        row += 1
        ttk.Entry(parent, textvariable=self.resize_value_var).grid(
            row=row, column=0, sticky="ew")
        row += 1
        ttk.Label(
            parent, textvariable=self.resize_hint_var, foreground="#666",
        ).grid(row=row, column=0, sticky="w")
        row += 1

        quality_line = ttk.Frame(parent)
        quality_line.grid(row=row, column=0, sticky="ew", pady=(8, 0))
        quality_line.columnconfigure(1, weight=1)
        ttk.Label(quality_line, text="JPEG 质量").grid(
            row=0, column=0, sticky="w")
        ttk.Label(
            quality_line, textvariable=self.quality_value_var, width=4,
            anchor="e",
        ).grid(row=0, column=2, sticky="e")
        row += 1
        ttk.Scale(
            parent, from_=QUALITY_MIN, to=QUALITY_MAX,
            variable=self.quality_var, orient="horizontal",
        ).grid(row=row, column=0, sticky="ew")
        row += 1

        row = self._section(parent, "输出", row)

        ttk.Label(parent, text="格式").grid(row=row, column=0, sticky="w")
        row += 1
        ttk.Combobox(
            parent, textvariable=self.format_var, state="readonly",
            values=tuple(FORMAT_CHOICES),
        ).grid(row=row, column=0, sticky="ew")
        row += 1

        ttk.Label(parent, text="输出文件夹").grid(
            row=row, column=0, sticky="w", pady=(8, 0))
        row += 1
        folder_line = ttk.Frame(parent)
        folder_line.grid(row=row, column=0, sticky="ew")
        folder_line.columnconfigure(0, weight=1)
        ttk.Entry(folder_line, textvariable=self.out_dir_var).grid(
            row=0, column=0, sticky="ew")
        browse_out = ttk.Button(
            folder_line, text="浏览", command=self.browse_output)
        browse_out.grid(row=0, column=1, padx=(6, 0))
        self._busy_widgets.append(browse_out)
        row += 1
        ttk.Label(
            parent,
            text=f"留空 = 每张源图片所在文件夹下的 {HANDLED_DIR_NAME}",
            foreground="#666",
        ).grid(row=row, column=0, sticky="w")
        row += 1

        overwrite = ttk.Checkbutton(
            parent, text="覆盖输出位置中的同名文件",
            variable=self.overwrite_var)
        overwrite.grid(row=row, column=0, sticky="w", pady=(8, 0))
        row += 1

        pdf_check = ttk.Checkbutton(
            parent, text="同时合成 PDF",
            variable=self.pdf_enabled_var)
        pdf_check.grid(row=row, column=0, sticky="w", pady=(10, 0))
        row += 1

        pdf_line = ttk.Frame(parent)
        pdf_line.grid(row=row, column=0, sticky="ew", pady=(4, 0))
        pdf_line.columnconfigure(0, weight=1)
        ttk.Entry(pdf_line, textvariable=self.pdf_path_var).grid(
            row=0, column=0, sticky="ew")
        browse_pdf = ttk.Button(
            pdf_line, text="浏览", command=self.browse_pdf)
        browse_pdf.grid(row=0, column=1, padx=(6, 0))
        self._busy_widgets.append(browse_pdf)
        row += 1
        ttk.Label(
            parent,
            text="PDF 路径留空时放在输出位置的 album.pdf",
            foreground="#666",
        ).grid(row=row, column=0, sticky="w")

    def _section(self, parent: ttk.Frame, title: str, row: int) -> int:
        ttk.Label(parent, text=title, font=("", 10, "bold")).grid(
            row=row, column=0, sticky="w",
            pady=(self._px(12), self._px(2)))
        return row + 1

    def _build_status(self) -> None:
        bar = ttk.Frame(
            self.root, padding=self._pad(10, 4, 10, 8))
        bar.pack(side="bottom", fill="x")
        bar.columnconfigure(0, weight=1)

        self.status_var = tk.StringVar(
            value="只处理 JPG / PNG；结果写入输出文件夹，源文件不会被修改")
        ttk.Label(bar, textvariable=self.status_var).grid(
            row=0, column=0, sticky="w")

        self.progress = ttk.Progressbar(
            bar, length=self._px(200), mode="determinate")
        self.progress.grid(
            row=0, column=1,
            padx=(self._px(10), self._px(8)))

        self.cancel_button = ttk.Button(
            bar, text="取消", command=self.cancel, state="disabled")
        self.cancel_button.grid(row=0, column=2)

        self.execute_button = ttk.Button(
            bar, text="执行", command=self.execute)
        self.execute_button.grid(
            row=0, column=3, padx=(self._px(8), 0))
        self.preview_button = ttk.Button(
            bar, text="预览", command=self.preview)
        self.preview_button.grid(
            row=0, column=4, padx=(self._px(8), 0))

        self._busy_widgets.extend([self.execute_button, self.preview_button])

    # ------------------------------------------------------------ 事件循环

    def _poll_events(self) -> None:
        if self._closed:
            return
        try:
            for _ in range(300):
                event = self.events.get_nowait()
                self._handle_event(event)
        except queue.Empty:
            pass
        except Exception:                                   # noqa: BLE001
            traceback.print_exc()
            self.status_var.set("界面更新出错，详情见控制台")
        finally:
            if not self._closed:
                self._poll_id = self.root.after(80, self._poll_events)

    def _handle_event(self, event: tuple) -> None:
        kind = event[0]
        if kind == "status":
            self.status_var.set(event[1])
        elif kind == "error":
            messagebox.showerror(event[1], event[2])
        elif kind == "scan_progress":
            done, total = event[1], event[2]
            self.progress.configure(maximum=max(1, total), value=done)
            self.status_var.set(f"正在读取图片信息 {done}/{total}")
        elif kind == "scan_done":
            self._on_scan_done(event[1], event[2], event[3])
        elif kind == "job_progress":
            done, total, text = event[1], event[2], event[3]
            self.progress.configure(maximum=max(1, total), value=done)
            self.status_var.set(text)
        elif kind == "job_done":
            self._on_job_done(event[1])

    # ------------------------------------------------------------ 添加/清空

    def add_files(self) -> None:
        names = filedialog.askopenfilenames(
            title="选择图片", filetypes=IMAGE_FILETYPES)
        if names:
            self._start_scan([Path(name) for name in names])

    def add_folder(self) -> None:
        folder = filedialog.askdirectory(title="选择文件夹")
        if folder:
            self._start_scan([Path(folder)])

    def _start_scan(self, paths: list[Path]) -> None:
        if self.busy or not paths:
            return
        self._set_busy(True)
        self._reset_progress()
        self.status_var.set("正在扫描图片…")
        self.cancel_event = threading.Event()
        threading.Thread(
            target=self._scan_worker,
            args=(paths, self.cancel_event),
            daemon=True,
        ).start()

    def _scan_worker(
        self, paths: list[Path], cancel: threading.Event
    ) -> None:
        photos: list[Photo] = []
        skipped = 0
        try:
            found = collect_images(paths, should_stop=cancel.is_set)
            total = len(found)
            for index, path in enumerate(found, 1):
                if cancel.is_set():
                    break
                try:
                    photos.append(read_photo(path))
                except (OSError, ValueError):
                    skipped += 1
                if index % 20 == 0 or index == total:
                    self.events.put(("scan_progress", index, total))
            self.events.put(
                ("scan_done", photos, skipped, cancel.is_set()))
        except Exception as exc:                            # noqa: BLE001
            self.events.put(("error", "扫描失败", str(exc)))
            self.events.put(("scan_done", photos, skipped, True))

    def _on_scan_done(
        self, photos: list[Photo], skipped: int, canceled: bool
    ) -> None:
        added = self._merge_photos(photos)
        self._set_busy(False)
        total = len(self.photos)
        if canceled:
            text = f"已取消扫描：新增 {added} 个，共 {total} 个"
        else:
            text = f"{total} 个文件（新增 {added}）"
        if skipped:
            text += f"，{skipped} 个文件读取失败已跳过"
        self.status_var.set(text)

    def _merge_photos(self, photos: list[Photo]) -> int:
        known = {path_key(photo.path) for photo in self.photos}
        added = 0
        for photo in photos:
            key = path_key(photo.path)
            if key in known:
                continue
            known.add(key)
            self.photos.append(photo)
            added += 1
        if added:
            self.plan = None
            self._refresh_rows()
        return added

    def remove_selected(self) -> None:
        if self.busy:
            return
        selected = set(self.tree.selection())
        if not selected:
            self.status_var.set("先在列表里选中要移除的文件")
            return
        before = len(self.photos)
        self.photos = [
            photo for photo in self.photos
            if str(photo.path) not in selected
        ]
        removed = before - len(self.photos)
        if not removed:
            return
        self.plan = None
        self.detail_var.set("")
        self._refresh_rows()
        self.status_var.set(
            f"已从列表移除 {removed} 个文件（共 {len(self.photos)} 个），"
            "磁盘文件未删除")

    def clear(self) -> None:
        if self.busy:
            return
        self.photos.clear()
        self.plan = None
        self.tree.delete(*self.tree.get_children())
        self.detail_var.set("")
        self._reset_progress()
        self.status_var.set("已清空")

    # ------------------------------------------------------------ 列表

    def _refresh_rows(self) -> None:
        self.tree.delete(*self.tree.get_children())
        by_source = {
            path_key(item.photo.path): item
            for item in (self.plan or [])
        }

        for photo in self.photos:
            item = by_source.get(path_key(photo.path))
            if item is None:
                values = (photo.path.name, photo.size_label, "", "")
                tags: tuple[str, ...] = ()
            else:
                values = (
                    photo.path.name,
                    photo.size_label,
                    item.target.name,
                    item.status_label,
                )
                tags = ("ok",) if item.ok else ("bad",)
            self.tree.insert(
                "", "end", iid=str(photo.path), values=values, tags=tags)

    def _plan_item_for(self, tree_id: str) -> PlanItem | None:
        key = path_key(tree_id)
        for item in self.plan or []:
            if path_key(item.photo.path) == key:
                return item
        return None

    def _show_selected_detail(self, _event: object = None) -> None:
        selection = self.tree.selection()
        if not selection:
            self.detail_var.set("")
            return
        tree_id = selection[0]
        item = self._plan_item_for(tree_id)
        if item is None:
            self.detail_var.set(f"{tree_id}（尚未预览）")
            return
        text = f"{tree_id}   →   {item.target}"
        if item.message:
            text += f"   [{item.status_label}] {item.message}"
        self.detail_var.set(text)

    # ------------------------------------------------------------ 预览

    def preview(self) -> None:
        if self.busy:
            return
        if not self.photos:
            self.status_var.set("先添加 JPG / PNG 文件")
            return
        settings = self._read_settings()
        if settings is None:
            return

        try:
            self.plan = plan_outputs(
                self.photos, settings.template, settings.start_index,
                settings.sort_mode, settings.out_dir, settings.out_format,
                settings.overwrite)
        except Exception as exc:                            # noqa: BLE001
            messagebox.showerror("预览失败", str(exc))
            return

        self._refresh_rows()
        ready, bad = plan_counts(self.plan)
        text = f"{len(self.plan)} 个文件：{ready} 个可以执行"
        if bad:
            text += f"，{bad} 个有问题（红色行）"
        existing = sum(
            1 for item in self.plan if item.ok and item.target.exists())
        if settings.overwrite and existing:
            text += f"；将覆盖 {existing} 个已有文件"
        self.status_var.set(text)

        first_problem = next(
            (item for item in self.plan if not item.ok), None)
        if first_problem is not None:
            tree_id = str(first_problem.photo.path)
            self.tree.selection_set(tree_id)
            self.tree.see(tree_id)

    # ------------------------------------------------------------ 执行

    def execute(self) -> None:
        if self.busy:
            return
        if not self.photos:
            self.status_var.set("先添加 JPG / PNG 文件")
            return
        settings = self._read_settings()
        if settings is None:
            return

        try:
            plan = plan_outputs(
                self.photos, settings.template, settings.start_index,
                settings.sort_mode, settings.out_dir, settings.out_format,
                settings.overwrite)
        except Exception as exc:                            # noqa: BLE001
            messagebox.showerror("无法执行", str(exc))
            return

        self.plan = plan
        self._refresh_rows()
        problems = [item for item in plan if not item.ok]
        if problems:
            self._show_plan_errors(problems)
            return

        # 输出位置留空时，PDF 默认放到第一张图所在 handled 文件夹
        if (settings.pdf_enabled and settings.pdf_path is None
                and plan):
            settings = replace(
                settings,
                pdf_path=plan[0].target.parent / "album.pdf")

        pdf_exists = False
        if settings.pdf_enabled and settings.pdf_path is not None:
            pdf_key = path_key(settings.pdf_path)
            if any(path_key(item.target) == pdf_key for item in plan):
                messagebox.showerror(
                    "PDF 路径有误", "PDF 路径与某张输出图片相同，请换一个路径")
                return
            if any(path_key(photo.path) == pdf_key for photo in self.photos):
                messagebox.showerror(
                    "PDF 路径有误", "PDF 路径与某张源图片相同，会覆盖原图，"
                    "请换一个路径")
                return
            pdf_exists = settings.pdf_path.exists()

        existing = [item for item in plan if item.target.exists()]
        if existing or pdf_exists:
            parts = []
            if existing:
                parts.append(f"{len(existing)} 个输出文件已存在")
            if pdf_exists:
                parts.append("PDF 文件已存在")
            if not messagebox.askyesno(
                "确认覆盖",
                "，".join(parts) + "，继续会覆盖它们。\n是否继续？",
            ):
                return

        self._start_job(plan, settings)

    def _show_plan_errors(self, problems: list[PlanItem]) -> None:
        lines = []
        for item in problems[:8]:
            detail = item.status_label
            if item.message:
                detail += f"：{item.message}"
            lines.append(f"{item.photo.path.name} → {detail}")
        if len(problems) > 8:
            lines.append(f"……另有 {len(problems) - 8} 个文件")
        messagebox.showerror(
            "无法执行",
            "以下文件有问题：请修改模板或输出目录；"
            "如果只是同名文件，可勾选“覆盖同名文件”。\n\n"
            + "\n".join(lines),
        )
        first = problems[0]
        tree_id = str(first.photo.path)
        self.tree.selection_set(tree_id)
        self.tree.see(tree_id)
        ready, _bad = plan_counts(self.plan or [])
        self.status_var.set(
            f"{len(problems)} 个文件有问题，{ready} 个可以执行")

    def _start_job(self, plan: list[PlanItem], settings: RunSettings) -> None:
        self._set_busy(True)
        self.cancel_event = threading.Event()
        self.progress.configure(
            maximum=max(1, len(plan)), value=0)
        self.status_var.set(f"开始处理：0/{len(plan)}")
        threading.Thread(
            target=self._run_worker,
            args=(list(plan), settings, self.cancel_event),
            daemon=True,
        ).start()

    @staticmethod
    def _process_item(item: PlanItem, settings: RunSettings) -> Path:
        """线程池里的单张处理入口；不碰 Tk，只做文件处理。"""
        return process_photo(
            item.photo, item.target, settings.spec,
            settings.quality, settings.out_format)

    def _run_worker(
        self,
        plan: list[PlanItem],
        settings: RunSettings,
        cancel: threading.Event,
    ) -> None:
        total = len(plan)
        # 按 plan 下标回填结果，保证 PDF 页序与预览顺序一致
        produced: list[Path | None] = [None] * total
        failures: list[dict[str, str]] = []
        completed = 0
        lock = threading.Lock()
        work: queue.Queue[tuple[int, PlanItem]] = queue.Queue()
        for index, item in enumerate(plan):
            work.put((index, item))

        def worker() -> None:
            nonlocal completed
            try:
                while not cancel.is_set():
                    try:
                        index, item = work.get_nowait()
                    except queue.Empty:
                        return

                    try:
                        path = self._process_item(item, settings)
                    except Exception as exc:                # noqa: BLE001
                        with lock:
                            failures.append({
                                "path": str(item.photo.path),
                                "error": str(exc),
                            })
                    else:
                        # 不同下标互不重叠，列表写入不需要加锁
                        produced[index] = path

                    # 计数、事件入队放在同一把锁里，保证进度不会倒退
                    with lock:
                        completed += 1
                        done = completed
                        self.events.put((
                            "job_progress", done, total,
                            f"{done}/{total}  {item.photo.path.name}",
                        ))
            except Exception as exc:                        # noqa: BLE001
                with lock:
                    failures.append({
                        "path": "<线程>", "error": str(exc)})

        try:
            workers = [
                threading.Thread(
                    target=worker,
                    name=f"imgtoolbox-process-{number}",
                    daemon=True,
                )
                for number in range(min(PROCESS_WORKERS, max(1, total)))
            ]
            for thread in workers:
                thread.start()
            for thread in workers:
                thread.join()

            produced_paths = [
                path for path in produced if path is not None]
            canceled = cancel.is_set()
            pdf_path: str | None = None
            pdf_error: str | None = None
            if (settings.pdf_enabled and settings.pdf_path is not None
                    and produced_paths and not canceled):
                self.events.put(("status", "正在生成 PDF…"))
                try:
                    build_pdf(produced_paths, settings.pdf_path)
                    pdf_path = str(settings.pdf_path)
                except (ImageToolboxError, OSError, ValueError) as exc:
                    pdf_error = str(exc)

            self.events.put(("job_done", {
                "total": total,
                "done": len(produced_paths),
                "failures": failures,
                "canceled": canceled,
                "pdf_path": pdf_path,
                "pdf_error": pdf_error,
            }))
        except Exception as exc:                            # noqa: BLE001
            done = sum(path is not None for path in produced)
            self.events.put(("job_done", {
                "total": total,
                "done": done,
                "failures": failures + [{
                    "path": "<任务>", "error": str(exc)}],
                "canceled": cancel.is_set(),
                "pdf_path": None,
                "pdf_error": None,
            }))

    def _on_job_done(self, summary: dict) -> None:
        self.cancel_event = None
        self._set_busy(False)

        total = summary["total"]
        done = summary["done"]
        failures = summary["failures"]
        canceled = summary["canceled"]
        pdf_path = summary["pdf_path"]
        pdf_error = summary["pdf_error"]

        self.progress.configure(value=done if canceled else total)
        if canceled:
            text = f"已取消：完成 {done}/{total} 张"
        else:
            text = f"完成：{done}/{total} 张"
        if failures:
            text += f"，失败 {len(failures)} 张"
        if pdf_path:
            text += f"，PDF：{pdf_path}"
        elif pdf_error:
            text += "，PDF 生成失败"
        self.status_var.set(text)

        if failures:
            lines = [
                f"{Path(failure['path']).name}：{failure['error']}"
                for failure in failures[:8]
            ]
            if len(failures) > 8:
                lines.append(f"……另有 {len(failures) - 8} 个")
            messagebox.showwarning(
                "部分文件失败", "\n".join(lines))
        if pdf_error:
            messagebox.showerror("PDF 生成失败", pdf_error)

    def cancel(self) -> None:
        if self.cancel_event is not None and self.busy:
            self.cancel_event.set()
            self.status_var.set("正在取消…")
            self.cancel_button.configure(state="disabled")

    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        state = "disabled" if busy else "normal"
        for widget in self._busy_widgets:
            widget.configure(state=state)
        self.cancel_button.configure(state="normal" if busy else "disabled")

    def _reset_progress(self) -> None:
        self.progress.configure(maximum=1, value=0)

    # ------------------------------------------------------------ 参数

    def _read_settings(self) -> RunSettings | None:
        problems: list[str] = []

        template = self.template_var.get().strip()
        problems.extend(validate_template(template))

        try:
            start_index = int(self.start_var.get().strip())
        except ValueError:
            problems.append("起始序号必须是整数")
            start_index = 1
        if not 0 <= start_index <= 999_999:
            problems.append("起始序号必须在 0–999999 之间")

        sort_mode = SORT_CHOICES.get(self.sort_var.get(), "name")
        resize_mode = RESIZE_CHOICES.get(self.resize_mode_var.get(), "none")
        spec = ResizeSpec(resize_mode, self.resize_value_var.get().strip())
        resize_problem = validate_resize_spec(spec)
        if resize_problem:
            problems.append(resize_problem)

        raw_out = self.out_dir_var.get().strip()
        out_dir: Path | None = None
        if raw_out:
            out_dir = Path(raw_out).expanduser()
            if out_dir.exists() and not out_dir.is_dir():
                problems.append("输出路径是一个文件，不是文件夹")

        out_format = FORMAT_CHOICES.get(self.format_var.get(), "keep")
        quality = max(
            QUALITY_MIN,
            min(QUALITY_MAX, int(round(self.quality_var.get()))),
        )
        overwrite = self.overwrite_var.get()

        pdf_enabled = self.pdf_enabled_var.get()
        pdf_path: Path | None = None
        if pdf_enabled:
            raw_pdf = self.pdf_path_var.get().strip()
            if raw_pdf:
                pdf_path = Path(raw_pdf).expanduser()
                if pdf_path.suffix.lower() != ".pdf":
                    pdf_path = Path(str(pdf_path) + ".pdf")
                if pdf_path.exists() and pdf_path.is_dir():
                    problems.append("PDF 路径是一个文件夹")
            elif out_dir is not None:
                pdf_path = out_dir / "album.pdf"
            # out_dir 也为空时，等执行阶段算出输出位置后再定 PDF 路径

        if problems:
            messagebox.showerror("参数有误", "\n".join(problems))
            return None

        return RunSettings(
            template=template,
            start_index=start_index,
            sort_mode=sort_mode,
            spec=spec,
            out_dir=out_dir,
            out_format=out_format,
            quality=quality,
            overwrite=overwrite,
            pdf_enabled=pdf_enabled,
            pdf_path=pdf_path,
        )

    # ------------------------------------------------------------ 设置联动

    def _on_quality_changed(self, *_args: object) -> None:
        self.quality_value_var.set(str(int(round(self.quality_var.get()))))

    def _update_resize_hint(self, *_args: object) -> None:
        mode = RESIZE_CHOICES.get(self.resize_mode_var.get(), "none")
        hints = {
            "none": "不改变尺寸",
            "width": "目标宽度",
            "percent": "缩放百分比",
        }
        self.resize_hint_var.set(hints.get(mode, ""))

    # ------------------------------------------------------------ 对话框

    def browse_output(self) -> None:
        folder = filedialog.askdirectory(title="输出文件夹")
        if folder:
            self.out_dir_var.set(folder)

    def browse_pdf(self) -> None:
        path = filedialog.asksaveasfilename(
            title="保存 PDF", defaultextension=".pdf",
            filetypes=[("PDF", "*.pdf")])
        if path:
            self.pdf_path_var.set(path)
            self.pdf_enabled_var.set(True)

    def _on_close(self) -> None:
        if self.busy:
            if not messagebox.askyesno(
                "确认退出",
                "任务仍在进行，退出会中断，可能留下不完整的输出文件。\n"
                "确定退出？",
            ):
                return
            if self.cancel_event is not None:
                self.cancel_event.set()

        self._closed = True
        if self._poll_id is not None:
            try:
                self.root.after_cancel(self._poll_id)
            except tk.TclError:
                pass
        self.root.destroy()


def main() -> None:
    # 必须在创建任何窗口之前设置，否则 Windows 会把界面整体拉伸，文字发糊
    enable_high_dpi_awareness()
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
