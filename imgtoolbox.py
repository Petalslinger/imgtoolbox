#!/usr/bin/env python3
"""ImgToolbox —— 批量重命名 / 改分辨率 / 转格式 / 导出 PDF。

界面参考网页版：左栏是四个分区共用的文件池，负责勾选、排序和手动
调整顺序；右侧是四个互相独立的分区，参数互不影响。前三个分区可以
选择「原位复写」或「另存到文件夹」；原位复写执行前统一确认一次。

运行：  python imgtoolbox.py
依赖：  pip install -r requirements.txt

核心逻辑在 ``imgtoolbox_core.py``，本文件只负责界面与任务调度。
"""
from __future__ import annotations

import os
import queue
import sys
import threading
import time
import traceback
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, font as tkfont, messagebox, ttk
import tkinter as tk

from PIL import Image, ImageOps, ImageTk

from imgtoolbox_journal import UndoStore, format_size, undo_journal
from imgtoolbox_core import (
    FORMAT_EXTENSIONS,
    FORMAT_LABELS,
    QUALITY_DEFAULT,
    REASON_UPSCALE_BLOCKED,
    STATUS_SKIP,
    FormatSpec,
    ImageToolboxError,
    JobCancelled,
    Photo,
    PlanItem,
    RenameRule,
    ResizeSpec,
    build_pdf,
    collect_images,
    compute_target,
    default_pdf_path,
    execute_rename,
    path_key,
    plan_counts,
    plan_format,
    plan_pdf,
    plan_rename,
    plan_resize,
    process_photo,
    read_photo,
    sort_photos,
    split_trailing_digits,
    validate_format_spec,
    validate_rename_rule,
    validate_resize_spec,
)

IMAGE_FILETYPES = [
    ("图片", "*.jpg *.jpeg *.png *.webp"),
    ("所有文件", "*.*"),
]

# 图片解码/缩放/编码是 CPU 密集操作，Pillow 的 C 层会释放 GIL，
# 所以用线程池并行处理多张图片即可吃到多核。按要求固定 8 个。
PROCESS_WORKERS = 8

SORT_CHOICES = {
    "文件名（自然排序）": "name",
    "文件名（字典序）": "lex",
    "修改时间": "modified",
    "拍摄时间": "taken",
    "手动排序": "manual",
}

ORDER_CHOICES = {"升序": "asc", "降序": "desc"}

RESIZE_CHOICES = {
    "按宽度": "width",
    "按高度": "height",
    "按百分比": "percent",
}

RESIZE_PRESETS = (
    ("width", "1920"),
    ("width", "1280"),
    ("width", "1080"),
    ("width", "800"),
    ("width", "640"),
    ("percent", "50"),
    ("percent", "25"),
)

FORMAT_CHOICES = {
    "PNG": "png",
    "JPEG": "jpeg",
    "WebP": "webp",
}

TAB_IDS = ("rename", "resize", "format", "pdf")


TAB_HINTS = {
    "rename": "只改文件名，图片内容与格式不变",
    "resize": "只改尺寸，格式和文件名不变",
    "format": "只换图片编码，尺寸不变；后缀可选是否跟着换",
    "pdf": "把所有勾选的图按左栏顺序合并成一份 PDF",
}

RUN_LABELS = {
    "rename": "执行：重命名",
    "resize": "执行：改分辨率",
    "format": "执行：转格式",
    "pdf": "合并为 PDF",
}

JOB_LABELS = {
    "rename": "批量重命名",
    "resize": "改分辨率",
    "format": "转格式",
}


@dataclass(frozen=True)
class FileUpdate:
    """一次处理后文件的新状态；用来刷新文件池，不必重新读盘。"""

    old_path: str
    new_path: str
    width: int | None = None
    height: int | None = None
    image_format: str | None = None


class ProgressThrottle:
    """按时间间隔合并进度事件，避免大批量时把界面刷爆。"""

    def __init__(self, interval: float = 0.06) -> None:
        self.interval = interval
        self._last = 0.0

    def should_emit(self, done: int, total: int) -> bool:
        now = time.monotonic()
        if done >= total or now - self._last >= self.interval:
            self._last = now
            return True
        return False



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


def format_file_size(size: int) -> str:
    """把字节数格式化成 B / KB / MB，用于预览信息。"""
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    if size >= 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size} B"


def preview_position(
    mouse_x: int,
    mouse_y: int,
    width: int,
    height: int,
    screen_width: int,
    screen_height: int,
    gap: int = 12,
) -> tuple[int, int]:
    """预览窗口位置：优先鼠标右下方，越界时翻到左上并夹在屏幕内。"""
    x = mouse_x + gap
    y = mouse_y + gap
    if x + width > screen_width:
        x = mouse_x - width - gap
    if y + height > screen_height:
        y = mouse_y - height - gap
    x = max(0, min(x, screen_width - width))
    y = max(0, min(y, screen_height - height))
    return x, y


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.photos: list[Photo] = []
        self.selected: set[str] = set()
        self.plan: list[PlanItem] | None = None
        self.plan_tab: str | None = None
        self.plan_errors: list[str] = []
        self.pdf_target: Path | None = None

        self.busy = False
        self.cancel_event: threading.Event | None = None
        self.events: queue.Queue[tuple] = queue.Queue()
        self._closed = False
        self._building = True
        self._poll_id: str | None = None
        self._refresh_job: str | None = None
        self._busy_widgets: list[tk.Widget] = []

        # 双击预览：复用同一个 Toplevel，避免开一堆窗口
        self._preview_window: tk.Toplevel | None = None
        self._preview_token = 0
        self._preview_request: tuple[int, Photo, int, int, int, int] | None = None
        self._preview_decoding = False
        self._preview_decoded_token = -1
        self._preview_image: ImageTk.PhotoImage | None = None
        self._preview_label: ttk.Label | None = None
        self._preview_info_var: tk.StringVar | None = None

        # 最近一次可撤销的操作（原地处理产生）
        self._undo_journal = None

        # 手动排序：进入前记录自动排序方式，供“还原排序”恢复
        self._auto_sort_mode = "name"
        self._auto_sort_order = "asc"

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
            self._px(1280),
            max(self._px(800), screen_width - self._px(40)),
        )
        height = min(
            self._px(860),
            max(self._px(560), screen_height - self._px(100)),
        )
        root.geometry(f"{width}x{height}")
        root.minsize(
            min(self._px(900), width),
            min(self._px(620), height),
        )
        root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._init_vars()
        self._build_toolbar()
        self._build_body()
        self._build_bottom()
        self._bind_var_traces()

        self._building = False
        self._refresh_all()
        self._poll_id = root.after(80, self._poll_events)

    # ------------------------------------------------------------ 尺寸

    def _px(self, value: float) -> int:
        """把 96 DPI 下的设计像素换算成当前 DPI 的像素。"""
        return int(round(value * self.ui_scale))

    def _pad(self, *values: float) -> tuple[int, ...]:
        return tuple(self._px(value) for value in values)

    # ------------------------------------------------------------ 变量

    def _init_vars(self) -> None:
        # 文件池
        self.sort_var = tk.StringVar(value="文件名（自然排序）")
        self.order_var = tk.StringVar(value="升序")
        self.recursive_var = tk.BooleanVar(value=False)
        self.stat_var = tk.StringVar(value="共 0 张 · 已选 0")

        # 输出方式
        self.in_place_var = tk.BooleanVar(value=True)
        self.out_dir_var = tk.StringVar(value="")
        self.overwrite_var = tk.BooleanVar(value=False)
        # 撤销：原地处理前是否备份原文件（关掉就只能撤销改名）
        self.undo_backup_var = tk.BooleanVar(value=True)
        self.output_hint_var = tk.StringVar(value="")

        # 分区一：重命名
        self.replace_on_var = tk.BooleanVar(value=False)
        self.find_var = tk.StringVar(value="")
        self.replace_with_var = tk.StringVar(value="")
        self.regex_var = tk.BooleanVar(value=False)
        self.case_var = tk.BooleanVar(value=False)
        self.prefix_on_var = tk.BooleanVar(value=False)
        self.prefix_var = tk.StringVar(value="")
        self.number_on_var = tk.BooleanVar(value=False)
        self.number_start_var = tk.StringVar(value="1")
        self.number_step_var = tk.StringVar(value="1")
        self.number_pad_var = tk.StringVar(value="3")
        self.number_sep_var = tk.StringVar(value="_")
        self.number_pos_var = tk.StringVar(value="后缀")
        self.number_order_var = tk.StringVar(value="升序")
        self.custom_on_var = tk.BooleanVar(value=False)
        self.page_pad_var = tk.BooleanVar(value=False)
        self.folder_name_var = tk.BooleanVar(value=False)
        self.custom_hint_var = tk.StringVar(value="")

        # 分区二：改分辨率
        self.resize_mode_var = tk.StringVar(value="按宽度")
        self.resize_value_var = tk.StringVar(value="1920")
        self.resize_upscale_var = tk.BooleanVar(value=False)

        # 分区三：转格式
        self.format_var = tk.StringVar(value="JPEG")
        self.quality_var = tk.IntVar(value=QUALITY_DEFAULT)
        self.change_ext_var = tk.BooleanVar(value=True)

        # 分区四：导出 PDF
        self.pdf_uniform_var = tk.BooleanVar(value=True)
        self.pdf_jpeg_var = tk.BooleanVar(value=True)
        self.pdf_quality_var = tk.IntVar(value=QUALITY_DEFAULT)
        self.pdf_path_var = tk.StringVar(value="")

        self.tab_summary_vars = {
            tab: tk.StringVar(value="")
            for tab in TAB_IDS
        }
        self.tab_hint_var = tk.StringVar(value=TAB_HINTS["rename"])

    def _bind_var_traces(self) -> None:
        watched = (
            self.in_place_var, self.out_dir_var, self.overwrite_var,
            self.replace_on_var, self.find_var, self.replace_with_var,
            self.regex_var, self.case_var,
            self.prefix_on_var, self.prefix_var,
            self.number_on_var, self.number_start_var,
            self.number_step_var, self.number_pad_var,
            self.number_sep_var, self.number_pos_var,
            self.number_order_var, self.custom_on_var,
            self.page_pad_var, self.folder_name_var,
            self.resize_mode_var, self.resize_value_var,
            self.resize_upscale_var,
            self.format_var, self.quality_var, self.change_ext_var,
            self.pdf_uniform_var, self.pdf_jpeg_var,
            self.pdf_quality_var, self.pdf_path_var,
        )
        for variable in watched:
            variable.trace_add("write", self._on_settings_changed)

    def _on_settings_changed(self, *_args: object) -> None:
        self._update_dynamic_states()
        self._schedule_refresh()

    def _schedule_refresh(self, delay: int = 140) -> None:
        if self._building or self._closed:
            return
        if self._refresh_job is not None:
            try:
                self.root.after_cancel(self._refresh_job)
            except tk.TclError:
                pass
        self._refresh_job = self.root.after(delay, self._run_scheduled_refresh)

    def _run_scheduled_refresh(self) -> None:
        """定时器回调：执行完就把待执行标记清掉。"""
        self._refresh_job = None
        self._refresh_all()

    # ------------------------------------------------------------ 布局

    def _build_toolbar(self) -> None:
        bar = ttk.Frame(
            self.root, padding=self._pad(10, 8, 10, 2))
        bar.pack(side="top", fill="x")
        bar.columnconfigure(9, weight=1)

        buttons = [
            ("添加图片", self.add_files),
            ("添加文件夹", self.add_folder),
            ("移除选中", self.remove_selected),
            ("清空", self.clear),
        ]
        for index, (text, command) in enumerate(buttons):
            button = ttk.Button(bar, text=text, command=command)
            button.grid(
                row=0, column=index, padx=(0, self._px(8)),
                sticky="w")
            self._busy_widgets.append(button)

        recursive = ttk.Checkbutton(
            bar, text="包含子文件夹", variable=self.recursive_var)
        recursive.grid(row=0, column=4, padx=(self._px(4), self._px(12)))
        self._busy_widgets.append(recursive)

        ttk.Label(
            bar, textvariable=self.stat_var, foreground="#555",
        ).grid(row=0, column=10, sticky="e")

        line = ttk.Frame(
            self.root, padding=self._pad(10, 2, 10, 4))
        line.pack(side="top", fill="x")
        line.columnconfigure(10, weight=1)

        ttk.Label(line, text="排序").grid(row=0, column=0, sticky="w")
        sort_box = ttk.Combobox(
            line, textvariable=self.sort_var, state="readonly",
            values=tuple(SORT_CHOICES), width=18,
        )
        sort_box.grid(row=0, column=1, padx=(self._px(4), self._px(12)))
        sort_box.bind("<<ComboboxSelected>>", self._on_sort_changed)
        self._busy_widgets.append(sort_box)
        self.sort_box = sort_box

        ttk.Label(line, text="方向").grid(row=0, column=2, sticky="w")
        order_box = ttk.Combobox(
            line, textvariable=self.order_var, state="readonly",
            values=tuple(ORDER_CHOICES), width=6,
        )
        order_box.grid(row=0, column=3, padx=(self._px(4), self._px(12)))
        order_box.bind("<<ComboboxSelected>>", self._on_sort_changed)
        self._busy_widgets.append(order_box)
        self.order_box = order_box

        self.move_up_button = ttk.Button(
            line, text="上移", command=lambda: self._move_current(-1))
        self.move_up_button.grid(row=0, column=4, padx=(0, self._px(6)))
        self.move_down_button = ttk.Button(
            line, text="下移", command=lambda: self._move_current(1))
        self.move_down_button.grid(row=0, column=5, padx=(0, self._px(6)))
        self.reset_order_button = ttk.Button(
            line, text="还原排序", command=self._reset_order)
        self.reset_order_button.grid(row=0, column=6, padx=(0, self._px(12)))
        self._busy_widgets.extend([
            self.move_up_button, self.move_down_button,
            self.reset_order_button,
        ])

        select_buttons = (
            ("全选", lambda: self._set_all_selected(True)),
            ("全不选", lambda: self._set_all_selected(False)),
            ("反选", self._invert_selection),
        )
        for index, (text, command) in enumerate(select_buttons):
            button = ttk.Button(line, text=text, command=command)
            button.grid(row=0, column=7 + index, padx=(0, self._px(6)))
            self._busy_widgets.append(button)

    def _build_body(self) -> None:
        body = ttk.PanedWindow(self.root, orient="horizontal")
        body.pack(
            side="top", fill="both", expand=True,
            padx=self._px(10), pady=self._px(4))

        left = ttk.Frame(body)
        right = ttk.Frame(body)
        body.add(left, weight=11)
        body.add(right, weight=9)

        left.columnconfigure(0, weight=1)
        left.rowconfigure(0, weight=1)

        columns = ("pick", "file", "size", "result", "status")
        self.tree = ttk.Treeview(
            left, columns=columns, show="headings", selectmode="extended")
        for key, title, width, anchor, stretch in (
            ("pick", "✓", 38, "center", False),
            ("file", "源文件", 290, "w", True),
            ("size", "尺寸", 100, "w", False),
            ("result", "处理结果", 260, "w", True),
            ("status", "状态", 110, "w", False),
        ):
            self.tree.heading(key, text=title)
            self.tree.column(
                key, width=self._px(width), anchor=anchor, stretch=stretch)

        self.tree.tag_configure("ok", foreground="#166534")
        self.tree.tag_configure("skip", foreground="#6b7280")
        self.tree.tag_configure("bad", foreground="#b91c1c")
        self.tree.tag_configure("off", foreground="#9ca3af")

        self.tree.grid(row=0, column=0, sticky="nsew")
        self.tree.bind("<Button-1>", self._on_tree_click)
        self.tree.bind("<Double-1>", self._on_tree_double_click)
        self.tree.bind("<space>", self._on_tree_space)
        self.tree.bind("<<TreeviewSelect>>", self._show_selected_detail)
        self.tree.bind("<Delete>", lambda _event: self.remove_selected())
        self.tree.bind("<Alt-Up>", lambda _event: self._move_current(-1))
        self.tree.bind("<Alt-Down>", lambda _event: self._move_current(1))

        vertical = ttk.Scrollbar(
            left, orient="vertical", command=self.tree.yview)
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal = ttk.Scrollbar(
            left, orient="horizontal", command=self.tree.xview)
        horizontal.grid(row=1, column=0, sticky="ew")
        self.tree.configure(
            yscrollcommand=vertical.set, xscrollcommand=horizontal.set)

        self.detail_var = tk.StringVar(
            value="勾选左侧文件后，右侧四个分区分别显示处理结果；"
                  "双击某一行可预览图片")
        ttk.Label(
            left, textvariable=self.detail_var, foreground="#555",
            anchor="w", padding=self._pad(2, 6, 2, 2),
            wraplength=self._px(650),
        ).grid(row=2, column=0, columnspan=2, sticky="ew")

        self._build_settings(right)

    def _build_settings(self, parent: ttk.Frame) -> None:
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(0, weight=1)

        self.notebook = ttk.Notebook(parent)
        self.notebook.grid(row=0, column=0, sticky="nsew")
        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)

        self.tab_frames: dict[str, ttk.Frame] = {}
        self.tab_bodies: dict[str, ttk.Frame] = {}
        self.tab_canvases: dict[str, tk.Canvas] = {}
        for tab, title in (
            ("rename", "批量重命名"),
            ("resize", "改分辨率"),
            ("format", "转格式"),
            ("pdf", "导出 PDF"),
        ):
            frame = ttk.Frame(self.notebook)
            self.notebook.add(frame, text=title)
            self.tab_frames[tab] = frame
            body, canvas = self._make_scrollable_tab(frame)
            self.tab_bodies[tab] = body
            self.tab_canvases[tab] = canvas

        self._build_rename_tab(self.tab_bodies["rename"])
        self._build_resize_tab(self.tab_bodies["resize"])
        self._build_format_tab(self.tab_bodies["format"])
        self._build_pdf_tab(self.tab_bodies["pdf"])
        for tab, body in self.tab_bodies.items():
            self._bind_tab_wheel(body, self.tab_canvases[tab])

        ttk.Label(
            parent, textvariable=self.tab_hint_var, foreground="#666",
            wraplength=self._px(400),
        ).grid(row=1, column=0, sticky="w", pady=(self._px(6), 0))

    def _make_scrollable_tab(
        self, outer: ttk.Frame) -> tuple[ttk.Frame, tk.Canvas]:
        """把分区内容放进可竖向滚动的画布，窗口变矮时仍能看到全部设置。"""
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(0, weight=1)

        background = (
            self.style.lookup("TFrame", "background")
            or self.root.cget("background")
        )
        canvas = tk.Canvas(
            outer, highlightthickness=0, borderwidth=0,
            background=background,
        )
        canvas.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(
            outer, orient="vertical", command=canvas.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        canvas.configure(yscrollcommand=scrollbar.set)

        inner = ttk.Frame(canvas, padding=self._pad(10, 8))
        window = canvas.create_window((0, 0), window=inner, anchor="nw")

        def sync(_event: object = None) -> None:
            canvas.configure(scrollregion=canvas.bbox("all"))

        def resize(event: tk.Event) -> None:
            canvas.itemconfigure(window, width=event.width)
            sync()

        inner.bind("<Configure>", sync)
        canvas.bind("<Configure>", resize)
        canvas.bind(
            "<MouseWheel>",
            lambda event: self._scroll_tab(canvas, event))
        return inner, canvas

    def _bind_tab_wheel(self, widget: tk.Widget,
                        canvas: tk.Canvas) -> None:
        widget.bind(
            "<MouseWheel>",
            lambda event, c=canvas: self._scroll_tab(c, event),
            add="+",
        )
        for child in widget.winfo_children():
            if isinstance(
                child,
                (tk.Text, ttk.Combobox, ttk.Spinbox, ttk.Treeview),
            ):
                continue
            self._bind_tab_wheel(child, canvas)

    @staticmethod
    def _scroll_tab(canvas: tk.Canvas, event: tk.Event) -> None:
        try:
            canvas.yview_scroll(int(-event.delta / 120), "units")
        except (tk.TclError, ValueError):
            pass

    # ---------------------------------------------------------- 分区一

    def _build_rename_tab(self, f: ttk.Frame) -> None:
        self.rename_replace_widgets: list[tk.Widget] = []

        replace_box = ttk.LabelFrame(
            f, text="① 查找替换", padding=self._pad(8))
        replace_box.grid(row=0, column=0, sticky="ew")
        replace_box.columnconfigure(1, weight=1)
        replace_box.columnconfigure(3, weight=1)

        replace_check = ttk.Checkbutton(
            replace_box, text="启用查找替换", variable=self.replace_on_var,
        )
        replace_check.grid(row=0, column=0, columnspan=4, sticky="w")

        ttk.Label(replace_box, text="查找").grid(
            row=1, column=0, sticky="w", pady=(self._px(6), 0))
        find_entry = ttk.Entry(
            replace_box, textvariable=self.find_var,
        )
        find_entry.grid(row=1, column=1, sticky="ew",
                        padx=(self._px(6), self._px(12)),
                        pady=(self._px(6), 0))
        ttk.Label(replace_box, text="替换为").grid(
            row=1, column=2, sticky="w", pady=(self._px(6), 0))
        replace_entry = ttk.Entry(
            replace_box, textvariable=self.replace_with_var,
        )
        replace_entry.grid(row=1, column=3, sticky="ew",
                           padx=(self._px(6), 0),
                           pady=(self._px(6), 0))

        options = ttk.Frame(replace_box)
        options.grid(row=2, column=0, columnspan=4, sticky="w",
                     pady=(self._px(6), 0))
        regex_check = ttk.Checkbutton(
            options, text="按正则表达式", variable=self.regex_var,
        )
        regex_check.pack(side="left")
        case_check = ttk.Checkbutton(
            options, text="区分大小写", variable=self.case_var,
        )
        case_check.pack(side="left", padx=(self._px(14), 0))
        ttk.Label(
            options, text="替换串可用 \\1 引用分组",
            foreground="#777",
        ).pack(side="left", padx=(self._px(14), 0))

        self.rename_replace_widgets.extend([
            replace_check, find_entry, replace_entry,
            regex_check, case_check,
        ])

        prefix_box = ttk.LabelFrame(
            f, text="② 加前缀", padding=self._pad(8))
        prefix_box.grid(row=1, column=0, sticky="ew",
                        pady=(self._px(8), 0))
        prefix_box.columnconfigure(1, weight=1)
        self.prefix_box = prefix_box
        ttk.Checkbutton(
            prefix_box, text="启用前缀", variable=self.prefix_on_var,
        ).grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(prefix_box, text="前缀").grid(
            row=1, column=0, sticky="w", pady=(self._px(6), 0))
        ttk.Entry(
            prefix_box, textvariable=self.prefix_var,
        ).grid(row=1, column=1, sticky="ew",
               padx=(self._px(6), 0), pady=(self._px(6), 0))

        number_box = ttk.LabelFrame(
            f, text="③ 重新编号", padding=self._pad(8))
        number_box.grid(row=2, column=0, sticky="ew",
                        pady=(self._px(8), 0))
        self.number_box = number_box
        for column in (1, 3):
            number_box.columnconfigure(column, weight=1)

        ttk.Checkbutton(
            number_box, text="启用编号", variable=self.number_on_var,
        ).grid(row=0, column=0, columnspan=4, sticky="w")

        ttk.Label(number_box, text="起始值").grid(
            row=1, column=0, sticky="w", pady=(self._px(6), 0))
        ttk.Entry(
            number_box, textvariable=self.number_start_var, width=10,
        ).grid(row=1, column=1, sticky="w", padx=(self._px(6), self._px(12)),
               pady=(self._px(6), 0))
        ttk.Label(number_box, text="步长").grid(
            row=1, column=2, sticky="w", pady=(self._px(6), 0))
        ttk.Entry(
            number_box, textvariable=self.number_step_var, width=10,
        ).grid(row=1, column=3, sticky="w", padx=(self._px(6), 0),
               pady=(self._px(6), 0))

        ttk.Label(number_box, text="补零位数").grid(
            row=2, column=0, sticky="w", pady=(self._px(6), 0))
        ttk.Spinbox(
            number_box, from_=1, to=12, textvariable=self.number_pad_var,
            width=8,
        ).grid(row=2, column=1, sticky="w", padx=(self._px(6), self._px(12)),
               pady=(self._px(6), 0))
        ttk.Label(number_box, text="分隔符").grid(
            row=2, column=2, sticky="w", pady=(self._px(6), 0))
        ttk.Entry(
            number_box, textvariable=self.number_sep_var, width=10,
        ).grid(row=2, column=3, sticky="w", padx=(self._px(6), 0),
               pady=(self._px(6), 0))

        ttk.Label(number_box, text="编号位置").grid(
            row=3, column=0, sticky="w", pady=(self._px(6), 0))
        ttk.Combobox(
            number_box, textvariable=self.number_pos_var, state="readonly",
            values=("后缀", "前缀"), width=8,
        ).grid(row=3, column=1, sticky="w", padx=(self._px(6), self._px(12)),
               pady=(self._px(6), 0))
        ttk.Label(number_box, text="编号方向").grid(
            row=3, column=2, sticky="w", pady=(self._px(6), 0))
        ttk.Combobox(
            number_box, textvariable=self.number_order_var, state="readonly",
            values=("升序", "降序"), width=8,
        ).grid(row=3, column=3, sticky="w", padx=(self._px(6), 0),
               pady=(self._px(6), 0))

        self.number_preview_var = tk.StringVar(value="")
        ttk.Label(
            number_box, textvariable=self.number_preview_var,
            foreground="#777",
        ).grid(row=4, column=0, columnspan=4, sticky="w",
               pady=(self._px(6), 0))

        custom_box = ttk.LabelFrame(
            f, text="④ 自定义重命名 / 文件夹名 / 页码补零",
            padding=self._pad(6))
        custom_box.grid(row=3, column=0, sticky="ew",
                        pady=(self._px(6), 0))
        custom_box.columnconfigure(0, weight=1)

        self.custom_check = ttk.Checkbutton(
            custom_box,
            text="启用自定义重命名（不进行正则匹配，直接用下面的名字）",
            variable=self.custom_on_var,
            command=self._on_custom_mode_toggle,
        )
        self.custom_check.grid(
            row=0, column=0, columnspan=2, sticky="w")

        self.page_pad_check = ttk.Checkbutton(
            custom_box,
            text="页码补零（保留原页码，只把末尾 1–2 位补到 3 位）",
            variable=self.page_pad_var,
            command=self._on_page_pad_toggle,
        )
        self.page_pad_check.grid(
            row=1, column=0, columnspan=2, sticky="w",
            pady=(self._px(2), 0))

        self.folder_name_check = ttk.Checkbutton(
            custom_box,
            text="直接用所在文件夹名作为文件名（忽略原文件名）",
            variable=self.folder_name_var,
            command=self._on_folder_name_toggle,
        )
        self.folder_name_check.grid(
            row=2, column=0, columnspan=2, sticky="w",
            pady=(self._px(2), 0))

        self.custom_names_text = tk.Text(
            custom_box, height=3, width=34, wrap="none", undo=True,
            font=tkfont.nametofont("TkFixedFont"),
            relief="solid", borderwidth=1,
        )
        self.custom_names_text.grid(
            row=3, column=0, sticky="ew", pady=(self._px(4), 0))
        custom_scroll = ttk.Scrollbar(
            custom_box, orient="vertical",
            command=self.custom_names_text.yview)
        custom_scroll.grid(
            row=3, column=1, sticky="ns", pady=(self._px(4), 0))
        self.custom_names_text.configure(yscrollcommand=custom_scroll.set)
        self.custom_scroll = custom_scroll
        self.custom_names_text.edit_modified(False)
        self.custom_names_text.bind(
            "<<Modified>>", self._on_custom_text_modified)

        custom_buttons = ttk.Frame(custom_box)
        custom_buttons.grid(
            row=4, column=0, columnspan=2, sticky="w",
            pady=(self._px(4), 0))
        custom_button_map: dict[str, ttk.Button] = {}
        for index, (text, command) in enumerate((
            ("按原命名排序", self._sort_by_original_name),
            ("上移", lambda: self._move_current(-1)),
            ("下移", lambda: self._move_current(1)),
            ("连续编号", self._apply_sequential_numbering),
            ("填入原名", self._fill_custom_from_names),
            ("清空", self._clear_custom_names),
        )):
            button = ttk.Button(
                custom_buttons, text=text, command=command)
            button.grid(
                row=0 if index < 4 else 1,
                column=index if index < 4 else index - 4,
                sticky="w", padx=(0, self._px(4)), pady=(0, self._px(2)))
            custom_button_map[text] = button
        self.custom_fill_button = custom_button_map["填入原名"]
        self.custom_clear_button = custom_button_map["清空"]

        ttk.Label(
            custom_box, textvariable=self.custom_hint_var,
            foreground="#555", wraplength=self._px(390),
        ).grid(row=5, column=0, columnspan=2, sticky="w",
               pady=(self._px(4), 0))

        ttk.Label(
            f, textvariable=self.tab_summary_vars["rename"],
            foreground="#333", wraplength=self._px(400),
        ).grid(row=4, column=0, sticky="w", pady=(self._px(8), 0))

    # ---------------------------------------------------------- 分区二

    def _build_resize_tab(self, f: ttk.Frame) -> None:
        ttk.Label(f, text="缩放方式").grid(row=0, column=0, sticky="w")
        modes = ttk.Frame(f)
        modes.grid(row=1, column=0, sticky="w", pady=(self._px(4), 0))
        for index, (label, value) in enumerate(RESIZE_CHOICES.items()):
            ttk.Radiobutton(
                modes, text=label, value=label,
                variable=self.resize_mode_var,
            ).grid(row=0, column=index, padx=(0, self._px(14)))

        value_line = ttk.Frame(f)
        value_line.grid(row=2, column=0, sticky="w", pady=(self._px(10), 0))
        ttk.Label(value_line, text="数值").grid(row=0, column=0, sticky="w")
        ttk.Entry(
            value_line, textvariable=self.resize_value_var, width=12,
        ).grid(row=0, column=1, padx=(self._px(6), self._px(4)))
        self.resize_unit_var = tk.StringVar(value="px")
        ttk.Label(
            value_line, textvariable=self.resize_unit_var,
            foreground="#666",
        ).grid(row=0, column=2, sticky="w")

        presets = ttk.Frame(f)
        presets.grid(row=3, column=0, sticky="w", pady=(self._px(8), 0))
        for index, (mode, value) in enumerate(RESIZE_PRESETS):
            text = f"{value}%" if mode == "percent" else value
            button = ttk.Button(
                presets, text=text, width=6,
                command=lambda m=mode, v=value: self._set_resize_preset(m, v),
            )
            button.grid(row=0, column=index, padx=(0, self._px(4)))
            self._busy_widgets.append(button)

        ttk.Checkbutton(
            f, text="允许将小于目标的图片放大",
            variable=self.resize_upscale_var,
        ).grid(row=4, column=0, sticky="w", pady=(self._px(10), 0))

        ttk.Label(
            f, textvariable=self.tab_summary_vars["resize"],
            foreground="#333", wraplength=self._px(400),
        ).grid(row=5, column=0, sticky="w", pady=(self._px(10), 0))

    # ---------------------------------------------------------- 分区三

    def _build_format_tab(self, f: ttk.Frame) -> None:
        ttk.Label(f, text="输出格式").grid(row=0, column=0, sticky="w")
        formats = ttk.Frame(f)
        formats.grid(row=1, column=0, sticky="w", pady=(self._px(4), 0))
        for index, (label, value) in enumerate(FORMAT_CHOICES.items()):
            ttk.Radiobutton(
                formats, text=label, value=label,
                variable=self.format_var,
            ).grid(row=0, column=index, padx=(0, self._px(14)))

        quality_line = ttk.Frame(f)
        quality_line.grid(row=2, column=0, sticky="w", pady=(self._px(12), 0))
        ttk.Label(quality_line, text="质量").grid(row=0, column=0, sticky="w")
        self.quality_spin = ttk.Spinbox(
            quality_line, from_=1, to=100, width=6,
            textvariable=self.quality_var,
        )
        self.quality_spin.grid(row=0, column=1, padx=(self._px(6), self._px(4)))
        ttk.Label(quality_line, text="%").grid(row=0, column=2, sticky="w")
        self.quality_hint_var = tk.StringVar(value="推荐 85–95")
        ttk.Label(
            quality_line, textvariable=self.quality_hint_var,
            foreground="#777",
        ).grid(row=0, column=3, padx=(self._px(10), 0))

        ttk.Checkbutton(
            f, text="自动把后缀换成新格式（.jpg / .png / .webp）",
            variable=self.change_ext_var,
        ).grid(row=3, column=0, sticky="w", pady=(self._px(12), 0))

        ttk.Label(
            f, textvariable=self.tab_summary_vars["format"],
            foreground="#333", wraplength=self._px(400),
        ).grid(row=4, column=0, sticky="w", pady=(self._px(10), 0))

    # ---------------------------------------------------------- 分区四

    def _build_pdf_tab(self, f: ttk.Frame) -> None:
        ttk.Checkbutton(
            f, text="统一页面宽度：均按最宽一张的宽度等比缩放",
            variable=self.pdf_uniform_var,
        ).grid(row=0, column=0, sticky="w")

        compress_line = ttk.Frame(f)
        compress_line.grid(row=1, column=0, sticky="w",
                           pady=(self._px(6), 0))
        self.pdf_jpeg_check = ttk.Checkbutton(
            compress_line,
            text="PNG / WebP 统一转成 JPEG（体积通常更小，有损）",
            variable=self.pdf_jpeg_var,
        )
        self.pdf_jpeg_check.pack(side="left")
        ttk.Label(compress_line, text="质量").pack(
            side="left", padx=(self._px(10), self._px(4)))
        self.pdf_quality_spin = ttk.Spinbox(
            compress_line, from_=60, to=100,
            textvariable=self.pdf_quality_var, width=5,
        )
        self.pdf_quality_spin.pack(side="left")
        ttk.Label(compress_line, text="（60–100）").pack(
            side="left", padx=(self._px(4), 0))

        ttk.Label(
            f,
            text="一图一页，页面尺寸默认 = 图片像素尺寸（1 px = 1 pt）；"
                 "页序 = 左栏顺序。导出的是当前磁盘上的原图，"
                 "不受另外三个分区设置影响。\n"
                 "默认把 PNG / WebP 转成 JPEG 再嵌入：体积通常更小、"
                 "画质有损，透明区域会填白；JPEG 原样嵌入。"
                 "取消勾选才保留 PNG / WebP 的无损写入。",
            foreground="#666", wraplength=self._px(400),
        ).grid(row=2, column=0, sticky="w", pady=(self._px(6), self._px(10)))

        ttk.Label(f, text="输出 PDF").grid(row=3, column=0, sticky="w")
        path_line = ttk.Frame(f)
        path_line.grid(row=4, column=0, sticky="ew")
        path_line.columnconfigure(0, weight=1)
        ttk.Entry(
            path_line, textvariable=self.pdf_path_var,
        ).grid(row=0, column=0, sticky="ew")
        browse = ttk.Button(
            path_line, text="浏览", command=self.browse_pdf)
        browse.grid(row=0, column=1, padx=(self._px(6), 0))
        self._busy_widgets.append(browse)

        ttk.Label(
            f,
            text="留空 = 第一张图片所在文件夹下的 <文件夹名>.pdf"
                 "（已存在需勾选“覆盖同名文件”）",
            foreground="#777", wraplength=self._px(400),
        ).grid(row=5, column=0, sticky="w", pady=(self._px(4), 0))

        ttk.Label(
            f, textvariable=self.tab_summary_vars["pdf"],
            foreground="#333", wraplength=self._px(400),
        ).grid(row=6, column=0, sticky="w", pady=(self._px(12), 0))

    # ------------------------------------------------------------ 底栏

    def _build_bottom(self) -> None:
        bar = ttk.Frame(
            self.root, padding=self._pad(10, 4, 10, 8))
        bar.pack(side="bottom", fill="x")
        bar.columnconfigure(0, weight=1)

        self.status_var = tk.StringVar(
            value="四个分区共用左侧文件池；前三个分区可选择原位复写或另存副本")
        ttk.Label(bar, textvariable=self.status_var).grid(
            row=0, column=0, sticky="w")

        self.progress = ttk.Progressbar(
            bar, length=self._px(190), mode="determinate")
        self.progress.grid(
            row=0, column=1, padx=(self._px(10), self._px(8)))

        self.cancel_button = ttk.Button(
            bar, text="取消", command=self.cancel, state="disabled")
        self.cancel_button.grid(row=0, column=2)

        self.preview_button = ttk.Button(
            bar, text="预览", command=self.preview)
        self.preview_button.grid(
            row=0, column=3, padx=(self._px(8), 0))

        self.execute_button = ttk.Button(
            bar, text=RUN_LABELS["rename"], command=self.execute)
        self.execute_button.grid(
            row=0, column=4, padx=(self._px(8), 0))

        self.output_frame = ttk.Frame(bar)
        self.output_frame.grid(
            row=1, column=0, columnspan=5, sticky="ew",
            pady=(self._px(6), 0))
        self.output_frame.columnconfigure(4, weight=1)

        self.output_mode_label = ttk.Label(
            self.output_frame, text="输出方式")
        self.output_mode_label.grid(row=0, column=0, sticky="w")
        self.in_place_radio = ttk.Radiobutton(
            self.output_frame, text="原位复写（覆盖源文件）",
            value=True, variable=self.in_place_var)
        self.in_place_radio.grid(row=0, column=1, padx=(self._px(8), 0))
        self.copy_radio = ttk.Radiobutton(
            self.output_frame, text="另存到文件夹",
            value=False, variable=self.in_place_var)
        self.copy_radio.grid(row=0, column=2, padx=(self._px(8), self._px(10)))

        self.out_dir_entry = ttk.Entry(
            self.output_frame, textvariable=self.out_dir_var)
        self.out_dir_entry.grid(row=0, column=3, columnspan=2, sticky="ew")
        self.browse_out_button = ttk.Button(
            self.output_frame, text="浏览", command=self.browse_output)
        self.browse_out_button.grid(
            row=0, column=5, padx=(self._px(6), self._px(10)))
        self.overwrite_check = ttk.Checkbutton(
            self.output_frame, text="覆盖同名文件",
            variable=self.overwrite_var)
        self.overwrite_check.grid(row=0, column=6, sticky="w")

        self.undo_backup_check = ttk.Checkbutton(
            self.output_frame, text="保留备份以便撤销",
            variable=self.undo_backup_var)
        self.undo_backup_check.grid(
            row=0, column=7, sticky="w", padx=(self._px(12), 0))

        self.undo_button = ttk.Button(
            self.output_frame, text="撤销上次操作",
            command=self.undo_last, state="disabled")
        self.undo_button.grid(
            row=0, column=8, sticky="w", padx=(self._px(8), 0))

        ttk.Label(
            self.output_frame,
            textvariable=self.output_hint_var,
            foreground="#777",
        ).grid(row=1, column=0, columnspan=9, sticky="w",
               pady=(self._px(4), 0))

        self._busy_widgets.extend([
            self.in_place_radio, self.copy_radio,
            self.out_dir_entry, self.browse_out_button,
            self.overwrite_check, self.undo_backup_check,
            self.preview_button, self.execute_button,
        ])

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
                # 任务进行中快速刷新，空闲时放慢轮询，别让程序一直空转
                interval = 80 if self.busy else 250
                self._poll_id = self.root.after(interval, self._poll_events)

    def _wake_poller(self) -> None:
        """把事件轮询提速：预览或任务开始时立刻处理队列。"""
        if self._closed or self._poll_id is None:
            return
        try:
            self.root.after_cancel(self._poll_id)
        except tk.TclError:
            pass
        self._poll_id = self.root.after(40, self._poll_events)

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
        elif kind == "undo_done":
            self._on_undo_done(event[1])
        elif kind == "preview_ready":
            self._on_preview_ready(event[1], event[2])
        elif kind == "preview_error":
            self._on_preview_error(event[1], event[2], event[3])

    # ------------------------------------------------------------ 扫描/合并

    def _current_tab(self) -> str:
        try:
            index = self.notebook.index(self.notebook.select())
        except tk.TclError:
            return "rename"
        if 0 <= index < len(TAB_IDS):
            return TAB_IDS[index]
        return "rename"

    def _on_tab_changed(self, _event: object = None) -> None:
        if self._building or self._closed:
            return
        self._refresh_all()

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
        recursive = self.recursive_var.get()
        threading.Thread(
            target=self._scan_worker,
            args=(paths, recursive, self.cancel_event),
            daemon=True,
        ).start()

    def _scan_worker(
        self,
        paths: list[Path],
        recursive: bool,
        cancel: threading.Event,
    ) -> None:
        photos: list[Photo] = []
        skipped = 0
        try:
            found = collect_images(
                paths, recursive=recursive, should_stop=cancel.is_set)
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
        self._refresh_all()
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
            self.selected.add(key)
            added += 1
        if added:
            self.plan = None
            self._apply_sort()
        return added

    def remove_selected(self) -> None:
        if self.busy:
            return
        selected = set(self.tree.selection())
        if not selected:
            self.status_var.set("先在列表里选中要移除的文件")
            return
        before = len(self.photos)
        removed_keys = {path_key(tree_id) for tree_id in selected}
        self.photos = [
            photo for photo in self.photos
            if path_key(photo.path) not in removed_keys
        ]
        self.selected -= removed_keys
        removed = before - len(self.photos)
        if not removed:
            return
        self.plan = None
        self.detail_var.set("")
        self._refresh_all()
        self.status_var.set(
            f"已从列表移除 {removed} 个文件（共 {len(self.photos)} 个），"
            "磁盘文件未删除")

    def clear(self) -> None:
        if self.busy:
            return
        if self.photos and not messagebox.askyesno(
                "清空文件池", "清空文件池？四个分区的设置都会保留。"):
            return
        self.photos.clear()
        self.selected.clear()
        self.plan = None
        self.detail_var.set("")
        self.sort_var.set("文件名（自然排序）")
        self.order_var.set("升序")
        self._auto_sort_mode = "name"
        self._auto_sort_order = "asc"
        self._reset_progress()
        self._refresh_all()
        self.status_var.set("已清空文件池")

    # ------------------------------------------------------------ 勾选/排序

    def _set_all_selected(self, selected: bool) -> None:
        if self.busy:
            return
        if selected:
            self.selected = {path_key(photo.path) for photo in self.photos}
        else:
            self.selected.clear()
        self._refresh_all()

    def _invert_selection(self) -> None:
        if self.busy:
            return
        self.selected = {
            path_key(photo.path) for photo in self.photos
            if path_key(photo.path) not in self.selected
        }
        self._refresh_all()

    def _toggle_row(self, tree_id: str) -> None:
        if self.busy:
            return
        key = path_key(tree_id)
        if key in self.selected:
            self.selected.discard(key)
        else:
            self.selected.add(key)
        self._refresh_all()

    def _on_tree_click(self, event: tk.Event) -> str | None:
        region = self.tree.identify("region", event.x, event.y)
        column = self.tree.identify_column(event.x)
        row = self.tree.identify_row(event.y)
        if region == "cell" and column == "#1" and row:
            self._toggle_row(row)
            return "break"
        return None

    def _on_tree_double_click(self, event: tk.Event) -> None:
        region = self.tree.identify("region", event.x, event.y)
        if region not in ("cell", "tree"):
            return
        # 勾选列的双击留给勾选操作，其余列双击打开预览
        if self.tree.identify_column(event.x) == "#1":
            return
        row = self.tree.identify_row(event.y)
        if not row:
            return
        photo = next(
            (candidate for candidate in self.photos
             if path_key(candidate.path) == path_key(row)),
            None,
        )
        if photo is None:
            return
        self.tree.selection_set(row)
        self.tree.focus(row)
        self._show_preview(
            photo,
            getattr(event, "x_root", None),
            getattr(event, "y_root", None),
        )

    def _show_preview(
        self,
        photo: Photo,
        screen_x: int | None = None,
        screen_y: int | None = None,
    ) -> None:
        """请求预览：解码放到后台线程，大图也不会卡住界面。"""
        if screen_x is None or screen_y is None:
            screen_x = self.root.winfo_pointerx()
            screen_y = self.root.winfo_pointery()
        max_width = max(
            self._px(320),
            min(self._px(1000),
                self.root.winfo_screenwidth() - self._px(80)))
        max_height = max(
            self._px(240),
            min(self._px(760),
                self.root.winfo_screenheight() - self._px(140)))

        self._preview_token += 1
        token = self._preview_token
        self._preview_request = (
            token, photo, screen_x, screen_y, max_width, max_height)
        self._wake_poller()
        self._start_preview_decode(token, photo, max_width, max_height)

    def _start_preview_decode(
        self,
        token: int,
        photo: Photo,
        max_width: int,
        max_height: int,
    ) -> None:
        """同一时间只解码一张，连续双击时不会占太多内存。"""
        if self._preview_decoding:
            return
        self._preview_decoding = True
        threading.Thread(
            target=self._preview_worker,
            args=(token, photo, max_width, max_height),
            daemon=True,
        ).start()

    def _maybe_start_next_decode(self) -> None:
        """当前解码结束后，如果还有更新的请求就接着解码。"""
        request = self._preview_request
        if request is None or self._preview_decoding:
            return
        token, photo, _x, _y, max_width, max_height = request
        if token == self._preview_decoded_token:
            return
        self._start_preview_decode(token, photo, max_width, max_height)

    def _preview_worker(
        self,
        token: int,
        photo: Photo,
        max_width: int,
        max_height: int,
    ) -> None:
        """后台线程里解码并缩略，结果交给主线程显示。"""
        try:
            with Image.open(photo.path) as source:
                if source.format == "JPEG":
                    # 大图先让 JPEG 解码器按比例降采样，预览更快
                    source.draft("RGB", (max_width, max_height))
                image = ImageOps.exif_transpose(source)
                image.thumbnail(
                    (max_width, max_height), Image.Resampling.LANCZOS)
                if image.mode not in ("RGB", "RGBA"):
                    has_alpha = (
                        "A" in image.getbands()
                        or "transparency" in image.info)
                    image = image.convert(
                        "RGBA" if has_alpha else "RGB")
                image.load()
        except (OSError, ValueError) as exc:
            self.events.put(("preview_error", token, photo, str(exc)))
            return
        self.events.put(("preview_ready", token, image))

    def _on_preview_ready(self, token: int, image: Image.Image) -> None:
        self._preview_decoding = False
        self._preview_decoded_token = token
        request = self._preview_request
        if request is not None and request[0] == token:
            _token, photo, screen_x, screen_y, _w, _h = request
            try:
                preview = ImageTk.PhotoImage(image)
            except tk.TclError:
                preview = None
            if preview is not None:
                self._present_preview(preview, photo, screen_x, screen_y)
        self._maybe_start_next_decode()

    def _on_preview_error(
        self, token: int, photo: Photo, error: str
    ) -> None:
        self._preview_decoding = False
        self._preview_decoded_token = token
        request = self._preview_request
        if request is not None and request[0] == token:
            messagebox.showerror("无法预览", f"{photo.path.name}\n{error}")
        self._maybe_start_next_decode()

    def _present_preview(
        self,
        preview: ImageTk.PhotoImage,
        photo: Photo,
        screen_x: int,
        screen_y: int,
    ) -> None:
        alive = False
        if self._preview_window is not None:
            try:
                alive = bool(self._preview_window.winfo_exists())
            except tk.TclError:
                alive = False
        if not alive:
            self._preview_window = None

        created = False
        if self._preview_window is None:
            window = tk.Toplevel(self.root)
            window.withdraw()
            self._preview_window = window
            window.title("图片预览")
            window.transient(self.root)
            window.protocol("WM_DELETE_WINDOW", self._close_preview)
            window.bind("<Escape>", lambda _event: self._close_preview())
            self._preview_label = ttk.Label(window)
            self._preview_label.pack(
                padx=self._px(8), pady=(self._px(8), self._px(4)))
            self._preview_info_var = tk.StringVar(value="")
            ttk.Label(
                window, textvariable=self._preview_info_var,
                foreground="#555",
            ).pack(padx=self._px(8), pady=(0, self._px(4)))
            ttk.Button(
                window, text="关闭", command=self._close_preview,
            ).pack(pady=(0, self._px(8)))
            created = True

        self._preview_image = preview
        if self._preview_label is not None:
            self._preview_label.configure(image=preview)
        try:
            size_bytes = photo.path.stat().st_size
        except OSError:
            size_bytes = 0
        size_text = (
            f"{photo.width}×{photo.height}"
            if photo.width > 0 and photo.height > 0 else "无法读取")
        if self._preview_info_var is not None:
            self._preview_info_var.set(
                f"{photo.path.name}   {size_text}   "
                f"{format_file_size(size_bytes)}")
        window = self._preview_window
        if window is None:
            return
        window.title(f"图片预览 - {photo.path.name}")
        if created:
            # 图片设置好之后再算尺寸，避免按空标签定位、随后又被撑出屏幕
            window.update_idletasks()
            x, y = preview_position(
                screen_x,
                screen_y,
                window.winfo_reqwidth(),
                window.winfo_reqheight(),
                self.root.winfo_screenwidth(),
                self.root.winfo_screenheight(),
                self._px(12),
            )
            window.geometry(f"+{x}+{y}")
        window.deiconify()
        window.lift()

    def _close_preview(self) -> None:
        window = self._preview_window
        self._preview_window = None
        self._preview_image = None
        # 作废还没显示的预览请求，避免关掉窗口后它又弹出来
        self._preview_token += 1
        self._preview_request = None
        if window is not None:
            try:
                window.destroy()
            except tk.TclError:
                pass

    def _on_tree_space(self, _event: tk.Event) -> str:
        if self.busy:
            return "break"
        keys = {path_key(tree_id) for tree_id in self.tree.selection()}
        if not keys:
            return "break"
        for key in keys:
            if key in self.selected:
                self.selected.discard(key)
            else:
                self.selected.add(key)
        self._refresh_all()
        return "break"

    def _selected_photos(self) -> list[Photo]:
        return [
            photo for photo in self.photos
            if path_key(photo.path) in self.selected
        ]

    def _apply_sort(self) -> None:
        if self.sort_var.get() == "手动排序":
            return
        mode = SORT_CHOICES.get(self.sort_var.get(), "name")
        descending = ORDER_CHOICES.get(self.order_var.get(), "asc") == "desc"
        self.photos = sort_photos(self.photos, mode, descending)

    def _on_sort_changed(self, _event: object = None) -> None:
        if self.busy:
            return
        if self.sort_var.get() == "手动排序":
            self._enter_manual()
        else:
            self._auto_sort_mode = SORT_CHOICES.get(
                self.sort_var.get(), "name")
            self._auto_sort_order = ORDER_CHOICES.get(
                self.order_var.get(), "asc")
            self._apply_sort()
        self._refresh_all()

    def _enter_manual(self) -> None:
        if self.sort_var.get() == "手动排序":
            return
        self._auto_sort_mode = SORT_CHOICES.get(self.sort_var.get(), "name")
        self._auto_sort_order = ORDER_CHOICES.get(
            self.order_var.get(), "asc")
        self.sort_var.set("手动排序")
        self.status_var.set(
            "已切换到手动排序：用上移/下移或 Alt+↑/↓ 调整，"
            "排序下拉可切回自动排序")

    def _move_current(self, delta: int) -> None:
        if self.busy or not self.photos:
            return
        focus = self.tree.focus()
        if not focus:
            selection = self.tree.selection()
            focus = selection[0] if selection else ""
        if not focus:
            self.status_var.set("先点选一行，再上移/下移")
            return
        key = path_key(focus)
        index = next(
            (i for i, photo in enumerate(self.photos)
             if path_key(photo.path) == key),
            None,
        )
        if index is None:
            return
        target = index + delta
        if target < 0 or target >= len(self.photos):
            return
        if self.sort_var.get() != "手动排序":
            self._enter_manual()
            # 进入手动排序后位置不变，按当前下标继续移动
        photo = self.photos.pop(index)
        self.photos.insert(target, photo)
        self._refresh_all()
        try:
            self.tree.selection_set(focus)
            self.tree.focus(focus)
            self.tree.see(focus)
        except tk.TclError:
            pass

    def _reset_order(self) -> None:
        if self.busy:
            return
        mode = self._auto_sort_mode
        order = self._auto_sort_order
        self.sort_var.set(mode)
        self.order_var.set(order)
        self._apply_sort()
        self._refresh_all()
        self.status_var.set("已恢复自动排序")

    # ---------------------------------------------------- 自定义重命名辅助

    def _custom_name_lines(self) -> list[str]:
        if not hasattr(self, "custom_names_text"):
            return []
        raw = self.custom_names_text.get("1.0", "end-1c")
        return [line.strip() for line in raw.splitlines() if line.strip()]

    def _on_custom_text_modified(self, _event: object = None) -> None:
        if self._building:
            return
        try:
            if not self.custom_names_text.edit_modified():
                return
            self.custom_names_text.edit_modified(False)
        except tk.TclError:
            return
        self._schedule_refresh()

    def _sort_by_original_name(self) -> None:
        if self.busy:
            return
        if not self.photos:
            self.status_var.set("先添加图片，再按原命名排序")
            return
        # 先按原文件名自然升序排好，再切到手动排序，让上移/下移立即可用。
        self.sort_var.set("文件名（自然排序）")
        self.order_var.set("升序")
        self._apply_sort()
        self._enter_manual()
        self._refresh_all()
        if self.page_pad_var.get():
            self.status_var.set(
                "已按原文件名升序排序并进入手动排序；"
                "页码补零仍按每张图自己的名字处理")
        elif self.folder_name_var.get():
            self.status_var.set(
                "已按原文件名升序排序并进入手动排序；"
                "文件夹名命名不受顺序影响")
        else:
            self.status_var.set(
                "已按原文件名升序排序并进入手动排序；上移/下移后，"
                "自定义名称仍按当前顺序逐行对应")

    def _on_custom_mode_toggle(self) -> None:
        if self.custom_on_var.get():
            if self.page_pad_var.get():
                self.page_pad_var.set(False)
            if self.folder_name_var.get():
                self.folder_name_var.set(False)

    def _on_page_pad_toggle(self) -> None:
        if self.page_pad_var.get():
            if self.custom_on_var.get():
                self.custom_on_var.set(False)
            if self.folder_name_var.get():
                self.folder_name_var.set(False)

    def _on_folder_name_toggle(self) -> None:
        if self.folder_name_var.get():
            if self.custom_on_var.get():
                self.custom_on_var.set(False)
            if self.page_pad_var.get():
                self.page_pad_var.set(False)

    def _apply_sequential_numbering(self) -> None:
        """按原文件名排序，用共同前缀 + 3 位连续编号强制改名。"""
        if self.busy:
            return
        if not self._selected_photos():
            self.status_var.set("先在左侧勾选要处理的图片")
            return

        self.page_pad_var.set(False)
        self.folder_name_var.set(False)
        self.sort_var.set("文件名（自然排序）")
        self.order_var.set("升序")
        self._apply_sort()
        self._enter_manual()

        photos = self._selected_photos()
        if not photos:
            return
        bases = [
            split_trailing_digits(photo.path.stem)[0]
            for photo in photos
        ]
        prefix = os.path.commonprefix(bases) if bases else ""
        fallback = not prefix
        if fallback:
            prefix = "图片"

        _first_prefix, first_digits = split_trailing_digits(
            photos[0].path.stem)
        start = int(first_digits) if first_digits else 1

        self.custom_names_text.configure(state="normal")
        self.custom_names_text.delete("1.0", "end")
        self.custom_names_text.insert("1.0", prefix)
        self.custom_names_text.edit_modified(False)
        self.custom_on_var.set(True)
        self.number_on_var.set(True)
        self.number_start_var.set(str(start))
        self.number_step_var.set("1")
        self.number_pad_var.set("3")
        self.number_sep_var.set("")
        self.number_pos_var.set("后缀")
        self.number_order_var.set("升序")
        self._refresh_all()

        text = (
            f"已按原文件名排序：统一前缀「{prefix}」+ 3 位编号"
            f"（从 {start} 开始）；可用上移/下移调整顺序")
        if fallback:
            text += "。未找到共同前缀，已用「图片」作基础名，可直接修改"
        self.status_var.set(text)

    def _fill_custom_from_names(self) -> None:
        if self.busy:
            return
        photos = self._selected_photos()
        if not photos:
            self.status_var.set("先在左侧勾选要处理的图片")
            return
        self.page_pad_var.set(False)
        self.folder_name_var.set(False)
        self.custom_names_text.configure(state="normal")
        text = "\n".join(photo.path.stem for photo in photos)
        self.custom_names_text.delete("1.0", "end")
        self.custom_names_text.insert("1.0", text)
        self.custom_names_text.edit_modified(False)
        self.custom_on_var.set(True)
        self._schedule_refresh()
        self.status_var.set(
            f"已填入 {len(photos)} 个原名（不含后缀），可直接修改")

    def _clear_custom_names(self) -> None:
        if self.busy:
            return
        self.page_pad_var.set(False)
        self.folder_name_var.set(False)
        self.custom_names_text.configure(state="normal")
        self.custom_names_text.delete("1.0", "end")
        self.custom_names_text.edit_modified(False)
        self._schedule_refresh()

    # ------------------------------------------------------------ 计划

    def _read_int(self, variable: tk.StringVar, default: int) -> int:
        try:
            return int(variable.get().strip())
        except (ValueError, tk.TclError):
            return default

    def _read_rename_rule(self) -> tuple[RenameRule, list[str]]:
        errors: list[str] = []
        for label, variable in (
            ("起始值", self.number_start_var),
            ("步长", self.number_step_var),
            ("补零位数", self.number_pad_var),
        ):
            try:
                int(variable.get().strip())
            except (ValueError, tk.TclError):
                errors.append(f"编号{label}必须是整数")

        rule = RenameRule(
            replace_on=self.replace_on_var.get(),
            find=self.find_var.get(),
            replace_with=self.replace_with_var.get(),
            use_regex=self.regex_var.get(),
            case_sensitive=self.case_var.get(),
            prefix_on=self.prefix_on_var.get(),
            prefix=self.prefix_var.get(),
            number_on=self.number_on_var.get(),
            start_at=self._read_int(self.number_start_var, 1),
            step_by=self._read_int(self.number_step_var, 1),
            pad_to=self._read_int(self.number_pad_var, 3),
            number_order=(
                "desc" if self.number_order_var.get() == "降序" else "asc"),
            number_pos=(
                "prefix" if self.number_pos_var.get() == "前缀" else "suffix"),
            number_sep=self.number_sep_var.get(),
            custom_on=(
                self.custom_on_var.get()
                and not self.page_pad_var.get()
                and not self.folder_name_var.get()),
            custom_names=tuple(self._custom_name_lines()),
            page_pad_on=self.page_pad_var.get(),
            folder_name_on=(
                self.folder_name_var.get()
                and not self.page_pad_var.get()),
        )
        errors.extend(validate_rename_rule(rule))
        return rule, errors

    def _read_resize_spec(self) -> tuple[ResizeSpec, list[str]]:
        mode = RESIZE_CHOICES.get(self.resize_mode_var.get(), "width")
        spec = ResizeSpec(
            mode=mode,
            value=self.resize_value_var.get().strip(),
            allow_upscale=self.resize_upscale_var.get(),
        )
        problem = validate_resize_spec(spec)
        return spec, [problem] if problem else []

    def _read_format_spec(self) -> tuple[FormatSpec, list[str]]:
        errors: list[str] = []
        fmt = FORMAT_CHOICES.get(self.format_var.get(), "jpeg")
        try:
            quality = int(self.quality_var.get())
        except (ValueError, tk.TclError):
            quality = QUALITY_DEFAULT
            errors.append("质量必须是 1–100 的整数")
        spec = FormatSpec(
            format=fmt,
            quality=max(1, min(100, quality)),
            change_ext=self.change_ext_var.get(),
        )
        problem = validate_format_spec(spec)
        if problem:
            errors.append(problem)
        return spec, errors

    def _read_output_mode(self) -> tuple[bool, Path | None, bool, list[str]]:
        errors: list[str] = []
        in_place = bool(self.in_place_var.get())
        out_dir: Path | None = None
        raw = self.out_dir_var.get().strip()
        if not in_place and raw:
            out_dir = Path(raw).expanduser()
            if out_dir.exists() and not out_dir.is_dir():
                errors.append("另存文件夹是一个文件，不是文件夹")
        return in_place, out_dir, bool(self.overwrite_var.get()), errors

    def _read_pdf_path(self, selected: list[Photo]) -> tuple[Path, list[str]]:
        raw = self.pdf_path_var.get().strip()
        if raw:
            path = Path(raw).expanduser()
            if path.suffix.lower() != ".pdf":
                path = Path(str(path) + ".pdf")
            return path, []
        try:
            return default_pdf_path(selected), []
        except ImageToolboxError as exc:
            return Path("album.pdf"), [str(exc)]

    def _read_pdf_jpeg_quality(self) -> int | None:
        if not self.pdf_jpeg_var.get():
            return None
        try:
            quality = int(self.pdf_quality_var.get())
        except (ValueError, tk.TclError):
            quality = QUALITY_DEFAULT
        return max(60, min(100, quality))

    def _recompute_plan(self) -> None:
        tab = self._current_tab()
        selected = self._selected_photos()
        self.plan_tab = tab
        self.plan_errors = []
        self.pdf_target = None

        if not selected:
            self.plan = []
            return

        if tab == "pdf":
            path, errors = self._read_pdf_path(selected)
            self.pdf_target = path
            self.plan_errors = errors
            if errors:
                self.plan = []
            else:
                self.plan = plan_pdf(
                    selected, path,
                    uniform_width=self.pdf_uniform_var.get(),
                    overwrite=self.overwrite_var.get())
            return

        in_place, out_dir, overwrite, errors = self._read_output_mode()
        if tab == "rename":
            rule, rule_errors = self._read_rename_rule()
            errors.extend(rule_errors)
            if (
                rule.custom_on
                and not rule.page_pad_on
                and not rule.folder_name_on
                and rule.custom_names
                and len(rule.custom_names) not in (1, len(selected))
            ):
                errors.append(
                    f"自定义名称填了 {len(rule.custom_names)} 行，"
                    f"但勾选了 {len(selected)} 张；"
                    "只写 1 行表示所有图片统一使用这个名字")
            if not errors:
                self.plan = plan_rename(
                    selected, rule, in_place, out_dir, overwrite)
        elif tab == "resize":
            spec, spec_errors = self._read_resize_spec()
            errors.extend(spec_errors)
            if not errors:
                self.plan = plan_resize(
                    selected, spec, in_place, out_dir, overwrite)
        else:
            spec, spec_errors = self._read_format_spec()
            errors.extend(spec_errors)
            if not errors:
                self.plan = plan_format(
                    selected, spec, in_place, out_dir, overwrite)

        if errors:
            self.plan = []
        self.plan_errors = errors

    def _refresh_all(self) -> None:
        if self._building or self._closed:
            return
        self._update_dynamic_states()
        self._recompute_plan()
        self._refresh_rows()
        self._refresh_summaries()
        self._refresh_chrome()
        self._show_selected_detail()

    # ------------------------------------------------------------ 列表刷新

    def _result_text(self, tab: str, item: PlanItem) -> str:
        if tab == "rename":
            if not item.changed:
                return "（不变）"
            return item.new_name
        if tab == "resize":
            if item.target_size is None:
                return ""
            width, height = item.target_size
            text = f"{width}×{height}"
            if not item.changed:
                text += "（不变）"
            return text
        if tab == "format":
            return item.new_name
        if tab == "pdf":
            if item.page_size is None:
                return f"第 {item.page_index} 页"
            width, height = item.page_size
            return f"第 {item.page_index} 页 · {width:.0f}×{height:.0f} pt"
        return ""

    def _refresh_rows(self) -> None:
        selected_rows = set(self.tree.selection())
        self.tree.delete(*self.tree.get_children())
        tab = self._current_tab()
        by_source = {
            path_key(item.photo.path): item
            for item in (self.plan or [])
        }

        for photo in self.photos:
            key = path_key(photo.path)
            picked = "✓" if key in self.selected else ""
            item = by_source.get(key)
            result = self._result_text(tab, item) if item else ""
            status = item.status_label if item else ""
            if key not in self.selected:
                tag = "off"
            elif item is not None and item.problem:
                tag = "bad"
            elif item is not None and item.status == STATUS_SKIP:
                tag = "skip"
            elif item is not None:
                tag = "ok"
            else:
                tag = "off"
            self.tree.insert(
                "", "end", iid=str(photo.path),
                values=(picked, photo.path.name, photo.size_label,
                        result, status),
                tags=(tag,),
            )

        for tree_id in selected_rows:
            try:
                self.tree.selection_add(tree_id)
            except tk.TclError:
                pass

    def _show_selected_detail(self, _event: object = None) -> None:
        selection = self.tree.selection()
        if not selection:
            self.detail_var.set(
                "勾选左侧文件后，右侧分区会显示处理结果；"
                "选中一行可查看完整路径，双击可预览图片")
            return
        if len(selection) > 1:
            self.detail_var.set(f"已选中 {len(selection)} 行")
            return
        tree_id = selection[0]
        item = next(
            (candidate for candidate in (self.plan or [])
             if path_key(candidate.photo.path) == path_key(tree_id)),
            None,
        )
        if item is None:
            self.detail_var.set(f"{tree_id}（未参与当前分区）")
            return
        text = f"{tree_id}   →   {item.target}"
        if item.message:
            text += f"   [{item.status_label}] {item.message}"
        self.detail_var.set(text)

    # ------------------------------------------------------------ 摘要

    def _refresh_summaries(self) -> None:
        tab = self._current_tab()
        selected = self._selected_photos()
        plan = self.plan or []

        if tab == "rename":
            changed = sum(1 for item in plan if item.changed and item.ok)
            conflicts = sum(
                1 for item in plan if item.status == "conflict")
            page_pad_on = bool(self.page_pad_var.get())
            folder_name_on = (
                bool(self.folder_name_var.get()) and not page_pad_on)
            custom_on = (
                bool(self.custom_on_var.get())
                and not page_pad_on and not folder_name_on)
            custom_names = self._custom_name_lines() if custom_on else []
            number_on = self.number_on_var.get()
            if page_pad_on:
                self.number_preview_var.set(
                    "页码补零不使用编号设置，只补末尾 1–2 位数字。")
            elif number_on:
                width = max(1, min(12, self._read_int(
                    self.number_pad_var, 3)))
                start = self._read_int(self.number_start_var, 1)
                step = self._read_int(self.number_step_var, 1)
                sep = self.number_sep_var.get()
                prefix = self.number_pos_var.get() == "前缀"
                first = str(max(0, start)).zfill(width)
                second = str(max(0, start + step)).zfill(width)
                if prefix:
                    sample = f"{sep}{first}、{sep}{second}"
                else:
                    sample = f"{first}{sep}、{second}{sep}"
                self.number_preview_var.set(f"编号长这样：{sample}")
            else:
                self.number_preview_var.set("勾选后才能填写编号参数。")

            if not selected:
                text = "先勾选要处理的图片。"
            elif self.plan_errors:
                text = "参数有误：" + "；".join(self.plan_errors)
            elif page_pad_on:
                skipped = sum(
                    1 for item in plan if item.status == STATUS_SKIP)
                text = f"页码补零：{changed} 个文件名会变"
                if skipped:
                    text += f"，{skipped} 个无需处理"
                text += "。"
                if conflicts:
                    text += f" ⚠ 有 {conflicts} 个重名，无法执行。"
            elif folder_name_on:
                folder_names = {
                    photo.path.parent.name or photo.path.stem
                    for photo in selected
                }
                if len(folder_names) == 1:
                    label = f"「{next(iter(folder_names))}」"
                else:
                    label = "各自所在文件夹的名字"
                text = f"用{label}命名 {len(selected)} 张"
                if number_on:
                    text += "，③ 编号会叠加"
                text += f"。其中 {changed} 个文件名会变。"
                if conflicts:
                    text += (
                        f" ⚠ 有 {conflicts} 个重名，"
                        "同一文件夹多张时可启用 ③ 编号。")
            elif custom_on:
                if not custom_names:
                    text = "已启用自定义重命名：请在 ④ 中填写名称。"
                elif len(custom_names) == 1:
                    text = f"统一名称「{custom_names[0]}」→ {len(selected)} 张"
                    if number_on:
                        text += "，③ 编号会叠加。"
                    elif len(selected) > 1:
                        text += "；只写 1 行时需要启用 ③ 编号，否则会重名。"
                elif len(custom_names) == len(selected):
                    text = (
                        f"逐行对应 {len(selected)} 张；"
                        "可用「按原命名排序」后上移/下移调整顺序。")
                else:
                    text = (
                        f"已填 {len(custom_names)} 行，"
                        f"与勾选的 {len(selected)} 张不匹配；"
                        "只写 1 行表示统一名称。")

                if custom_names and len(custom_names) in (1, len(selected)):
                    text += f"其中 {changed} 个文件名会变。"
                    if conflicts:
                        text += f" ⚠ 有 {conflicts} 个重名，无法执行。"
            elif not (
                self.replace_on_var.get()
                or self.prefix_on_var.get()
                or number_on
            ):
                text = "还没有启用任何规则，文件名不会改变。"
            else:
                text = (
                    f"共 {len(selected)} 张，其中 {changed} 个文件名会变。"
                )
                if conflicts:
                    text += f" ⚠ 有 {conflicts} 个重名，无法执行。"
            self.tab_summary_vars["rename"].set(text)

        elif tab == "resize":
            if not selected:
                text = "先勾选要处理的图片。"
            elif self.plan_errors:
                text = "参数有误：" + "；".join(self.plan_errors)
            else:
                sample_photo = selected[0]
                result = compute_target(
                    sample_photo.width, sample_photo.height,
                    self._read_resize_spec()[0])
                text = (
                    f"以「{sample_photo.path.name}」为例："
                    f"{sample_photo.width}×{sample_photo.height} → "
                    f"{result.width}×{result.height}。"
                )
                changed = sum(1 for item in plan if item.actionable)
                skipped = sum(
                    1 for item in plan if item.status == STATUS_SKIP)
                blocked = sum(
                    1 for item in plan
                    if item.reason == REASON_UPSCALE_BLOCKED)
                text += f" 共 {len(selected)} 张：{changed} 张会改尺寸，"
                text += f"{skipped} 张保持不变"
                if blocked:
                    text += f"（其中 {blocked} 张因禁止放大而保持原尺寸）"
                text += "。"
            self.tab_summary_vars["resize"].set(text)

        elif tab == "format":
            spec = self._read_format_spec()[0]
            label = FORMAT_LABELS.get(spec.format, spec.format)
            if not selected:
                text = "先勾选要处理的图片。"
            elif self.plan_errors:
                text = "参数有误：" + "；".join(self.plan_errors)
            else:
                same = sum(
                    1 for photo in selected
                    if photo.image_format == spec.format)
                text = f"已选 {len(selected)} 张 → {label}"
                if spec.format != "png":
                    text += f"（质量 {spec.quality}%）"
                text += "。"
                if same:
                    text += f" 其中 {same} 张本来就是 {label}，会重新编码一遍。"
                if spec.change_ext:
                    text += f" 后缀会改成 {FORMAT_EXTENSIONS[spec.format]}。"
                else:
                    text += " 后缀保持不变。"
                if spec.format == "jpeg":
                    text += " JPEG 不支持透明，透明区域会垫白底。"
            self.tab_summary_vars["format"].set(text)

        else:
            if not selected:
                text = "先勾选要合并的图片。"
            elif self.plan_errors:
                text = "参数有误：" + "；".join(self.plan_errors)
            else:
                uniform = self.pdf_uniform_var.get()
                width = 0
                if uniform:
                    width = max(
                        (photo.width for photo in selected
                         if photo.width > 0), default=0)
                quality = self._read_pdf_jpeg_quality()
                text = f"共 {len(selected)} 页"
                if width:
                    text += f"，统一宽度 {width} pt"
                if quality is None:
                    text += "，保留原格式"
                else:
                    text += f"，PNG/WebP 转 JPEG（质量 {quality}）"
                text += f"。输出：{self.pdf_target or '（未定）'}"
            self.tab_summary_vars["pdf"].set(text)

    # ------------------------------------------------------------ 界面状态

    def _refresh_chrome(self) -> None:
        selected_count = len(self.selected)
        self.stat_var.set(
            f"共 {len(self.photos)} 张 · 已选 {selected_count}")

        tab = self._current_tab()
        self.tab_hint_var.set(TAB_HINTS.get(tab, ""))
        self.execute_button.configure(text=RUN_LABELS.get(tab, "执行"))

        if tab == "pdf":
            self.output_hint_var.set(
                "PDF 路径留空时自动命名；已存在的 PDF 需要勾选“覆盖同名文件”")
            for widget in (
                self.output_mode_label, self.in_place_radio,
                self.copy_radio, self.out_dir_entry,
                self.browse_out_button,
            ):
                widget.grid_remove()
        else:
            for widget in (
                self.output_mode_label, self.in_place_radio,
                self.copy_radio, self.out_dir_entry,
                self.browse_out_button,
            ):
                widget.grid()
            if self.in_place_var.get():
                if self.undo_backup_var.get():
                    hint = (
                        "原位复写会覆盖源文件，执行前会确认一次；"
                        "保留备份以便撤销（额外占用约 "
                        f"{self._estimate_backup_size()}）")
                else:
                    hint = (
                        "原位复写不可撤销，执行前会确认一次；"
                        "重命名只改文件名，缩放/转格式会覆盖源文件内容")
                self.output_hint_var.set(hint)
            else:
                self.output_hint_var.set(
                    "另存副本不会修改源文件；文件夹留空 = 源目录下的 handled")
        self._update_dynamic_states()

    def _estimate_backup_size(self) -> str:
        """估算保留备份要额外占多少磁盘。"""
        total = 0
        for photo in self.photos:
            if path_key(photo.path) not in self.selected:
                continue
            try:
                total += photo.path.stat().st_size
            except OSError:
                pass
        return format_size(total)

    def _update_dynamic_states(self) -> None:
        if self._building:
            return
        busy = self.busy
        tab = self._current_tab()
        manual = self.sort_var.get() == "手动排序"

        try:
            self.order_box.configure(
                state="disabled" if busy or manual else "readonly")
            self.move_up_button.configure(
                state="disabled" if busy or not manual or not self.photos
                else "normal")
            self.move_down_button.configure(
                state="disabled" if busy or not manual or not self.photos
                else "normal")
            self.reset_order_button.configure(
                state="disabled" if busy or not manual else "normal")
        except tk.TclError:
            pass

        is_png = FORMAT_CHOICES.get(self.format_var.get(), "jpeg") == "png"
        try:
            self.quality_spin.configure(
                state="disabled" if busy or is_png else "normal")
        except (tk.TclError, AttributeError):
            pass
        self.quality_hint_var.set(
            "PNG 是无损格式，没有质量参数" if is_png else "推荐 85–95")

        self.resize_unit_var.set(
            "%" if self.resize_mode_var.get() == "按百分比" else "px")

        # ④ 自定义重命名 / 文件夹名 / 页码补零：① 查找替换整块停用
        page_pad_on = bool(self.page_pad_var.get())
        folder_name_on = (
            bool(self.folder_name_var.get()) and not page_pad_on)
        custom_on = (
            bool(self.custom_on_var.get())
            and not page_pad_on and not folder_name_on)
        try:
            for widget in getattr(self, "rename_replace_widgets", ()):
                widget.configure(
                    state="disabled"
                    if busy or custom_on or page_pad_on or folder_name_on
                    else "normal")
        except tk.TclError:
            pass
        try:
            custom_off = busy or page_pad_on or folder_name_on
            self.custom_names_text.configure(
                state="disabled" if custom_off else "normal")
            self.custom_check.configure(
                state="disabled" if custom_off else "normal")
            self.custom_fill_button.configure(
                state="disabled" if custom_off else "normal")
            self.custom_clear_button.configure(
                state="disabled" if custom_off else "normal")
            self.page_pad_check.configure(
                state="disabled" if busy or folder_name_on else "normal")
            self.folder_name_check.configure(
                state="disabled" if busy or page_pad_on else "normal")
            number_off = busy or page_pad_on
            self._set_children_state(
                self.prefix_box, "disabled" if number_off else "!disabled")
            self._set_children_state(
                self.number_box, "disabled" if number_off else "!disabled")
        except (tk.TclError, AttributeError):
            pass

        # 文件夹名 / 页码补零模式不使用自定义名单，收起文本框和“填入/清空”，
        # 让下面的摘要仍然留在可视区域。
        try:
            if page_pad_on or folder_name_on:
                self.custom_names_text.grid_remove()
                self.custom_scroll.grid_remove()
                self.custom_fill_button.grid_remove()
                self.custom_clear_button.grid_remove()
            else:
                self.custom_names_text.grid()
                self.custom_scroll.grid()
                self.custom_fill_button.grid()
                self.custom_clear_button.grid()
        except (tk.TclError, AttributeError):
            pass

        if page_pad_on:
            hint = (
                "页码补零：只把末尾 1–2 位数字补到 3 位"
                "（p1→p001、p10→p010）；排序/手动调整只影响列表顺序。")
        elif folder_name_on:
            hint = (
                "每张图都改名为所在文件夹的名字；同一文件夹有多张时"
                "请启用 ③ 编号，否则会重名。")
        elif custom_on:
            lines = self._custom_name_lines()
            selected_count = len(self.selected)
            if not lines:
                hint = (
                    "已启用：请填写名称。1 行 = 统一名称，"
                    "多行 = 逐行对应。")
            elif len(lines) == 1:
                if self.number_on_var.get():
                    hint = (
                        f"1 行统一名称，已选 {selected_count} 张；"
                        "③ 编号会叠加。")
                else:
                    hint = (
                        f"1 行统一名称，已选 {selected_count} 张；"
                        "只写 1 行时请启用 ③ 编号，否则会重名。")
            elif len(lines) == selected_count:
                hint = (
                    f"已填 {len(lines)} 行 = 已选 {selected_count} 张；"
                    "可排序后上移/下移调整对应关系。")
            else:
                hint = (
                    f"已填 {len(lines)} 行，已选 {selected_count} 张："
                    "行数需为 1，或与勾选数相同。")
        else:
            hint = (
                "勾选后生效：1 行 = 统一名称，多行 = 逐行对应；"
                "带 .jpg 等后缀会连后缀一起改。")
        self.custom_hint_var.set(hint)

        in_place = bool(self.in_place_var.get())
        pdf_tab = tab == "pdf"
        try:
            self.pdf_jpeg_check.configure(
                state="disabled" if busy else "normal")
            self.pdf_quality_spin.configure(
                state="disabled"
                if busy or not self.pdf_jpeg_var.get() else "normal")
        except (tk.TclError, AttributeError):
            pass
        try:
            self.out_dir_entry.configure(
                state="disabled" if busy or pdf_tab or in_place else "normal")
            self.browse_out_button.configure(
                state="disabled" if busy or pdf_tab or in_place else "normal")
            self.overwrite_check.configure(
                state="disabled"
                if busy or (not pdf_tab and in_place) else "normal")
            self.in_place_radio.configure(
                state="disabled" if busy or pdf_tab else "normal")
            self.copy_radio.configure(
                state="disabled" if busy or pdf_tab else "normal")
        except tk.TclError:
            pass

        try:
            self.sort_box.configure(
                state="disabled" if busy else "readonly")
        except (tk.TclError, AttributeError):
            pass

        try:
            self.execute_button.configure(
                state="disabled" if busy or not self.photos else "normal")
            self.preview_button.configure(
                state="disabled" if busy or not self.photos else "normal")
            journal = self._undo_journal
            undoable = bool(journal is not None and journal.entries)
            self.undo_button.configure(
                state="disabled" if busy or not undoable else "normal")
        except (tk.TclError, AttributeError):
            pass

    # ------------------------------------------------------------ 预览/执行

    def preview(self) -> None:
        if self.busy:
            return
        if not self.photos:
            self.status_var.set("先添加 JPG / PNG / WebP 文件")
            return
        if not self.selected:
            self.status_var.set("先在左侧勾选要处理的图片")
            return

        self._recompute_plan()
        self._refresh_rows()
        self._refresh_summaries()
        if self.plan_errors:
            messagebox.showerror("参数有误", "\n".join(self.plan_errors))
            self.status_var.set("参数有误，无法预览")
            return

        plan = self.plan or []
        ready, bad = plan_counts(plan)
        skipped = sum(1 for item in plan if item.status == STATUS_SKIP)
        text = f"{len(plan)} 个文件：{ready} 个可以执行"
        if skipped:
            text += f"，{skipped} 个无需处理"
        if bad:
            text += f"，{bad} 个有问题（红色行）"
        self.status_var.set(text)

        first_problem = next((item for item in plan if item.problem), None)
        if first_problem is not None:
            tree_id = str(first_problem.photo.path)
            try:
                self.tree.selection_set(tree_id)
                self.tree.see(tree_id)
            except tk.TclError:
                pass

    def execute(self) -> None:
        if self.busy:
            return
        if not self.photos:
            self.status_var.set("先添加 JPG / PNG / WebP 文件")
            return
        if not self.selected:
            self.status_var.set("先在左侧勾选要处理的图片")
            return

        self._recompute_plan()
        if self.plan_errors:
            messagebox.showerror("参数有误", "\n".join(self.plan_errors))
            return

        plan = self.plan or []
        problems = [item for item in plan if item.problem]
        if problems:
            self._show_plan_errors(problems)
            return

        tab = self._current_tab()
        actionable = sum(1 for item in plan if item.actionable)
        skipped = sum(1 for item in plan if item.status == STATUS_SKIP)
        if actionable == 0:
            self.status_var.set(
                "所有文件都无需处理" if skipped else "没有可执行的文件")
            return

        if tab == "pdf":
            target = self.pdf_target
            overwrite_note = ""
            if target is not None and target.exists():
                overwrite_note = "\n\n目标 PDF 已存在，将被覆盖。"
            if not messagebox.askyesno(
                "确认合并",
                f"将把 {actionable} 张图片合并为 PDF：\n{target}"
                f"{overwrite_note}\n\n是否继续？",
            ):
                return
        elif self.in_place_var.get():
            detail = {
                "rename": "重命名会直接改变源文件名。",
                "resize": "改分辨率会直接用缩放后的图片覆盖源文件。",
                "format": "转格式会直接覆盖源文件；若勾选改后缀，旧文件会删除。",
            }.get(tab, "")
            if not messagebox.askyesno(
                "确认原位复写",
                f"即将直接修改 {actionable} 个源文件。\n\n"
                f"{detail}\n\n此操作不可撤销，是否继续？",
            ):
                return
        else:
            existing = [
                item for item in plan
                if item.target.exists() and item.actionable
            ]
            if existing and not messagebox.askyesno(
                "确认覆盖",
                f"{len(existing)} 个输出文件已存在，继续会覆盖它们。\n"
                "是否继续？",
            ):
                return

        self._start_job(tab, plan)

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
            "以下文件有问题：请修改规则或输出位置。\n"
            "另存副本时，若是输出位置已有同名文件，可勾选“覆盖同名文件”；"
            "原位复写不会覆盖无关文件。\n\n"
            + "\n".join(lines),
        )
        first = problems[0]
        tree_id = str(first.photo.path)
        try:
            self.tree.selection_set(tree_id)
            self.tree.see(tree_id)
        except tk.TclError:
            pass
        ready, _bad = plan_counts(self.plan or [])
        self.status_var.set(
            f"{len(problems)} 个文件有问题，{ready} 个可以执行")

    # ------------------------------------------------------------ 后台任务

    def _start_job(self, tab: str, plan: list[PlanItem]) -> None:
        self._set_busy(True)
        self._wake_poller()
        self.cancel_event = threading.Event()
        self.progress.configure(maximum=max(1, len(plan)), value=0)
        self.status_var.set(f"开始处理：0/{len(plan)}")

        # 原地处理会改磁盘上的文件：先立一份事务日志，事后可撤销。
        # PDF 与另存副本不动源文件，不需要日志。
        journal = None
        if tab != "pdf" and bool(self.in_place_var.get()):
            store = UndoStore()
            store.prune()
            journal = store.create(label=JOB_LABELS.get(tab, "处理"))
            self._undo_journal = journal

        if tab == "rename":
            in_place = bool(self.in_place_var.get())
            overwrite = bool(self.overwrite_var.get())
            threading.Thread(
                target=self._rename_worker,
                args=(list(plan), in_place, overwrite, self.cancel_event,
                      journal),
                daemon=True,
            ).start()
        elif tab == "pdf":
            target = self.pdf_target
            if target is None:
                self._set_busy(False)
                messagebox.showerror("PDF 路径有误", "没有可用的 PDF 路径")
                return
            threading.Thread(
                target=self._pdf_worker,
                args=(list(plan), target, bool(self.pdf_uniform_var.get()),
                      self._read_pdf_jpeg_quality(), self.cancel_event),
                daemon=True,
            ).start()
        else:
            spec = (
                self._read_resize_spec()[0] if tab == "resize"
                else self._read_format_spec()[0]
            )
            threading.Thread(
                target=self._image_worker,
                args=(tab, list(plan), spec,
                      bool(self.in_place_var.get()),
                      bool(self.overwrite_var.get()),
                      self.cancel_event,
                      journal, bool(self.undo_backup_var.get())),
                daemon=True,
            ).start()

    def _rename_worker(
        self,
        plan: list[PlanItem],
        in_place: bool,
        overwrite: bool,
        cancel: threading.Event,
        journal=None,
    ) -> None:
        throttle = ProgressThrottle()

        def report(done: int, total: int, item: PlanItem) -> None:
            if not throttle.should_emit(done, total):
                return
            self.events.put((
                "job_progress", done, total,
                f"{done}/{total}  {item.photo.path.name}",
            ))

        try:
            results = execute_rename(
                plan, in_place, overwrite,
                progress=report,
                should_stop=cancel.is_set,
                journal=journal,
            )
        except JobCancelled:
            self.events.put(("job_done", {
                "tab": "rename",
                "in_place": in_place,
                "canceled": True,
                "total": len(plan),
                "results": [],
                "updates": [],
            }))
        except Exception as exc:                            # noqa: BLE001
            self.events.put(("job_done", {
                "tab": "rename",
                "in_place": in_place,
                "canceled": False,
                "total": len(plan),
                "results": [],
                "updates": [],
                "fatal": str(exc),
            }))
        else:
            updates = [
                FileUpdate(
                    old_path=str(result.item.photo.path),
                    new_path=str(result.path),
                )
                for result in results
                if result.ok and result.path is not None
                and str(result.path) != str(result.item.photo.path)
            ]
            if journal is not None and journal.entries:
                journal.save()
            self.events.put(("job_done", {
                "tab": "rename",
                "in_place": in_place,
                "canceled": False,
                "total": len(plan),
                "results": results,
                "updates": updates,
            }))

    def _image_worker(
        self,
        tab: str,
        plan: list[PlanItem],
        spec: ResizeSpec | FormatSpec,
        in_place: bool,
        overwrite: bool,
        cancel: threading.Event,
        journal=None,
        backup: bool = True,
    ) -> None:
        total = len(plan)
        lock = threading.Lock()
        stats = {"completed": 0, "skipped": 0, "success": 0}
        updates: list[tuple[str, str]] = []
        failures: list[dict[str, str]] = []
        work: queue.Queue[tuple[int, PlanItem]] = queue.Queue()
        for index, item in enumerate(plan):
            work.put((index, item))

        throttle = ProgressThrottle()

        def report(item: PlanItem) -> None:
            with lock:
                stats["completed"] += 1
                done = stats["completed"]
                emit = throttle.should_emit(done, total)
            if not emit:
                return
            self.events.put((
                "job_progress", done, total,
                f"{done}/{total}  {item.photo.path.name}",
            ))

        def worker() -> None:
            try:
                while not cancel.is_set():
                    try:
                        _index, item = work.get_nowait()
                    except queue.Empty:
                        return

                    if item.status == STATUS_SKIP:
                        with lock:
                            stats["skipped"] += 1
                        report(item)
                        continue
                    if not item.actionable:
                        with lock:
                            failures.append({
                                "path": str(item.photo.path),
                                "error": item.message or item.status_label,
                            })
                        report(item)
                        continue

                    try:
                        if tab == "resize":
                            path = process_photo(
                                item.photo, item.target,
                                resize_spec=spec,
                                in_place=in_place,
                                overwrite=overwrite,
                                journal=journal,
                                backup=backup)
                        else:
                            path = process_photo(
                                item.photo, item.target,
                                format_spec=spec,
                                in_place=in_place,
                                overwrite=overwrite,
                                journal=journal,
                                backup=backup)
                    except Exception as exc:                # noqa: BLE001
                        with lock:
                            failures.append({
                                "path": str(item.photo.path),
                                "error": str(exc),
                            })
                    else:
                        with lock:
                            stats["success"] += 1
                        if in_place:
                            update = self._build_file_update(
                                tab, item, path, spec)
                            with lock:
                                updates.append(update)
                    report(item)
            except Exception as exc:                        # noqa: BLE001
                with lock:
                    failures.append({
                        "path": "<线程>", "error": str(exc)})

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

        if journal is not None and journal.entries:
            journal.save()
        self.events.put(("job_done", {
            "tab": tab,
            "in_place": in_place,
            "canceled": cancel.is_set(),
            "total": total,
            "completed": stats["completed"],
            "success": stats["success"],
            "skipped": stats["skipped"],
            "updates": updates,
            "failures": failures,
        }))

    def _pdf_worker(
        self,
        plan: list[PlanItem],
        target: Path,
        uniform: bool,
        jpeg_quality: int | None,
        cancel: threading.Event,
    ) -> None:
        try:
            pages = build_pdf(
                [item.photo.path for item in plan],
                target,
                uniform_width=uniform,
                jpeg_quality=jpeg_quality,
                progress=lambda done, total: self.events.put((
                    "job_progress", done, total, f"正在写入 PDF {done}/{total}",
                )),
                should_stop=cancel.is_set,
            )
        except JobCancelled:
            self.events.put(("job_done", {
                "tab": "pdf", "canceled": True, "pages": 0,
            }))
        except Exception as exc:                            # noqa: BLE001
            self.events.put(("job_done", {
                "tab": "pdf", "canceled": False, "pages": 0,
                "fatal": str(exc),
            }))
        else:
            self.events.put(("job_done", {
                "tab": "pdf", "canceled": False, "pages": pages,
                "pdf_path": str(target),
            }))

    def _on_job_done(self, summary: dict) -> None:
        self.cancel_event = None
        self._set_busy(False)

        tab = summary.get("tab", "")
        canceled = bool(summary.get("canceled"))
        failures: list[dict[str, str]] = list(
            summary.get("failures", []))

        updates = summary.get("updates") or []
        if summary.get("in_place") and updates:
            self._apply_path_updates(updates)

        if summary.get("fatal"):
            failures.append({"path": "<任务>", "error": summary["fatal"]})

        if tab == "pdf":
            if summary.get("fatal"):
                self.status_var.set("PDF 生成失败")
                messagebox.showerror("PDF 生成失败", str(summary["fatal"]))
                failures.clear()
            elif canceled:
                self.status_var.set("已取消，PDF 未生成")
            else:
                self.status_var.set(
                    f"已生成 PDF：{summary['pdf_path']}"
                    f"（{summary['pages']} 页）")
        else:
            results = summary.get("results") or []
            total = int(summary.get("total", len(self.plan or [])))
            if results:
                ok_count = sum(1 for result in results if result.ok)
                skipped = sum(
                    1 for result in results if result.skipped)
                failed = [
                    {"path": str(result.item.photo.path),
                     "error": result.error}
                    for result in results if not result.ok
                ]
                failures.extend(failed)
                done = ok_count - skipped
            else:
                done = int(summary.get(
                    "success", summary.get("completed", 0)))
                skipped = int(summary.get("skipped", 0))

            if canceled:
                text = f"已取消：完成 {done}/{total}"
            else:
                text = f"完成：{done} 个"
            if skipped:
                text += f"，跳过 {skipped} 个"
            if failures:
                text += f"，失败 {len(failures)} 个"
            if summary.get("in_place") and not canceled:
                text += (
                    "（已原位重命名）" if tab == "rename"
                    else "（已原位复写）")
            self.status_var.set(text)

        journal = self._undo_journal
        if journal is not None and journal.entries:
            self.status_var.set(self.status_var.get() + "（可撤销）")

        self.plan = None
        self._apply_sort()
        self._refresh_all()

        if failures:
            lines = [
                f"{Path(failure['path']).name}：{failure['error']}"
                for failure in failures[:8]
            ]
            if len(failures) > 8:
                lines.append(f"……另有 {len(failures) - 8} 个")
            messagebox.showwarning("部分文件失败", "\n".join(lines))

    def _apply_path_updates(self, updates: list[FileUpdate]) -> None:
        """原位操作完成后更新文件池；用已知信息，不再重新读盘。"""
        mapping = {
            path_key(update.old_path): update for update in updates
        }
        if not mapping:
            return
        new_selected: set[str] = set()
        for index, photo in enumerate(self.photos):
            key = path_key(photo.path)
            update = mapping.get(key)
            was_selected = key in self.selected
            if update is not None:
                photo = self._updated_photo(photo, update)
                key = path_key(photo.path)
            self.photos[index] = photo
            if was_selected:
                new_selected.add(key)
        self.selected = new_selected

    @staticmethod
    def _updated_photo(photo: Photo, update: FileUpdate) -> Photo:
        """按处理结果直接拼出新 Photo：尺寸和格式都已经知道。"""
        new_path = Path(update.new_path)
        try:
            modified = datetime.fromtimestamp(new_path.stat().st_mtime)
        except OSError:
            modified = photo.modified
        return Photo(
            path=new_path,
            width=(
                update.width if update.width is not None else photo.width),
            height=(
                update.height if update.height is not None else photo.height),
            taken=photo.taken,
            modified=modified,
            file_format=(
                update.image_format
                if update.image_format is not None
                else photo.file_format
            ),
        )

    @staticmethod
    def _build_file_update(
        tab: str,
        item: PlanItem,
        new_path: Path,
        spec: ResizeSpec | FormatSpec,
    ) -> FileUpdate:
        """处理完一张图后记下新状态，省得回头再读一遍磁盘。"""
        if tab == "resize":
            size = item.target_size or (item.photo.width, item.photo.height)
            image_format = item.photo.image_format
        else:
            size = (item.photo.width, item.photo.height)
            image_format = getattr(spec, "format", item.photo.image_format)
        return FileUpdate(
            old_path=str(item.photo.path),
            new_path=str(new_path),
            width=size[0],
            height=size[1],
            image_format=image_format,
        )

    # ------------------------------------------------------------ 撤销

    def undo_last(self) -> None:
        """撤销上一次原地处理。"""
        if self.busy:
            return
        journal = self._undo_journal
        if journal is None or not journal.entries:
            self.status_var.set("没有可撤销的操作")
            return

        size = journal.backup_size()
        lines = [
            f"将撤销：{journal.summary()}",
            f"把 {len(journal.entries)} 个文件还原到执行前的状态。",
        ]
        if size:
            lines.append(f"本次备份占用 {format_size(size)}。")
        if not messagebox.askyesno("确认撤销", "\n".join(lines)):
            return

        self._set_busy(True)
        self._wake_poller()
        self.status_var.set("正在撤销…")
        threading.Thread(
            target=self._undo_worker, args=(journal,), daemon=True).start()

    def _undo_worker(self, journal) -> None:
        try:
            result = undo_journal(journal)
        except Exception as exc:                            # noqa: BLE001
            self.events.put((
                "undo_done", {"error": str(exc), "entries": []}))
            return
        self.events.put(("undo_done", {
            "result": result,
            "entries": list(journal.entries),
        }))

    def _on_undo_done(self, payload: dict) -> None:
        self._set_busy(False)
        result = payload.get("result")
        if result is None:
            messagebox.showerror("撤销失败", str(payload.get("error", "")))
            self.status_var.set("撤销失败")
            self._update_dynamic_states()
            return

        self._apply_undo(payload.get("entries") or [])
        text = result.summary()
        if result.skipped:
            text += "；" + "；".join(result.skipped[:3])
        self.status_var.set("已撤销：" + text)
        if result.errors:
            messagebox.showwarning(
                "部分文件未能撤销", "\n".join(result.errors[:8]))
        else:
            # 全部还原成功，这笔日志不能再用
            self._undo_journal = None
        self._refresh_all()

    def _apply_undo(self, entries: list) -> None:
        """把文件池里的路径与尺寸还原回操作前。"""
        mapping = {
            path_key(entry.target): entry for entry in entries
        }
        new_selected: set[str] = set()
        for index, photo in enumerate(self.photos):
            key = path_key(photo.path)
            entry = mapping.get(key)
            was_selected = key in self.selected
            if entry is not None:
                try:
                    modified = datetime.fromtimestamp(
                        Path(entry.source).stat().st_mtime)
                except OSError:
                    modified = photo.modified
                photo = Photo(
                    path=Path(entry.source),
                    width=entry.width or photo.width,
                    height=entry.height or photo.height,
                    taken=photo.taken,
                    modified=modified,
                    file_format=entry.image_format or photo.file_format,
                )
                key = path_key(photo.path)
            self.photos[index] = photo
            if was_selected:
                new_selected.add(key)
        self.selected = new_selected

    # ------------------------------------------------------------ 忙碌/取消

    def cancel(self) -> None:
        if self.cancel_event is not None and self.busy:
            self.cancel_event.set()
            self.status_var.set("正在取消…")
            self.cancel_button.configure(state="disabled")

    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        for widget in self._busy_widgets:
            try:
                widget.configure(
                    state="disabled" if busy else "normal")
            except tk.TclError:
                pass
        self._set_children_state(
            self.notebook, "disabled" if busy else "!disabled")
        self.cancel_button.configure(
            state="normal" if busy else "disabled")
        if not busy:
            for widget in self._busy_widgets:
                try:
                    widget.configure(state="normal")
                except tk.TclError:
                    pass
            self._update_dynamic_states()

    def _set_children_state(self, widget: tk.Widget, state: str) -> None:
        try:
            widget.configure(state=state)
        except tk.TclError:
            pass
        for child in widget.winfo_children():
            self._set_children_state(child, state)

    def _reset_progress(self) -> None:
        self.progress.configure(maximum=1, value=0)

    # ------------------------------------------------------------ 联动

    def _set_resize_preset(self, mode: str, value: str) -> None:
        label = next(
            (name for name, key in RESIZE_CHOICES.items() if key == mode),
            "按宽度")
        self.resize_mode_var.set(label)
        self.resize_value_var.set(value)

    # ------------------------------------------------------------ 对话框

    def browse_output(self) -> None:
        folder = filedialog.askdirectory(title="另存到文件夹")
        if folder:
            self.out_dir_var.set(folder)

    def browse_pdf(self) -> None:
        path = filedialog.asksaveasfilename(
            title="保存 PDF", defaultextension=".pdf",
            filetypes=[("PDF", "*.pdf")])
        if path:
            self.pdf_path_var.set(path)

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
        if self._refresh_job is not None:
            try:
                self.root.after_cancel(self._refresh_job)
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
