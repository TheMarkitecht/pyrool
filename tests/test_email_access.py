"""Tests for pyrool.email_access (email-access.js port).

Offline: fake HTTP server asserting paths, methods and bodies.
Live: skipped unless PYROOL_LIVE=1.
"""

import os
import threading
import time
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


class TestWatch(unittest.TestCase):
    """watch() driven by the real events poller against a fake server."""

    @classmethod
    def setUpClass(cls):
        import json
        cls.json = json
        cls.session = {"user": {"id": "u1"}, "syncToken": "w1",
                       "machines": []}
        cls.addresses_v1 = [{"id": "ea1", "email": "a@example.com",
                             "createdAt": "c", "confirmedAt": None,
                             "expiresAt": None}]
        cls.addresses_v2 = [{"id": "ea1", "email": "a@example.com",
                             "createdAt": "c", "confirmedAt": "x",
                             "expiresAt": None}]
        cls.poll_count = 0

        class Handler(BaseHTTPRequestHandler):
            def _json_reply(self, status, value):
                payload = json.dumps(value).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                path = self.path
                if path.startswith("/v2/session"):
                    self._json_reply(200, cls.session)
                elif path.startswith("/v2/events?"):
                    cls.poll_count += 1
                    if cls.poll_count == 1:
                        self._json_reply(200, {
                            "syncToken": "w2",
                            "events": [{"type": "email_access_changed",
                                        "timestamp": 1}]})
                    else:
                        time.sleep(0.2)
                        self._json_reply(200,
                                         {"syncToken": "w2", "events": []})
                elif path.startswith("/v2/me/email-access"):
                    payload = (cls.addresses_v1 if cls.poll_count == 0
                               else cls.addresses_v2)
                    self._json_reply(200, {"addresses": payload})
                else:
                    self._json_reply(404, {"title": "nf"})

            def log_message(self, *args):
                pass

        cls.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.client = RoolClient(
            get_tokens=lambda: {"accessToken": "tok"},
            api_url=f"http://127.0.0.1:{cls.server.server_address[1]}",
            app_name="test")
        cls.access = EmailAccess(cls.client)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def test_watch_delivers_loading_then_updates_on_event(self):
        views = []
        got_final = threading.Event()

        def listener(view):
            views.append(view)
            if view["addresses"] and view["addresses"][0].get("confirmedAt"):
                got_final.set()

        unwatch = self.access.watch(listener)
        try:
            # first synchronous deliveries: loading=True, then loaded v1
            self.assertFalse(views[0]["addresses"])
            self.assertTrue(views[0]["loading"])
            self.assertTrue(views[1]["addresses"])
            self.assertFalse(views[1]["loading"])
            # the event triggers a refresh that sees v2
            self.assertTrue(got_final.wait(10), "no refreshed view")
            self.assertEqual(views[-1]["addresses"], self.addresses_v2)
            self.assertIsNone(views[-1]["error"])
        finally:
            unwatch()
        deadline = time.time() + 2
        while time.time() < deadline and self.client.events._thread:
            time.sleep(0.05)
        self.assertIsNone(self.client.events._thread)
