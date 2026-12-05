"""Tests for the TS-faithful MachineStructured port (pyrool/structured.py).

MachineStructured is tested against a stub `files` object implementing
the MachineFiles surface it consumes (read/write/stat/list/delete/move/
delete_multiple/read_multiple/tree) - the same transport-stub approach
as test_files.py, no fake DAV server.
"""

import unittest

from pyrool.files import FileError, SyncedFileTree
from pyrool.structured import (
    MachineStructured, collection_path, is_rool_object_path,
    schema_path, validate_collection_name,
)


class StubFiles:
    """Records calls; serves scripted replies keyed by (method, path)."""

    def __init__(self):
        self.calls = []
        self.replies = {}      # (method, path) -> value or exception
        self.tree = SyncedFileTree()
        self.watching = False

    def seed(self, *entries):
        self.tree.reconcile(list(entries))

    def _record(self, method, path, options=None):
        recorded = {k: v for k, v in (options or {}).items()
                    if k != "signal" or v is not None}
        self.calls.append((method, path, recorded))
        key = (method, path)
        if key not in self.replies:
            raise AssertionError(f"unexpected {method} {path}")
        value = self.replies[key]
        if isinstance(value, list) and method == "read" \
                and value and isinstance(value[0], tuple):
            if not value:
                raise AssertionError(f"reply queue empty: {method} {path}")
            value = value.pop(0)
        if isinstance(value, Exception):
            raise value
        return value

    async def read(self, path, options=None):
        status, headers, body = self._record("read", path, options)
        return {"status": status, "headers": headers, "body": body}

    async def write(self, path, body, options=None):
        self._record("write", path, {**(options or {}), "body": body})
        return {"path": path, "etag": '"w"'}

    async def stat(self, path):
        return self._record("stat", path)

    async def list(self, path, options=None):
        return self._record("list", path, options)

    async def delete(self, path, options=None):
        self._record("delete", path, options)

    async def move(self, source, destination, options=None):
        self._record("move", source, {**(options or {}),
                                      "destination": destination})

    async def delete_multiple(self, targets, options=None):
        self.calls.append(("delete_multiple", tuple(
            t["path"] for t in targets), options or {}))
        return [{"ok": True, "path": t["path"]} for t in targets]

    async def read_multiple(self, paths, options=None):
        self.calls.append(("read_multiple", tuple(paths), options or {}))
        key = ("read_multiple", tuple(paths))
        if key not in self.replies:
            raise AssertionError(f"unexpected read_multiple {paths}")
        value = self.replies[key]
        if isinstance(value, Exception):
            raise value
        return value

def entry(path, etag='"e"', kind="file", size=2):
    return {"path": path, "name": path.rsplit("/", 1)[-1], "etag": etag,
            "createdAt": "c", "lastModified": "m", "ownerId": None,
            "access": {"currentUser": {"read": True, "write": True},
                       "readableBy": ["resource-owner"],
                       "writableBy": ["resource-owner"]},
            "kind": kind, "size": size,
            "content_type": "application/json"}


def file_info(path, body, etag='"e"'):
    return {"path": path, "etag": etag, "body": body}


def make_state(files=None, watching=False):
    files = files or StubFiles()
    state = MachineStructured(files, lambda: files.watching)
    return state, files


SCHEMA = {"fields": [{"name": "text", "type": {"kind": "string"}}]}
NOTE_SCHEMA_BYTES = b'{"fields": [{"name": "text", ' \
    b'"type": {"kind": "string"}}]}'


class TestPathRules(unittest.TestCase):
    def test_collection_name_validation(self):
        validate_collection_name("notes-2_a")
        for bad in ("2notes", "no dots", "", "a/b", "a.b"):
            with self.assertRaises(ValueError, msg=bad):
                validate_collection_name(bad)
        self.assertEqual(collection_path("notes"), "/space/notes")
        self.assertEqual(schema_path("notes"),
                         "/space/notes/.schema.json")

    def test_object_path_rules(self):
        self.assertTrue(is_rool_object_path("/space/n/ok1.json"))
        self.assertFalse(is_rool_object_path("/space/n/.schema.json"))
        self.assertFalse(is_rool_object_path("/space/2n/a.json"))
        self.assertFalse(is_rool_object_path("/rool-drive/n/a.json"))


class TestCollections(unittest.IsolatedAsyncioTestCase):
    async def test_create_collection(self):
        state, files = make_state()
        files.replies[("write", "/space/notes/.schema.json")] = None
        files.replies[("read", "/space/notes/.schema.json")] = (
            200, {"ETag": '"s1"'}, NOTE_SCHEMA_BYTES)
        created = await state.collections.create("notes", SCHEMA)
        self.assertEqual(created["name"], "notes")
        self.assertEqual(created["etag"], '"s1"')
        self.assertEqual(created["definition"], SCHEMA)
        write_call = files.calls[0]
        self.assertEqual(write_call[0], "write")
        self.assertEqual(write_call[1], "/space/notes/.schema.json")
        self.assertEqual(write_call[2]["if_none_match"], "*")
        self.assertTrue(write_call[2]["create_parents"])
        self.assertEqual(write_call[2]["content_type"], "application/json")

    async def test_replace_collection_uses_current_etag(self):
        state, files = make_state()
        files.replies[("write", "/space/notes/.schema.json")] = None
        files.replies[("stat", "/space/notes/.schema.json")] = \
            entry("/space/notes/.schema.json", '"old"')
        files.replies[("read", "/space/notes/.schema.json")] = (
            200, {"ETag": '"new"'}, NOTE_SCHEMA_BYTES)
        await state.collections.replace("notes", SCHEMA)
        write_call = files.calls[1]
        self.assertEqual(write_call[2]["if_match"], '"old"')

    async def test_get_collection_missing_returns_none(self):
        state, files = make_state()
        files.replies[("read", "/space/notes/.schema.json")] = \
            FileError(404, "Not Found", b"")
        self.assertIsNone(await state.collections.get("notes"))

    async def test_remove_collection(self):
        state, files = make_state()
        files.replies[("delete", "/space/notes")] = None
        await state.collections.remove("notes")
        self.assertEqual(files.calls[0], ("delete", "/space/notes", {}))

    async def test_list_collections_via_read_multiple(self):
        state, files = make_state()
        files.replies[("list", "/space")] = [
            entry("/space", kind="directory"),
            entry("/space/notes/.schema.json"),
            entry("/space/other/.schema.json"),
            entry("/space/notes/data.json"),   # not a schema: ignored
        ]
        files.replies[("read_multiple",
                       ("/space/notes/.schema.json",
                        "/space/other/.schema.json"))] = [
            {"ok": True, "path": "/space/notes/.schema.json",
             "etag": '"n"', "body": NOTE_SCHEMA_BYTES},
            {"ok": True, "path": "/space/other/.schema.json",
             "etag": '"o"', "body": b'{"x": 1}'},
        ]
        collections = await state.collections.list()
        self.assertEqual([c["name"] for c in collections],
                          ["notes", "other"])
        self.assertEqual(collections[0]["definition"], SCHEMA)

    async def test_list_collections_single_file_413_does_not_split(self):
        # TS readFileBatch splits only when paths.length > 1; a 413 on a
        # single path propagates
        state, files = make_state()
        files.replies[("list", "/space")] = [
            entry("/space/notes/.schema.json")]
        files.replies[("read_multiple",
                       ("/space/notes/.schema.json",))] = \
            FileError(413, "Payload Too Large", b"")
        with self.assertRaises(FileError):
            await state.collections.list()


class TestObjects(unittest.IsolatedAsyncioTestCase):
    async def test_get_and_get_multiple(self):
        state, files = make_state()
        files.replies[("read", "/space/n/a.json")] = (
            200, {"ETag": '"1"'}, b'{"text": "hi"}')
        obj = await state.objects.get("/space/n/a.json")
        self.assertEqual(obj, {"path": "/space/n/a.json",
                               "body": {"text": "hi"}})
        # get_multiple ALWAYS batches through read_multiple (TS readFiles)
        files.replies[("read_multiple",
                       ("/space/n/a.json", "/space/n/b.json"))] = [
            {"ok": True, "path": "/space/n/a.json", "etag": '"1"',
             "body": b'{"text": "hi"}'},
            {"ok": False, "path": "/space/n/b.json", "status": 404}]
        both = await state.objects.get_multiple(
            ["/space/n/a.json", "/space/n/a.json", "/space/n/b.json"])
        self.assertEqual(both[0]["body"], {"text": "hi"})
        self.assertIsNone(both[2])
        self.assertEqual(both[1]["body"], {"text": "hi"})  # dedup order
        batches = [c for c in files.calls if c[0] == "read_multiple"]
        self.assertEqual(len(batches), 1)

    async def test_create_replace_patch(self):
        state, files = make_state()
        files.replies[("write", "/space/n/a.json")] = None
        files.replies[("read", "/space/n/a.json")] = (
            200, {"ETag": '"1"'}, b'{"text": "hi", "keep": 1}')
        files.replies[("read", "/space/n/a.json")] = (
            200, {"ETag": '"1"'}, b'{"text": "hi"}')
        created = await state.objects.create("/space/n/a.json",
                                             {"text": "hi"})
        self.assertEqual(created["body"], {"text": "hi"})
        self.assertEqual(files.calls[0][2]["if_none_match"], "*")

        files.replies[("stat", "/space/n/a.json")] = \
            entry("/space/n/a.json", '"1"')
        files.replies[("read", "/space/n/a.json")] = (
            200, {"ETag": '"1"'}, b'{"text": "yo"}')
        await state.objects.replace("/space/n/a.json", {"text": "yo"})
        writes = [c for c in files.calls if c[0] == "write"]
        self.assertEqual(writes[-1][2]["if_match"], '"1"')

        # patch reads current, writes, then reads again: queue both
        files.replies[("read", "/space/n/a.json")] = [
            (200, {"ETag": '"1"'}, b'{"text": "yo", "keep": 1}'),
            (200, {"ETag": '"2"'}, b'{"text": "yes", "add": 2}')]
        patched = await state.objects.patch(
            "/space/n/a.json", {"text": "yes", "keep": None, "add": 2})
        # patch: null removes the key, others upsert; write carries the
        # pre-write etag
        writes = [c for c in files.calls if c[0] == "write"]
        self.assertEqual(writes[-1][2]["body"], b'{"text": "yes", "add": 2}')
        self.assertEqual(writes[-1][2]["if_match"], '"1"')
        self.assertEqual(patched["body"], {"text": "yes", "add": 2})

    async def test_move_and_remove_use_etags(self):
        state, files = make_state()
        files.replies[("move", "/space/n/a.json")] = None
        files.replies[("delete", "/space/n/b.json")] = None
        files.replies[("stat", "/space/n/a.json")] = \
            entry("/space/n/a.json", '"m1"')
        files.replies[("stat", "/space/n/b.json")] = \
            entry("/space/n/b.json", '"m2"')
        files.replies[("read", "/space/n/b.json")] = (
            200, {"ETag": '"m2"'}, b'{"x": 1}')
        moved = await state.objects.move("/space/n/a.json",
                                         "/space/n/b.json")
        self.assertEqual(moved["path"], "/space/n/b.json")
        move_call = files.calls[1]
        self.assertEqual(move_call[0], "move")
        self.assertEqual(move_call[2]["if_match"], '"m1"')
        self.assertFalse(move_call[2]["overwrite"])

        await state.objects.remove("/space/n/b.json")
        remove_call = files.calls[4]
        self.assertEqual(remove_call[0], "delete")
        self.assertEqual(remove_call[2]["if_match"], '"m2"')

    async def test_remove_multiple(self):
        state, files = make_state()
        files.replies[("stat", "/space/n/a.json")] = \
            entry("/space/n/a.json", '"1"')
        files.replies[("stat", "/space/n/b.json")] = \
            entry("/space/n/b.json", '"2"')
        files.replies[("stat", "/space/n/c.json")] = \
            FileError(404, "Not Found", b"")
        results = await state.objects.remove_multiple(
            ["/space/n/a.json", "/space/n/b.json", "/space/n/c.json"])
        self.assertEqual(results[0], {"ok": True,
                                      "path": "/space/n/a.json"})
        self.assertEqual(results[1], {"ok": True,
                                      "path": "/space/n/b.json"})
        self.assertEqual(results[2]["ok"], False)
        self.assertEqual(results[2]["path"], "/space/n/c.json")
        deleted = [c for c in files.calls if c[0] == "delete_multiple"]
        self.assertEqual(deleted[0][1],
                         ("/space/n/a.json", "/space/n/b.json"))


class TestSpaceEntriesAndBatches(unittest.IsolatedAsyncioTestCase):
    async def test_list_objects_uses_tree_only_when_watching(self):
        state, files = make_state()
        files.seed(entry("/space/n/a.json"),
                   entry("/space/n/.schema.json"),
                   entry("/rool-drive/x.txt"))
        # .schema.json is not an object path (OBJECT_RE)
        self.assertEqual(await state.objects.list(),
                         ["/space/n/a.json"])
        self.assertEqual(await state.objects.list({"collection": "n"}),
                         ["/space/n/a.json"])
        # not watching: list_objects still reads the tree (TS reads the
        # tree unconditionally); space_entries does the network list
        files.replies[("list", "/space")] = [
            entry("/space/n/a.json")]
        entries = await state.space_entries()
        self.assertEqual([e["path"] for e in entries],
                          ["/space/n/a.json"])

        files.watching = True
        entries = await state.space_entries()
        self.assertEqual(len(entries), 2)  # straight from the tree
        self.assertEqual(len(files.calls), 1)  # only the earlier list

    async def test_read_files_splits_on_413(self):
        state, files = make_state()
        paths = [f"/space/n/{i}.json" for i in range(4)]
        files.replies[("read_multiple", tuple(paths))] = \
            FileError(413, "Payload Too Large", b"")
        half = paths[:2]
        files.replies[("read_multiple", tuple(half))] = [
            {"ok": True, "path": half[0], "etag": '"1"',
             "body": b"{}"},
            {"ok": True, "path": half[1], "etag": '"1b"',
             "body": b"{}"}]
        files.replies[("read_multiple", tuple(paths[2:]))] = [
            {"ok": True, "path": paths[2], "etag": '"2"',
             "body": b"{}"},
            {"ok": False, "path": paths[3], "status": 404}]
        result = await state.read_files(paths)
        self.assertEqual(set(result), {paths[0], paths[1], paths[2]})
        splits = [c for c in files.calls if c[0] == "read_multiple"]
        self.assertEqual(splits[1][1], tuple(half))

    async def test_read_multiple_batching_by_count_and_bytes(self):
        state, files = make_state()
        big = entry("/space/n/big.json", size=READ_LIMIT)
        small = [entry(f"/space/n/{i}.json", size=1)
                 for i in range(3)]
        files.seed(big, *small)
        batches = list(state._read_multiple_batches(
            ["/space/n/big.json", "/space/n/0.json",
             "/space/n/1.json", "/space/n/2.json"]))
        # big (12MB) alone; the small ones fit together
        self.assertEqual(batches, [["/space/n/big.json"],
                                   ["/space/n/0.json",
                                    "/space/n/1.json",
                                    "/space/n/2.json"]])


READ_LIMIT = 16 * 1024 * 1024

if __name__ == "__main__":
    unittest.main()
