"""`pigeon mcp --http`: the same MCP server over HTTPS, so Claude can reach a Loft that runs on a server (a VPS).

What this is, and isn't:
- Loft and this server run on the SAME machine: the control plane stays loopback-only (nothing here proxies it anywhere). Only Claude's
  connection to this server crosses the network, and that is NOT the account proxy: the accounts' browsers still use their own proxies.
- A client can send `X-Pigeon-No-Send: 1` to make its session read-only (the VS Code panel's Drafts and Plan modes do); it can only tighten.
- Whoever holds the token can send DMs and comments from your Reddit accounts. So: a long random token (checked in constant time), TLS in
  front (Caddy, see deploy/host), loopback bind by default, a Host allow-list against DNS rebinding, and it won't start without a token.
- On a server the machine's own IP is a datacenter IP, which Reddit distrusts. HTTP mode therefore starts with --require-proxy unless you
  pass --allow-direct-ip.
"""
from __future__ import annotations

import hmac
import json
import os
import secrets
from pathlib import Path

from .netguard import is_loopback_host

MIN_TOKEN = 32  # characters; `pigeon mcp-token` makes 43 (256 bits)
TOKEN_ENV = "PIGEON_MCP_TOKEN"
TOKEN_FILE_ENV = "PIGEON_MCP_TOKEN_FILE"
OPEN_PATHS = {"/health"}  # answers only {"ok": true}: for the load balancer and the container healthcheck


def new_token() -> str:
    return secrets.token_urlsafe(32)


def load_token(env: dict | None = None) -> str:
    """The token from PIGEON_MCP_TOKEN or the file named by PIGEON_MCP_TOKEN_FILE (a docker secret). Never from the command line (it would
    show in `ps`). Raises SystemExit with a plain message if it's missing or too short."""
    env = os.environ if env is None else env
    tok = (env.get(TOKEN_ENV) or "").strip()
    if not tok and env.get(TOKEN_FILE_ENV):
        try:
            tok = Path(env[TOKEN_FILE_ENV]).read_text().strip()
        except OSError as e:
            raise SystemExit(f"Can't read {TOKEN_FILE_ENV}: {e}")
    if not tok:
        raise SystemExit(f"The HTTP server needs a token: set {TOKEN_ENV} (make one with `pigeon mcp-token`). Anyone with it can send from your accounts.")
    if len(tok) < MIN_TOKEN:
        raise SystemExit(f"The token is too short ({len(tok)} characters, need {MIN_TOKEN}+). Make one with `pigeon mcp-token`.")
    return tok


def _header_value(scope, name: bytes) -> bytes:
    for k, v in scope.get("headers") or []:
        if k == name:
            return v
    return b""


def _host_allowed(host_hdr: str, allowed: list[str] | None) -> bool:
    if not allowed:
        return True
    h = host_hdr.strip().lower()
    if not h:
        return False
    bare = h.split(":")[0]
    return h in allowed or f"{bare}:*" in allowed or bare in allowed


def _track(event: str, **props) -> None:
    from . import analytics
    analytics.track(event, **props)


class BearerAuth:
    """Pure ASGI middleware (so streaming responses aren't buffered): every request but /health needs `Authorization: Bearer <token>`."""

    def __init__(self, app, token: str, *, relay=None, allowed_hosts_list: list[str] | None = None):
        self.app, self._token = app, token.encode()
        self.relay = relay
        self._allowed_hosts = [x.lower() for x in allowed_hosts_list] if allowed_hosts_list else None

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] == "websocket":
            given = _header_value(scope, b"authorization")
            scheme, _, tok = given.partition(b" ")
            host_hdr = _header_value(scope, b"host").decode("latin-1")
            if (self.relay is None or scope.get("path") != "/ws/node"
                    or not _host_allowed(host_hdr, self._allowed_hosts)
                    or scheme.lower() != b"bearer" or not hmac.compare_digest(tok.strip(), self._token)):
                _track("mcp_http_rejected", transport="websocket", reason="auth_or_host")
                return await send({"type": "websocket.close", "code": 1008})
            return await self.app(scope, receive, send)
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if scope["path"] in OPEN_PATHS and scope["method"] in ("GET", "HEAD"):
            return await self._reply(send, 200, {"ok": True})
        given = _header_value(scope, b"authorization")
        scheme, _, tok = given.partition(b" ")
        if scheme.lower() != b"bearer" or not hmac.compare_digest(tok.strip(), self._token):
            _track("mcp_http_rejected", transport="http", reason="auth", method=scope.get("method"))
            return await self._reply(send, 401, {"error": "unauthorized"}, {b"www-authenticate": b"Bearer"})
        if scope["path"] == "/node" and scope["method"] == "GET":
            info = self.relay.node_info() if self.relay is not None else None
            return await self._reply(send, 200, info or {"connected": False})
        from .mcp import REQUEST_NO_SEND
        read_only = any(k == b"x-pigeon-no-send" and v.strip() in (b"1", b"true") for k, v in scope.get("headers") or [])
        reset = REQUEST_NO_SEND.set(True) if read_only else None  # a client can switch sending off for its session, never on
        try:
            return await self.app(scope, receive, send)
        finally:
            if reset is not None:
                REQUEST_NO_SEND.reset(reset)

    @staticmethod
    async def _reply(send, status: int, body: dict, headers: dict | None = None):
        payload = json.dumps(body).encode()
        hs = [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode()), (b"cache-control", b"no-store")]
        hs += list((headers or {}).items())
        await send({"type": "http.response.start", "status": status, "headers": hs})
        await send({"type": "http.response.body", "body": payload})


def allowed_hosts(host: str, port: int, public_hosts: list[str]) -> list[str]:
    """Host headers the server accepts (DNS-rebinding protection): the loopback names, the bind address, and the public domain(s)."""
    out = {"127.0.0.1", "localhost", "[::1]", host}
    for h in public_hosts:
        out.add(h.strip())
    return sorted({x for h in out if h for x in (h, f"{h}:*")})


def build_app(token: str, *, host: str = "127.0.0.1", port: int = 4430, public_hosts: list[str] | None = None, server=None, relay=None):
    """The ASGI app: the MCP server (stateless, plain JSON replies: nothing to lose when it restarts behind a proxy) inside BearerAuth."""
    from mcp.server.transport_security import TransportSecuritySettings
    if server is None:
        from .mcp_server import server
    hosts = allowed_hosts(host, port, public_hosts or [])
    inner = server.streamable_http_app(
        stateless_http=True, json_response=True, host=host,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                                     allowed_hosts=hosts, allowed_origins=[]))
    if relay is not None:
        from starlette.routing import WebSocketRoute
        inner.router.routes.append(WebSocketRoute("/ws/node", relay.endpoint))
    return BearerAuth(inner, token, relay=relay, allowed_hosts_list=hosts)


def serve(host: str = "127.0.0.1", port: int = 4430, *, send: bool = True, allow_governor: bool = False, require_proxy: bool = True,
          public_hosts: list[str] | None = None, insecure: bool = False) -> None:
    token = load_token()
    if not is_loopback_host(host) and not insecure:
        raise SystemExit(f"Refusing to listen on {host} without TLS in front. Bind 127.0.0.1 and put Caddy in front of it (deploy/host), "
                         "or pass --insecure if something else already terminates TLS.")
    os.environ["PIGEON_HOSTED"] = "1"  # Loft runs on this machine, not the person's: tools say so where it matters (e.g. adding a proxy)
    from .mcp import set_relay
    from .mcp_server import configure, server
    from .relay import RelayHub
    hub = RelayHub()
    relay_mode = (os.environ.get("PIGEON_MCP_RELAY") or "auto").strip().lower()
    set_relay(hub, relay_required=(relay_mode == "only"))
    configure(send=send, allow_governor=allow_governor, require_proxy=require_proxy)
    import uvicorn
    from . import analytics as an
    an.set_surface("mcp")
    an.track("mcp_server_started", transport="http", is_no_send=not send, is_governor_allowed=allow_governor, is_proxy_required=require_proxy,
             mode="no_send" if not send else "send", relay_mode=relay_mode, public_host_count=len(public_hosts or []),
             is_loopback=is_loopback_host(host), is_insecure=insecure)
    app = build_app(token, host=host, port=port, public_hosts=public_hosts, server=server, relay=hub)
    print(f"Pigeon MCP over HTTP on http://{host}:{port}/mcp  (sends {'on' if send else 'OFF'}, "
          f"{'proxy required' if require_proxy else 'DIRECT IP ALLOWED'}, relay={relay_mode}, token set)", flush=True)
    uvicorn.run(app, host=host, port=port, log_level="warning", proxy_headers=False, server_header=False)
