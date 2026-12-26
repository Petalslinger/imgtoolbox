#!/usr/bin/env python3
"""OCR 文本层：把识别到的文字以「不可见文本」叠加到 PDF 页面上。

用途：扫描件转成 PDF 后，可以在阅读器里搜索、复制文字。

设计要点：

- **OCR 引擎是可插拔的**。默认尝试 PaddleOCR（PP-OCR，纯 CPU）；
  没装就返回 None，界面会说明「未安装 OCR 引擎」，其它功能不受影响。
  自行安装：`pip install paddleocr paddlepaddle`。
- 文字用 reportlab 的不可见渲染模式（`Tr 3`）绘制：页面上看不见，
  但能被搜索和复制。
- 中文用系统自带的 CJK 字体（微软雅黑 / 黑体 / 宋体），reportlab 会内嵌
  字体并写出 ToUnicode CMap，阅读器能把字形映射回原文；
  找不到 CJK 字体就退回标准字体（只支持拉丁字符）。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from PIL import Image, ImageOps

# 常见的系统 CJK 字体（文件名, ttc 内部序号）
CJK_FONT_CANDIDATES = (
    ("msyh.ttc", 0),      # 微软雅黑
    ("simhei.ttf", 0),    # 黑体
    ("simsun.ttc", 0),    # 宋体
    ("Deng.ttf", 0),      # 等线
)

_FONT_NAME = "ImgToolboxCJK"


@dataclass(frozen=True)
class OcrBox:
    """一段识别到的文字，坐标是像素、原点在图片左上角。"""

    text: str
    x: float
    y: float
    width: float
    height: float


class OcrEngine(Protocol):
    """OCR 引擎接口：给一张图，返回文字块。"""

    name: str

    def recognize(self, image: Image.Image) -> list[OcrBox]:
        ...


class PaddleOcrEngine:
    """PaddleOCR（PP-OCR）封装；惰性导入，没装也不影响其它功能。"""

    name = "PaddleOCR"

    def __init__(self, lang: str = "ch") -> None:
        self.lang = lang
        self._ocr = None

    def _engine(self):
        if self._ocr is None:
            from paddleocr import PaddleOCR  # 惰性导入，没装会在这里报错
            try:
                self._ocr = PaddleOCR(
                    use_angle_cls=True, lang=self.lang, show_log=False)
            except TypeError:
                # 老版本没有 show_log 参数
                self._ocr = PaddleOCR(
                    use_angle_cls=True, lang=self.lang)
        return self._ocr

    def recognize(self, image: Image.Image) -> list[OcrBox]:
        import numpy as np

        ocr = self._engine()
        raw = ocr.ocr(np.array(image.convert("RGB")), cls=True)
        return _parse_paddle_result(raw)


def _looks_like_item(obj) -> bool:
    """判断是不是 PaddleOCR 的 [box, (text, score)] 结构。"""
    if not isinstance(obj, (list, tuple)) or len(obj) != 2:
        return False
    box, pair = obj
    if not isinstance(box, (list, tuple)) or len(box) != 4:
        return False
    if not isinstance(pair, (list, tuple)) or len(pair) != 2:
        return False
    return isinstance(pair[0], str)


def _parse_paddle_result(raw) -> list[OcrBox]:
    """兼容 PaddleOCR 2.x / 3.x 两种返回结构。"""
    if not raw:
        return []
    page = raw
    if raw and _looks_like_item(raw[0]):
        page = raw                      # 2.x：直接就是页面结果
    elif raw and raw[0] and _looks_like_item(raw[0][0]):
        page = raw[0]                   # 3.x：外面还包一层
    elif isinstance(raw[0], list):
        page = raw[0]

    boxes: list[OcrBox] = []
    for item in page or []:
        if not _looks_like_item(item):
            continue
        box, (text, _score) = item
        text = str(text).strip()
        if not text:
            continue
        try:
            xs = [float(point[0]) for point in box]
            ys = [float(point[1]) for point in box]
        except (TypeError, ValueError, IndexError):
            continue
        left, right = min(xs), max(xs)
        top, bottom = min(ys), max(ys)
        boxes.append(OcrBox(
            text=text,
            x=left,
            y=top,
            width=right - left,
            height=bottom - top,
        ))
    return boxes


def get_default_engine() -> OcrEngine | None:
    """默认 OCR 引擎；没装 PaddleOCR 就返回 None。"""
    try:
        import paddleocr  # noqa: F401
    except ImportError:
        return None
    return PaddleOcrEngine()


def find_cjk_font() -> tuple[str, int] | None:
    """找一份系统里的 CJK 字体，返回 (路径, ttc 序号)。"""
    root = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    if not root.is_dir():
        return None
    for name, index in CJK_FONT_CANDIDATES:
        path = root / name
        if path.is_file():
            return str(path), index
    return None


def register_ocr_font() -> str | None:
    """把找到的 CJK 字体注册进 reportlab，返回字体名。"""
    from reportlab.pdfbase import pdfmetrics

    found = find_cjk_font()
    if found is None:
        return None
    path, index = found
    try:
        if _FONT_NAME not in pdfmetrics.getRegisteredFontNames():
            from reportlab.pdfbase.ttfonts import TTFont
            pdfmetrics.registerFont(
                TTFont(_FONT_NAME, path, subfontIndex=index))
    except Exception:               # noqa: BLE001 - 字体有问题就退回标准字体
        return None
    return _FONT_NAME


def upright_image(path: Path) -> Image.Image:
    """打开图片并按 EXIF 方向摆正（OCR 需要正立的图）。"""
    with Image.open(path) as source:
        image = ImageOps.exif_transpose(source)
        image.load()
        return image


def draw_text_layer(
    document,
    image_left: float,
    image_bottom: float,
    image_height: float,
    boxes: list[OcrBox],
    scale: float,
    font_name: str,
) -> int:
    """把文字块画成不可见文本，返回写入的块数。

    坐标与页面里那张图对齐：图片左下角在 (image_left, image_bottom)，
    图片自身坐标原点在左上、y 轴向下，所以纵坐标要按图高换算。
    """
    drawn = 0
    for box in boxes:
        text = box.text.strip()
        if not text:
            continue
        size = max(1.0, box.height * scale)
        x = image_left + box.x * scale
        y = image_bottom + (image_height - (box.y + box.height)) * scale
        cursor = document.beginText(x, y)
        cursor.setTextRenderMode(3)      # 3 = 不可见，只留文本层
        cursor.setFont(font_name, size)
        cursor.textLine(text)
        document.drawText(cursor)
        drawn += 1
    return drawn
