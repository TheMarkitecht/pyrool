"""Tests for the machine WebDAV-credentials API (machine.js port).

Offline: fake asyncio HTTP server asserting request construction,
secret handling at create, and revoke. Live: TestLiveWebdavCredentials
in test_live.py creates a real credential, roundtrips the DAV endpoint
with it, and revokes it (needs PYROOL_LIVE=1 only).
"""

import json
import unittest

try:
    from tests.fake_server import FakeAPI, client_for
except ImportError:
    from fake_server import FakeAPI, client_for

METADATA = {"id": "wc1", "userId": "u1", "name": "test",
            "url": "https://api.rool.dev/v2/machines/m1/dav/",
            "username": "wc1-user", "createdAt": "2026-12-04T00:00:00Z",
            "lastUsedAt": None}
CREATED = {**METADATA, "password": "sekrit"}


class TestWebdavCredentials(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []

        async def handler(req):
            self.requests.append((req["method"], req["path"],
                                  req.get("body")))
            if req["path"].endswith("/webdav-credentials"):
                if req["method"] == "GET":
                    return 200, {}, json.dumps(
                        {"credentials": [METADATA]}).encode()
                if req["method"] == "POST":
                    return 201, {}, json.dumps(CREATED).encode()
            elif "/webdav-credentials/" in req["path"]:
                if req["method"] == "DELETE":
                    return 204, {}, b""
            return 404, {}, b'{"problem":"not_found"}'

        self.fake = await FakeAPI(handler).start()
        self.client = client_for(self.fake)
        self.machine = self.client.machine("m1")

    async def asyncTearDown(self):
        await self.client.close()
        await self.fake.stop()

    async def test_list_hides_secrets(self):
        listed = await self.machine.webdav_credentials_list()
        self.assertEqual(listed, [METADATA])
        self.assertNotIn("password", listed[0])
        self.assertEqual(self.requests[0][0], "GET")
        self.assertEqual(self.requests[0][1], "/v2/machines/m1/webdav-credentials")

    async def test_create_returns_secret_once(self):
        created = await self.machine.webdav_credentials_create("test")
        self.assertEqual(created, CREATED)
        method, path, body = self.requests[0]
        self.assertEqual((method, path), ("POST",
                                          "/v2/machines/m1/webdav-credentials"))
        self.assertEqual(json.loads(body), {"name": "test"})

    async def test_revoke(self):
        await self.machine.webdav_credentials_revoke("wc1")
        method, path, _ = self.requests[0]
        self.assertEqual(method, "DELETE")
        self.assertEqual(path, "/v2/machines/m1/webdav-credentials/wc1")

    async def test_revoke_rejects_bad_id(self):
        with self.assertRaises(ValueError):
            await self.machine.webdav_credentials_revoke("bad/id")


if __name__ == "__main__":
    unittest.main()
