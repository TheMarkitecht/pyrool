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

try:
    from tests._live import live_client, resolve_machine_id
except ImportError:  # discover -s tests puts tests/ on sys.path
    from _live import live_client, resolve_machine_id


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
    """Search live tests against fixtures the test itself places on the
    pinned machine - a unique /space object and a unique /rool-drive
    file - so no external fixture content is required.

    Fixtures are written through the machine-scoped DAV endpoint with
    the OAuth session (the same path the TS SDK's structured.js uses;
    Rool-Create-Parents makes the collection). No PYROOL_DRIVE_* setup
    and no WebDAV credential. Everything created is removed again."""

    TAG_PREFIX = "pyroolsearch"

    async def asyncSetUp(self):
        import time
        from pyrool import NodeAuth
        auth = NodeAuth()
        if not auth.is_authenticated():
            await auth.login("pyrool tests")
        from pyrool.client import RoolClient
        self.client = RoolClient(get_tokens=auth.get_tokens,
                                 app_name="pyrool tests")
        try:
            machine_id = await resolve_machine_id(self.client)
        except RuntimeError:
            self.skipTest("no machine available")
        self.machine = self.client.machine(machine_id)
        self.base = f"/v2/machines/{machine_id}/dav"
        self.create_parents = {"Rool-Create-Parents": "1"}
        self.tag = f"{self.TAG_PREFIX}{int(time.time() * 1000) % 10 ** 10}"
        self.collection = self.tag  # collection names must start lowercase

        status, _, payload = await self.client.request(
            f"{self.base}/space/{self.collection}/.schema.json", "PUT",
            {"fields": [{"name": "text", "type": {"kind": "string"}}]},
            extra_headers=self.create_parents)
        if status not in (200, 201):
            await self.client.close()
            self.skipTest(f"cannot create fixture collection on "
                          f"{machine_id} (HTTP {status})")
        status, _, _ = await self.client.request(
            f"{self.base}/space/{self.collection}/probe.json", "PUT",
            {"text": f"needle {self.tag} hay"},
            extra_headers=self.create_parents)
        if status not in (200, 201):
            await self.client.close()
            self.skipTest(f"cannot create fixture object (HTTP {status})")
        status, _, _ = await self.client.request(
            f"{self.base}/rool-drive/{self.tag}.txt", "PUT",
            {"placeholder": f"needle {self.tag} hay"},
            extra_headers=self.create_parents)
        if status not in (200, 201):
            await self.client.close()
            self.skipTest(f"cannot create fixture file (HTTP {status})")

    async def asyncTearDown(self):
        try:
            for sub in ("probe.json", ".schema.json"):
                try:
                    await self.client.request(
                        f"{self.base}/space/{self.collection}/{sub}",
                        "DELETE")
                except Exception:
                    pass
            try:
                await self.client.request(
                    f"{self.base}/rool-drive/{self.tag}.txt", "DELETE")
            except Exception:
                pass
        finally:
            await self.client.close()

    async def _hit_paths(self, query, types, limit=10):
        page = await self.machine.search(query, types=types, limit=limit)
        self.assertIn("results", page)
        self.assertIsInstance(page["incomplete"], bool)
        return [r["path"] for r in page["results"]]

    async def test_search_finds_placed_object(self):
        hits = await self._hit_paths(self.tag, ("objects",))
        self.assertTrue(
            any(self.collection in p for p in hits),
            f"expected the placed object in {hits}")

    async def test_search_finds_placed_file(self):
        hits = await self._hit_paths(self.tag, ("files",))
        self.assertTrue(
            any(self.tag in p for p in hits),
            f"expected the placed file in {hits}")

    async def test_search_type_filter_respected(self):
        object_hits = await self._hit_paths(self.tag, ("objects",))
        file_hits = await self._hit_paths(self.tag, ("files",))
        self.assertTrue(object_hits, "object fixture not indexed")
        self.assertTrue(file_hits, "file fixture not indexed")
        self.assertTrue(all("/space/" in p for p in object_hits),
                        f"objects search returned non-objects: {object_hits}")
        self.assertTrue(all("/rool-drive/" in p for p in file_hits),
                        f"files search returned non-files: {file_hits}")


if __name__ == "__main__":
    unittest.main()
