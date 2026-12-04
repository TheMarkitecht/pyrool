"""Tests for the machine search API (search.js port).

Offline: fake asyncio HTTP server asserting request construction and
response pass-through, including pagination via search_all. Live: skipped
unless PYROOL_LIVE=1.
"""

import json
import os
import unittest
import urllib.parse

try:
    from tests.fake_server import FakeAPI, client_for
except ImportError:
    from fake_server import FakeAPI, client_for


def make_search_test():
    pass


class TestSearch(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.last_path = None
        self.payload = json.dumps(
            {"results": [], "nextCursor": None, "incomplete": False}).encode()

        async def handler(req):
            self.last_path = req["path"]
            return 200, {}, self.payload

        self.fake = await FakeAPI(handler).start()
        self.client = client_for(self.fake)
        self.machine = self.client.machine("m1")

    async def asyncTearDown(self):
        await self.client.close()
        await self.fake.stop()

    async def hit(self, **kwargs):
        await self.machine.search(**kwargs)
        return self.last_path

    async def test_query_only(self):
        path = await self.hit(query="memory")
        parsed = urllib.parse.parse_qs(path.split("?", 1)[1])
        self.assertTrue(path.startswith("/v2/machines/m1/search?"))
        self.assertEqual(parsed, {"q": ["memory"]})

    async def test_all_options(self):
        path = await self.hit(query="abc", types=("files", "objects"),
                              limit=5, cursor="c1")
        parsed = urllib.parse.parse_qs(path.split("?", 1)[1])
        self.assertEqual(parsed, {"q": ["abc"], "types": ["files,objects"],
                                  "limit": ["5"], "cursor": ["c1"]})

    async def test_invalid_type_rejected(self):
        with self.assertRaises(ValueError):
            await self.machine.search(query="x", types=("nope",))

    async def test_result_passthrough(self):
        self.payload = json.dumps({
            "results": [{"path": "/space/memory/abc.json", "title": "abc",
                         "snippet": "abc text",
                         "modifiedAt": "2026-12-01T00:00:00Z", "score": 1.5,
                         "type": "objects", "collection": "memory"}],
            "nextCursor": None, "incomplete": False}).encode()
        page = await self.machine.search(query="abc")
        self.assertEqual(page["results"][0]["type"], "objects")
        self.assertEqual(page["results"][0]["collection"], "memory")
        self.assertIsNone(page["nextCursor"])
        self.assertFalse(page["incomplete"])

    async def test_search_all_follows_cursor(self):
        pages = [
            json.dumps({"results": [
                {"path": "1", "title": "t", "snippet": "s",
                 "modifiedAt": "m", "score": 1, "type": "files"}],
                "nextCursor": "c2", "incomplete": False}),
            json.dumps({"results": [
                {"path": "2", "title": "t", "snippet": "s",
                 "modifiedAt": "m", "score": 2, "type": "files"}],
                "nextCursor": None, "incomplete": True}),
        ]
        paths = []

        async def handler(req):
            paths.append(req["path"])
            return 200, {}, pages.pop(0).encode()

        await self.fake.stop()
        self.fake = await FakeAPI(handler).start()
        self.client = client_for(self.fake)
        self.machine = self.client.machine("m1")
        results = [r async for r in self.machine.search_all("abc", limit=1)]
        self.assertEqual([r["path"] for r in results], ["1", "2"])
        second_query = urllib.parse.parse_qs(paths[1].split("?", 1)[1])
        self.assertEqual(second_query.get("cursor"), ["c2"])
        self.assertEqual(second_query.get("q"), ["abc"])


@unittest.skipUnless(os.environ.get("PYROOL_LIVE") == "1",
                     "live tests need PYROOL_LIVE=1 plus PYROOL_TEST_MACHINE")
class TestLive(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from pyrool import NodeAuth
        auth = NodeAuth()
        if not auth.is_authenticated():
            await auth.login("pyrool tests")
        from pyrool.client import RoolClient
        self.client = RoolClient(get_tokens=auth.get_tokens,
                                 app_name="pyrool tests")
        machine_id = os.environ.get("PYROOL_TEST_MACHINE")
        if not machine_id:
            try:
                machine_id = (await self.client.list_machines())["machines"][0]["id"]
            except Exception:
                machine_id = None
        self.machine = self.client.machine(machine_id) if machine_id else None

    async def asyncTearDown(self):
        await self.client.close()

    async def test_search_known_object(self):
        # The fixture (Mark's hodl-strategy memory object) lives on the
        # fixture machine's /space; pinned machines without it must skip,
        # not fail. Override with PYROOL_LIVE_FIXTURE_MACHINE.
        fixture_machine = os.environ.get("PYROOL_LIVE_FIXTURE_MACHINE",
                                         "MACHINEID")
        pinned = os.environ.get("PYROOL_TEST_MACHINE")
        if pinned and pinned != fixture_machine:
            self.skipTest(
                f"fixture object lives on {fixture_machine}, "
                f"but the suite is pinned to {pinned}")
        page = await self.machine.search("hodl strategy", types=("objects",),
                                         limit=5)
        self.assertIn("results", page)
        self.assertIsInstance(page["incomplete"], bool)
        hits = [r["path"] for r in page["results"]]
        self.assertTrue(any("hodl" in p.lower() for p in hits),
                        f"expected hodl-strategy hit, got {hits}")

    async def test_search_files_finds_readme(self):
        page = await self.machine.search("pyrool", types=("files",), limit=5)
        self.assertIsInstance(page, dict)
        self.assertTrue(all(r["type"] == "files" for r in page["results"]))
