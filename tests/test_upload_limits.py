"""HTTP regression tests for ebook and TXT upload limits."""

import json
import unittest
from http.client import HTTPConnection
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from zipfile import ZipFile

from book import analyze, build_book
from server import LocalServer, Shelf


class UploadLimitTests(unittest.TestCase):
    def setUp(self):
        state = TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.shelf = Shelf(Path(state.name))
        server = LocalServer(("127.0.0.1", 0), self.shelf, [])
        self.addCleanup(server.server_close)
        worker = Thread(target=server.serve_forever)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        self.address = server.server_address

    def request(self, method, path, body=None, headers=None):
        connection = HTTPConnection(*self.address, timeout=10)
        try:
            connection.request(method, path, body, {
                "X-Admin-Key": self.shelf.key, **(headers or {}),
            })
            with connection.getresponse() as response:
                return response.status, response.read()
        finally:
            connection.close()

    def test_epub_upload_accepts_50_mib_and_rejects_one_byte_over(self):
        limit = 50 * 1024 * 1024
        status, info = self.request("GET", "/api/info")
        self.assertEqual(200, status)
        self.assertEqual(limit, json.loads(info)["max_upload_bytes"])

        headers = {"X-Filename": "boundary.epub"}
        status, _ = self.request("POST", "/api/books", headers={
            **headers, "Content-Length": str(limit + 1),
        })
        self.assertEqual(413, status)

        draft = analyze(b"A story.", "boundary.txt")
        seed = build_book(draft, "Boundary", "Author", "classic", "auto", "epub")
        book = BytesIO(seed)
        with ZipFile(book, "a") as archive:
            archive.writestr("asset.bin", bytes(limit - len(seed) - 1024))
        with ZipFile(book, "a") as archive:
            archive.comment = b" " * (limit - book.getbuffer().nbytes)
        data = book.getbuffer()
        self.assertEqual(limit, len(data))

        status, uploaded = self.request("POST", "/api/books", data, headers)
        self.assertEqual(200, status)
        details = json.loads(uploaded)
        self.assertEqual(limit, details["size"])
        status, downloaded = self.request("GET", "/api/books/" + details["id"])
        self.assertEqual(200, status)
        self.assertTrue(data == downloaded, "Downloaded EPUB differs from the original")

    def test_txt_analysis_accepts_50_mib_and_rejects_one_byte_over(self):
        limit = 50 * 1024 * 1024
        headers = {"X-Filename": "boundary.txt"}
        status, _ = self.request("POST", "/api/analyze", headers={
            **headers, "Content-Length": str(limit + 1),
        })
        self.assertEqual(413, status)

        paragraphs = (
            "　　江上的雾散了，渡船循着水声慢慢靠向石阶。天色还早，街边的蒸笼里透出热气。\n\n"
            "　　她把信折好装进布袋，沿着山路走到一间有灯的屋子前。午后的阳光照在桌上的地图上。\n\n"
        ) * 40
        chapter = ("第一章 渡口\n\n" + paragraphs).encode()
        count, remainder = divmod(limit, len(chapter))
        tail = chapter[:remainder].decode("utf-8", errors="ignore").encode()
        text = chapter * count + tail.ljust(remainder, b".")
        status, analyzed = self.request("POST", "/api/analyze", text, headers)
        self.assertEqual(200, status)
        details = json.loads(analyzed)
        self.assertEqual(limit, details["size"])
        self.assertGreaterEqual(details["chapter_count"], count)
        self.assertGreaterEqual(details["paragraph_count"], 80 * count)
