"""Minimal asyncio HTTP fake server for pyrool tests.

The JSON API surface is safe to fake (unlike DAV, per the owner rule).
The handler is an async callable:

    async def handler(req) -> (status, headers_dict, payload)
      req = {"method", "path", "headers" (lowercased dict), "body" (bytes)}
      payload: bytes  -> sent with Content-Length
               async iterable of byte chunks -> streamed to EOF (no
               Content-Length; Connection: close), for NDJSON/exec tests

Every request is appended to fake.requests. One request per connection.
"""

from __future__ import annotations

import asyncio


class FakeAPI:
    def __init__(self, handler):
        self.handler = handler
        self.requests: list[dict] = []

    async def __aenter__(self):
        return await self.start()

    async def __aexit__(self, *exc_info):
        await self.stop()

    async def start(self) -> "FakeAPI":
        self._tasks: set[asyncio.Task] = set()
        self._server = await asyncio.start_server(self._handle,
                                                  "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def stop(self) -> None:
        self._server.close()
        # connection handlers may be parked forever (e.g. a held long
        # poll); cancel them, then wait for the server to finish
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self._server.wait_closed()

    async def _handle(self, reader, writer):
        task = asyncio.current_task()
        self._tasks.add(task)
        try:
            request_line = await reader.readline()
            if not request_line:
                return
            parts = request_line.decode().split(" ")
            if len(parts) < 2:
                return
            method, path = parts[0], parts[1]
            headers: dict[str, str] = {}
            while True:
                line = await reader.readline()
                if line in (b"\r\n", b"\n", b""):
                    break
                name, _, value = line.decode().partition(":")
                headers[name.strip().lower()] = value.strip()
            length = int(headers.get("content-length") or 0)
            body = await reader.readexactly(length) if length else b""
            req = {"method": method, "path": path,
                   "headers": headers, "body": body}
            self.requests.append(req)
            status, out_headers, payload = await self.handler(req)
            head = f"HTTP/1.1 {status} X\r\n"
            for key, value in (out_headers or {}).items():
                head += f"{key}: {value}\r\n"
            if isinstance(payload, (bytes, bytearray)):
                head += f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n"
                writer.write(head.encode() + payload)
                await writer.drain()
            else:  # streaming: body delimited by EOF
                head += "Connection: close\r\n\r\n"
                writer.write(head.encode())
                await writer.drain()
                async for chunk in payload:
                    writer.write(chunk)
                    await writer.drain()
        except (ConnectionResetError, asyncio.IncompleteReadError):
            pass
        finally:
            self._tasks.discard(task)
            try:
                writer.close()
            except Exception:
                pass


def json_response(status, value, headers=None):
    import json
    return status, headers or {}, json.dumps(value).encode()


def client_for(fake, **kwargs):
    from pyrool.client import RoolClient
    return RoolClient(
        get_tokens=kwargs.pop("get_tokens", None)
        or (lambda: {"accessToken": "tok", "roolToken": "rool"}),
        api_url=f"http://127.0.0.1:{fake.port}",
        app_name="pyrool-tests", **kwargs)
