"""The local proxy every profile browser goes through (127.0.0.1, one per process, started on first use).

Why it exists: Playwright turns the browser's HTTP cache OFF for any context that has a request route (Firefox:
`Browser.setCacheDisabled` whenever a route is set). Pigeon used a route to keep profiles on Reddit, so every page re-downloaded
Reddit's scripts and styles over the paid residential proxy. Doing the filtering here instead, at the connection level, keeps
the cache on.

What it does, per browser session (each session registers a `Route` and gets its own proxy login on this gateway):
- blocks connections to hosts that aren't allowed (see `reddit_only.allowed_host`): 403, nothing goes upstream;
- forwards allowed ones to the profile's own proxy (adding its login), or straight out over IPv4 when the profile has none;
- counts the bytes both ways, which is what a residential proxy bills (`Route.total`);
- notices when the upstream proxy refuses (402/403/407, e.g. the plan is out of data) and records it in `Route.refused`,
  so the session and rotations can stop instead of retrying into a dead plan.

It only listens on 127.0.0.1 and every request must carry a session's random login."""
from __future__ import annotations

import asyncio
import base64
import secrets
import socket
import threading
from dataclasses import dataclass, field
from typing import Callable, Optional
from urllib.parse import urlsplit

HEAD_LIMIT = 64 * 1024
CONNECT_TIMEOUT = 20
REFUSED_STATUSES = (402, 403, 407)


@dataclass
class Route:
    upstream: Optional[dict]  # the profile's proxy {"server", "username", "password"}, or None for a direct connection
    allow: Callable[[str], bool]
    direct_hosts: tuple = ()  # host suffixes that skip the upstream proxy (the model API)
    token: str = ""
    bytes_up: int = 0
    bytes_down: int = 0
    blocked: set = field(default_factory=set)
    refused: str = ""  # why the upstream proxy refused, e.g. "proxy answered 402"; empty while it works
    connections: int = 0

    @property
    def total(self) -> int:
        return self.bytes_up + self.bytes_down

    def login(self) -> dict:
        """Playwright proxy settings that send this session's browser through the gateway."""
        return {"server": f"http://127.0.0.1:{gateway().port}", "username": self.token, "password": "pigeon"}


def _split_hostport(target: str, default_port: int) -> tuple[str, int]:
    if target.startswith("["):  # [v6]:port
        host, _, rest = target[1:].partition("]")
        port = rest.lstrip(":")
        return host, int(port) if port.isdigit() else default_port
    host, _, port = target.rpartition(":")
    if not host or not port.isdigit():
        return target, default_port
    return host, int(port)


def _matches(host: str, suffixes) -> bool:
    host = host.lower().rstrip(".")
    for s in suffixes:
        s = s.strip().lower()
        if not s:
            continue
        bare = s.lstrip(".")
        if host == bare or host.endswith("." + bare):
            return True
    return False


async def _read_head(reader: asyncio.StreamReader) -> bytes:
    data = await reader.readuntil(b"\r\n\r\n")
    if len(data) > HEAD_LIMIT:
        raise ValueError("request head too large")
    return data


def _parse_head(head: bytes) -> tuple[str, str, str, list[tuple[str, str]]]:
    lines = head.decode("latin-1").split("\r\n")
    method, target, version = (lines[0].split(" ", 2) + ["", ""])[:3]
    headers = []
    for line in lines[1:]:
        if not line:
            continue
        k, _, v = line.partition(":")
        headers.append((k.strip(), v.strip()))
    return method.upper(), target, version or "HTTP/1.1", headers


def _header(headers, name: str) -> str:
    name = name.lower()
    for k, v in headers:
        if k.lower() == name:
            return v
    return ""


class Gateway:
    def __init__(self) -> None:
        self.routes: dict[str, Route] = {}
        self.port = 0
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        ready = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(ready,), name="pigeon-gateway", daemon=True)
        self._thread.start()
        ready.wait(10)
        if not self.port:
            raise RuntimeError("the local proxy gateway did not start")

    # ------------------------------------------------------------------ lifecycle
    def _run(self, ready: threading.Event) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        server = loop.run_until_complete(asyncio.start_server(self._client, "127.0.0.1", 0))
        self.port = server.sockets[0].getsockname()[1]
        ready.set()
        loop.run_forever()

    def register(self, upstream: Optional[dict], allow: Callable[[str], bool], direct_hosts=()) -> Route:
        up = None
        if upstream and upstream.get("server"):
            up = {k: upstream.get(k) for k in ("server", "username", "password")}
        r = Route(upstream=up, allow=allow, direct_hosts=tuple(direct_hosts), token="s" + secrets.token_hex(12))
        self.routes[r.token] = r
        return r

    def release(self, route: Optional[Route]) -> None:
        if route is not None:
            self.routes.pop(route.token, None)

    # ------------------------------------------------------------------ one browser connection
    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            try:
                head = await asyncio.wait_for(_read_head(reader), 60)
            except Exception:
                return
            method, target, version, headers = _parse_head(head)
            route = self._route_for(headers)
            if route is None:
                writer.write(b"HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm=\"pigeon\"\r\n"
                             b"Content-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return
            if method == "CONNECT":
                host, port = _split_hostport(target, 443)
                await self._tunnel(route, host, port, reader, writer)
            else:
                u = urlsplit(target)
                if u.scheme != "http" or not u.hostname:
                    writer.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    await writer.drain()
                    return
                await self._plain(route, method, u, version, headers, reader, writer)
        except Exception:
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass

    def _route_for(self, headers) -> Optional[Route]:
        auth = _header(headers, "Proxy-Authorization")
        if not auth.lower().startswith("basic "):
            return None
        try:
            user = base64.b64decode(auth[6:].strip()).decode("utf-8", "replace").partition(":")[0]
        except Exception:
            return None
        return self.routes.get(user)

    async def _deny(self, route: Route, host: str, writer: asyncio.StreamWriter) -> None:
        route.blocked.add(host.lower())
        writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        await writer.drain()

    def _via_upstream(self, route: Route, host: str) -> bool:
        return route.upstream is not None and not _matches(host, route.direct_hosts)

    def _upstream_auth(self, route: Route) -> bytes:
        up = route.upstream or {}
        if not up.get("username"):
            return b""
        cred = base64.b64encode(f"{up['username']}:{up.get('password') or ''}".encode()).decode()
        return f"Proxy-Authorization: Basic {cred}\r\n".encode()

    async def _open(self, route: Route, host: str, port: int):
        if self._via_upstream(route, host):
            u = urlsplit(route.upstream["server"] if "://" in route.upstream["server"] else "http://" + route.upstream["server"])
            return await asyncio.wait_for(asyncio.open_connection(u.hostname, u.port or 80), CONNECT_TIMEOUT)
        # Straight out: IPv4 only, like the browser (network.dns.disableIPv6), so pages and WebRTC show one IP.
        return await asyncio.wait_for(asyncio.open_connection(host, port, family=socket.AF_INET), CONNECT_TIMEOUT)

    async def _tunnel(self, route, host, port, reader, writer) -> None:
        if not route.allow(host):
            return await self._deny(route, host, writer)
        try:
            up_r, up_w = await self._open(route, host, port)
        except Exception:
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
            return
        try:
            if self._via_upstream(route, host):
                req = (f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n").encode() + self._upstream_auth(route) + b"\r\n"
                up_w.write(req)
                route.bytes_up += len(req)
                await up_w.drain()
                resp = await asyncio.wait_for(_read_head(up_r), CONNECT_TIMEOUT)
                route.bytes_down += len(resp)
                status = _status(resp)
                if status != 200:
                    if status in REFUSED_STATUSES:
                        route.refused = f"proxy answered {status}"
                    writer.write(f"HTTP/1.1 {status or 502} Upstream Refused\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
                    await writer.drain()
                    return
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            route.connections += 1
            await self._pipe(route, reader, writer, up_r, up_w)
        finally:
            try:
                up_w.close()
            except Exception:
                pass

    async def _plain(self, route, method, u, version, headers, reader, writer) -> None:
        host = u.hostname
        if not route.allow(host):
            return await self._deny(route, host, writer)
        port = u.port or 80
        try:
            up_r, up_w = await self._open(route, host, port)
        except Exception:
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
            return
        try:
            via = self._via_upstream(route, host)
            target = u.geturl() if via else (u.path or "/") + (f"?{u.query}" if u.query else "")
            kept = [(k, v) for k, v in headers if not k.lower().startswith("proxy-")]
            head = f"{method} {target} {version}\r\n".encode() + b"".join(f"{k}: {v}\r\n".encode() for k, v in kept)
            head += (self._upstream_auth(route) if via else b"") + b"\r\n"
            up_w.write(head)
            route.bytes_up += len(head)
            await up_w.drain()
            route.connections += 1
            await self._pipe(route, reader, writer, up_r, up_w, watch_status=via)
        finally:
            try:
                up_w.close()
            except Exception:
                pass

    async def _pipe(self, route, c_r, c_w, u_r, u_w, watch_status: bool = False) -> None:
        async def up():
            try:
                while True:
                    b = await c_r.read(65536)
                    if not b:
                        break
                    route.bytes_up += len(b)
                    u_w.write(b)
                    await u_w.drain()
            finally:
                try:
                    u_w.write_eof()
                except Exception:
                    pass

        async def down():
            first = watch_status
            while True:
                b = await u_r.read(65536)
                if not b:
                    break
                if first:
                    first = False
                    status = _status(b)
                    if status in REFUSED_STATUSES:
                        route.refused = f"proxy answered {status}"
                route.bytes_down += len(b)
                c_w.write(b)
                await c_w.drain()

        t_up, t_down = asyncio.ensure_future(up()), asyncio.ensure_future(down())
        tasks = [t_up, t_down]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if not t_down.done():
                # the browser finished sending; a response may still be streaming back
                await asyncio.wait([t_down], timeout=300)
        finally:
            for t in tasks:
                t.cancel()


def _status(head: bytes) -> int:
    try:
        parts = head.split(b"\r\n", 1)[0].split(b" ")
        return int(parts[1]) if parts[0].startswith(b"HTTP/") else 0
    except Exception:
        return 0


_GW: Optional[Gateway] = None
_GW_LOCK = threading.Lock()


def gateway() -> Gateway:
    global _GW
    with _GW_LOCK:
        if _GW is None:
            _GW = Gateway()
        return _GW
