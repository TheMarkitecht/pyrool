"""Agent conversations API, ported from @rool-dev/sdk dist/agents.js.

Covers the conversation half of the agents surface: list/create/get/rename/
delete conversations, turn history, per-conversation instructions, prompt,
follow (NDJSON run-event stream) and cancel.

Deliberate differences from the TypeScript SDK (documented, not silent):
- follow() streams lines from the HTTP response; the stall timeout is
  enforced with the sock-read timeout (TimeoutError on stall) instead of
  a reader race. The per-event callback may be sync or async.
- watch()/live listeners (transport.subscribeEvents) are not ported; use
  follow() for run updates.
"""

from __future__ import annotations

import inspect
import json
import re
import urllib.parse
import uuid

from .machine import VALID_ID, _validate_id
from .problem import throw_problem

MAX_EVENT_BYTES = 1024 * 1024
RUN_STALL_SECONDS = 30.0
ATTACHMENT_PREFIXES = ("/space/", "/rool-drive/")


def _validate_metadata(metadata: dict) -> None:
    if metadata.get("visibility") not in ("private", "shared"):
        raise ValueError("Conversation visibility must be private or shared")
    if "name" in metadata and metadata["name"] is not None \
            and not isinstance(metadata["name"], str):
        raise ValueError("Conversation name must be a string")


def _validate_attachment(path: str) -> None:
    if not path.startswith(ATTACHMENT_PREFIXES):
        raise ValueError(
            "Prompt attachments must be under /space or /rool-drive: %s" % path)


def parse_run_event(line: str):
    """Parse one NDJSON run-event line; returns None for unrecognized types
    (ports parseRunEvent, including silent skipping)."""
    value = json.loads(line)
    if not isinstance(value, dict):
        raise ValueError("Current run event must be a JSON object")
    if value.get("type") == "keepalive":
        return {"type": "keepalive"}
    if value.get("type") == "output.delta" \
            and isinstance(value.get("content"), dict):
        return value
    if value.get("type") == "completed":
        return value
    if value.get("type") == "cancelled":
        return {"type": "cancelled"}
    if value.get("type") == "error" \
            and isinstance(value.get("code"), str) \
            and isinstance(value.get("detail"), str):
        return value
    return None


class Conversations:
    """Conversation API for one agent on one machine."""

    def __init__(self, machine, agent_id: str):
        _validate_id(agent_id, "agentId")
        self.machine = machine
        self.agent_id = agent_id
        self._base = (f"{machine.path}/agents/"
                      f"{urllib.parse.quote(agent_id, safe='')}/conversations")

    def _path(self, conversation_id: str) -> str:
        _validate_id(conversation_id, "conversationId")
        return f"{self._base}/{urllib.parse.quote(conversation_id, safe='')}"

    # --- metadata ---

    async def list(self) -> list[dict]:
        """Summaries: [{'id', 'name', 'visibility', 'createdAt', ...}, ...]."""
        collection = await self.machine.client.request_json(self._base)
        return [
            {"id": cid, **(meta or {})}
            for cid, meta in (collection.get("conversations") or {}).items()
        ]

    async def get(self, conversation_id: str) -> dict | None:
        """Full state (metadata + turns), or None when it does not exist."""
        status, _headers, payload = await self.machine.client.request(self._path(conversation_id))
        if status == 404:
            return None
        if status < 200 or status >= 300:
            throw_problem(payload, status)
        metadata = json.loads(payload.decode()) if payload else {}
        update = await self.machine.client.request_json(f"{self._path(conversation_id)}/turns")
        return {**metadata, "isRunning": update.get("isRunning", False),
                "turns": update.get("turns", [])}

    async def list_turns(self, conversation_id: str, after: str | None = None) -> list[dict]:
        """Turn history; `after` (a turn id) returns only later turns."""
        query = f"?after={urllib.parse.quote(after, safe='')}" if after else ""
        result = await self.machine.client.request_json(
            f"{self._path(conversation_id)}/turns{query}")
        return result.get("turns", [])

    async def replace(self, conversation_id: str, metadata: dict) -> dict:
        """Create or rewrite the metadata. PUT semantics."""
        _validate_metadata(metadata)
        return await self.machine.client.request_json(
            self._path(conversation_id), method="PUT", body=metadata)

    async def create(self, conversation_id: str | None = None, name: str | None = None,
               visibility: str = "private") -> dict:
        """Create a conversation (id defaults to a random UUID).

        Like the TS SDK's createConversation, the id is generated on the
        client and the conversation is PUT at that id; the returned dict
        carries that id alongside the server's stored metadata.
        """
        conversation_id = conversation_id or str(uuid.uuid4())
        metadata: dict = {"visibility": visibility}
        if name is not None:
            metadata["name"] = name
        stored = await self.replace(conversation_id, metadata)
        if isinstance(stored, dict):
            return {**stored, "id": conversation_id}
        return {"id": conversation_id}

    async def rename(self, conversation_id: str, name: str | None) -> None:
        """Set or clear the conversation name."""
        _validate_id(conversation_id, "conversationId")
        status, _h, payload = await self.machine.client.request(
            self._path(conversation_id))
        if status < 200 or status >= 300:
            throw_problem(payload, status)
        metadata = json.loads(payload.decode()) if payload else {}
        await self.machine.client.request_json(
            self._path(conversation_id), method="PUT",
            body={**metadata, "name": name})

    async def delete(self, conversation_id: str) -> None:
        status, _headers, payload = await self.machine.client.request(
            self._path(conversation_id), method="DELETE")
        if status < 200 or status >= 300:
            throw_problem(payload, status)

    # --- per-conversation instructions ---

    async def get_instructions(self, conversation_id: str) -> str:
        """Conversation-specific instructions; '' means none."""
        result = await self.machine.client.request_json(
            f"{self._path(conversation_id)}/instructions")
        return result.get("instructions", "")

    async def replace_instructions(self, conversation_id: str, instructions: str) -> str:
        """Replace conversation instructions; '' clears them."""
        if not isinstance(instructions, str):
            raise ValueError("Conversation instructions must be a string")
        result = await self.machine.client.request_json(
            f"{self._path(conversation_id)}/instructions", method="PUT",
            body={"instructions": instructions})
        return result.get("instructions", "")

    # --- running ---

    async def prompt(self, conversation_id: str, text: str, model: str | None = None,
               effort: str | None = None, read_only: bool | None = None,
               attachments: list[str] | None = None,
               response_schema: dict | None = None,
               replace_turn_id: str | None = None,
               app_instructions: str | None = None) -> None:
        """Queue a user prompt. Does not wait for output; use follow()."""
        if not text:
            raise ValueError("Prompt text is required")
        if effort and not model:
            raise ValueError("Prompt effort requires a model")
        attachments = attachments or []
        for path in attachments:
            _validate_attachment(path)
        input_body: dict = {
            "content": [{"type": "text", "text": text},
                        *({"type": "attachment", "path": p} for p in attachments)],
        }
        if model:
            input_body["model"] = model
        if effort:
            input_body["effort"] = effort
        if read_only is not None:
            input_body["readOnly"] = read_only
        if response_schema is not None:
            input_body["responseSchema"] = response_schema
        if replace_turn_id:
            input_body["replaceTurnId"] = replace_turn_id
        if app_instructions:
            input_body["appInstructions"] = app_instructions
        await self.machine.client.request_json(
            f"{self._path(conversation_id)}/run", method="POST",
            body=input_body)

    async def follow(self, conversation_id: str, on_event=None,
                     stall_timeout: float = RUN_STALL_SECONDS) -> bool:
        """Stream events of the current run. Returns False when no run is
        active (404), True after the stream ends. The stall timeout applies
        to gaps between data; a stall raises TimeoutError. The callback may
        be sync or async (async ones are awaited)."""
        resp = await self.machine.client.stream_request(
            f"{self._path(conversation_id)}/run",
            accept="application/x-ndjson", timeout=stall_timeout,
            allow=(404,))
        if resp.status == 404:
            await resp.release()
            return False
        try:
            async for raw_line in resp.content:
                line = raw_line.decode().rstrip("\r\n")
                if len(line.encode()) > MAX_EVENT_BYTES:
                    raise ValueError("Current run event is too large")
                if line:
                    event = parse_run_event(line)
                    if event and on_event:
                        result = on_event(event)
                        if inspect.isawaitable(result):
                            await result
        finally:
            try:
                await resp.release()
            except Exception:
                pass
        return True

    async def cancel(self, conversation_id: str) -> bool:
        """Cancel the current run; False when no run is active."""
        status, _headers, payload = await self.machine.client.request(
            f"{self._path(conversation_id)}/run", method="DELETE")
        if status == 404:
            return False
        if status < 200 or status >= 300:
            throw_problem(payload, status)
        return True
