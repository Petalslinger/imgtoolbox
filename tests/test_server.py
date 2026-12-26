"""本地服务的端到端测试：网页前端 → Python 内核 → 结果下载。

覆盖四个分区的主路径，以及上传校验、静态页托管等基础行为。
"""
from __future__ import annotations

import io
import json
import shutil
import sys
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

from imgtoolbox_server import create_server  # noqa: E402


def jpeg_bytes(size=(200, 100), color="red") -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, "JPEG")
    return buffer.getvalue()


def png_bytes(size=(200, 100)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, "blue").save(buffer, "PNG")
    return buffer.getvalue()


class ServerTestCase(unittest.TestCase):
    """在后台线程里跑一个真实的服务实例。"""

    def setUp(self) -> None:
        self.server = create_server("127.0.0.1", 0)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.server.store.cleanup()
        self.thread.join(timeout=5)

    # 请求工具

    def _request(
        self, path: str, data: bytes | None = None, method: str = "GET"
    ) -> tuple[int, bytes, dict[str, str]]:
        request = urllib.request.Request(
            self.base + path, data=data, method=method)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return (
                    response.status,
                    response.read(),
                    dict(response.headers),
                )
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), dict(exc.headers)

    def _json(self, path: str, payload=None, method: str = "GET"):
        data = (
            json.dumps(payload).encode("utf-8")
            if payload is not None else None
        )
        status, body, _headers = self._request(path, data, method)
        return status, json.loads(body.decode("utf-8") or "{}")

    def _upload(self, name: str, data: bytes, rel: str = "") -> str:
        status, raw, _headers = self._request(
            f"/api/upload?name={urllib.parse.quote(name)}"
            f"&rel={urllib.parse.quote(rel)}",
            data,
            "POST",
        )
        self.assertEqual(status, 200, raw)
        return json.loads(raw.decode("utf-8"))["id"]

    def _run(
        self,
        section: str,
        files,
        params=None,
        options=None,
        output_root: str = "",
    ) -> str:
        status, body = self._json(
            "/api/run",
            {
                "section": section,
                "params": params or {},
                "files": files,
                "options": options or {},
                "outputRoot": output_root,
            },
            "POST",
        )
        self.assertEqual(status, 200, body)
        return body["job"]

    def _wait(self, job_id: str, timeout: float = 60.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status, body = self._json(f"/api/job/{job_id}")
            self.assertEqual(status, 200, body)
            if body.get("status") != "running":
                return body
            time.sleep(0.05)
        self.fail("任务超时未结束")

    def _download(self, job_id: str) -> bytes:
        status, body, _headers = self._request(f"/api/job/{job_id}/download")
        self.assertEqual(status, 200)
        return body

    # 用例

    def test_health(self) -> None:
        status, body = self._json("/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertIn("pdf", body["caps"])

    def test_index_page_is_served(self) -> None:
        status, body, headers = self._request("/")
        self.assertEqual(status, 200)
        self.assertIn("charset=utf-8", headers["Content-Type"])
        self.assertIn(b"script", body.lower())

    def test_plan_endpoint_uses_the_core(self) -> None:
        # 预览与执行都以内核的计划为准
        status, body = self._json(
            "/api/plan",
            {
                "section": "shell",
                "params": {"prefixOn": True, "prefix": "new_"},
                "files": [
                    {"name": "a.jpg", "rel": "相册/a.jpg",
                     "width": 100, "height": 80},
                ],
            },
            "POST",
        )
        self.assertEqual(status, 200, body)
        plan = body["plan"]
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0]["target"], "new_a.jpg")
        self.assertEqual(plan[0]["status"], "ok")

    def test_plan_endpoint_reports_conflicts(self) -> None:
        status, body = self._json(
            "/api/plan",
            {
                "section": "shell",
                "params": {"folderNameOn": True},
                "files": [
                    {"name": "a.jpg", "rel": "相册/a.jpg",
                     "width": 10, "height": 10},
                    {"name": "b.jpg", "rel": "相册/b.jpg",
                     "width": 10, "height": 10},
                ],
            },
            "POST",
        )
        self.assertEqual(status, 200, body)
        statuses = {item["status"] for item in body["plan"]}
        self.assertIn("conflict", statuses)

    def test_plan_resize_returns_target_sizes_and_blocks_upscale(self) -> None:
        status, body = self._json(
            "/api/plan",
            {
                "section": "resize",
                "params": {"mode": "width", "width": 200,
                           "allowUpscale": False},
                "files": [
                    {"name": "big.jpg", "width": 400, "height": 200},
                    {"name": "small.jpg", "width": 100, "height": 100},
                ],
            },
            "POST",
        )
        self.assertEqual(status, 200, body)
        plan = body["plan"]
        self.assertEqual(plan[0]["targetSize"], [200, 100])
        self.assertEqual(plan[0]["status"], "ok")
        self.assertTrue(plan[0]["changed"])
        self.assertEqual(plan[1]["targetSize"], [100, 100])
        self.assertEqual(plan[1]["status"], "skip")
        self.assertEqual(plan[1]["reason"], "upscale_blocked")
        self.assertFalse(plan[1]["changed"])

    def test_plan_resize_allows_upscale_when_asked(self) -> None:
        status, body = self._json(
            "/api/plan",
            {
                "section": "resize",
                "params": {"mode": "width", "width": 200,
                           "allowUpscale": True},
                "files": [{"name": "small.jpg", "width": 100, "height": 100}],
            },
            "POST",
        )
        self.assertEqual(status, 200, body)
        item = body["plan"][0]
        self.assertEqual(item["targetSize"], [200, 200])
        self.assertEqual(item["status"], "ok")

    def test_plan_format_returns_target_names_and_source_format(self) -> None:
        files = [
            {"name": "a.png", "width": 100, "height": 80},
            {"name": "b.jpg", "width": 100, "height": 80},
        ]
        status, body = self._json(
            "/api/plan",
            {
                "section": "format",
                "params": {"format": "jpeg", "quality": 0.9,
                           "changeExt": True},
                "files": files,
            },
            "POST",
        )
        self.assertEqual(status, 200, body)
        plan = body["plan"]
        self.assertEqual([item["target"] for item in plan], ["a.jpg", "b.jpg"])
        self.assertEqual([item["format"] for item in plan], ["png", "jpeg"])

        status, body = self._json(
            "/api/plan",
            {
                "section": "format",
                "params": {"format": "jpeg", "quality": 0.9,
                           "changeExt": False},
                "files": files,
            },
            "POST",
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(
            [item["target"] for item in body["plan"]],
            ["a.png", "b.jpg"])

    def test_plan_pdf_returns_page_sizes(self) -> None:
        files = [
            {"name": "big.jpg", "width": 400, "height": 200},
            {"name": "small.jpg", "width": 200, "height": 100},
        ]
        status, body = self._json(
            "/api/plan",
            {"section": "pdf", "params": {"uniformWidth": True},
             "files": files},
            "POST",
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(
            [item["pageSize"] for item in body["plan"]],
            [[400, 200], [400, 200]])

        status, body = self._json(
            "/api/plan",
            {"section": "pdf", "params": {"uniformWidth": False},
             "files": files},
            "POST",
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(
            [item["pageSize"] for item in body["plan"]],
            [[400, 200], [200, 100]])

    def test_plan_rejects_unknown_section(self) -> None:
        status, body = self._json(
            "/api/plan",
            {"section": "nope", "params": {},
             "files": [{"name": "a.jpg"}]},
            "POST",
        )
        self.assertEqual(status, 400)
        self.assertIn("error", body)

    def test_output_root_writes_files_to_disk(self) -> None:
        # 桌面模式：结果直接写回磁盘，并保留导入时的相对目录
        out = self.server.store.root / "out"
        upload_id = self._upload("a.jpg", jpeg_bytes(), rel="相册/a.jpg")
        job = self._run(
            "shell",
            [{"id": upload_id, "name": "a.jpg", "rel": "相册/a.jpg"}],
            {"prefixOn": True, "prefix": "new_"},
            output_root=str(out),
        )
        result = self._wait(job)
        self.assertEqual(result["status"], "done", result.get("errors"))
        self.assertEqual(result["result"]["kind"], "files")
        written = out / "相册" / "new_a.jpg"
        self.assertTrue(written.exists(), "结果应写回输出文件夹")
        self.assertEqual(
            result["result"]["paths"], [str(written)])

    def test_pick_folder_endpoint(self) -> None:
        picked = self.server.store.root / "picked"
        self.server.on_pick_folder = lambda: str(picked)
        status, raw, _headers = self._request(
            "/api/pick-folder", b"", "POST")
        self.assertEqual(status, 200, raw)
        body = json.loads(raw.decode("utf-8"))
        self.assertEqual(body["folder"], str(picked))
        self.assertEqual(self.server.output_root, str(picked))

    def test_health_reports_pick_support(self) -> None:
        status, body = self._json("/api/health")
        self.assertEqual(status, 200)
        self.assertIn("canPickFolder", body)

    def test_missing_file_returns_404_without_crashing(self) -> None:
        # 回归：send_error 的中文原因短语会抛 UnicodeEncodeError，
        # 整个连接被打断，浏览器只看到"连接被重置"。
        status, raw, _headers = self._request("/nope.png")
        self.assertEqual(status, 404)
        self.assertIn(b"404", raw[:400])

    def test_favicon_returns_no_content(self) -> None:
        status, _raw, _headers = self._request("/favicon.ico")
        self.assertEqual(status, 204)

    def test_upload_rejects_empty_body(self) -> None:
        status, raw, _headers = self._request(
            "/api/upload?name=a.jpg", b"", "POST")
        self.assertEqual(status, 400)
        self.assertIn("error", json.loads(raw.decode("utf-8")))

    def test_rename_through_backend(self) -> None:
        upload_id = self._upload("a.jpg", jpeg_bytes())
        job = self._run(
            "shell",
            [{"id": upload_id, "name": "a.jpg", "rel": ""}],
            {"prefixOn": True, "prefix": "pre_"},
        )
        result = self._wait(job)
        self.assertEqual(result["status"], "done", result.get("errors"))

        with zipfile.ZipFile(io.BytesIO(self._download(job))) as archive:
            names = archive.namelist()
            self.assertEqual(names, ["pre_a.jpg"])
            data = archive.read(names[0])
        self.assertTrue(data.startswith(b"\xff\xd8"), "应仍是 JPEG 字节")

    def test_resize_through_backend(self) -> None:
        upload_id = self._upload("a.jpg", jpeg_bytes((200, 100)))
        job = self._run(
            "resize",
            [{"id": upload_id, "name": "a.jpg", "rel": ""}],
            {"mode": "width", "width": 100},
        )
        result = self._wait(job)
        self.assertEqual(result["status"], "done", result.get("errors"))

        with zipfile.ZipFile(io.BytesIO(self._download(job))) as archive:
            data = archive.read(archive.namelist()[0])
        with Image.open(io.BytesIO(data)) as image:
            self.assertEqual(image.size, (100, 50))

    def test_format_through_backend(self) -> None:
        upload_id = self._upload("a.png", png_bytes())
        job = self._run(
            "format",
            [{"id": upload_id, "name": "a.png", "rel": ""}],
            {"format": "jpeg", "qualityPercent": 90, "changeExt": True},
        )
        result = self._wait(job)
        self.assertEqual(result["status"], "done", result.get("errors"))

        with zipfile.ZipFile(io.BytesIO(self._download(job))) as archive:
            names = archive.namelist()
            self.assertEqual(names, ["a.jpg"])
            data = archive.read(names[0])
        with Image.open(io.BytesIO(data)) as image:
            self.assertEqual(image.format, "JPEG")

    def test_pdf_through_backend(self) -> None:
        first = self._upload("a.jpg", jpeg_bytes((200, 100), "red"))
        second = self._upload("b.jpg", jpeg_bytes((200, 100), "blue"))
        job = self._run(
            "pdf",
            [
                {"id": first, "name": "a.jpg", "rel": ""},
                {"id": second, "name": "b.jpg", "rel": ""},
            ],
            {},
            {"name": "out.pdf", "uniformWidth": True,
             "jpegQualityPercent": 90},
        )
        result = self._wait(job)
        self.assertEqual(result["status"], "done", result.get("errors"))
        self.assertEqual(result["result"]["pages"], 2)

        data = self._download(job)
        self.assertTrue(data.startswith(b"%PDF"))

    def test_rename_keeps_relative_folder(self) -> None:
        upload_id = self._upload("a.jpg", jpeg_bytes(), rel="相册/a.jpg")
        job = self._run(
            "shell",
            [{"id": upload_id, "name": "a.jpg", "rel": "相册/a.jpg"}],
            {"prefixOn": True, "prefix": "x_"},
        )
        self._wait(job)
        with zipfile.ZipFile(io.BytesIO(self._download(job))) as archive:
            self.assertEqual(archive.namelist(), ["相册/x_a.jpg"])

    def test_unknown_section_is_rejected(self) -> None:
        upload_id = self._upload("a.jpg", jpeg_bytes())
        job = self._run(
            "nope", [{"id": upload_id, "name": "a.jpg", "rel": ""}])
        result = self._wait(job)
        self.assertEqual(result["status"], "error")


if __name__ == "__main__":
    unittest.main()
