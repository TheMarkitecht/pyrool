"""Live tests for the SDK-faithful files/structured surface.

machine.files and machine.collections/machine.objects run on the OAuth
transport against the machine-scoped DAV endpoint; these tests exercise
them against the real API, placing and removing their own fixtures
(like test_search.py). Gated by PYROOL_LIVE=1.
"""

import os
import unittest

from pyrool import NodeAuth, RoolClient

LIVE = os.environ.get("PYROOL_LIVE") == "1"


@unittest.skipUnless(LIVE, "set PYROOL_LIVE=1 to run live API tests")
class TestLiveFiles(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        auth = NodeAuth()
        if not auth.is_authenticated():
            await auth.login("pyrool live tests")
        self.client = RoolClient(get_tokens=auth.get_tokens,
                                 app_name="pyrool-tests")
        machine_id = os.environ.get("PYROOL_TEST_MACHINE")
        if not machine_id:
            machines = await self.client.list_machines()
            rows = (machines.get("machines", machines)
                    if isinstance(machines, dict) else machines)
            machine_id = rows[0]["id"]
        self.machine = self.client.machine(machine_id)
        import time
        self.tag = f"pyroollive{int(time.time() * 1000) % 10 ** 10}"
        self.collection = self.tag

    async def asyncTearDown(self):
        for cleanup in (self._cleanup_structured, self._cleanup_file):
            try:
                await cleanup()
            except Exception:
                pass
        await self.client.close()

    async def _cleanup_structured(self):
        self.machine.unwatch()
        try:
            await self.machine.collections.remove(self.collection)
        except Exception:
            pass

    async def _cleanup_file(self):
        try:
            await self.machine.files.delete(f"/rool-drive/{self.tag}.txt")
        except Exception:
            pass

    async def test_files_write_read_list_watch(self):
        files = self.machine.files
        opts = await files.options()
        self.assertTrue(opts["synchronizes"])

        path = f"/rool-drive/{self.tag}.txt"
        written = await files.write(path, f"payload {self.tag}",
                                    {"content_type": "text/plain",
                                     "create_parents": True})
        self.assertEqual(written["path"], path)
        self.assertTrue(written["etag"])

        response = await files.read(path)
        self.assertEqual(response["status"], 200)
        self.assertEqual(response["body"].decode(), f"payload {self.tag}")

        stat = await files.stat(path)
        self.assertEqual(stat["etag"], written["etag"])
        self.assertEqual(stat["kind"], "file")

        listing = await files.list("/rool-drive")
        self.assertIn(path, [e["path"] for e in listing])

        usage = await files.get_storage_usage()
        self.assertGreaterEqual(usage["usedBytes"], 0)

        import asyncio
        changes = []
        files.tree.subscribe(changes.append)
        await files.watch()
        try:
            # the watcher's initial sync must include the file we wrote
            # (list() is non-recursive like the TS SDK; ask the tree directly)
            self.assertIsNotNone(files.tree.get(path))
            self.assertIn(path,
                          [e["path"] for e in
                           files.tree.list("/rool-drive", recursive=True)])
            await files.write(path, f"payload2 {self.tag}",
                              {"content_type": "text/plain"})
            for _ in range(150):
                # ignore the initial-sync event (reset: true, TS reconcile)
                if any(path in c.get("changed", [])
                       for c in changes if not c.get("reset")):
                    break
                await asyncio.sleep(0.2)
            self.assertTrue(any(path in c.get("changed", [])
                                for c in changes if not c.get("reset")),
                            f"no incremental change event observed: {changes}")
            self.assertEqual(files.tree.etag(path),
                             (await files.stat(path))["etag"])
        finally:
            self.machine.unwatch()
        await files.delete(path)

    async def test_structured_collections_and_objects(self):
        import asyncio
        machine = self.machine
        # listObjects reads the tree (TS-faithful), so watch like real users
        changes = []
        machine.files.tree.subscribe(changes.append)
        await machine.files.watch()

        schema = {"fields": [
            {"name": "text", "type": {"kind": "string"}}]}
        created = await machine.collections.create(self.collection, schema)
        self.assertEqual(created["name"], self.collection)
        self.assertEqual(created["definition"], schema)

        collections = await machine.collections.list()
        names = [c["name"] for c in collections]
        self.assertIn(self.collection, names)

        object_path = f"/space/{self.collection}/probe.json"
        obj = await machine.objects.create(
            object_path, {"text": f"needle {self.tag}"})
        self.assertEqual(obj["body"]["text"], f"needle {self.tag}")

        # the tree learns of the object via the incremental sync event
        for _ in range(175):
            if any(object_path in c.get("changed", [])
                   for c in changes if not c.get("reset")):
                break
            await asyncio.sleep(0.2)
        self.assertIsNotNone(machine.files.tree.get(object_path),
                             "object never reached the watch tree")

        fetched = await machine.objects.get(object_path)
        self.assertEqual(fetched["body"]["text"], f"needle {self.tag}")

        patched = await machine.objects.patch(
            object_path, {"text": "patched", "extra": None})
        self.assertEqual(patched["body"]["text"], "patched")

        paths = await machine.objects.list(
            {"collection": self.collection})
        self.assertIn(object_path, paths)

        await machine.objects.remove(object_path)
        self.assertIsNone(await machine.objects.get(object_path))

        await machine.collections.remove(self.collection)
        remaining = [c["name"] for c in
                     await machine.collections.list()]
        self.assertNotIn(self.collection, remaining)


if __name__ == "__main__":
    unittest.main()
