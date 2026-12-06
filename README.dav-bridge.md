# dav-bridge

A loopback WebDAV bridge that lets non-OAuth WebDAV clients — Gigolo /
GVfs, file managers, FUSE mounts, any Basic-auth-only client — browse a
Rool machine's **machine-scoped DAV endpoint**, which normally only
accepts OAuth Bearer auth.

The bridge runs an HTTP server on the loopback interface, imports
pyrool for authentication, and forwards every request verbatim to
`https://api.rool.dev/v2/machines/<machine-id>/dav/...` with the OAuth
headers managed for you (sign-in, token refresh, 401/421 retry).

```
./dav-bridge.py                       # machine: --machine, else first on account
./dav-bridge.py --machine MBzzIY      # ids are case-sensitive
./dav-bridge.py --port 8787 --host 127.0.0.1 \
    --machine <machine-id> \
    --mount /v2/machines/<machine-id>/dav
```

The `--mount` prefix in that last line is the tested recipe: serving
under the same path prefix the remote endpoint itself uses lets
WebDAV clients that validate the hrefs inside 207 Multi-Status
responses (Gigolo/GVfs among them) match every response href against
their request path with no translation — no href rewriting in the
bridge. Point the client at the full prefix — Gigolo: **WebDAV
(insecure)** at `dav://127.0.0.1:8787/v2/machines/<machine-id>/dav` —
and browse `/rool-drive/...` and `/space/...` beneath it. Any (or no)
username/password is accepted; the bridge holds the real credential.
Nothing leaves the loopback interface between client and bridge;
bridge-to-Rool is HTTPS with OAuth.

Serving at the root (`--mount /`) also works and keeps client URLs
short; hrefs inside 207 bodies then name the remote prefix, so only
clients that tolerate that (curl, some FUSE drivers) will browse
reliably.

Behavior notes:

- Path mapping: with the tested recipe, the mount prefix equals the
  remote endpoint's own prefix, so incoming paths already carry it and
  are forwarded unchanged; the bridge strips it only to re-attach the
  same prefix upstream. With `--mount /`, everything after the root is
  appended to the machine-scoped DAV prefix unchanged.
- MOVE/COPY `Destination` URLs pointing at the bridge are rewritten to
  the remote endpoint before forwarding.
- The machine id is verified at startup, so a bad id (including a
  case-mistyped one) fails fast with a clear error.
- Clients browse with PROPFIND; Rool's `sync-collection` long-poll
  watcher is not used, so listings refresh on browse, not live.
- A remote outage surfaces as HTTP 502 from the bridge; the bridge
  itself keeps running.

## Sign-in

The first run needs a browser: if no stored session exists, the bridge
opens the Rool hosted login once and stores tokens in the same
credential file the Node SDK and pyrool tools share
(`~/.config/rool/credentials-<hash>.json`). After that one interactive
run, no browser is ever needed again — refresh is automatic.

On a headless host, sign in once on a machine that shares the
credential file and copy it across.

## Running under systemd

Use the example unit provided alongside this script:
[`dav-bridge.service`](dav-bridge.service). It runs the bridge in the
foreground under `systemctl --user` (no root needed), with
`Restart=on-failure`. The script logs to stdout/stderr, which journald
captures; systemd does the daemonizing, so the script itself stays
simple.
