# pyrool

A small Python port of the Rool TypeScript SDK surface (`@rool-dev/sdk`
5.6.8), extracted so several scripts in this repo can share it.

**asyncio-native:** every network method is a coroutine and every stream
is an async generator (aiohttp transport; `pip install aiohttp`). There
are no threads anywhere in the package.

## Layout

- `pyrool/auth.py` - browser sign-in + token refresh (port of `auth-node.js`
  and `auth-url.js`). Shares the credential file with Node SDK tools:
  `~/.config/rool/credentials-<hash>.json`. `login()` and `get_tokens()`
  are async.
- `pyrool/client.py` - authenticated JSON requests to `https://api.rool.dev`
  (port of `client.js`: SDK/app headers, route-change retry, RoolProblem).
  `get_tokens` may be a sync or async callable. Reuses one aiohttp
  session; finish with `await client.close()` (or `async with`).
- `pyrool/machine.py` - machine summaries, search, and the agents API
  (`machine.js` + `agents.js`): list / get / create / delete, plus
  `get_models` and `search` / `search_all`.
- `pyrool/conversations.py` - the conversations API (the other half of
  `agents.js`): create / list / rename conversations, turn history,
  `prompt` and the NDJSON `follow` run stream, `cancel`, agent
  instructions.
- `pyrool/exec.py` + `Machine.exec()` / `Machine.exec_stream()` - run
  commands on a machine, framed streaming output (port of `exec.js`).
- `pyrool/files.py` - WebDAV drive API (ported from the mcp-cowork
  project; read / write / list / move / delete with ETag concurrency),
  plus the drive watcher: `SyncedFiles(cfg, machine_id)` long-polls
  sync-collection REPORTs (`Prefer: wait=30`), keeps a `SyncedFileTree`
  in step, and emits `{reset, changed, deleted}` change sets to tree
  subscribers; invalid tokens resync, errors back off 250ms to 5s (60s
  for auth failures).
- `pyrool/structured.py` - /space collections & objects over the drive
  API (port of `structured.js`). Pass a watching `SyncedFiles` as
  `Structured(..., sync=...)` and /space listings come from the tree,
  like the SDK's `spaceEntries`.
- `pyrool/email_access.py` - user-level allowlist of external senders
  for the machines' email addresses (port of `email-access.js`): list /
  request_confirmation / remove / watch (via the events poller).
- `pyrool/acl.py` - `client.acl.get()` - the signed-in user's capability
  matrix (GET /v2/acl, port of `acl.js` get()): global / per-account /
  per-machine actions. Read-only pre-checks for scripts ("may I exec on
  this machine?"); not a sharing API. The SDK's `watch()` variant is
  deliberately omitted (a WatchedValue cache; scripts just re-call
  `get()` - see the watched-value assessment in the chat log).
- `pyrool/events.py` - long-polling event subscription (port of
  `events.js`), live at `client.events.subscribe(listener)`; also powers
  `EmailAccess.watch()`. One poll task per subscription; `subscribe()`
  must be called inside a running event loop.
- `pyrool/problem.py` - `RoolProblem` (port of `problem.js`).

## Tests

```bash
cd scripts-dev/pyrool
python3 -m unittest discover -s tests -v          # offline suite (no network)
PYROOL_LIVE=1 python3 -m unittest discover -s tests -v     # includes live API tests
```

Live tests sign in through the browser on first use and call the real API
(get session, list machines, read one machine, list its agents). Set
`PYROOL_TEST_MACHINE=<id>` to pin the machine they exercise; otherwise the
first machine in the list is used.

Drive/structured live tests need, in addition to `PYROOL_LIVE=1`:

- `PYROOL_DRIVE_BASE` - drive endpoint (see below)
- `PYROOL_DRIVE_CREDENTIAL` - `user:password` (basic) or bearer token
- `PYROOL_DRIVE_AUTH_MODE` - `basic` (default) or `token`
- `PYROOL_LIVE_MACHINE` - machine id, for the structured tests

## Endpoints (important)

- `https://<host>.files.rool.cloud/` - the external files endpoint; its
  root is `/rool-drive` ONLY.
- `https://api.rool.app/v2/machines/<id>/dav/` - the machine-scoped
  drive path; this is the only one that reaches `/space` as well as
  `/rool-drive`. `pyrool.structured` requires this endpoint, and the
  machine id must be passed to `Structured(...)`.

## Usage

```python
import asyncio
from pyrool import NodeAuth, RoolClient, Structured, DriveConfig


async def main():
    auth = NodeAuth()
    if not auth.is_authenticated():
        await auth.login("My tool")          # opens the browser once
    async with RoolClient(get_tokens=auth.get_tokens,
                          app_name="My tool") as client:
        machines = (await client.list_machines())["machines"]
        machine = client.machine(machines[0]["id"])

        agent = await machine.agents.create("my-agent", "You are ...")

        # prompt a conversation and follow the run
        conv = machine.agents.conversations("my-agent")
        state = await conv.create(name="demo")
        await conv.prompt(state["id"], "hello")
        await conv.follow(state["id"], print)    # streams run events

        # run a command
        result = await machine.exec("uname -a")

        # structured (/space) needs the machine-scoped drive endpoint:
        s = Structured(DriveConfig(
            api_base="https://api.rool.app/v2/machines/%s/dav/"
                     % machines[0]["id"],
            credential="user:password"),
            machine_id=machines[0]["id"])
        try:
            note = await s.objects.create("/space/notes/demo.json",
                                          {"title": "demo"})
        finally:
            await s.cfg.aclose()


asyncio.run(main())
```
