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
from unittest import mock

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
) -> Path:
    image = Image.new(mode, size, color)
    kwargs = {"exif": exif.tobytes()} if exif is not None else {}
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
    try:
        base.rmdir()
    except OSError:
        pass


class TempDirTestCase(unittest.TestCase):
    """把临时目录放在项目内，避免受系统临时目录 ACL/清理策略影响。"""

    def setUp(self) -> None:
        base = ROOT / ".test-tmp"
        base.mkdir(exist_ok=True)
        self.tmp = base / f"case-{uuid.uuid4().hex}"
        self.tmp.mkdir()
        self.addCleanup(shutil.rmtree, self.tmp, True)


class NamingTests(TempDirTestCase):
    def test_render_known_tokens(self) -> None:
        photo = photo_at("a.png", 800, 600)
        self.assertEqual(
            core.render_template("IMG_{n:000}{ext}", photo, 7),
            "IMG_007.png")
        self.assertEqual(
            core.render_template("{name}-{w}x{h}", photo, 1), "a-800x600")
        self.assertEqual(
            core.render_template("{N:03d}", photo, 7), "007")

    def test_render_unknown_token_kept(self) -> None:
        photo = photo_at()
        self.assertEqual(
            core.render_template("{foo}{n}", photo, 1), "{foo}1")

    def test_date_formats(self) -> None:
        photo = photo_at(modified=datetime(2024, 10, 24, 16, 5, 9))
        self.assertEqual(
            core.render_template("{date:%Y-%m-%d_%H%M%S}", photo, 1),
            "2024-10-24_160509")
        self.assertEqual(
            core.render_template("{date:yyyy.MM.dd}", photo, 1),
            "2024.10.24")

    def test_exifdate_falls_back_to_modified(self) -> None:
        modified = datetime(2024, 1, 1)
        with_taken = photo_at(modified=modified,
                              taken=datetime(2023, 2, 3))
        without = photo_at(modified=modified)
        self.assertEqual(
            core.render_template("{exifdate:yyyyMMdd}", with_taken, 1),
            "20230203")
        self.assertEqual(
            core.render_template("{exifdate:yyyyMMdd}", without, 1),
            "20240101")

    def test_index_formats(self) -> None:
        self.assertEqual(core.format_index(7, None), "7")
        self.assertEqual(core.format_index(7, "000"), "007")
        self.assertEqual(core.format_index(7, "03d"), "007")
        with self.assertRaises(ValueError):
            core.format_index(7, "abc")

    def test_output_stem_preserves_non_image_dots(self) -> None:
        self.assertEqual(
            core.output_stem("a_2024.10.24"), "a_2024.10.24")
        self.assertEqual(core.output_stem("IMG_001.JPG"), "IMG_001")
        self.assertEqual(core.output_stem("a.tar.gz"), "a.tar.gz")

    def test_target_filename_uses_output_format(self) -> None:
        self.assertEqual(
            core.target_filename("IMG_{x}", ".jpg", "keep"), "IMG_{x}.jpg")
        self.assertEqual(
            core.target_filename("photo.png", ".png", "jpeg"), "photo.jpg")
        self.assertEqual(
            core.target_filename("photo.jpeg", ".jpeg", "keep"), "photo.jpg")
        self.assertEqual(
            core.target_filename("IMG_1", ".jpg", "png"), "IMG_1.png")

    def test_choose_format(self) -> None:
        self.assertEqual(core.choose_format(".png", "keep"), "png")
        self.assertEqual(core.choose_format(".jpg", "keep"), "jpeg")
        self.assertEqual(core.choose_format(".jpeg", "keep"), "jpeg")
        self.assertEqual(core.choose_format(".png", "jpeg"), "jpeg")
        self.assertEqual(core.choose_format(".jpg", "png"), "png")
        self.assertEqual(core.choose_format(".jpg", "unknown"), "jpeg")


class TemplateValidationTests(TempDirTestCase):
    def test_empty(self) -> None:
        self.assertTrue(core.validate_template(""))

    def test_requires_placeholder(self) -> None:
        self.assertTrue(core.validate_template("photo"))

    def test_unknown_token(self) -> None:
        errors = core.validate_template("{foo}")
        self.assertTrue(any("未知占位符" in error for error in errors))

    def test_stray_brace(self) -> None:
        self.assertTrue(core.validate_template("{name}{ext"))

    def test_ext_must_be_last(self) -> None:
        errors = core.validate_template("{ext}_{name}")
        self.assertTrue(any("末尾" in error for error in errors))

    def test_ext_only(self) -> None:
        errors = core.validate_template("{ext}")
        self.assertTrue(any("文件名" in error for error in errors))

    def test_duplicate_ext(self) -> None:
        errors = core.validate_template("{name}{ext}{ext}")
        self.assertTrue(any("一次" in error for error in errors))

    def test_bad_index_format(self) -> None:
        errors = core.validate_template("IMG_{n:abc}")
        self.assertTrue(any("序号格式" in error for error in errors))

    def test_valid_templates(self) -> None:
        for pattern in (
            core.DEFAULT_TEMPLATE,
            "{name}{ext}",
            "{date:%Y%m%d}_{n:03d}{ext}",
            "照片_{n}{ext}",
        ):
            self.assertEqual(core.validate_template(pattern), [], pattern)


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


class ScanAndMetadataTests(TempDirTestCase):
    def test_collect_images_filters_and_dedupes(self) -> None:
        nested = self.tmp / "nested"
        nested.mkdir()
        first = write_image(self.tmp / "a.jpg")
        second = write_image(nested / "b.PNG")
        (self.tmp / "note.txt").write_text("x", encoding="utf-8")

        found = core.collect_images([self.tmp, first])
        self.assertEqual(found, [first, second])

    def test_collect_images_skips_handled_outputs(self) -> None:
        shots = self.tmp / "shots"
        shots.mkdir()
        source = write_image(shots / "a.jpg")
        handled = shots / "handled"
        handled.mkdir()
        output = write_image(handled / "a_handled.jpg")

        self.assertEqual(core.collect_images([shots]), [source])
        # 直接选中 handled 本身时仍然可以导入
        self.assertEqual(core.collect_images([handled]), [output])

    def test_collect_images_stop(self) -> None:
        write_image(self.tmp / "a.jpg")
        self.assertEqual(
            core.collect_images([self.tmp], should_stop=lambda: True), [])

    def test_read_photo_orientation_and_taken(self) -> None:
        exif = Image.Exif()
        exif[core.EXIF_ORIENTATION] = 6
        exif[core.EXIF_DATETIME_ORIGINAL] = "2023:01:02 03:04:05"
        path = write_image(
            self.tmp / "rot.jpg", (40, 20), "blue", exif=exif)

        photo = core.read_photo(path)
        self.assertEqual((photo.width, photo.height), (20, 40))
        self.assertEqual(photo.taken, datetime(2023, 1, 2, 3, 4, 5))

    def test_read_photo_png_does_not_decode_pixels(self) -> None:
        """PNG 读元数据不能触发 getexif/load，否则大截图会整图解码。"""
        exif = Image.Exif()
        exif[core.EXIF_ORIENTATION] = 6
        exif[core.EXIF_DATETIME_ORIGINAL] = "2023:01:02 03:04:05"
        path = write_image(
            self.tmp / "shot.png", (40, 20), "blue", exif=exif)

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


class PlanningTests(TempDirTestCase):
    def _photos(self, *names: str) -> list[core.Photo]:
        return [
            core.read_photo(write_image(self.tmp / name))
            for name in names
        ]

    def test_basic_plan_uses_target_paths(self) -> None:
        photos = self._photos("a.jpg", "b.jpg")
        out = self.tmp / "out"
        plan = core.plan_outputs(
            photos, "IMG_{n:000}{ext}", start_index=3,
            out_dir=out, out_format="keep")
        self.assertEqual([item.target.name for item in plan],
                         ["IMG_003.jpg", "IMG_004.jpg"])
        self.assertTrue(all(item.ok for item in plan))

    def test_default_output_is_handled_beside_each_source(self) -> None:
        first_dir = self.tmp / "one"
        second_dir = self.tmp / "two"
        first_dir.mkdir()
        second_dir.mkdir()
        first = write_image(first_dir / "a.jpg")
        second = write_image(second_dir / "b.jpg")
        photos = [core.read_photo(first), core.read_photo(second)]

        plan = core.plan_outputs(photos, "{name}{ext}")
        targets = {item.photo.path.name: item.target for item in plan}
        self.assertEqual(targets["a.jpg"], first_dir / "handled" / "a.jpg")
        self.assertEqual(targets["b.jpg"], second_dir / "handled" / "b.jpg")
        self.assertTrue(all(item.ok for item in plan))

    def test_dotted_date_is_not_truncated(self) -> None:
        photo = core.Photo(
            path=self.tmp / "x.jpg", width=100, height=80, taken=None,
            modified=datetime(2024, 10, 24))
        for pattern in ("IMG_{date:%Y.%m.%d}{ext}",
                        "IMG_{date:%Y.%m.%d}"):
            plan = core.plan_outputs(
                [photo], pattern, out_dir=self.tmp / "out")
            # 两个模板都应生成 IMG_2024.10.24.jpg：
            # 不能把 2024.10.24 当成扩展名截成 2024.10
            self.assertEqual(
                plan[0].target.name, "IMG_2024.10.24.jpg", pattern)

    def test_existing_target_uses_format_suffix(self) -> None:
        photos = self._photos("a.jpg")
        out = self.tmp / "out"
        out.mkdir()
        write_image(out / "IMG_001.png")
        plan = core.plan_outputs(
            photos, "IMG_{n:000}{ext}", out_dir=out, out_format="png")
        self.assertEqual(plan[0].target.name, "IMG_001.png")
        self.assertEqual(plan[0].status, core.STATUS_EXISTS)

        plan = core.plan_outputs(
            photos, "IMG_{n:000}{ext}", out_dir=out,
            out_format="png", overwrite=True)
        self.assertTrue(plan[0].ok)

    def test_duplicate_targets_conflict(self) -> None:
        photos = self._photos("a.jpg", "b.jpg")
        plan = core.plan_outputs(
            photos, "same{ext}", out_dir=self.tmp / "out")
        self.assertEqual({item.status for item in plan},
                         {core.STATUS_CONFLICT})

    def test_same_source_is_blocked(self) -> None:
        photos = self._photos("a.jpg", "b.jpg")
        plan = core.plan_outputs(
            photos, "{name}{ext}", out_dir=self.tmp)
        self.assertEqual({item.status for item in plan},
                         {core.STATUS_SAME_SOURCE})

    def test_target_collides_with_other_source(self) -> None:
        photos = self._photos("a.jpg", "b.jpg")
        plan = core.plan_outputs(
            photos, "b{ext}", out_dir=self.tmp)
        # 两个源都映射到 b.jpg：先判重名，两个都会被拦下
        self.assertEqual({item.status for item in plan},
                         {core.STATUS_CONFLICT})

    def test_invalid_filename_marks_item(self) -> None:
        photos = self._photos("a.jpg")
        plan = core.plan_outputs(
            photos, "{date:%Y/%m/%d}{ext}", out_dir=self.tmp / "out")
        self.assertEqual(plan[0].status, core.STATUS_INVALID)

    def test_unreadable_image_marks_item(self) -> None:
        path = self.tmp / "bad.jpg"
        path.write_text("nope", encoding="utf-8")
        photo = core.read_photo(path)
        plan = core.plan_outputs(
            [photo], "IMG_{n}{ext}", out_dir=self.tmp / "out")
        self.assertEqual(plan[0].status, core.STATUS_UNREADABLE)

    def test_natural_sort(self) -> None:
        photos = self._photos("10.jpg", "2.jpg")
        out = self.tmp / "out"
        plan = core.plan_outputs(
            photos, "{n:000}{ext}", out_dir=out)
        self.assertEqual(
            [(item.photo.path.name, item.target.name) for item in plan],
            [("2.jpg", "001.jpg"), ("10.jpg", "002.jpg")])

    def test_taken_sort(self) -> None:
        early = photo_at("early.jpg", taken=datetime(2020, 1, 1))
        late = photo_at("late.jpg", taken=datetime(2021, 1, 1))
        plan = core.plan_outputs(
            [late, early], "{n}{ext}", sort_mode="taken",
            out_dir=self.tmp / "out")
        self.assertEqual([item.photo.path.name for item in plan],
                         ["early.jpg", "late.jpg"])

    def test_plan_counts(self) -> None:
        photos = self._photos("a.jpg", "b.jpg")
        plan = core.plan_outputs(
            photos, "same{ext}", out_dir=self.tmp / "out")
        self.assertEqual(core.plan_counts(plan), (0, 2))

    def test_negative_start_rejected(self) -> None:
        with self.assertRaises(ValueError):
            core.plan_outputs(
                [photo_at()], "{n}", start_index=-1,
                out_dir=self.tmp / "out")


class ResizeMathTests(TempDirTestCase):
    def test_width_landscape(self) -> None:
        spec = core.ResizeSpec("width", "1920")
        self.assertEqual(core.compute_target(4000, 3000, spec), (1920, 1440))
        self.assertEqual(core.compute_target(1920, 1080, spec), None)

    def test_width_portrait_and_square(self) -> None:
        spec = core.ResizeSpec("width", "100")
        self.assertEqual(core.compute_target(400, 200, spec), (100, 50))
        self.assertEqual(core.compute_target(200, 400, spec), (100, 200))
        self.assertEqual(core.compute_target(300, 300, spec), (100, 100))

    def test_width_never_upscales(self) -> None:
        self.assertIsNone(core.compute_target(
            400, 200, core.ResizeSpec("width", "1920")))
        self.assertIsNone(core.compute_target(
            400, 200, core.ResizeSpec("width", "400")))

    def test_percent(self) -> None:
        spec = core.ResizeSpec("percent", "50")
        self.assertEqual(core.compute_target(400, 200, spec), (200, 100))
        self.assertEqual(core.compute_target(400, 200, core.ResizeSpec(
            "percent", "50%")), (200, 100))

    def test_percent_never_upscales(self) -> None:
        self.assertIsNone(core.compute_target(
            400, 200, core.ResizeSpec("percent", "150")))

    def test_invalid_values(self) -> None:
        for spec in (
            core.ResizeSpec("none", ""),
            core.ResizeSpec("width", "abc"),
            core.ResizeSpec("width", "0"),
            core.ResizeSpec("width", "100x100"),
            core.ResizeSpec("percent", "0"),
            core.ResizeSpec("percent", "abc"),
            core.ResizeSpec("unknown", "1"),
        ):
            self.assertIsNone(core.compute_target(400, 200, spec), spec)

    def test_validate_resize_spec(self) -> None:
        self.assertIsNone(core.validate_resize_spec(
            core.ResizeSpec("width", "1920")))
        self.assertIsNotNone(core.validate_resize_spec(
            core.ResizeSpec("width", "0")))
        self.assertIsNotNone(core.validate_resize_spec(
            core.ResizeSpec("width", "abc")))
        self.assertIsNotNone(core.validate_resize_spec(
            core.ResizeSpec("percent", "150")))
        self.assertIsNone(core.validate_resize_spec(
            core.ResizeSpec("percent", "50")))


class ProcessPhotoTests(TempDirTestCase):
    def test_copy_when_nothing_changes(self) -> None:
        source = write_image(self.tmp / "a.jpg", (120, 90))
        out = self.tmp / "out" / "renamed.jpg"
        photo = core.read_photo(source)
        result = core.process_photo(
            photo, out, core.ResizeSpec("none"), out_format="keep")
        self.assertEqual(result, out)
        self.assertEqual(out.read_bytes(), source.read_bytes())

    def test_resize_output_size(self) -> None:
        source = write_image(self.tmp / "a.jpg", (400, 200))
        out = self.tmp / "out" / "small.jpg"
        photo = core.read_photo(source)
        core.process_photo(
            photo, out, core.ResizeSpec("width", "100"),
            out_format="jpeg")
        with Image.open(out) as image:
            self.assertEqual(image.size, (100, 50))

    def test_alpha_png_to_jpeg_gets_white_background(self) -> None:
        source = self.tmp / "alpha.png"
        image = Image.new("RGBA", (80, 80), (255, 0, 0, 0))
        for x in range(30, 50):
            for y in range(30, 50):
                image.putpixel((x, y), (0, 0, 255, 255))
        image.save(source)

        out = self.tmp / "out.jpg"
        core.process_photo(
            core.read_photo(source), out, core.ResizeSpec("none"),
            out_format="jpeg")
        with Image.open(out) as result:
            self.assertEqual(result.mode, "RGB")
            corner = result.getpixel((2, 2))
            center = result.getpixel((40, 40))
        self.assertGreaterEqual(corner[0], 245)
        self.assertGreaterEqual(corner[1], 245)
        self.assertGreaterEqual(corner[2], 245)
        self.assertGreater(center[2], 200)

    def test_exif_orientation_applied_on_reencode(self) -> None:
        exif = Image.Exif()
        exif[core.EXIF_ORIENTATION] = 6
        exif[core.EXIF_DATETIME_ORIGINAL] = "2023:01:02 03:04:05"
        source = write_image(
            self.tmp / "rot.jpg", (40, 20), "blue", exif=exif)
        photo = core.read_photo(source)
        self.assertEqual((photo.width, photo.height), (20, 40))

        out = self.tmp / "out.png"
        core.process_photo(
            photo, out, core.ResizeSpec("none"), out_format="png")
        with Image.open(out) as result:
            self.assertEqual(result.size, (20, 40))
            self.assertIn(result.getexif().get(core.EXIF_ORIENTATION),
                          (None, 1))

    def test_width_limit_uses_display_orientation(self) -> None:
        exif = Image.Exif()
        exif[core.EXIF_ORIENTATION] = 6
        source = write_image(
            self.tmp / "tall.jpg", (300, 100), "blue", exif=exif)
        photo = core.read_photo(source)
        self.assertEqual((photo.width, photo.height), (100, 300))

        out = self.tmp / "out.png"
        core.process_photo(
            photo, out, core.ResizeSpec("width", "50"),
            out_format="png")
        with Image.open(out) as result:
            self.assertEqual(result.size, (50, 150))

    def test_exif_taken_time_is_preserved(self) -> None:
        exif = Image.Exif()
        exif[core.EXIF_DATETIME_ORIGINAL] = "2023:01:02 03:04:05"
        source = write_image(
            self.tmp / "dated.jpg", (40, 30), "green", exif=exif)
        out = self.tmp / "out.png"
        core.process_photo(
            core.read_photo(source), out, core.ResizeSpec("none"),
            out_format="png")
        with Image.open(out) as result:
            taken = result.getexif().get(core.EXIF_DATETIME_ORIGINAL)
        self.assertEqual(taken, "2023:01:02 03:04:05")

    def test_same_path_is_refused(self) -> None:
        source = write_image(self.tmp / "a.jpg")
        photo = core.read_photo(source)
        with self.assertRaises(core.ImageToolboxError):
            core.process_photo(
                photo, source, core.ResizeSpec("none"), out_format="jpeg")

    def test_corrupt_image_raises(self) -> None:
        source = self.tmp / "bad.jpg"
        source.write_text("not an image", encoding="utf-8")
        photo = core.read_photo(source)
        with self.assertRaises(core.ImageToolboxError):
            core.process_photo(
                photo, self.tmp / "out.jpg",
                core.ResizeSpec("none"), out_format="jpeg")

    def test_creates_nested_output_directory(self) -> None:
        source = write_image(self.tmp / "a.jpg")
        out = self.tmp / "a" / "b" / "c.jpg"
        core.process_photo(
            core.read_photo(source), out, core.ResizeSpec("none"),
            out_format="jpeg")
        self.assertTrue(out.exists())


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

    def test_page_width_uses_widest_image_without_a4_border(self) -> None:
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
        # 页宽统一取最宽的 800；窄图等比放大，页高随图片比例
        self.assertEqual([box[2] for box in boxes], [800.0, 800.0, 800.0])
        self.assertEqual([box[3] for box in boxes], [400.0, 1600.0, 600.0])

    def test_alpha_png_gets_soft_mask(self) -> None:
        path = self.tmp / "alpha.png"
        Image.new("RGBA", (20, 20), (255, 0, 0, 100)).save(path)
        pdf = self.tmp / "alpha.pdf"
        core.build_pdf([path], pdf)
        self.assertIn(b"/SMask", pdf.read_bytes())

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


if __name__ == "__main__":
    unittest.main()
