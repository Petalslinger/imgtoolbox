#!/usr/bin/env python3
"""ImgToolbox 核心逻辑（不依赖 tkinter，可单独测试）。

与网页版一致，四个分区彼此独立：

- 批量重命名：只改文件名，图片内容与格式不变；
- 改分辨率：只改尺寸，格式与文件名不变；
- 转格式：只更换图片编码，尺寸与文件名（可选）不变；
- 导出 PDF：按文件池顺序合并为一份 PDF。

前三个分区支持两种落盘方式：

- **原位复写**：直接改名/覆盖源文件，执行前由 GUI 确认一次；
- **另存副本**：源文件保持只读，结果写入指定文件夹（留空时写入
  源图片所在文件夹的 ``handled`` 子目录）。

所有写入都先写同目录临时文件，再 ``os.replace`` 原子替换；重命名采用
「全部改为临时名 → 全部改为目标名」的两阶段方案，支持 a↔b 这类互换。

GUI 只负责展示与调度，见 ``imgtoolbox.py``。
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import uuid
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterable, Sequence

from PIL import Image, ImageOps
from reportlab import rl_config
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas as pdf_canvas

from imgtoolbox_ocr import draw_text_layer

if TYPE_CHECKING:  # pragma: no cover - 仅用于类型标注，运行时不导入
    from imgtoolbox_journal import Journal

# PDF 里的图片流默认会被 reportlab 再做一层 ASCII85 编码，体积凭空多约 25%。
# 改成二进制流后内容不变，所有 PDF 阅读器都能打开，JPEG 基本等于原图大小。
rl_config.useA85 = 0

# ---------------------------------------------------------------- 常量

IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".webp"})
INVALID_CHARS = frozenset('<>:"/\\|?*')
HANDLED_DIR_NAME = "handled"

QUALITY_MIN = 60
QUALITY_MAX = 100
QUALITY_DEFAULT = 92

FORMAT_EXTENSIONS = {"png": ".png", "jpeg": ".jpg", "webp": ".webp"}
FORMAT_LABELS = {"png": "PNG", "jpeg": "JPEG", "webp": "WebP"}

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
STATUS_SKIP = "skip"
STATUS_UNREADABLE = "unreadable"
STATUS_INVALID = "invalid"
STATUS_CONFLICT = "conflict"
STATUS_EXISTS = "exists"
STATUS_SAME_SOURCE = "same_source"

# 原因码：界面用它做判断，不要再靠 message 文案
REASON_UPSCALE_BLOCKED = "upscale_blocked"

STATUS_LABELS = {
    STATUS_OK: "可以执行",
    STATUS_SKIP: "无需处理",
    STATUS_UNREADABLE: "无法读取",
    STATUS_INVALID: "名字非法",
    STATUS_CONFLICT: "重名冲突",
    STATUS_EXISTS: "已存在",
    STATUS_SAME_SOURCE: "会覆盖源文件",
}


class ImageToolboxError(Exception):
    """可直接展示给用户的处理错误。"""


class JobCancelled(Exception):
    """后台任务被用户取消；已写入的文件不回滚。"""


# ---------------------------------------------------------------- 文件模型

def format_of_suffix(suffix: str) -> str:
    """按扩展名返回 png / jpeg / webp；未知扩展名按 JPEG 处理。"""
    lowered = suffix.lower()
    if lowered == ".png":
        return "png"
    if lowered == ".webp":
        return "webp"
    return "jpeg"


def format_of_image_format(name: str | None) -> str:
    """把 Pillow 的 ``Image.format`` 归一到 png / jpeg / webp。

    读不出真实格式时返回空字符串，调用方应退回按后缀判断；JPEG 的
    变体（MPO）同样按 jpeg 处理。
    """
    if not name:
        return ""
    lowered = name.lower()
    if lowered == "png":
        return "png"
    if lowered == "webp":
        return "webp"
    if lowered in ("jpeg", "jpg", "mpo"):
        return "jpeg"
    return ""


@dataclass(frozen=True)
class Photo:
    path: Path
    width: int
    height: int
    taken: datetime | None
    modified: datetime
    # 文件里真实的编码格式（png / jpeg / webp）；读不到时为空，
    # 由 image_format 按后缀兜底。
    file_format: str = ""

    @property
    def size_label(self) -> str:
        if self.width <= 0 or self.height <= 0:
            return "无法读取"
        return f"{self.width}×{self.height}"

    @property
    def image_format(self) -> str:
        """图片的真实格式；未知时按后缀推断。"""
        return self.file_format or format_of_suffix(self.path.suffix)


@dataclass
class PlanItem:
    """一条待处理记录；预览与实际执行共用同一个 ``target``。"""

    photo: Photo
    target: Path
    status: str = STATUS_OK
    message: str = ""
    new_name: str = ""
    target_size: tuple[int, int] | None = None
    page_size: tuple[float, float] | None = None
    page_index: int = 0
    changed: bool = True
    # 机器可读的原因码；界面不要再靠 message 文案判断
    reason: str = ""

    @property
    def ok(self) -> bool:
        """可以执行，或本来就无需处理。"""
        return self.status in (STATUS_OK, STATUS_SKIP)

    @property
    def actionable(self) -> bool:
        return self.status == STATUS_OK

    @property
    def problem(self) -> bool:
        return not self.ok

    @property
    def status_label(self) -> str:
        return STATUS_LABELS.get(self.status, self.status)


@dataclass
class JobResult:
    item: PlanItem
    ok: bool
    path: Path | None = None
    error: str = ""
    skipped: bool = False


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

    PNG/WebP 的 ``Image.getexif()`` 可能触发整图解码，改为直接解析
    ``info`` 里已经读到的 eXIf 字节，不碰像素数据；读不到就当作没有 EXIF。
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
            file_format = format_of_image_format(image.format)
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
                 taken=taken, modified=modified, file_format=file_format)


def collect_images(
    inputs: Iterable[str | os.PathLike[str]],
    recursive: bool = True,
    should_stop: Callable[[], bool] | None = None,
) -> list[Path]:
    """展开文件/文件夹，返回去重后的图片路径。

    ``recursive`` 为 False 时只读取所选文件夹的顶层文件。递归时会跳过
    名为 ``handled`` 的子目录，避免把上次的成品当成源图；直接选中
    ``handled`` 本身仍然可以导入。
    """
    seen: set[str] = set()
    found: list[Path] = []

    def add(candidate: Path) -> None:
        key = path_key(candidate)
        if key in seen:
            return
        seen.add(key)
        found.append(candidate)

    def stopped() -> bool:
        return should_stop is not None and should_stop()

    for raw in inputs:
        if stopped():
            break
        path = Path(raw)
        if path.is_dir():
            if recursive:
                for dirpath, dirnames, filenames in os.walk(
                        path, onerror=lambda _error: None):
                    if stopped():
                        break
                    dirnames[:] = [
                        name for name in dirnames
                        if name.casefold() != HANDLED_DIR_NAME
                    ]
                    dirnames.sort()
                    for name in sorted(filenames):
                        candidate = Path(dirpath) / name
                        if candidate.suffix.lower() in IMAGE_EXTENSIONS:
                            add(candidate)
            else:
                try:
                    children = sorted(path.iterdir(),
                                      key=lambda item: item.name.casefold())
                except OSError:
                    continue
                for candidate in children:
                    if stopped():
                        break
                    if (candidate.is_file()
                            and candidate.suffix.lower() in IMAGE_EXTENSIONS):
                        add(candidate)
        elif path.is_file() and path.suffix.lower() in IMAGE_EXTENSIONS:
            add(path)

    found.sort(key=lambda item: str(item).casefold())
    return found


# ---------------------------------------------------------------- 排序

def natural_key(text: str) -> list[tuple[int, object]]:
    parts = re.split(r"(\d+)", text)
    return [
        (1, int(part)) if part.isdecimal() else (0, part.casefold())
        for part in parts
    ]


def sort_photos(
    photos: Sequence[Photo],
    mode: str,
    descending: bool = False,
) -> list[Photo]:
    """按名称（自然/字典序）、修改时间或拍摄时间排序。"""
    if mode == "modified":
        key = lambda photo: (photo.modified, str(photo.path).casefold())
    elif mode == "taken":
        key = lambda photo: (
            photo.taken or photo.modified, str(photo.path).casefold())
    elif mode == "lex":
        key = lambda photo: (photo.path.name.casefold(), str(photo.path).casefold())
    else:
        key = lambda photo: (
            natural_key(photo.path.name), str(photo.path).casefold())
    return sorted(photos, key=key, reverse=descending)


# ---------------------------------------------------------------- 文件名校验

RESERVED_NAMES = re.compile(
    r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])$", re.IGNORECASE)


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


def _sanitize_component(text: str) -> str:
    cleaned = "".join(
        "_" if char in INVALID_CHARS or ord(char) < 32 else char
        for char in text).strip(" .")
    return cleaned or "图片"


# ---------------------------------------------------------------- 重命名规则

@dataclass(frozen=True)
class RenameRule:
    """重命名规则，按 ①→②→③ 顺序叠加。

    ④ 自定义重命名是另一条入口：``custom_on`` 为真时，不再对原文件名
    做 ① 查找替换（也就没有正则匹配），而是直接用 ``custom_names``：

    - 只有 1 个名字：所有图片统一使用它作为新主名；
    - 有多个名字：按图片顺序逐行对应；
    - ② 加前缀与 ③ 重新编号仍会叠加在自定义名字上。

    名字里带 ``.jpg`` / ``.png`` 等图片后缀时视为完整文件名（连后缀
    一起替换）；不带后缀则沿用每张图自己的后缀。

    ``folder_name_on`` 为真时改用每张图所在文件夹的名字作为新主名，
    同样不执行 ① 查找替换；②③ 仍可叠加。
    """

    replace_on: bool = False
    find: str = ""
    replace_with: str = ""
    use_regex: bool = False
    case_sensitive: bool = False

    prefix_on: bool = False
    prefix: str = ""

    number_on: bool = False
    start_at: int = 1
    step_by: int = 1
    pad_to: int = 3
    number_order: str = "asc"      # asc / desc
    number_pos: str = "suffix"     # suffix / prefix
    number_sep: str = "_"

    custom_on: bool = False
    custom_names: tuple[str, ...] = ()

    # 页码补零：保留原页码，只把末尾 1–2 位数字补到 3 位
    # （12345_p1 → 12345_p001）；与自定义名称互斥，优先级更高。
    page_pad_on: bool = False

    # 直接用图片所在文件夹的名字作为新主名；① 查找替换不参与，
    # ② 加前缀与 ③ 编号仍可叠加。
    folder_name_on: bool = False


_GROUP_REF = re.compile(r"\$(\d{1,2}|\{[^}]+\})")


def _translate_group_refs(text: str) -> str:
    """把 $1 / 1 形式的分组引用翻译成 Python 的 \\1 / \\g<1>。

    网页端用 JavaScript 正则，分组引用写 $1；Python 写 \\1。两边都接受，
    同一串里不要混用两种写法。
    """
    def replace(match: re.Match[str]) -> str:
        body = match.group(1)
        if body.startswith("{"):
            return "\\g<" + body[1:-1] + ">"
        return "\\" + body

    return _GROUP_REF.sub(replace, text)


def _replace_literal_insensitive(name: str, find: str, repl: str) -> str:
    """不区分大小写的字面量替换；替换串按字面处理，\1 不会被解释。"""
    if not find:
        return name
    return re.sub(re.escape(find), lambda _match: repl, name,
                  flags=re.IGNORECASE)


def _decorate_rename_base(
    name: str,
    index: int,
    total: int,
    rule: RenameRule,
) -> str:
    """在已有主名上叠加 ② 前缀与 ③ 编号。"""
    if rule.prefix_on and rule.prefix:
        name = rule.prefix + name

    if rule.number_on:
        start = int(rule.start_at)
        step = int(rule.step_by)
        if rule.number_order == "desc":
            number = start + (total - 1 - index) * step
        else:
            number = start + index * step
        width = max(1, min(12, int(rule.pad_to)))
        token = str(max(0, number)).zfill(width)
        sep = rule.number_sep or ""
        if rule.number_pos == "prefix":
            name = token + sep + name
        else:
            name = name + sep + token

    return name


def apply_rename_rules(
    base: str,
    index: int,
    total: int,
    rule: RenameRule,
) -> str:
    """把一个主名按 ①→②→③ 变换；索引从 0 开始，顺序即文件池顺序。

    自定义重命名不走这里，见 :func:`custom_name_for`。
    """
    name = base

    if rule.replace_on and rule.find:
        if rule.use_regex:
            try:
                name = re.sub(
                    rule.find,
                    _translate_group_refs(rule.replace_with),
                    name,
                    flags=0 if rule.case_sensitive else re.IGNORECASE,
                )
            except re.error:
                # 规则校验已拦截非法正则；这里再兜底一次，保持原名
                pass
        elif rule.case_sensitive:
            name = name.replace(rule.find, rule.replace_with)
        else:
            name = _replace_literal_insensitive(
                name, rule.find, rule.replace_with)

    return _decorate_rename_base(name, index, total, rule)


def split_custom_name(value: str, fallback_suffix: str) -> tuple[str, str]:
    """拆出用户自定义名称的 (主名, 后缀)。

    带图片后缀时视为完整文件名，后缀按用户写的原样保留；否则主名
    原样返回，后缀沿用源文件的 ``fallback_suffix``。
    """
    text = value.strip()
    lowered = text.lower()
    for suffix in sorted(IMAGE_EXTENSIONS, key=len, reverse=True):
        if lowered.endswith(suffix):
            return text[: -len(suffix)], text[-len(suffix):]
    return text, fallback_suffix


def split_trailing_digits(text: str) -> tuple[str, str]:
    """把主名拆成 (末尾数字之前的部分, 末尾连续数字)。

    只认 ASCII 0–9；没有末尾数字时后半段为空字符串。
    """
    index = len(text)
    while index > 0 and text[index - 1] in "0123456789":
        index -= 1
    return text[:index], text[index:]


def pad_page_number(stem: str, width: int = 3) -> str:
    """把末尾 1–2 位页码补到 ``width`` 位；其余情况原样返回。

    只在页码紧跟在 ``_``、``-``、``p``、``P`` 或空格之后时处理，
    避免把 ``v1.2`` 这类版本号误当成页码。不依赖正则表达式。
    """
    prefix, digits = split_trailing_digits(stem)
    if not prefix or not digits or len(digits) > 2:
        return stem
    if prefix[-1] not in "_-pP ":
        return stem
    return prefix + digits.zfill(max(len(digits), width))


def custom_name_for_stem(
    stem: str,
    suffix: str,
    index: int,
    total: int,
    rule: RenameRule,
) -> str | None:
    """按自定义名单算新文件名；名字不够用时返回 None。"""
    names = rule.custom_names
    if not names:
        return None
    if len(names) == 1:
        entry = names[0]
    elif index < len(names):
        entry = names[index]
    else:
        return None
    base, entry_suffix = split_custom_name(entry, suffix)
    return _decorate_rename_base(base, index, total, rule) + entry_suffix


def custom_name_for(
    photo: Photo,
    index: int,
    total: int,
    rule: RenameRule,
) -> str | None:
    """返回自定义重命名后的完整文件名；名字不够用时返回 None。"""
    return custom_name_for_stem(
        photo.path.stem, photo.path.suffix, index, total, rule)


def compute_rename_name(
    stem: str,
    suffix: str,
    folder: str,
    index: int,
    total: int,
    rule: RenameRule,
) -> str | None:
    """算出第 index 个文件的新文件名（唯一入口）。

    ④ 的优先级：页码补零 > 文件夹名 > 自定义名单 > ①②③。
    页码补零时不叠加 ②③；其余情况都会叠加。
    返回 None 表示自定义名单的行数不够用。
    """
    if rule.page_pad_on:
        return pad_page_number(stem) + suffix
    if rule.folder_name_on:
        base = _sanitize_component(folder or stem)
        return _decorate_rename_base(base, index, total, rule) + suffix
    if rule.custom_on:
        return custom_name_for_stem(
            stem, suffix, index, total, rule)
    return apply_rename_rules(stem, index, total, rule) + suffix


def validate_rename_rule(rule: RenameRule) -> list[str]:
    """返回规则问题列表；空列表表示可以执行。"""
    if rule.page_pad_on:
        # 页码补零不参与 ①–④ 的任何参数，旧参数有误也不应阻止执行
        return []

    errors: list[str] = []

    if (not rule.custom_on and not rule.folder_name_on
            and rule.replace_on and rule.use_regex and rule.find):
        flags = 0 if rule.case_sensitive else re.IGNORECASE
        try:
            re.compile(rule.find, flags)
            # 替换串里的 \1 等分组引用也要在这里暴露出来
            re.sub(rule.find, rule.replace_with, "sample", flags=flags)
        except re.error as exc:
            errors.append(f"正则表达式或替换串无效：{exc}")

    if rule.number_on:
        if not 0 <= int(rule.start_at) <= 999_999:
            errors.append("编号起始值必须在 0–999999 之间")
        if not 1 <= int(rule.step_by) <= 9_999:
            errors.append("编号步长必须在 1–9999 之间")
        if not 1 <= int(rule.pad_to) <= 12:
            errors.append("补零位数必须在 1–12 之间")

    if rule.custom_on and not rule.folder_name_on:
        if not rule.custom_names:
            errors.append("已启用自定义重命名，但没有填写名称")
        elif any(not name.strip(" .") for name in rule.custom_names):
            errors.append("自定义名称不能是空行或只由空格、句点组成")

    if rule.replace_on and rule.find and not rule.replace_with:
        # 允许“删除”，不视为错误
        pass

    return errors


def _rename_base(photo: Photo, index: int, total: int,
                 rule: RenameRule) -> str:
    return apply_rename_rules(photo.path.stem, index, total, rule)


def _target_dir(photo: Photo, in_place: bool,
                out_dir: Path | None) -> Path:
    if in_place:
        return photo.path.parent
    return out_dir if out_dir is not None else photo.path.parent / HANDLED_DIR_NAME


def _mark_duplicate_targets(items: Sequence[PlanItem]) -> None:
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


def plan_rename(
    photos: Sequence[Photo],
    rule: RenameRule,
    in_place: bool = True,
    out_dir: str | os.PathLike[str] | None = None,
    overwrite: bool = False,
) -> list[PlanItem]:
    """计算重命名计划。

    原位复写时只改文件名，不重编码图片内容；目标同名文件若不在本批次
    内，一律拦截，绝不覆盖无关文件。
    """
    base_dir = Path(out_dir) if out_dir is not None else None
    total = len(photos)
    items: list[PlanItem] = []

    for index, photo in enumerate(photos):
        missing_custom = False
        new_name = compute_rename_name(
            photo.path.stem,
            photo.path.suffix,
            photo.path.parent.name,
            index,
            total,
            rule,
        )
        if new_name is None:
            new_name = ""
            missing_custom = True
        target = _target_dir(photo, in_place, base_dir) / new_name
        item = PlanItem(
            photo=photo,
            target=target,
            new_name=new_name,
            changed=(new_name != photo.path.name),
        )

        if missing_custom:
            item.status = STATUS_INVALID
            item.message = "自定义名称不够用：只写 1 行可套用到全部图片"
        elif photo.width <= 0 or photo.height <= 0:
            item.status = STATUS_UNREADABLE
            item.message = "图片无法读取或已损坏"
        elif not Path(new_name).stem.strip(" ."):
            item.status = STATUS_INVALID
            item.message = "规则没有生成有效的文件名"
        else:
            problem = validate_filename(new_name)
            if problem:
                item.status = STATUS_INVALID
                item.message = problem
            elif not item.changed:
                item.status = STATUS_SKIP
                item.message = "文件名不变，不会改名"
        items.append(item)

    _mark_duplicate_targets(items)

    source_keys = {path_key(item.photo.path) for item in items}
    moving_keys = {
        path_key(item.photo.path)
        for item in items
        if item.status == STATUS_OK and item.changed
    }

    for item in items:
        if item.status != STATUS_OK:
            continue
        target_key = path_key(item.target)
        own_key = path_key(item.photo.path)

        if item.target.is_dir():
            item.status = STATUS_CONFLICT
            item.message = "目标位置是同名文件夹，无法写入文件"
            continue

        if in_place:
            if target_key == own_key:
                # 仅大小写变化：目标是源文件本身，允许
                continue
            if item.target.exists():
                if target_key in moving_keys:
                    # 目标会被批次内另一个文件让出，两阶段改名可以处理
                    continue
                item.status = STATUS_EXISTS
                item.message = "目标文件已存在，原位重命名不会覆盖它"
        else:
            if target_key in source_keys:
                item.status = STATUS_CONFLICT
                item.message = "输出路径与批次内某个源文件相同"
            elif item.target.exists() and not overwrite:
                item.status = STATUS_EXISTS
                item.message = "输出位置已有同名文件（可勾选“覆盖同名文件”）"

    return items


def plan_counts(items: Sequence[PlanItem]) -> tuple[int, int]:
    """返回 (可执行数, 问题数)；无需处理的文件两边都不计。"""
    ready = sum(1 for item in items if item.actionable)
    problems = sum(1 for item in items if item.problem)
    return ready, problems


# ---------------------------------------------------------------- 缩放

@dataclass(frozen=True)
class ResizeSpec:
    mode: str = "width"       # width / height / percent
    value: str = "1920"
    allow_upscale: bool = False


@dataclass(frozen=True)
class ResizeResult:
    width: int
    height: int
    scale: float
    unchanged: bool
    blocked_by_upscale: bool


def _parse_positive_int(text: str) -> int | None:
    raw = text.strip()
    if not raw.isdecimal():
        return None
    value = int(raw)
    return value if value > 0 else None


def _parse_percent(text: str) -> float | None:
    raw = text.strip().rstrip("%").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def compute_target(width: int, height: int, spec: ResizeSpec) -> ResizeResult:
    """按一个方向等比计算目标尺寸；默认不放大。"""
    if width <= 0 or height <= 0:
        return ResizeResult(width, height, 1.0, True, False)

    if spec.mode == "percent":
        percent = _parse_percent(spec.value)
        scale = percent / 100.0 if percent is not None else 1.0
    elif spec.mode == "height":
        target_height = _parse_positive_int(spec.value)
        scale = target_height / height if target_height else 1.0
    elif spec.mode == "width":
        target_width = _parse_positive_int(spec.value)
        scale = target_width / width if target_width else 1.0
    else:
        scale = 1.0

    blocked = False
    if scale > 1.0 and not spec.allow_upscale:
        scale = 1.0
        blocked = True

    out_width = max(1, round(width * scale))
    out_height = max(1, round(height * scale))
    return ResizeResult(
        width=out_width,
        height=out_height,
        scale=scale,
        unchanged=(out_width == width and out_height == height),
        blocked_by_upscale=blocked,
    )


def validate_resize_spec(spec: ResizeSpec) -> str | None:
    if spec.mode not in ("width", "height", "percent"):
        return f"未知的缩放模式：{spec.mode}"

    if spec.mode == "percent":
        percent = _parse_percent(spec.value)
        if percent is None:
            return "百分比必须是大于 0 的数字，例如 50"
        if percent > 1000:
            return "百分比不能超过 1000"
        return None

    label = "宽度" if spec.mode == "width" else "高度"
    value = _parse_positive_int(spec.value)
    if value is None:
        return f"{label}必须是大于 0 的整数，例如 1920"
    if value > 200_000:
        return f"{label}数值过大"
    return None


def plan_resize(
    photos: Sequence[Photo],
    spec: ResizeSpec,
    in_place: bool = True,
    out_dir: str | os.PathLike[str] | None = None,
    overwrite: bool = False,
) -> list[PlanItem]:
    """计算缩放计划；尺寸不变的文件标记为“无需处理”，不会重编码。"""
    base_dir = Path(out_dir) if out_dir is not None else None
    items: list[PlanItem] = []

    for photo in photos:
        result = compute_target(photo.width, photo.height, spec)
        target = (
            photo.path
            if in_place
            else _target_dir(photo, False, base_dir) / photo.path.name
        )
        item = PlanItem(
            photo=photo,
            target=target,
            new_name=target.name,
            target_size=(result.width, result.height),
            changed=not result.unchanged,
        )

        if photo.width <= 0 or photo.height <= 0:
            item.status = STATUS_UNREADABLE
            item.message = "图片无法读取或已损坏"
        elif result.unchanged:
            item.status = STATUS_SKIP
            if result.blocked_by_upscale:
                item.reason = REASON_UPSCALE_BLOCKED
                item.message = "目标比原图大，已按“禁止放大”保持原尺寸"
            else:
                item.message = "尺寸不变，不会重新编码"
        items.append(item)

    _mark_duplicate_targets(items)

    source_keys = {path_key(item.photo.path) for item in items}
    for item in items:
        if item.status != STATUS_OK or in_place:
            continue
        target_key = path_key(item.target)
        if target_key in source_keys:
            item.status = STATUS_CONFLICT
            item.message = "输出路径与批次内某个源文件相同"
        elif item.target.is_dir():
            item.status = STATUS_CONFLICT
            item.message = "目标位置是同名文件夹，无法写入文件"
        elif item.target.exists() and not overwrite:
            item.status = STATUS_EXISTS
            item.message = "输出位置已有同名文件（可勾选“覆盖同名文件”）"

    return items


# ---------------------------------------------------------------- 转格式

@dataclass(frozen=True)
class FormatSpec:
    format: str = "jpeg"          # png / jpeg / webp
    quality: int = QUALITY_DEFAULT
    change_ext: bool = True


def validate_format_spec(spec: FormatSpec) -> str | None:
    if spec.format not in FORMAT_EXTENSIONS:
        return f"未知的输出格式：{spec.format}"
    if not 1 <= int(spec.quality) <= 100:
        return "质量必须在 1–100 之间"
    return None


def _format_new_name(photo: Photo, spec: FormatSpec) -> str:
    suffix = (
        FORMAT_EXTENSIONS[spec.format]
        if spec.change_ext
        else photo.path.suffix
    )
    return photo.path.stem + suffix


def _format_target(photo: Photo, spec: FormatSpec, in_place: bool,
                   out_dir: Path | None) -> Path:
    new_name = _format_new_name(photo, spec)
    if not in_place:
        return _target_dir(photo, False, out_dir) / new_name
    if new_name.casefold() == photo.path.name.casefold():
        return photo.path
    return photo.path.with_name(new_name)


def plan_format(
    photos: Sequence[Photo],
    spec: FormatSpec,
    in_place: bool = True,
    out_dir: str | os.PathLike[str] | None = None,
    overwrite: bool = False,
) -> list[PlanItem]:
    """计算转格式计划。

    原位复写且需要改扩展名时，只允许写入自己的同名新文件；目标位置已有
    其它文件、或与批次内任何源文件重名时一律拦截，避免误覆盖。
    """
    base_dir = Path(out_dir) if out_dir is not None else None
    items: list[PlanItem] = []

    for photo in photos:
        target = _format_target(photo, spec, in_place, base_dir)
        new_name = _format_new_name(photo, spec)
        item = PlanItem(
            photo=photo,
            target=target,
            new_name=new_name,
            changed=True,
        )

        if photo.width <= 0 or photo.height <= 0:
            item.status = STATUS_UNREADABLE
            item.message = "图片无法读取或已损坏"
        else:
            problem = validate_filename(new_name)
            if problem:
                item.status = STATUS_INVALID
                item.message = problem
        items.append(item)

    _mark_duplicate_targets(items)

    source_keys = {path_key(item.photo.path) for item in items}
    for item in items:
        if item.status != STATUS_OK:
            continue
        target_key = path_key(item.target)
        own_key = path_key(item.photo.path)

        if item.target.is_dir():
            item.status = STATUS_CONFLICT
            item.message = "目标位置是同名文件夹，无法写入文件"
            continue

        if in_place:
            if target_key == own_key:
                continue
            if target_key in source_keys:
                item.status = STATUS_CONFLICT
                item.message = "目标文件名与批次内某个源文件相同，请先移走它"
            elif item.target.exists():
                item.status = STATUS_EXISTS
                item.message = "目标文件已存在，原位转格式不会覆盖它"
        else:
            if target_key in source_keys:
                item.status = STATUS_CONFLICT
                item.message = "输出路径与批次内某个源文件相同"
            elif item.target.exists() and not overwrite:
                item.status = STATUS_EXISTS
                item.message = "输出位置已有同名文件（可勾选“覆盖同名文件”）"

    return items


# ---------------------------------------------------------------- PDF

def default_pdf_path(photos: Sequence[Photo]) -> Path:
    """默认写到第一张图所在文件夹，文件名直接用文件夹名（如相册.pdf）。"""
    if not photos:
        raise ImageToolboxError("没有可用的图片，PDF 未生成")
    folder = photos[0].path.parent
    base = _sanitize_component(folder.name or photos[0].path.stem)
    return folder / f"{base}.pdf"


def plan_pdf(
    photos: Sequence[Photo],
    pdf_path: str | os.PathLike[str],
    uniform_width: bool = True,
    overwrite: bool = False,
) -> list[PlanItem]:
    """计算 PDF 计划：一图一页，页序即传入顺序。"""
    path = Path(pdf_path)
    source_keys = {path_key(photo.path) for photo in photos}
    readable = [photo for photo in photos
                if photo.width > 0 and photo.height > 0]
    max_width = max((photo.width for photo in readable), default=0)
    same_as_source = path_key(path) in source_keys
    is_dir = path.exists() and path.is_dir()
    exists = path.exists() and not is_dir

    items: list[PlanItem] = []
    for index, photo in enumerate(photos, 1):
        item = PlanItem(
            photo=photo,
            target=path,
            new_name=path.name,
            page_index=index,
            changed=True,
        )
        if photo.width <= 0 or photo.height <= 0:
            item.status = STATUS_UNREADABLE
            item.message = "图片无法读取或已损坏"
        elif same_as_source:
            item.status = STATUS_INVALID
            item.message = "PDF 路径与某张源图片相同，会覆盖原图"
        elif is_dir:
            item.status = STATUS_INVALID
            item.message = "PDF 路径是一个文件夹"
        elif exists and not overwrite:
            item.status = STATUS_EXISTS
            item.message = "PDF 文件已存在（可勾选“覆盖同名文件”）"
        else:
            if uniform_width and max_width and photo.width > 0:
                width = float(max_width)
                height = photo.height * max_width / photo.width
            else:
                width = float(photo.width)
                height = float(photo.height)
            item.page_size = (width, height)
        items.append(item)

    return items


# ---------------------------------------------------------------- 写入工具

def _temp_path_for(target: Path) -> Path:
    """在目标同目录生成一个不存在的临时文件名。

    与目标同目录才能保证 ``os.replace`` 是同一卷上的原子操作。
    """
    for _attempt in range(20):
        candidate = target.parent / f".imgtoolbox-{uuid.uuid4().hex[:12]}.tmp"
        if not candidate.exists():
            return candidate
    raise ImageToolboxError("无法创建临时文件，请检查目标目录权限")


def _safe_dpi(value: object) -> tuple[float, float] | None:
    try:
        x, y = value  # type: ignore[misc]
        x, y = float(x), float(y)
    except (TypeError, ValueError):
        return None
    return (x, y) if x > 0 and y > 0 else None


def _has_alpha(image: Image.Image) -> bool:
    return (
        image.mode in ("RGBA", "LA", "PA")
        or (image.mode == "P" and "transparency" in image.info)
    )


def _flatten_to_rgb(image: Image.Image) -> Image.Image:
    """把带透明通道的图片压到白底，便于保存为 JPEG。"""
    if _has_alpha(image):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, "white")
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    if image.mode != "RGB":
        return image.convert("RGB")
    return image


def _to_webp_mode(image: Image.Image) -> Image.Image:
    if _has_alpha(image):
        return image.convert("RGBA")
    if image.mode != "RGB":
        return image.convert("RGB")
    return image


def _exif_bytes(exif: Image.Exif | None) -> bytes | None:
    if exif is None:
        return None
    try:
        data = exif.tobytes()
    except (AttributeError, TypeError, ValueError):
        return None
    return data or None


def _save_image(
    image: Image.Image,
    path: Path,
    image_format: str,
    quality: int,
    exif_bytes: bytes | None,
    icc_profile: bytes | None,
    dpi: tuple[float, float] | None,
) -> None:
    quality = max(1, min(100, int(quality)))
    common: dict[str, object] = {}
    if exif_bytes:
        common["exif"] = exif_bytes
    if icc_profile:
        common["icc_profile"] = icc_profile

    if image_format == "jpeg":
        if dpi:
            common["dpi"] = dpi
        _flatten_to_rgb(image).save(
            path, "JPEG", quality=quality, optimize=True, **common)
    elif image_format == "png":
        if dpi:
            common["dpi"] = dpi
        png_image = image
        if png_image.mode in ("CMYK", "YCbCr", "LAB", "HSV"):
            png_image = png_image.convert("RGB")
        png_image.save(path, "PNG", **common)
    elif image_format == "webp":
        # WebP 不支持 JPEG 式的 dpi 参数；exif / icc 可以保留
        _to_webp_mode(image).save(
            path, "WEBP", quality=quality, method=4, **common)
    else:
        raise ImageToolboxError(f"未知的输出格式：{image_format}")


def process_photo(
    photo: Photo,
    out_path: str | os.PathLike[str],
    resize_spec: ResizeSpec | None = None,
    format_spec: FormatSpec | None = None,
    in_place: bool = False,
    overwrite: bool = False,
    journal: "Journal | None" = None,
    backup: bool = True,
) -> Path:
    """处理单张图片并写入 ``out_path``，返回实际写入的路径。

    - 仅缩放且尺寸不变：直接返回源路径，不重编码；
    - 需要写入时：先写同目录临时文件，再原子替换，避免中途崩溃留下半张图；
    - 原位复写且改了扩展名：新文件写好后删除旧文件；
    - 给了 journal 且原位改写会毁掉源文件时，先备份原字节再写，
      写成功后记一条日志，事后可以撤销。
    """
    out_path = Path(out_path)
    source = photo.path
    same_path = path_key(out_path) == path_key(source)

    if not same_path and not overwrite and out_path.exists():
        raise ImageToolboxError(f"输出文件已存在：{out_path}")
    if in_place and not same_path and out_path.exists():
        # 原位转格式改了后缀时，绝不覆盖目标位置已有的无关文件
        raise ImageToolboxError(
            f"目标文件已存在，原位转格式不会覆盖它：{out_path}")

    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ImageToolboxError(f"无法创建输出目录：{exc}") from exc

    temp = _temp_path_for(out_path)
    remove_source = in_place and not same_path
    backup_path: Path | None = None

    try:
        with Image.open(source) as raw:
            exif = _read_exif(raw)
            orientation = _orientation_from_exif(exif)
            display_width, display_height = oriented_size(
                *raw.size, orientation)

            target_size: tuple[int, int] | None = None
            if resize_spec is not None:
                result = compute_target(
                    display_width, display_height, resize_spec)
                if not result.unchanged:
                    target_size = (result.width, result.height)
                elif format_spec is None:
                    # 尺寸不变且不转格式：不加载像素，也不重编码
                    return source

            raw.load()
            if exif is not None and orientation != 1:
                exif[EXIF_ORIENTATION] = 1
            exif_bytes = _exif_bytes(exif)
            icc_profile = raw.info.get("icc_profile")
            dpi = _safe_dpi(raw.info.get("dpi"))

            image = raw
            if orientation != 1:
                transposed = ImageOps.exif_transpose(raw)
                if transposed is not None:
                    image = transposed
            if target_size is not None:
                image = image.resize(
                    target_size, Image.Resampling.LANCZOS)

            # 只缩放时保持文件里真实的编码，不按后缀重新编码：
            # “改分辨率”只改尺寸，格式不该变。
            final_format = (
                format_spec.format
                if format_spec is not None
                else (format_of_image_format(raw.format) or photo.image_format)
            )
            quality = (
                format_spec.quality
                if format_spec is not None
                else QUALITY_DEFAULT
            )

            # 原位改写会毁掉源文件：先备份原字节，之后才可能撤销
            if journal is not None and backup and (same_path or remove_source):
                backup_path = journal.backup_source(source)

            _save_image(
                image, temp, final_format, quality,
                exif_bytes, icc_profile, dpi)
    except ImageToolboxError:
        _unlink_quietly(temp)
        raise
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        _unlink_quietly(temp)
        raise ImageToolboxError(f"处理 {source.name} 失败：{exc}") from exc

    try:
        try:
            os.chmod(temp, stat.S_IMODE(source.stat().st_mode))
        except OSError:
            pass
        os.replace(temp, out_path)
    except OSError as exc:
        _unlink_quietly(temp)
        raise ImageToolboxError(f"写入 {out_path.name} 失败：{exc}") from exc

    if remove_source:
        try:
            os.unlink(source)
        except OSError as exc:
            raise ImageToolboxError(
                f"新文件已写入，但无法删除旧文件 {source.name}：{exc}") from exc

    if journal is not None and backup_path is not None:
        entry = journal.add_rewrite(
            source=source,
            target=out_path,
            backup=backup_path,
            width=photo.width,
            height=photo.height,
            image_format=photo.image_format,
        )
        entry.written_at = datetime.now().timestamp()
        journal.capture_state(entry, out_path)
        journal.save()

    return out_path


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


# ---------------------------------------------------------------- 重命名执行

def execute_rename(
    items: Sequence[PlanItem],
    in_place: bool = True,
    overwrite: bool = False,
    progress: Callable[[int, int, PlanItem], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    journal: "Journal | None" = None,
) -> list[JobResult]:
    """执行重命名计划，返回与 ``items`` 对齐的结果。

    原位复写使用两阶段改名，可以安全处理 a→b、b→a 这类互换以及
    仅大小写变化；中途异常会尽量把尚未落地的临时名还原。
    """
    total = len(items)
    results: list[JobResult] = [
        JobResult(item=item, ok=False, error=item.message)
        for item in items
    ]
    done = 0

    def report(item: PlanItem) -> None:
        nonlocal done
        done += 1
        if progress is not None:
            progress(done, total, item)

    changes: list[tuple[int, PlanItem]] = []
    for index, item in enumerate(items):
        if item.status == STATUS_SKIP:
            results[index] = JobResult(
                item=item, ok=True, path=item.photo.path, skipped=True)
            report(item)
        elif item.status == STATUS_OK:
            changes.append((index, item))

    if not changes:
        return results

    if should_stop is not None and should_stop():
        raise JobCancelled()

    if in_place:
        moving_keys = {path_key(item.photo.path) for _i, item in changes}
        for _index, item in changes:
            if not item.photo.path.exists():
                raise ImageToolboxError(f"源文件已不存在：{item.photo.path}")
            target_key = path_key(item.target)
            own_key = path_key(item.photo.path)
            if target_key == own_key:
                continue
            if item.target.exists() and target_key not in moving_keys:
                raise ImageToolboxError(
                    f"目标文件已存在，已停止：{item.target}")

        moved: list[tuple[int, PlanItem, Path]] = []
        try:
            # 阶段一：全部先改成同目录临时名，腾空所有目标
            for index, item in changes:
                if should_stop is not None and should_stop():
                    raise JobCancelled()
                temp = _temp_path_for(item.photo.path)
                os.replace(item.photo.path, temp)
                moved.append((index, item, temp))
                report(item)

            # 阶段二：临时名 → 最终名。单张失败不拖累其它文件，
            # 否则「部分成功」时文件池无法与磁盘保持一致。
            for index, item, temp in moved:
                try:
                    os.replace(temp, item.target)
                except OSError as exc:
                    results[index] = JobResult(
                        item=item, ok=False,
                        error=f"重命名失败：{exc}")
                    try:
                        if temp.exists() and not item.photo.path.exists():
                            os.replace(temp, item.photo.path)
                    except OSError:
                        pass
                else:
                    results[index] = JobResult(
                        item=item, ok=True, path=item.target)
                    if journal is not None and in_place:
                        journal.add_rename(
                            item.photo.path,
                            item.target,
                            width=item.photo.width,
                            height=item.photo.height,
                            image_format=item.photo.image_format,
                        )
        except JobCancelled:
            _restore_moved(moved)
            raise
        except (OSError, ImageToolboxError) as exc:
            _restore_moved(moved)
            raise ImageToolboxError(f"重命名失败：{exc}") from exc

        return results

    # 另存副本：源文件不动，逐张复制
    for index, item in changes:
        if should_stop is not None and should_stop():
            raise JobCancelled()
        target = item.target
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() and not overwrite:
                raise ImageToolboxError(f"目标文件已存在：{target}")
            temp = _temp_path_for(target)
            try:
                shutil.copy2(item.photo.path, temp)
                os.replace(temp, target)
            except Exception:
                _unlink_quietly(temp)
                raise
        except (OSError, ImageToolboxError, shutil.Error) as exc:
            results[index] = JobResult(
                item=item, ok=False, error=str(exc))
        else:
            results[index] = JobResult(item=item, ok=True, path=target)
        report(item)

    return results


def _restore_moved(moved: Sequence[tuple[int, PlanItem, Path]]) -> None:
    """把仍在临时名上的文件尽量还原回源路径。"""
    for _index, item, temp in moved:
        try:
            if temp.exists() and not item.photo.path.exists():
                os.replace(temp, item.photo.path)
        except OSError:
            pass


# ---------------------------------------------------------------- PDF 写出

def _ocr_boxes(engine, path: Path) -> list:
    """跑一次 OCR；失败就当这一页没有文字，不影响整份 PDF。"""
    try:
        with Image.open(path) as source:
            image = ImageOps.exif_transpose(source)
            image.load()
    except (OSError, ValueError):
        return []
    try:
        return list(engine.recognize(image))
    except Exception:                # noqa: BLE001
        return []


def _jpeg_image_for_pdf(
    path: Path, quality: int) -> tuple[ImageReader, BytesIO, int, int]:
    """把图片转成内存里的 JPEG，供 PDF 直接以 DCTDecode 嵌入。

    统一应用 EXIF 方向；透明区域垫白底（PDF/JPEG 没有透明通道）。
    返回的 BytesIO 必须在 PDF 保存完成后再关闭。
    """
    with Image.open(path) as image:
        prepared = ImageOps.exif_transpose(image)
        if prepared.mode in ("RGBA", "LA") or (
                prepared.mode == "P" and "transparency" in prepared.info):
            prepared = prepared.convert("RGBA")
            background = Image.new("RGB", prepared.size, (255, 255, 255))
            background.paste(prepared, mask=prepared.split()[-1])
            prepared = background
        elif prepared.mode != "RGB":
            prepared = prepared.convert("RGB")

        width, height = prepared.size
        buffer = BytesIO()
        prepared.save(
            buffer, format="JPEG",
            quality=max(1, min(100, int(quality))),
            optimize=True)
        buffer.seek(0)

    return ImageReader(buffer), buffer, width, height


def build_pdf(
    image_paths: Sequence[str | os.PathLike[str]],
    pdf_path: str | os.PathLike[str],
    uniform_width: bool = True,
    progress: Callable[[int, int], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    jpeg_quality: int | None = None,
    ocr_engine=None,
    ocr_font: str | None = None,
    stats: dict | None = None,
) -> int:
    """按顺序把图片合成 PDF，返回页数。

    - ``uniform_width`` 为 True 时所有页使用最宽一张的宽度，较窄的图片
      等比放大，页高随图片比例变化；
    - 为 False 时每页各自使用原图像素尺寸；
    - ``jpeg_quality`` 不为 None 时，PNG / WebP 会先统一转成 JPEG 再嵌入
      （体积通常比无损重编码小，但画质有损）；JPEG 本身原样嵌入；
    - 1 像素 = 1 PDF 点（72 dpi），不套 A4；
    - 应用 EXIF 方向；透明 PNG 使用白底；
    - 先写临时文件，成功后再原子替换，失败不会留下半份 PDF。
    - 给了 ocr_engine 与 ocr_font 时，把 OCR 认出的文字以不可见文本叠加
      到页面上，PDF 因此可以搜索、复制文字；stats 里会带上统计。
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

    entries: list[tuple[Path, int, int, int, str]] = []
    for path in paths:
        try:
            with Image.open(path) as image:
                width, height = image.size
                orientation = _orientation_from_exif(_read_exif(image))
                # 按真实编码判断是不是 JPEG：后缀可能和内容对不上
                file_format = (
                    format_of_image_format(image.format)
                    or format_of_suffix(path.suffix)
                )
        except (OSError, ValueError, Image.DecompressionBombError):
            continue
        if width > 0 and height > 0:
            entries.append((path, width, height, orientation, file_format))

    if not entries:
        raise ImageToolboxError("没有可用的图片，PDF 未生成")

    max_width_px = max(
        oriented_size(width, height, orientation)[0]
        for _path, width, height, orientation, _fmt in entries
    )

    temp = _temp_path_for(pdf_path)
    try:
        first_width, first_height = oriented_size(
            entries[0][1], entries[0][2], entries[0][3])
        if uniform_width:
            page_width = float(max_width_px)
            first_page_height = page_width * first_height / first_width
        else:
            page_width = float(first_width)
            first_page_height = float(first_height)

        document = pdf_canvas.Canvas(
            str(temp), pagesize=(page_width, first_page_height))
        pages = 0
        ocr_pages = 0
        ocr_blocks = 0
        buffers: list[BytesIO] = []
        try:
            for path, width, height, orientation, file_format in entries:
                if should_stop is not None and should_stop():
                    raise JobCancelled()
                display_width, display_height = oriented_size(
                    width, height, orientation)
                if uniform_width:
                    page_width = float(max_width_px)
                    scale = page_width / display_width
                else:
                    page_width = float(display_width)
                    scale = 1.0
                page_height = display_height * scale

                reader = None
                convert_to_jpeg = (
                    jpeg_quality is not None
                    and file_format != "jpeg")
                if ocr_engine is not None and orientation != 1:
                    # OCR 要正立的页面：改走「解码后重绘」的路径，
                    # 这样页面上的图和文字层在同一个坐标系里
                    convert_to_jpeg = True
                if convert_to_jpeg:
                    reader, buffer, _img_w, _img_h = _jpeg_image_for_pdf(
                        path,
                        jpeg_quality if jpeg_quality is not None else 92)
                    buffers.append(buffer)
                    draw_width = display_width * scale
                    draw_height = display_height * scale
                else:
                    draw_width, draw_height = width * scale, height * scale

                document.setPageSize((page_width, page_height))
                document.saveState()
                document.translate(page_width / 2.0, page_height / 2.0)
                if reader is not None:
                    # 已经在 JPEG 里应用过 EXIF 方向，不能再转一次
                    document.drawImage(
                        reader,
                        -draw_width / 2.0,
                        -draw_height / 2.0,
                        draw_width,
                        draw_height,
                        mask=None)
                else:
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
                if ocr_engine is not None and ocr_font:
                    boxes = _ocr_boxes(ocr_engine, path)
                    if boxes:
                        # 文字块与页面里那张图共用一套坐标
                        image_height = (
                            display_height if reader is not None else height)
                        drawn = draw_text_layer(
                            document,
                            -draw_width / 2.0,
                            -draw_height / 2.0,
                            image_height,
                            boxes,
                            scale,
                            ocr_font,
                        )
                        if drawn:
                            ocr_pages += 1
                            ocr_blocks += drawn
                document.restoreState()
                document.showPage()
                pages += 1
                if progress is not None:
                    progress(pages, len(entries))

            if pages == 0:
                raise ImageToolboxError("没有可用的图片，PDF 未生成")
            document.save()
        except Exception:
            try:
                temp.unlink()
            except OSError:
                pass
            raise
        finally:
            for buffer in buffers:
                buffer.close()

        os.replace(temp, pdf_path)
    except OSError as exc:
        _unlink_quietly(temp)
        raise ImageToolboxError(f"写入 PDF 失败：{exc}") from exc

    if stats is not None:
        stats["ocr_pages"] = ocr_pages
        stats["ocr_blocks"] = ocr_blocks
    return pages
