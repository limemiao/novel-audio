import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen
from unittest.mock import patch

from novel_audio.engines import Cancelled
from novel_audio.converter import Paused, chapter_lock, slug
from novel_audio.web import create_server, identifier


class WebTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.library = self.root / "books"
        self.library.mkdir()
        self.source = self.library / "sample.txt"
        self.source.write_text("第一章 清晨\n窗外的雨停了。\n第二章 远行\n我们出发吧。", encoding="utf-8")
        self.assets = self.root / "assets"
        with patch("novel_audio.web.system_voices", return_value=["test-voice"]):
            self.server = create_server(0, {"library": str(self.library), "assets": str(self.assets)})
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.app.shutdown()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temp.cleanup()

    def request(self, path, data=None, headers=None):
        headers = headers or {}
        if isinstance(data, dict):
            data = json.dumps(data).encode()
            headers = {"X-Novel-Audio":"local", "Content-Type":"application/json", **headers}
        request = Request(self.url + path, data=data, headers=headers)
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, dict(response.headers), response.read()
        except HTTPError as response:
            return response.code, dict(response.headers), response.read()

    def data(self):
        return {"book_id":identifier(self.source), "chapters":[0], "engine":"system", "voice":"test-voice", "rate":0}

    def await_status(self, job_id, statuses):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            job = next(j for j in self.server.app.job_data() if j["id"] == job_id)
            if job["status"] in statuses:
                return job
            time.sleep(.02)
        self.fail("Task did not reach expected status")

    def test_catalog_and_chapter_content(self):
        status, _, body = self.request("/api/library")
        self.assertEqual(status, 200)
        books = json.loads(body)["books"]
        self.assertEqual(len(books), 1)
        key = books[0]["id"]
        self.assertEqual(len(json.loads(self.request(f"/api/books/{key}")[2])["chapters"]), 2)
        self.assertIn("窗外", json.loads(self.request(f"/api/books/{key}/chapters/0")[2])["text"])
        self.assertEqual(self.request("/../config.json")[0], 404)

    def test_cross_site_mutations_and_invalid_jobs_rejected(self):
        self.assertEqual(self.request("/api/jobs", b"{}")[0], 403)
        self.assertEqual(self.request("/api/jobs", self.data(), {"Origin":"https://example.com"})[0], 403)
        self.assertEqual(self.request("/api/config", headers={"Host":"attacker.test"})[0], 403)
        for changes in [{"chapters":[-1]}, {"chapters":[]}, {"chapters":[True]}, {"rate":101}, {"voice":"missing"}]:
            self.assertEqual(self.request("/api/jobs", {**self.data(), **changes})[0], 400)

    def test_upload_validates_and_preserves_source(self):
        original = self.source.read_bytes()
        headers = {"X-Novel-Audio":"local", "X-Filename":quote("上传示例.txt")}
        status, _, body = self.request("/api/import", "第一章\n上传后的正文。".encode(), headers)
        self.assertEqual(status, 201)
        book = self.server.app.book_for(json.loads(body)["id"])
        self.assertEqual(book.title, "上传示例")
        self.assertEqual(self.source.read_bytes(), original)
        headers["X-Filename"] = "broken.epub"
        self.assertEqual(self.request("/api/import", b"not a zip", headers)[0], 400)
        self.assertFalse(list((self.assets / "imports").rglob("*.epub")))

    def test_audio_range_and_download(self):
        audio = self.assets / "output" / "book" / "chapter.mp3"
        audio.parent.mkdir(parents=True)
        audio.write_bytes(bytes(range(256)) * 4)
        key = identifier(audio)
        status, headers, body = self.request(f"/api/audio/{key}", headers={"Range":"bytes=10-19"})
        self.assertEqual(status, 206)
        self.assertEqual(body, bytes(range(10,20)))
        self.assertEqual(headers["Content-Range"], "bytes 10-19/1024")
        self.assertEqual(self.request(f"/api/audio/{key}", headers={"Range":"bytes=-4"})[2], bytes(range(252,256)))
        self.assertEqual(self.request(f"/api/audio/{key}", headers={"Range":"bytes=2000-"})[0], 416)
        self.assertIn("attachment", self.request(f"/api/audio/{key}?download=1")[1]["Content-Disposition"])
        chunk = audio.parent / ".chunks" / "00000.mp3"
        chunk.parent.mkdir()
        chunk.write_bytes(b"hidden chunk")
        self.assertEqual(len(json.loads(self.request("/api/audio")[2])), 1)

    def test_queue_completion_and_persistent_history(self):
        def convert(book, indices, engine, output, cancel, progress, **options):
            progress(1, 1, "完成")
            path = output / "book" / "chapter.mp3"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"test-audio")
            return [path]
        with patch("novel_audio.web.convert_book", side_effect=convert):
            status, _, body = self.request("/api/jobs", self.data())
            self.assertEqual(status, 201)
            job = self.await_status(json.loads(body)["id"], {"completed"})
            self.assertEqual(len(job["outputs"]), 1)
            self.assertTrue(self.server.app.state_path.exists())

    def test_audio_and_task_deletion_are_independent(self):
        title = "小说长标题" * 12
        key = identifier(self.source)
        chapter = self.assets / "output" / f"{slug(title)}-{key[:8]}" / "0001-清晨"
        chunks = chapter / ".chunks"
        chunks.mkdir(parents=True)
        preview = self.assets / "preview" / chapter.parent.name / chapter.name / "试听.mp3"
        preview.parent.mkdir(parents=True)
        audio = chapter / "清晨.mp3"
        chunk = chunks / "00000.mp3"
        for path in (audio, preview, chunk):
            path.write_bytes(b"test-audio")
        job = self.data() | {"id": "a" * 32, "title": title, "status": "completed", "outputs": [identifier(audio)]}
        other_job = job | {"id": "b" * 32, "outputs": [identifier(preview)]}
        with self.server.app.lock:
            self.server.app.jobs = [other_job, job]
            self.server.app.save_jobs()
        listing = json.loads(self.request("/api/audio")[2])
        self.assertEqual(len(listing), 2)
        self.assertEqual({entry["book"] for entry in listing}, {title})

        delete_audio = f"/api/audio/{identifier(audio)}/delete"
        self.assertEqual(self.request(delete_audio, b"{}")[0], 403)
        with chapter_lock(chapter):
            self.assertEqual(self.request(delete_audio, {})[0], 500)
            self.assertTrue(audio.exists())
        self.assertEqual(self.request(delete_audio, {})[0], 200)
        self.assertEqual(self.request(delete_audio, {})[0], 404)
        self.assertFalse(audio.exists())
        self.assertTrue(chunk.exists())
        self.assertTrue(preview.exists())
        self.assertEqual(len(self.server.app.job_data()), 2)

        self.assertEqual(self.request(f"/api/jobs/{other_job['id']}/delete", {})[0], 200)
        remaining = json.loads(self.server.app.state_path.read_text(encoding="utf-8"))
        self.assertEqual([item["id"] for item in remaining], [job["id"]])
        self.assertEqual(self.request(f"/api/audio/{identifier(preview)}")[0], 200)

    def test_running_and_queued_cancellation(self):
        entered = threading.Event()
        def convert(book, indices, engine, output, cancel, progress, **options):
            entered.set()
            cancel.wait(4)
            raise Cancelled()
        with patch("novel_audio.web.convert_book", side_effect=convert):
            first = self.server.app.submit(self.data())
            self.assertTrue(entered.wait(2))
            second = self.server.app.submit(self.data() | {"preview": True})
            self.assertEqual(self.request(f"/api/jobs/{first['id']}/delete", {})[0], 400)
            self.assertEqual(self.request(f"/api/jobs/{second['id']}/delete", {})[0], 400)
            self.server.app.cancel_job(second["id"])
            self.assertEqual(self.await_status(second["id"], {"cancelled"})["status"], "cancelled")
            self.assertEqual(self.request(f"/api/jobs/{second['id']}/delete", {})[0], 200)
            self.server.app.cancel_job(first["id"])
            self.assertEqual(self.await_status(first["id"], {"cancelled"})["status"], "cancelled")

    def test_pause_and_resume_take_new_concurrency(self):
        entered = threading.Event()
        runs = []

        def convert(book, indices, engine, output, cancel, progress, *, concurrency, pause):
            runs.append(concurrency)
            if len(runs) == 1:
                entered.set()
                if not pause.wait(3):
                    raise TimeoutError("Pause never arrived")
                progress(2, 8, "保存分段")
                raise Paused()
            progress(8, 8, "完成")
            return []

        with patch("novel_audio.web.convert_book", side_effect=convert):
            self.assertEqual(self.request("/api/jobs", self.data() | {"concurrency": True})[0], 400)
            first = self.server.app.submit(self.data() | {"concurrency": 2})
            self.assertTrue(entered.wait(2))
            # Pause and resume a queued job before the worker sees its first queue entry.
            queued = self.server.app.submit(self.data() | {"preview": True})
            self.assertEqual(self.request(f"/api/jobs/{queued['id']}/pause", {})[0], 200)
            self.assertEqual(self.request(f"/api/jobs/{queued['id']}/resume", {"concurrency": 4})[0], 200)
            key = first["id"]
            self.assertEqual(self.request(f"/api/jobs/{key}/pause", {})[0], 200)
            paused = self.await_status(key, {"paused"})
            self.assertEqual((paused["done"], paused["total"]), (2, 8))
            self.assertEqual(self.request(f"/api/jobs/{key}/resume", {"concurrency": 3})[0], 400)
            self.assertEqual(self.request(f"/api/jobs/{key}/resume", {"concurrency": 16})[0], 200)
            finished = self.await_status(key, {"completed"})
            self.assertEqual(finished["concurrency"], 16)
            self.assertEqual(runs, [2, 4, 16])
            saved = json.loads(self.server.app.state_path.read_text(encoding="utf-8"))
            self.assertEqual(next(j for j in saved if j["id"] == key)["concurrency"], 16)

    def test_duplicate_book_voice_blocks_concurrent_submissions_and_existing_history(self):
        started = threading.Event()
        finish = threading.Event()

        def convert(*args, **options):
            started.set()
            if not finish.wait(4):
                raise TimeoutError("Test did not release conversion")
            return []

        with patch("novel_audio.web.convert_book", side_effect=convert):
            try:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    first, second = pool.map(lambda _: self.request("/api/jobs", self.data()), range(2))
                self.assertEqual(sorted([first[0], second[0]]), [201, 409])
                self.assertTrue(started.wait(2))
                self.assertEqual(self.request("/api/jobs", self.data() | {"preview": True})[0], 201)
                other = self.library / "other"
                other.mkdir()
                same_title = other / self.source.name
                same_title.write_bytes(self.source.read_bytes())
                self.server.app.refresh()
                self.assertEqual(self.request("/api/jobs", self.data() | {"book_id": identifier(same_title)})[0], 201)
                self.server.app.voices.append("other-voice")
                self.assertEqual(self.request("/api/jobs", self.data() | {"voice": "other-voice"})[0], 201)
            finally:
                finish.set()
            created = first if first[0] == 201 else second
            self.await_status(json.loads(created[2])["id"], {"completed"})
            status, _, body = self.request("/api/jobs", self.data() | {"chapters": [1], "rate": 10, "concurrency": 8})
            self.assertEqual(status, 409)
            self.assertIn("重复任务", json.loads(body)["error"])
            self.assertEqual(len(self.server.app.job_data()), 4)

    def test_failed_job_resumes_in_place(self):
        with patch("novel_audio.web.convert_book", side_effect=[RuntimeError("失败"), []]):
            job = self.server.app.submit(self.data())
            key = job["id"]
            self.await_status(key, {"failed"})
            self.assertEqual(self.request("/api/jobs", self.data())[0], 409)
            self.assertEqual(self.request(f"/api/jobs/{key}/resume", {"concurrency": 4})[0], 200)
            self.assertEqual(self.await_status(key, {"completed"})["concurrency"], 4)
            self.assertEqual(len(self.server.app.job_data()), 1)

    def test_expanded_voice_can_be_submitted_and_unknown_voice_rejected(self):
        config = json.loads(self.request("/api/config")[2])
        self.assertIn("zh-CN-YunyangNeural", {v["id"] for v in config["edge_voices"]})
        with patch("novel_audio.web.importlib.util.find_spec", return_value=True), patch("novel_audio.web.convert_book", side_effect=RuntimeError("mock synthesis")):
            data = {**self.data(), "engine":"edge", "voice":"zh-CN-YunyangNeural"}
            status, _, body = self.request("/api/jobs", data)
            self.assertEqual(status, 201)
            self.await_status(json.loads(body)["id"], {"failed"})
            self.assertEqual(self.request("/api/jobs", {**data, "voice":"zh-CN-InventedNeural"})[0], 400)

    def test_refresh_failure_keeps_catalog(self):
        before = self.server.app.config()["edge_voices"]
        with patch("novel_audio.web.refresh_catalog", side_effect=TimeoutError()):
            status, _, body = self.request("/api/voices/refresh", {})
            self.assertEqual(status, 400)
            self.assertIn("保留", json.loads(body)["error"])
        self.assertEqual(self.server.app.config()["edge_voices"], before)

    def test_second_server_cannot_share_port(self):
        with self.assertRaises(OSError):
            create_server(self.server.server_port, {"library":str(self.library), "assets":str(self.assets)})


if __name__ == "__main__":
    unittest.main()
