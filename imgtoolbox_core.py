#!/usr/bin/env python3
"""ImgToolbox 核心逻辑（不依赖 tkinter，可单独测试）。

职责划分：
- ``Photo`` / ``read_photo`` / ``collect_images``：读取图片元数据；
- 模板渲染与校验：``render_template`` / ``validate_template``；
- 输出计划：``plan_outputs``，预览与实际写入使用同一套输出路径；
- 缩放与编码：``ResizeSpec`` / ``compute_target`` / ``process_photo``；
- PDF 合成：``build_pdf``。

GUI 层只负责展示和调度，见 ``imgtoolbox.py``。
"""
from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Sequence

from PIL import Image, ImageOps
from reportlab.pdfgen import canvas as pdf_canvas

# ---------------------------------------------------------------- 常量

IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png"})
INVALID_CHARS = frozenset('<>:"/\\|?*')
DEFAULT_TEMPLATE = "IMG_{n:000}{ext}"
HANDLED_DIR_NAME = "handled"

QUALITY_MIN = 60
QUALITY_MAX = 100
QUALITY_DEFAULT = 88

JPEG_SUFFIX = ".jpg"
PNG_SUFFIX = ".png"

TOKEN_RE = re.compile(r"\{(?P<token>[A-Za-z]+)(?::(?P<fmt>[^}]*))?\}")
KNOWN_TOKENS = frozenset({"name", "ext", "n", "date", "exifdate", "w", "h"})
RESERVED_NAMES = re.compile(
    r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])$", re.IGNORECASE)

# EXIF 标签编号
EXIF_ORIENTATION = 274
EXIF_DATETIME_ORIGINAL = 36867
EXIF_DATETIME_DIGITIZED = 36868
EXIF_DATETIME = 306

# EXIF 方向 -> PDF 画布矩阵 (a, b, c, d)，点为列向量：
#   x' = a*x + c*y,  y' = b*x + d*y
# 这组矩阵与 PIL.ImageOps.exif_transpose 的行为逐像素核对过。
EXIF_ORIENTATION_MATRIX = {
    1: (1.0, 0.0, 0.0, 1.0),
    2: (-1.0, 0.0, 0.0, 1.0),
    3: (-1.0, 0.0, 0.0, -1.0),
    4: (1.0, 0.0, 0.0, -1.0),
    5: (0.0, -1.0, -1.0, 0.0),
    6: (0.0, -1.0, 1.0, 0.0),
    7: (0.0, 1.0, 1.0, 0.0),
    8: (0.0, 1.0, -1.0, 0.0),
}

# 输出计划状态
STATUS_OK = "ok"
STATUS_UNREADABLE = "unreadable"
STATUS_INVALID = "invalid"
STATUS_CONFLICT = "conflict"
STATUS_EXISTS = "exists"
STATUS_SAME_SOURCE = "same_source"

STATUS_LABELS = {
    STATUS_OK: "可以执行",
    STATUS_UNREADABLE: "无法读取",
    STATUS_INVALID: "名字非法",
    STATUS_CONFLICT: "重名冲突",
    STATUS_EXISTS: "已存在",
    STATUS_SAME_SOURCE: "会覆盖源文件",
}


class ImageToolboxError(Exception):
    """可直接展示给用户的处理错误。"""


# ---------------------------------------------------------------- 文件模型

@dataclass(frozen=True)
class Photo:
    path: Path
    width: int
    height: int
    taken: datetime | None
    modified: datetime

    @property
    def size_label(self) -> str:
        if self.width <= 0 or self.height <= 0:
            return "无法读取"
        return f"{self.width}×{self.height}"


def path_key(path: str | os.PathLike[str]) -> str:
    """用于比较路径的稳定键（Windows 下不区分大小写）。"""
    return os.path.normcase(os.path.abspath(os.fspath(path)))


_EXIF_DATETIME_RE = re.compile(
    r"^\s*(\d{4})[:\-/](\d{2})[:\-/](\d{2})[ T](\d{2}):(\d{2}):(\d{2})")


def parse_exif_datetime(value: object) -> datetime | None:
    if not value:
        return None
    text = str(value).strip().strip("\x00")
    match = _EXIF_DATETIME_RE.match(text)
    if not match:
        return None
    try:
        return datetime(*(int(part) for part in match.groups()))
    except ValueError:
        return None


def _orientation_from_exif(exif: Image.Exif | None) -> int:
    if not exif:
        return 1
    try:
        orientation = int(exif.get(EXIF_ORIENTATION, 1) or 1)
    except (TypeError, ValueError):
        return 1
    return orientation if 1 <= orientation <= 8 else 1


def _read_exif(image: Image.Image) -> Image.Exif | None:
    """尽量廉价地读取 EXIF。

    PNG 的 ``Image.getexif()`` 会整图解码（eXIf 块可能在 IDAT 之后），
    43 张十几 MB 的截图会白白多花几十秒。PNG 改为直接解析 ``info``
    里已经读到的 eXIf 字节，不碰像素数据；读不到就当作没有 EXIF。
    """
    if image.format in ("JPEG", "MPO"):
        return image.getexif()

    data = image.info.get("exif")
    if not data:
        return None
    try:
        exif = Image.Exif()
        exif.load(data)
    except (OSError, TypeError, ValueError, SyntaxError):
        return None
    return exif


def oriented_size(width: int, height: int, orientation: int) -> tuple[int, int]:
    """按 EXIF 方向返回显示尺寸。"""
    if orientation in (5, 6, 7, 8):
        return height, width
    return width, height


def read_photo(path: Path) -> Photo:
    """读取单张图片的尺寸、拍摄时间与修改时间。

    文件已消失时抛出 OSError；文件无法解码时返回 0×0 的 Photo，
    由输出计划标记为“无法读取”，而不是让整个批次失败。
    """
    modified = datetime.fromtimestamp(path.stat().st_mtime)

    try:
        with Image.open(path) as image:
            width, height = image.size
            exif = _read_exif(image)
    except (OSError, ValueError, Image.DecompressionBombError):
        return Photo(path=path, width=0, height=0, taken=None, modified=modified)

    taken = None
    if exif is not None:
        for tag in (
            EXIF_DATETIME_ORIGINAL,
            EXIF_DATETIME_DIGITIZED,
            EXIF_DATETIME,
        ):
            taken = parse_exif_datetime(exif.get(tag))
            if taken is not None:
                break

    width, height = oriented_size(width, height, _orientation_from_exif(exif))
    return Photo(path=path, width=width, height=height,
                 taken=taken, modified=modified)


def collect_images(
    inputs: Iterable[str | os.PathLike[str]],
    should_stop: Callable[[], bool] | None = None,
) -> list[Path]:
    """展开文件/文件夹，返回去重后的图片路径（递归，跳过符号链接循环）。

    目录不可读时静默跳过；``should_stop`` 返回 True 时尽快结束。
    """
    seen: set[str] = set()
    found: list[Path] = []

    def add(candidate: Path) -> None:
        key = path_key(candidate)
        if key in seen:
            return
        seen.add(key)
        found.append(candidate)

    for raw in inputs:
        if should_stop is not None and should_stop():
            break
        path = Path(raw)
        if path.is_dir():
            for dirpath, dirnames, filenames in os.walk(
                    path, onerror=lambda _error: None):
                if should_stop is not None and should_stop():
                    break
                # 默认输出目录就叫 handled；再次导入上层文件夹时跳过它，
                # 避免把上次的成品当成源图。直接选中 handled 本身仍可导入。
                dirnames[:] = [
                    name for name in dirnames
                    if name.casefold() != HANDLED_DIR_NAME
                ]
                dirnames.sort()
                for name in sorted(filenames):
                    candidate = Path(dirpath) / name
                    if candidate.suffix.lower() in IMAGE_EXTENSIONS:
                        add(candidate)
        elif path.is_file() and path.suffix.lower() in IMAGE_EXTENSIONS:
            add(path)

    found.sort(key=lambda item: str(item).casefold())
    return found


# ---------------------------------------------------------------- 命名模板

_NET_DATE_TOKENS = (
    ("yyyy", "%Y"), ("yy", "%y"), ("MM", "%m"), ("dd", "%d"),
    ("HH", "%H"), ("mm", "%M"), ("ss", "%S"),
)


def _translate_date_format(fmt: str) -> str:
    """把常见的 yyyy/MM/dd 写法转成 strftime；含 % 的格式原样使用。"""
    if "%" in fmt:
        return fmt

    pieces: list[str] = []
    index = 0
    while index < len(fmt):
        for token, directive in _NET_DATE_TOKENS:
            if fmt.startswith(token, index):
                pieces.append(directive)
                index += len(token)
                break
        else:
            pieces.append(fmt[index])
            index += 1
    return "".join(pieces)


def format_date(value: datetime, fmt: str | None) -> str:
    if not fmt:
        return value.strftime("%Y%m%d")
    try:
        return value.strftime(_translate_date_format(fmt))
    except (ValueError, OSError):
        return value.strftime("%Y%m%d")


def validate_date_format(fmt: str) -> bool:
    if not fmt:
        return True
    try:
        datetime(2000, 1, 2, 3, 4, 5).strftime(_translate_date_format(fmt))
    except (ValueError, OSError):
        return False
    return True


def format_index(index: int, fmt: str | None) -> str:
    if not fmt:
        return str(index)
    if re.fullmatch(r"0+", fmt):
        return str(index).zfill(len(fmt))
    return format(index, fmt)


def render_template(pattern: str, photo: Photo, index: int) -> str:
    def replace(match: re.Match[str]) -> str:
        token = match.group("token").lower()
        fmt = match.group("fmt")

        if token == "name":
            return photo.path.stem
        if token == "ext":
            return photo.path.suffix
        if token == "n":
            try:
                return format_index(index, fmt)
            except (ValueError, TypeError):
                return str(index)
        if token == "w":
            return str(photo.width)
        if token == "h":
            return str(photo.height)
        if token == "date":
            return format_date(photo.modified, fmt)
        if token == "exifdate":
            return format_date(photo.taken or photo.modified, fmt)
        return match.group(0)

    return TOKEN_RE.sub(replace, pattern)


def validate_template(pattern: str) -> list[str]:
    """返回模板问题列表；空列表表示可以渲染。"""
    if not pattern.strip():
        return ["模板不能为空"]

    errors: list[str] = []
    matches = list(TOKEN_RE.finditer(pattern))

    for match in matches:
        token = match.group("token").lower()
        if token not in KNOWN_TOKENS:
            errors.append(
                f"未知占位符 {{{match.group('token')}}}，可用："
                "{name} {ext} {n} {date} {exifdate} {w} {h}")

    remainder = TOKEN_RE.sub("", pattern)
    if "{" in remainder or "}" in remainder:
        errors.append("花括号不配对，或占位符里包含不支持的字符")

    if not matches:
        errors.append("模板至少要有一个占位符，例如 {n:000}")

    ext_matches = [m for m in matches if m.group("token").lower() == "ext"]
    if len(ext_matches) > 1:
        errors.append("{ext} 只能出现一次")
    if ext_matches:
        last_ext = ext_matches[-1]
        if last_ext.end() != len(pattern):
            errors.append("{ext} 只能放在模板末尾")
        has_other_content = any(
            m.group("token").lower() != "ext" for m in matches
        ) or bool(TOKEN_RE.sub("", pattern[:last_ext.start()]).strip())
        if not has_other_content:
            errors.append("模板不能只有 {ext}，否则文件名为空")

    for match in matches:
        token = match.group("token").lower()
        fmt = match.group("fmt")
        if token == "n" and fmt:
            try:
                format_index(1, fmt)
            except (ValueError, TypeError):
                errors.append(
                    f"序号格式 {match.group(0)!r} 无效，示例：{{n:03d}}")
        elif token in ("date", "exifdate") and fmt:
            if not validate_date_format(fmt):
                errors.append(
                    f"日期格式 {fmt!r} 无效，示例：{{date:%Y%m%d}}")

    return errors


def output_stem(rendered: str) -> str:
    """去掉模板渲染结果末尾的图片扩展名，得到输出文件的主名。

    只去掉图片扩展名，所以包含点号的日期（如 ``2024.10.24``）不会被截断。
    """
    suffix = Path(rendered).suffix
    if suffix and suffix.lower() in IMAGE_EXTENSIONS:
        return rendered[: -len(suffix)]
    return rendered


def choose_format(source_suffix: str, out_format: str) -> str:
    if out_format == "png":
        return "png"
    if out_format == "jpeg":
        return "jpeg"
    return "png" if source_suffix.lower() == ".png" else "jpeg"


def suffix_for(image_format: str) -> str:
    return PNG_SUFFIX if image_format == "png" else JPEG_SUFFIX


def target_filename(rendered: str, source_suffix: str, out_format: str) -> str:
    return output_stem(rendered) + suffix_for(choose_format(source_suffix, out_format))


def validate_filename(name: str) -> str | None:
    if not name:
        return "文件名为空"
    if len(name) > 255:
        return "文件名超过 255 个字符"
    if name.endswith((" ", ".")):
        return "文件名不能以空格或句点结尾"
    if not name.strip(" ."):
        return "文件名不能只由空格或句点组成"

    for char in name:
        if char in INVALID_CHARS or ord(char) < 32:
            return f"文件名包含非法字符 {char!r}"

    stem = name.split(".", 1)[0].rstrip(" ")
    if RESERVED_NAMES.fullmatch(stem):
        return f"'{stem}' 是 Windows 保留设备名"
    return None


# ---------------------------------------------------------------- 排序与计划

def natural_key(text: str) -> list[tuple[int, object]]:
    parts = re.split(r"(\d+)", text)
    return [
        (1, int(part)) if part.isdecimal() else (0, part.casefold())
        for part in parts
    ]


def sort_photos(photos: Sequence[Photo], mode: str) -> list[Photo]:
    if mode == "modified":
        key = lambda photo: (photo.modified, str(photo.path).casefold())
    elif mode == "taken":
        key = lambda photo: (
            photo.taken or photo.modified, str(photo.path).casefold())
    else:
        key = lambda photo: (
            natural_key(photo.path.name), str(photo.path).casefold())
    return sorted(photos, key=key)


@dataclass
class PlanItem:
    photo: Photo
    rendered: str
    target: Path
    status: str = STATUS_OK
    message: str = ""

    @property
    def ok(self) -> bool:
        return self.status == STATUS_OK

    @property
    def status_label(self) -> str:
        return STATUS_LABELS.get(self.status, self.status)


def plan_outputs(
    photos: Sequence[Photo],
    pattern: str,
    start_index: int = 1,
    sort_mode: str = "name",
    out_dir: str | os.PathLike[str] | None = None,
    out_format: str = "keep",
    overwrite: bool = False,
) -> list[PlanItem]:
    """计算每个源文件真正的输出路径与状态。

    ``out_dir`` 为 None 时使用“源图片所在文件夹/handled”；这样多选
    不同目录的图片时会各自落到自己的 handled 里。预览和实际写入都
    使用这里的 ``target``，所以不会出现“预览查 A、实际写 B”的情况。

    存在以下任一情况时状态不是 ``ok``：文件名非法、图片无法读取、
    多个源映射到同一目标、目标与源文件相同、目标被批次内其它源文件
    占用、目标已存在且未允许覆盖。
    """
    if start_index < 0:
        raise ValueError("起始序号不能为负")

    base_dir = Path(out_dir) if out_dir is not None else None
    items: list[PlanItem] = []

    for index, photo in enumerate(sort_photos(photos, sort_mode), start_index):
        rendered = render_template(pattern, photo, index)
        stem = output_stem(rendered)
        filename = target_filename(rendered, photo.path.suffix, out_format)
        target_dir = (
            base_dir
            if base_dir is not None
            else photo.path.parent / HANDLED_DIR_NAME
        )
        target = target_dir / filename
        item = PlanItem(photo=photo, rendered=rendered, target=target)

        if photo.width <= 0 or photo.height <= 0:
            item.status = STATUS_UNREADABLE
            item.message = "图片无法读取或已损坏"
        elif not stem.strip():
            item.status = STATUS_INVALID
            item.message = "模板没有生成有效的文件名"
        else:
            problem = validate_filename(filename)
            if problem:
                item.status = STATUS_INVALID
                item.message = problem
        items.append(item)

    # 1) 批次内部重名（不区分大小写）
    groups: dict[str, list[PlanItem]] = {}
    for item in items:
        if item.status == STATUS_OK:
            groups.setdefault(path_key(item.target), []).append(item)
    for group in groups.values():
        if len(group) < 2:
            continue
        preview = "、".join(other.photo.path.name for other in group[:3])
        for item in group:
            item.status = STATUS_CONFLICT
            item.message = f"{len(group)} 个文件会输出到同一个名字（{preview}）"

    # 2) 与源文件/磁盘现有文件冲突
    source_keys = {path_key(item.photo.path) for item in items}
    for item in items:
        if item.status != STATUS_OK:
            continue

        target_key = path_key(item.target)
        if target_key == path_key(item.photo.path):
            item.status = STATUS_SAME_SOURCE
            item.message = "输出路径就是源文件，源文件不会被覆盖"
        elif target_key in source_keys:
            item.status = STATUS_CONFLICT
            item.message = "输出路径与批次内某个源文件相同"
        elif item.target.is_dir():
            item.status = STATUS_EXISTS
            item.message = "同名文件夹已存在，无法写入文件"
        elif item.target.exists() and not overwrite:
            item.status = STATUS_EXISTS
            item.message = "输出文件已存在（可勾选“覆盖同名文件”）"

    return items


def plan_counts(items: Sequence[PlanItem]) -> tuple[int, int]:
    """返回 (可执行数, 问题数)。"""
    ready = sum(1 for item in items if item.ok)
    return ready, len(items) - ready


# ---------------------------------------------------------------- 缩放与编码

@dataclass(frozen=True)
class ResizeSpec:
    mode: str = "none"          # none / width / percent
    value: str = ""


def _parse_percent(text: str) -> float | None:
    raw = text.strip().rstrip("%").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def compute_target(width: int, height: int,
                   spec: ResizeSpec) -> tuple[int, int] | None:
    """返回缩放后的尺寸；None 表示不缩放（含“不放大”规则）。"""
    if width <= 0 or height <= 0 or spec.mode == "none":
        return None

    if spec.mode == "width":
        raw = spec.value.strip()
        if not raw.isdecimal():
            return None
        target_width = int(raw)
        if target_width <= 0 or width <= target_width:
            return None
        return (
            target_width,
            max(1, round(height * target_width / width)),
        )

    if spec.mode == "percent":
        percent = _parse_percent(spec.value)
        if percent is None:
            return None
        scale = percent / 100.0
        if scale >= 1.0:        # 只缩小，不放大
            return None
        return max(1, round(width * scale)), max(1, round(height * scale))

    return None


def validate_resize_spec(spec: ResizeSpec) -> str | None:
    if spec.mode == "none":
        return None
    if spec.mode == "width":
        raw = spec.value.strip()
        if not raw.isdecimal() or int(raw) <= 0:
            return "宽度必须是大于 0 的整数，例如 1920"
        return None
    if spec.mode == "percent":
        percent = _parse_percent(spec.value)
        if percent is None:
            return "百分比必须是大于 0 的数字，例如 50"
        if percent > 100:
            return "本工具不放大图片，百分比请填 1–100"
        return None
    return f"未知的缩放模式：{spec.mode}"


def _safe_dpi(value: object) -> tuple[float, float] | None:
    try:
        x, y = value  # type: ignore[misc]
        x, y = float(x), float(y)
    except (TypeError, ValueError):
        return None
    return (x, y) if x > 0 and y > 0 else None


def _flatten_to_rgb(image: Image.Image) -> Image.Image:
    """把带透明通道的图片压到白底，便于保存为 JPEG。"""
    has_alpha = (
        image.mode in ("RGBA", "LA", "PA")
        or (image.mode == "P" and "transparency" in image.info)
    )
    if has_alpha:
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, "white")
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    if image.mode != "RGB":
        return image.convert("RGB")
    return image


def _exif_bytes(exif: Image.Exif) -> bytes | None:
    try:
        data = exif.tobytes()
    except (AttributeError, TypeError, ValueError):
        return None
    return data or None


def process_photo(
    photo: Photo,
    out_path: str | os.PathLike[str],
    spec: ResizeSpec,
    quality: int = QUALITY_DEFAULT,
    out_format: str = "keep",
) -> Path:
    """把 ``photo`` 处理后写到 ``out_path``，返回输出路径。

    无需缩放且格式不变时直接 ``copy2``，避免无谓的重新编码；
    需要重新编码时保留 EXIF、ICC 色彩配置和 DPI。
    """
    out_path = Path(out_path)
    if path_key(out_path) == path_key(photo.path):
        raise ImageToolboxError("输出路径与源文件相同，拒绝覆盖源文件")
    quality = max(1, min(100, int(quality)))

    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ImageToolboxError(f"无法创建输出目录：{exc}") from exc

    source_format = "png" if photo.path.suffix.lower() == ".png" else "jpeg"
    final_format = choose_format(photo.path.suffix, out_format)

    try:
        with Image.open(photo.path) as raw:
            is_jpeg = raw.format in ("JPEG", "MPO")
            exif = _read_exif(raw)
            orientation = _orientation_from_exif(exif)
            display_width, display_height = oriented_size(
                *raw.size, orientation)
            target_size = compute_target(display_width, display_height, spec)

            # 尺寸和格式都不用变：直接复制，保留原始字节
            if target_size is None and final_format == source_format:
                shutil.copy2(photo.path, out_path)
                return out_path

            icc_profile = raw.info.get("icc_profile")
            dpi = _safe_dpi(raw.info.get("dpi"))

            if is_jpeg:
                image = (
                    ImageOps.exif_transpose(raw)
                    if orientation != 1 else raw
                )
                if image is None:
                    raise ImageToolboxError(
                        f"无法读取图片方向信息：{photo.path.name}")

                target_size = compute_target(
                    image.width, image.height, spec)
                if target_size is not None:
                    image = image.resize(
                        target_size, Image.Resampling.LANCZOS)

                exif = image.getexif()
                if exif.get(EXIF_ORIENTATION):
                    exif[EXIF_ORIENTATION] = 1
                exif_bytes = _exif_bytes(exif)
            else:
                # PNG 没有方向时一定不要走 exif_transpose（会整图解码）
                if orientation != 1:
                    image = ImageOps.exif_transpose(raw)
                    if image is None:
                        raise ImageToolboxError(
                            f"无法读取图片方向信息：{photo.path.name}")
                    target_size = compute_target(
                        image.width, image.height, spec)
                    if target_size is not None:
                        image = image.resize(
                            target_size, Image.Resampling.LANCZOS)
                elif target_size is not None:
                    image = raw.resize(
                        target_size, Image.Resampling.LANCZOS)
                else:
                    image = raw
                # 重新编码的 PNG 不写回 EXIF，避免方向被重复应用
                exif_bytes = None

            common: dict[str, object] = {}
            if exif_bytes:
                common["exif"] = exif_bytes
            if icc_profile:
                common["icc_profile"] = icc_profile
            if dpi:
                common["dpi"] = dpi

            if final_format == "jpeg":
                _flatten_to_rgb(image).save(
                    out_path, "JPEG", quality=quality, optimize=True,
                    **common)
            else:
                if image.mode in ("CMYK", "YCbCr", "LAB", "HSV"):
                    image = image.convert("RGB")
                image.save(out_path, "PNG", **common)
    except ImageToolboxError:
        raise
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise ImageToolboxError(f"处理 {photo.path.name} 失败：{exc}") from exc

    return out_path


# ---------------------------------------------------------------- PDF

def build_pdf(
    image_paths: Sequence[str | os.PathLike[str]],
    pdf_path: str | os.PathLike[str],
) -> int:
    """按顺序把图片合成 PDF，返回页数。

    - 所有页使用同一个宽度：选中图片中最宽的那张；
    - 较窄的图片等比放大到该宽度，页面高度随图片比例变化，没有白边；
    - 1 像素 = 1 PDF 点（72 dpi），页面尺寸由图片本身决定，不再套 A4；
    - 应用 EXIF 方向；透明 PNG 使用 ``mask="auto"``。
    """
    paths = [Path(path) for path in image_paths]
    if not paths:
        raise ImageToolboxError("没有可用的图片，PDF 未生成")

    pdf_path = Path(pdf_path)
    pdf_key = path_key(pdf_path)
    if any(path_key(path) == pdf_key for path in paths):
        raise ImageToolboxError("PDF 路径与某张图片相同，会覆盖图片，已拒绝")
    try:
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ImageToolboxError(f"无法创建 PDF 所在目录：{exc}") from exc

    # 先读所有图的尺寸/方向，确定统一页宽；读失败的跳过
    entries: list[tuple[Path, int, int, int]] = []
    for path in paths:
        try:
            with Image.open(path) as image:
                width, height = image.size
                orientation = _orientation_from_exif(_read_exif(image))
        except (OSError, ValueError, Image.DecompressionBombError):
            continue
        if width > 0 and height > 0:
            entries.append((path, width, height, orientation))

    if not entries:
        raise ImageToolboxError("没有可用的图片，PDF 未生成")

    page_width_px = max(
        oriented_size(width, height, orientation)[0]
        for _path, width, height, orientation in entries
    )
    # 1 像素 = 1 PDF 点；页面宽度就是最宽那张的显示宽度
    page_width = float(page_width_px)

    first_display_width, first_display_height = oriented_size(
        entries[0][1], entries[0][2], entries[0][3])
    first_height = page_width * first_display_height / first_display_width

    document = pdf_canvas.Canvas(
        str(pdf_path), pagesize=(page_width, first_height))
    pages = 0
    try:
        for path, width, height, orientation in entries:
            display_width, display_height = oriented_size(
                width, height, orientation)
            scale = page_width / display_width     # 窄图也放大到统一页宽
            page_height = display_height * scale
            draw_width, draw_height = width * scale, height * scale

            document.setPageSize((page_width, page_height))
            document.saveState()
            document.translate(page_width / 2.0, page_height / 2.0)
            matrix = EXIF_ORIENTATION_MATRIX.get(orientation)
            if matrix is not None and orientation != 1:
                document.transform(*matrix, 0.0, 0.0)
            document.drawImage(
                str(path),
                -draw_width / 2.0,
                -draw_height / 2.0,
                draw_width,
                draw_height,
                mask="auto")
            document.restoreState()
            document.showPage()
            pages += 1

        if pages == 0:
            raise ImageToolboxError("没有可用的图片，PDF 未生成")
        document.save()
    except Exception:
        try:
            pdf_path.unlink()
        except OSError:
            pass
        raise

    return pages
