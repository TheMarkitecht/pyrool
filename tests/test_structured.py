"""Tests for pyrool.structured (/space collections & objects port).

Offline: pure-function tests only (path parsing, JSON handling, patch
merge, PROPFIND parsing against canned XML) — no fake DAV server, per the
owner rule that drive semantics are verified only against the real
endpoint.
Live (PYROOL_LIVE=1): full roundtrip against the machine-scoped DAV
endpoint (PYROOL_TEST_MACHINE pinned, or PYROOL_DRIVE_BASE given).
"""

import os
import unittest

from pyrool import structured
from pyrool.structured import (
    Structured, apply_patch, collection_from_file, collection_name_from_schema_path,
    is_object_path, machine_path_from_href, parse_json_object, parse_object_path,
    parse_propfind, require_object_path, serialize_json_object,
    validate_collection_name,
)


class TestPaths(unittest.TestCase):
    def test_valid_collection_names(self):
        for name in ("memory", "a1-b_c", "Tasks"):
            validate_collection_name(name)

    def test_invalid_collection_names(self):
        for name in ("", "1abc", "has space", "a/b", "a.b"):
            with self.assertRaises(ValueError):
                validate_collection_name(name)

    def test_schema_path_roundtrip(self):
        self.assertEqual(structured.schema_path("memory"),
                         "/space/memory/.schema.json")
        self.assertEqual(
            collection_name_from_schema_path("/space/memory/.schema.json"),
            "memory")
        self.assertIsNone(
            collection_name_from_schema_path("/space/memory/x.json"))
        self.assertIsNone(collection_name_from_schema_path("/rool-drive/x"))

    def test_object_paths(self):
        self.assertTrue(is_object_path("/space/memory/note-1.json"))
        self.assertFalse(is_object_path("/space/memory/note-1"))
        self.assertFalse(is_object_path("/space/memory/.schema.json"))
        self.assertFalse(is_object_path("/rool-drive/x.json"))
        self.assertEqual(parse_object_path("/space/a/b1.json"),
                         {"collection": "a", "basename": "b1"})
        with self.assertRaises(ValueError):
            require_object_path("/rool-drive/x.json")

    def test_collection_path(self):
        self.assertEqual(structured.collection_path("memory"),
                         "/space/memory")
        with self.assertRaises(ValueError):
            structured.collection_path("bad name")


class TestJson(unittest.TestCase):
    def test_serialize_rejects_non_objects(self):
        for bad in (None, 5, "x", [], [1, 2]):
            with self.assertRaises(ValueError):
                serialize_json_object(bad, "X")

    def test_parse_rejects_non_objects(self):
        for raw in (b"null", b"[1]", b'"x"', b"not json"):
            with self.assertRaises(ValueError):
                parse_json_object(raw, "X")

    def test_parse_ok(self):
        self.assertEqual(parse_json_object(b'{"a": 1}', "X"), {"a": 1})

    def test_apply_patch(self):
        body = {"a": 1, "b": 2}
        self.assertEqual(apply_patch(body, {"a": 9, "b": None, "c": 3}),
                         {"a": 9, "c": 3})
        self.assertEqual(apply_patch({}, {"x": None}), {})


class TestCollectionFromFile(unittest.TestCase):
    def test_ok(self):
        c = collection_from_file({"path": "/space/memory/.schema.json",
                                  "etag": '"e1"',
                                  "body": b'{"fields": []}'})
        self.assertEqual(c["name"], "memory")
        self.assertEqual(c["path"], "/space/memory")
        self.assertEqual(c["etag"], '"e1"')
        self.assertEqual(c["definition"], {"fields": []})

    def test_bad_path_rejected(self):
        with self.assertRaises(ValueError):
            collection_from_file({"path": "/rool-drive/.schema.json",
                                  "etag": '"e"', "body": b"{}"})


SAMPLE_MULTISTATUS = """<?xml version="1.0" encoding="utf-8"?>
<D:multistatus xmlns:D="DAV:">
 <D:response>
  <D:href>/v2/machines/m1/dav/space/</D:href>
  <D:propstat><D:prop>
   <D:displayname>space</D:displayname>
   <D:getetag>"dir-1"</D:getetag>
   <D:creationdate>2026-01-01T00:00:00Z</D:creationdate>
   <D:getlastmodified>Wed, 01 Jan 2026 00:00:00 GMT</D:getlastmodified>
   <D:resourcetype><D:collection/></D:resourcetype>
   <D:getcontentlength>0</D:getcontentlength>
   <D:getcontenttype>httpd/unix-directory</D:getcontenttype>
  </D:prop></D:propstat>
 </D:response>
 <D:response>
  <D:href>/v2/machines/m1/dav/space/memory/.schema.json</D:href>
  <D:propstat><D:prop>
   <D:displayname>.schema.json</D:displayname>
   <D:getetag>&quot;etag-2&quot;</D:getetag>
   <D:creationdate>2026-01-01T00:00:00Z</D:creationdate>
   <D:getlastmodified>Wed, 01 Jan 2026 00:00:00 GMT</D:getlastmodified>
   <D:resourcetype/>
   <D:getcontentlength>42</D:getcontentlength>
   <D:getcontenttype>application/json</D:getcontenttype>
  </D:prop></D:propstat>
 </D:response>
 <D:response>
  <D:href>/v2/machines/m1/dav/rool-drive/space%20test/a%20b.json</D:href>
  <D:propstat><D:prop>
   <D:displayname>a b.json</D:displayname>
   <D:getetag>"e3"</D:getetag>
   <D:creationdate>2026-01-01T00:00:00Z</D:creationdate>
   <D:getlastmodified>Wed, 01 Jan 2026 00:00:00 GMT</D:getlastmodified>
   <D:resourcetype/>
   <D:getcontentlength>7</D:getcontentlength>
   <D:getcontenttype>application/json</D:getcontenttype>
  </D:prop></D:propstat>
 </D:response>
</D:multistatus>"""


class TestParsePropfind(unittest.TestCase):
    def test_entries(self):
        entries = parse_propfind(SAMPLE_MULTISTATUS, "m1")
        self.assertEqual(len(entries), 3)
        self.assertEqual(entries[0]["path"], "/space")
        self.assertEqual(entries[0]["kind"], "directory")
        self.assertEqual(entries[1]["path"], "/space/memory/.schema.json")
        self.assertEqual(entries[1]["kind"], "file")
        self.assertEqual(entries[1]["size"], 42)
        self.assertEqual(entries[1]["contentType"], "application/json")
        self.assertEqual(entries[2]["path"], "/rool-drive/space test/a b.json")

    def test_bare_href_extension(self):
        # machine-scoped hrefs are skipped when machine_id is None; bare
        # drive paths are accepted (documented extension)
        entries = parse_propfind(SAMPLE_MULTISTATUS, None)
        self.assertEqual(entries, [])
        bare = parse_propfind(
            '<D:multistatus xmlns:D="DAV:"><D:response>'
            '<D:href>/rool-drive/x.json</D:href><D:propstat><D:prop>'
            '<D:displayname>x.json</D:displayname>'
            '<D:getetag>"e"</D:getetag>'
            '<D:creationdate>2026-01-01T00:00:00Z</D:creationdate>'
            '<D:getlastmodified>Wed, 01 Jan 2026 00:00:00 GMT</D:getlastmodified>'
            '<D:resourcetype/><D:getcontentlength>1</D:getcontentlength>'
            '<D:getcontenttype>application/json</D:getcontenttype>'
            '</D:prop></D:propstat></D:response></D:multistatus>', None)
        self.assertEqual(len(bare), 1)
        self.assertEqual(bare[0]["path"], "/rool-drive/x.json")

    def test_machine_prefix_mismatch_ignored(self):
        entries = parse_propfind(SAMPLE_MULTISTATUS, "other-machine")
        self.assertEqual(entries, [])


class TestMachinePathFromHref(unittest.TestCase):
    def test_machine_scoped(self):
        self.assertEqual(
            machine_path_from_href("/v2/machines/m1/dav/space/a/b.json", "m1"),
            "/space/a/b.json")

    def test_bare(self):
        self.assertEqual(machine_path_from_href("/space/a/b.json", None),
                         "/space/a/b.json")

    def test_rejects_outside(self):
        with self.assertRaises(ValueError):
            machine_path_from_href("/v2/machines/m1/dav/other/x", "m1")
        with self.assertRaises(ValueError):
            machine_path_from_href("/etc/passwd", None)

    def test_root_returns_none(self):
        self.assertIsNone(machine_path_from_href("/v2/machines/m1/dav/", "m1"))


@unittest.skipUnless(
    os.environ.get("PYROOL_LIVE") == "1"
    and os.environ.get("PYROOL_DRIVE_CREDENTIAL")
    and (os.environ.get("PYROOL_DRIVE_BASE")
         or os.environ.get("PYROOL_TEST_MACHINE")),
    "live tests need PYROOL_LIVE=1, PYROOL_DRIVE_CREDENTIAL, and "
    "PYROOL_DRIVE_BASE or PYROOL_TEST_MACHINE (the endpoint is derived "
    "from the machine id when PYROOL_DRIVE_BASE is absent)")
class TestLive(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        from pyrool.files import DriveConfig
        machine_id = os.environ.get("PYROOL_TEST_MACHINE", "")
        base = os.environ.get("PYROOL_DRIVE_BASE")
        if not base:
            base = ("https://api.rool.dev/v2/machines/"
                    f"{machine_id}/dav/")
        elif machine_id and machine_id not in base:
            raise AssertionError(
                f"PYROOL_DRIVE_BASE {base} does not match pinned machine "
                f"{machine_id} - ids are case-sensitive")
        cls.s = Structured(DriveConfig(
            api_base=base,
            credential=os.environ["PYROOL_DRIVE_CREDENTIAL"],
            auth_mode=os.environ.get("PYROOL_DRIVE_AUTH_MODE", "basic")),
            machine_id=machine_id)

    async def asyncTearDown(self):
        await self.s.cfg.aclose()

    async def test_collection_and_object_roundtrip(self):
        import time
        name = "pyrool-live-test-%d" % int(time.time())
        base = "/space/%s" % name
        try:
            coll = await self.s.collections.create(name, {"fields": [
                {"name": "title", "type": {"kind": "string"}}]})
            self.assertEqual(coll["name"], name)
            self.assertIn(name, [c["name"] for c in await self.s.collections.list()])

            obj_path = f"{base}/probe.json"
            obj = await self.s.objects.create(obj_path, {"title": "one", "n": 1})
            self.assertEqual(obj["body"]["title"], "one")

            patched = await self.s.objects.patch(obj_path, {"n": 2, "extra": "x"})
            self.assertEqual(patched["body"], {"title": "one", "n": 2,
                                               "extra": "x"})

            self.assertIn(obj_path, await self.s.objects.list(collection=name))

            moved = f"{base}/moved.json"
            await self.s.objects.move(obj_path, moved)
            self.assertIsNone(await self.s.objects.get(obj_path))
            self.assertEqual((await self.s.objects.get(moved))["body"]["n"], 2)

            await self.s.objects.remove(moved)
            self.assertIsNone(await self.s.objects.get(moved))

            await self.s.collections.remove(name)
            self.assertIsNone(await self.s.collections.get(name))
        finally:
            # best-effort cleanup
            try:
                await self.s.collections.remove(name)
            except Exception:
                pass

    async def test_create_conflict(self):
        name = "pyrool-live-existing"
        await self.s.collections.create(name, {"fields": []})
        try:
            with self.assertRaises(Exception):
                await self.s.collections.create(name, {"fields": []})
        finally:
            await self.s.collections.replace(name, {"fields": []})
