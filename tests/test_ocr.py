"""OCR 文本层的测试。

验证方式：造一个假的 OCR 引擎产出确定的文字块，生成 PDF 后用
tests/pdf_text.py 把文本**从 PDF 里读回来**，确认它确实写进了页面。

真实 OCR（PaddleOCR）不在测试里跑：它需要额外安装且结果不稳定；
真机验证用 MCP 的 OCR 工具单独做。
"""
from __future__ import annotations

import re
import shutil
import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from PIL import Image  # noqa: E402

import imgtoolbox_core as core  # noqa: E402
import imgtoolbox_ocr as ocr  # noqa: E402
import pdf_text  # noqa: E402


class FakeEngine:
    """固定返回给定文字块的假 OCR 引擎。"""

    name = "Fake"

    def __init__(self, boxes):
        self.boxes = list(boxes)
        self.seen_size = None
        self.calls = 0

    def recognize(self, image):
        self.calls += 1
        self.seen_size = image.size
        return list(self.boxes)


def tearDownModule() -> None:
    shutil.rmtree(ROOT / ".test-tmp", True)


class OcrTextLayerTests(unittest.TestCase):
    def setUp(self) -> None:
        base = ROOT / ".test-tmp"
        base.mkdir(exist_ok=True)
        self.tmp = base / f"ocr-{uuid.uuid4().hex}"
        self.tmp.mkdir()
        self.addCleanup(shutil.rmtree, self.tmp, True)

        self.source = self.tmp / "scan.png"
        Image.new("RGB", (400, 300), "white").save(self.source, "PNG")
        self.pdf = self.tmp / "out.pdf"
        self.font = ocr.register_ocr_font()

    def _has_invisible_text_mode(self) -> bool:
        """内容流里应当有不可见文本的渲染模式（3 Tr）。"""
        data = self.pdf.read_bytes()
        for match in re.finditer(rb"stream\r?\n", data):
            start = match.end()
            end = data.find(b"endstream", start)
            try:
                import zlib
                chunk = zlib.decompress(data[start:end])
            except Exception:  # noqa: BLE001
                chunk = data[start:end]
            if b" Tr" in chunk and b"Tj" in chunk:
                return b"3 Tr" in chunk
        return False

    def test_text_layer_is_searchable(self) -> None:
        engine = FakeEngine([
            ocr.OcrBox("发票 2024", 20, 30, 160, 22),
            ocr.OcrBox("金额 128.50", 20, 60, 180, 22),
        ])
        stats: dict = {}
        pages = core.build_pdf(
            [self.source], self.pdf, uniform_width=True,
            ocr_engine=engine, ocr_font=self.font or "Helvetica",
            stats=stats,
        )
        self.assertEqual(pages, 1)
        self.assertEqual(engine.calls, 1)
        self.assertEqual(stats["ocr_pages"], 1)
        self.assertEqual(stats["ocr_blocks"], 2)

        text = pdf_text.extract_text(self.pdf)
        self.assertIn("发票 2024", text)
        self.assertIn("金额 128.50", text)

    def test_text_layer_is_invisible(self) -> None:
        engine = FakeEngine([ocr.OcrBox("HIDDEN", 10, 10, 80, 16)])
        core.build_pdf(
            [self.source], self.pdf, uniform_width=True,
            ocr_engine=engine, ocr_font=self.font or "Helvetica",
        )
        self.assertTrue(self._has_invisible_text_mode())

    def test_pdf_without_ocr_has_no_text(self) -> None:
        core.build_pdf([self.source], self.pdf, uniform_width=True)
        self.assertEqual(pdf_text.extract_text(self.pdf).strip(), "")

    def test_ocr_failure_does_not_break_pdf(self) -> None:
        class Broken:
            name = "Broken"

            def recognize(self, image):
                raise RuntimeError("识别炸了")

        pages = core.build_pdf(
            [self.source], self.pdf, uniform_width=True,
            ocr_engine=Broken(), ocr_font=self.font or "Helvetica",
        )
        self.assertEqual(pages, 1)
        self.assertTrue(self.pdf.exists())

    def test_stats_reports_zero_without_ocr(self) -> None:
        stats: dict = {}
        core.build_pdf([self.source], self.pdf, uniform_width=True, stats=stats)
        self.assertEqual(stats.get("ocr_pages"), 0)


class PaddleResultParsingTests(unittest.TestCase):
    """PaddleOCR 2.x / 3.x 两种返回结构都要能解析。"""

    BOX = [[10, 20], [110, 20], [110, 40], [10, 40]]

    def test_parses_v2_shape(self) -> None:
        raw = [[[self.BOX, ("发票", 0.99)]]]
        boxes = ocr._parse_paddle_result(raw)
        self.assertEqual(len(boxes), 1)
        self.assertEqual(boxes[0].text, "发票")
        self.assertEqual((boxes[0].x, boxes[0].y), (10.0, 20.0))
        self.assertEqual((boxes[0].width, boxes[0].height), (100.0, 20.0))

    def test_parses_v3_shape(self) -> None:
        raw = [[[self.BOX, ("发票", 0.99)]]]
        boxes = ocr._parse_paddle_result(raw)
        self.assertEqual(len(boxes), 1)
        self.assertEqual(boxes[0].text, "发票")

    def test_ignores_garbage(self) -> None:
        self.assertEqual(ocr._parse_paddle_result(None), [])
        self.assertEqual(ocr._parse_paddle_result([]), [])
        self.assertEqual(ocr._parse_paddle_result([["junk"]]), [])


if __name__ == "__main__":
    unittest.main()
