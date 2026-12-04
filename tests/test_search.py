"""Tests for the machine search API (search.js port).

Offline: fake HTTP server asserting request construction and response
pass-through, including pagination via search_all. Live: skipped unless
PYROOL_LIVE=1.
"""

import os
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

from pyrool.client import RoolClient
from pyrool.machine import RoolMachine


class _Handler(BaseHTTPRequestHandler):
    routes = {}

    def do_GET(self):
        self.server.last_request = (self.path, dict(self.headers))
        for prefix, (status, ctype, payload) in self.routes.items():
            if self.path.startswith(prefix):
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
        self.send_response(404)
        self.end_headers()

    def log_message(self, *args):
        pass


class TestSearch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), _Handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.client = RoolClient(get_tokens=lambda: {"accessToken": "tok"},
                                api_url=f"http://127.0.0.1:{cls.port}",
                                app_name="test")
        cls.machine = RoolMachine(cls.client, "m1")
        _Handler.routes = {
            "/v2/machines/m1/search": (200, "application/json",
                                        b'{"results": [], "nextCursor": null, '
                                        b'"incomplete": false}')}

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def hit(self, **kwargs):
        self.machine.search(**kwargs)
        path, _headers = self.server.last_request
        return path

    def test_query_only(self):
        path = self.hit(query="memory")
        parsed = urllib.parse.parse_qs(path.split("?", 1)[1])
        self.assertTrue(path.startswith("/v2/machines/m1/search?"))
        self.assertEqual(parsed, {"q": ["memory"]})

    def test_all_options(self):
        path = self.hit(query="abc", types=("files", "objects"), limit=5,
                        cursor="c1")
        parsed = urllib.parse.parse_qs(path.split("?", 1)[1])
        self.assertEqual(parsed, {"q": ["abc"], "types": ["files,objects"],
                                  "limit": ["5"], "cursor": ["c1"]})

    def test_invalid_type_rejected(self):
        with self.assertRaises(ValueError):
            self.machine.search(query="x", types=("nope",))

    def test_result_passthrough(self):
        body = (b'{"results": [{"path": "/space/memory/abc.json", '
                b'"title": "abc", "snippet": "abc text", '
                b'"modifiedAt": "2026-12-01T00:00:00Z", "score": 1.5, '
                b'"type": "objects", "collection": "memory"}], '
                b'"nextCursor": null, "incomplete": false}')
        _Handler.routes = {"/v2/machines/m1/search": (200, "application/json", body)}
        page = self.machine.search(query="abc")
        self.assertEqual(page["results"][0]["type"], "objects")
        self.assertEqual(page["results"][0]["collection"], "memory")
        self.assertIsNone(page["nextCursor"])
        self.assertFalse(page["incomplete"])

    def test_search_all_follows_cursor(self):
        page1 = (b'{"results": [{"path": "1", "title": "t", "snippet": "s", '
                 b'"modifiedAt": "m", "score": 1, "type": "files"}], '
                 b'"nextCursor": "c2", "incomplete": false}')
        page2 = (b'{"results": [{"path": "2", "title": "t", "snippet": "s", '
                 b'"modifiedAt": "m", "score": 2, "type": "files"}], '
                 b'"nextCursor": null, "incomplete": true}')
        _Handler.routes = {"/v2/machines/m1/search": (200, "application/json", None)}
        pages = [page1, page2]

        def fake_do_GET(self):
            self.server.last_request = (self.path, dict(self.headers))
            payload = pages.pop(0)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        _Handler.do_GET = fake_do_GET
        try:
            results = list(self.machine.search_all("abc", limit=1))
        finally:
            del _Handler.do_GET  # restore class attribute
        self.assertEqual([r["path"] for r in results], ["1", "2"])
        second_query = urllib.parse.parse_qs(
            self.server.last_request[0].split("?", 1)[1])
        self.assertEqual(second_query.get("cursor"), ["c2"])
        self.assertEqual(second_query.get("q"), ["abc"])


@unittest.skipUnless(os.environ.get("PYROOL_LIVE") == "1",
                     "live tests need PYROOL_LIVE=1 plus PYROOL_TEST_MACHINE")
class TestLive(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from pyrool import NodeAuth
        auth = NodeAuth()
        if not auth.is_authenticated():
            auth.login("pyrool tests")
        cls.client = RoolClient(get_tokens=auth.get_tokens,
                                app_name="pyrool tests")
        machine_id = os.environ.get("PYROOL_TEST_MACHINE")
        if not machine_id:
            machine_id = cls.client.list_machines()["machines"][0]["id"]
        cls.machine = RoolMachine(cls.client, machine_id)

    def test_search_known_object(self):
        page = self.machine.search("hodl strategy", types=("objects",),
                                   limit=5)
        self.assertIn("results", page)
        self.assertIsInstance(page["incomplete"], bool)
        hits = [r["path"] for r in page["results"]]
        self.assertTrue(any("hodl" in p.lower() for p in hits),
                        f"expected hodl-strategy hit, got {hits}")

    def test_search_files_finds_readme(self):
        page = self.machine.search("pyrool", types=("files",), limit=5)
        self.assertIsInstance(page, dict)
        self.assertTrue(all(r["type"] == "files" for r in page["results"]))
