#!/usr/bin/env python3
"""本地图片处理服务 —— 让网页前端复用 Python 内核。

为什么需要它：网页版（web/）的界面与交互已经成熟，但受限于浏览器，
拿不到本地路径、无法原地写回磁盘、也做不了 EXIF/ICC 透传与 JPEG 直通。
本服务把这些能力开放出来：前端把选中的图片逐个上传到本地临时目录，
由 :mod:`imgtoolbox_core` 计算计划并执行，结果打包成 ZIP 或 PDF 返回。

前端拿到的返回结构与纯前端路径完全一致，因此界面逻辑不需要改动，
只在 `web/js/exporter.js` 里加一个分支即可切换。

只监听 127.0.0.1，不对外暴露；上传内容落在临时目录，任务结束即清理。

命令行：
    python imgtoolbox_server.py --port 8765 --no-browser
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import shutil
import tempfile
import threading
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from imgtoolbox_core import (
    FORMAT_EXTENSIONS,
    FormatSpec,
    ImageToolboxError,
    Photo,
    RenameRule,
    ResizeSpec,
    build_pdf,
    execute_rename,
    format_of_suffix,
    plan_format,
    plan_pdf,
    plan_rename,
    plan_resize,
    process_photo,
    read_photo,
)

APP_VERSION = "0.2.0"
CORE_VERSION = "0.2.0"

ROOT = Path(__file__).resolve().parent
WEB_ROOT = ROOT / "web"


# ---------------------------------------------------------------- 参数转换


def rename_rule_from(params: dict[str, Any]) -> RenameRule:
    """把前端的重命名参数转成内核的 RenameRule。

    前端目前只开放 ①②③；④（自定义名单 / 文件夹名 / 页码补零 / 连续编号）
    的字段也一并接受，这样前端补上 ④ 的界面后无需再改服务端。
    """
    custom_names = params.get("customNames") or []
    if isinstance(custom_names, str):
        custom_names = [
            line for line in custom_names.splitlines() if line.strip()
        ]
    return RenameRule(
        replace_on=bool(params.get("replaceOn")),
        find=str(params.get("find", "")),
        replace_with=str(params.get("replaceWith", "")),
        use_regex=bool(params.get("useRegex")),
        case_sensitive=bool(params.get("caseSensitive")),
        prefix_on=bool(params.get("prefixOn")),
        prefix=str(params.get("prefix", "")),
        number_on=bool(params.get("numberOn")),
        start_at=int(params.get("startAt") or 1),
        step_by=int(params.get("stepBy") or 1),
        pad_to=int(params.get("padTo") or 3),
        number_order=(
            "desc" if params.get("numberOrder") == "desc" else "asc"),
        number_pos=(
            "prefix" if params.get("numberPos") == "prefix" else "suffix"),
        number_sep=str(params.get("numberSep", "_")),
        custom_on=bool(params.get("customOn")) and bool(custom_names),
        custom_names=tuple(str(name) for name in custom_names),
        page_pad_on=bool(params.get("pagePadOn")),
        folder_name_on=bool(params.get("folderNameOn")),
    )


def resize_spec_from(params: dict[str, Any]) -> ResizeSpec:
    mode = str(params.get("mode", "width"))
    if mode == "percent":
        value = str(params.get("percent") or 100)
    elif mode == "height":
        value = str(params.get("height") or 1920)
    else:
        mode = "width"
        value = str(params.get("width") or 1920)
    return ResizeSpec(
        mode=mode,
        value=value,
        allow_upscale=bool(params.get("allowUpscale")),
    )


def format_spec_from(params: dict[str, Any]) -> FormatSpec:
    quality = params.get("qualityPercent")
    if quality is None:
        quality = round(float(params.get("quality") or 0.92) * 100)
    return FormatSpec(
        format=str(params.get("format", "jpeg")),
        quality=max(1, min(100, int(quality))),
        change_ext=bool(params.get("changeExt", True)),
    )


# ---------------------------------------------------------------- 数据模型


@dataclass
class Uploaded:
    """一份上传的文件：id → 临时目录里的实际文件。"""

    id: str
    name: str
    rel: str
    path: Path


@dataclass
class Job:
    """一次执行任务。"""

    id: str
    section: str
    params: dict[str, Any] = field(default_factory=dict)
    options: dict[str, Any] = field(default_factory=dict)
    files: list[dict[str, Any]] = field(default_factory=list)
    output_root: str = ""      # 非空则结果直接写回这个文件夹

    status: str = "running"       # running / done / error / cancelled
    done: int = 0
    total: int = 0
    label: str = ""
    errors: list[str] = field(default_factory=list)

    result: dict[str, Any] = field(default_factory=dict)
    blob_path: Path | None = None
    blob_kind: str = ""
    workdir: Path | None = None

    cancel: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def progress(self, done: int, total: int, label: str = "") -> None:
        with self.lock:
            self.done = done
            self.total = total
            if label:
                self.label = label

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "status": self.status,
                "done": self.done,
                "total": self.total,
                "label": self.label,
                "errors": list(self.errors),
                "result": dict(self.result),
            }


# ---------------------------------------------------------------- 服务端状态


class Store:
    """上传与任务的内存索引。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.uploads: dict[str, Uploaded] = {}
        self.jobs: dict[str, Job] = {}
        self.lock = threading.Lock()

    # 上传

    def add_upload(self, name: str, rel: str, data: bytes) -> Uploaded:
        upload_id = uuid.uuid4().hex[:12]
        safe = "".join(
            char if char not in '<>:"/\\|?*' else "_" for char in name
        ).strip(" .") or "image"
        target = self.root / f"{upload_id}-{safe}"
        target.write_bytes(data)
        uploaded = Uploaded(
            id=upload_id, name=name, rel=rel or "", path=target)
        with self.lock:
            self.uploads[upload_id] = uploaded
        return uploaded

    # 任务

    def create_job(
        self,
        section: str,
        params: dict[str, Any],
        files: list[dict[str, Any]],
        options: dict[str, Any],
        output_root: str = "",
    ) -> Job:
        job = Job(
            id=uuid.uuid4().hex[:12],
            section=section,
            params=params or {},
            options=options or {},
            files=files or [],
            output_root=output_root or "",
        )
        with self.lock:
            self.jobs[job.id] = job
        return job

    def get_job(self, job_id: str) -> Job | None:
        with self.lock:
            return self.jobs.get(job_id)

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


# ---------------------------------------------------------------- 执行逻辑


def _zip_dir(folder: Path, target: Path) -> int:
    """把目录打包成 ZIP，返回条目数。"""
    count = 0
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(folder.rglob("*")):
            if not path.is_file():
                continue
            archive.write(path, path.relative_to(folder).as_posix())
            count += 1
    return count


def _zip_named(folder: Path, target: Path, names: dict[str, str]) -> int:
    """按 源文件名 → ZIP 内路径 的映射打包。"""
    count = 0
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for source, arcname in names.items():
            path = folder / source
            if not path.is_file():
                continue
            archive.write(path, arcname)
            count += 1
    return count


def _synthetic_photo(item: dict[str, Any], root: Path) -> Photo:
    """按前端给的信息合成一个 Photo。

    计划只需要名字、尺寸和所在文件夹，不必真的把文件传上来。
    路径落在一个**不存在的临时根目录**下，避免计划里的 exists()/is_dir()
    检查撞上服务端工作目录里的真实文件。
    """
    name = str(item.get("name", "") or "image.jpg")
    rel = str(item.get("rel", "") or "")
    parent = Path(rel).parent.name if rel else ""
    path = root / parent / name if parent else root / name
    return Photo(
        path=path,
        width=max(1, int(item.get("width") or 0)),
        height=max(1, int(item.get("height") or 0)),
        taken=None,
        modified=datetime.now(),
        file_format=format_of_suffix(path.suffix),
    )


def plan_for_section(
    section: str,
    params: dict[str, Any],
    files: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """用内核算出计划 —— 前端的预览与执行都以它为准。"""
    # 合成路径落在一个不存在的临时根目录下，不碰真实文件系统
    root = Path(tempfile.gettempdir()) / f"imgtoolbox-plan-{uuid.uuid4().hex}"
    photos = [_synthetic_photo(item, root) for item in files]
    if not photos:
        return []

    if section == "shell":
        items = plan_rename(photos, rename_rule_from(params), in_place=True)
    elif section == "resize":
        items = plan_resize(
            photos, resize_spec_from(params), in_place=True)
    elif section == "format":
        items = plan_format(
            photos, format_spec_from(params), in_place=True)
    elif section == "pdf":
        uniform = params.get("uniformWidth", True)
        items = plan_pdf(
            photos, root / "preview.pdf",
            uniform_width=bool(uniform), overwrite=True)
    else:
        raise ImageToolboxError(f"未知的分区：{section}")

    out: list[dict[str, Any]] = []
    for item in items:
        out.append({
            "name": item.photo.path.name,
            "target": item.target.name,
            "status": item.status,
            "reason": item.reason,
            "message": item.message,
            "changed": item.changed,
            "format": item.photo.image_format,
            "targetSize": list(item.target_size) if item.target_size else None,
            "pageSize": list(item.page_size) if item.page_size else None,
        })
    return out


class Runner:
    """把内核的计划与执行跑起来，并汇总成前端要的返回结构。"""

    def __init__(self, store: Store, job: Job) -> None:
        self.store = store
        self.job = job
        # 工作文件名 → (原始文件名, 相对目录)，用于还原 ZIP 内路径
        self._names: dict[str, tuple[str, str]] = {}

    # 入口

    def run(self) -> None:
        job = self.job
        workdir = self.store.root / f"job-{job.id}"
        workdir.mkdir(parents=True, exist_ok=True)
        job.workdir = workdir

        photos = self._collect(workdir)
        if not photos:
            job.status = "error"
            job.errors.append("没有可用的图片")
            return

        if job.section == "shell":
            self._run_rename(workdir, photos)
        elif job.section == "resize":
            self._run_resize(workdir, photos)
        elif job.section == "format":
            self._run_format(workdir, photos)
        elif job.section == "pdf":
            self._run_pdf(workdir, photos)
        else:
            job.status = "error"
            job.errors.append(f"未知的分区：{job.section}")

    # 各分区

    def _run_rename(self, workdir: Path, photos: list[Photo]) -> None:
        job = self.job
        rule = rename_rule_from(job.params)
        plan = plan_rename(photos, rule, in_place=True)
        blocked = [item for item in plan if item.problem]
        if blocked:
            job.status = "error"
            for item in blocked[:8]:
                job.errors.append(
                    f"{item.photo.path.name}：{item.status_label} {item.message}")
            if len(blocked) > 8:
                job.errors.append(f"另有 {len(blocked) - 8} 个文件存在问题")
            return

        def progress(done: int, total: int, item: Any) -> None:
            job.progress(done, total, item.photo.path.name)

        results = execute_rename(
            plan, in_place=True,
            progress=progress,
            should_stop=job.cancel.is_set,
        )
        if job.cancel.is_set():
            job.status = "cancelled"
            return

        arcnames: dict[str, str] = {}
        written: list[str] = []
        root = self._output_dir(workdir)
        for result in results:
            if not result.ok or result.path is None:
                continue
            source = Path(result.path)
            if root is not None:
                written.append(str(self._place(
                    result.item.photo.path.name, source, root)))
            else:
                arcnames[source.name] = self._arcname(
                    result.item.photo.path.name, source.name)
        if root is not None:
            job.result = {
                "kind": "files",
                "entries": len(written),
                "paths": written,
            }
            job.status = "done"
            return
        blob = workdir / "result.zip"
        entries = _zip_named(workdir, blob, arcnames)
        job.blob_path = blob
        job.blob_kind = "zip"
        job.result = {
            "kind": "zip",
            "entries": entries,
            "bytes": blob.stat().st_size,
        }
        job.status = "done"

    def _run_resize(self, workdir: Path, photos: list[Photo]) -> None:
        self._run_image(workdir, photos, resize=True)

    def _run_format(self, workdir: Path, photos: list[Photo]) -> None:
        self._run_image(workdir, photos, resize=False)

    def _run_image(
        self, workdir: Path, photos: list[Photo], resize: bool
    ) -> None:
        job = self.job
        outdir = workdir / "out"
        outdir.mkdir(parents=True, exist_ok=True)

        if resize:
            spec: Any = resize_spec_from(job.params)
            plan = plan_resize(photos, spec, in_place=False, out_dir=outdir)
        else:
            spec = format_spec_from(job.params)
            plan = plan_format(photos, spec, in_place=False, out_dir=outdir)

        blocked = [item for item in plan if item.problem]
        if blocked:
            job.status = "error"
            for item in blocked[:8]:
                job.errors.append(
                    f"{item.photo.path.name}：{item.status_label} {item.message}")
            return

        total = len(plan)
        done = 0
        produced: dict[str, str] = {}
        written: list[str] = []
        root = self._output_dir(workdir)
        for item in plan:
            if job.cancel.is_set():
                job.status = "cancelled"
                return
            done += 1
            job.progress(done, total, item.photo.path.name)
            try:
                if resize:
                    out = process_photo(
                        item.photo, item.target,
                        resize_spec=spec, in_place=False, overwrite=True)
                else:
                    out = process_photo(
                        item.photo, item.target,
                        format_spec=spec, in_place=False, overwrite=True)
            except Exception as exc:                      # noqa: BLE001
                job.errors.append(f"{item.photo.path.name}：{exc}")
                continue
            if root is not None:
                written.append(str(self._place(
                    item.photo.path.name, Path(out), root)))
            else:
                produced[Path(out).name] = self._arcname(
                    item.photo.path.name, Path(out).name)

        if root is not None:
            job.result = {
                "kind": "files",
                "entries": len(written),
                "paths": written,
            }
            job.status = "done"
            return
        blob = workdir / "result.zip"
        entries = _zip_named(outdir, blob, produced)
        job.blob_path = blob
        job.blob_kind = "zip"
        job.result = {
            "kind": "zip",
            "entries": entries,
            "bytes": blob.stat().st_size,
        }
        job.status = "done"

    def _run_pdf(self, workdir: Path, photos: list[Photo]) -> None:
        job = self.job
        options = job.options
        name = str(options.get("name") or "")
        uniform = bool(options.get("uniformWidth", True))
        quality = options.get("jpegQualityPercent")
        jpeg_quality = (
            None if quality is None
            else max(60, min(100, int(quality)))
        )
        root = self._output_dir(workdir)
        pdf_path = (root if root is not None else workdir) / (
            name or "imgtoolbox.pdf")
        if pdf_path.suffix.lower() != ".pdf":
            pdf_path = pdf_path.with_suffix(".pdf")

        plan = plan_pdf(photos, pdf_path, uniform_width=uniform, overwrite=True)
        blocked = [item for item in plan if item.problem]
        if blocked:
            job.status = "error"
            for item in blocked[:8]:
                job.errors.append(
                    f"{item.photo.path.name}：{item.status_label} {item.message}")
            return

        def progress(done: int, total: int) -> None:
            job.progress(done, total, f"正在写入 PDF {done}/{total}")

        pages = build_pdf(
            [item.photo.path for item in plan],
            pdf_path,
            uniform_width=uniform,
            progress=progress,
            should_stop=job.cancel.is_set,
            jpeg_quality=jpeg_quality,
        )
        if job.cancel.is_set():
            job.status = "cancelled"
            return
        if root is not None:
            job.result = {
                "kind": "files",
                "entries": 1,
                "pages": pages,
                "paths": [str(pdf_path)],
            }
            job.status = "done"
            return
        job.blob_path = pdf_path
        job.blob_kind = "pdf"
        job.result = {
            "kind": "pdf",
            "pages": pages,
            "bytes": pdf_path.stat().st_size,
        }
        job.status = "done"

    # 工具

    def _output_dir(self, workdir: Path) -> Path | None:
        """有输出根目录就直接写回磁盘，否则走临时目录 + ZIP。"""
        root = (self.job.output_root or "").strip()
        if not root:
            return None
        path = Path(root).expanduser()
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError:
            return None
        return path

    def _rel_dir(self, working_name: str) -> str:
        """源文件在导入目录里的相对路径（不含文件名）。"""
        entry = self._names.get(working_name)
        rel = entry[1] if entry else ""
        slash = rel.rfind("/")
        return rel[:slash] if slash >= 0 else ""

    def _place(self, working_name: str, produced: Path, root: Path) -> Path:
        """把产物挪到输出根目录里对应的相对位置。"""
        rel = self._rel_dir(working_name)
        target_dir = root / rel if rel else root
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / produced.name
        if produced != target:
            shutil.move(str(produced), str(target))
        return target

    def _collect(self, workdir: Path) -> list[Photo]:
        """把上传的文件搬到任务目录，并读出图片信息。

        工作副本必须保留**原始文件名**：重命名规则作用在用户看到的
        名字上，而不是服务端的临时名。
        """
        photos: list[Photo] = []
        used: set[str] = set()
        for index, ref in enumerate(self.job.files):
            upload = self.store.uploads.get(str(ref.get("id")))
            if upload is None:
                continue
            name = self._safe_name(upload.name, index, used)
            target = workdir / name
            try:
                shutil.copy2(upload.path, target)
            except OSError:
                continue
            try:
                photos.append(read_photo(target))
            except (OSError, ValueError):
                continue
            self._names[name] = (upload.name, upload.rel)
        return photos

    @staticmethod
    def _safe_name(name: str, index: int, used: set[str]) -> str:
        """去掉路径分隔符等危险字符，并保证同一批次内不重名。"""
        cleaned = "".join(
            char if char not in '<>:"/\\|?*' else "_" for char in name
        ).strip(" .") or f"image-{index}"
        stem, dot, suffix = cleaned.rpartition(".")
        if not dot:
            stem, suffix = cleaned, ""
        candidate = cleaned
        counter = 1
        while candidate.casefold() in used:
            counter += 1
            candidate = f"{stem}-{counter}.{suffix}" if suffix else f"{stem}-{counter}"
        used.add(candidate.casefold())
        return candidate

    def _arcname(self, working_name: str, out_name: str) -> str:
        """ZIP 内路径：保留前端导入时的相对目录。"""
        entry = self._names.get(working_name)
        rel = entry[1] if entry else ""
        if not rel:
            return out_name
        slash = rel.rfind("/")
        return rel[:slash + 1] + out_name if slash >= 0 else out_name


# ---------------------------------------------------------------- HTTP


class Handler(BaseHTTPRequestHandler):
    server_version = "ImgToolboxLocal/0.2"

    # 静默：默认的 log_message 会把每个请求打到 stderr
    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def send_error(
        self,
        code: int,
        message: str | None = None,
        explain: str | None = None,
    ) -> None:
        """HTTP 状态行只能放 latin-1 字符。

        BaseHTTPRequestHandler 默认会把 message 原样编码，中文会抛
        UnicodeEncodeError 并打断连接。这里先把编不进去的字符替换掉。
        """
        if message:
            message = message.encode(
                "latin-1", "replace").decode("latin-1")
        super().send_error(code, message, explain)

    # 工具

    @property
    def store(self) -> Store:
        return self.server.store            # type: ignore[attr-defined]

    def _send_bytes(
        self, data: bytes, ctype: str, extra: dict[str, str] | None = None
    ) -> None:
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, obj: Any, status: int = 200) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> bytes:
        length = int(self.headers.get("Content-Length", "0") or 0)
        return self.rfile.read(length) if length else b""

    # 路由

    def do_GET(self) -> None:                              # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path == "/api/health":
            self._send_json({
                "ok": True,
                "app": APP_VERSION,
                "core": CORE_VERSION,
                "caps": ["shell", "resize", "format", "pdf"],
                "outputRoot": self.server.output_root,
                "canPickFolder": bool(
                    getattr(self.server, "on_pick_folder", None)),
            })
            return

        if path.startswith("/api/job/"):
            parts = path.split("/")
            job_id = parts[3] if len(parts) > 3 else ""
            if len(parts) > 4 and parts[4] == "download":
                self._download(job_id)
                return
            job = self.store.get_job(job_id)
            if job is None:
                self._send_json({"error": "任务不存在"}, 404)
                return
            self._send_json(job.snapshot())
            return

        self._serve_static(path)

    def do_POST(self) -> None:                             # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path == "/api/upload":
            name = unquote(query.get("name", [""])[0]) or "image"
            rel = unquote(query.get("rel", [""])[0])
            data = self._body()
            if not data:
                self._send_json({"error": "没有收到文件内容"}, 400)
                return
            upload = self.store.add_upload(name, rel, data)
            self._send_json({
                "id": upload.id,
                "name": upload.name,
                "bytes": len(data),
            })
            return

        if path == "/api/plan":
            try:
                payload = json.loads(self._body() or b"{}")
            except json.JSONDecodeError as exc:
                self._send_json({"error": f"请求格式有误：{exc}"}, 400)
                return
            try:
                plan = plan_for_section(
                    str(payload.get("section", "")),
                    payload.get("params") or {},
                    payload.get("files") or [],
                )
            except ImageToolboxError as exc:
                self._send_json({"error": str(exc)}, 400)
                return
            self._send_json({"plan": plan})
            return

        if path == "/api/pick-folder":
            picker = getattr(self.server, "on_pick_folder", None)
            if picker is None:
                self._send_json(
                    {"error": "当前服务没有提供选择文件夹的功能"},
                    501)
                return
            try:
                folder = picker()
            except Exception as exc:                     # noqa: BLE001
                self._send_json({"error": str(exc)}, 500)
                return
            if folder:
                self.server.output_root = str(folder)
            self._send_json({"folder": str(folder or "")})
            return

        if path == "/api/run":
            try:
                payload = json.loads(self._body() or b"{}")
            except json.JSONDecodeError as exc:
                self._send_json({"error": f"请求格式有误：{exc}"}, 400)
                return
            job = self.store.create_job(
                section=str(payload.get("section", "")),
                params=payload.get("params") or {},
                files=payload.get("files") or [],
                options=payload.get("options") or {},
                output_root=str(payload.get("outputRoot") or ""),
            )
            threading.Thread(
                target=self._run_job, args=(job,), daemon=True).start()
            self._send_json({"job": job.id})
            return

        if path.startswith("/api/job/") and path.endswith("/cancel"):
            job_id = path.split("/")[3]
            job = self.store.get_job(job_id)
            if job is None:
                self._send_json({"error": "任务不存在"}, 404)
                return
            job.cancel.set()
            self._send_json({"ok": True})
            return

        self._send_json({"error": "未知接口"}, 404)

    # 具体处理

    def _run_job(self, job: Job) -> None:
        try:
            Runner(self.store, job).run()
        except Exception as exc:                          # noqa: BLE001
            job.status = "error"
            job.errors.append(str(exc))
        finally:
            if job.status == "running":
                job.status = "done"

    def _download(self, job_id: str) -> None:
        job = self.store.get_job(job_id)
        if job is None or job.blob_path is None or not job.blob_path.is_file():
            self._send_json({"error": "没有可下载的结果"}, 404)
            return
        data = job.blob_path.read_bytes()
        ctype = (
            "application/pdf" if job.blob_kind == "pdf"
            else "application/zip"
        )
        name = "imgtoolbox.pdf" if job.blob_kind == "pdf" else "imgtoolbox.zip"
        self._send_bytes(
            data, ctype,
            {"Content-Disposition": f'attachment; filename="{name}"'},
        )

    def _serve_static(self, path: str) -> None:
        root = WEB_ROOT.resolve()
        rel = unquote(path.lstrip("/")) or "index.html"
        target = (root / rel).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            self.send_error(403, "Forbidden")
            return
        if target.is_dir():
            target = target / "index.html"
        if not target.is_file():
            if rel.lower() == "favicon.ico":
                # 浏览器一定会要 favicon，别为它刷一条 404
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_error(404, "Not Found")
            return
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in (
            "application/javascript", "text/javascript"
        ):
            ctype += "; charset=utf-8"
        self._send_bytes(target.read_bytes(), ctype)


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        addr: tuple[str, int],
        store: Store,
        on_pick_folder=None,
        output_root: str = "",
    ) -> None:
        super().__init__(addr, Handler)
        self.store = store
        # 由启动器注入：在主线程弹「选择文件夹」对话框
        self.on_pick_folder = on_pick_folder
        self.output_root = output_root


def create_server(
    host: str = "127.0.0.1",
    port: int = 0,
    workdir: Path | None = None,
    on_pick_folder=None,
    output_root: str = "",
) -> LocalServer:
    root = workdir or Path(tempfile.mkdtemp(prefix="imgtoolbox-server-"))
    return LocalServer(
        (host, port), Store(root),
        on_pick_folder=on_pick_folder, output_root=output_root)


def main() -> None:
    parser = argparse.ArgumentParser(description="ImgToolbox 本地处理服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0, help="0 表示随机端口")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    server = create_server(args.host, args.port)
    host, port = server.server_address[:2]
    url = f"http://{host}:{port}/"
    print(f"ImgToolbox 本地服务已启动：{url}")
    print("按 Ctrl+C 退出。")
    if not args.no_browser:
        import webbrowser
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在退出…")
    finally:
        server.shutdown()
        server.server_close()
        server.store.cleanup()


if __name__ == "__main__":
    main()
