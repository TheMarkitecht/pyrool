# pyrool

A small Python port of the Rool TypeScript SDK surface (`@rool-dev/sdk`
5.6.8), extracted so several scripts in this repo can share it. Stdlib only;
no third-party dependencies.

## Layout

- `pyrool/auth.py` - browser sign-in + token refresh (port of `auth-node.js`
  and `auth-url.js`). Shares the credential file with Node SDK tools:
  `~/.config/rool/credentials-<hash>.json`.
- `pyrool/client.py` - authenticated JSON requests to `https://api.rool.dev`
  (port of `client.js`: SDK/app headers, route-change retry, RoolProblem).
- `pyrool/machine.py` - machine summaries and the agents API
  (`machine.js` + `agents.js`): list / get / create / delete, plus
  `get_models`.
- `pyrool/conversations.py` - the conversations API (the other half of
  `agents.js`): create / list / rename conversations, turn history,
  `prompt` and the NDJSON `follow` run stream, `cancel`, agent
  instructions.
- `pyrool/files.py` - WebDAV drive API (ported from the mcp-cowork
  project; read / write / list / move / delete with ETag concurrency).
- `pyrool/structured.py` - /space collections & objects over the drive
  API (port of `structured.js`).
- `pyrool/exec.py` + `Machine.exec()` / `Machine.exec_stream()` - run
  commands on a machine, framed streaming output (port of `exec.js`).
- `Machine.search()` / `Machine.search_all()` - machine-wide search
  over conversations, files and objects (port of `search.js`).
- `pyrool/email_access.py` - user-level allowlist of external senders
  for the machines' email addresses (port of `email-access.js`): list /
  request_confirmation / remove / watch (via the events poller).
- `pyrool/events.py` - long-polling event subscription (port of
  `events.js`), live at `client.events.subscribe(listener)`; also powers
  `EmailAccess.watch()`.
- `pyrool/problem.py` - `RoolProblem` (port of `problem.js`).

## Tests

```bash
cd scripts-dev/pyrool
python3 -m unittest discover -s tests -v          # offline suite (no network)
PYROOL_LIVE=1 python3 -m unittest pyrool_live 2>/dev/null  # see below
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
from pyrool import NodeAuth, RoolClient

auth = NodeAuth()
if not auth.is_authenticated():
    auth.login("My tool")
client = RoolClient(get_tokens=auth.get_tokens, app_name="My tool")

machines = client.list_machines()["machines"]
agent = client.machine(machines[0]["id"]).agents.create("my-agent", "You are ...")

# structured (/space) needs the machine-scoped drive endpoint:
from pyrool import Structured, DriveConfig
s = Structured(DriveConfig(
    api_base="https://api.rool.app/v2/machines/%s/dav/" % machines[0]["id"],
    credential="user:password"), machine_id=machines[0]["id"])
note = s.objects.create("/space/notes/demo.json", {"title": "demo"})
```
