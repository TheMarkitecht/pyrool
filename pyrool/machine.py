"""Machine and agent APIs, ported from @rool-dev/sdk dist/machine.js and agents.js.

Also wires the SDK's files/structured surface: `machine.files` (port of
files.js SyncedMachineFiles), `machine.collections` and `machine.objects`
(port of structured.js), and `machine.unwatch()`. The WebDAV-credential
API below (webdav_credentials_*) is machine.webdavCredentials from the
TS SDK - credential management, kept distinct from the OAuth transport
that machine.files uses.

asyncio port: every network method is a coroutine; exec_stream and
search_all are async generators."""

from __future__ import annotations

import json
import re
import urllib.parse

from .problem import throw_problem

VALID_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _validate_id(value: str, label: str) -> None:
    if not VALID_ID.match(value):
        raise ValueError(
            f"{label} must start with an alphanumeric character and contain at most "
            "128 letters, digits, dots, hyphens, or underscores"
        )


class RoolMachine:
    def __init__(self, client, machine_id: str):
        if not machine_id:
            raise ValueError("machineId is required")
        self.id = machine_id
        self.client = client
        self.path = f"/v2/machines/{urllib.parse.quote(machine_id, safe='')}"
        self.agents = MachineAgents(self)
        # TS machine.js: this.files = createMachineFiles(id, transport.send);
        # structured collections/objects build on it. The transport adapter
        # maps MachineFiles' callable contract onto RoolClient.request.
        from .files import MachineFiles
        from .structured import MachineStructured
        self.files = MachineFiles(machine_id, self._files_transport)
        structured = MachineStructured(self.files,
                                       lambda: self.files.is_watching)
        self.collections = structured.collections
        self.objects = structured.objects

    async def _files_transport(self, path, method="GET", body=None,
                               headers=None):
        """Adapter: MachineFiles' request contract onto RoolClient.request.
        Bodies arrive as bytes/str/None (never dict - MachineFiles
        encodes everything itself); dict bodies would be JSON-encoded by
        the client, which is why the contract forbids them."""
        return await self.client.request(path, method, body,
                                         extra_headers=headers)

    def unwatch(self) -> None:
        """Stop the machine.files watcher, if running (TS machine.js)."""
        self.files.unwatch()

    async def get(self) -> dict:
        """The machine summary."""
        return await self.client.request_json(self.path)

    async def exec_stream(self, command, stdin=None, timeout_ms=None,
                          as_user_id=None):
        """Run a command and receive its output as it is produced, as
        bytes; the last event is its exit (see pyrool.exec). An async
        generator."""
        from . import exec as exec_module
        body = {"command": command}
        if stdin is not None:
            body["stdin"] = stdin
        if timeout_ms is not None:
            body["timeoutMs"] = timeout_ms
        if as_user_id is not None:
            body["asUserId"] = as_user_id
        response = await self.client.stream_request(
            f"{self.path}/exec", exec_module.EXEC_ACCEPT, method="POST",
            body=json.dumps(body).encode("utf-8"))
        try:
            async for event in exec_module.parse_exec_chunks(
                    exec_module.response_chunks(response)):
                yield event
        finally:
            await response.release()

    async def exec(self, command, stdin=None, timeout_ms=None, as_user_id=None):
        """Run a command as the authenticated member and collect its
        output as text: {"exitCode", "stdout", "stderr", "durationMs"}."""
        from . import exec as exec_module
        return await exec_module.collect_exec(
            self.exec_stream(command, stdin=stdin, timeout_ms=timeout_ms,
                             as_user_id=as_user_id))

    SEARCH_TYPES = ("conversations", "files", "objects")

    async def search(self, query, types=None, limit=None, cursor=None):
        """Search within this machine. Results reflect current readable
        files, not a saved index. Returns
        {"results": [...], "nextCursor": str | None, "incomplete": bool}.

        Each result has {"path", "title", "snippet", "modifiedAt",
        "score"} plus, for conversations, {"agentId", "conversationId",
        and optional "turnId"}, or, for objects, {"collection"}. Omit
        `types` to search every category. Continue a previous page by
        passing the same query and types with the previous `cursor`."""
        params = {"q": query}
        if types:
            for t in types:
                if t not in self.SEARCH_TYPES:
                    raise ValueError(f"unknown search type {t!r}")
            params["types"] = ",".join(types)
        if limit is not None:
            params["limit"] = str(limit)
        if cursor:
            params["cursor"] = cursor
        qs = urllib.parse.urlencode(params)
        return await self.client.request_json(f"{self.path}/search?{qs}")

    async def search_all(self, query, types=None, limit=100):
        """Convenience on top of search(): yield every result page by
        following nextCursor with the same query and types. An async
        generator. (pyrool extension; the TS SDK exposes only the paged
        call.)"""
        cursor = None
        while True:
            page = await self.search(query, types=types, limit=limit,
                                     cursor=cursor)
            for result in page.get("results", []):
                yield result
            cursor = page.get("nextCursor")
            if not cursor:
                return

    async def get_models(self) -> dict:
        """The models a prompt on this machine may use; refetch on a
        providers_changed event (see pyrool.events)."""
        return await self.client.request_json(f"{self.path}/models")

    async def webdav_credentials_list(self) -> list[dict]:
        """List this machine's WebDAV credentials
        (machine.webdavCredentials.read). Each entry is
        {"id", "userId", "name", "url", "username", "createdAt",
        "lastUsedAt"}; secrets are never included here."""
        data = await self.client.request_json(f"{self.path}/webdav-credentials")
        return data.get("credentials", [])

    async def webdav_credentials_create(self, name: str) -> dict:
        """Create a WebDAV credential (machine.webdavCredentials.create)
        and return it WITH its secret:
        {"id", "userId", "name", "url", "username", "createdAt",
        "lastUsedAt", "password"}.

        The password is returned only by this one response - the server
        never shows it again (the TS SDK notes: the caller alone
        receives the secret). Persist it immediately if needed; list()
        and watch listeners see only the metadata."""
        return await self.client.request_json(
            f"{self.path}/webdav-credentials", method="POST",
            body={"name": name})

    async def webdav_credentials_revoke(self, credential_id: str) -> None:
        """Revoke one credential by id (machine.webdavCredentials.manageAll
        or revokeOwn)."""
        _validate_id(credential_id, "credentialId")
        await self.client.request_json(
            f"{self.path}/webdav-credentials/"
            f"{urllib.parse.quote(credential_id, safe='')}",
            method="DELETE")


class MachineAgents:
    def __init__(self, machine: RoolMachine):
        self.machine = machine

    def conversations(self, agent_id: str) -> "Conversations":
        """Conversation API for one agent (see pyrool.conversations)."""
        from .conversations import Conversations  # late import avoids a cycle

        return Conversations(self.machine, agent_id)

    @property
    def _base(self) -> str:
        return f"{self.machine.path}/agents"

    async def list(self) -> list[dict]:
        """Every agent on the machine, as [{'id': ..., 'system': ...}, ...]."""
        data = await self.machine.client.request_json(self._base)
        ids = data.get("agents", []) if isinstance(data, dict) else data
        result = []
        for agent_id in ids:
            agent = await self.get(agent_id)
            if agent is None:
                raise RuntimeError(f"Listed agent {agent_id} is unavailable")
            result.append(agent)
        return result

    async def get(self, agent_id: str) -> dict | None:
        """One agent's definition, or None when it does not exist."""
        _validate_id(agent_id, "agentId")
        status, _headers, payload = await self.machine.client.request(
            f"{self._base}/{urllib.parse.quote(agent_id, safe='')}"
        )
        if status == 404:
            return None
        if status < 200 or status >= 300:
            throw_problem(payload, status)
        definition = json.loads(payload.decode()) if payload else {}
        if isinstance(definition, dict) and "id" not in definition:
            definition = {"id": agent_id, **definition}
        return definition

    async def create(self, agent_id: str, system: str) -> dict:
        """Create (PUT) an agent definition; 'system' is required."""
        _validate_id(agent_id, "agentId")
        self._validate_definition(system)
        data = await self.machine.client.request_json(
            f"{self._base}/{urllib.parse.quote(agent_id, safe='')}",
            method="PUT",
            body={"system": system},
        )
        if isinstance(data, dict) and "id" not in data:
            data = {"id": agent_id, **data}
        return data

    async def delete(self, agent_id: str) -> None:
        _validate_id(agent_id, "agentId")
        status, _headers, payload = await self.machine.client.request(
            f"{self._base}/{urllib.parse.quote(agent_id, safe='')}",
            method="DELETE"
        )
        if status < 200 or status >= 300:
            throw_problem(payload, status)

    @staticmethod
    def _validate_definition(system: str) -> None:
        if not isinstance(system, str):
            raise ValueError("Agent system instructions must be a string")
