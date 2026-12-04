"""Machine and agent APIs, ported from @rool-dev/sdk dist/machine.js and agents.js."""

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

    def get(self) -> dict:
        """The machine summary."""
        return self.client.request_json(self.path)

    def get_models(self) -> dict:
        """The models a prompt on this machine may use."""
        return self.client.request_json(f"{self.path}/models")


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

    def list(self) -> list[dict]:
        """Every agent on the machine, as [{'id': ..., 'system': ...}, ...]."""
        data = self.machine.client.request_json(self._base)
        ids = data.get("agents", []) if isinstance(data, dict) else data
        result = []
        for agent_id in ids:
            agent = self.get(agent_id)
            if agent is None:
                raise RuntimeError(f"Listed agent {agent_id} is unavailable")
            result.append(agent)
        return result

    def get(self, agent_id: str) -> dict | None:
        """One agent's definition, or None when it does not exist."""
        _validate_id(agent_id, "agentId")
        status, _headers, payload = self.machine.client.request(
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

    def create(self, agent_id: str, system: str) -> dict:
        """Create (PUT) an agent definition; 'system' is required."""
        _validate_id(agent_id, "agentId")
        self._validate_definition(system)
        data = self.machine.client.request_json(
            f"{self._base}/{urllib.parse.quote(agent_id, safe='')}",
            method="PUT",
            body={"system": system},
        )
        if isinstance(data, dict) and "id" not in data:
            data = {"id": agent_id, **data}
        return data

    def delete(self, agent_id: str) -> None:
        _validate_id(agent_id, "agentId")
        status, _headers, payload = self.machine.client.request(
            f"{self._base}/{urllib.parse.quote(agent_id, safe='')}", method="DELETE"
        )
        if status < 200 or status >= 300:
            throw_problem(payload, status)

    @staticmethod
    def _validate_definition(system: str) -> None:
        if not isinstance(system, str):
            raise ValueError("Agent system instructions must be a string")
