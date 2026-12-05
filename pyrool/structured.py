"""Machine /space collections & objects - faithful port of
@rool-dev/sdk dist/structured.js, built on files.py (machine.files).

The TS SDK exposes these as `machine.collections` and `machine.objects`
(createMachineStructuredApis in structured.js), wired in machine.js;
pyrool mirrors that wiring exactly:

    machine.collections.list()          # [{name, path, definition, etag}]
    machine.collections.create("note", schema)
    machine.objects.create("/space/note/abc.json", {...})
    machine.objects.get(...) / patch / move / remove / remove_multiple
    machine.objects.list(collection="note")

Nothing here talks DAV directly: every operation goes through
machine.files (write/read/stat/list/delete/move/delete_multiple), and
`list_objects` reads `files.tree` when a watcher is running (the TS
spaceEntries behavior). For a standalone client-side `/space` editor
that must not need OAuth, dav.py's DriveConfig transport remains
available - but the SDK-faithful path is this one.
"""

from __future__ import annotations

import asyncio
import json
import re

from .files import (
    READ_MULTIPLE_BYTE_LIMIT,
    READ_MULTIPLE_FILE_LIMIT,
    UNKNOWN_FILE_BYTES,
    FileError,
)

__all__ = ["MachineStructured", "is_rool_object_path",
           "READ_MULTIPLE_FILE_LIMIT", "READ_MULTIPLE_BYTE_LIMIT"]

MULTIPLE_REMOVE_CONCURRENCY = 8
COLLECTION_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]*$")
OBJECT_RE = re.compile(
    r"^/space/([a-zA-Z][a-zA-Z0-9_-]*)/([a-zA-Z0-9][a-zA-Z0-9_-]*)\.json$")


def validate_collection_name(name: str) -> None:
    if not COLLECTION_RE.match(name):
        raise ValueError(
            "Collection name must start with a letter and contain only "
            f"letters, digits, hyphens, and underscores: {name}")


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


def is_rool_object_path(path: str) -> bool:
    return bool(OBJECT_RE.match(path))


def parse_object_path(path: str) -> dict | None:
    match = OBJECT_RE.match(path)
    return {"collection": match.group(1), "basename": match.group(2)} \
        if match else None


def require_object_path(path: str) -> None:
    if not is_rool_object_path(path):
        raise ValueError(
            f"Object path must be /space/<collection>/<basename>.json: "
            f"{path}")


def _serialize_json_object(value, label: str) -> bytes:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object")
    return json.dumps(value).encode("utf-8")


def _parse_json_object(file: dict, label: str) -> dict:
    body = file["body"]
    if isinstance(body, bytes):
        body = body.decode("utf-8")
    value = json.loads(body)
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object")
    return value


def collection_from_file(file: dict) -> dict:
    name = collection_name_from_schema_path(file["path"])
    if not name:
        raise ValueError(f"Invalid collection schema path: {file['path']}")
    return {"name": name, "path": collection_path(name),
            "definition": _parse_json_object(file, f"Collection {name}"),
            "etag": file["etag"]}


def object_from_file(file: dict) -> dict:
    return {"path": file["path"],
            "body": _parse_json_object(file, f"Object {file['path']}")}


class CollectionsAPI:
    """`machine.collections` (TS object literal of the same methods)."""

    def __init__(self, state: "MachineStructured"):
        self._state = state

    async def list(self, options: dict | None = None) -> list[dict]:
        return await self._state.list_collections(options or {})

    async def get(self, name: str, options: dict | None = None):
        return await self._state.get_collection(name, options or {})

    async def create(self, name: str, definition: dict,
                     options: dict | None = None) -> dict:
        return await self._state.create_collection(name, definition,
                                                   options or {})

    async def replace(self, name: str, definition: dict,
                      options: dict | None = None) -> dict:
        return await self._state.replace_collection(name, definition,
                                                    options or {})

    async def remove(self, name: str, options: dict | None = None) -> None:
        await self._state.remove_collection(name, options or {})


class ObjectsAPI:
    """`machine.objects` (TS object literal of the same methods)."""

    def __init__(self, state: "MachineStructured"):
        self._state = state

    async def list(self, options: dict | None = None) -> list[str]:
        return await self._state.list_objects(options or {})

    async def get(self, path: str, options: dict | None = None):
        return await self._state.get_object(path, options or {})

    async def get_multiple(self, paths: list,
                           options: dict | None = None) -> list:
        return await self._state.get_multiple_objects(paths, options or {})

    async def create(self, path: str, body: dict,
                     options: dict | None = None) -> dict:
        return await self._state.create_object(path, body, options or {})

    async def replace(self, path: str, body: dict,
                      options: dict | None = None) -> dict:
        return await self._state.replace_object(path, body, options or {})

    async def patch(self, path: str, patch: dict,
                    options: dict | None = None) -> dict:
        return await self._state.patch_object(path, patch, options or {})

    async def move(self, source: str, destination: str,
                   options: dict | None = None) -> dict:
        return await self._state.move_object(source, destination,
                                             options or {})

    async def remove(self, path: str, options: dict | None = None) -> None:
        await self._state.remove_object(path, options or {})

    async def remove_multiple(self, paths: list,
                              options: dict | None = None) -> list:
        return await self._state.remove_multiple_objects(paths,
                                                         options or {})


class MachineStructured:
    """Port of TS StructuredMachineState (createMachineStructuredApis)."""

    def __init__(self, files, is_watching):
        self.files = files
        self._is_watching = is_watching
        self.collections = CollectionsAPI(self)
        self.objects = ObjectsAPI(self)

    async def list_collections(self, options: dict) -> list[dict]:
        entries = await self.space_entries(options)
        schema_paths = []
        for entry in entries:
            name = collection_name_from_schema_path(entry["path"])
            if name and entry.get("kind") == "file":
                schema_paths.append(entry["path"])
        files_by_path = await self.read_files(schema_paths,
                                              options.get("signal"))
        result = []
        for path in schema_paths:
            file = files_by_path.get(path)
            if file:
                result.append(collection_from_file(file))
        return result

    async def get_collection(self, name: str, options: dict):
        file = await self.read_optional_file(schema_path(name),
                                             options.get("signal"))
        return collection_from_file(file) if file else None

    async def create_collection(self, name: str, definition: dict,
                                options: dict) -> dict:
        path = schema_path(name)
        await self.files.write(
            path, _serialize_json_object(
                definition, f"Collection {name}"),
            {"content_type": "application/json", "create_parents": True,
             "if_none_match": "*", "signal": options.get("signal")})
        return collection_from_file(
            await self.read_file(path, options.get("signal")))

    async def replace_collection(self, name: str, definition: dict,
                                 options: dict) -> dict:
        path = schema_path(name)
        etag = await self.etag(path, options.get("signal"))
        await self.files.write(
            path, _serialize_json_object(
                definition, f"Collection {name}"),
            {"content_type": "application/json", "if_match": etag,
             "signal": options.get("signal")})
        return collection_from_file(
            await self.read_file(path, options.get("signal")))

    async def remove_collection(self, name: str, options: dict) -> None:
        await self.files.delete(collection_path(name),
                                {"signal": options.get("signal")})

    async def list_objects(self, options: dict) -> list[str]:
        collection = options.get("collection")
        if collection:
            validate_collection_name(collection)
        result = []
        for entry in self.files.tree.list("/space", recursive=True):
            parsed = parse_object_path(entry["path"])
            if not parsed or entry.get("kind") != "file":
                continue
            if collection and parsed["collection"] != collection:
                continue
            result.append(entry["path"])
        return result

    async def get_object(self, path: str, options: dict):
        require_object_path(path)
        file = await self.read_optional_file(path, options.get("signal"))
        return object_from_file(file) if file else None

    async def get_multiple_objects(self, paths: list, options: dict):
        unique_paths: list[str] = []
        seen: set[str] = set()
        for path in paths:
            require_object_path(path)
            if path in seen:
                continue
            seen.add(path)
            unique_paths.append(path)
        files_by_path = await self.read_files(unique_paths,
                                              options.get("signal"))
        return [object_from_file(files_by_path[p])
                if p in files_by_path else None for p in paths]

    async def create_object(self, path: str, body: dict,
                            options: dict) -> dict:
        require_object_path(path)
        await self.files.write(
            path, _serialize_json_object(body, f"Object {path}"),
            {"content_type": "application/json", "if_none_match": "*",
             "signal": options.get("signal")})
        return object_from_file(
            await self.read_file(path, options.get("signal")))

    async def replace_object(self, path: str, body: dict,
                             options: dict) -> dict:
        require_object_path(path)
        etag = await self.etag(path, options.get("signal"))
        await self.files.write(
            path, _serialize_json_object(body, f"Object {path}"),
            {"content_type": "application/json", "if_match": etag,
             "signal": options.get("signal")})
        return object_from_file(
            await self.read_file(path, options.get("signal")))

    async def patch_object(self, path: str, patch: dict,
                           options: dict) -> dict:
        require_object_path(path)
        current = await self.read_file(path, options.get("signal"))
        body = _parse_json_object(current, f"Object {path}")
        for key, value in patch.items():
            if value is None:
                body.pop(key, None)
            else:
                body[key] = value
        await self.files.write(
            path, _serialize_json_object(body, f"Object {path}"),
            {"content_type": "application/json",
             "if_match": current["etag"],
             "signal": options.get("signal")})
        return object_from_file(
            await self.read_file(path, options.get("signal")))

    async def move_object(self, source: str, destination: str,
                          options: dict) -> dict:
        require_object_path(source)
        require_object_path(destination)
        source_etag = await self.etag(source, options.get("signal"))
        await self.files.move(source, destination,
                              {"if_match": source_etag,
                               "overwrite": options.get("overwrite", False),
                               "signal": options.get("signal")})
        return object_from_file(
            await self.read_file(destination, options.get("signal")))

    async def remove_object(self, path: str, options: dict) -> None:
        require_object_path(path)
        etag = await self.etag(path, options.get("signal"))
        await self.files.delete(path, {"if_match": etag,
                                       "signal": options.get("signal")})

    async def remove_multiple_objects(self, paths: list,
                                      options: dict) -> list:
        for path in paths:
            require_object_path(path)
        results: list = [None] * len(paths)
        targets: list = []
        for start in range(0, len(paths), MULTIPLE_REMOVE_CONCURRENCY):
            batch = paths[start:start + MULTIPLE_REMOVE_CONCURRENCY]
            etags = await asyncio.gather(
                *(self._etag_target(path, results, start + offset,
                                    options)
                  for offset, path in enumerate(batch)))
            targets.extend(t for t in etags if t is not None)
        deleted = await self.files.delete_multiple(
            [t for t in targets], options)
        for deleted_index, result in enumerate(deleted):
            results[targets[deleted_index]["index"]] = result
        if any(r is None for r in results):
            raise RuntimeError("BUG: object removal omitted a result")
        return results

    async def _etag_target(self, path, results, index, options):
        try:
            return {"index": index,
                    "path": path,
                    "if_match": await self.etag(path, options.get("signal"))}
        except Exception as exc:
            results[index] = {"ok": False, "path": path, "error": exc}
            return None

    async def space_entries(self, options: dict | None = None) -> list[dict]:
        if self._is_watching():
            return self.files.tree.list("/space", recursive=True)
        return await self.files.list("/space",
                                     {"recursive": True,
                                      "signal": (options or {}).get(
                                          "signal")})

    async def read_optional_file(self, path: str, signal=None):
        try:
            return await self.read_file(path, signal)
        except FileError as error:
            if error.status == 404:
                return None
            raise

    async def read_file(self, path: str, signal=None) -> dict:
        response = await self.files.read(path, {"signal": signal})
        etag = _hget(response["headers"], "ETag")
        if not etag:
            raise ValueError(
                f"Machine file response omitted ETag for {path}")
        return {"path": path, "etag": etag, "body": response["body"]}

    async def read_files(self, paths: list, signal=None) -> dict:
        files_by_path: dict = {}
        for batch in self._read_multiple_batches(paths):
            await self._read_file_batch(batch, files_by_path, signal)
        return files_by_path

    def _read_multiple_batches(self, paths: list):
        batch: list = []
        total_bytes = 0
        for path in paths:
            info = self.files.tree.get(path)
            file_bytes = info["size"] \
                if info and info.get("kind") == "file" \
                else UNKNOWN_FILE_BYTES
            exceeds_count = len(batch) == READ_MULTIPLE_FILE_LIMIT
            exceeds_bytes = (len(batch) > 0
                             and total_bytes + file_bytes
                             > READ_MULTIPLE_BYTE_LIMIT)
            if exceeds_count or exceeds_bytes:
                yield batch
                batch = []
                total_bytes = 0
            batch.append(path)
            total_bytes += file_bytes
        if batch:
            yield batch

    async def _read_file_batch(self, paths: list, files_by_path: dict,
                               signal=None) -> None:
        try:
            results = await self.files.read_multiple(paths,
                                                     {"signal": signal})
        except FileError as error:
            can_split = error.status == 413 and len(paths) > 1
            if not can_split:
                raise
            middle = (len(paths) + 1) // 2
            await self._read_file_batch(paths[:middle], files_by_path,
                                        signal)
            await self._read_file_batch(paths[middle:], files_by_path,
                                        signal)
            return
        for result in results:
            if result["ok"]:
                files_by_path[result["path"]] = {
                    "path": result["path"], "etag": result["etag"],
                    "body": result["body"]}
                continue
            if result["status"] == 404:
                continue
            files_by_path[result["path"]] = await self.read_file(
                result["path"], signal)

    async def etag(self, path: str, signal=None) -> str:
        return (await self.files.stat(path))["etag"]


def _hget(headers, name: str):
    if headers is None:
        return None
    try:
        value = headers.get(name)
    except Exception:
        value = None
    if value is not None:
        return value
    return {k.lower(): v for k, v in dict(headers).items()}.get(
        name.lower())


def create_machine_structured_apis(files, is_watching) -> MachineStructured:
    return MachineStructured(files, is_watching)
