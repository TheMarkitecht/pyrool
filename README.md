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
  (`machine.js` + `agents.js`): list / get / create / delete.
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

## Usage

```python
from pyrool import NodeAuth, RoolClient

auth = NodeAuth()
if not auth.is_authenticated():
    auth.login("My tool")
client = RoolClient(get_tokens=auth.get_tokens, app_name="My tool")

machines = client.list_machines()["machines"]
agent = client.machine(machines[0]["id"]).agents.create("my-agent", "You are ...")
```
