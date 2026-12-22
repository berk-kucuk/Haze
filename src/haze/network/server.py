"""
Host-mode asyncio TCP server.

Handshake sequence per client:
  C→S  {"type": "hello", "public_key": "<b64>", "nick": "<nick>"}
  S→C  {"type": "welcome", "public_key": "<b64>", "nonce": "<b64>", "ciphertext": "<b64>",
        "nick": "<nick>"}
       (ciphertext = session_key wrapped with ECDH-derived key; nick = the one
       this client got, which differs from the one it asked for if that was
       taken — older clients ignore the field)
  S→C  encrypted({"type": "userlist", "users": [...]})
  S→all encrypted({"type": "join", "nick": "<nick>"})

After handshake all frames are encrypted envelopes.
"""

import asyncio
import base64
import hashlib
import hmac
import os
import random
import socket
import time
from collections import deque
from typing import Callable

from ..crypto.e2e import SessionCrypto
from ..crypto import session_auth
from ..logging_setup import get_logger
from . import protocol as proto
from .outbox import Outbox

log = get_logger("server")

# While the host streams a file of its own, it reads ahead of each recipient by
# at most this much, and stops waiting for one that takes nothing for a while.
_FILE_WINDOW = 8 * 1024 * 1024
_FILE_STALL = 60.0


def _hash_password(password: str) -> str:
    if not password:
        return ""
    return hashlib.sha256(b"haze-session-v1:" + password.encode()).hexdigest()


class ThrottleBusy(Exception):
    """This attempt was given up unchecked to make room for another one."""


class _PasswordThrottle:
    """Online-guessing brake for the session password.

    Shared by both join paths (native TCP and the browser gateway) so they
    cannot be played against each other. After failures every check first waits
    2, 4, 8, 16, then 30 s — also the one with the right password, or the
    speed of the answer would give it away; failures older than WINDOW are
    forgotten. At most MAX_WAITING checks wait at a time, so opening many
    connections at once buys a guesser no more than that many answers per wait.

    There is deliberately no hard lock-out, and no line to stand in. A lock-out
    after 20 failures let anyone who knew the onion address keep the real
    participants out by guessing wrong; waiting one after the other did the
    same with a line of wrong guesses in front of them. Now nobody waits longer
    than one delay, and when there is no room one waiting attempt, picked at
    random, is dropped without an answer (its client simply tries again).
    """

    WINDOW = 600.0
    MAX_WAITING = 8

    def __init__(self) -> None:
        self._fails: deque[float] = deque()
        self._waiting: list[asyncio.Future] = []
        self._sleep = asyncio.sleep          # replaced by the tests

    @staticmethod
    def delay_for(failures: int) -> float:
        return 0.0 if failures <= 0 else float(min(2 ** min(failures, 5), 30))

    async def check(self, is_correct: Callable[[], bool]) -> bool:
        """True if `is_correct()` says so; every wrong answer slows the next.
        Raises ThrottleBusy if the attempt was dropped unchecked."""
        now = time.monotonic()
        while self._fails and now - self._fails[0] > self.WINDOW:
            self._fails.popleft()
        if self._fails:
            await self._wait(self.delay_for(len(self._fails)))
        if is_correct():
            return True
        self._fails.append(time.monotonic())
        return False

    async def _wait(self, secs: float) -> None:
        dropped = asyncio.get_running_loop().create_future()
        self._waiting.append(dropped)
        if len(self._waiting) > self.MAX_WAITING:
            loser = random.SystemRandom().choice(self._waiting)
            self._waiting.remove(loser)
            loser.set_result(None)
        sleeping = asyncio.ensure_future(self._sleep(secs))
        try:
            await asyncio.wait({sleeping, dropped}, return_when=asyncio.FIRST_COMPLETED)
            if dropped.done():
                raise ThrottleBusy
        finally:
            sleeping.cancel()
            if dropped in self._waiting:
                self._waiting.remove(dropped)


class ChatServer:
    def __init__(
        self,
        host_nick: str,
        local_port: int,
        on_event: Callable[[dict], None],
        session_password: str = "",
        onion_address: str = "",
    ) -> None:
        self._host_nick = host_nick
        self._local_port = local_port
        self._on_event = on_event
        # v1 digest: still what old native clients and the browser page send.
        self._session_password_hash = _hash_password(session_password)
        # v2 key (see crypto/session_auth.py): bound to this host's onion
        # address, so it is derived once that address is known.
        self._session_password = session_password
        self._auth_key: bytes | None = None
        if onion_address:
            self.set_onion_address(onion_address)
        self._pw_throttle = _PasswordThrottle()

        # nick → (reader, writer, per-conn crypto)
        self._clients: dict[str, tuple[asyncio.StreamReader, asyncio.StreamWriter, SessionCrypto]] = {}
        # Every nick handed out in this session, native and web alike, kept
        # after its owner leaves. A nick is the only identity the protocol has:
        # clients accept a delete/edit/file chunk only from the nick that wrote
        # the message or started the transfer, so a newcomer who could take a
        # departed user's nick could edit and delete everything they wrote.
        self._used_nicks: set[str] = {host_nick}
        self._server: asyncio.AbstractServer | None = None

        # Each client's outgoing queue and the one task that writes to it.
        self._outboxes: dict[str, Outbox] = {}
        # Every open connection, joined or still in the handshake.
        self._writers: set[asyncio.StreamWriter] = set()
        # The browser gateway (WebChatServer sets it): gets every broadcast.
        self.web = None
        self._stopped = False

    def set_onion_address(self, onion_address: str) -> None:
        """The address clients reach this host at; their v2 proofs are bound
        to it. Without it a v2 join cannot be verified and is refused."""
        if self._session_password and session_auth.onion_id(onion_address):
            self._auth_key = session_auth.auth_key(self._session_password, onion_address)

    async def _password_ok(self, hello: dict, reader, writer) -> bool:
        """Step 1b of the handshake, for a password-protected session.

        A client that announces auth v2 gets a one-time challenge and answers
        with a proof bound to this onion and to its own public key; nothing it
        sends would open the session anywhere else. A client that does not
        (older desktop / mobile builds) still sends the v1 digest, which is
        accepted for compatibility — the browser page sends it too, and the
        page comes from this host, so there it reveals nothing new.
        """
        if hello.get("auth") == session_auth.VERSION:
            challenge = session_auth.new_challenge()
            await proto.send_msg(writer, {"type": "challenge", "nonce": challenge})
            answer = await asyncio.wait_for(proto.recv_msg(reader), timeout=60)
            given = str(answer.get("proof", "")) if answer.get("type") == "auth" else ""
            key = self._auth_key
            if key is None:
                log.warning("v2 join refused: this host's onion address is not set")
            expected = session_auth.proof(key, challenge, str(hello.get("public_key", ""))) if key else None
            return await self._pw_throttle.check(
                lambda: expected is not None and hmac.compare_digest(given, expected))
        given = str(hello.get("password_hash", ""))
        return await self._pw_throttle.check(
            lambda: hmac.compare_digest(given, self._session_password_hash))

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self, sock: socket.socket | None = None) -> None:
        """Listen on `sock` (see ports.reserve) or on the configured port.
        Raises OSError if that is not possible."""
        if sock is not None:
            self._server = await asyncio.start_server(self._handle_client, sock=sock)
        else:
            self._server = await asyncio.start_server(
                self._handle_client, host="127.0.0.1", port=self._local_port)

    async def stop(self) -> None:
        self._stopped = True
        # Connections first: since Python 3.12 wait_closed() waits for them
        # too, so awaiting it before closing them never returned — and the
        # keys below were never wiped.
        if self._server:
            self._server.close()
        for outbox in self._outboxes.values():
            outbox.close()
        self._outboxes.clear()
        for _, _, conn_crypto in self._clients.values():
            conn_crypto.wipe()
        self._clients.clear()
        for writer in list(self._writers):
            writer.close()
        if self._server:
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=1.0)
            except asyncio.TimeoutError:
                pass

    # ------------------------------------------------------------------
    # Send helpers
    # ------------------------------------------------------------------

    def _broadcast(self, payload: dict, exclude_nick: str | None = None) -> None:
        """Queue payload for every participant, native and browser alike."""
        for nick, outbox in list(self._outboxes.items()):
            if nick != exclude_nick:
                outbox.put(payload)
        if self.web is not None:
            self.web.broadcast(payload, exclude=exclude_nick)

    def _all_outboxes(self) -> list[Outbox]:
        return list(self._outboxes.values()) + (self.web.outboxes() if self.web else [])

    def roster(self) -> list[str]:
        """Everyone in the session. The host is first: clients rely on it."""
        return [self._host_nick, *self._clients, *(self.web.nicks() if self.web else [])]

    def _relay(self, payload: dict) -> None:
        """A guest's event: show it to the host, pass it to everyone else.
        Its author already has it."""
        self._on_event(payload)
        self._broadcast(payload, exclude_nick=payload["nick"])

    # ------------------------------------------------------------------
    # Host sends messages
    # ------------------------------------------------------------------

    async def send_chat(self, content: str, msg_id: str | None = None,
                        reply_to_nick: str | None = None, reply_to_content: str | None = None,
                        disappear_secs: int = 0) -> None:
        payload = proto.make_chat(self._host_nick, content, msg_id, reply_to_nick, reply_to_content,
                                  disappear_secs)
        self._on_event(payload)
        self._broadcast(payload)

    async def send_panic(self) -> None:
        """Returns once the notice is on its way: the host wipes and exits
        right after this."""
        payload = proto.make_panic(self._host_nick)
        self._on_event(payload)
        self._broadcast(payload)
        boxes = self._all_outboxes()
        if boxes:
            await asyncio.gather(*(b.flush(1.5) for b in boxes))

    async def send_file(self, file_id: str, filename: str, mime: str, data: bytes) -> None:
        size = proto.CHUNK_SIZE
        total = (len(data) + size - 1) // size
        self._broadcast(proto.make_file_start(
            self._host_nick, file_id, filename, mime, len(data), total))
        stalled: set[Outbox] = set()
        for i in range(total):
            chunk = data[i * size:(i + 1) * size]
            self._broadcast(proto.make_file_chunk(
                self._host_nick, file_id, i, base64.b64encode(chunk).decode()))
            await self._pace(stalled)
        self._broadcast(proto.make_file_end(self._host_nick, file_id))

    async def _pace(self, stalled: set[Outbox]) -> None:
        """Hold the next chunk back until everyone has nearly caught up."""
        seen: dict[Outbox, tuple[int, float]] = {}
        while True:
            now, behind = time.monotonic(), False
            for box in self._all_outboxes():
                left = box.file_backlog
                if left <= _FILE_WINDOW:
                    stalled.discard(box)
                    continue
                if box in stalled:
                    continue
                last, since = seen.get(box, (None, now))
                if left != last:
                    seen[box] = (left, now)
                elif now - since > _FILE_STALL:
                    stalled.add(box)
                    continue
                behind = True
            if not behind:
                return
            await asyncio.sleep(0.05)

    async def kick_client(self, nick: str) -> None:
        outbox = self._outboxes.get(nick)
        if outbox is None:
            if self.web is not None:
                await self.web.kick(nick)
            return
        # Through the client's own queue rather than a direct write, which
        # could interleave with a frame being sent.
        outbox.put(proto.make_kicked())
        await outbox.finish(2.0)
        await self._disconnect_client(nick)

    async def send_typing(self, is_typing: bool) -> None:
        self._broadcast(proto.make_typing(self._host_nick, is_typing))

    @staticmethod
    def web_traffic_key() -> bytes:
        """A fresh AES-GCM key for one browser connection (audit H14): no
        longer one key shared by every browser guest."""
        return os.urandom(32)

    def receive_web(self, payload: dict) -> None:
        """An event from a browser guest, already validated and stamped with
        that guest's nick by the gateway."""
        self._relay(payload)

    async def send_delete(self, msg_id: str) -> None:
        payload = proto.make_delete(self._host_nick, msg_id)
        self._on_event(payload)
        self._broadcast(payload)

    async def send_edit(self, msg_id: str, content: str) -> None:
        payload = proto.make_edit(self._host_nick, msg_id, content)
        self._on_event(payload)
        self._broadcast(payload)

    # ------------------------------------------------------------------
    # Client handler
    # ------------------------------------------------------------------

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        conn_crypto = SessionCrypto()
        # Set only once this connection owns the nick. The one it ASKED for
        # must never get here: the clean-up below used to disconnect whoever
        # had that nick, so a wrong password threw a real user out.
        nick: str | None = None
        self._writers.add(writer)
        try:
            # Step 1: receive hello
            hello = await asyncio.wait_for(proto.recv_msg(reader), timeout=30)
            if hello.get("type") != "hello":
                return
            client_pub = hello["public_key"]
            wanted = self._sanitize_nick(hello.get("nick", "anonymous"))

            # Step 1b: password check (if session is protected)
            if self._session_password_hash:
                if not await self._password_ok(hello, reader, writer):
                    await proto.send_msg(writer, {"type": "auth_failed"})
                    return

            if self._stopped:              # while the password check waited
                return

            # Deduplicate nick. The suffix used to be len(clients)+1, taken
            # once and never re-checked, so after someone left it could name a
            # user who was still here ("bob", "carol", "bob_3"; carol leaves;
            # the next "bob" became "bob_3" too) — overwriting that user's
            # entry, message queue and writer task, and letting the newcomer
            # speak under an identity nobody could tell apart. Probe until free.
            # Nicks of users who already left count as taken too (see
            # _used_nicks): a returning user comes back as "bob_2".
            assigned = self.claim_nick(wanted)

            # Step 2: ECDH + wrap this connection's own key (audit H14).
            # There used to be one group key for everybody, so a user who left
            # or was kicked kept a key that still decrypted everyone else's
            # traffic. The host decrypts every frame and re-encrypts it per
            # recipient anyway, so each connection gets a key of its own
            # (and a fresh host X25519 key): whoever leaves takes a key that
            # opens nothing but their own past. Clients see no difference —
            # they unwrap whatever key their welcome carries.
            conn_crypto.generate_session_key()
            wrapped = conn_crypto.wrap_session_key(client_pub)
            welcome = {
                "type": "welcome",
                "public_key": conn_crypto.public_key_b64,
                "nonce": wrapped["nonce"],
                "ciphertext": wrapped["ciphertext"],
                # A client that took its own wish for its nick showed another
                # user's messages as its own.
                "nick": assigned,
            }
            await proto.send_msg(writer, welcome)

            # Step 3: register, and queue the user list as the first frame.
            # Nobody can join between the two, and from here on every send
            # goes through the outbox, never straight to the socket.
            users = self.roster()
            nick = assigned
            self._clients[nick] = (reader, writer, conn_crypto)

            async def send(payload: dict) -> None:
                await proto.send_msg(writer, conn_crypto.encrypt(payload))

            async def dead() -> None:
                await self._disconnect_client(assigned)

            outbox = self._outboxes[nick] = Outbox(send, dead)
            outbox.put(proto.make_userlist(users))

            # Step 4: broadcast join to everyone (including new client)
            join_payload = proto.make_join(nick)
            self._on_event(join_payload)
            self._broadcast(join_payload)

            # Step 5: read loop
            uploads = proto.UploadGate(nick)
            while True:
                frame = await proto.recv_msg(reader)
                if frame.get("type") != "encrypted":
                    continue
                inner = conn_crypto.decrypt(frame)
                msg_type = inner.get("type")

                if msg_type in ("chat", "typing", "delete", "edit"):
                    event = proto.clean_guest_event(nick, inner)
                    if event is not None:
                        self._relay(event)

                elif msg_type in ("file_start", "file_chunk", "file_end"):
                    event = uploads.accept(inner)
                    if event is not None:
                        self._relay(event)

                elif msg_type == "ping":
                    ts = inner.get("ts", 0.0)
                    if isinstance(ts, (int, float)):
                        outbox.put(proto.make_pong(ts))

                elif msg_type == "leave":
                    return

                elif msg_type == "panic":
                    # A guest's panic takes that guest out, not the room: only
                    # the host is told (as a notice); everyone else, browsers
                    # included, sees them leave. Relaying it as "panic" made
                    # every other client wipe and leave — any guest could end
                    # the session for all.
                    self._on_event(proto.make_panic(nick))
                    return

        except (asyncio.IncompleteReadError, ConnectionError, asyncio.TimeoutError, ThrottleBusy):
            pass
        except Exception as exc:
            log.debug("connection dropped: %r", exc)
        finally:
            if nick is not None:
                await self._disconnect_client(nick)
            self._writers.discard(writer)
            writer.close()
            conn_crypto.wipe()

    async def _disconnect_client(self, nick: str) -> None:
        entry = self._clients.pop(nick, None)
        outbox = self._outboxes.pop(nick, None)
        if outbox is not None:
            outbox.close()
        if entry:
            _, writer, crypto = entry
            writer.close()
            crypto.wipe()
            leave_payload = proto.make_leave(nick)
            self._on_event(leave_payload)
            self._broadcast(leave_payload)

    def claim_nick(self, wanted: str) -> str:
        """Reserve a nick nobody has had in this session, based on `wanted`.

        Shared with the web gateway, so native and browser users draw from one
        pool. Synchronous on purpose: check-and-add cannot be interleaved by
        another handshake on the event loop.
        """
        nick, n = wanted, 2
        while nick in self._used_nicks:
            nick = f"{wanted}_{n}"
            n += 1
        self._used_nicks.add(nick)
        return nick

    @staticmethod
    def _sanitize_nick(nick: str) -> str:
        allowed = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
        sanitized = "".join(c for c in str(nick) if c in allowed)[:20]
        return sanitized or "anon"
