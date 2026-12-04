"""Offline tests for pyrool: fake local servers, no Rool network access."""

import json
import os
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pyrool
from pyrool import (
    NodeAuth,
    NodeAuthLoginRequiredError,
    RoolClient,
    RoolProblem,
    resolve_auth_url,
    resolve_credentials_path,
)


def make_server(handler_cls):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


class TestResolveAuthUrl(unittest.TestCase):
    def test_default(self):
        self.assertEqual(resolve_auth_url({}), "https://rool.dev/auth")

    def test_api_subdomain_is_stripped_and_port_kept(self):
        self.assertEqual(
            resolve_auth_url({"api_url": "https://api.example.com:8443"}),
            "https://example.com:8443/auth",
        )

    def test_loopback_requires_explicit_auth_url(self):
        with self.assertRaises(ValueError):
            resolve_auth_url({"api_url": "http://127.0.0.1:9999"})


class TestCredentialsPath(unittest.TestCase):
    def test_hash_matches_node_scheme(self):
        import hashlib
        expected = hashlib.sha256(b"https://rool.dev/auth").hexdigest()[:8]
        path = resolve_credentials_path("https://rool.dev/auth")
        self.assertEqual(path.name, f"credentials-{expected}.json")
        self.assertEqual(path.parent.name, "rool")

    def test_profile_suffix(self):
        path = resolve_credentials_path("https://rool.dev/auth", profile="work")
        self.assertIn("-work.json", path.name)

    def test_invalid_profile_rejected(self):
        with self.assertRaises(ValueError):
            resolve_credentials_path("https://rool.dev/auth", profile="bad/profile")


class NodeAuthBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.creds = os.path.join(self.tmp.name, "credentials.json")

    def tearDown(self):
        self.tmp.cleanup()

    def make_auth(self, auth_url="https://rool.dev/auth", **extra):
        return NodeAuth({"credentials_path": self.creds, "auth_url": auth_url, **extra})


class TestCredentialStore(NodeAuthBase):
    def test_roundtrip(self):
        auth = self.make_auth()
        self.assertFalse(auth.is_authenticated())
        auth._write_credentials({
            "access_token": "a", "refresh_token": "r", "rool_token": "t",
            "expires_at": 99999999999999, "auth_url": "https://rool.dev/auth",
        })
        self.assertTrue(auth.is_authenticated())
        self.assertEqual(os.stat(self.creds).st_mode & 0o777, 0o600)
        tokens = auth.get_tokens()
        self.assertEqual(tokens["accessToken"], "a")
        self.assertEqual(tokens["roolToken"], "t")

    def test_corrupt_file_raises(self):
        auth = self.make_auth()
        with open(self.creds, "w") as fh:
            fh.write("{not json")
        with self.assertRaises(RuntimeError):
            auth.is_authenticated()

    def test_other_endpoint_rejected(self):
        auth = self.make_auth()
        auth._write_credentials({
            "access_token": "a", "refresh_token": "r",
            "expires_at": 99999999999999, "auth_url": "https://other.example/auth",
        })
        with self.assertRaises(RuntimeError):
            auth.is_authenticated()

    def test_logout_removes_file(self):
        auth = self.make_auth()
        auth._write_credentials({
            "access_token": "a", "refresh_token": "r",
            "expires_at": 99999999999999,
        })
        auth.logout()
        self.assertFalse(os.path.exists(self.creds))


class _RefreshHandler(BaseHTTPRequestHandler):
    behavior = {"status": 200, "body": {}}

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        status = self.behavior["status"]
        body = json.dumps(self.behavior["body"]).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class TestRefresh(NodeAuthBase):
    def setUp(self):
        super().setUp()
        self.server = make_server(_RefreshHandler)
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def write_expired(self, **overrides):
        creds = {
            "access_token": "old", "refresh_token": "r", "rool_token": "t",
            "expires_at": 1, "auth_url": f"http://127.0.0.1:{self.port}",
        }
        creds.update(overrides)
        auth = self.make_auth(auth_url=f"http://127.0.0.1:{self.port}")
        auth._write_credentials(creds)
        return auth

    def test_refresh_success_updates_file(self):
        _RefreshHandler.behavior = {
            "status": 200,
            "body": {"id_token": "new", "refresh_token": "r2",
                     "rool_token": "t2", "expires_in": 3600},
        }
        auth = self.write_expired()
        tokens = auth.get_tokens()
        self.assertEqual(tokens["accessToken"], "new")
        stored = json.load(open(self.creds))
        self.assertEqual(stored["access_token"], "new")
        self.assertEqual(stored["refresh_token"], "r2")
        self.assertGreater(stored["expires_at"], __import__("time").time() * 1000)

    def test_refresh_401_signs_out(self):
        _RefreshHandler.behavior = {"status": 401, "body": {}}
        auth = self.write_expired()
        with self.assertRaises(NodeAuthLoginRequiredError):
            auth.get_tokens()
        self.assertFalse(os.path.exists(self.creds))


class _LoginCallbackTarget:
    """Captures login() calls by overriding open_url, then completes the
    callback by POSTing the token form to the local callback server."""

    def __init__(self, test):
        self.test = test
        self.url = None

    def open(self, url):
        self.url = url
        parsed = urllib.parse.urlsplit(url)
        query = dict(urllib.parse.parse_qsl(parsed.query))
        port = urllib.parse.urlsplit(query["redirect_uri"]).port
        form = urllib.parse.urlencode({
            "state": query["state"],
            "id_token": "access-123",
            "refresh_token": "refresh-123",
            "rool_token": "rool-123",
            "expires_in": "3600",
        }).encode()
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/callback", data=form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST")
        with urllib.request.urlopen(request, timeout=10) as response:
            self.test.assertEqual(response.status, 200)


class TestLoginFlow(NodeAuthBase):
    def test_login_writes_credentials(self):
        target = _LoginCallbackTarget(self)
        auth = self.make_auth(open_url=target.open)
        auth.login("pyrool test")
        self.assertIsNotNone(target.url)
        self.assertIn("app_name=pyrool+test", target.url)
        self.assertIn("state=", target.url)
        self.assertTrue(auth.is_authenticated())
        tokens = auth.get_tokens()
        self.assertEqual(tokens["accessToken"], "access-123")
        self.assertEqual(tokens["roolToken"], "rool-123")

    def test_login_state_mismatch_rejected(self):
        # A callback with the wrong state must not produce credentials.
        captured = {}

        def open_url(url):
            captured["url"] = url
            parsed = urllib.parse.urlsplit(url)
            query = dict(urllib.parse.parse_qsl(parsed.query))
            port = urllib.parse.urlsplit(query["redirect_uri"]).port
            form = urllib.parse.urlencode({
                "state": "wrong-state",
                "id_token": "x", "refresh_token": "y", "expires_in": "60",
            }).encode()
            request = urllib.request.Request(
                f"http://127.0.0.1:{port}/callback", data=form,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST")
            try:
                urllib.request.urlopen(request, timeout=10)
            except urllib.error.HTTPError:
                pass  # expected 400

        auth = self.make_auth(open_url=open_url)
        with self.assertRaises(RuntimeError):
            auth.login("pyrool test")
        self.assertFalse(auth.is_authenticated())


class _ApiHandler(BaseHTTPRequestHandler):
    behavior = {"calls": []}

    def log_message(self, *args):
        pass

    def _reply(self, status, obj, headers=None):
        body = json.dumps(obj).encode()
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        _ApiHandler.behavior.setdefault("calls", []).append({
            "path": self.path,
            "authorization": self.headers.get("Authorization"),
            "rool": self.headers.get("X-Rool-Token"),
            "sdk": self.headers.get("X-Rool-SDK-Name"),
            "accept": self.headers.get("Accept"),
        })
        plan = _ApiHandler.behavior
        if plan.get("problem"):
            self._reply(plan["problem"]["status"], plan["problem"]["body"])
            return
        if plan.get("route_change_first"):
            if len(plan["calls"]) == 1:
                self.send_response(421)
                self.send_header("Rool-Machine-Route-Changed", "1")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        self._reply(200, plan.get("body", {}))


class TestClient(unittest.TestCase):
    def setUp(self):
        _ApiHandler.behavior = {"calls": []}
        self.server = make_server(_ApiHandler)
        self.port = self.server.server_address[1]
        self.client = RoolClient(
            get_tokens=lambda: {"accessToken": "tok-1", "roolToken": "rool-1"},
            api_url=f"http://127.0.0.1:{self.port}",
            app_name="pyrool-test",
        )

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_headers_and_result(self):
        _ApiHandler.behavior = {"body": {"machines": [{"id": "m1", "name": "X"}]}}
        data = self.client.list_machines()
        self.assertEqual(data["machines"][0]["id"], "m1")
        call = _ApiHandler.behavior["calls"][0]
        self.assertEqual(call["authorization"], "Bearer tok-1")
        self.assertEqual(call["rool"], "rool-1")
        self.assertEqual(call["sdk"], "pyrool")
        self.assertEqual(call["accept"], "application/json")

    def test_problem_raises(self):
        _ApiHandler.behavior = {"problem": {
            "status": 403,
            "body": {"type": "about:blank", "title": "Forbidden",
                     "status": 403, "code": "not_allowed", "detail": "nope"},
        }}
        with self.assertRaises(RoolProblem) as caught:
            self.client.list_machines()
        self.assertEqual(caught.exception.code, "not_allowed")
        self.assertEqual(caught.exception.status, 403)

    def test_problem_code_renaming(self):
        _ApiHandler.behavior = {"problem": {
            "status": 403,
            "body": {"status": 403, "code": "account_suspended", "detail": "d"},
        }}
        with self.assertRaises(RoolProblem) as caught:
            self.client.list_machines()
        self.assertEqual(caught.exception.code, "user_suspended")

    def test_route_change_retry(self):
        _ApiHandler.behavior = {
            "route_change_first": True,
            "body": {"machines": []},
        }
        data = self.client.list_machines()
        self.assertEqual(data, {"machines": []})
        self.assertEqual(len(_ApiHandler.behavior["calls"]), 2)


if __name__ == "__main__":
    unittest.main()
