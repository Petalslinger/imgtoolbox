"""imgtoolbox_core 的单元测试。

运行：
    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import re
import shutil
import sys
import unittest
import uuid
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image, ImageOps  # noqa: E402

import imgtoolbox_core as core  # noqa: E402


def write_image(
    path: Path,
    size: tuple[int, int] = (100, 80),
    color: object = "red",
    mode: str = "RGB",
    exif: Image.Exif | None = None,
    image_format: str | None = None,
) -> Path:
    image = Image.new(mode, size, color)
    kwargs = {"exif": exif.tobytes()} if exif is not None else {}
    if image_format:
        kwargs["format"] = image_format
    image.save(path, **kwargs)
    return path


def photo_at(
    name: str = "a.jpg",
    width: int = 800,
    height: int = 600,
    modified: datetime | None = None,
    taken: datetime | None = None,
) -> core.Photo:
    return core.Photo(
        path=Path(name),
        width=width,
        height=height,
        taken=taken,
        modified=modified or datetime(2024, 5, 6, 7, 8, 9),
    )


def tearDownModule() -> None:
    base = ROOT / ".test-tmp"
    shutil.rmtree(base, True)


class TempDirTestCase(unittest.TestCase):
    """把临时目录放在项目内，避免受系统临时目录 ACL/清理策略影响。"""

    def setUp(self) -> None:
        base = ROOT / ".test-tmp"
        base.mkdir(exist_ok=True)
        self.tmp = base / f"case-{uuid.uuid4().hex}"
        self.tmp.mkdir()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def photos(self, *names: str) -> list[core.Photo]:
        return [
            core.read_photo(write_image(self.tmp / name))
            for name in names
        ]

    def assertNoTemps(self, folder: Path) -> None:
        leftovers = [
            path.name for path in folder.iterdir()
            if path.name.startswith(".imgtoolbox-")
        ]
        self.assertEqual(leftovers, [])


class RenameRuleTests(TempDirTestCase):
    def test_no_rules_keeps_name(self) -> None:
        self.assertEqual(
            core.apply_rename_rules("IMG_001", 0, 3, core.RenameRule()),
            "IMG_001")

    def test_literal_replace_case_sensitive(self) -> None:
        rule = core.RenameRule(
            replace_on=True, find="IMG", replace_with="PHOTO",
            case_sensitive=True)
        self.assertEqual(
            core.apply_rename_rules("IMG_001_img", 0, 1, rule),
            "PHOTO_001_img")

    def test_literal_replace_case_insensitive(self) -> None:
        rule = core.RenameRule(
            replace_on=True, find="img", replace_with="x")
        self.assertEqual(
            core.apply_rename_rules("IMG_001_img", 0, 1, rule),
            "x_001_x")

    def test_regex_replace(self) -> None:
        rule = core.RenameRule(
            replace_on=True, use_regex=True,
            find=r"(\d+)", replace_with=r"num_\1")
        self.assertEqual(
            core.apply_rename_rules("IMG_001", 0, 1, rule), "IMG_num_001")

    def test_prefix(self) -> None:
        rule = core.RenameRule(prefix_on=True, prefix="out_")
        self.assertEqual(
            core.apply_rename_rules("a", 0, 1, rule), "out_a")

    def test_number_suffix_ascending(self) -> None:
        rule = core.RenameRule(
            number_on=True, start_at=5, step_by=2, pad_to=3,
            number_pos="suffix", number_order="asc", number_sep="_")
        self.assertEqual(
            core.apply_rename_rules("pic", 0, 3, rule), "pic_005")
        self.assertEqual(
            core.apply_rename_rules("pic", 1, 3, rule), "pic_007")
        self.assertEqual(
            core.apply_rename_rules("pic", 2, 3, rule), "pic_009")

    def test_number_prefix_descending(self) -> None:
        rule = core.RenameRule(
            number_on=True, start_at=1, step_by=1, pad_to=2,
            number_pos="prefix", number_order="desc", number_sep="-")
        self.assertEqual(
            core.apply_rename_rules("pic", 0, 3, rule), "03-pic")
        self.assertEqual(
            core.apply_rename_rules("pic", 2, 3, rule), "01-pic")

    def test_rules_apply_in_order(self) -> None:
        rule = core.RenameRule(
            replace_on=True, find="a", replace_with="b",
            prefix_on=True, prefix="x_",
            number_on=True, number_pos="suffix", number_sep="")
        self.assertEqual(
            core.apply_rename_rules("a", 0, 2, rule), "x_b001")

    def test_validate_rule(self) -> None:
        self.assertEqual(core.validate_rename_rule(core.RenameRule()), [])
        errors = core.validate_rename_rule(core.RenameRule(
            replace_on=True, use_regex=True, find="(", replace_with="x"))
        self.assertTrue(any("正则" in error for error in errors))
        errors = core.validate_rename_rule(core.RenameRule(
            number_on=True, pad_to=20))
        self.assertTrue(any("补零" in error for error in errors))
        errors = core.validate_rename_rule(core.RenameRule(
            number_on=True, step_by=0))
        self.assertTrue(any("步长" in error for error in errors))

    def test_custom_one_line_is_unified_base(self) -> None:
        photo = self.photos("old.jpg")[0]
        rule = core.RenameRule(
            custom_on=True, custom_names=("封面",),
            number_on=True, start_at=1, pad_to=2, number_pos="suffix")
        self.assertEqual(
            core.custom_name_for(photo, 0, 3, rule), "封面_01.jpg")
        self.assertEqual(
            core.custom_name_for(photo, 2, 3, rule), "封面_03.jpg")

    def test_custom_mode_ignores_replace_and_regex(self) -> None:
        # ① 查找替换在自定义模式下不参与，非法正则也不应阻止改名
        photo = self.photos("old.jpg")[0]
        rule = core.RenameRule(
            custom_on=True, custom_names=("新名",),
            replace_on=True, use_regex=True, find="(",
            replace_with="ignored")
        self.assertEqual(core.validate_rename_rule(rule), [])
        self.assertEqual(
            core.custom_name_for(photo, 0, 1, rule), "新名.jpg")

    def test_split_custom_name(self) -> None:
        self.assertEqual(
            core.split_custom_name("封面.png", ".jpg"), ("封面", ".png"))
        self.assertEqual(
            core.split_custom_name("封面", ".jpg"), ("封面", ".jpg"))
        self.assertEqual(
            core.split_custom_name("v1.2", ".webp"), ("v1.2", ".webp"))
        self.assertEqual(
            core.split_custom_name("照片.JPEG", ".jpg"), ("照片", ".JPEG"))

    def test_validate_custom_names(self) -> None:
        errors = core.validate_rename_rule(
            core.RenameRule(custom_on=True))
        self.assertTrue(any("没有填写" in error for error in errors))
        errors = core.validate_rename_rule(core.RenameRule(
            custom_on=True, custom_names=("  ",)))
        self.assertTrue(any("空格" in error for error in errors))

    def test_pad_page_number(self) -> None:
        self.assertEqual(
            core.pad_page_number("12345_p1"), "12345_p001")
        self.assertEqual(
            core.pad_page_number("12345_p10"), "12345_p010")
        self.assertEqual(
            core.pad_page_number("12345_p001"), "12345_p001")
        self.assertEqual(
            core.pad_page_number("12345_p100"), "12345_p100")
        self.assertEqual(core.pad_page_number("IMG_1"), "IMG_001")
        self.assertEqual(core.pad_page_number("p0"), "p000")
        # 不把版本号或普通单词末尾的数字误当页码
        self.assertEqual(core.pad_page_number("v1.2"), "v1.2")
        self.assertEqual(core.pad_page_number("photo1"), "photo1")
        self.assertEqual(core.pad_page_number("123"), "123")

    def test_validate_page_pad_ignores_other_rules(self) -> None:
        rule = core.RenameRule(
            page_pad_on=True,
            replace_on=True, use_regex=True, find="(",
            number_on=True, step_by=0)
        self.assertEqual(core.validate_rename_rule(rule), [])

    def test_natural_and_lex_sort(self) -> None:
        photos = [photo_at("10.jpg"), photo_at("2.jpg"), photo_at("a.jpg")]
        names = [photo.path.name for photo in
                 core.sort_photos(photos, "name")]
        self.assertEqual(names, ["2.jpg", "10.jpg", "a.jpg"])
        names = [photo.path.name for photo in
                 core.sort_photos(photos, "lex", descending=True)]
        self.assertEqual(names, ["a.jpg", "2.jpg", "10.jpg"])


class RenamePlanTests(TempDirTestCase):
    def test_plan_in_place(self) -> None:
        photos = self.photos("a.jpg", "b.jpg")
        rule = core.RenameRule(prefix_on=True, prefix="x_")
        plan = core.plan_rename(photos, rule)
        self.assertEqual(
            [item.new_name for item in plan], ["x_a.jpg", "x_b.jpg"])
        self.assertEqual(
            [item.target for item in plan],
            [self.tmp / "x_a.jpg", self.tmp / "x_b.jpg"])
        self.assertTrue(all(item.actionable for item in plan))

    def test_custom_names_are_positional_and_literal(self) -> None:
        photos = self.photos("a.jpg", "b.png")
        rule = core.RenameRule(
            custom_on=True, custom_names=("x[1]", "y+2"))
        plan = core.plan_rename(photos, rule)
        self.assertEqual(
            [item.new_name for item in plan], ["x[1].jpg", "y+2.png"])

    def test_custom_full_name_can_change_suffix(self) -> None:
        photos = self.photos("a.jpg")
        rule = core.RenameRule(custom_on=True, custom_names=("封面.png",))
        plan = core.plan_rename(photos, rule)
        self.assertEqual(plan[0].new_name, "封面.png")
        self.assertEqual(plan[0].target, self.tmp / "封面.png")

    def test_custom_one_line_without_numbering_conflicts(self) -> None:
        photos = self.photos("a.jpg", "b.jpg")
        rule = core.RenameRule(custom_on=True, custom_names=("封面",))
        plan = core.plan_rename(photos, rule)
        self.assertEqual(
            {item.status for item in plan}, {core.STATUS_CONFLICT})

    def test_custom_one_line_with_numbering(self) -> None:
        photos = self.photos("a.jpg", "b.jpg")
        rule = core.RenameRule(
            custom_on=True, custom_names=("封面",),
            number_on=True, start_at=1, pad_to=3)
        plan = core.plan_rename(photos, rule)
        self.assertEqual(
            [item.new_name for item in plan],
            ["封面_001.jpg", "封面_002.jpg"])
        self.assertTrue(all(item.actionable for item in plan))

    def test_custom_missing_names_are_invalid(self) -> None:
        photos = self.photos("a.jpg", "b.jpg", "c.jpg")
        rule = core.RenameRule(custom_on=True, custom_names=("x", "y"))
        plan = core.plan_rename(photos, rule)
        self.assertEqual(
            [item.status for item in plan],
            [core.STATUS_OK, core.STATUS_OK, core.STATUS_INVALID])
        self.assertIn("不够用", plan[2].message)

    def test_page_pad_preserves_original_numbers(self) -> None:
        photos = self.photos(
            "12345_p1.jpg", "12345_p2.jpg", "12345_p10.jpg",
            "12345_p100.jpg", "cover.jpg")
        plan = core.plan_rename(
            photos, core.RenameRule(page_pad_on=True))
        self.assertEqual(
            [item.new_name for item in plan],
            ["12345_p001.jpg", "12345_p002.jpg", "12345_p010.jpg",
             "12345_p100.jpg", "cover.jpg"])
        self.assertEqual(
            [item.status for item in plan],
            [core.STATUS_OK, core.STATUS_OK, core.STATUS_OK,
             core.STATUS_SKIP, core.STATUS_SKIP])

    def test_page_pad_wins_over_custom_names(self) -> None:
        photos = self.photos("12345_p1.jpg")
        rule = core.RenameRule(
            page_pad_on=True, custom_on=True, custom_names=("x",))
        plan = core.plan_rename(photos, rule)
        self.assertEqual(plan[0].new_name, "12345_p001.jpg")

    def test_folder_name_mode(self) -> None:
        photos = self.photos("a.jpg")
        rule = core.RenameRule(folder_name_on=True)
        plan = core.plan_rename(photos, rule)
        self.assertEqual(plan[0].new_name, f"{self.tmp.name}.jpg")

    def test_folder_name_mode_with_numbering(self) -> None:
        photos = self.photos("a.jpg", "b.jpg")
        rule = core.RenameRule(
            folder_name_on=True, number_on=True, pad_to=3)
        plan = core.plan_rename(photos, rule)
        self.assertEqual(
            [item.new_name for item in plan],
            [f"{self.tmp.name}_001.jpg", f"{self.tmp.name}_002.jpg"])

    def test_folder_name_mode_wins_over_custom(self) -> None:
        photos = self.photos("a.jpg")
        rule = core.RenameRule(
            folder_name_on=True, custom_on=True, custom_names=("x",),
            replace_on=True, use_regex=True, find="(")
        self.assertEqual(core.validate_rename_rule(rule), [])
        plan = core.plan_rename(photos, rule)
        self.assertEqual(plan[0].new_name, f"{self.tmp.name}.jpg")

    def test_plan_skips_unchanged(self) -> None:
        photos = self.photos("a.jpg")
        plan = core.plan_rename(photos, core.RenameRule())
        self.assertEqual(plan[0].status, core.STATUS_SKIP)
        self.assertTrue(plan[0].ok)

    def test_duplicate_targets_are_blocked(self) -> None:
        photos = self.photos("a.jpg", "b.jpg")
        rule = core.RenameRule(
            replace_on=True, use_regex=True,
            find=".*", replace_with="same")
        plan = core.plan_rename(photos, rule)
        self.assertEqual({item.status for item in plan},
                         {core.STATUS_CONFLICT})

    def test_existing_target_is_blocked(self) -> None:
        photos = self.photos("a.jpg")
        write_image(self.tmp / "z.jpg")
        rule = core.RenameRule(
            replace_on=True, find="a", replace_with="z")
        plan = core.plan_rename(photos, rule)
        self.assertEqual(plan[0].status, core.STATUS_EXISTS)
        self.assertTrue((self.tmp / "z.jpg").exists())

    def test_target_is_unchanged_batch_source_is_blocked(self) -> None:
        photos = self.photos("a.jpg", "b.jpg")
        # a → b；但 b 自己不需要改名，不会让出目标位置
        rule = core.RenameRule(
            replace_on=True, find="a", replace_with="b")
        plan = core.plan_rename(photos, rule)
        self.assertEqual(plan[0].status, core.STATUS_EXISTS)
        self.assertEqual(plan[1].status, core.STATUS_SKIP)

    def test_invalid_name_is_blocked(self) -> None:
        photos = self.photos("a.jpg")
        rule = core.RenameRule(prefix_on=True, prefix="a/b")
        plan = core.plan_rename(photos, rule)
        self.assertEqual(plan[0].status, core.STATUS_INVALID)

    def test_case_only_rename_is_allowed(self) -> None:
        photos = self.photos("photo.jpg")
        rule = core.RenameRule(
            replace_on=True, find="photo", replace_with="PHOTO",
            case_sensitive=True)
        plan = core.plan_rename(photos, rule)
        self.assertEqual(plan[0].status, core.STATUS_OK)
        self.assertTrue(plan[0].changed)

    def test_folder_copy_plan(self) -> None:
        photos = self.photos("a.jpg")
        out = self.tmp / "out"
        rule = core.RenameRule(prefix_on=True, prefix="x_")
        plan = core.plan_rename(photos, rule, in_place=False, out_dir=out)
        self.assertEqual(plan[0].target, out / "x_a.jpg")
        self.assertTrue(plan[0].actionable)

    def test_folder_copy_existing_needs_overwrite(self) -> None:
        photos = self.photos("a.jpg")
        out = self.tmp / "out"
        out.mkdir()
        write_image(out / "x_a.jpg")
        rule = core.RenameRule(prefix_on=True, prefix="x_")
        plan = core.plan_rename(photos, rule, in_place=False, out_dir=out)
        self.assertEqual(plan[0].status, core.STATUS_EXISTS)
        plan = core.plan_rename(
            photos, rule, in_place=False, out_dir=out, overwrite=True)
        self.assertTrue(plan[0].actionable)

    def test_plan_counts(self) -> None:
        photos = self.photos("a.jpg", "b.jpg")
        plan = core.plan_rename(
            photos, core.RenameRule(prefix_on=True, prefix="x_"))
        self.assertEqual(core.plan_counts(plan), (2, 0))


class RenameExecuteTests(TempDirTestCase):
    def test_execute_rename_in_place(self) -> None:
        photos = self.photos("a.jpg", "b.jpg")
        rule = core.RenameRule(prefix_on=True, prefix="x_")
        plan = core.plan_rename(photos, rule)
        results = core.execute_rename(plan, in_place=True)
        self.assertTrue(all(result.ok for result in results))
        self.assertFalse((self.tmp / "a.jpg").exists())
        self.assertTrue((self.tmp / "x_a.jpg").exists())
        self.assertTrue((self.tmp / "x_b.jpg").exists())
        self.assertNoTemps(self.tmp)

    def test_execute_swap_uses_two_phase(self) -> None:
        first = write_image(self.tmp / "a.jpg", color="red")
        second = write_image(self.tmp / "b.jpg", color="blue")
        photos = [core.read_photo(first), core.read_photo(second)]
        items = [
            core.PlanItem(
                photo=photos[0], target=self.tmp / "b.jpg",
                new_name="b.jpg", changed=True),
            core.PlanItem(
                photo=photos[1], target=self.tmp / "a.jpg",
                new_name="a.jpg", changed=True),
        ]
        results = core.execute_rename(items, in_place=True)
        self.assertTrue(all(result.ok for result in results))
        with Image.open(self.tmp / "a.jpg") as image:
            self.assertGreater(image.getpixel((1, 1))[2], 200)   # blue
        with Image.open(self.tmp / "b.jpg") as image:
            self.assertGreater(image.getpixel((1, 1))[0], 200)   # red
        self.assertNoTemps(self.tmp)

    def test_execute_chain(self) -> None:
        first = write_image(self.tmp / "a.jpg", color="red")
        second = write_image(self.tmp / "b.jpg", color="blue")
        photos = [core.read_photo(first), core.read_photo(second)]
        items = [
            core.PlanItem(
                photo=photos[0], target=self.tmp / "b.jpg",
                new_name="b.jpg", changed=True),
            core.PlanItem(
                photo=photos[1], target=self.tmp / "c.jpg",
                new_name="c.jpg", changed=True),
        ]
        results = core.execute_rename(items, in_place=True)
        self.assertTrue(all(result.ok for result in results))
        self.assertFalse((self.tmp / "a.jpg").exists())
        with Image.open(self.tmp / "b.jpg") as image:
            self.assertGreater(image.getpixel((1, 1))[0], 200)   # red
        with Image.open(self.tmp / "c.jpg") as image:
            self.assertGreater(image.getpixel((1, 1))[2], 200)   # blue

    def test_execute_case_only_rename(self) -> None:
        self.photos("photo.jpg")
        photos = [core.read_photo(self.tmp / "photo.jpg")]
        rule = core.RenameRule(
            replace_on=True, find="photo", replace_with="PHOTO",
            case_sensitive=True)
        plan = core.plan_rename(photos, rule)
        results = core.execute_rename(plan, in_place=True)
        self.assertTrue(results[0].ok)
        self.assertIn("PHOTO.jpg",
                      [path.name for path in self.tmp.iterdir()])

    def test_execute_copy_keeps_source(self) -> None:
        photos = self.photos("a.jpg")
        out = self.tmp / "out"
        rule = core.RenameRule(prefix_on=True, prefix="x_")
        plan = core.plan_rename(photos, rule, in_place=False, out_dir=out)
        results = core.execute_rename(
            plan, in_place=False, overwrite=False)
        self.assertTrue(results[0].ok)
        self.assertTrue((self.tmp / "a.jpg").exists())
        self.assertTrue((out / "x_a.jpg").exists())

    def test_cancel_before_start_changes_nothing(self) -> None:
        photos = self.photos("a.jpg")
        rule = core.RenameRule(prefix_on=True, prefix="x_")
        plan = core.plan_rename(photos, rule)
        with self.assertRaises(core.JobCancelled):
            core.execute_rename(
                plan, in_place=True, should_stop=lambda: True)
        self.assertTrue((self.tmp / "a.jpg").exists())
        self.assertFalse((self.tmp / "x_a.jpg").exists())

    def test_execute_rename_refuses_unrelated_target(self) -> None:
        photos = self.photos("a.jpg")
        target = write_image(self.tmp / "x_a.jpg")
        items = [core.PlanItem(
            photo=photos[0], target=target,
            new_name="x_a.jpg", changed=True)]
        with self.assertRaises(core.ImageToolboxError):
            core.execute_rename(items, in_place=True)
        self.assertTrue((self.tmp / "a.jpg").exists())


class ResizeTests(TempDirTestCase):
    def test_compute_width(self) -> None:
        spec = core.ResizeSpec("width", "1920")
        result = core.compute_target(4000, 3000, spec)
        self.assertEqual((result.width, result.height), (1920, 1440))
        self.assertFalse(result.unchanged)

    def test_compute_height(self) -> None:
        spec = core.ResizeSpec("height", "100")
        result = core.compute_target(400, 200, spec)
        self.assertEqual((result.width, result.height), (200, 100))

    def test_compute_percent(self) -> None:
        spec = core.ResizeSpec("percent", "50%")
        result = core.compute_target(400, 200, spec)
        self.assertEqual((result.width, result.height), (200, 100))

    def test_no_upscale_by_default(self) -> None:
        result = core.compute_target(
            400, 200, core.ResizeSpec("width", "1920"))
        self.assertTrue(result.unchanged)
        self.assertTrue(result.blocked_by_upscale)
        self.assertEqual((result.width, result.height), (400, 200))

    def test_allow_upscale(self) -> None:
        result = core.compute_target(
            400, 200, core.ResizeSpec("width", "800", allow_upscale=True))
        self.assertEqual((result.width, result.height), (800, 400))

    def test_validate_resize_spec(self) -> None:
        self.assertIsNone(core.validate_resize_spec(
            core.ResizeSpec("width", "1920")))
        self.assertIsNotNone(core.validate_resize_spec(
            core.ResizeSpec("width", "0")))
        self.assertIsNotNone(core.validate_resize_spec(
            core.ResizeSpec("percent", "abc")))
        self.assertIsNone(core.validate_resize_spec(
            core.ResizeSpec("percent", "50")))

    def test_plan_resize_skips_unchanged(self) -> None:
        photos = self.photos("a.jpg")
        plan = core.plan_resize(
            photos, core.ResizeSpec("width", "1920"))
        self.assertEqual(plan[0].status, core.STATUS_SKIP)

    def test_resize_in_place(self) -> None:
        source = write_image(self.tmp / "a.jpg", (400, 200))
        photo = core.read_photo(source)
        result = core.process_photo(
            photo, source, resize_spec=core.ResizeSpec("width", "100"),
            in_place=True)
        self.assertEqual(result, source)
        with Image.open(source) as image:
            self.assertEqual(image.size, (100, 50))
        self.assertNoTemps(self.tmp)

    def test_resize_noop_keeps_bytes(self) -> None:
        source = write_image(self.tmp / "a.jpg", (400, 200))
        before = source.read_bytes()
        photo = core.read_photo(source)
        core.process_photo(
            photo, source, resize_spec=core.ResizeSpec("width", "1920"),
            in_place=True)
        self.assertEqual(source.read_bytes(), before)

    def test_resize_noop_does_not_decode_pixels(self) -> None:
        from unittest import mock
        source = write_image(self.tmp / "a.png", (400, 200))
        photo = core.read_photo(source)
        with mock.patch.object(
            Image.Image, "load",
            side_effect=AssertionError("no-op resize decoded pixels"),
        ):
            core.process_photo(
                photo, source,
                resize_spec=core.ResizeSpec("width", "1920"),
                in_place=True)
        self.assertTrue(source.exists())

    def test_resize_uses_display_orientation(self) -> None:
        exif = Image.Exif()
        exif[core.EXIF_ORIENTATION] = 6
        source = write_image(self.tmp / "rot.jpg", (300, 100), "blue",
                             exif=exif)
        photo = core.read_photo(source)
        self.assertEqual((photo.width, photo.height), (100, 300))
        core.process_photo(
            photo, source, resize_spec=core.ResizeSpec("width", "50"),
            in_place=True)
        with Image.open(source) as image:
            self.assertEqual(image.size, (50, 150))
            self.assertIn(
                image.getexif().get(core.EXIF_ORIENTATION), (None, 1))

    def test_resize_folder_mode_keeps_source(self) -> None:
        source = write_image(self.tmp / "a.jpg", (400, 200))
        photo = core.read_photo(source)
        out = self.tmp / "out" / "a.jpg"
        core.process_photo(
            photo, out, resize_spec=core.ResizeSpec("width", "100"))
        self.assertTrue(source.exists())
        self.assertTrue(out.exists())
        with Image.open(out) as image:
            self.assertEqual(image.size, (100, 50))

    def test_corrupt_source_leaves_no_temp(self) -> None:
        source = self.tmp / "bad.jpg"
        source.write_text("not an image", encoding="utf-8")
        photo = core.read_photo(source)
        with self.assertRaises(core.ImageToolboxError):
            core.process_photo(
                photo, source,
                resize_spec=core.ResizeSpec("width", "10"),
                in_place=True)
        self.assertEqual(source.read_text(encoding="utf-8"), "not an image")
        self.assertNoTemps(self.tmp)


class FormatTests(TempDirTestCase):
    def test_plan_format_same_path(self) -> None:
        photos = self.photos("a.jpg")
        plan = core.plan_format(
            photos, core.FormatSpec("png", 92, True))
        self.assertEqual(plan[0].target, self.tmp / "a.png")
        self.assertTrue(plan[0].actionable)

    def test_plan_format_ext_conflict(self) -> None:
        photos = self.photos("a.png")
        write_image(self.tmp / "a.jpg")
        plan = core.plan_format(
            photos, core.FormatSpec("jpeg", 92, True))
        self.assertEqual(plan[0].status, core.STATUS_EXISTS)

    def test_plan_format_target_is_other_source(self) -> None:
        photos = self.photos("a.png", "a.jpg")
        plan = core.plan_format(
            photos, core.FormatSpec("jpeg", 92, True))
        self.assertEqual(plan[0].status, core.STATUS_CONFLICT)

    def test_convert_png_to_jpeg_in_place(self) -> None:
        source = self.tmp / "alpha.png"
        image = Image.new("RGBA", (40, 40), (255, 0, 0, 0))
        for x in range(10, 30):
            for y in range(10, 30):
                image.putpixel((x, y), (0, 0, 255, 255))
        image.save(source)
        photo = core.read_photo(source)
        spec = core.FormatSpec("jpeg", 92, True)
        out = self.tmp / "alpha.jpg"
        core.process_photo(
            photo, out, format_spec=spec, in_place=True)
        self.assertFalse(source.exists())
        with Image.open(out) as result:
            self.assertEqual(result.format, "JPEG")
            self.assertEqual(result.mode, "RGB")
            corner = result.getpixel((1, 1))
            center = result.getpixel((20, 20))
        self.assertGreaterEqual(min(corner), 245)
        self.assertGreater(center[2], 200)
        self.assertNoTemps(self.tmp)

    def test_convert_to_webp(self) -> None:
        photos = self.photos("a.jpg")
        spec = core.FormatSpec("webp", 80, True)
        plan = core.plan_format(photos, spec)
        core.process_photo(
            photos[0], plan[0].target, format_spec=spec, in_place=True)
        self.assertTrue((self.tmp / "a.webp").exists())
        with Image.open(self.tmp / "a.webp") as image:
            self.assertEqual(image.format, "WEBP")

    def test_keep_extension(self) -> None:
        photos = self.photos("a.png")
        spec = core.FormatSpec("jpeg", 92, change_ext=False)
        plan = core.plan_format(photos, spec)
        self.assertEqual(plan[0].target, self.tmp / "a.png")
        core.process_photo(
            photos[0], plan[0].target, format_spec=spec, in_place=True)
        with Image.open(self.tmp / "a.png") as image:
            self.assertEqual(image.format, "JPEG")

    def test_folder_copy(self) -> None:
        photos = self.photos("a.jpg")
        spec = core.FormatSpec("png", 92, True)
        out = self.tmp / "out"
        plan = core.plan_format(
            photos, spec, in_place=False, out_dir=out)
        core.process_photo(
            photos[0], plan[0].target, format_spec=spec)
        self.assertTrue((self.tmp / "a.jpg").exists())
        self.assertTrue((out / "a.png").exists())

    def test_validate_format_spec(self) -> None:
        self.assertIsNone(core.validate_format_spec(
            core.FormatSpec("jpeg", 92, True)))
        self.assertIsNotNone(core.validate_format_spec(
            core.FormatSpec("gif", 92, True)))
        self.assertIsNotNone(core.validate_format_spec(
            core.FormatSpec("jpeg", 0, True)))


class PdfTests(TempDirTestCase):
    def test_page_count_and_header(self) -> None:
        first = write_image(self.tmp / "a.jpg", (200, 100))
        second = write_image(self.tmp / "b.png", (100, 200))
        pdf = self.tmp / "album.pdf"
        pages = core.build_pdf([first, second], pdf)
        self.assertEqual(pages, 2)
        data = pdf.read_bytes()
        self.assertTrue(data.startswith(b"%PDF"))
        self.assertEqual(
            len(re.findall(rb"/Type\s*/Page[^s]", data)), 2)

    def test_jpeg_is_embedded_as_binary_dct(self) -> None:
        # JPEG 原样嵌入，不能再用 ASCII85 多包一层（体积会多约 25%）
        jpg = write_image(self.tmp / "a.jpg", (300, 200))
        pdf = self.tmp / "album.pdf"
        core.build_pdf([jpg], pdf)
        data = pdf.read_bytes()
        self.assertIn(b"DCTDecode", data)
        self.assertNotIn(b"ASCII85Decode", data)

    def test_png_and_webp_are_converted_to_jpeg(self) -> None:
        source = self.tmp / "alpha.png"
        image = Image.new("RGBA", (120, 80), (255, 0, 0, 0))
        for x in range(30, 90):
            for y in range(20, 60):
                image.putpixel((x, y), (0, 0, 255, 255))
        image.save(source)
        webp = self.tmp / "a.webp"
        Image.new("RGB", (60, 40), "green").save(webp)

        pdf = self.tmp / "album.pdf"
        pages = core.build_pdf(
            [source, webp], pdf, jpeg_quality=85)
        self.assertEqual(pages, 2)
        data = pdf.read_bytes()
        self.assertIn(b"DCTDecode", data)
        # 透明区域已经垫白底，不再需要 SMask
        self.assertNotIn(b"/SMask", data)

    def test_png_stays_lossless_without_jpeg_conversion(self) -> None:
        png = write_image(self.tmp / "a.png", (80, 60), "blue")
        pdf = self.tmp / "album.pdf"
        core.build_pdf([png], pdf)
        data = pdf.read_bytes()
        self.assertNotIn(b"DCTDecode", data)

    def test_jpeg_source_is_not_reencoded(self) -> None:
        from unittest import mock
        jpg = write_image(self.tmp / "a.jpg", (300, 200))
        pdf = self.tmp / "album.pdf"
        with mock.patch.object(
                core, "_jpeg_image_for_pdf") as convert:
            core.build_pdf([jpg], pdf, jpeg_quality=85)
        convert.assert_not_called()
        self.assertIn(b"DCTDecode", pdf.read_bytes())

    def test_uniform_width(self) -> None:
        images = [
            write_image(self.tmp / "a.jpg", (400, 200)),
            write_image(self.tmp / "b.jpg", (200, 400)),
            write_image(self.tmp / "c.jpg", (800, 600)),
        ]
        pdf = self.tmp / "album.pdf"
        self.assertEqual(core.build_pdf(images, pdf), 3)

        data = pdf.read_bytes()
        boxes = [
            [float(part) for part in match.split()]
            for match in re.findall(rb"/MediaBox\s*\[([^\]]+)\]", data)
        ]
        self.assertEqual(len(boxes), 3)
        self.assertEqual([box[2] for box in boxes], [800.0, 800.0, 800.0])
        self.assertEqual([box[3] for box in boxes], [400.0, 1600.0, 600.0])

    def test_each_page_uses_own_size(self) -> None:
        images = [
            write_image(self.tmp / "a.jpg", (400, 200)),
            write_image(self.tmp / "b.jpg", (200, 400)),
        ]
        pdf = self.tmp / "album.pdf"
        core.build_pdf(images, pdf, uniform_width=False)
        data = pdf.read_bytes()
        boxes = [
            [float(part) for part in match.split()]
            for match in re.findall(rb"/MediaBox\s*\[([^\]]+)\]", data)
        ]
        self.assertEqual([[box[2], box[3]] for box in boxes],
                         [[400.0, 200.0], [200.0, 400.0]])

    def test_alpha_png_gets_soft_mask(self) -> None:
        path = self.tmp / "alpha.png"
        Image.new("RGBA", (20, 20), (255, 0, 0, 100)).save(path)
        pdf = self.tmp / "alpha.pdf"
        core.build_pdf([path], pdf)
        self.assertIn(b"/SMask", pdf.read_bytes())

    def test_webp_can_be_embedded(self) -> None:
        path = self.tmp / "a.webp"
        Image.new("RGB", (40, 30), "red").save(path, "WEBP")
        pdf = self.tmp / "a.pdf"
        self.assertEqual(core.build_pdf([path], pdf), 1)

    def test_empty_input_raises(self) -> None:
        with self.assertRaises(core.ImageToolboxError):
            core.build_pdf([], self.tmp / "empty.pdf")

    def test_unreadable_image_is_skipped(self) -> None:
        good = write_image(self.tmp / "good.jpg", (20, 20))
        bad = self.tmp / "bad.jpg"
        bad.write_text("nope", encoding="utf-8")
        pdf = self.tmp / "partial.pdf"
        pages = core.build_pdf([bad, good], pdf)
        self.assertEqual(pages, 1)

    def test_pdf_path_equal_to_image_is_rejected(self) -> None:
        image = write_image(self.tmp / "a.jpg", (20, 20))
        with self.assertRaises(core.ImageToolboxError):
            core.build_pdf([image], image)
        with Image.open(image) as opened:
            self.assertEqual(opened.size, (20, 20))

    def test_plan_pdf_page_sizes(self) -> None:
        photos = self.photos("a.jpg", "b.jpg")
        # 覆盖为不同尺寸
        write_image(self.tmp / "a.jpg", (400, 200))
        write_image(self.tmp / "b.jpg", (200, 400))
        photos = [
            core.read_photo(self.tmp / "a.jpg"),
            core.read_photo(self.tmp / "b.jpg"),
        ]
        plan = core.plan_pdf(photos, self.tmp / "album.pdf")
        self.assertEqual([item.page_index for item in plan], [1, 2])
        self.assertEqual(plan[0].page_size, (400.0, 200.0))
        self.assertEqual(plan[1].page_size, (400.0, 800.0))

    def test_default_pdf_path_uses_folder_name(self) -> None:
        photos = self.photos("a.jpg")
        path = core.default_pdf_path(photos)
        self.assertEqual(path, self.tmp / f"{self.tmp.name}.pdf")
        # 同名文件已存在时仍使用同一个默认名，由“覆盖同名文件”决定是否写入
        path.write_bytes(b"%PDF")
        self.assertEqual(core.default_pdf_path(photos), path)

    def test_orientation_matrices_match_pillow(self) -> None:
        """EXIF 方向矩阵必须和 PIL 的 exif_transpose 逐像素一致。"""
        width, height = 5, 3
        base = Image.new("RGB", (width, height))
        pixels = base.load()
        for row in range(height):
            for column in range(width):
                pixels[column, row] = (column * 40, row * 60, 1)

        for orientation in range(1, 9):
            exif = Image.Exif()
            exif[core.EXIF_ORIENTATION] = orientation
            source = self.tmp / f"o{orientation}.png"
            base.save(source, exif=exif.tobytes())

            with Image.open(source) as raw:
                transposed = ImageOps.exif_transpose(raw)
                transposed.load()
            trans_w, trans_h = transposed.size
            matrix = core.EXIF_ORIENTATION_MATRIX[orientation]
            a, b, c, d = matrix

            for row in range(height):
                for column in range(width):
                    x = column + 0.5 - width / 2
                    y = height / 2 - (row + 0.5)
                    x2 = a * x + c * y
                    y2 = b * x + d * y
                    column2 = round(x2 + trans_w / 2 - 0.5)
                    row2 = round(trans_h / 2 - y2 - 0.5)
                    self.assertEqual(
                        transposed.getpixel((column2, row2)),
                        (column * 40, row * 60, 1),
                        f"orientation={orientation} "
                        f"source=({column},{row})",
                    )


class ScanAndMetadataTests(TempDirTestCase):
    def test_collect_images_recursive_and_handled(self) -> None:
        nested = self.tmp / "nested"
        nested.mkdir()
        first = write_image(self.tmp / "a.jpg")
        second = write_image(nested / "b.PNG")
        handled = self.tmp / "handled"
        handled.mkdir()
        write_image(handled / "c.jpg")
        (self.tmp / "note.txt").write_text("x", encoding="utf-8")

        self.assertEqual(
            core.collect_images([self.tmp], recursive=True),
            [first, second])
        self.assertEqual(
            core.collect_images([self.tmp], recursive=False), [first])
        self.assertEqual(
            core.collect_images([handled], recursive=True),
            [handled / "c.jpg"])

    def test_collect_images_stop(self) -> None:
        write_image(self.tmp / "a.jpg")
        self.assertEqual(
            core.collect_images([self.tmp], should_stop=lambda: True), [])

    def test_webp_is_collected(self) -> None:
        path = self.tmp / "a.webp"
        Image.new("RGB", (20, 20), "red").save(path, "WEBP")
        self.assertEqual(core.collect_images([self.tmp]), [path])

    def test_read_photo_orientation_and_taken(self) -> None:
        exif = Image.Exif()
        exif[core.EXIF_ORIENTATION] = 6
        exif[core.EXIF_DATETIME_ORIGINAL] = "2023:01:02 03:04:05"
        path = write_image(
            self.tmp / "rot.jpg", (40, 20), "blue", exif=exif)

        photo = core.read_photo(path)
        self.assertEqual((photo.width, photo.height), (20, 40))
        self.assertEqual(photo.taken, datetime(2023, 1, 2, 3, 4, 5))
        self.assertEqual(photo.image_format, "jpeg")

    def test_read_photo_png_does_not_decode_pixels(self) -> None:
        """PNG 读元数据不能触发 getexif/load，否则大截图会整图解码。"""
        exif = Image.Exif()
        exif[core.EXIF_ORIENTATION] = 6
        exif[core.EXIF_DATETIME_ORIGINAL] = "2023:01:02 03:04:05"
        path = write_image(
            self.tmp / "shot.png", (40, 20), "blue", exif=exif)

        from unittest import mock
        with (
            mock.patch.object(
                Image.Image, "load",
                side_effect=AssertionError("reading metadata decoded pixels")),
            mock.patch.object(
                Image.Image, "getexif",
                side_effect=AssertionError("PNG metadata used getexif")),
        ):
            photo = core.read_photo(path)

        self.assertEqual((photo.width, photo.height), (20, 40))
        self.assertEqual(photo.taken, datetime(2023, 1, 2, 3, 4, 5))

    def test_read_photo_corrupt(self) -> None:
        path = self.tmp / "bad.jpg"
        path.write_text("not an image", encoding="utf-8")
        photo = core.read_photo(path)
        self.assertEqual((photo.width, photo.height), (0, 0))

    def test_parse_exif_datetime(self) -> None:
        self.assertEqual(
            core.parse_exif_datetime("2020:12:31 23:59:58"),
            datetime(2020, 12, 31, 23, 59, 58))
        self.assertIsNone(core.parse_exif_datetime("2020-13-99 99:99:99"))
        self.assertIsNone(core.parse_exif_datetime(None))

    def test_oriented_size(self) -> None:
        self.assertEqual(core.oriented_size(40, 20, 1), (40, 20))
        self.assertEqual(core.oriented_size(40, 20, 6), (20, 40))
        self.assertEqual(core.oriented_size(40, 20, 8), (20, 40))


class FilenameValidationTests(TempDirTestCase):
    def test_reserved_names(self) -> None:
        for name in ("CON", "con.jpg", "NUL.txt", "COM1.jpg", "LPT9.png"):
            self.assertIsNotNone(core.validate_filename(name), name)

    def test_invalid_characters(self) -> None:
        for name in ("a/b.jpg", "a\\b.jpg", "a:b.jpg", "a?.jpg", "a<.jpg"):
            self.assertIsNotNone(core.validate_filename(name), name)

    def test_trailing_space_or_dot(self) -> None:
        self.assertIsNotNone(core.validate_filename("a.jpg "))
        self.assertIsNotNone(core.validate_filename("a.jpg."))

    def test_empty_and_dot_only(self) -> None:
        self.assertIsNotNone(core.validate_filename(""))
        self.assertIsNotNone(core.validate_filename("..."))
        self.assertIsNotNone(core.validate_filename("   "))

    def test_too_long(self) -> None:
        self.assertIsNotNone(core.validate_filename("a" * 256 + ".jpg"))

    def test_unicode_ok(self) -> None:
        self.assertIsNone(core.validate_filename("照片_001.jpg"))


class RealFormatTests(TempDirTestCase):
    """格式判断要以文件里的真实编码为准，不能只看后缀。"""

    def test_read_photo_records_real_format(self) -> None:
        path = write_image(self.tmp / "a.png", image_format="PNG")
        photo = core.read_photo(path)
        self.assertEqual(photo.file_format, "png")
        self.assertEqual(photo.image_format, "png")

    def test_jpeg_content_with_png_suffix(self) -> None:
        path = write_image(self.tmp / "a.png", image_format="JPEG")
        photo = core.read_photo(path)
        self.assertEqual(photo.file_format, "jpeg")
        self.assertEqual(photo.image_format, "jpeg")

    def test_resize_keeps_actual_format(self) -> None:
        # PNG 转成 JPEG 但不改后缀后，再“改分辨率”不该把格式换回去
        path = write_image(self.tmp / "a.png", image_format="PNG")
        photo = core.read_photo(path)
        spec = core.FormatSpec(format="jpeg", quality=92, change_ext=False)
        plan = core.plan_format([photo], spec, in_place=True)
        self.assertEqual(plan[0].status, core.STATUS_OK)
        out = core.process_photo(
            photo, plan[0].target, format_spec=spec,
            in_place=True, overwrite=True)
        with Image.open(out) as written:
            self.assertEqual(written.format, "JPEG")

        photo2 = core.read_photo(out)
        rspec = core.ResizeSpec(mode="width", value="50", allow_upscale=True)
        rplan = core.plan_resize([photo2], rspec, in_place=True)
        out2 = core.process_photo(
            photo2, rplan[0].target, resize_spec=rspec,
            in_place=True, overwrite=True)
        with Image.open(out2) as written:
            self.assertEqual(written.format, "JPEG")
            self.assertEqual(written.size, (50, 40))

    def test_plan_resize_marks_upscale_reason(self) -> None:
        photos = self.photos("a.jpg")
        spec = core.ResizeSpec(
            mode="width", value="4000", allow_upscale=False)
        plan = core.plan_resize(photos, spec, in_place=True)
        self.assertEqual(plan[0].status, core.STATUS_SKIP)
        self.assertEqual(plan[0].reason, core.REASON_UPSCALE_BLOCKED)

    def test_build_pdf_converts_png_content_in_jpg_file(self) -> None:
        # 后缀是 .jpg、内容其实是 PNG：按真实编码转成 JPEG 嵌入
        path = write_image(self.tmp / "a.jpg", image_format="PNG")
        pdf = self.tmp / "out.pdf"
        pages = core.build_pdf(
            [path], pdf, uniform_width=True, jpeg_quality=90)
        self.assertEqual(pages, 1)
        self.assertIn(b"/DCTDecode", pdf.read_bytes())

    def test_build_pdf_embeds_jpeg_as_is(self) -> None:
        path = write_image(self.tmp / "a.jpg", image_format="JPEG")
        pdf = self.tmp / "out.pdf"
        core.build_pdf([path], pdf, uniform_width=True, jpeg_quality=90)
        self.assertIn(b"/DCTDecode", pdf.read_bytes())


if __name__ == "__main__":
    unittest.main()
