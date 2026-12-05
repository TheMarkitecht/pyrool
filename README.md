# pyrool

Project home:  https://github.com/TheMarkitecht/pyrool

A Python port of the Rool TypeScript SDK surface v5.6.8 at:
    https://github.com/rool-dev/rool-js
for the fantastic privacy-first Rool AI engine at:
    https://rool.dev

Author: Mark Hubbard a.k.a. TheMarkitecht (with AI assistance)

pyrool is released under the same license as the company's official
Rool TypeScript SDK v5.6.8; see 'License' section below for terms.

## License

MIT License

Copyright (c) 2026 Mark Hubbard, a.k.a. "TheMarkitecht"
http://www.TheMarkitecht.com

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

## Contact

Send donations, praise, curses, and the occasional question to: Mark-ate-TheMarkitecht-dote-com
although the project is unlikely to get much
attention from its author due to time constraints.

I also appear from time to time in Rool's official Discord server:  @cb7mark_70777_24285

## Contributing

Pull Requests are welcome, although the project is unlikely to get much
attention from its author due to time constraints.

Anyone who wants to package up this project for distribution on PyPi or elsewhere in
the Python community, go right ahead.  Please send me a link; I'd enjoy seeing that.

## Usage

pyrool ships with a small demo `new-agent.py`; it's a tool to provision a
new "agent" on your Rool machine.  Unfortunately that particular tool might be obsolete now,
but it illustrates roughly the following pattern:


```python
import asyncio
from pyrool import NodeAuth, RoolClient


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

        # files + structured: the SDK path (OAuth, machine-scoped DAV)
        await machine.files.write("/rool-drive/Notes/demo.txt", "hi",
                                  {"create_parents": True})
        await machine.collections.create(
            "notes", {"fields": [{"name": "title",
                                  "type": {"kind": "string"}}]})
        await machine.objects.create("/space/notes/demo.json",
                                     {"title": "demo"})
        for entry in machine.files.tree.list("/space", recursive=True):
            print(entry["path"])
        machine.unwatch()   # if you started machine.files.watch()


asyncio.run(main())
```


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
| `files.js` | `files.py` (`MachineFiles`, `SyncedFileTree`) | full port: read/read_multiple (multipart REPORT)/write/delete/delete_multiple/stat/list/create_directory/move/copy/options/get_storage_usage + watcher (sync-collection long poll, token resume, 403 resync, backoff 250ms→5s, 60s auth). Runs on the OAuth transport against `/v2/machines/<id>/dav/` like TS. `RoolFileError` → `FileError`; fetch Response → `(status, headers, body)`. |
| `structured.js` | `structured.py` (`MachineStructured`) | `machine.collections` / `machine.objects` wired on machine.files exactly as machine.js does; `spaceEntries` tree cache; read-multiple batching with 413 halving; `get_multiple` dedupes. |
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

Every live test is self-service: the suite mints what it needs through
the API (a WebDAV credential for the drive tests) and revokes it
afterwards. No `PYROOL_DRIVE_*` environment is needed - only
`PYROOL_LIVE=1` and a signed-in session. The details, for reference:

- `PYROOL_DRIVE_CREDENTIAL` - still honored if set (`user:password`
  basic or bearer token with `PYROOL_DRIVE_AUTH_MODE=token`), but not
  required. To create one manually:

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
- `PYROOL_DRIVE_BASE` - *optional* drive endpoint override used by the
  retained `dav.py` live tests when a manual credential is supplied
  (ids are case-sensitive).

`PYROOL_TEST_MACHINE` is the single machine pin for all live tests.
There are no other machine-id variables.

Two transport facts the tests encode (both verified live): API-created
WebDAV credentials authenticate the EXTERNAL files host only
(`*.files.rool.cloud`, `/rool-drive` only), and that host does not
serve sync-collection REPORTs - so the `dav.py` watcher live test
drives the state machine against the machine-scoped endpoint over the
OAuth transport instead.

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

## Threading

**asyncio-native:** every network method is a coroutine and every stream
is an async generator (aiohttp transport; `pip install aiohttp`). There
are no threads anywhere in the package.

## Endpoints (important)

- `https://<host>.files.rool.cloud/` - the external files endpoint; its
  root is `/rool-drive` ONLY.
- `https://api.rool.dev/v2/machines/<id>/dav/` - the machine-scoped
  drive path; this is the only one that reaches `/space` as well as
  `/rool-drive`. This is what `machine.files` /
  `machine.collections` / `machine.objects` use, over the OAuth
  session - no drive credential needed.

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
- `pyrool/files.py` - `machine.files`: the SDK's file APIs (faithful
  port of `files.js` SyncedMachineFiles) over the OAuth client
  transport against the machine-scoped DAV endpoint. read / read_multiple
  (multipart REPORT) / write / delete / delete_multiple / stat / list /
  create_directory / move / copy / options / get_storage_usage, plus the
  watcher: `watch()` long-polls sync-collection REPORTs
  (`Prefer: wait=30`), keeps `machine.files.tree` (a `SyncedFileTree`)
  in step, and emits `{reset, changed, deleted}` change sets to
  subscribers; invalid tokens resync, errors back off 250ms to 5s (60s
  for auth failures). `machine.unwatch()` stops it.
- `pyrool/structured.py` - `machine.collections` / `machine.objects`:
  /space collections & objects built on machine.files (faithful port of
  `structured.js`, including `spaceEntries` - listings come from the
  tree while watching - and the 413-splitting multipart reader).
- `pyrool/dav.py` - NARROW retained module: generic DAV over a
  dedicated WebDAV credential (`DriveConfig`, read/write, the legacy
  `SyncedFiles` watcher), aimed at the EXTERNAL files host. Not the SDK
  path; kept for tools that must use credential auth. See the
  Endpoints section for the audience boundary.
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


## Final Word

I hope you enjoy this software. If you enhance it, port it to another environment,
or just use it in your project etc., by all means let me know.

*TheMarkitecht*
