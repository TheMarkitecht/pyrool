"""Tests for pyrool.email_access (email-access.js port).

Offline: fake asyncio HTTP server asserting paths, methods and bodies,
plus a watch() flow driven by the real events poller.
Live: skipped unless PYROOL_LIVE=1.
"""

import asyncio
import json
import os
import unittest

try:
    from tests.fake_server import FakeAPI, client_for
except ImportError:
    from fake_server import FakeAPI, client_for

from pyrool.email_access import EmailAccess

ADDRESS = {"id": "ea1", "email": "friend@example.com",
           "createdAt": "2026-12-01T00:00:00Z", "confirmedAt": None,
           "expiresAt": "2026-12-08T00:00:00Z"}
LIST = {"addresses": [{"id": "ea1", "email": "friend@example.com",
                       "createdAt": "2026-12-01T00:00:00Z",
                       "confirmedAt": None, "expiresAt": None}]}


class TestEmailAccess(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.last_request = None
        routes = {
            ("GET", "/v2/me/email-access"): (200, LIST),
            ("POST", "/v2/me/email-access"): (200, ADDRESS),
            ("DELETE", "/v2/me/email-access/ea1"): (204, None),
        }

        async def handler(req):
            self.last_request = req
            for (method, prefix), (status, payload) in routes.items():
                if method == req["method"] and req["path"].startswith(prefix):
                    return status, {}, json.dumps(payload).encode() \
                        if payload is not None else b""
            return 404, {}, b'{"title": "not found"}'

        self.fake = await FakeAPI(handler).start()
        self.client = client_for(self.fake)
        self.access = EmailAccess(self.client)

    async def asyncTearDown(self):
        await self.client.close()
        await self.fake.stop()

    async def test_list(self):
        addresses = await self.access.list()
        self.assertEqual(len(addresses), 1)
        self.assertEqual(addresses[0]["id"], "ea1")
        self.assertIsNone(addresses[0]["confirmedAt"])
        self.assertEqual((self.last_request["method"], self.last_request["path"]),
                         ("GET", "/v2/me/email-access"))

    async def test_request_confirmation(self):
        address = await self.access.request_confirmation("friend@example.com")
        self.assertEqual(address["id"], "ea1")
        self.assertEqual((self.last_request["method"], self.last_request["path"]),
                         ("POST", "/v2/me/email-access"))
        self.assertEqual(json.loads(self.last_request["body"]),
                         {"email": "friend@example.com"})
        self.assertEqual(self.last_request["headers"]["content-type"],
                         "application/json")

    async def test_remove(self):
        await self.access.remove("ea1")
        self.assertEqual((self.last_request["method"], self.last_request["path"]),
                         ("DELETE", "/v2/me/email-access/ea1"))

    async def test_remove_encodes_id(self):
        await self.access.remove("a b")
        self.assertEqual(self.last_request["path"],
                         "/v2/me/email-access/a%20b")


class TestWatch(unittest.IsolatedAsyncioTestCase):
    """watch() driven by the real events poller against a fake server."""

    async def asyncSetUp(self):
        self.session = {"user": {"id": "u1"}, "syncToken": "w1",
                        "machines": []}
        self.addresses_v1 = [{"id": "ea1", "email": "a@example.com",
                              "createdAt": "c", "confirmedAt": None,
                              "expiresAt": None}]
        self.addresses_v2 = [{"id": "ea1", "email": "a@example.com",
                              "createdAt": "c", "confirmedAt": "x",
                              "expiresAt": None}]
        self.poll_count = 0
        self.fake = await FakeAPI(self.handler).start()
        self.client = client_for(self.fake)
        self.access = EmailAccess(self.client)

    async def asyncTearDown(self):
        await self.client.close()
        await self.fake.stop()

    async def handler(self, req):
        if req["path"].startswith("/v2/session"):
            return 200, {}, json.dumps(self.session).encode()
        if req["path"].startswith("/v2/events?"):
            self.poll_count += 1
            if self.poll_count == 1:
                return 200, {}, json.dumps({
                    "syncToken": "w2",
                    "events": [{"type": "email_access_changed",
                                "timestamp": 1}]}).encode()
            await asyncio.sleep(0.2)
            return 200, {}, json.dumps(
                {"syncToken": "w2", "events": []}).encode()
        if req["path"].startswith("/v2/me/email-access"):
            payload = (self.addresses_v1 if self.poll_count == 0
                       else self.addresses_v2)
            return 200, {}, json.dumps({"addresses": payload}).encode()
        return 404, {}, b'{"title": "nf"}'

    async def test_watch_delivers_loading_then_updates_on_event(self):
        views = []
        got_final = asyncio.Event()

        def listener(view):
            views.append(view)
            if view["addresses"] and view["addresses"][0].get("confirmedAt"):
                got_final.set()

        task_before_unwatch = self.client.events._task
        unwatch = await self.access.watch(listener)
        try:
            # first synchronous deliveries: loading=True, then loaded v1
            self.assertFalse(views[0]["addresses"])
            self.assertTrue(views[0]["loading"])
            self.assertTrue(views[1]["addresses"])
            self.assertFalse(views[1]["loading"])
            # the event triggers a refresh that sees v2
            await asyncio.wait_for(got_final.wait(), 10)
            self.assertEqual(views[-1]["addresses"], self.addresses_v2)
            self.assertIsNone(views[-1]["error"])
        finally:
            poll_task = task_before_unwatch or self.client.events._task
            unwatch()
        if poll_task is not None:
            await asyncio.wait({poll_task}, timeout=2)
            self.assertTrue(poll_task.done())


@unittest.skipUnless(os.environ.get("PYROOL_LIVE") == "1",
                     "live tests need PYROOL_LIVE=1")
class TestLive(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from pyrool import NodeAuth
        from pyrool.client import RoolClient
        auth = NodeAuth()
        if not auth.is_authenticated():
            await auth.login("pyrool tests")
        self.client = RoolClient(get_tokens=auth.get_tokens,
                                 app_name="pyrool tests")
        self.access = EmailAccess(self.client)

    async def asyncTearDown(self):
        await self.client.close()

    async def test_list_returns_addresses(self):
        addresses = await self.access.list()
        self.assertIsInstance(addresses, list)
        for address in addresses:
            self.assertIn("id", address)
            self.assertIn("email", address)
            self.assertIn("confirmedAt", address)
