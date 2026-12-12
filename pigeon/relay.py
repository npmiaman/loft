"""Option B outbound WebSocket relay: lets a hosted Pigeon MCP server (`pigeon mcp --http`)
drive Loft and Camoufox browsers running locally on the user's machine.

Security model:
  - The user's machine opens an outbound WSS connection to `/ws/node` on the MCP server using the
    same constant-time bearer token (`PIGEON_MCP_TOKEN`).
  - Only `/v1/*` automation calls are forwarded over that socket; the local `:4410` API key stays
    on the user's machine and never crosses the network.
  - Both sides set `trust_env=False` / `proxy=None` so shell proxy env vars never hijack control traffic.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import threading
import uuid
from typing import Any, Callable, Optional
from urllib.parse import urlparse

import httpx

from . import analytics as an
from .netguard import direct_client, require_loopback


def _to_ws_url(remote_url: str) -> str:
    """Convert https://host[/mcp] or http://host into wss://host/ws/node."""
    u = remote_url.strip().rstrip("/")
    if u.endswith("/mcp"):
        u = u[:-4]
    p = urlparse(u if "://" in u else f"https://{u}")
    scheme = "wss" if p.scheme in ("https", "wss", "") else "ws"
    path = p.path.rstrip("/")
    if not path.endswith("/ws/node"):
        path = f"{path}/ws/node"
    return f"{scheme}://{p.netloc}{path}"


class RelayHub:
    """Server-side WebSocket hub holding the active user browser node connection."""

    def __init__(self):
        self._lock = threading.Lock()
        self._ws = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._node: str = ""
        self._pending: dict[str, asyncio.Future] = {}

    def has_node(self) -> bool:
        with self._lock:
            return self._ws is not None and self._loop is not None

    def node_info(self) -> Optional[dict]:
        with self._lock:
            if self._ws is None:
                return None
            return {"connected": True, "node": self._node or "user-node"}

    def _fail_pending(self, msg: str) -> None:
        with self._lock:
            items = list(self._pending.values())
            self._pending.clear()
        for fut in items:
            if not fut.done():
                fut.set_exception(ConnectionError(msg))

    async def endpoint(self, websocket) -> None:
        """Starlette WebSocket endpoint mounted at `/ws/node` (after BearerAuth check)."""
        await websocket.accept()
        node = websocket.headers.get("x-pigeon-node") or "user-node"
        loop = asyncio.get_running_loop()
        with self._lock:
            old_ws, old_loop = self._ws, self._loop
            self._ws = websocket
            self._loop = loop
            self._node = node
        if old_ws is not None and old_ws is not websocket and old_loop is not None:
            try:
                old_loop.call_soon_threadsafe(lambda: asyncio.create_task(old_ws.close(code=4000, reason="replaced")))
            except Exception:
                pass
        import time
        t0, replies = time.time(), 0
        an.track("relay_node_connected", is_replacing=old_ws is not None and old_ws is not websocket)
        try:
            while True:
                raw = await websocket.receive_text()
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if msg.get("type") == "ping":
                    await websocket.send_text(json.dumps({"type": "pong"}))
                    continue
                req_id = msg.get("id")
                if not req_id:
                    continue
                with self._lock:
                    fut = self._pending.pop(req_id, None)
                if fut is not None and not fut.done():
                    replies += 1
                    fut.set_result((int(msg.get("status", 200)), msg.get("json")))
        except Exception:
            pass
        finally:
            with self._lock:
                is_current = self._ws is websocket
                if is_current:
                    self._ws = None
                    self._loop = None
                    self._node = ""
            if is_current:
                self._fail_pending("User browser node disconnected")
            an.track("relay_node_disconnected", duration_ms=int((time.time() - t0) * 1000), reply_count=replies, is_current=is_current)

    async def _send_async(self, method: str, path: str, body: dict | None, timeout: float) -> tuple[int, Any]:
        with self._lock:
            ws = self._ws
            if ws is None:
                raise RuntimeError("No user browser node connected.")
            req_id = uuid.uuid4().hex
            fut = asyncio.get_running_loop().create_future()
            self._pending[req_id] = fut
        try:
            payload = {"id": req_id, "method": method.upper(), "path": path, "body": body, "timeout": timeout}
            await ws.send_text(json.dumps(payload))
            return await asyncio.wait_for(fut, timeout=timeout)
        except Exception:
            with self._lock:
                self._pending.pop(req_id, None)
            raise

    def request(self, method: str, path: str, body: dict | None = None, timeout: float = 135.0) -> tuple[int, Any]:
        """Thread-safe synchronous RPC forwarded over the active WebSocket node."""
        with self._lock:
            ws, loop = self._ws, self._loop
        if ws is None or loop is None:
            an.track("relay_request", ok=False, method=method.upper(), error_kind="no_node")
            raise RuntimeError(
                "No user browser node is connected. On your computer, run `pigeon app --no-window` "
                "and `pigeon bridge https://<your-domain>` to run Camoufox locally."
            )
        import time
        t0 = time.perf_counter()
        cfut = asyncio.run_coroutine_threadsafe(self._send_async(method, path, body, timeout), loop)
        try:
            out = cfut.result(timeout=timeout + 5.0)
            an.track("relay_request", ok=out[0] < 400, status=out[0], method=method.upper(), duration_ms=int((time.perf_counter() - t0) * 1000))
            return out
        except TimeoutError:
            an.track("relay_request", ok=False, method=method.upper(), error_kind="timeout", duration_ms=int((time.perf_counter() - t0) * 1000))
            raise RuntimeError(f"User browser node timed out after {int(timeout)}s on {method} {path}")


def _forward_local(http: httpx.Client, msg: dict) -> dict:
    """Execute one relayed `/v1/*` request against the local Loft app."""
    req_id = msg.get("id", "")
    method = str(msg.get("method") or "GET").upper()
    path = str(msg.get("path") or "")
    if not path.startswith("/"):
        path = "/" + path
    body = msg.get("body")
    timeout = float(msg.get("timeout") or 135.0)
    try:
        r = http.request(method, path, json=body, timeout=timeout)
        try:
            data = r.json() if r.content else {}
        except ValueError:
            data = {"detail": r.text}
        return {"id": req_id, "status": r.status_code, "json": data}
    except httpx.ConnectError:
        return {
            "id": req_id,
            "status": 503,
            "json": {"detail": "Loft isn't running on this computer. Start it with `pigeon app --no-window` (or open the desktop app)."},
        }
    except Exception as e:
        return {"id": req_id, "status": 500, "json": {"detail": str(e)}}


async def run_bridge_once(
    remote_url: str,
    token: str,
    *,
    app_base: str = "http://127.0.0.1:4410/v1",
    api_key: Optional[str] = None,
    node_name: Optional[str] = None,
    transport: httpx.BaseTransport | None = None,
    on_ready: Optional[Callable[[str], None]] = None,
) -> None:
    """Connect once to `<remote_url>/ws/node` and serve forwarded `/v1/*` calls until disconnected."""
    import websockets

    ws_url = _to_ws_url(remote_url)
    base = require_loopback(app_base, "app_base").rstrip("/")
    if not base.endswith("/v1"):
        base = f"{base}/v1"
    if api_key is None:
        from .desktop import api_key as local_api_key
        api_key = local_api_key()
    name = node_name or socket.gethostname()
    http = direct_client(base_url=base, headers={"X-API-Key": api_key}, timeout=140.0, transport=transport)
    headers = {"Authorization": f"Bearer {token}", "X-Pigeon-Node": name}
    try:
        async with websockets.connect(ws_url, additional_headers=headers, proxy=None, ping_interval=20, ping_timeout=20) as ws:
            if on_ready:
                on_ready(ws_url)
            tasks: set[asyncio.Task] = set()

            async def handle(raw_msg: str) -> None:
                try:
                    msg = json.loads(raw_msg)
                except ValueError:
                    return
                if msg.get("type") == "pong":
                    return
                if not msg.get("id"):
                    return
                resp = await asyncio.to_thread(_forward_local, http, msg)
                await ws.send(json.dumps(resp))

            try:
                async for raw in ws:
                    t = asyncio.create_task(handle(raw))
                    tasks.add(t)
                    t.add_done_callback(tasks.discard)
            finally:
                for t in list(tasks):
                    t.cancel()
    finally:
        http.close()


def serve_bridge(
    remote_url: str,
    token: str,
    *,
    app_base: str = "http://127.0.0.1:4410/v1",
    api_key: Optional[str] = None,
    node_name: Optional[str] = None,
) -> None:
    """Keep the local machine connected to the hosted MCP server with automatic reconnect."""
    import time

    ws_url = _to_ws_url(remote_url)
    delay = 1.0
    an.set_surface("cli")
    an.track("bridge_started", is_wss=ws_url.startswith("wss://"), has_node_name=bool(node_name))
    print(f"Connecting local Camoufox browser node to {ws_url} ...", flush=True)
    while True:
        connected = False

        def ready(_u: str) -> None:
            nonlocal connected, delay
            connected = True
            delay = 1.0
            an.track("bridge_connected")
            print(f"Connected to {ws_url} — remote MCP now drives Camoufox on this machine.", flush=True)

        try:
            asyncio.run(run_bridge_once(remote_url, token, app_base=app_base, api_key=api_key, node_name=node_name, on_ready=ready))
        except KeyboardInterrupt:
            an.track("bridge_stopped")
            print("Bridge stopped.", flush=True)
            return
        except Exception as e:
            an.track("bridge_disconnected", was_connected=connected, error_kind=type(e).__name__, retry_delay_ms=int(delay * 1000))
            print(f"Bridge connection ended ({type(e).__name__}: {e}); retrying in {int(delay)}s...", flush=True)
        if connected:
            print("Bridge disconnected; reconnecting...", flush=True)
        time.sleep(delay)
        delay = min(delay * 2.0, 15.0)
