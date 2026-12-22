"""
HTTP + WebSocket bridge that lets Tor Browser users join a Haze chat session.

Virtual port mapping:
  .onion:80   → this HTTP server  (web browsers)
  .onion:5222 → ChatServer TCP    (native Haze clients)

Web clients speak a simple JSON WebSocket protocol. Events are bridged
to/from native TCP clients transparently.

Extra HTTP routes:
  GET  /logo.png   — the Haze wordmark used by the page
  WS "renew"       — rotate Tor circuits (NEWNYM) without dropping sessions
                     (joined guests only, at most once per RENEW_INTERVAL)
"""

import asyncio
import hashlib
import hmac
import json
import socket
import time
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import urlsplit

from aiohttp import web, WSMsgType

from ..crypto import session_auth, webe2e
from . import protocol as proto
from .outbox import Outbox
from .server import ChatServer, ThrottleBusy
from ..logging_setup import get_logger

log = get_logger("web")

# The page is a real file rather than a string literal because the Android
# client serves the very same bytes from its assets/web/ directory. Keeping one
# canonical copy is the only way two implementations of the same chat stay
# looking like one product.
_WEB_DIR = Path(__file__).resolve().parent.parent / "assets" / "web"
_INDEX_FILE = _WEB_DIR / "index.html"
_LOGO_FILE = _WEB_DIR / "logo.png"


def _hash_password(password: str) -> str:
    if not password:
        return ""
    return hashlib.sha256(b"haze-session-v1:" + password.encode()).hexdigest()

_ALLOWED_NICK = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")

_FILE_FRAMES = frozenset({"file_start", "file_chunk", "file_end"})
_MAX_WEB_CHAT_CHARS = 4000


def _read_page() -> str:
    """Load the chat page. Read once at import; it never changes at runtime."""
    try:
        return _INDEX_FILE.read_text(encoding="utf-8")
    except OSError as exc:
        # Serving a broken page would look like a Tor failure to the guest, so
        # say plainly what went wrong instead.
        return (
            "<!DOCTYPE html><meta charset='utf-8'>"
            "<body style='background:#080808;color:#d4d4d4;font-family:system-ui;"
            "padding:40px'><h1>Haze</h1><p>The web chat page is missing from this "
            f"installation.</p><p style='color:#666;font-size:12px'>{exc}</p></body>"
        )


_HTML = _read_page()


def _csp_hashes(html: str, tag: str) -> str:
    import base64
    import re
    return " ".join(
        "'sha256-" + base64.b64encode(hashlib.sha256(body.encode()).digest()).decode() + "'"
        for body in re.findall(rf"<{tag}>(.*?)</{tag}>", html, re.S))


# Sent with the page (audit H10). The page's own <meta> policy has to allow
# 'unsafe-inline' and cannot forbid framing; this header names the exact
# inline script and style by hash instead, and adds what a meta tag cannot.
# A browser applies both policies, so the stricter one wins.
_PAGE_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; img-src 'self' blob:; media-src blob:; "
        f"script-src {_csp_hashes(_HTML, 'script')}; style-src {_csp_hashes(_HTML, 'style')}; "
        "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

def _hostname(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


#: Seconds between two circuit renewals requested from the page. Tor itself
#: refuses NEWNYM more often than every 10 s.
RENEW_INTERVAL = 30.0


class WebChatServer:
    """
    Bridges Tor Browser ↔ native Haze clients.

    - Serves the HTML chat UI on GET /
    - Accepts WebSocket connections on GET /ws
    - WS {"type": "renew"} → rotate Tor circuits via renew_circuit_cb (NEWNYM),
      only for a guest who has joined, and not more than once per RENEW_INTERVAL
    - ChatServer hands every broadcast to broadcast(), whoever it came from
    - Events from web clients go to the host and everyone else via
      ChatServer.receive_web
    """

    def __init__(
        self,
        host_nick: str,
        http_port: int,
        chat_server: ChatServer,
        qt_callback: Callable[[dict], None],
        loop: asyncio.AbstractEventLoop,
        renew_circuit_cb: Callable[[], None] | None = None,
        session_password: str = "",
        onion_address: str = "",
    ) -> None:
        # The only name this server answers to. It also listens on localhost,
        # where any page open in the host's own browser can reach it: without
        # this check such a page could join the session.
        self._onion = session_auth.onion_id(onion_address)
        self._host_nick = host_nick
        self._http_port = http_port
        self._chat_server = chat_server
        self._qt_callback = qt_callback
        self._loop = loop
        self._renew_circuit_cb = renew_circuit_cb
        self._last_renew = -RENEW_INTERVAL
        self._session_password_hash = _hash_password(session_password)
        # Joined browsers: nick → what closes that connection.
        self._ws_clients: dict[str, Callable[[], Awaitable[None]]] = {}
        # One queue and writer per browser: one that stops reading must hold
        # up neither the others nor the host's memory.
        self._outboxes: dict[str, Outbox] = {}
        self._open: set[web.WebSocketResponse] = set()   # joined or not
        self._runner: web.AppRunner | None = None
        chat_server.web = self

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self, sock: socket.socket | None = None) -> None:
        """Listen on `sock` (see ports.reserve) or on the configured port.
        Raises OSError if that is not possible."""
        app = web.Application(middlewares=[self._only_our_address])
        app.router.add_get("/", self._handle_index)
        app.router.add_get("/logo.png", self._handle_logo)
        app.router.add_get("/ws", self._handle_ws)
        self._runner = web.AppRunner(app, shutdown_timeout=1.0)
        await self._runner.setup()
        if sock is not None:
            site: web.BaseSite = web.SockSite(self._runner, sock)
        else:
            site = web.TCPSite(self._runner, "127.0.0.1", self._http_port)
        await site.start()

    async def stop(self) -> None:
        for outbox in self._outboxes.values():
            outbox.close()
        self._outboxes.clear()
        self._ws_clients.clear()
        if self._open:
            # Without waiting long for the browsers' side of the goodbye.
            await asyncio.wait([asyncio.ensure_future(ws.close(code=1001))
                                for ws in list(self._open)], timeout=1.0)
        if self._runner:
            await self._runner.cleanup()
            self._runner = None

    @web.middleware
    async def _only_our_address(self, request: web.Request, handler):
        """Refuse requests that were not made for this onion address.

        Host names the address the browser dialled, and Origin the page that
        opened the WebSocket; a script can forge neither. Subdomains count as
        ours, Tor routes them here as well.
        """
        host = _hostname("//" + request.headers.get("Host", ""))
        ours = not self._onion or host == self._onion or host.endswith("." + self._onion)
        origin = request.headers.get("Origin")
        if not ours or (origin is not None and _hostname(origin) != host):
            raise web.HTTPForbidden()
        return await handler(request)

    # ------------------------------------------------------------------
    # HTTP handlers
    # ------------------------------------------------------------------

    async def _handle_index(self, request: web.Request) -> web.Response:
        return web.Response(text=_HTML, content_type="text/html", headers=_PAGE_HEADERS)

    async def _handle_logo(self, request: web.Request) -> web.Response:
        """The wordmark shown on the join card and in the top bar.

        A separate route rather than a data: URI so it is fetched once and
        cached, instead of inflating every page load over a Tor circuit.
        """
        try:
            body = _LOGO_FILE.read_bytes()
        except OSError:
            raise web.HTTPNotFound()
        return web.Response(
            body=body,
            content_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    def _renew(self) -> bool:
        """Rotate the host's Tor circuits for a joined guest (audit H9).

        This used to be POST /api/renew, open to anyone who knew the onion
        address — no password, no join — and it answered with the exception
        text. Now it is a message on a guest's encrypted socket, rate-limited
        for everyone together, and a failure is only "no".
        """
        now = time.monotonic()
        if self._renew_circuit_cb is None or now - self._last_renew < RENEW_INTERVAL:
            return False
        self._last_renew = now
        try:
            self._renew_circuit_cb()
            return True
        except Exception as exc:
            log.warning("circuit renewal failed: %r", exc)
            return False

    # ------------------------------------------------------------------
    # WebSocket handler
    # ------------------------------------------------------------------

    async def _handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(request)
        nick: str | None = None
        # Set once the browser has completed the key exchange. Until then the
        # only frame accepted is "hello"; afterwards every frame in both
        # directions is an "encrypted" envelope.
        traffic_key: bytes | None = None
        uploads: proto.UploadGate | None = None
        outbox: Outbox | None = None

        async def send(payload: dict) -> None:
            await ws.send_json(webe2e.encrypt(traffic_key, payload))

        async def hang_up() -> None:
            """Ends the read loop below, which then announces the leave."""
            try:
                await asyncio.wait_for(ws.close(), timeout=2.0)
            except asyncio.TimeoutError:
                pass
            if request.transport is not None:      # a peer that ignores goodbyes
                request.transport.abort()

        self._open.add(ws)
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    try:
                        data = json.loads(msg.data)
                    except Exception:
                        continue
                    if not isinstance(data, dict):
                        continue
                    mtype = data.get("type")

                    if mtype == "hello" and traffic_key is None:
                        # Key exchange first, so the nickname and the session
                        # password below never cross the socket in the clear.
                        try:
                            key = self._chat_server.web_traffic_key()
                            welcome = webe2e.wrap_traffic_key(
                                str(data.get("pubkey", "")),
                                str(data.get("alg", "")),
                                key,
                            )
                        except webe2e.WebCryptoError:
                            await ws.close()
                            return ws
                        traffic_key = key
                        await ws.send_json({"type": "welcome", **welcome})
                        continue

                    if traffic_key is None:
                        # Anything before the handshake is not part of the
                        # protocol; drop the connection rather than guess.
                        await ws.close()
                        return ws

                    if mtype != "encrypted":
                        continue
                    try:
                        data = webe2e.decrypt(traffic_key, data)
                    except webe2e.WebCryptoError:
                        await ws.close()
                        return ws
                    mtype = data.get("type")

                    if mtype == "join" and nick is None:
                        # Password check before admitting
                        if self._session_password_hash:
                            # Same brake as the native path (shared state).
                            given = str(data.get("password_hash", ""))
                            try:
                                ok = await self._chat_server._pw_throttle.check(
                                    lambda: hmac.compare_digest(
                                        given.encode(), self._session_password_hash.encode()))
                            except ThrottleBusy:
                                await ws.close()       # the page offers to try again
                                return ws
                            if not ok:
                                await send({"type": "auth_failed"})
                                await ws.close()
                                return ws

                        if ws.closed:                  # gone while the check waited
                            return ws
                        users = self._chat_server.roster()
                        nick = self._make_nick(data.get("nick", ""), prefix="[web]")
                        uploads = proto.UploadGate(nick)
                        self._ws_clients[nick] = hang_up
                        outbox = self._outboxes[nick] = Outbox(send, hang_up)
                        # Tell the page which nick it actually got ("[web]…",
                        # with a suffix if taken), so it can tell itself apart
                        # from a native user of the same name.
                        outbox.put({"type": "joined", "nick": nick})
                        outbox.put(proto.make_userlist(users + [nick]))

                        # Notify Qt and everyone else about the new participant
                        join_ev = proto.make_join(nick)
                        self._qt_callback(join_ev)
                        self._chat_server._broadcast(join_ev, exclude_nick=nick)

                    elif nick is None or outbox is None:
                        continue

                    elif mtype in ("chat", "typing", "edit", "delete"):
                        # The nick is stamped here, so a browser can speak for
                        # nobody else — exactly as for a native client.
                        event = proto.clean_guest_event(nick, data, _MAX_WEB_CHAT_CHARS)
                        if event is not None:
                            self._chat_server.receive_web(event)

                    elif mtype in _FILE_FRAMES:
                        event = uploads.accept(data)
                        if event is not None:
                            self._chat_server.receive_web(event)

                    elif mtype == "renew":
                        outbox.put({"type": "renewed", "ok": self._renew()})

                elif msg.type == WSMsgType.ERROR:
                    break

        finally:
            self._open.discard(ws)
            if nick is not None and self._ws_clients.pop(nick, None) is not None:
                self._outboxes.pop(nick).close()
                leave_ev = proto.make_leave(nick)
                self._qt_callback(leave_ev)
                self._chat_server._broadcast(leave_ev)

        return ws

    # ------------------------------------------------------------------
    # Called by ChatServer
    # ------------------------------------------------------------------

    def broadcast(self, payload: dict, exclude: str | None = None) -> None:
        for nick, outbox in list(self._outboxes.items()):
            if nick != exclude:
                outbox.put(payload)

    def outboxes(self) -> list[Outbox]:
        return list(self._outboxes.values())

    def nicks(self) -> list[str]:
        return list(self._ws_clients)

    async def kick(self, nick: str) -> None:
        outbox, hang_up = self._outboxes.get(nick), self._ws_clients.get(nick)
        if outbox is None or hang_up is None:
            return
        outbox.put(proto.make_kicked())
        await outbox.finish(2.0)
        await hang_up()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _make_nick(self, raw: str, prefix: str = "") -> str:
        sanitized = "".join(c for c in str(raw) if c in _ALLOWED_NICK)[:20]
        base = prefix + (sanitized or "user")
        # One pool with the native clients, including nicks of users who have
        # left: see ChatServer._used_nicks.
        return self._chat_server.claim_nick(base)
