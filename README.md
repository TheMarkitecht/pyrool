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

## Coverage vs `@rool-dev/sdk` 5.6.8

The SDK ships 24 modules. Status of each in pyrool:

**Ported (core, client-level):**

| TS module | pyrool | Notes / deliberate deviations |
|---|---|---|
| `client.js` | `client.py` | one reused aiohttp session; 421 route-change retry, 401-refresh, `RoolProblem` preserved. No `AbortSignal` (use timeouts). |
| `auth-node.js`, `auth-url.js`, `auth-base.js` | `auth.py` | browser sign-in + refresh; shares the Node credential file. `webbrowser` runs in an executor (the only thread, and it is the stdlib's, not ours). |
| `problem.js` | `problem.py` | full. |
| `agents.js` | `machine.py` (agent half) + `conversations.py` (conversation half) | endpoints 1:1; `follow`/`prompt` are async generators. |
| `machine.js` (partial) | `machine.py`, `exec.py` | `list`/`get`/`create`/`delete`, `search`, `get_models`, `exec`/`exec_stream`, and the `webdavCredentials` sub-API (`webdav_credentials_list`/`_create`/`_revoke`; the create secret is returned once, matching TS). The remaining sub-APIs (below) are NOT ported. |
| `exec.js` | `exec.py` | framed stream, lost-output integrity check, `stdin`/`timeoutMs`/`asUserId`. |
| `search.js` | `machine.search` / `search_all` | `search_all` is a pyrool convenience; TS exposes only the paged call. |
| `files.js` (API half) | `files.py` | borrowed from mcp-cowork's Python port; ETag concurrency preserved. `files.watch()` itself is ported (next row). |
| `files.js` (watcher half) | `files.py` (`SyncedFiles`, `SyncedFileTree`) | sync-collection REPORT long poll, token resume, 403 resync, backoff 250ms→5s (60s auth). `r:access` parsed only when present (external endpoint may omit it). |
| `structured.js` | `structured.py` | collections/objects; `sync=` mirrors `spaceEntries`. `get_multiple` reads sequentially (no multipart read-multiple endpoint). |
| `email-access.js` | `email_access.py` | full, including `watch()`. |
| `acl.js` | `acl.py` | `get()` only; `watch()` deliberately omitted (WatchedValue cache). |
| `events.js` | `events.py` | long-poll loop as an asyncio task; threads instead of TS async. |

**Not ported (no pyrool consumer needs them yet):**

| TS module | What it is | Port when |
|---|---|---|
| `account.js` | account management (~20 methods): settings, billing (`topUp`, `stopAutoRecharge`), providers, members/invites/roles/limits | a script manages accounts or billing |
| `machine.js` sub-APIs | `metadata` (theme/icon/instructions), `settings`, `checkpoints`, `members`, `invites`, `mcpProviders`, `mcpConnections`, `machineImage` selection, `stop`/`setType`/`move` | the matching admin task is scripted |
| `machine-images.js` + `machine-image-files.js` | hub publish/list/get + archive reader | building or installing machine images from Python |
| `sharing.js`-family endpoints | sharing state (distinct from `acl`, which reports your own capabilities) | a script needs share state |
| `watched-value.js` | reactive cache (coalescing, stale-fetch guard, backoff, keep-vs-clear) | a second `watch()`-style API lands; then port once and refactor `email_access.watch()` onto it |
| `transport.js` | 8-line fetch-options builder | never — aiohttp's `session.request(json=...)` already covers it |
| `auth-browser.js`, `auth-native.js` | browser-app / native-app OAuth variants | a Python web or desktop app, not a CLI |
| `types.js`, `index.js` | TS types and barrel export | n/a (Python dicts; `pyrool/__init__.py` is the barrel) |

## Tests

```bash
cd scripts-dev/pyrool
python3 -m unittest discover -s tests -v          # offline suite (no network)
PYROOL_LIVE=1 python3 -m unittest discover -s tests -v     # includes live API tests
```

Live tests sign in through the browser on first use (credential file
shared with Node SDK tools at `~/.config/rool/`) and call the real API:
get session, list machines, read one machine, list its agents,
conversations roundtrip, `exec` (`echo`, `false`), search, email-access,
acl. Set `PYROOL_TEST_MACHINE=<id>` to pin the machine they exercise;
otherwise the first machine in the list is used. `PYROOL_LIVE_AGENT`
(optional) picks the agent the conversations live test prompts; it
defaults to `rool`.

**Headless hosts** (no browser, e.g. a server over SSH): `login()`
aborts immediately with `NoBrowserError` - the hosted sign-in callback
lands on the host's own 127.0.0.1, which a browser on another machine
cannot reach. Sign in on a browser-equipped host, then copy its
`~/.config/rool/credentials-*.json` to the headless host (same default
path), or set `PYROOL_CREDENTIALS=<path>` to point at the transferred
file. The sign-in URL is printed to stderr either way.

Drive/structured live tests need, in addition to `PYROOL_LIVE=1`:

- `PYROOL_DRIVE_CREDENTIAL` - `user:password` (basic) or bearer token.
  To create one:

  1. Open the Rool app and select the target machine (the machine the
     tests are pinned to via `PYROOL_TEST_MACHINE` - the credential is
     scoped to that one machine).
  2. You must be an **editor** of the machine to create or use
     credentials.
  3. Machine settings → **File Access** → create a credential (name
     it; the password is shown **once**, exactly like the API below).
     The **Create link** / **invite** options in machine sharing are a
     different feature: they add a *person* as a machine member (the
     link is a `rool.app/join/<token>` invitation), not a credential.

  Programmatically (what the Rool app itself does): the machine's
  `webdav-credentials` API - `POST /v2/machines/<id>/webdav-credentials`
  with `{"name": ...}` returns the full credential *including its
  password, once*; `GET` lists metadata only (never secrets);
  `DELETE .../webdav-credentials/<id>` revokes. pyrool exposes this as
  `machine.webdav_credentials_list()` / `_create(name)` /
  `_revoke(id)`, and `TestLiveWebdavCredentials` (in the live suite)
  uses it to create its own credential, roundtrip the drive, and
  revoke - so the drive tests need no manual setup beyond
  `PYROOL_LIVE=1`.

  Audience caveat (verified live): an API-created credential's `url`
  is the *external* files host (`https://<id>.files.rool.cloud/`) and
  it is rejected on the machine-scoped `api.rool.dev` endpoint. The
  external host serves `/rool-drive` only - `/space` is not real
  there, so it cannot back the `/space` tests. For `/space` over DAV,
  use an OAuth session (as the TS SDK's structured.js does and as the
  search live tests do), or a machine-scoped credential from File
  Access if yours offers one.
  4. Set `PYROOL_DRIVE_CREDENTIAL='<user>:<password>'` (basic) or the
     token alone with `PYROOL_DRIVE_AUTH_MODE=token` (preferred: a
     token is revocable and not your password).
  5. Deleting the credential in File Access revokes it at any time.

  Note both credentials authenticate only the drive/DAV endpoints; they
  are separate from the OAuth sign-in the API tests use.
- `PYROOL_DRIVE_AUTH_MODE` - `basic` (default) or `token`
- `PYROOL_DRIVE_BASE` - *optional* drive endpoint override. When absent,
  it is derived from the pinned machine id as
  `https://api.rool.dev/v2/machines/<id>/dav/`. When set, it MUST be the
  machine-scoped endpoint `https://api.rool.dev/v2/machines/<id>/dav/`:
  the `/space` tests and the watcher's sync-collection REPORT only work
  there, not on `*.files.rool.cloud`. The suite asserts that the pinned
  machine id appears in an explicitly-set base (ids are case-sensitive).

`PYROOL_TEST_MACHINE` is the single machine pin for all live tests; it
does double duty as the endpoint derivation source. There are no other
machine-id variables.

One command line for the whole live suite against one machine:

```bash
PYROOL_LIVE=1 PYROOL_TEST_MACHINE=pinnedid \
PYROOL_DRIVE_CREDENTIAL='<user>:<password>' PYROOL_DRIVE_AUTH_MODE=basic \
python3 -m unittest discover -s tests -v
```

(`PYROOL_LIVE_AGENT=<id>` may be added to pin the agent used by the
conversations live test; it defaults to `rool`. The first run must be
interactive — it opens a browser for sign-in.)

**Side effects to expect.** The live suite is not read-only: the drive
and structured roundtrips create and delete demo objects
(`/rool-drive/...` and `/space/notes/...`), the exec tests run real
shell commands on the VM, and the conversations test prompts the
selected agent. Don't point it at a machine where a demo-object
collision matters.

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
