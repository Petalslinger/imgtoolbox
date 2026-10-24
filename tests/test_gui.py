"""GUI 冒烟测试：验证预览结果确实写进了列表（不启动 mainloop）。

没有可用显示环境时自动跳过。
"""
from __future__ import annotations

import queue
import shutil
import sys
import threading
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

try:
    import tkinter as tk
except ImportError as exc:  # pragma: no cover - 少见
    tk = None
    TK_IMPORT_ERROR: Exception | None = exc
else:
    TK_IMPORT_ERROR = None

import imgtoolbox as gui  # noqa: E402
from imgtoolbox_core import read_photo  # noqa: E402


def tearDownModule() -> None:
    base = ROOT / ".test-tmp"
    try:
        base.rmdir()
    except OSError:
        pass


class GuiPreviewTests(unittest.TestCase):
    def setUp(self) -> None:
        if tk is None:
            self.skipTest(f"tkinter 不可用：{TK_IMPORT_ERROR}")
        base = ROOT / ".test-tmp"
        base.mkdir(exist_ok=True)
        self.tmp = base / f"gui-{uuid.uuid4().hex}"
        self.tmp.mkdir()
        self.addCleanup(shutil.rmtree, self.tmp, True)

        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"无可用显示环境：{exc}")
        self.root.withdraw()
        self.app = gui.App(self.root)
        self.addCleanup(self._close)

    def _close(self) -> None:
        try:
            self.app._on_close()
        except tk.TclError:
            pass

    def _add_photos(self) -> None:
        photos = []
        for name, color in (("a.jpg", "red"), ("b.jpg", "blue")):
            path = self.tmp / name
            Image.new("RGB", (120, 80), color).save(path)
            photos.append(read_photo(path))
        self.app.photos = photos
        self.app.out_dir_var.set(str(self.tmp / "out"))
        self.app.template_var.set("IMG_{n:000}{ext}")

    def test_resize_modes_are_width_and_percent(self) -> None:
        self.assertEqual(
            tuple(gui.RESIZE_CHOICES), ("不缩放", "限制宽度", "按百分比"))
        self.assertEqual(self.app.resize_mode_var.get(), "限制宽度")

    def test_preview_populates_rows(self) -> None:
        self._add_photos()
        self.app.preview()

        rows = self.app.tree.get_children()
        self.assertEqual(len(rows), 2)
        values = [self.app.tree.item(row)["values"] for row in rows]
        self.assertEqual([value[2] for value in values],
                         ["IMG_001.jpg", "IMG_002.jpg"])
        self.assertEqual([value[3] for value in values],
                         ["可以执行", "可以执行"])

    def test_blank_output_uses_source_handled(self) -> None:
        self._add_photos()
        self.app.out_dir_var.set("")
        self.app.preview()
        self.assertIsNotNone(self.app.plan)
        assert self.app.plan is not None
        for item in self.app.plan:
            self.assertEqual(item.target.parent.name, "handled")
            self.assertEqual(item.target.parent.parent, self.tmp)

    def test_blank_pdf_path_resolves_beside_output(self) -> None:
        self._add_photos()
        self.app.out_dir_var.set("")
        self.app.pdf_enabled_var.set(True)
        self.app.pdf_path_var.set("")

        captured = {}

        def fake_start(plan, settings):
            captured["plan"] = plan
            captured["settings"] = settings

        with mock.patch.object(
            self.app, "_start_job", side_effect=fake_start
        ):
            self.app.execute()

        settings = captured["settings"]
        self.assertIsNotNone(settings.pdf_path)
        self.assertEqual(settings.pdf_path.parent.name, "handled")
        self.assertEqual(settings.pdf_path.parent.parent, self.tmp)
        self.assertEqual(settings.pdf_path.name, "album.pdf")

    def test_worker_processes_in_pool_and_keeps_pdf_order(self) -> None:
        self._add_photos()
        self.app.pdf_enabled_var.set(True)
        self.app.pdf_path_var.set(str(self.tmp / "album.pdf"))
        self.app.resize_mode_var.set("不缩放")
        self.app.format_var.set("保持原格式")

        settings = self.app._read_settings()
        self.assertIsNotNone(settings)
        assert settings is not None
        plan = gui.plan_outputs(
            self.app.photos, settings.template, settings.start_index,
            settings.sort_mode, settings.out_dir, settings.out_format,
            settings.overwrite)

        captured: list[Path] = []

        def fake_build_pdf(paths, pdf_path, margin=18.0):
            captured.extend(paths)
            Path(pdf_path).write_bytes(b"%PDF-fake")

        with mock.patch.object(gui, "build_pdf", side_effect=fake_build_pdf):
            self.app._run_worker(plan, settings, threading.Event())

        events = []
        while True:
            try:
                events.append(self.app.events.get_nowait())
            except queue.Empty:
                break
        summaries = [event[1] for event in events if event[0] == "job_done"]
        self.assertEqual(len(summaries), 1)
        summary = summaries[0]
        self.assertEqual(summary["done"], 2)
        self.assertEqual(summary["failures"], [])
        self.assertEqual(captured, [item.target for item in plan])
        for item in plan:
            self.assertTrue(item.target.exists())

    def test_remove_selected_keeps_file_on_disk(self) -> None:
        self._add_photos()
        self.app._refresh_rows()
        first = self.app.photos[0].path
        self.app.tree.selection_set(str(first))
        self.app.remove_selected()
        self.assertEqual(len(self.app.photos), 1)
        self.assertTrue(first.exists())

    def test_invalid_template_shows_error(self) -> None:
        self._add_photos()
        with mock.patch.object(gui.messagebox, "showerror") as showerror:
            self.app.template_var.set("{foo}")
            self.app.preview()
        self.assertTrue(showerror.called)
        self.assertIsNone(self.app.plan)


class HighDpiTests(unittest.TestCase):
    def test_ui_scale_for_dpi(self) -> None:
        self.assertEqual(gui.ui_scale_for_dpi(96.0), 1.0)
        self.assertAlmostEqual(gui.ui_scale_for_dpi(120.0), 1.25)
        self.assertAlmostEqual(gui.ui_scale_for_dpi(144.0), 1.5)
        self.assertEqual(gui.ui_scale_for_dpi(48.0), 1.0)
        self.assertEqual(gui.ui_scale_for_dpi(1000.0), 3.0)

    def test_high_dpi_layout_uses_scaled_sizes(self) -> None:
        if tk is None:
            self.skipTest(f"tkinter 不可用：{TK_IMPORT_ERROR}")
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"无可用显示环境：{exc}")
        root.withdraw()

        app = None
        try:
            with mock.patch.object(gui, "detect_dpi", return_value=144.0):
                app = gui.App(root)
            self.assertAlmostEqual(app.ui_scale, 1.5)
            # 设计宽 300 的列在高 DPI 下应变为 450
            self.assertEqual(int(app.tree.column("file", "width")), 450)
        finally:
            if app is not None:
                try:
                    app._on_close()
                except tk.TclError:
                    pass
            else:
                root.destroy()


if __name__ == "__main__":
    unittest.main()
