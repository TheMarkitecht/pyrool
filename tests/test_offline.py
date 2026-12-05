"""Offline tests for pyrool: fake local asyncio servers, no Rool network."""

import asyncio
import base64
import json
import os
import tempfile
import unittest
import unittest.mock
import urllib.parse
from pathlib import Path

import aiohttp

import pyrool
from pyrool import (
    NodeAuth,
    NodeAuthLoginRequiredError,
    RoolClient,
    RoolProblem,
    resolve_auth_url,
    resolve_credentials_path,
)
try:
    from tests.fake_server import FakeAPI
except ImportError:  # running from inside tests/ (discover -s tests)
    from fake_server import FakeAPI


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


class TestCredentialStore(NodeAuthBase, unittest.IsolatedAsyncioTestCase):
    async def test_roundtrip(self):
        auth = self.make_auth()
        self.assertFalse(auth.is_authenticated())
        auth._write_credentials({
            "access_token": "a", "refresh_token": "r", "rool_token": "t",
            "expires_at": 99999999999999, "auth_url": "https://rool.dev/auth",
        })
        self.assertTrue(auth.is_authenticated())
        self.assertEqual(os.stat(self.creds).st_mode & 0o777, 0o600)
        tokens = await auth.get_tokens()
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


class TestRefresh(NodeAuthBase, unittest.IsolatedAsyncioTestCase):
    async def test_refresh_success_updates_file(self):
        behavior = {"status": 200,
                    "body": {"id_token": "new", "refresh_token": "r2",
                             "rool_token": "t2", "expires_in": 3600}}

        async def handler(req):
            assert req["path"] == "/refresh", req["path"]
            return behavior["status"], {}, json.dumps(behavior["body"]).encode()

        async with FakeAPI(handler) as fake:
            auth = self.make_auth(auth_url=f"http://127.0.0.1:{fake.port}")
            auth._write_credentials({
                "access_token": "old", "refresh_token": "r", "rool_token": "t",
                "expires_at": 1,
                "auth_url": f"http://127.0.0.1:{fake.port}",
            })
            tokens = await auth.get_tokens()
            self.assertEqual(tokens["accessToken"], "new")
            with open(self.creds) as handle:
                stored = json.load(handle)
            self.assertEqual(stored["access_token"], "new")
            self.assertEqual(stored["refresh_token"], "r2")
            self.assertGreater(stored["expires_at"], __import__("time").time() * 1000)

    async def test_refresh_401_signs_out(self):
        async def handler(req):
            return 401, {}, b"{}"

        async with FakeAPI(handler) as fake:
            auth = self.make_auth(auth_url=f"http://127.0.0.1:{fake.port}")
            auth._write_credentials({
                "access_token": "old", "refresh_token": "r", "rool_token": "t",
                "expires_at": 1,
                "auth_url": f"http://127.0.0.1:{fake.port}",
            })
            with self.assertRaises(NodeAuthLoginRequiredError):
                await auth.get_tokens()
            self.assertFalse(os.path.exists(self.creds))


class TestLoginFlow(NodeAuthBase, unittest.IsolatedAsyncioTestCase):
    async def _post_callback(self, redirect_port: int, form: dict):
        async with aiohttp.ClientSession() as session:
            async with session.post(
                    f"http://127.0.0.1:{redirect_port}/callback",
                    data=form, headers={
                        "Content-Type": "application/x-www-form-urlencoded"
                    }) as response:
                return response.status

    async def test_login_writes_credentials(self):
        captured = {}

        def open_url(url):
            captured["url"] = url
            parsed = urllib.parse.urlsplit(url)
            query = dict(urllib.parse.parse_qsl(parsed.query))
            port = urllib.parse.urlsplit(query["redirect_uri"]).port
            captured["port"] = port
            return True

        auth = self.make_auth(open_url=open_url)
        task = asyncio.ensure_future(auth.login("pyrool test"))
        # wait until the browser-opener ran, then complete the callback
        for _ in range(100):
            if "port" in captured:
                break
            await asyncio.sleep(0.05)
        self.assertIn("port", captured, "login never opened the browser")
        status = await self._post_callback(captured["port"], {
            "state": urllib.parse.parse_qs(
                urllib.parse.urlsplit(captured["url"]).query)["state"][0],
            "id_token": "access-123",
            "refresh_token": "refresh-123",
            "rool_token": "rool-123",
            "expires_in": "3600",
        })
        self.assertEqual(status, 200)
        await asyncio.wait_for(task, 5)
        self.assertIn("app_name=pyrool+test", captured["url"])
        self.assertIn("state=", captured["url"])
        self.assertTrue(auth.is_authenticated())
        tokens = await auth.get_tokens()
        self.assertEqual(tokens["accessToken"], "access-123")
        self.assertEqual(tokens["roolToken"], "rool-123")

    async def test_login_no_browser_fails_fast(self):
        """webbrowser.open() returning False must abort login immediately
        with instructions, not silently wait out the full 5-minute timeout."""
        auth = self.make_auth(open_url=lambda url: False)
        with self.assertRaises(pyrool.auth.NoBrowserError) as caught:
            await asyncio.wait_for(auth.login("pyrool test"), 5)
        message = str(caught.exception)
        self.assertIn("No browser could be opened", message)
        self.assertIn("PYROOL_CREDENTIALS", message)
        self.assertIn(str(auth.credentials_path), message)

    async def test_login_opener_returning_none_still_waits(self):
        """Injected test openers may return None (not a bool); only an
        explicit False means 'no browser'."""
        auth = self.make_auth(open_url=lambda url: None)
        task = asyncio.ensure_future(auth.login("pyrool test"))
        await asyncio.sleep(0.2)
        self.assertFalse(task.done(), "login aborted on a None opener return")
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    async def test_credentials_path_env_override(self):
        """PYROOL_CREDENTIALS points NodeAuth at a transferred credentials
        file (headless hosts)."""
        override = Path(self.tmp.name) / "transferred-credentials.json"
        with unittest.mock.patch.dict(
                os.environ, {"PYROOL_CREDENTIALS": str(override)}):
            auth = NodeAuth({"auth_url": "https://rool.dev/auth"})
            self.assertEqual(auth.credentials_path, override)
        # an explicit config path still wins over the env var
        with unittest.mock.patch.dict(
                os.environ, {"PYROOL_CREDENTIALS": str(override)}):
            auth = NodeAuth({"auth_url": "https://rool.dev/auth",
                             "credentials_path": self.creds})
            self.assertEqual(auth.credentials_path, Path(self.creds))

    async def test_login_state_mismatch_rejected(self):
        captured = {}

        def open_url(url):
            captured["url"] = url
            query = dict(urllib.parse.parse_qsl(
                urllib.parse.urlsplit(url).query))
            captured["port"] = urllib.parse.urlsplit(
                query["redirect_uri"]).port
            return True

        auth = self.make_auth(open_url=open_url)
        task = asyncio.ensure_future(auth.login("pyrool test"))
        for _ in range(100):
            if "port" in captured:
                break
            await asyncio.sleep(0.05)
        status = await self._post_callback(captured["port"], {
            "state": "wrong-state",
            "id_token": "x", "refresh_token": "y", "expires_in": "60",
        })
        self.assertEqual(status, 400)  # expected rejection
        with self.assertRaises(RuntimeError):
            await asyncio.wait_for(task, 5)
        self.assertFalse(auth.is_authenticated())


class TestClient(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = await FakeAPI(self.handler).start()

    async def asyncTearDown(self):
        await self.fake.stop()

    async def handler(self, req):
        self.behavior = getattr(self, "behavior", {})
        self.behavior.setdefault("calls", []).append({
            "path": req["path"],
            "authorization": req["headers"].get("authorization"),
            "rool": req["headers"].get("x-rool-token"),
            "sdk": req["headers"].get("x-rool-sdk-name"),
            "accept": req["headers"].get("accept"),
            "app": req["headers"].get("x-rool-app-name"),
        })
        if self.behavior.get("problem"):
            problem = self.behavior["problem"]
            return problem["status"], {}, json.dumps(problem["body"]).encode()
        if self.behavior.get("route_change_first") and \
                len(self.behavior["calls"]) == 1:
            return 421, {"Rool-Machine-Route-Changed": "1"}, b""
        return 200, {}, json.dumps(self.behavior.get("body", {})).encode()

    def make_client(self):
        return RoolClient(
            get_tokens=lambda: {"accessToken": "tok-1", "roolToken": "rool-1"},
            api_url=f"http://127.0.0.1:{self.fake.port}",
            app_name="pyrool-test",
        )

    async def test_headers_and_result(self):
        self.behavior = {"body": {"machines": [{"id": "m1", "name": "X"}]}}
        client = self.make_client()
        try:
            data = await client.list_machines()
        finally:
            await client.close()
        self.assertEqual(data["machines"][0]["id"], "m1")
        call = self.behavior["calls"][0]
        self.assertEqual(call["authorization"], "Bearer tok-1")
        self.assertEqual(call["rool"], "rool-1")
        self.assertEqual(call["sdk"], "pyrool")
        self.assertEqual(call["accept"], "application/json")
        self.assertEqual(call["app"], "pyrool-test")

    async def test_problem_raises(self):
        self.behavior = {"problem": {
            "status": 403,
            "body": {"type": "about:blank", "title": "Forbidden",
                     "status": 403, "code": "not_allowed", "detail": "nope"},
        }}
        client = self.make_client()
        try:
            with self.assertRaises(RoolProblem) as caught:
                await client.list_machines()
        finally:
            await client.close()
        self.assertEqual(caught.exception.code, "not_allowed")
        self.assertEqual(caught.exception.status, 403)

    async def test_problem_code_renaming(self):
        self.behavior = {"problem": {
            "status": 403,
            "body": {"status": 403, "code": "account_suspended", "detail": "d"},
        }}
        client = self.make_client()
        try:
            with self.assertRaises(RoolProblem) as caught:
                await client.list_machines()
        finally:
            await client.close()
        self.assertEqual(caught.exception.code, "user_suspended")

    async def test_route_change_retry(self):
        self.behavior = {"route_change_first": True, "body": {"machines": []}}
        client = self.make_client()
        try:
            data = await client.list_machines()
        finally:
            await client.close()
        self.assertEqual(data, {"machines": []})
        self.assertEqual(len(self.behavior["calls"]), 2)

    async def test_async_get_tokens_supported(self):
        calls = []

        async def get_tokens():
            calls.append(1)
            return {"accessToken": "tok-a"}

        client = RoolClient(get_tokens=get_tokens,
                            api_url=f"http://127.0.0.1:{self.fake.port}",
                            app_name="test")
        try:
            await client.get_user() if False else await client.list_machines()
        finally:
            await client.close()
        self.assertEqual(self.behavior["calls"][0]["authorization"],
                         "Bearer tok-a")
        self.assertTrue(calls)  # the async get_tokens was consulted


if __name__ == "__main__":
    unittest.main()
