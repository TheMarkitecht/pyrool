"""WebDAV drive access via a dedicated drive credential - the narrow,
external-host transport, retained for uses outside the SDK port.

History: this module began as pyrool's files/structured engine, ported
from mcp-cowork's `_dav_*` layer. The 2026-12-04 refactor aligned
pyrool with the TypeScript SDK design instead: machine.files /
machine.collections / machine.objects (files.py + structured.py) run on
the OAuth client transport against the machine-scoped DAV endpoint -
exactly what the TS SDK's files.js and structured.js do.

What remains here is deliberately narrow:
- DriveConfig + request/read_file/write_file: generic DAV over a
  dedicated WebDAV credential ("user:password" basic or a token),
  aimed at the EXTERNAL files host (https://<id>.files.rool.cloud/,
  root /rool-drive). Verified live: API-created credentials are
  rejected on the machine-scoped api.rool.dev endpoint and cannot
  reach /space, so this transport serves the external host only.
- The XML text helpers shared with files.py (pure string utilities,
  ported from files.js).
- The legacy SyncedFiles watcher (DriveConfig-based), kept because it
  works against any DAV endpoint the credential can reach, including
  external hosts where the SDK's machine.files cannot go.

Keep new SDK work in files.py; add here only what genuinely needs the
credential path. See README "Coverage" for the boundary.
"""

from __future__ import annotations

import asyncio
import base64
import re
import urllib.parse

import aiohttp

__all__ = [
    "DriveConfig", "DriveError", "normalize_rel", "url_path",
    "auth_headers", "map_status", "request", "extract_etag",
    "read_file", "write_file",
    # XML / PROPFIND helpers (ported from files.js; shared with
    # structured.py, which imports them from here)
    "encode_xml", "has_xml_element", "xml_elements", "xml_self_closing",
    "required_xml_element", "required_xml_text", "optional_xml_text",
    "xml_unescape", "machine_path_from_href", "parse_propfind",
    "file_access_from_response", "parse_sync_collection",
    "sync_collection_body",
    # drive watching (port of files.js SyncedMachineFiles)
    "SyncedFiles", "SyncedFileTree", "same_file_info", "parent_path",
]


class DriveError(Exception):
    """Structured error, payload mirrors mcp-cowork's ToolError payload."""

    def __init__(self, payload):
        super().__init__(payload.get("error", "drive_error"))
        self.payload = payload


class DriveConfig:
    """Connection settings for the Rool drive API.

    api_base is either the external files endpoint
    (https://<host>.files.rool.cloud/, whose root is /rool-drive) or the
    machine-scoped API path (https://api.rool.app/v2/machines/<id>/dav/
    NOTE: only the machine-scoped path reaches /space; the external
    endpoint serves /rool-drive only (see structured.py).
    rool-drive); the /rool-drive suffix is stripped into api_prefix.
    """

    def __init__(self, api_base, credential="", auth_mode="basic",
                 timeout=90.0):
        self._session: aiohttp.ClientSession | None = None
        self.api_base = str(api_base)
        self.auth_mode = str(auth_mode)
        self.rool_credential = credential
        self.timeout = float(timeout)
        u = urllib.parse.urlsplit(self.api_base)
        if u.scheme != "https" or not u.hostname:
            raise ValueError("api_base must be an https URL")
        self.api_host = u.hostname
        self.api_port = u.port or 443
        self.api_prefix = (u.path or "").rstrip("/")
        if self.api_prefix.endswith("/rool-drive"):
            self.api_prefix = self.api_prefix[: -len("/rool-drive")]
        if self.auth_mode not in ("basic", "token"):
            raise ValueError("auth_mode must be basic or token")

    async def aclose(self) -> None:
        """Release the shared aiohttp session."""
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def _aiohttp_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout))
        return self._session


def normalize_rel(rel):
    """Drive-relative path validation. Accepts a leading "/rool-drive/" and
    strips it; rejects empty segments, ".", ".." and NUL so no argument can
    address anything outside the drive."""
    if not rel or not isinstance(rel, str):
        raise DriveError({"error": "malformed_request",
                          "reason": "drive_path is required"})
    p = rel.strip()
    if p == "/rool-drive":
        p = ""
    elif p.startswith("/rool-drive/"):
        p = p[len("/rool-drive/"):]
    while p.startswith("/"):
        p = p[1:]
    if not p:
        raise DriveError({"error": "malformed_request",
                          "reason": "drive_path is required"})
    for seg in p.split("/"):
        if not seg or seg in (".", "..") or "\0" in seg:
            raise DriveError({"error": "malformed_request",
                              "reason": "drive_path escapes the Rool drive",
                              "drive_path": rel})
    return p


def url_path(cfg, rel):
    """Percent-encode each segment and join onto the api_base path prefix
    (empty for the external files endpoint, whose root is /rool-drive).
    Always emits an origin-form path: leading "/" survives an empty prefix."""
    return cfg.api_prefix + "/" + "/".join(
        urllib.parse.quote(s, safe="")
        for s in normalize_rel(rel).split("/"))


def auth_headers(cfg):
    cred = getattr(cfg, "rool_credential", "")
    if cfg.auth_mode == "token":
        return {"Authorization": "Bearer " + cred, "X-Rool-Token": cred}
    if ":" not in cred:
        raise DriveError({"error": "rool_api_auth",
                          "reason": "basic credential must be user:password"})
    user, pw = cred.split(":", 1)
    tok = base64.b64encode((user + ":" + pw).encode("utf-8")).decode("ascii")
    return {"Authorization": "Basic " + tok}


def map_status(status, snippet, rel):
    """HTTP status -> structured DriveError (codes identical to mcp-cowork)."""
    if status == 401:
        e = "rool_api_auth"
    elif status == 404:
        e = "rool_api_not_found"
    elif status in (409, 412):
        e = "rool_api_conflict"
    elif 500 <= status < 600:
        e = "rool_api_server"
    else:
        e = "rool_api_error"
    return DriveError({"error": e, "status": status, "drive_path": rel,
                       "detail": snippet[:300]})


async def request(cfg, method, rel, headers=None, body=None,
                  expect_ok=(200, 201, 204, 206, 207)):
    """One-shot request against the Rool drive API. Returns the open
    aiohttp response; the caller must read/release() it. Errors map to
    structured DriveErrors."""
    urlpath = url_path(cfg, rel)
    hdrs = auth_headers(cfg)
    if headers:
        hdrs.update(headers)
    url = f"https://{cfg.api_host}:{cfg.api_port}{urlpath}"
    session = await cfg._aiohttp_session()
    try:
        response = await session.request(method, url, data=body, headers=hdrs)
    except (OSError, aiohttp.ClientError) as exc:
        raise DriveError({"error": "rool_api_unreachable",
                          "api_base": cfg.api_base,
                          "reason": "%s: %s" % (type(exc).__name__, exc)})
    if response.status not in expect_ok:
        snippet = ""
        try:
            snippet = (await response.content.read(2000)) \
                .decode("utf-8", "replace")
        except Exception:
            pass
        await response.release()
        raise map_status(response.status, snippet, rel)
    return response


def extract_etag(propfind_xml):
    m = re.search(r"<(?:[A-Za-z0-9_.-]+:)?getetag[^>]*>([^<]+)<",
                  propfind_xml)
    return m.group(1) if m else None


async def read_file(cfg, rel):
    """GET a whole drive file as bytes (convenience wrapper over request)."""
    resp = await request(cfg, "GET", rel)
    try:
        return await resp.read()
    finally:
        await resp.release()


async def write_file(cfg, rel, data, content_type="application/octet-stream"):
    """PUT bytes to a drive path (convenience wrapper over request)."""
    resp = await request(cfg, "PUT", rel,
                         headers={"Content-Type": content_type}, body=data)
    try:
        await resp.read()
    finally:
        await resp.release()


# --- XML / PROPFIND parsing (ported from files.js; shared with structured.py)


def encode_xml(value: str) -> str:
    return (value.replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def has_xml_element(xml: str, name: str) -> bool:
    return bool(xml_elements(xml, name)) or xml_self_closing(xml, name)


def xml_elements(xml: str, name: str) -> list[str]:
    pattern = (r"<(?:[A-Za-z_][\w.-]*:)?" + name +
               r"\b[^>]*>([\s\S]*?)</(?:[A-Za-z_][\w.-]*:)?" + name + ">")
    return re.findall(pattern, xml, re.IGNORECASE)


def xml_self_closing(xml: str, name: str) -> bool:
    return bool(re.search(
        r"<(?:[A-Za-z_][\w.-]*:)?" + name + r"\b[^>]*/\s*>", xml,
        re.IGNORECASE))


def required_xml_element(xml: str, name: str) -> str:
    values = xml_elements(xml, name)
    if values:
        return values[0]
    if xml_self_closing(xml, name):
        return ""
    raise ValueError(f"PROPFIND response has no DAV:{name}")


def required_xml_text(xml: str, name: str) -> str:
    value = xml_unescape(
        re.sub(r"<[^>]*>", "", required_xml_element(xml, name)))
    if not value:
        raise ValueError(f"PROPFIND response has empty DAV:{name}")
    return value


def optional_xml_text(xml: str, name: str) -> str | None:
    values = xml_elements(xml, name)
    if not values:
        return None
    return xml_unescape(re.sub(r"<[^>]*>", "", values[0])) or None


def xml_unescape(value: str) -> str:
    return (value.replace("&lt;", "<").replace("&gt;", ">")
            .replace("&quot;", '"').replace("&apos;", "'")
            .replace("&amp;", "&"))


def machine_path_from_href(href: str, machine_id: str | None) -> str | None:
    """Port of files.js machinePathFromHref: /v2/machines/<id>/dav/<path>
    for machine-scoped endpoints; a bare /space|/rool-drive/... path for
    the external files endpoint (documented pyrool extension)."""
    parsed = urllib.parse.urlsplit(href)
    encoded_parts = parsed.path.split("/")
    if encoded_parts and encoded_parts[0] == "":
        encoded_parts = encoded_parts[1:]
    if encoded_parts and encoded_parts[-1] == "":
        encoded_parts.pop()
    parts = [urllib.parse.unquote(p) for p in encoded_parts]
    if machine_id and len(parts) >= 4 and parts[0] == "v2" \
            and parts[1] == "machines" and parts[2] == machine_id \
            and parts[3] == "dav":
        parts = parts[4:]
    path_parts = parts
    if not path_parts:
        return None
    if path_parts[0] not in ("space", "rool-drive"):
        raise ValueError(f"PROPFIND returned an unsupported machine path: {href}")
    for part in path_parts:
        if not part or part in (".", "..") or "/" in part:
            raise ValueError(f"PROPFIND returned an invalid machine path: {href}")
    return "/" + "/".join(path_parts)


ACCESS_AUDIENCES = ["resource-owner", "machine-admins",
                    "machine-editors", "machine-members"]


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


def parse_propfind(xml: str, machine_id: str | None = None) -> list[dict]:
    """Parse a 207 multistatus into file entries (ported from
    parsePropfind/fileInfoFromResponse)."""
    entries = []
    for response_xml in xml_elements(xml, "response"):
        try:
            href = required_xml_text(response_xml, "href")
            path = machine_path_from_href(href, machine_id)
            info = _file_info_from_response(response_xml, path)
        except ValueError:
            continue
        if info is not None:
            entries.append(info)
    return entries


def _file_info_from_response(response_xml: str, path: str | None) -> dict | None:
    """Port of fileInfoFromResponse (machinePathFromHref already applied)."""
    if not path:
        return None
    base = {
        "path": path,
        "name": required_xml_text(response_xml, "displayname"),
        "etag": required_xml_text(response_xml, "getetag"),
        "createdAt": required_xml_text(response_xml, "creationdate"),
        "lastModified": required_xml_text(response_xml, "getlastmodified"),
        "ownerId": optional_xml_text(response_xml, "owner-id"),
    }
    # Deviation from files.js: access is parsed when present but None when
    # absent. The TS SDK only ever talks to the machine-scoped endpoint,
    # where r:access is always included; pyrool also serves the external
    # files endpoint, which may omit it.
    if has_xml_element(response_xml, "access"):
        base["access"] = file_access_from_response(response_xml)
    else:
        base["access"] = None
    if xml_elements(response_xml, "resourcetype") and \
            re.search(r"<(?:[\w.-]+:)?collection\b", response_xml):
        base["kind"] = "directory"
    else:
        raw_size = required_xml_text(response_xml, "getcontentlength")
        try:
            size = int(raw_size)
        except ValueError:
            raise ValueError(
                f"PROPFIND returned invalid size {raw_size} for {path}")
        base.update({"kind": "file", "size": size,
                     "contentType":
                         required_xml_text(response_xml, "getcontenttype")})
    return base


def parse_sync_collection(xml: str, machine_id: str | None = None) -> dict:
    """Parse a sync-collection REPORT 207 (ported from parseSyncCollection):
    {"token": str, "updates": [{"path", "info"}|{"path", "info": None}]}.
    info None marks a deletion."""
    token = required_xml_text(xml, "sync-token")
    updates = []
    for response_xml in xml_elements(xml, "response"):
        href = required_xml_text(response_xml, "href")
        path = machine_path_from_href(href, machine_id)
        if not path:
            continue
        has_properties = has_xml_element(response_xml, "propstat")
        deleted = (not has_properties and
                   re.search(r"HTTP/1\.1\s+404\s+Not Found", response_xml,
                             re.IGNORECASE))
        if deleted:
            updates.append({"path": path, "info": None})
            continue
        info = _file_info_from_response(response_xml, path)
        if info is None:
            raise ValueError(f"sync-collection omitted metadata for {path}")
        updates.append({"path": path, "info": info})
    return {"token": token, "updates": updates}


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


def sync_collection_body(token: str | None) -> str:
    """Port of files.js syncCollectionBody."""
    token_xml = (f"  <d:sync-token>{encode_xml(token)}</d:sync-token>\n"
                 if token else "")
    return ("<?xml version=\"1.0\" encoding=\"utf-8\"?>\n"
            "<d:sync-collection xmlns:d=\"DAV:\">\n"
            f"{token_xml}"
            "  <d:sync-level>infinite</d:sync-level>\n"
            "  <d:prop>" + FILE_PROPERTIES + "\n  </d:prop>\n"
            "</d:sync-collection>")


def clone_file_info(info: dict) -> dict:
    out = dict(info)
    access = info.get("access")
    out["access"] = (None if access is None else {
        "currentUser": dict(access["currentUser"]),
        "readableBy": list(access["readableBy"]),
        "writableBy": list(access["writableBy"]),
    })
    return out


def same_file_info(current: dict | None, next_info: dict) -> bool:
    """Port of files.js sameFileInfo."""
    if not current or current["kind"] != next_info["kind"]:
        return False
    for key in ("etag", "name", "createdAt", "lastModified", "ownerId"):
        if current.get(key) != next_info.get(key):
            return False
    ca, na = current.get("access"), next_info.get("access")
    if (ca is None) != (na is None):
        return False
    if ca is not None:
        if ca["currentUser"] != na["currentUser"]:
            return False
        if ca["readableBy"] != na["readableBy"]:
            return False
        if ca["writableBy"] != na["writableBy"]:
            return False
    if current["kind"] == "directory" or next_info["kind"] == "directory":
        return True
    return current["size"] == next_info["size"] and \
        current["contentType"] == next_info["contentType"]


def parent_path(path: str) -> str | None:
    separator = path.rfind("/")
    if separator == 0:
        return None
    return path[:separator]


# --- drive watching (port of files.js SyncedMachineFileTree +
#     SyncedMachineFiles; long-polling sync-collection REPORT) ----------------

SYNC_WAIT_SECONDS = 30
SYNC_RETRY_MAX_MS = 5.0
# See events.py: auth failures need a sign-in or auth-server recovery, so
# the sync loop backs off much further for them than for transient errors.
SYNC_AUTH_RETRY_MS = 60.0


class SyncedFileTree:
    """Local mirror of the drive tree, rebuilt from a full sync and then
    updated from incremental reports; emits change sets to subscribers
    (ported from SyncedMachineFileTree)."""

    def __init__(self):
        self._entries: dict[str, dict] = {}
        self._listeners: set = set()

    def get(self, path: str) -> dict | None:
        info = self._entries.get(path)
        return clone_file_info(info) if info else None

    def etag(self, path: str) -> str | None:
        info = self._entries.get(path)
        return info["etag"] if info else None

    def list(self, path: str = "", recursive: bool = False) -> list[dict]:
        entries = [e for e in self._entries.values()
                   if self._matches(e["path"], path, recursive)]
        entries.sort(key=lambda e: e["path"])
        return [clone_file_info(e) for e in entries]

    @staticmethod
    def _matches(entry_path: str, path: str, recursive: bool) -> bool:
        if not path:
            return recursive or parent_path(entry_path) is None
        if entry_path == path or not entry_path.startswith(path + "/"):
            return False
        return recursive or parent_path(entry_path) == path

    def subscribe(self, listener) -> "callable":
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    def reconcile(self, next_entries: list[dict]) -> dict:
        next_map = {e["path"]: clone_file_info(e) for e in next_entries}
        changed = [e["path"] for e in next_entries
                   if not same_file_info(self._entries.get(e["path"]), e)]
        deleted = [p for p in self._entries if p not in next_map]
        self._entries = next_map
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


class SyncedFiles:
    """Drive watcher: keeps a SyncedFileTree in step with the server using
    long-polling sync-collection REPORTs (port of files.js
    SyncedMachineFiles).

    Usage (async):

        sync = SyncedFiles(cfg, machine_id)
        unsubscribe = sync.tree.subscribe(lambda change: ...)
        await sync.watch()          # full sync, then incremental loop
        ...                         # tree.list()/get()/etag() stay fresh
        sync.unwatch()
        await cfg.aclose()

    asyncio port: the sync loop is one asyncio task; `unwatch()` cancels
    it (the TS SDK aborts an in-flight fetch via AbortController, which
    lands the same way). `watch()` must run inside an event loop.
    """

    def __init__(self, cfg: DriveConfig, machine_id: str,
                 request_fn=None):
        if not machine_id:
            raise ValueError("machineId is required")
        self._cfg = cfg
        self._machine_id = machine_id
        # TS takes the request callable in the constructor; pyrool defaults
        # to the internal DAV REPORT call and lets tests inject a stub.
        self._request = request_fn or self._dav_report
        self.tree = SyncedFileTree()
        self._loop_task: asyncio.Task | None = None
        self._starting: asyncio.Task | None = None
        self._stopping = False
        self._token: str | None = None
        self._sync_error: BaseException | None = None

    @property
    def is_watching(self) -> bool:
        return self._loop_task is not None

    @property
    def watch_error(self) -> BaseException | None:
        return self._sync_error

    async def watch(self) -> None:
        """Start watching: full sync, then incremental long polls. Idempotent
        like the TS SDK (a concurrent start is awaited; an already-running
        watcher is left alone)."""
        if self._starting is not None:
            try:
                await asyncio.shield(self._starting)
            except asyncio.CancelledError:
                return  # unwatch() during a concurrent start
            return
        if self._loop_task is not None:
            return
        self._stopping = False
        self._starting = asyncio.ensure_future(self._initialize())
        try:
            await asyncio.shield(self._starting)
        except asyncio.CancelledError:
            return  # unwatch() during start
        except BaseException:
            self._starting = None
            raise
        finally:
            self._starting = None

    def unwatch(self) -> None:
        self._stopping = True
        if self._starting is not None:
            self._starting.cancel()
        if self._loop_task is not None:
            self._loop_task.cancel()
        self._loop_task = None
        self._token = None

    async def _initialize(self) -> None:
        report = await self._sync_collection(None)
        if report["status"] == "invalid":
            raise ValueError(
                "Initial sync-collection returned an invalid token")
        self.tree.reconcile(
            [u["info"] for u in report["updates"] if u["info"] is not None])
        self._token = report["token"]
        self._sync_error = None
        if self._stopping:
            return
        self._loop_task = asyncio.ensure_future(self._run_sync_loop())

    async def _run_sync_loop(self) -> None:
        retry_ms = 0.25
        try:
            while not self._stopping:
                try:
                    token = self._token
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
                        self.tree.reconcile(
                            [u["info"] for u in report["updates"]
                             if u["info"] is not None])
                    else:
                        self.tree.apply(report["updates"])
                    self._token = report["token"]
                    self._sync_error = None
                    retry_ms = 0.25
                except asyncio.CancelledError:
                    raise
                except BaseException as exc:
                    self._sync_error = exc
                    auth_shaped = (isinstance(exc, DriveError) and
                                   exc.payload.get("error") ==
                                   "rool_api_auth")
                    delay = SYNC_AUTH_RETRY_MS if auth_shaped else retry_ms
                    retry_ms = min(retry_ms * 2, SYNC_RETRY_MAX_MS)
                    await asyncio.sleep(delay)
        except asyncio.CancelledError:
            pass

    async def _sync_collection(self, token: str | None,
                               wait_seconds: float | None = None) -> dict:
        status, body = await self._request(token, wait_seconds)
        if status == 403 and has_xml_element(body, "valid-sync-token"):
            return {"status": "invalid"}
        if status != 207:
            raise map_status(status, body, "")
        parsed = parse_sync_collection(body, self._machine_id)
        return {"status": "ok", **parsed}

    async def _dav_report(self, token, wait_seconds):
        """The REPORT request itself, against the drive root."""
        cfg = self._cfg
        headers = {"Content-Type": "application/xml; charset=utf-8",
                   "Depth": "infinity", **auth_headers(cfg)}
        if wait_seconds is not None:
            headers["Prefer"] = f"wait={int(wait_seconds)}"
        url = (f"https://{cfg.api_host}:{cfg.api_port}"
               f"{cfg.api_prefix}/")
        session = await cfg._aiohttp_session()
        try:
            response = await session.request(
                "REPORT", url, data=sync_collection_body(token).encode(),
                headers=headers)
        except (OSError, aiohttp.ClientError) as exc:
            raise DriveError({"error": "rool_api_unreachable",
                              "api_base": cfg.api_base,
                              "reason": f"{type(exc).__name__}: {exc}"})
        try:
            body = (await response.read()).decode("utf-8", "replace")
            return response.status, body
        finally:
            await response.release()
