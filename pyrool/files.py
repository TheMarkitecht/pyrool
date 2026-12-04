"""Machine file APIs - faithful port of @rool-dev/sdk dist/files.js.

SyncedMachineFiles becomes MachineFiles: every file operation the TS
SDK exposes on a machine, run against the machine-scoped DAV endpoint
(`/v2/machines/<id>/dav/...`) over the OAuth client transport - the
same transport the rest of the SDK uses, not a separate credential.
Paths must be under /space or /rool-drive (machine-scoped DAV root).

    machine.files.write("/rool-drive/Notes/x.txt", b"hi",
                        content_type="text/plain", create_parents=True)
    machine.files.list("/space", recursive=True)
    machine.files.tree                  # always-current synced tree
    unsubscribe = machine.files.tree.subscribe(print)
    await machine.files.watch()         # long-poll sync-collection
    machine.unwatch()

Transport contract (pyrool adaptation of TS `transport.send`): an async
callable `request(path, method="GET", body=None, headers=None)` that
returns `(status, headers, body_bytes)`; `headers` supports
case-insensitive `.get(name)` (RoolClient.request's CIMultiDict does).
Bodies passed to the callable are `bytes` (or `None`); the callable
itself decides encoding. `RoolClient.request` fits directly once given
raw bodies (dict bodies stay JSON there; bytes pass through).

Differences from the TS source are mechanical only: the fetch Response
becomes the (status, headers, body) tuple; AbortSignal becomes task
cancellation; localeCompare sorting becomes Python str sorting; the
sync loop is one asyncio task with the same 250ms..5s backoff (60s
after auth-shaped failures) as the TS SDK.
"""

from __future__ import annotations

import asyncio
import re
import urllib.parse

from .dav import (
    encode_xml,
    has_xml_element,
    optional_xml_text,
    required_xml_element,
    required_xml_text,
    xml_elements,
    xml_unescape,
)

__all__ = [
    "FileError", "MachineFiles", "SyncedFileTree",
    "encode_file_path", "machine_path_from_href", "parse_propfind",
    "parse_read_multiple", "parse_storage_usage", "parse_sync_collection",
    "file_info_from_response", "same_file_info", "parent_path",
    "SYNC_WAIT_SECONDS", "SYNC_RETRY_MAX_MS", "SYNC_AUTH_RETRY_MS",
]

SYNC_WAIT_SECONDS = 30
SYNC_RETRY_MAX_MS = 5.0
# See events.ts: auth failures need a sign-in or auth-server recovery, so
# the sync loop backs off much further for them than for transient errors.
SYNC_AUTH_RETRY_MS = 60.0
DELETE_MULTIPLE_CONCURRENCY = 8
READ_MULTIPLE_FILE_LIMIT = 128  # used by structured.py; defined with the
READ_MULTIPLE_BYTE_LIMIT = 16 * 1024 * 1024  # reader they bound (files.js)
UNKNOWN_FILE_BYTES = 2 * 1024 * 1024

FILE_PROPERTIES = """
    <d:creationdate/>
    <d:displayname/>
    <d:getcontentlength/>
    <d:getcontenttype/>
    <d:getetag/>
    <d:getlastmodified/>
    <d:resourcetype/>
    <r:owner-id xmlns:r="urn:rool:dav"/>
    <r:access xmlns:r="urn:rool:dav"/>"""
PROPFIND_BODY = f'''<?xml version="1.0" encoding="utf-8"?>
<d:propfind xmlns:d="DAV:">
  <d:prop>{FILE_PROPERTIES}
  </d:prop>
</d:propfind>'''
STORAGE_PROPFIND_BODY = '''<?xml version="1.0" encoding="utf-8"?>
<d:propfind xmlns:d="DAV:">
  <d:prop>
    <d:quota-used-bytes/>
    <d:quota-available-bytes/>
  </d:prop>
</d:propfind>'''


def read_multiple_body(hrefs) -> str:
    inner = "\n".join(
        f'  <d:href>{encode_xml(href)}</d:href>' for href in hrefs)
    return f'''<?xml version="1.0" encoding="utf-8"?>
<r:read-multiple xmlns:r="urn:rool:dav" xmlns:d="DAV:">
{inner}
</r:read-multiple>'''


def sync_collection_body(token: str | None) -> str:
    token_line = f"  <d:sync-token>{encode_xml(token)}</d:sync-token>" \
        if token else ""
    return f'''<?xml version="1.0" encoding="utf-8"?>
<d:sync-collection xmlns:d="DAV:">
  {token_line}
  <d:sync-level>infinite</d:sync-level>
  <d:prop>{FILE_PROPERTIES}
  </d:prop>
</d:sync-collection>'''


class FileError(Exception):
    """Port of TS RoolFileError: a machine file request failed."""

    def __init__(self, status: int, status_text: str, body):
        super().__init__(
            f"Machine file request failed: {status} {status_text}")
        self.status = status
        self.status_text = status_text
        self.body = body


def _status_text(status: int) -> str:
    return {401: "Unauthorized", 403: "Forbidden", 404: "Not Found",
            409: "Conflict", 412: "Precondition Failed",
            413: "Payload Too Large"}.get(status, "")


def file_error(status: int, body) -> FileError:
    return FileError(status, _status_text(status), body)


async def assert_status(response, *statuses: int) -> None:
    if response[0] in statuses:
        return
    raise file_error(response[0], response[2])


def encode_file_path(path: str) -> str:
    """Port of TS encodeFilePath: percent-encode per segment, refusing
    anything outside /space and /rool-drive."""
    is_space = path == "/space" or path.startswith("/space/")
    is_drive = path == "/rool-drive" or path.startswith("/rool-drive/")
    if not is_space and not is_drive:
        raise ValueError(
            "Machine file paths must be under /space or /rool-drive")
    segments = path[1:].split("/")
    for segment in segments:
        if not segment or segment == "." or segment == ".." \
                or "\0" in segment:
            raise ValueError(f"Invalid machine file path: {path}")
    return "/".join(urllib.parse.quote(s, safe="") for s in segments)


def condition_headers(options: dict) -> dict:
    headers: dict = {}
    if options.get("if_match"):
        headers["If-Match"] = options["if_match"]
    if options.get("if_none_match"):
        headers["If-None-Match"] = options["if_none_match"]
    if options.get("if_modified_since"):
        headers["If-Modified-Since"] = options["if_modified_since"]
    if options.get("if_unmodified_since"):
        headers["If-Unmodified-Since"] = options["if_unmodified_since"]
    return headers


def range_header(value: dict) -> str:
    if "suffix_length" in value:
        suffix = value["suffix_length"]
        if not isinstance(suffix, int) or isinstance(suffix, bool) \
                or suffix <= 0:
            raise ValueError(
                "Machine file range suffixLength must be a positive integer")
        return f"bytes=-{suffix}"
    start = value.get("start")
    if not isinstance(start, int) or isinstance(start, bool) or start < 0:
        raise ValueError(
            "Machine file range start must be a non-negative integer")
    end = value.get("end")
    if end is None:
        return f"bytes={start}-"
    if not isinstance(end, int) or isinstance(end, bool) or end < start:
        raise ValueError(
            "Machine file range end must be at least its start")
    return f"bytes={start}-{end}"


def _hget(headers, name: str):
    """Case-insensitive header lookup for plain-dict stubs; CIMultiDict
    handles .get natively but a dict of lowercase keys must match too."""
    if headers is None:
        return None
    getter = getattr(headers, "get", None)
    if getter is not None:
        try:
            value = getter(name)
        except Exception:
            value = None
        if value is not None:
            return value
        lower = {k.lower(): v for k, v in dict(headers).items()}
        return lower.get(name.lower())
    return None


ACCESS_AUDIENCES = [
    "resource-owner",
    "machine-admins",
    "machine-editors",
    "machine-members",
]


def file_access_from_response(response_xml: str) -> dict:
    access_xml = required_xml_element(response_xml, "access")
    current_user_xml = required_xml_element(access_xml, "current-user")
    readable_by_xml = required_xml_element(access_xml, "readable-by")
    writable_by_xml = required_xml_element(access_xml, "writable-by")
    return {
        "currentUser": {
            "read": has_xml_element(current_user_xml, "read"),
            "write": has_xml_element(current_user_xml, "write"),
        },
        "readableBy": [a for a in ACCESS_AUDIENCES
                       if has_xml_element(readable_by_xml, a)],
        "writableBy": [a for a in ACCESS_AUDIENCES
                       if has_xml_element(writable_by_xml, a)],
    }


def machine_path_from_href(href: str, machine_id: str) -> str | None:
    """Port of the TS helper: /v2/machines/<id>/dav/<space|rool-drive>/..."""
    parsed = urllib.parse.urlsplit(href)
    encoded_parts = parsed.path.split("/")
    if encoded_parts.pop(0) != "":
        raise ValueError(f"PROPFIND returned invalid href: {href}")
    if encoded_parts and encoded_parts[-1] == "":
        encoded_parts.pop()
    parts = [urllib.parse.unquote(p) for p in encoded_parts]
    is_machine = (len(parts) >= 4 and parts[0] == "v2"
                  and parts[1] == "machines" and parts[2] == machine_id
                  and parts[3] == "dav")
    if not is_machine:
        raise ValueError(
            f"PROPFIND returned an href outside the machine: {href}")
    path_parts = parts[4:]
    if not path_parts:
        return None
    if path_parts[0] not in ("space", "rool-drive"):
        raise ValueError(
            f"PROPFIND returned an unsupported machine path: {href}")
    for part in path_parts:
        if not part or part == "." or part == ".." or "/" in part:
            raise ValueError(
                f"PROPFIND returned an invalid machine path: {href}")
    return "/" + "/".join(path_parts)


def file_info_from_response(response_xml: str, machine_id: str) -> dict | None:
    href = required_xml_text(response_xml, "href")
    path = machine_path_from_href(href, machine_id)
    if path is None:
        return None
    base = {
        "path": path,
        "name": required_xml_text(response_xml, "displayname"),
        "etag": required_xml_text(response_xml, "getetag"),
        "createdAt": required_xml_text(response_xml, "creationdate"),
        "lastModified": required_xml_text(response_xml, "getlastmodified"),
        "ownerId": optional_xml_text(response_xml, "owner-id"),
        "access": file_access_from_response(response_xml),
    }
    resource_type = required_xml_element(response_xml, "resourcetype")
    if has_xml_element(resource_type, "collection"):
        return {**base, "kind": "directory"}
    raw_size = required_xml_text(response_xml, "getcontentlength")
    try:
        size = int(raw_size)
    except ValueError:
        raise ValueError(
            f"PROPFIND returned invalid size {raw_size} for {path}")
    if size < 0:
        raise ValueError(
            f"PROPFIND returned invalid size {raw_size} for {path}")
    return {**base, "kind": "file", "size": size,
            "contentType": required_xml_text(response_xml, "getcontenttype")}


def parse_propfind(xml: str, machine_id: str) -> list[dict]:
    entries = []
    for response_xml in xml_elements(xml, "response"):
        info = file_info_from_response(response_xml, machine_id)
        if info is not None:
            entries.append(info)
    return entries


def _nonnegative_header_int(headers, name: str) -> int | None:
    raw = _hget(headers, name)
    if raw is None:
        return None
    value = int(raw) if re.fullmatch(r"\d+", raw.strip()) else -1
    if value < 0:
        raise ValueError(f"OPTIONS returned invalid {name}: {raw}")
    return value


def _dav_header_set(headers, name: str) -> bool:
    raw = _hget(headers, name) or ""
    return name in {t.strip() for t in raw.split(",") if t.strip()}


def parse_storage_usage(xml: str) -> dict:
    responses = xml_elements(xml, "response")
    if not responses:
        raise ValueError("Storage PROPFIND returned no DAV:response")
    response_xml = responses[0]

    def nonnegative(name: str) -> int:
        raw = required_xml_text(response_xml, name)
        try:
            value = int(raw)
        except ValueError:
            raise ValueError(f"PROPFIND returned invalid DAV:{name}: {raw}")
        if value < 0:
            raise ValueError(f"PROPFIND returned invalid DAV:{name}: {raw}")
        return value

    return {"usedBytes": nonnegative("quota-used-bytes"),
            "availableBytes": nonnegative("quota-available-bytes")}


def parse_sync_collection(xml: str, machine_id: str) -> dict:
    token = required_xml_text(xml, "sync-token")
    updates: list[dict] = []
    for response_xml in xml_elements(xml, "response"):
        href = required_xml_text(response_xml, "href")
        path = machine_path_from_href(href, machine_id)
        if path is None:
            continue
        has_properties = has_xml_element(response_xml, "propstat")
        deleted = (not has_properties
                   and re.search(r"HTTP/1\.1\s+404\s+Not Found",
                                 response_xml, re.I))
        if deleted:
            updates.append({"path": path, "info": None})
            continue
        info = file_info_from_response(response_xml, machine_id)
        if info is None:
            raise ValueError(
                f"sync-collection omitted metadata for {path}")
        updates.append({"path": path, "info": info})
    return {"token": token, "updates": updates}


def clone_file_info(info: dict) -> dict:
    clone = dict(info)
    clone["access"] = {
        "currentUser": dict(info["access"]["currentUser"]),
        "readableBy": list(info["access"]["readableBy"]),
        "writableBy": list(info["access"]["writableBy"]),
    }
    return clone


def same_file_info(current: dict | None, nxt: dict) -> bool:
    if not current or current.get("kind") != nxt.get("kind"):
        return False
    if (current.get("etag") != nxt.get("etag")
            or current.get("name") != nxt.get("name")
            or current.get("createdAt") != nxt.get("createdAt")
            or current.get("lastModified") != nxt.get("lastModified")
            or current.get("ownerId") != nxt.get("ownerId")
            or current["access"]["currentUser"]["read"]
            != nxt["access"]["currentUser"]["read"]
            or current["access"]["currentUser"]["write"]
            != nxt["access"]["currentUser"]["write"]
            or "\0".join(current["access"]["readableBy"])
            != "\0".join(nxt["access"]["readableBy"])
            or "\0".join(current["access"]["writableBy"])
            != "\0".join(nxt["access"]["writableBy"])):
        return False
    if current.get("kind") == "directory" or nxt.get("kind") == "directory":
        return True
    return (current.get("size") == nxt.get("size")
            and current.get("contentType") == nxt.get("contentType"))


def parent_path(path: str) -> str | None:
    separator = path.rfind("/")
    if separator == 0:
        return None
    return path[:separator]


class SyncedFileTree:
    """Port of TS SyncedMachineFileTree: the watched file table."""

    def __init__(self):
        self._entries: dict[str, dict] = {}
        self._listeners: list = []

    def get(self, path: str) -> dict | None:
        info = self._entries.get(path)
        return clone_file_info(info) if info else None

    def etag(self, path: str) -> str | None:
        info = self._entries.get(path)
        return info.get("etag") if info else None

    def list(self, path: str = "", recursive: bool = False) -> list[dict]:
        entries = []
        for entry in self._entries.values():
            if not path:
                if recursive or parent_path(entry["path"]) is None:
                    entries.append(entry)
                continue
            if entry["path"] == path \
                    or not entry["path"].startswith(f"{path}/"):
                continue
            if recursive or parent_path(entry["path"]) == path:
                entries.append(entry)
        entries.sort(key=lambda e: e["path"])
        return [clone_file_info(e) for e in entries]

    def subscribe(self, listener) -> callable:
        self._listeners.append(listener)

        def unsubscribe():
            try:
                self._listeners.remove(listener)
            except ValueError:
                pass
        return unsubscribe

    def reconcile(self, next_entries: list[dict]) -> dict:
        nxt = {e["path"]: clone_file_info(e) for e in next_entries}
        changed = [e["path"] for e in next_entries
                   if not same_file_info(self._entries.get(e["path"]), e)]
        deleted = [p for p in self._entries if p not in nxt]
        self._entries = nxt
        change = {"reset": True, "changed": changed, "deleted": deleted}
        self._emit(change)
        return change

    def apply(self, updates: list[dict]) -> dict | None:
        changed: set[str] = set()
        deleted: set[str] = set()
        for update in updates:
            if update["info"] is not None:
                if not same_file_info(self._entries.get(update["path"]),
                                      update["info"]):
                    self._entries[update["path"]] = \
                        clone_file_info(update["info"])
                    changed.add(update["path"])
                continue
            for existing_path in [p for p in self._entries
                                  if p == update["path"] or
                                  p.startswith(update["path"] + "/")]:
                self._entries.pop(existing_path)
                changed.discard(existing_path)
                deleted.add(existing_path)
        if not changed and not deleted:
            return None
        change = {"reset": False, "changed": sorted(changed),
                  "deleted": sorted(deleted)}
        self._emit(change)
        return change

    def _emit(self, change: dict) -> None:
        for listener in list(self._listeners):
            listener(change)


def _multipart_boundary(content_type: str | None) -> str:
    if not content_type \
            or not re.match(r"^multipart/mixed(?:\s*;|$)", content_type, re.I):
        raise ValueError("read-multiple response is not multipart/mixed")
    match = re.search(
        r'(?:^|;)\s*boundary=(?:"([^"]+)"|([^;\s]+))', content_type, re.I)
    boundary = match.group(1) if match and match.group(1) \
        else (match.group(2) if match else None)
    if not boundary or "\r" in boundary or "\n" in boundary:
        raise ValueError("read-multiple response has no multipart boundary")
    return boundary


def _parse_http_headers(value: str) -> dict:
    headers: dict = {}
    if not value:
        return headers
    for line in value.split("\r\n"):
        separator = line.find(":")
        if separator <= 0:
            raise ValueError(f"Invalid multipart header: {line}")
        name = line[:separator].strip().lower()
        header_value = line[separator + 1:].strip()
        if name in headers:
            raise ValueError(f"Duplicate multipart header: {line}")
        headers[name] = header_value
    return headers


def _find_bytes(data: bytes, needle: bytes, offset: int) -> int:
    return data.find(needle, offset)


def _expect_bytes(data: bytes, offset: int, expected: bytes,
                  description: str) -> None:
    if data[offset:offset + len(expected)] != expected:
        raise ValueError(f"Invalid {description}")


def parse_read_multiple(data: bytes, content_type: str | None,
                        machine_id: str, requested_paths: list) -> list:
    """Port of TS parseReadMultiple: the multipart/mixed REPORT reply."""
    boundary = _multipart_boundary(content_type)
    marker = f"--{boundary}".encode()
    crlf = b"\r\n"
    header_end = b"\r\n\r\n"
    results: list = []
    offset = 0
    _expect_bytes(data, offset, marker, "multipart boundary")
    offset += len(marker)
    while True:
        if data[offset:offset + 2] == b"--":
            offset += 2
            if offset < len(data):
                _expect_bytes(data, offset, crlf,
                              "multipart closing newline")
                offset += len(crlf)
            if offset != len(data):
                raise ValueError(
                    "read-multiple response has data after its boundary")
            break
        _expect_bytes(data, offset, crlf, "multipart boundary newline")
        offset += len(crlf)
        outer_end = _find_bytes(data, header_end, offset)
        if outer_end < 0:
            raise ValueError("read-multiple part has incomplete headers")
        outer_headers = _parse_http_headers(
            data[offset:outer_end].decode("utf-8"))
        if (outer_headers.get("content-type", "").lower()
                != "application/http"):
            raise ValueError("read-multiple part is not application/http")
        offset = outer_end + len(header_end)
        response_end = _find_bytes(data, header_end, offset)
        if response_end < 0:
            raise ValueError(
                "read-multiple HTTP response has incomplete headers")
        response_lines = data[offset:response_end].decode(
            "utf-8").split("\r\n")
        match = re.match(r"^HTTP/1\.1\s+(\d{3})(?:\s|$)",
                         response_lines.pop(0) if response_lines else "")
        if not match:
            raise ValueError("read-multiple part has an invalid HTTP status")
        status = int(match.group(1))
        headers = _parse_http_headers("\r\n".join(response_lines))
        raw_length = headers.get("content-length")
        try:
            length = int(raw_length) if raw_length is not None else -1
        except ValueError:
            length = -1
        if length < 0:
            raise ValueError(
                "read-multiple part has an invalid Content-Length")
        href = headers.get("content-location")
        if not href:
            raise ValueError(
                "read-multiple part is missing Content-Location")
        path = machine_path_from_href(href, machine_id)
        expected_path = requested_paths[len(results)]
        if path != expected_path:
            raise ValueError(
                f"read-multiple returned {path or href}, "
                f"expected {expected_path}")
        offset = response_end + len(header_end)
        if offset + length > len(data):
            raise ValueError(
                f"read-multiple body is truncated for {path}")
        body = data[offset:offset + length]
        offset += length
        _expect_bytes(data, offset, crlf, "read-multiple body newline")
        offset += len(crlf)
        if status == 200:
            etag = headers.get("etag")
            file_content_type = headers.get("content-type")
            if not etag or not file_content_type:
                raise ValueError(
                    f"read-multiple omitted file metadata for {path}")
            results.append({"ok": True, "path": path, "status": 200,
                            "etag": etag,
                            "contentType": file_content_type,
                            "size": length, "body": body})
        else:
            results.append({"ok": False, "path": path, "status": status})
        _expect_bytes(data, offset, marker, "multipart boundary")
        offset += len(marker)
    if len(results) != len(requested_paths):
        raise ValueError(
            f"read-multiple returned {len(results)} of "
            f"{len(requested_paths)} results")
    return results


class MachineFiles:
    """Port of TS SyncedMachineFiles, transport-injected.

    `request` is the async transport callable described in the module
    docstring; with a RoolClient, pass `machine._files_transport` (the
    adapter RoolMachine installs as `machine.files`).
    """

    def __init__(self, machine_id: str, request):
        self.machine_id = machine_id
        self._request = request
        if not machine_id:
            raise ValueError("machineId is required")
        self.tree = self.synced_tree = SyncedFileTree()
        self._watch_task: asyncio.Task | None = None
        self._starting: asyncio.Task | None = None
        self._stopping = False
        self._sync_token: str | None = None
        self._current_sync_error: BaseException | None = None

    @property
    def is_watching(self) -> bool:
        return self._watch_task is not None

    @property
    def watch_error(self) -> BaseException | None:
        return self._current_sync_error

    def href(self, path: str = "") -> str:
        prefix = (f"/v2/machines/"
                  f"{urllib.parse.quote(self.machine_id, safe='')}/dav")
        if not path:
            return prefix
        return f"{prefix}/{encode_file_path(path)}"

    async def options(self, path: str = "") -> dict:
        status, headers, body = await self._request(
            self.href(path), "OPTIONS")
        await assert_status((status, headers, body), 204)
        allow = _hget(headers, "Allow") or ""
        dav = _hget(headers, "DAV") or ""
        tokens = {t.strip() for t in dav.split(",") if t.strip()}
        return {
            "methods": [m.strip() for m in allow.split(",") if m.strip()],
            "acceptsRanges": (_hget(headers, "Accept-Ranges") == "bytes"),
            "createsParents": "rool-create-parents" in tokens,
            "readsMultiple": "rool-read-multiple" in tokens,
            "synchronizes": "sync-collection" in tokens,
            "maxUploadBytes": _nonnegative_header_int(
                headers, "Rool-Max-Upload-Bytes"),
        }

    async def get_storage_usage(self) -> dict:
        status, headers, body = await self._request(
            self.href(), "PROPFIND",
            body=STORAGE_PROPFIND_BODY.encode("utf-8"),
            headers={"Content-Type": "application/xml; charset=utf-8",
                     "Depth": "0"})
        await assert_status((status, headers, body), 207)
        return parse_storage_usage(body.decode("utf-8", "replace"))

    async def read(self, path: str, options: dict | None = None) -> dict:
        """GET one path. Returns {"status", "headers", "body"} for
        statuses 200/206/304 (the TS SDK returns the Response; callers
        read what they need); raises FileError otherwise."""
        options = options or {}
        headers = condition_headers(options)
        if options.get("range"):
            headers["Range"] = range_header(options["range"])
        if options.get("if_range"):
            headers["If-Range"] = options["if_range"]
        if options.get("no_follow"):
            headers["Rool-No-Follow"] = "1"
        status, resp_headers, body = await self._request(
            self.href(path), "GET", headers=headers)
        if status in (200, 206, 304):
            return {"status": status, "headers": resp_headers,
                    "body": body}
        raise file_error(status, body)

    async def read_multiple(self, paths: list, options: dict | None = None):
        if not paths:
            return []
        options = options or {}
        headers = {"Content-Type": "application/xml; charset=utf-8"}
        if options.get("no_follow"):
            headers["Rool-No-Follow"] = "1"
        status, resp_headers, body = await self._request(
            self.href(), "REPORT",
            body=read_multiple_body(
                [self.href(p) for p in paths]).encode("utf-8"),
            headers=headers)
        await assert_status((status, resp_headers, body), 200)
        return parse_read_multiple(
            body, _hget(resp_headers, "Content-Type"),
            self.machine_id, paths)

    async def stat(self, path: str) -> dict:
        entries = await self._propfind(path, "0")
        for candidate in entries:
            if candidate["path"] == path:
                return candidate
        raise ValueError(f"PROPFIND did not return {path}")

    async def list(self, path: str = "", options: dict | None = None):
        options = options or {}
        depth = "infinity" if options.get("recursive") else "1"
        entries = await self._propfind(path, depth)
        if path:
            return [e for e in entries if e["path"] != path]
        return entries

    async def write(self, path: str, body, options: dict | None = None):
        """PUT. body: bytes (or str, UTF-8-encoded here). Returns the
        written file's metadata from the representation response."""
        options = options or {}
        if isinstance(body, str):
            body = body.encode("utf-8")
        headers = condition_headers(options)
        headers["Prefer"] = "return=representation"
        if options.get("content_type"):
            headers["Content-Type"] = options["content_type"]
        if options.get("create_parents"):
            headers["Rool-Create-Parents"] = (
                "private" if options["create_parents"] == "private" else "1")
        status, resp_headers, resp_body = await self._request(
            self.href(path), "PUT", body=body, headers=headers)
        await assert_status((status, resp_headers, resp_body), 200, 201)
        written = [c for c in parse_propfind(
            resp_body.decode("utf-8", "replace"), self.machine_id)
            if c["path"] == path]
        if not written:
            raise ValueError(f"PUT did not return metadata for {path}")
        return written[0]

    async def delete(self, path: str, options: dict | None = None) -> None:
        options = options or {}
        status, resp_headers, resp_body = await self._request(
            self.href(path), "DELETE",
            headers=condition_headers(options))
        await assert_status((status, resp_headers, resp_body), 204)

    async def delete_multiple(self, targets: list,
                              options: dict | None = None) -> list:
        options = options or {}
        results: list = [None] * len(targets)
        next_index = 0

        async def delete_next():
            nonlocal next_index
            while next_index < len(targets):
                index = next_index
                next_index += 1
                target = targets[index]
                request = target if isinstance(target, dict) \
                    else {"path": target}
                path = request["path"]
                preconditions = {k: v for k, v in request.items()
                                 if k != "path"}
                try:
                    await self.delete(path, preconditions)
                    results[index] = {"ok": True, "path": path}
                except Exception as exc:
                    results[index] = {"ok": False, "path": path,
                                      "error": exc}
        concurrency = min(DELETE_MULTIPLE_CONCURRENCY, len(targets))
        if concurrency:
            await asyncio.gather(
                *(delete_next() for _ in range(concurrency)))
        return results

    async def create_directory(self, path: str) -> None:
        status, resp_headers, resp_body = await self._request(
            self.href(path), "MKCOL")
        await assert_status((status, resp_headers, resp_body), 201)

    async def move(self, source: str, destination: str,
                   options: dict | None = None) -> dict:
        return await self._transfer("MOVE", source, destination,
                                    options or {}, "infinity")

    async def copy(self, source: str, destination: str,
                   options: dict | None = None) -> dict:
        options = options or {}
        depth = "0" if options.get("recursive") is False else "infinity"
        return await self._transfer("COPY", source, destination,
                                    options, depth)

    async def watch(self) -> None:
        """Start watching: full sync, then incremental long polls.
        Idempotent like the TS SDK."""
        if self._starting is not None:
            try:
                await asyncio.shield(self._starting)
            except asyncio.CancelledError:
                return
            return
        if self._watch_task is not None:
            return
        self._stopping = False
        self._starting = asyncio.ensure_future(self._initialize_sync())
        try:
            await asyncio.shield(self._starting)
        except asyncio.CancelledError:
            return
        except BaseException:
            self._watch_task = None
            raise
        finally:
            self._starting = None

    def unwatch(self) -> None:
        self._stopping = True
        if self._starting is not None:
            self._starting.cancel()
        if self._watch_task is not None:
            self._watch_task.cancel()
        self._watch_task = None
        self._sync_token = None

    async def _initialize_sync(self) -> None:
        report = await self._sync_collection(None)
        if report["status"] == "invalid":
            raise ValueError(
                "Initial sync-collection returned an invalid token")
        self.synced_tree.reconcile(
            [u["info"] for u in report["updates"]
             if u["info"] is not None])
        self._sync_token = report["token"]
        self._current_sync_error = None
        if self._stopping:
            return
        self._watch_task = asyncio.ensure_future(self._run_sync_loop())

    async def _run_sync_loop(self) -> None:
        retry_s = 0.25
        try:
            while not self._stopping:
                try:
                    token = self._sync_token
                    if not token:
                        raise RuntimeError(
                            "Machine file sync token is missing")
                    report = await self._sync_collection(
                        token, SYNC_WAIT_SECONDS)
                    if report["status"] == "invalid":
                        report = await self._sync_collection(None)
                        if report["status"] == "invalid":
                            raise RuntimeError(
                                "Initial sync-collection returned an "
                                "invalid token")
                        self.synced_tree.reconcile(
                            [u["info"] for u in report["updates"]
                             if u["info"] is not None])
                    else:
                        self.synced_tree.apply(report["updates"])
                    self._sync_token = report["token"]
                    self._current_sync_error = None
                    retry_s = 0.25
                    await asyncio.sleep(0)  # yield; stub transports reply fast
                except asyncio.CancelledError:
                    raise
                except BaseException as exc:
                    self._current_sync_error = exc
                    auth_shaped = (isinstance(exc, FileError)
                                   and exc.status == 401)
                    delay = (SYNC_AUTH_RETRY_MS if auth_shaped
                             else retry_s)
                    retry_s = min(retry_s * 2, SYNC_RETRY_MAX_MS)
                    await asyncio.sleep(delay)
        except asyncio.CancelledError:
            pass

    async def _sync_collection(self, token: str | None,
                               wait_seconds: float | None = None) -> dict:
        headers = {"Content-Type": "application/xml; charset=utf-8",
                   "Depth": "infinity"}
        if wait_seconds is not None:
            headers["Prefer"] = f"wait={int(wait_seconds)}"
        status, resp_headers, body = await self._request(
            self.href(), "REPORT",
            body=sync_collection_body(token).encode("utf-8"),
            headers=headers)
        text = body.decode("utf-8", "replace")
        if status == 403 and has_xml_element(text, "valid-sync-token"):
            return {"status": "invalid"}
        if status != 207:
            raise file_error(status, text)
        parsed = parse_sync_collection(text, self.machine_id)
        return {"status": "ok", **parsed}

    async def _propfind(self, path: str, depth: str) -> list[dict]:
        status, resp_headers, body = await self._request(
            self.href(path), "PROPFIND",
            body=PROPFIND_BODY.encode("utf-8"),
            headers={"Content-Type": "application/xml; charset=utf-8",
                     "Depth": depth})
        await assert_status((status, resp_headers, body), 207)
        return parse_propfind(body.decode("utf-8", "replace"),
                              self.machine_id)

    async def _transfer(self, method: str, source: str, destination: str,
                        options: dict, depth: str) -> dict:
        headers = condition_headers(options)
        headers["Depth"] = depth
        headers["Destination"] = self.href(destination)
        headers["Overwrite"] = "F" if options.get("overwrite") is False \
            else "T"
        status, resp_headers, resp_body = await self._request(
            self.href(source), method, headers=headers)
        await assert_status((status, resp_headers, resp_body), 201, 204)
        return {"source": source, "destination": destination,
                "overwritten": status == 204}


def create_machine_files(machine_id: str, request) -> MachineFiles:
    return MachineFiles(machine_id, request)
