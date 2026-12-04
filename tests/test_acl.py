"""Tests for pyrool.acl (GET /v2/acl, port of acl.js get()).

Offline: fake HTTP server asserting method/path and document
pass-through. Live: skipped unless PYROOL_LIVE=1.
"""

import json
import os
import unittest

try:
    from tests.fake_server import FakeAPI, client_for
except ImportError:
    from fake_server import FakeAPI, client_for

ACL_DOC = {
    "version": 1,
    "actions": {"accounts.create": True},
    "accounts": {
        "acc-1": {"actions": {"account.read": True,
                              "account.billing.write": False}},
    },
    "machines": {
        "machineid": {"actions": {"machine.read": True,
                               "machine.exec": True,
                               "machine.files.write": True}},
    },
}


class TestAcl(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.last_request = None

        async def handler(req):
            self.last_request = req
            if req["method"] == "GET" and req["path"] == "/v2/acl":
                return 200, {}, json.dumps(ACL_DOC).encode()
            return 404, {}, b'{"title": "not found"}'

        self.fake = await FakeAPI(handler).start()
        self.client = client_for(self.fake)

    async def asyncTearDown(self):
        await self.client.close()
        await self.fake.stop()

    async def test_get_hits_v2_acl_and_returns_document(self):
        acl = await self.client.acl.get()
        self.assertEqual(acl, ACL_DOC)
        self.assertEqual(acl["version"], 1)
        self.assertTrue(acl["machines"]["machineid"]["actions"]["machine.exec"])
        self.assertFalse(
            acl["accounts"]["acc-1"]["actions"]["account.billing.write"])
        self.assertEqual((self.last_request["method"], self.last_request["path"]),
                         ("GET", "/v2/acl"))

    async def test_get_sends_no_body(self):
        await self.client.acl.get()
        self.assertIn(self.last_request["body"], (None, b""))

    async def test_get_live(self):
        """Live-gated: the real capability matrix of the signed-in session."""
        if not os.environ.get("PYROOL_LIVE"):
            self.skipTest("PYROOL_LIVE not set")
        acl = await self.client.acl.get()
        self.assertEqual(acl["version"], 1)
        self.assertIsInstance(acl["actions"], dict)
        self.assertIsInstance(acl["accounts"], dict)
        self.assertIsInstance(acl["machines"], dict)
