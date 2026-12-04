"""Tests for pyrool.email_access (email-access.js port).

Offline: fake HTTP server asserting paths, methods and bodies.
Live: skipped unless PYROOL_LIVE=1.
"""

import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from pyrool.client import RoolClient
from pyrool.email_access import EmailAccess


class _Handler(BaseHTTPRequestHandler):
    routes = {}

    def _reply(self, status, payload, ctype="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        if status == 204:
            self.end_headers()
            return
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def dispatch(self):
        self.server.last_request = (self.command, self.path,
                                    self.rfile.read(
                                        int(self.headers.get("Content-Length", 0))
                                        or 0) or None,
                                    dict(self.headers))
        for (method, prefix), (status, ctype, payload) in self.routes.items():
            if method == self.command and self.path.startswith(prefix):
                self._reply(status, payload, ctype)
                return
        self._reply(404, b'{"title": "not found"}',
                    "application/problem+json")

    do_GET = do_POST = do_DELETE = dispatch

    def log_message(self, *args):
        pass


ADDRESS = (b'{"id": "ea1", "email": "friend@example.com", '
           b'"createdAt": "2026-12-01T00:00:00Z", "confirmedAt": null, '
           b'"expiresAt": "2026-12-08T00:00:00Z"}')
LIST = (b'{"addresses": [{"id": "ea1", "email": "friend@example.com", '
        b'"createdAt": "2026-12-01T00:00:00Z", "confirmedAt": null, '
        b'"expiresAt": null}]}')


class TestEmailAccess(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), _Handler)
        cls.port = cls.server.server_address[1]
        _Handler.routes = {
            ("GET", "/v2/me/email-access"): (200, "application/json", LIST),
            ("POST", "/v2/me/email-access"): (200, "application/json", ADDRESS),
            ("DELETE", "/v2/me/email-access/ea1"): (204, "text/plain", b""),
        }
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.client = RoolClient(get_tokens=lambda: {"accessToken": "tok"},
                                api_url=f"http://127.0.0.1:{cls.port}",
                                app_name="test")
        cls.access = EmailAccess(cls.client)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def test_list(self):
        addresses = self.access.list()
        self.assertEqual(len(addresses), 1)
        self.assertEqual(addresses[0]["id"], "ea1")
        self.assertIsNone(addresses[0]["confirmedAt"])
        command, path, body, _headers = self.server.last_request
        self.assertEqual((command, path), ("GET", "/v2/me/email-access"))

    def test_request_confirmation(self):
        address = self.access.request_confirmation("friend@example.com")
        self.assertEqual(address["id"], "ea1")
        command, path, body, headers = self.server.last_request
        self.assertEqual((command, path), ("POST", "/v2/me/email-access"))
        import json
        self.assertEqual(json.loads(body), {"email": "friend@example.com"})
        self.assertEqual(headers["Content-Type"], "application/json")

    def test_remove(self):
        self.access.remove("ea1")
        command, path, body, _headers = self.server.last_request
        self.assertEqual((command, path), ("DELETE", "/v2/me/email-access/ea1"))
        self.assertIsNone(body)

    def test_remove_encodes_id(self):
        _Handler.routes[("DELETE", "/v2/me/email-access/a%20b")] = \
            (204, "text/plain", b"")
        self.access.remove("a b")
        command, path, _body, _headers = self.server.last_request
        self.assertEqual(path, "/v2/me/email-access/a%20b")


@unittest.skipUnless(os.environ.get("PYROOL_LIVE") == "1",
                     "live tests need PYROOL_LIVE=1")
class TestLive(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from pyrool import NodeAuth
        auth = NodeAuth()
        if not auth.is_authenticated():
            auth.login("pyrool tests")
        cls.access = EmailAccess(
            RoolClient(get_tokens=auth.get_tokens, app_name="pyrool tests"))

    def test_list_returns_addresses(self):
        addresses = self.access.list()
        self.assertIsInstance(addresses, list)
        for address in addresses:
            self.assertIn("id", address)
            self.assertIn("email", address)
            self.assertIn("confirmedAt", address)
