#!/usr/bin/env python3
"""Mint a new Rool agent on one Rool Machine.

Usage:
    python3 new-agent.py <VM_ID> <AGENT_NAME> [--system "instructions"]

Behavior:
- With exactly one VM id and one agent name: verifies the VM id against the
  account's machines, then mints the agent there.
- With any other parameters (none, too many, or an unknown VM id): prints the
  inventory of all visible machines and their agent names, then exits 1.
- Optional --system overrides the default agent instructions.

Authentication uses pyrool (an asyncio port of the Rool SDK), which shares the
same credential file as Node-based Rool tools
(~/.config/rool/credentials-*.json). If there is no valid session, a browser
sign-in window opens.
"""

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "pyrool"))

from pyrool import NodeAuth, NodeAuthLoginRequiredError, RoolClient, RoolProblem

DEFAULT_SYSTEM = (
    "You are a custom agent on this Rool Machine. Follow the machine's "
    "instructions and any directory rules (ROOL.md / AGENTS.md) as usual."
)


async def authenticate() -> RoolClient:
    auth = NodeAuth()
    if not auth.is_authenticated():
        print("No Rool session found; a browser window will open for sign-in...", file=sys.stderr)
        await auth.login("new-agent")
    return RoolClient(get_tokens=auth.get_tokens, app_name="new-agent")


async def inventory(client: RoolClient) -> list:
    machines = await client.list_machines()
    rows = machines.get("machines", machines) if isinstance(machines, dict) else machines
    out = []
    for machine in rows:
        entry = {"id": machine.get("id"), "name": machine.get("name"), "agents": []}
        try:
            entry["agents"] = [a["id"] for a in await client.machine(entry["id"]).agents.list()]
        except Exception as error:  # keep the inventory usable if one machine fails
            entry["agents"] = [f"<error: {error}>"]
        out.append(entry)
    return out


def print_inventory(inventory_rows: list) -> None:
    if not inventory_rows:
        print("No machines are visible to this account.")
        return
    for machine in inventory_rows:
        name = f' ({machine["name"]})' if machine.get("name") else ""
        print(f'VM {machine["id"]}{name}')
        agents = machine.get("agents") or []
        if agents:
            print("  agent: " + ", ".join(str(a) for a in agents))
        else:
            print("  (no agents listed)")


def fail(message: str, inventory_rows: list) -> None:
    print(message)
    print()
    print("Existing machines and their agents:")
    print_inventory(inventory_rows)
    sys.exit(1)


async def main() -> None:
    args = sys.argv[1:]

    system = DEFAULT_SYSTEM
    if "--system" in args:
        index = args.index("--system")
        try:
            system = args[index + 1]
        except IndexError:
            fail("--system needs a value.", [])
        del args[index:index + 2]

    client = await authenticate()
    try:
        inventory_rows = await inventory(client)

        if len(args) != 2:
            fail(
                f"Expected exactly two arguments: <VM_ID> <AGENT_NAME> (got {len(args)}).",
                inventory_rows,
            )

        vm_id, agent_name = args
        agent_name = agent_name.strip()

        matches = [m for m in inventory_rows if m["id"] == vm_id]
        if not matches:
            fail(f"Unknown VM id: {vm_id}", inventory_rows)
        if not agent_name:
            fail("Agent name must not be empty.", inventory_rows)
        if agent_name in matches[0]["agents"]:
            fail(f'Agent "{agent_name}" already exists on VM {vm_id}.', inventory_rows)

        created = await client.machine(vm_id).agents.create(agent_name, system)
        print(f'Agent "{agent_name}" created on VM {vm_id}.')
        print(json.dumps(created, indent=2))
    finally:
        await client.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except NodeAuthLoginRequiredError as error:
        print(f"Authentication required: {error}", file=sys.stderr)
        sys.exit(2)
    except RoolProblem as error:
        print(f"Rool API problem: {error.code} (HTTP {error.status}): {error}", file=sys.stderr)
        sys.exit(2)
