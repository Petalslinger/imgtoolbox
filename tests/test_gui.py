"""GUI 冒烟测试：验证四个分区、勾选、预览与执行确认（不启动 mainloop）。

没有可用显示环境时自动跳过。
"""
from __future__ import annotations

import os
import shutil
import sys
import time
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
from imgtoolbox_core import path_key, read_photo  # noqa: E402


def tearDownModule() -> None:
    base = ROOT / ".test-tmp"
    shutil.rmtree(base, True)


class GuiPreviewTests(unittest.TestCase):
    def setUp(self) -> None:
        if tk is None:
            self.skipTest(f"tkinter 不可用：{TK_IMPORT_ERROR}")
        base = ROOT / ".test-tmp"
        base.mkdir(exist_ok=True)
        self.tmp = base / f"gui-{uuid.uuid4().hex}"
        self.tmp.mkdir()
        self.addCleanup(shutil.rmtree, self.tmp, True)

        # 撤销数据写到临时目录，别污染用户真实的 %LOCALAPPDATA%
        previous = os.environ.get("IMGBOX_UNDO_DIR")
        os.environ["IMGBOX_UNDO_DIR"] = str(self.tmp / "undo")
        self.addCleanup(self._restore_undo_dir, previous)

        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"无可用显示环境：{exc}")
        self.root.withdraw()
        self.app = gui.App(self.root)
        self.addCleanup(self._close)

    def _restore_undo_dir(self, previous: str | None) -> None:
        if previous is None:
            os.environ.pop("IMGBOX_UNDO_DIR", None)
        else:
            os.environ["IMGBOX_UNDO_DIR"] = previous

    def _close(self) -> None:
        try:
            self.app._on_close()
        except tk.TclError:
            pass

    def _wait_until_idle(self, timeout: float = 30.0) -> None:
        """等后台任务结束（任务在子线程里跑）。"""
        deadline = time.monotonic() + timeout
        while self.app.busy and time.monotonic() < deadline:
            self.root.update()
            time.sleep(0.02)
        self.root.update()

    def _add_photos(self, *names: str) -> list[Path]:
        paths = []
        for name in names:
            path = self.tmp / name
            Image.new("RGB", (120, 80), "red").save(path)
            paths.append(path)
        self.app.photos = [read_photo(path) for path in paths]
        self.app.selected = {
            path_key(photo.path) for photo in self.app.photos}
        self.app._refresh_all()
        return paths

    def test_four_tabs_exist(self) -> None:
        self.assertEqual(len(self.app.notebook.tabs()), 4)
        titles = [
            self.app.notebook.tab(tab, "text")
            for tab in self.app.notebook.tabs()
        ]
        self.assertEqual(
            titles, ["批量重命名", "改分辨率", "转格式", "导出 PDF"])

    def test_default_is_in_place(self) -> None:
        self.assertTrue(self.app.in_place_var.get())
        self.assertEqual(
            tuple(gui.RESIZE_CHOICES.values()),
            ("width", "height", "percent"))
        self.assertEqual(
            tuple(gui.FORMAT_CHOICES.values()), ("png", "jpeg", "webp"))

    def test_rename_preview_populates_rows(self) -> None:
        self._add_photos("a.jpg", "b.jpg")
        self.app.replace_on_var.set(True)
        self.app.find_var.set("a")
        self.app.replace_with_var.set("x")
        self.app._refresh_all()

        rows = self.app.tree.get_children()
        self.assertEqual(len(rows), 2)
        values = [self.app.tree.item(row)["values"] for row in rows]
        self.assertEqual([value[3] for value in values],
                         ["x.jpg", "（不变）"])
        self.assertEqual([value[4] for value in values],
                         ["可以执行", "无需处理"])

    def test_unselected_rows_are_excluded(self) -> None:
        paths = self._add_photos("a.jpg", "b.jpg")
        self.app._toggle_row(str(paths[0]))
        self.assertEqual(len(self.app._selected_photos()), 1)
        self.assertIsNotNone(self.app.plan)
        self.assertEqual(len(self.app.plan or []), 1)

    def test_plan_targets_are_in_place(self) -> None:
        self._add_photos("a.jpg")
        self.app.replace_on_var.set(True)
        self.app.find_var.set("a")
        self.app.replace_with_var.set("x")
        self.app._refresh_all()
        item = (self.app.plan or [])[0]
        self.assertEqual(item.target, self.tmp / "x.jpg")

    def test_in_place_needs_confirmation(self) -> None:
        self._add_photos("a.jpg")
        self.app.replace_on_var.set(True)
        self.app.find_var.set("a")
        self.app.replace_with_var.set("x")
        self.app._refresh_all()

        with (
            mock.patch.object(
                gui.messagebox, "askyesno", return_value=False) as ask,
            mock.patch.object(self.app, "_start_job") as start,
        ):
            self.app.execute()
        ask.assert_called_once()
        start.assert_not_called()

        with (
            mock.patch.object(
                gui.messagebox, "askyesno", return_value=True),
            mock.patch.object(self.app, "_start_job") as start,
        ):
            self.app.execute()
        start.assert_called_once()

    def test_pdf_default_path_and_page_preview(self) -> None:
        self._add_photos("a.jpg")
        self.app.notebook.select(3)
        self.app._refresh_all()
        self.assertIsNotNone(self.app.pdf_target)
        assert self.app.pdf_target is not None
        self.assertEqual(
            self.app.pdf_target.name, f"{self.tmp.name}.pdf")
        self.assertEqual((self.app.plan or [])[0].page_index, 1)

    def test_pdf_defaults_to_jpeg_conversion(self) -> None:
        self._add_photos("a.png")
        self.app.notebook.select(3)
        self.app._refresh_all()
        self.assertTrue(self.app.pdf_jpeg_var.get())
        self.assertEqual(
            self.app.pdf_quality_var.get(), gui.QUALITY_DEFAULT)
        self.assertEqual(
            self.app._read_pdf_jpeg_quality(), gui.QUALITY_DEFAULT)
        self.assertIn(
            "PNG/WebP 转 JPEG",
            self.app.tab_summary_vars["pdf"].get())
        self.assertEqual(
            str(self.app.pdf_quality_spin.cget("state")), "normal")

        self.app.pdf_jpeg_var.set(False)
        self.assertIsNone(self.app._read_pdf_jpeg_quality())
        self.app._update_dynamic_states()
        self.assertEqual(
            str(self.app.pdf_quality_spin.cget("state")), "disabled")

    def test_manual_sort_move(self) -> None:
        paths = self._add_photos("a.jpg", "b.jpg")
        self.app.sort_var.set("手动排序")
        self.app._on_sort_changed()
        self.assertEqual([photo.path.name for photo in self.app.photos],
                         ["a.jpg", "b.jpg"])

        self.app.tree.selection_set(str(paths[1]))
        self.app.tree.focus(str(paths[1]))
        self.app._move_current(-1)
        self.assertEqual([photo.path.name for photo in self.app.photos],
                         ["b.jpg", "a.jpg"])

        self.app._reset_order()
        self.assertEqual([photo.path.name for photo in self.app.photos],
                         ["a.jpg", "b.jpg"])

    def test_clear_keeps_settings(self) -> None:
        self._add_photos("a.jpg")
        self.app.prefix_var.set("keep_")
        with mock.patch.object(
                gui.messagebox, "askyesno", return_value=True):
            self.app.clear()
        self.assertEqual(self.app.photos, [])
        self.assertEqual(self.app.prefix_var.get(), "keep_")

    def test_remove_selected_keeps_file_on_disk(self) -> None:
        paths = self._add_photos("a.jpg")
        self.app.tree.selection_set(str(paths[0]))
        self.app.remove_selected()
        self.assertEqual(len(self.app.photos), 0)
        self.assertTrue(paths[0].exists())

    def _wait_for_preview(self, timeout: float = 5.0) -> None:
        """预览改成后台线程解码，这里等它出现在界面上。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.app._preview_window is not None:
                return
            self.root.update()
            time.sleep(0.01)
        self.fail("预览窗口没有在超时时间内出现")

    def test_double_click_preview_opens_window(self) -> None:
        self._add_photos("a.jpg")
        self.app._show_preview(self.app.photos[0])
        self._wait_for_preview()
        try:
            assert self.app._preview_window is not None
            self.assertTrue(self.app._preview_window.winfo_exists())
            self.assertEqual(
                self.app._preview_window.title(), "图片预览 - a.jpg")
            self.assertIsNotNone(self.app._preview_image)
            self.app._preview_window.withdraw()
        finally:
            self.app._close_preview()
        self.assertIsNone(self.app._preview_window)
        self.assertIsNone(self.app._preview_image)

    def test_preview_ignores_stale_request(self) -> None:
        # 连续双击两张图时，过期的那次解码结果要丢掉
        self._add_photos("a.jpg", "b.jpg")
        self.app._show_preview(self.app.photos[0])
        self.app._show_preview(self.app.photos[1])
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.root.update()
            window = self.app._preview_window
            if window is not None and "b.jpg" in window.title():
                break
            time.sleep(0.01)
        self.assertIsNotNone(self.app._preview_window)
        self.assertIn("b.jpg", self.app._preview_window.title())
        self.app._close_preview()

    def test_apply_path_updates_does_not_read_disk(self) -> None:
        # 原位处理完成后，文件池要直接用已知信息更新，不能再读一遍盘
        paths = self._add_photos("a.jpg")
        with mock.patch.object(
                gui, "read_photo",
                side_effect=AssertionError("不该再读盘")):
            self.app._apply_path_updates([
                gui.FileUpdate(
                    old_path=str(paths[0]),
                    new_path=str(paths[0]),
                    width=320,
                    height=240,
                    image_format="png",
                )
            ])
        updated = self.app.photos[0]
        self.assertEqual(updated.width, 320)
        self.assertEqual(updated.height, 240)
        self.assertEqual(updated.image_format, "png")
        self.assertEqual(updated.path, paths[0])

    def test_undo_restores_in_place_resize(self) -> None:
        # 端到端：原地改分辨率 -> 撤销 -> 文件逐字节还原
        paths = self._add_photos("a.jpg")
        original = paths[0].read_bytes()

        self.app.notebook.select(self.app.tab_frames["resize"])
        self.app.resize_mode_var.set("按宽度")
        self.app.resize_value_var.set("60")
        self.app.in_place_var.set(True)
        self.app._refresh_all()

        with mock.patch.object(
                gui.messagebox, "askyesno", return_value=True):
            self.app.execute()
        self._wait_until_idle()

        with Image.open(paths[0]) as image:
            self.assertEqual(image.size, (60, 40))
        self.assertEqual(
            str(self.app.undo_button.cget("state")), "normal")

        with mock.patch.object(
                gui.messagebox, "askyesno", return_value=True):
            self.app.undo_last()
        self._wait_until_idle()

        self.assertEqual(paths[0].read_bytes(), original)
        with Image.open(paths[0]) as image:
            self.assertEqual(image.size, (120, 80))
        self.assertEqual(
            str(self.app.undo_button.cget("state")), "disabled")

    def test_invalid_rule_shows_error(self) -> None:
        self._add_photos("a.jpg")
        with mock.patch.object(gui.messagebox, "showerror") as showerror:
            self.app.replace_on_var.set(True)
            self.app.regex_var.set(True)
            self.app.find_var.set("(")
            self.app._refresh_all()
            self.app.preview()
        self.assertTrue(showerror.called)
        self.assertEqual(self.app.plan, [])

    def _set_custom_names(self, *names: str) -> None:
        self.app.custom_names_text.delete("1.0", "end")
        self.app.custom_names_text.insert("1.0", "\n".join(names))
        self.app.custom_names_text.edit_modified(False)
        self.app.custom_on_var.set(True)
        self.app._refresh_all()

    def test_custom_rename_preview_and_manual_reorder(self) -> None:
        paths = self._add_photos("a.jpg", "b.jpg")
        self._set_custom_names("one", "two")
        rows = self.app.tree.get_children()
        values = [self.app.tree.item(row)["values"] for row in rows]
        self.assertEqual([value[3] for value in values],
                         ["one.jpg", "two.jpg"])

        # 排序之后允许手动调整：把 b 上移，名称按新顺序重新对应
        self.app.tree.selection_set(str(paths[1]))
        self.app.tree.focus(str(paths[1]))
        self.app._move_current(-1)
        values = [
            self.app.tree.item(row)["values"]
            for row in self.app.tree.get_children()
        ]
        self.assertEqual([value[1] for value in values],
                         ["b.jpg", "a.jpg"])
        self.assertEqual([value[3] for value in values],
                         ["one.jpg", "two.jpg"])

    def test_custom_sort_by_original_name_enables_manual_move(self) -> None:
        self._add_photos("b.jpg", "a.jpg")
        self.app._sort_by_original_name()
        self.assertEqual(
            [photo.path.name for photo in self.app.photos],
            ["a.jpg", "b.jpg"])
        self.assertEqual(self.app.sort_var.get(), "手动排序")
        self.assertEqual(
            str(self.app.move_up_button.cget("state")), "normal")

    def test_custom_one_line_with_numbering(self) -> None:
        self._add_photos("a.jpg", "b.jpg")
        self._set_custom_names("封面")
        self.app.number_on_var.set(True)
        self.app._refresh_all()
        rows = self.app.tree.get_children()
        values = [self.app.tree.item(row)["values"] for row in rows]
        self.assertEqual(
            [value[3] for value in values],
            ["封面_001.jpg", "封面_002.jpg"])

    def test_custom_mode_disables_replace_and_ignores_bad_regex(self) -> None:
        self._add_photos("a.jpg")
        self.app.replace_on_var.set(True)
        self.app.regex_var.set(True)
        self.app.find_var.set("(")
        self._set_custom_names("x")
        self.assertEqual(self.app.plan_errors, [])
        self.assertEqual(
            str(self.app.rename_replace_widgets[0].cget("state")),
            "disabled")

    def test_custom_name_count_mismatch_blocks_execution(self) -> None:
        self._add_photos("a.jpg", "b.jpg")
        self._set_custom_names("one", "two", "three")
        self.assertTrue(self.app.plan_errors)
        self.assertEqual(self.app.plan, [])

    def test_folder_name_mode_preview(self) -> None:
        self._add_photos("a.jpg")
        self.app.folder_name_var.set(True)
        self.app._on_folder_name_toggle()
        self.app._refresh_all()
        values = [
            self.app.tree.item(row)["values"]
            for row in self.app.tree.get_children()
        ]
        self.assertEqual(
            [value[3] for value in values],
            [f"{self.tmp.name}.jpg"])
        self.assertIn(
            self.tmp.name, self.app.tab_summary_vars["rename"].get())
        self.assertEqual(
            str(self.app.custom_check.cget("state")), "disabled")
        self.assertEqual(
            str(self.app.rename_replace_widgets[0].cget("state")),
            "disabled")

    def test_folder_name_mode_with_numbering(self) -> None:
        self._add_photos("a.jpg", "b.jpg")
        self.app.folder_name_var.set(True)
        self.app._on_folder_name_toggle()
        self.app.number_on_var.set(True)
        self.app._refresh_all()
        values = [
            self.app.tree.item(row)["values"]
            for row in self.app.tree.get_children()
        ]
        self.assertEqual(
            [value[3] for value in values],
            [f"{self.tmp.name}_001.jpg", f"{self.tmp.name}_002.jpg"])

    def test_folder_name_and_custom_modes_are_exclusive(self) -> None:
        self._add_photos("a.jpg")
        self._set_custom_names("x")
        self.app.folder_name_var.set(True)
        self.app._on_folder_name_toggle()
        self.assertFalse(self.app.custom_on_var.get())
        self.assertFalse(self.app.page_pad_var.get())

    def test_page_pad_preview_and_mode_state(self) -> None:
        self._add_photos(
            "12345_p1.jpg", "12345_p2.jpg", "cover.jpg")
        self.app.page_pad_var.set(True)
        self.app._refresh_all()
        values = [
            self.app.tree.item(row)["values"]
            for row in self.app.tree.get_children()
        ]
        self.assertEqual(
            [value[3] for value in values],
            ["12345_p001.jpg", "12345_p002.jpg", "（不变）"])
        self.assertEqual(
            str(self.app.custom_check.cget("state")), "disabled")
        self.assertEqual(
            str(self.app.custom_names_text.cget("state")), "disabled")

    def test_page_pad_and_custom_modes_are_exclusive(self) -> None:
        self._add_photos("a.jpg")
        self._set_custom_names("x")
        self.app.page_pad_var.set(True)
        self.app._on_page_pad_toggle()
        self.assertFalse(self.app.custom_on_var.get())

        self.app._apply_sequential_numbering()
        self.assertFalse(self.app.page_pad_var.get())
        self.assertTrue(self.app.custom_on_var.get())

    def test_sequential_numbering_preset(self) -> None:
        self._add_photos(
            "12345_p10.jpg", "12345_p1.jpg", "12345_p2.jpg")
        self.app._apply_sequential_numbering()

        self.assertEqual(
            [photo.path.name for photo in self.app.photos],
            ["12345_p1.jpg", "12345_p2.jpg", "12345_p10.jpg"])
        self.assertEqual(
            self.app.custom_names_text.get("1.0", "end-1c"),
            "12345_p")
        self.assertEqual(self.app.number_start_var.get(), "1")
        self.assertEqual(self.app.number_pad_var.get(), "3")
        self.assertEqual(self.app.number_sep_var.get(), "")
        self.assertEqual(self.app.sort_var.get(), "手动排序")

        values = [
            self.app.tree.item(row)["values"]
            for row in self.app.tree.get_children()
        ]
        self.assertEqual(
            [value[3] for value in values],
            ["12345_p001.jpg", "12345_p002.jpg", "12345_p003.jpg"])

    def test_sequential_numbering_starts_from_first_page(self) -> None:
        self._add_photos("12345_p1.jpg", "12345_p0.jpg")
        self.app._apply_sequential_numbering()
        self.assertEqual(self.app.number_start_var.get(), "0")
        values = [
            self.app.tree.item(row)["values"]
            for row in self.app.tree.get_children()
        ]
        self.assertEqual(
            [value[3] for value in values],
            ["12345_p000.jpg", "12345_p001.jpg"])


class PreviewPositionTests(unittest.TestCase):
    def test_opens_below_and_right_of_pointer(self) -> None:
        self.assertEqual(
            gui.preview_position(100, 100, 400, 300, 1920, 1080, 12),
            (112, 112))

    def test_flips_near_right_and_bottom_edges(self) -> None:
        self.assertEqual(
            gui.preview_position(1900, 100, 400, 300, 1920, 1080, 12),
            (1488, 112))
        self.assertEqual(
            gui.preview_position(100, 1000, 400, 300, 1920, 1080, 12),
            (112, 688))

    def test_clamps_oversized_window(self) -> None:
        self.assertEqual(
            gui.preview_position(10, 10, 3000, 2000, 1920, 1080, 12),
            (0, 0))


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
            # 设计宽 290 的列在高 DPI 下应变为 435
            self.assertEqual(int(app.tree.column("file", "width")), 435)
        finally:
            if app is not None:
                try:
                    app._on_close()
                except tk.TclError:
                    pass
            else:
                root.destroy()


class ProgressThrottleTests(unittest.TestCase):
    def test_throttle_merges_events_but_keeps_the_last(self) -> None:
        throttle = gui.ProgressThrottle(interval=10.0)
        self.assertTrue(throttle.should_emit(1, 100))
        self.assertFalse(throttle.should_emit(2, 100))
        self.assertTrue(throttle.should_emit(100, 100))


if __name__ == "__main__":
    unittest.main()
