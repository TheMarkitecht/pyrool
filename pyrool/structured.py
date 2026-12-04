"""/space collections & objects API, ported from @rool-dev/sdk
dist/structured.js (plus the PROPFIND/DAV helpers it leans on from
dist/files.js).

Sits on pyrool.files (the WebDAV drive port). Endpoints used:
PROPFIND (list/stat), GET/PUT/DELETE/MOVE with If-Match / If-None-Match
concurrency headers, and Rool's Rool-Create-Parents / Prefer:
return=representation conventions.

IMPORTANT — endpoint reachability: /space is NOT reachable through the
external files endpoint (https://<host>.files.rool.cloud/, which serves
/rool-drive only). Structured access requires the machine-scoped API
path, https://api.rool.app/v2/machines/<id>/dav/, and a credential with
access to it. Pass that machine id to the Structured constructor.

asyncio port: every network method is a coroutine; remove_multiple()
runs its deletes concurrently on the event loop instead of a thread pool.

Documented deviations from the TypeScript SDK:
- get_multiple() reads files sequentially instead of using the SDK's
  read-multiple multipart endpoint.
- collections.list() always re-reads each .schema.json after listing
  (no live watch cache; the TS version uses the tree cache when watching).
- machine_path_from_href accepts bare drive paths (external files endpoint)
  in addition to machine-scoped /v2/machines/<id>/dav/... hrefs.
"""

from __future__ import annotations

import asyncio
import json
import re
import urllib.parse

from . import files
from .files import DriveConfig, DriveError

COLLECTION_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]*$")
OBJECT_RE = re.compile(
    r"^/space/([a-zA-Z][a-zA-Z0-9_-]*)/([a-zA-Z0-9][a-zA-Z0-9_-]*)\.json$")
MULTIPLE_REMOVE_CONCURRENCY = 8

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
PROPFIND_BODY = ('<?xml version="1.0" encoding="utf-8"?>\n'
                 '<d:propfind xmlns:d="DAV:">\n'
                 f"  <d:prop>{FILE_PROPERTIES}\n"
                 "  </d:prop>\n"
                 "</d:propfind>")


# --- pure path/name helpers (ported verbatim) ------------------------------

def validate_collection_name(name: str) -> None:
    if not COLLECTION_RE.match(name):
        raise ValueError(
            "Collection name must start with a letter and contain only "
            "letters, digits, hyphens, and underscores: %s" % name)


def collection_path(name: str) -> str:
    validate_collection_name(name)
    return f"/space/{name}"


def schema_path(name: str) -> str:
    return f"{collection_path(name)}/.schema.json"


def collection_name_from_schema_path(path: str) -> str | None:
    match = re.match(r"^/space/([^/]+)/\.schema\.json$", path)
    if not match or not COLLECTION_RE.match(match.group(1)):
        return None
    return match.group(1)


def is_object_path(path: str) -> bool:
    return bool(OBJECT_RE.match(path))


def parse_object_path(path: str) -> dict | None:
    match = OBJECT_RE.match(path)
    return {"collection": match.group(1), "basename": match.group(2)} \
        if match else None


def require_object_path(path: str) -> None:
    if is_object_path(path):
        return
    raise ValueError(
        "Object path must be /space/<collection>/<basename>.json: %s" % path)


def serialize_json_object(value, label: str) -> str:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object")
    return json.dumps(value)


def parse_json_object(data: bytes, label: str) -> dict:
    try:
        value = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{label} is not valid JSON: {exc}")
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object")
    return value


def apply_patch(body: dict, patch: dict) -> dict:
    """Ports patchObject's merge rule: a None patch value deletes the key."""
    for key, value in patch.items():
        if value is None:
            body.pop(key, None)
        else:
            body[key] = value
    return body


def collection_from_file(entry: dict) -> dict:
    name = collection_name_from_schema_path(entry["path"])
    if not name:
        raise ValueError(f"Invalid collection schema path: {entry['path']}")
    return {"name": name,
            "path": collection_path(name),
            "definition": parse_json_object(entry["body"], f"Collection {name}"),
            "etag": entry["etag"]}


def object_from_file(entry: dict) -> dict:
    return {"path": entry["path"],
            "body": parse_json_object(entry["body"], f"Object {entry['path']}")}


# --- PROPFIND/XML parsing (ported from files.js) ---------------------------

def _xml_elements(xml: str, name: str) -> list[str]:
    pattern = (r"<(?:[A-Za-z_][\w.-]*:)?" + name +
               r"\b[^>]*>([\s\S]*?)</(?:[A-Za-z_][\w.-]*:)?" + name + ">")
    return re.findall(pattern, xml, re.IGNORECASE)


def _xml_self_closing(xml: str, name: str) -> bool:
    return bool(re.search(
        r"<(?:[A-Za-z_][\w.-]*:)?" + name + r"\b[^>]*/\s*>", xml,
        re.IGNORECASE))


def _required_xml_element(xml: str, name: str) -> str:
    values = _xml_elements(xml, name)
    if values:
        return values[0]
    if _xml_self_closing(xml, name):
        return ""
    raise ValueError(f"PROPFIND response has no DAV:{name}")


def _required_xml_text(xml: str, name: str) -> str:
    value = _xml_unescape(
        re.sub(r"<[^>]*>", "", _required_xml_element(xml, name)))
    if not value:
        raise ValueError(f"PROPFIND response has empty DAV:{name}")
    return value


def _optional_xml_text(xml: str, name: str) -> str | None:
    values = _xml_elements(xml, name)
    if not values:
        return None
    return _xml_unescape(re.sub(r"<[^>]*>", "", values[0])) or None


def _xml_unescape(value: str) -> str:
    return (value.replace("&lt;", "<").replace("&gt;", ">")
            .replace("&quot;", '"').replace("&apos;", "'")
            .replace("&amp;", "&"))


def machine_path_from_href(href: str, machine_id: str | None) -> str | None:
    """Port of files.js machinePathFromHref: /v2/machines/<id>/dav/<path>
    for machine-scoped endpoints; a bare /space|/rool-drive/... path for
    the external files endpoint (documented extension)."""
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


def parse_propfind(xml: str, machine_id: str | None = None) -> list[dict]:
    """Parse a 207 multistatus into file entries (ported from
    fileInfoFromResponse)."""
    entries = []
    for response_xml in _xml_elements(xml, "response"):
        try:
            href = _required_xml_text(response_xml, "href")
            path = machine_path_from_href(href, machine_id)
        except ValueError:
            continue
        if not path:
            continue
        base = {
            "path": path,
            "name": _required_xml_text(response_xml, "displayname"),
            "etag": _required_xml_text(response_xml, "getetag"),
            "createdAt": _required_xml_text(response_xml, "creationdate"),
            "lastModified": _required_xml_text(response_xml, "getlastmodified"),
            "ownerId": _optional_xml_text(response_xml, "owner-id"),
        }
        if _xml_elements(response_xml, "resourcetype") and \
                re.search(r"<(?:[\w.-]+:)?collection\b", response_xml):
            base["kind"] = "directory"
        else:
            raw_size = _required_xml_text(response_xml, "getcontentlength")
            try:
                size = int(raw_size)
            except ValueError:
                raise ValueError(
                    f"PROPFIND returned invalid size {raw_size} for {path}")
            base.update({"kind": "file", "size": size,
                         "contentType":
                             _required_xml_text(response_xml, "getcontenttype")})
        entries.append(base)
    return entries


# --- the structured API -----------------------------------------------------

class Structured:
    """Collections and objects on /space, over the WebDAV drive API."""

    def __init__(self, cfg: DriveConfig, machine_id: str | None = None):
        self.cfg = cfg
        self.machine_id = machine_id
        self.collections = _Collections(self)
        self.objects = _Objects(self)

    # -- DAV primitives ------------------------------------------------------

    async def _propfind(self, rel: str, depth: str) -> list[dict]:
        resp = await files.request(
            self.cfg, "PROPFIND", rel,
            headers={"Content-Type": "application/xml; charset=utf-8",
                     "Depth": depth},
            body=PROPFIND_BODY.encode(), expect_ok=(207,))
        try:
            xml = (await resp.read()).decode("utf-8", "replace")
        finally:
            await resp.release()
        return parse_propfind(xml, self.machine_id)

    async def _stat(self, rel: str) -> dict:
        entries = await self._propfind(rel, "0")
        for entry in entries:
            if entry["path"] == _norm_for_match(rel):
                return entry
        raise ValueError(f"PROPFIND did not return {rel}")

    async def _read(self, rel: str) -> dict | None:
        """GET with etag; None on 404 (ports readFile/readOptionalFile)."""
        try:
            resp = await files.request(self.cfg, "GET", rel)
        except DriveError as exc:
            if exc.payload.get("error") == "rool_api_not_found":
                return None
            raise
        try:
            body = await resp.read()
            etag = resp.headers.get("ETag")
        finally:
            await resp.release()
        if not etag:
            raise ValueError(f"Machine file response omitted ETag for {rel}")
        return {"path": rel, "etag": etag, "body": body}

    async def _write(self, rel: str, text: str, *, if_none_match: str | None = None,
                     if_match: str | None = None, create_parents: bool = False) -> dict:
        headers = {"Prefer": "return=representation",
                   "Content-Type": "application/json"}
        if if_none_match:
            headers["If-None-Match"] = if_none_match
        if if_match:
            headers["If-Match"] = if_match
        if create_parents:
            headers["Rool-Create-Parents"] = "1"
        resp = await files.request(
            self.cfg, "PUT", rel, headers=headers, body=text.encode("utf-8"))
        try:
            xml = (await resp.read()).decode("utf-8", "replace")
        finally:
            await resp.release()
        written = [e for e in parse_propfind(xml, self.machine_id)
                   if e["path"] == _norm_for_match(rel)]
        if not written:
            raise ValueError(f"PUT did not return metadata for {rel}")
        return written[0]

    async def _delete(self, rel: str, if_match: str | None = None) -> None:
        headers = {"If-Match": if_match} if if_match else {}
        resp = await files.request(self.cfg, "DELETE", rel, headers=headers,
                                   expect_ok=(204,))
        try:
            await resp.read()
        finally:
            await resp.release()

    async def _move(self, source: str, destination: str, *,
                    if_match: str | None = None, overwrite: bool = False) -> dict:
        dest_url = (f"https://{self.cfg.api_host}"
                    f"{files.url_path(self.cfg, destination)}")
        headers = {"Depth": "infinity", "Destination": dest_url,
                   "Overwrite": "T" if overwrite else "F"}
        if if_match:
            headers["If-Match"] = if_match
        resp = await files.request(self.cfg, "MOVE", source, headers=headers,
                                   expect_ok=(201, 204))
        try:
            await resp.read()
        finally:
            await resp.release()
        return {"source": source, "destination": destination,
                "overwritten": resp.status == 204}


def _norm_for_match(rel: str) -> str:
    p = rel.rstrip("/")
    return p if p.startswith("/") else "/" + p


class _Collections:
    def __init__(self, structured: Structured):
        self.s = structured

    async def list(self) -> list[dict]:
        entries = await self.s._propfind("/space", "infinity")
        schema_paths = [e["path"] for e in entries
                        if e["kind"] == "file"
                        and collection_name_from_schema_path(e["path"])]
        out = []
        for path in schema_paths:
            file = await self.s._read(path)
            if file:
                out.append(collection_from_file(file))
        return out

    async def get(self, name: str) -> dict | None:
        file = await self.s._read(schema_path(name))
        return collection_from_file(file) if file else None

    async def create(self, name: str, definition: dict) -> dict:
        text = serialize_json_object(definition, f"Collection {name}")
        await self.s._write(schema_path(name), text, if_none_match="*",
                            create_parents=True)
        file = await self.s._read(schema_path(name))
        return collection_from_file(file)

    async def replace(self, name: str, definition: dict) -> dict:
        stat = await self.s._stat(schema_path(name))
        text = serialize_json_object(definition, f"Collection {name}")
        await self.s._write(schema_path(name), text, if_match=stat["etag"])
        file = await self.s._read(schema_path(name))
        return collection_from_file(file)

    async def remove(self, name: str) -> None:
        await self.s._delete(collection_path(name))


class _Objects:
    def __init__(self, structured: Structured):
        self.s = structured

    async def list(self, collection: str | None = None) -> list[str]:
        if collection is not None:
            validate_collection_name(collection)
        entries = await self.s._propfind("/space", "infinity")
        out = []
        for entry in entries:
            parsed = parse_object_path(entry["path"])
            if not parsed or entry["kind"] != "file":
                continue
            if collection and parsed["collection"] != collection:
                continue
            out.append(entry["path"])
        return out

    async def get(self, path: str) -> dict | None:
        require_object_path(path)
        file = await self.s._read(path)
        return object_from_file(file) if file else None

    async def create(self, path: str, body: dict) -> dict:
        require_object_path(path)
        await self.s._write(path, serialize_json_object(body, f"Object {path}"),
                            if_none_match="*", create_parents=True)
        return object_from_file(await self.s._read(path))

    async def replace(self, path: str, body: dict) -> dict:
        require_object_path(path)
        stat = await self.s._stat(path)
        await self.s._write(path, serialize_json_object(body, f"Object {path}"),
                            if_match=stat["etag"])
        return object_from_file(await self.s._read(path))

    async def patch(self, path: str, patch: dict) -> dict:
        require_object_path(path)
        current = await self.s._read(path)
        if current is None:
            raise DriveError({"error": "rool_api_not_found",
                              "drive_path": path})
        body = parse_json_object(current["body"], f"Object {path}")
        apply_patch(body, patch)
        await self.s._write(path, serialize_json_object(body, f"Object {path}"),
                            if_match=current["etag"])
        return object_from_file(await self.s._read(path))

    async def move(self, source: str, destination: str,
                   overwrite: bool = False) -> dict:
        require_object_path(source)
        require_object_path(destination)
        stat = await self.s._stat(source)
        await self.s._move(source, destination, if_match=stat["etag"],
                           overwrite=overwrite)
        return object_from_file(await self.s._read(destination))

    async def remove(self, path: str) -> None:
        require_object_path(path)
        stat = await self.s._stat(path)
        await self.s._delete(path, if_match=stat["etag"])

    async def remove_multiple(self, paths: list[str]) -> list[dict]:
        """Delete many objects concurrently (capped at
        MULTIPLE_REMOVE_CONCURRENCY in flight); one failure does not stop
        the rest. Returns one {"ok", "path"[, "error"]} result per path,
        in input order."""
        for path in paths:
            require_object_path(path)
        results: list = [None] * len(paths)
        semaphore = asyncio.Semaphore(MULTIPLE_REMOVE_CONCURRENCY)

        async def delete_one(index: int, path: str):
            async with semaphore:
                try:
                    stat = await self.s._stat(path)
                    await self.s._delete(path, if_match=stat["etag"])
                    return index, {"ok": True, "path": path}
                except (DriveError, ValueError) as exc:
                    return index, {"ok": False, "path": path, "error": exc}

        for index, result in await asyncio.gather(
                *(delete_one(i, p) for i, p in enumerate(paths))):
            results[index] = result
        return results
