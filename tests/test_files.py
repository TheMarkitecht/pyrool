"""Tests for the TS-faithful MachineFiles port (pyrool/files.py).

The transport is stubbed as a callable (per the owner rule: no fake DAV
server) returning (status, headers, body) tuples; XML fixtures mirror
the real machine-scoped endpoint's replies, captured shape-for-shape.
"""

import asyncio
import unittest
import urllib.parse

from pyrool.files import (
    FileError, MachineFiles, SyncedFileTree, encode_file_path,
    machine_path_from_href, parse_propfind, parse_read_multiple,
    parse_storage_usage, parse_sync_collection, same_file_info,
    parent_path, sync_collection_body,
)

MACHINE = "m1"
PREFIX = f"/v2/machines/{MACHINE}/dav"


def entry_xml(href, name, etag, *, collection=False, size=7,
              content_type="text/plain", created="2026-01-01T00:00:00Z",
              modified="Fri, 02 Jan 2026 00:00:00 GMT", owner="u9",
              status="HTTP/1.1 200 OK", with_props=True):
    if not with_props:
        return (f'<d:response><d:href>{href}</d:href>'
                f'<d:status>{status}</d:status></d:response>')
    resource = "<d:resourcetype><d:collection/></d:resourcetype>" \
        if collection else "<d:resourcetype/>"
    size_prop = "" if collection else \
        f"<d:getcontentlength>{size}</d:getcontentlength>"
    ctype_prop = "" if collection else \
        f"<d:getcontenttype>{content_type}</d:getcontenttype>"
    return f'''<d:response><d:href>{href}</d:href>
<d:propstat><d:prop>
<d:creationdate>{created}</d:creationdate>
<d:displayname>{name}</d:displayname>
{size_prop}{ctype_prop}
<d:getetag>{etag}</d:getetag>
<d:getlastmodified>{modified}</d:getlastmodified>
{resource}
<r:owner-id xmlns:r="urn:rool:dav">{owner}</r:owner-id>
<r:access xmlns:r="urn:rool:dav"><r:current-user><r:read/><r:write/></r:current-user><r:readable-by><r:resource-owner/><r:machine-editors/></r:readable-by><r:writable-by><r:resource-owner/></r:writable-by></r:access>
</d:prop><d:status>{status}</d:status></d:propstat></d:response>'''


def multistatus(token, responses):
    return (f'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">'
            f'<d:sync-token>{token}</d:sync-token>{"".join(responses)}'
            f'</d:multistatus>')


def info_of(href, **kw):
    parsed = parse_propfind(multistatus("t1", [entry_xml(href, **kw)]),
                            MACHINE)
    return parsed[0]


def H(d=None):
    return {k.lower(): v for k, v in (d or {}).items()}


class ScriptedTransport:
    """Stub transport: queued (status, headers, body) replies, recording
    (method, path, body, headers) calls. `handler` overrides for dynamic
    replies (e.g. the watcher)."""

    def __init__(self, replies=(), handler=None, delay=0.0):
        self.replies = list(replies)
        self.handler = handler
        self.delay = delay
        self.calls = []

    async def __call__(self, path, method="GET", body=None, headers=None):
        if self.delay:
            await asyncio.sleep(self.delay)
        self.calls.append({"method": method, "path": path,
                           "body": body, "headers": headers or {}})
        if self.handler is not None:
            reply = self.handler(len(self.calls), method, path)
            if reply is not None:
                return reply
        if self.replies:
            status, headers, body = self.replies.pop(0)
            return status, dict(headers or {}), body or b""
        raise AssertionError(f"unexpected transport call {method} {path}")


def make_files(transport):
    return MachineFiles(MACHINE, transport)


class TestPathHelpers(unittest.TestCase):
    def test_encode_file_path_accepts_space_and_drive(self):
        self.assertEqual(encode_file_path("/space"),
                         "space")
        self.assertEqual(encode_file_path("/space/a b/c.json"),
                         "space/a%20b/c.json")
        self.assertEqual(encode_file_path("/rool-drive"),
                         "rool-drive")

    def test_encode_file_path_rejects_other_roots_and_traversal(self):
        for bad in ("/etc/passwd", "space/x", "/rool-drive/../x",
                    "/space//x", "/space/./x", "/space/a\0b"):
            with self.assertRaises(ValueError, msg=bad):
                encode_file_path(bad)

    def test_machine_path_from_href(self):
        self.assertEqual(
            machine_path_from_href(f"{PREFIX}/space/a/b.json", MACHINE),
            "/space/a/b.json")
        self.assertEqual(
            machine_path_from_href(f"{PREFIX}/", MACHINE), None)
        self.assertEqual(
            machine_path_from_href(
                f"{PREFIX}/rool-drive/a%20b", MACHINE), "/rool-drive/a b")
        for bad in (f"/v2/machines/other/dav/space/x",
                    f"{PREFIX}/elsewhere/x"):
            with self.assertRaises(ValueError):
                machine_path_from_href(bad, MACHINE)

    def test_parent_path(self):
        self.assertIsNone(parent_path("/space"))
        self.assertEqual(parent_path("/space/a"), "/space")
        self.assertEqual(parent_path("/space/a/b"), "/space/a")


class TestParsers(unittest.TestCase):
    def test_parse_propfind_file(self):
        entries = parse_propfind(
            multistatus("t", [entry_xml(f"{PREFIX}/space/n.json",
                                        "n.json", '"e1"')]), MACHINE)
        self.assertEqual(len(entries), 1)
        info = entries[0]
        self.assertEqual(info["path"], "/space/n.json")
        self.assertEqual(info["kind"], "file")
        self.assertEqual(info["size"], 7)
        self.assertEqual(info["etag"], '"e1"')
        self.assertEqual(info["contentType"], "text/plain")
        self.assertEqual(info["access"]["currentUser"],
                         {"read": True, "write": True})
        self.assertEqual(info["access"]["readableBy"],
                         ["resource-owner", "machine-editors"])
        self.assertEqual(info["access"]["writableBy"], ["resource-owner"])

    def test_parse_propfind_directory_and_skips_unparsed(self):
        entries = parse_propfind(
            multistatus("t", [
                entry_xml(f"{PREFIX}/space/notes", "notes", '"d"',
                          collection=True),
                entry_xml(f"{PREFIX}/", "root", '"r"'),  # root: skipped
            ]), MACHINE)
        self.assertEqual([e["path"] for e in entries], ["/space/notes"])
        self.assertEqual(entries[0]["kind"], "directory")
        # an href outside space/rool-drive is refused, not skipped (TS)
        with self.assertRaises(ValueError):
            parse_propfind(multistatus("t", [
                entry_xml(f"{PREFIX}/elsewhere/x", "x", '"e"')]), MACHINE)

    def test_parse_sync_collection_deletions(self):
        parsed = parse_sync_collection(multistatus("t2", [
            entry_xml(f"{PREFIX}/space/a.json", "a", '"e"'),
            entry_xml(f"{PREFIX}/space/gone.json", "gone", '"e"',
                      with_props=False, status="HTTP/1.1 404 Not Found"),
        ]), MACHINE)
        self.assertEqual(parsed["token"], "t2")
        self.assertEqual(parsed["updates"],
                         [{"path": "/space/a.json",
                           "info": parsed["updates"][0]["info"]},
                          {"path": "/space/gone.json", "info": None}])

    def test_parse_storage_usage(self):
        xml = ('<d:multistatus xmlns:d="DAV:"><d:response><d:prop>'
               '<d:quota-used-bytes>100</d:quota-used-bytes>'
               '<d:quota-available-bytes>900</d:quota-available-bytes>'
               '</d:prop></d:response></d:multistatus>')
        self.assertEqual(parse_storage_usage(xml),
                         {"usedBytes": 100, "availableBytes": 900})

    def test_same_file_info(self):
        a = info_of(f"{PREFIX}/space/a.json", name="a", etag='"1"')
        b = info_of(f"{PREFIX}/space/a.json", name="a", etag='"1"')
        self.assertTrue(same_file_info(a, b))
        c = info_of(f"{PREFIX}/space/a.json", name="a", etag='"2"')
        self.assertFalse(same_file_info(a, c))


class TestTree(unittest.TestCase):
    def _entry(self, path, etag='"e"', collection=False):
        return info_of(f"{PREFIX}{path}", name=path.rsplit('/', 1)[-1],
                       etag=etag, collection=collection)

    def test_reconcile_apply_and_list(self):
        tree = SyncedFileTree()
        changes = []
        tree.subscribe(changes.append)
        tree.reconcile([self._entry("/space/a.json"),
                        self._entry("/space/dir", collection=True),
                        self._entry("/space/dir/b.json")])
        self.assertEqual(changes[-1]["reset"], True)
        self.assertEqual(
            [e["path"] for e in tree.list("/space", recursive=True)],
            ["/space/a.json", "/space/dir", "/space/dir/b.json"])
        # non-recursive: direct children only, directories included (TS)
        self.assertEqual([e["path"] for e in tree.list("/space")],
                          ["/space/a.json", "/space/dir"])
        # no-args list() is the ROOT listing (TS): no root-level
        # entries exist in this tree
        self.assertEqual([e["path"] for e in tree.list()], [])
        self.assertEqual(tree.etag("/space/a.json"), '"e"')
        got = tree.get("/space/a.json")
        got["etag"] = "mutated"
        self.assertEqual(tree.get("/space/a.json")["etag"], '"e"')

        change = tree.apply([{"path": "/space/a.json",
                              "info": self._entry("/space/a.json",
                                                  '"e2"')}])
        self.assertEqual(change, {"reset": False,
                                  "changed": ["/space/a.json"],
                                  "deleted": []})
        change = tree.apply([{"path": "/space/dir", "info": None}])
        self.assertEqual(sorted(change["deleted"]),
                         ["/space/dir", "/space/dir/b.json"])
        self.assertIsNone(tree.apply([{"path": "/space/a.json",
                                       "info": self._entry(
                                           "/space/a.json", '"e2"')}]))


class TestMachineFiles(unittest.IsolatedAsyncioTestCase):
    async def test_write_returns_parsed_metadata(self):
        transport = ScriptedTransport([
            (201, H({"Content-Type": "application/xml"}),
             multistatus("t", [entry_xml(
                 f"{PREFIX}/rool-drive/x.txt", "x.txt", '"w1"',
                 size=2)]).encode()),
        ])
        mf = make_files(transport)
        written = await mf.write("/rool-drive/x.txt", "hi",
                                 {"content_type": "text/plain",
                                  "create_parents": True})
        self.assertEqual(written["etag"], '"w1"')
        call = transport.calls[0]
        self.assertEqual(call["method"], "PUT")
        self.assertEqual(call["path"], f"{PREFIX}/rool-drive/x.txt")
        self.assertEqual(call["body"], b"hi")
        self.assertEqual(call["headers"]["Prefer"],
                         "return=representation")
        self.assertEqual(call["headers"]["Rool-Create-Parents"], "1")
        self.assertEqual(call["headers"]["Content-Type"], "text/plain")

    async def test_write_private_create_parents_and_conditions(self):
        transport = ScriptedTransport([
            (200, H({"Content-Type": "application/xml"}),
             multistatus("t", [entry_xml(
                 f"{PREFIX}/space/n/a.json", "a.json", '"w"')]).encode()),
        ])
        mf = make_files(transport)
        await mf.write("/space/n/a.json", b"{}", {
            "create_parents": "private", "if_none_match": "*"})
        headers = transport.calls[0]["headers"]
        self.assertEqual(headers["Rool-Create-Parents"], "private")
        self.assertEqual(headers["If-None-Match"], "*")

    async def test_write_error_raises_file_error(self):
        transport = ScriptedTransport([(412, H(), b"nope")])
        mf = make_files(transport)
        with self.assertRaises(FileError) as ctx:
            await mf.write("/space/a.json", b"{}")
        self.assertEqual(ctx.exception.status, 412)

    async def test_read_success_and_conditions(self):
        transport = ScriptedTransport([
            (200, H({"ETag": '"e"', "Content-Type": "text/plain"}), b"body"),
        ])
        mf = make_files(transport)
        response = await mf.read("/rool-drive/x.txt",
                                 {"range": {"suffix_length": 4},
                                  "if_none_match": '"old"',
                                  "no_follow": True})
        self.assertEqual(response["status"], 200)
        self.assertEqual(response["body"], b"body")
        headers = transport.calls[0]["headers"]
        self.assertEqual(headers["Range"], "bytes=-4")
        self.assertEqual(headers["If-None-Match"], '"old"')
        self.assertEqual(headers["Rool-No-Follow"], "1")

    async def test_read_range_variants(self):
        for value, want in (({"start": 5}, "bytes=5-"),
                            ({"start": 5, "end": 9}, "bytes=5-9"),
                            ({"suffix_length": 3}, "bytes=-3")):
            transport = ScriptedTransport([
                (206, H({"ETag": '"e"'}), b"part")])
            mf = make_files(transport)
            await mf.read("/space/a", {"range": value})
            self.assertEqual(
                transport.calls[0]["headers"]["Range"], want)
        for bad in ({"suffix_length": 0}, {"start": -1},
                    {"start": 9, "end": 5}):
            mf = make_files(ScriptedTransport())
            with self.assertRaises(ValueError):
                await mf.read("/space/a", {"range": bad})

    async def test_delete_create_directory_move_copy(self):
        transport = ScriptedTransport([
            (204, H(), b""), (201, H(), b""),
            (201, H(), b""), (201, H(), b""),
        ])
        mf = make_files(transport)
        await mf.delete("/space/a.json")
        await mf.create_directory("/space/dir")
        moved = await mf.move("/space/a.json", "/space/b.json")
        self.assertEqual(moved, {"source": "/space/a.json",
                                 "destination": "/space/b.json",
                                 "overwritten": False})
        copied = await mf.copy("/space/a.json", "/space/b.json",
                               {"recursive": False, "overwrite": False})
        self.assertFalse(copied["overwritten"])
        move_call = transport.calls[2]
        self.assertEqual(move_call["method"], "MOVE")
        self.assertEqual(move_call["headers"]["Destination"],
                         f"{PREFIX}/space/b.json")
        self.assertEqual(move_call["headers"]["Overwrite"], "T")
        self.assertEqual(transport.calls[2]["headers"]["Depth"],
                         "infinity")
        self.assertEqual(transport.calls[3]["headers"]["Depth"], "0")
        self.assertEqual(transport.calls[3]["headers"]["Overwrite"], "F")

    async def test_stat_and_list(self):
        xml = multistatus("t", [
            entry_xml(f"{PREFIX}/space/", "space", '"r"',
                      collection=True),
            entry_xml(f"{PREFIX}/space/a.json", "a.json", '"e"'),
            entry_xml(f"{PREFIX}/space/sub", "sub", '"d"',
                      collection=True),
            entry_xml(f"{PREFIX}/space/sub/c.json", "c.json", '"c"'),
        ]).encode()
        transport = ScriptedTransport([(207, H({"Content-Type":
                                               "application/xml"}), xml),
                                       (207, H({"Content-Type":
                                               "application/xml"}), xml)])
        mf = make_files(transport)
        stat = await mf.stat("/space/a.json")
        self.assertEqual(stat["etag"], '"e"')
        listed = await mf.list("/space")
        self.assertEqual([e["path"] for e in listed],
                         ["/space/a.json", "/space/sub",
                          "/space/sub/c.json"])
        propfind = transport.calls[1]
        self.assertEqual(propfind["method"], "PROPFIND")
        self.assertEqual(propfind["headers"]["Depth"], "1")
        self.assertIn(b"propfind", propfind["body"])

    async def test_list_recursive_uses_infinity_depth(self):
        xml = multistatus("t", [entry_xml(
            f"{PREFIX}/space/a.json", "a.json", '"e"')]).encode()
        transport = ScriptedTransport([
            (207, H({"Content-Type": "application/xml"}), xml)])
        mf = make_files(transport)
        entries = await mf.list("/space", {"recursive": True})
        self.assertEqual([e["path"] for e in entries],
                         ["/space/a.json"])
        self.assertEqual(transport.calls[0]["headers"]["Depth"],
                         "infinity")

    async def test_read_multiple_multipart(self):
        boundary = "b0undary"
        parts = []
        for path, status, payload in (
                ("/space/a.json", 200, b'{"a": 1}'),
                ("/space/b.json", 404, b"")):
            href = f"{PREFIX}{path}"
            head = (b"Content-Type: application/http\r\n\r\n"
                    + f"HTTP/1.1 {status} "
                      f"{'OK' if status == 200 else 'Not Found'}\r\n"
                      f"Content-Location: {href}\r\n".encode()
                    + (f"ETag: \"e\"\r\n"
                       f"Content-Type: application/json\r\n"
                       f"Content-Length: {len(payload)}\r\n\r\n".encode()
                       if status == 200
                       else b"Content-Length: 0\r\n\r\n")
                    + payload + b"\r\n")
            parts.append(head)
        sep = f"--{boundary}\r\n".encode()
        body = sep + sep.join(parts) + f"--{boundary}--\r\n".encode()
        transport = ScriptedTransport([
            (200, H({"Content-Type":
                    f'multipart/mixed; boundary="{boundary}"'}), body)])
        mf = make_files(transport)
        results = await mf.read_multiple(["/space/a.json",
                                          "/space/b.json"])
        self.assertEqual(results[0]["ok"], True)
        self.assertEqual(results[0]["body"], b'{"a": 1}')
        self.assertEqual(results[0]["etag"], '"e"')
        self.assertEqual(results[1], {"ok": False, "path":
                                      "/space/b.json", "status": 404})
        report = transport.calls[0]
        self.assertEqual(report["method"], "REPORT")
        self.assertIn(b"read-multiple", report["body"])

    async def test_options(self):
        transport = ScriptedTransport([
            (204, H({"Allow": "OPTIONS, GET, PUT, PROPFIND",
                    "DAV": "1, rool-create-parents, sync-collection",
                    "Accept-Ranges": "bytes",
                    "Rool-Max-Upload-Bytes": "104857600"}), b"")])
        mf = make_files(transport)
        opts = await mf.options()
        self.assertEqual(opts["methods"],
                         ["OPTIONS", "GET", "PUT", "PROPFIND"])
        self.assertTrue(opts["createsParents"])
        self.assertTrue(opts["synchronizes"])
        self.assertFalse(opts["readsMultiple"])
        self.assertTrue(opts["acceptsRanges"])
        self.assertEqual(opts["maxUploadBytes"], 104857600)
        self.assertEqual(transport.calls[0]["method"], "OPTIONS")

    async def test_get_storage_usage(self):
        xml = ('<d:multistatus xmlns:d="DAV:"><d:response><d:prop>'
               '<d:quota-used-bytes>10</d:quota-used-bytes>'
               '<d:quota-available-bytes>90</d:quota-available-bytes>'
               '</d:prop></d:response></d:multistatus>').encode()
        transport = ScriptedTransport([
            (207, H({"Content-Type": "application/xml"}), xml)])
        mf = make_files(transport)
        usage = await mf.get_storage_usage()
        self.assertEqual(usage, {"usedBytes": 10, "availableBytes": 90})
        self.assertEqual(transport.calls[0]["headers"]["Depth"], "0")

    async def test_href_rejects_bad_paths(self):
        mf = make_files(ScriptedTransport())
        with self.assertRaises(ValueError):
            mf.href("/etc")
        self.assertEqual(mf.href("/space/a b"),
                         f"{PREFIX}/space/a%20b")


class TestWatch(unittest.IsolatedAsyncioTestCase):
    def _entry(self, path, etag='"e"', **kw):
        return entry_xml(f"{PREFIX}{path}", path.rsplit('/', 1)[-1],
                         etag, **kw)

    async def test_watch_reconcile_then_incremental(self):
        transport = ScriptedTransport(handler=lambda n, m, p: (
            (207, H({"Content-Type": "application/xml"}),
             multistatus("t1" if n == 1 else "t2", [
                 self._entry("/space/a.json", '"e1"'),
             ] if n == 1 else [
                 self._entry("/space/a.json", '"e2"'),
                 self._entry("/space/gone.json", '"e"',
                             with_props=False,
                             status="HTTP/1.1 404 Not Found"),
             ]).encode())) if m == "REPORT" else None)
        mf = make_files(transport)
        changes = []
        mf.tree.subscribe(changes.append)
        await mf.watch()
        try:
            self.assertEqual(changes[0],
                             {"reset": True,
                              "changed": ["/space/a.json"],
                              "deleted": []})
            for _ in range(50):
                if len(changes) > 1:
                    break
                await asyncio.sleep(0.02)
            self.assertEqual(len(changes), 2, changes)
            self.assertEqual(changes[1]["changed"], ["/space/a.json"])
            # gone.json was never in the tree, so nothing is reported
            # deleted (TS apply deletes only known entries)
            self.assertEqual(changes[1]["deleted"], [])
            self.assertEqual(mf.tree.etag("/space/a.json"), '"e2"')
            self.assertNotIn("/space/gone.json",
                             [e["path"] for e in mf.tree.list()])
            reports = [c for c in transport.calls if c["method"] ==
                       "REPORT"]
            self.assertGreaterEqual(len(reports), 2)
            self.assertIn(b"sync-token", reports[1]["body"])
            self.assertNotIn(b"sync-token", reports[0]["body"])
        finally:
            mf.unwatch()
        await asyncio.sleep(0.05)
        calls_after = len(transport.calls)

        async def settle():
            for _ in range(10):
                await asyncio.sleep(0.02)
        await asyncio.wait_for(settle(), 1)
        self.assertEqual(len(transport.calls), calls_after)

    async def test_watch_invalid_token_resyncs(self):
        state = {"n": 0}

        def handler(n, method, path):
            if method != "REPORT":
                return None
            state["n"] += 1
            if state["n"] == 1:
                return (207, H({"Content-Type": "application/xml"}),
                        multistatus("bad", [
                            self._entry("/space/a.json")]).encode())
            if state["n"] == 2:
                return (403, H({"Content-Type": "application/xml"}),
                        b'<d:multistatus xmlns:d="DAV:" '
                        b'xmlns:r="urn:rool:dav">'
                        b'<r:valid-sync-token/></d:multistatus>')
            return (207, H({"Content-Type": "application/xml"}),
                    multistatus("ok", [
                        self._entry("/space/a.json", '"e9"')]).encode())

        transport = ScriptedTransport(handler=handler)
        mf = make_files(transport)
        await mf.watch()
        try:
            for _ in range(50):
                if state["n"] >= 3:
                    break
                await asyncio.sleep(0.02)
            self.assertGreaterEqual(state["n"], 3)
            self.assertEqual(mf.tree.etag("/space/a.json"), '"e9"')
        finally:
            mf.unwatch()

    async def test_watch_auth_error_backs_off_then_recovers(self):
        state = {"n": 0}

        def handler(n, method, path):
            if method != "REPORT":
                return None
            state["n"] += 1
            if state["n"] == 2:
                return (401, H(), b'{"error": "rool_api_auth"}')
            return (207, H({"Content-Type": "application/xml"}),
                    multistatus(f"t{state['n']}", [
                        self._entry("/space/a.json",
                                    f'"e{state["n"]}"')]).encode())

        transport = ScriptedTransport(handler=handler)
        mf = make_files(transport)
        import pyrool.files as files_module
        saved = files_module.SYNC_AUTH_RETRY_MS
        files_module.SYNC_AUTH_RETRY_MS = 0.1
        await mf.watch()
        try:
            for _ in range(80):
                if state["n"] >= 3 and mf.watch_error is None:
                    break
                await asyncio.sleep(0.05)
            self.assertIsNone(mf.watch_error)
            self.assertGreaterEqual(state["n"], 3)
        finally:
            files_module.SYNC_AUTH_RETRY_MS = saved
            mf.unwatch()

    async def test_watch_concurrent_start_and_idempotence(self):
        transport = ScriptedTransport(handler=lambda n, m, p: (
            (207, H({"Content-Type": "application/xml"}),
             multistatus("t1", [self._entry("/space/a.json")]).encode()))
            if m == "REPORT" else None, delay=0.05)
        mf = make_files(transport)
        await asyncio.gather(mf.watch(), mf.watch(), mf.watch())
        try:
            self.assertTrue(mf.is_watching)
            reports = [c for c in transport.calls
                       if c["method"] == "REPORT"]
            self.assertEqual(len(reports), 1)
        finally:
            mf.unwatch()


if __name__ == "__main__":
    unittest.main()
