"""事务日志与撤销的单元测试。

覆盖：改名可逆、内容改写可逆（逐字节）、转格式改后缀可逆、
文件被改动过则拒绝还原、撤销不能重复、备份可关闭。
"""
from __future__ import annotations

import shutil
import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

import imgtoolbox_core as core  # noqa: E402
import imgtoolbox_journal as journal_mod  # noqa: E402


def tearDownModule() -> None:
    shutil.rmtree(ROOT / ".test-tmp", True)


class UndoTestCase(unittest.TestCase):
    def setUp(self) -> None:
        base = ROOT / ".test-tmp"
        base.mkdir(exist_ok=True)
        self.tmp = base / f"undo-{uuid.uuid4().hex}"
        self.tmp.mkdir()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.store = journal_mod.UndoStore(self.tmp / "store")
        self.journal = self.store.create(label="测试")

    def write_image(self, name: str, size=(120, 80), fmt="JPEG") -> Path:
        path = self.tmp / name
        Image.new("RGB", size, "red").save(path, fmt)
        return path


class RenameUndoTests(UndoTestCase):
    def test_rename_is_reversible(self) -> None:
        path = self.write_image("a.jpg")
        photo = core.read_photo(path)
        rule = core.RenameRule(prefix_on=True, prefix="new_")
        plan = core.plan_rename([photo], rule, in_place=True)
        core.execute_rename(plan, in_place=True, journal=self.journal)

        renamed = self.tmp / "new_a.jpg"
        self.assertTrue(renamed.exists())
        self.assertEqual(len(self.journal.entries), 1)

        result = journal_mod.undo_journal(self.journal)
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(result.restored, [str(path)])
        self.assertTrue(path.exists())
        self.assertFalse(renamed.exists())

    def test_undo_cannot_run_twice(self) -> None:
        path = self.write_image("a.jpg")
        photo = core.read_photo(path)
        rule = core.RenameRule(prefix_on=True, prefix="new_")
        plan = core.plan_rename([photo], rule, in_place=True)
        core.execute_rename(plan, in_place=True, journal=self.journal)
        journal_mod.undo_journal(self.journal)

        self.assertTrue(self.journal.undone)
        self.assertIsNone(self.store.latest())
        again = journal_mod.undo_journal(self.journal)
        self.assertEqual(again.restored, [])

    def test_rename_undo_skips_when_original_name_taken(self) -> None:
        path = self.write_image("a.jpg")
        photo = core.read_photo(path)
        rule = core.RenameRule(prefix_on=True, prefix="new_")
        plan = core.plan_rename([photo], rule, in_place=True)
        core.execute_rename(plan, in_place=True, journal=self.journal)

        # 原名又被别的文件占了：不能直接改名回去
        (self.tmp / "a.jpg").write_bytes("占位".encode("utf-8"))

        result = journal_mod.undo_journal(self.journal)
        self.assertFalse(result.ok is True and not result.skipped)
        self.assertEqual(len(result.skipped), 1)
        self.assertTrue((self.tmp / "new_a.jpg").exists())


class RewriteUndoTests(UndoTestCase):
    def test_resize_is_reversible_byte_for_byte(self) -> None:
        path = self.write_image("a.jpg", (200, 100))
        original = path.read_bytes()
        photo = core.read_photo(path)

        spec = core.ResizeSpec(mode="width", value="100")
        plan = core.plan_resize([photo], spec, in_place=True)
        core.process_photo(
            photo, plan[0].target,
            resize_spec=spec, in_place=True,
            journal=self.journal)

        with Image.open(path) as image:
            self.assertEqual(image.size, (100, 50))
        self.assertEqual(len(self.journal.entries), 1)

        result = journal_mod.undo_journal(self.journal)
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(path.read_bytes(), original)
        with Image.open(path) as image:
            self.assertEqual(image.size, (200, 100))

    def test_format_change_with_new_extension_is_reversible(self) -> None:
        path = self.write_image("a.png", (120, 80), "PNG")
        original = path.read_bytes()
        photo = core.read_photo(path)

        spec = core.FormatSpec(format="jpeg", quality=92, change_ext=True)
        plan = core.plan_format([photo], spec, in_place=True)
        core.process_photo(
            photo, plan[0].target,
            format_spec=spec, in_place=True,
            journal=self.journal)

        converted = self.tmp / "a.jpg"
        self.assertTrue(converted.exists())
        self.assertFalse(path.exists())

        result = journal_mod.undo_journal(self.journal)
        self.assertTrue(result.ok, result.errors)
        self.assertTrue(path.exists())
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(converted.exists())

    def test_undo_skips_file_modified_after_the_operation(self) -> None:
        path = self.write_image("a.jpg", (200, 100))
        original = path.read_bytes()
        photo = core.read_photo(path)

        spec = core.ResizeSpec(mode="width", value="100")
        plan = core.plan_resize([photo], spec, in_place=True)
        core.process_photo(
            photo, plan[0].target,
            resize_spec=spec, in_place=True,
            journal=self.journal)

        # 执行完用户又改了文件：不能把用户的新内容覆盖掉
        edited = "用户后来改的内容".encode("utf-8")
        path.write_bytes(edited)

        result = journal_mod.undo_journal(self.journal)
        self.assertEqual(len(result.skipped), 1)
        self.assertEqual(path.read_bytes(), edited)
        self.assertNotEqual(path.read_bytes(), original)

    def test_backup_disabled_records_nothing(self) -> None:
        path = self.write_image("a.jpg", (200, 100))
        photo = core.read_photo(path)
        spec = core.ResizeSpec(mode="width", value="100")
        plan = core.plan_resize([photo], spec, in_place=True)
        core.process_photo(
            photo, plan[0].target,
            resize_spec=spec, in_place=True,
            journal=self.journal, backup=False)

        self.assertEqual(self.journal.entries, [])
        self.assertIsNone(self.store.latest())

    def test_copy_mode_touches_nothing(self) -> None:
        path = self.write_image("a.jpg", (200, 100))
        original = path.read_bytes()
        photo = core.read_photo(path)
        outdir = self.tmp / "out"
        outdir.mkdir()

        spec = core.ResizeSpec(mode="width", value="100")
        plan = core.plan_resize([photo], spec, in_place=False, out_dir=outdir)
        core.process_photo(
            photo, plan[0].target,
            resize_spec=spec, in_place=False,
            journal=self.journal)

        self.assertEqual(self.journal.entries, [])
        self.assertEqual(path.read_bytes(), original)


class StoreTests(UndoTestCase):
    def test_latest_picks_newest_not_undone(self) -> None:
        first = self.store.create(label="第一次")
        first.add_rename(self.tmp / "a", self.tmp / "b")
        first.save()
        second = self.store.create(label="第二次")
        second.add_rename(self.tmp / "c", self.tmp / "d")
        second.save()

        latest = self.store.latest()
        self.assertIsNotNone(latest)
        self.assertEqual(latest.label, "第二次")

        journal_mod.undo_journal(latest)
        self.assertEqual(self.store.latest().label, "第一次")

    def test_summary_and_backup_size(self) -> None:
        source = self.write_image("a.jpg", (200, 100))
        backup = self.journal.backup_source(source)
        self.assertIsNotNone(backup)
        self.assertTrue(backup.exists())
        self.journal.add_rewrite(
            source=source, target=source, backup=backup)
        self.assertGreater(self.journal.backup_size(), 0)
        self.assertIn("改写", self.journal.summary())

    def test_estimate_backup_size(self) -> None:
        source = self.write_image("a.jpg", (200, 100))
        size = journal_mod.estimate_backup_size([source])
        self.assertEqual(size, source.stat().st_size)


if __name__ == "__main__":
    unittest.main()
