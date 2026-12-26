"""从 PDF 里提取文本 —— 用来验证「OCR 文本层确实写进了 PDF」。

只做一件事：把页面内容流里的文本绘制指令读出来，再按字体的
ToUnicode CMap 把编码映射回字符。不做通用 PDF 解析，也不处理加密、
对象流、跨引用流这些复杂结构；reportlab 生成的 PDF 结构简单，够用。

用法：
    from pdf_text import extract_text
    print(extract_text("out.pdf"))
"""
from __future__ import annotations

import re
import zlib
from pathlib import Path

_OBJ_RE = re.compile(rb"(\d+)\s+0\s+obj(.*?)endobj", re.S)
_STREAM_RE = re.compile(rb"stream\r?\n(.*?)\r?\n?endstream", re.S)
_PAGE_RE = re.compile(rb"/Type\s*/Page(?![s])")
_REF_RE = re.compile(rb"(\d+)\s+0\s+R")


def _objects(data: bytes) -> dict[int, bytes]:
    return {
        int(match.group(1)): match.group(2)
        for match in _OBJ_RE.finditer(data)
    }


def _stream_of(body: bytes) -> bytes:
    """取出对象的流内容；FlateDecode 的会解压。"""
    match = _STREAM_RE.search(body)
    if match is None:
        return b""
    raw = match.group(1)
    if b"/FlateDecode" in body[:match.start()]:
        try:
            return zlib.decompress(raw)
        except zlib.error:
            return b""
    return raw


def _utf16_be(hex_text: str) -> str:
    """ToUnicode 里的目标值是 UTF-16BE。"""
    try:
        return bytes.fromhex(hex_text).decode("utf-16-be", "replace")
    except ValueError:
        return ""


def _parse_cmap(data: bytes) -> tuple[dict[int, str], int]:
    """解析 ToUnicode CMap，返回 (编码 → 字符, 编码字节数)。"""
    text = data.decode("latin-1", "replace")
    code_len = 1
    space = re.search(
        r"begincodespacerange(.*?)endcodespacerange", text, re.S)
    if space:
        first = re.search(r"<([0-9A-Fa-f]+)>", space.group(1))
        if first:
            code_len = max(1, len(first.group(1)) // 2)

    mapping: dict[int, str] = {}
    for block in re.findall(r"beginbfchar(.*?)endbfchar", text, re.S):
        for src, dst in re.findall(
                r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", block):
            mapping[int(src, 16)] = _utf16_be(dst)

    for block in re.findall(r"beginbfrange(.*?)endbfrange", text, re.S):
        for lo, hi, dst in re.findall(
                r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>",
                block):
            start, end, base = int(lo, 16), int(hi, 16), int(dst, 16)
            for offset in range(end - start + 1):
                mapping[start + offset] = chr(base + offset)
        for lo, _hi, items in re.findall(
                r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*\[(.*?)\]",
                block, re.S):
            start = int(lo, 16)
            for offset, dst in enumerate(
                    re.findall(r"<([0-9A-Fa-f]+)>", items)):
                mapping[start + offset] = _utf16_be(dst)
    return mapping, code_len


def _resolve_dict(
    objects: dict[int, bytes], body: bytes, key: bytes
) -> bytes:
    """取 body 里某个键对应的字典内容。

    可能是内联的 << ... >>，也可能是间接引用（N 0 R）。
    """
    inline = re.search(key + rb"\s*<<(.*?)>>", body, re.S)
    if inline is not None:
        return inline.group(1)
    ref = re.search(key + rb"\s+(\d+)\s+0\s+R", body)
    if ref is not None:
        target = objects.get(int(ref.group(1)), b"")
        inner = re.search(rb"<<(.*?)>>", target, re.S)
        if inner is not None:
            return inner.group(1)
    return b""


def _fonts_of_page(body: bytes, objects: dict[int, bytes]) -> dict[str, dict]:
    """页面里的字体名 → (ToUnicode 映射, 编码字节数)。"""
    fonts: dict[str, dict] = {}
    resources = _resolve_dict(objects, body, rb"/Resources") or body
    font_block = _resolve_dict(objects, resources, rb"/Font")
    if not font_block:
        return fonts

    for name, number in re.findall(
            rb"/([^\s/]+)\s+(\d+)\s+0\s+R", font_block):
        font_obj = objects.get(int(number), b"")
        mapping: dict[int, str] = {}
        code_len = 1
        to_unicode = re.search(
            rb"/ToUnicode\s+(\d+)\s+0\s+R", font_obj)
        if to_unicode is not None:
            cmap_obj = objects.get(int(to_unicode.group(1)), b"")
            mapping, code_len = _parse_cmap(_stream_of(cmap_obj))
        fonts[name.decode("latin-1")] = {
            "map": mapping, "code_len": code_len}
    return fonts


def _unescape(raw: bytes) -> bytes:
    """解析 PDF 字面字符串里的转义。"""
    out = bytearray()
    index = 0
    while index < len(raw):
        char = raw[index]
        if char != 0x5C:            # 反斜杠
            out.append(char)
            index += 1
            continue
        index += 1
        if index >= len(raw):
            break
        nxt = raw[index]
        simple = {
            0x6E: 0x0A,   # n
            0x72: 0x0D,   # r
            0x74: 0x09,   # t
            0x62: 0x08,   # b
            0x66: 0x0C,   # f
        }
        if nxt in simple:
            out.append(simple[nxt])
            index += 1
        elif 0x30 <= nxt <= 0x37:    # 八进制
            digits = ""
            while index < len(raw) and len(digits) < 3 and \
                    0x30 <= raw[index] <= 0x37:
                digits += chr(raw[index])
                index += 1
            out.append(int(digits, 8) & 0xFF)
        elif nxt in (0x0A, 0x0D):   # 续行
            index += 1
            if nxt == 0x0D and index < len(raw) and raw[index] == 0x0A:
                index += 1
        else:
            out.append(nxt)
            index += 1
    return bytes(out)


def _decode(raw: bytes, font: dict | None) -> str:
    if raw.startswith(b"("):
        data = _unescape(raw[1:-1])
    else:
        hex_text = re.sub(rb"\s", b"", raw[1:-1]).decode("ascii", "replace")
        try:
            data = bytes.fromhex(hex_text)
        except ValueError:
            return ""
    mapping = (font or {}).get("map") or {}
    if not mapping:
        return data.decode("latin-1", "replace")
    code_len = max(1, int((font or {}).get("code_len", 1)))
    out = []
    for index in range(0, len(data) - code_len + 1, code_len):
        code = int.from_bytes(data[index:index + code_len], "big")
        out.append(mapping.get(code, ""))
    return "".join(out)


_STR_RE = re.compile(rb"\((?:\\.|[^\\()])*\)|<[0-9A-Fa-f\s]*>", re.S)
_TF_RE = re.compile(rb"/([^\s/]+)\s+[\d.]+\s+Tf")
_OP_RE = re.compile(rb"(?:TJ|Tj|'|\")")


def _text_of_content(content: bytes, fonts: dict[str, dict]) -> str:
    """把内容流里的文字绘制指令还原成文本。"""
    pieces: list[str] = []
    current: dict | None = None
    position = 0
    length = len(content)
    while position < length:
        candidates = []
        for regex in (_TF_RE, _STR_RE, _OP_RE):
            match = regex.search(content, position)
            if match is not None:
                candidates.append((match.start(), regex, match))
        if not candidates:
            break
        _start, regex, match = min(candidates, key=lambda item: item[0])
        if regex is _TF_RE:
            current = fonts.get(match.group(1).decode("latin-1"))
            position = match.end()
            continue
        if regex is _STR_RE:
            # 文本串后面紧跟绘制指令才算数
            following = _OP_RE.search(content, match.end())
            if following is not None and following.start() - match.end() < 4:
                pieces.append(_decode(match.group(0), current))
                position = following.end()
                continue
            position = match.end()
            continue
        position = match.end()
    return "".join(pieces)


def extract_text(pdf_path: str | Path) -> str:
    """提取 PDF 里的文本（按页面顺序拼接）。"""
    data = Path(pdf_path).read_bytes()
    objects = _objects(data)
    pages = []
    for number, body in objects.items():
        if not _PAGE_RE.search(body):
            continue
        contents = b""
        ref = re.search(rb"/Contents\s+(\d+)\s+0\s+R", body)
        if ref is not None:
            contents = _stream_of(objects.get(int(ref.group(1)), b""))
        else:
            array = re.search(rb"/Contents\s*\[(.*?)\]", body, re.S)
            if array is not None:
                for number in _REF_RE.findall(array.group(1)):
                    contents += _stream_of(objects.get(int(number), b""))
        fonts = _fonts_of_page(body, objects)
        pages.append((number, _text_of_content(contents, fonts)))
    pages.sort(key=lambda item: item[0])
    return "\n".join(text for _number, text in pages)


def extract_pages(pdf_path: str | Path) -> list[str]:
    """按页返回文本。"""
    data = Path(pdf_path).read_bytes()
    objects = _objects(data)
    pages: list[tuple[int, str]] = []
    for number, body in objects.items():
        if not _PAGE_RE.search(body):
            continue
        contents = b""
        ref = re.search(rb"/Contents\s+(\d+)\s+0\s+R", body)
        if ref is not None:
            contents = _stream_of(objects.get(int(ref.group(1)), b""))
        else:
            array = re.search(rb"/Contents\s*\[(.*?)\]", body, re.S)
            if array is not None:
                for number in _REF_RE.findall(array.group(1)):
                    contents += _stream_of(objects.get(int(number), b""))
        fonts = _fonts_of_page(body, objects)
        pages.append((number, _text_of_content(contents, fonts)))
    pages.sort(key=lambda item: item[0])
    return [text for _number, text in pages]
