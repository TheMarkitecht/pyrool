#!/usr/bin/env python3
"""Local WebDAV bridge to a Rool machine's machine-scoped DAV endpoint.

Runs a small HTTP server on the loopback interface that speaks plain
WebDAV and forwards every request verbatim to
https://api.rool.dev/v2/machines/<machine-id>/dav/..., adding the
OAuth Authorization headers pyrool manages (sign-in, refresh, 401/421
handling). This lets WebDAV clients that can only do unauthenticated or
Basic-auth connections - Gigolo/GVfs, file managers, FUSE mounts - work
against the machine-scoped endpoint, which normally only accepts OAuth.

    ./dav-bridge.py                      # picks the first machine
    ./dav-bridge.py --machine MBzzIY     # or PYROOL_TEST_MACHINE env
    ./dav-bridge.py --port 8787

Then point the client at the bridge root:

    dav://127.0.0.1:8787/

and browse /rool-drive/... and /space/... beneath it. Any (or no)
username/password is accepted; the bridge holds the real credentials.
Traffic from the client to the bridge never leaves the loopback
interface; bridge-to-Rool is HTTPS with OAuth.

The remote path mapping is passthrough: the request path after the
mount root is appended to the machine-scoped DAV prefix unchanged.

For systemd, see dav-bridge.service alongside this script. The script
stays in the foreground and logs to stdout/stderr; systemd does the
daemonizing.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import urllib.parse

from aiohttp import web

from pyrool import NodeAuth, RoolClient

# Hop-by-hop headers must not be forwarded or copied into responses.
HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate",
    "proxy-authorization", "te", "trailer", "transfer-encoding",
    "upgrade", "host", "content-length",
}


def _forward_prefix(machine_id: str) -> str:
    return f"/v2/machines/{urllib.parse.quote(machine_id, safe='')}/dav"


def _pick_headers(request: web.Request) -> dict:
    """Copy client headers worth forwarding (DAV verbs lean on them)."""
    out = {}
    for name, value in request.headers.items():
        if name.lower() in HOP_BY_HOP or name.lower().startswith("x-rool-sdk"):
            continue
        out[name] = value
    return out


def _rewrite_destination(value: str, prefix: str, api_url: str) -> str | None:
    """MOVE/COPY Destination points at the bridge; re-point it at Rool.

    Accepts an absolute URL (what GVfs sends) or an absolute path.
    """
    parsed = urllib.parse.urlsplit(value)
    path = parsed.path
    if path.startswith(prefix):
        return None  # already remote-relative; forward as-is
    # Strip the bridge mount root from the front of the path.
    bridge_root = _bridge_root()
    if bridge_root and path.startswith(bridge_root):
        path = path[len(bridge_root):]
    elif path.startswith("/dav/"):
        # Default mount under Gigolo's "dav://host:port/dav/...".
        path = path[len("/dav"):]
    if not path.startswith("/"):
        return None
    return f"{api_url}{prefix}{path}"


_BRIDGE_ROOT = "/"  # settable via --mount


def _bridge_root() -> str:
    return _BRIDGE_ROOT


async def _forward(request: web.Request, client: RoolClient,
                   machine_id: str) -> web.Response:
    prefix = _forward_prefix(machine_id)
    tail = request.rel_url.raw_path
    if _BRIDGE_ROOT != "/" and tail.startswith(_BRIDGE_ROOT):
        tail = tail[len(_BRIDGE_ROOT):]
    elif tail == _BRIDGE_ROOT:
        tail = "/"
    remote_path = f"{prefix}{tail}"
    if remote_path.endswith("/"):
        remote_path = remote_path.rstrip("/") or prefix

    headers = _pick_headers(request)
    destination = request.headers.get("Destination")
    if destination:
        rewritten = _rewrite_destination(destination, prefix, client.api_url)
        if rewritten:
            headers["Destination"] = rewritten
        else:
            headers.pop("Destination", None)

    body = await request.read()

    try:
        status, rheaders, payload = await client.request(
            remote_path, request.method, body,
            accept=request.headers.get("Accept", "*/*"),
            extra_headers=headers,
            timeout=max(client.timeout, 45.0))
    except Exception as exc:  # network/auth failure - report, don't crash
        return web.Response(status=502,
                            text=f"bridge upstream error: {exc!r}\n")

    out_headers = {}
    for name, value in rheaders.items():
        if name.lower() in HOP_BY_HOP:
            continue
        out_headers[name] = value
    return web.Response(status=status, body=payload, headers=out_headers)


async def make_app(client: RoolClient, machine_id: str,
                   mount: str) -> web.Application:
    global _BRIDGE_ROOT
    _BRIDGE_ROOT = mount

    async def handler(request: web.Request) -> web.Response:
        return await _forward(request, client, machine_id)

    app = web.Application(client_max_size=1024 * 1024 * 512)
    if mount == "/":
        app.router.route("*", "/{tail:.*}", handler)
    else:
        app.router.route("*", f"{mount}{{tail:.*}}", handler)
        app.router.route("*", mount, handler)
    return app


async def _main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--machine", help="machine id (default: "
                        "$PYROOL_TEST_MACHINE, else the first machine)")
    parser.add_argument("--host", default="127.0.0.1",
                        help="bind address (default: loopback only)")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--mount", default="/",
                        help="path prefix to serve under (default: /)")
    args = parser.parse_args()

    auth = NodeAuth()
    if not auth.is_authenticated():
        print("dav-bridge: no stored session; opening browser to sign in...",
              flush=True)
        await auth.login("pyrool dav-bridge")

    client = RoolClient(get_tokens=auth.get_tokens, app_name="dav-bridge")
    try:
        if args.machine:
            machine_id = args.machine
        elif os.environ.get("PYROOL_TEST_MACHINE"):
            machine_id = os.environ["PYROOL_TEST_MACHINE"]
        else:
            machines = (await client.list_machines())["machines"]
            if not machines:
                sys.exit("dav-bridge: no machines on this account")
            machine_id = machines[0]["id"]
        # Verify the machine exists before claiming to serve it.
        await client.machine(machine_id).get()

        app = await make_app(client, machine_id, args.mount)
        print(f"dav-bridge: machine {machine_id} on "
              f"http://{args.host}:{args.port}{args.mount} "
              f"(Ctrl-C to stop)", flush=True)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, args.host, args.port)
        await site.start()
        while True:
            await asyncio.sleep(3600)
    finally:
        await client.close()


def main() -> None:
    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
