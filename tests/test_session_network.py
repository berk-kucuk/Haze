"""The host's servers under guests who do not play along, and Tor's launch.

    python -m unittest discover -s tests   (no Tor, no real $HOME)
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

_HOME = tempfile.mkdtemp(prefix="haze-test-home-")
os.environ["HOME"] = _HOME
os.environ["XDG_STATE_HOME"] = os.path.join(_HOME, ".local", "state")
os.environ["XDG_CONFIG_HOME"] = os.path.join(_HOME, ".config")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import aiohttp  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey  # noqa: E402
from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: E402
from cryptography.hazmat.primitives.hashes import SHA256  # noqa: E402
from cryptography.hazmat.primitives.kdf.hkdf import HKDF  # noqa: E402

from haze.crypto import webe2e  # noqa: E402
from haze.crypto.e2e import SessionCrypto  # noqa: E402
from haze.network import outbox, ports, protocol as proto  # noqa: E402
from haze.network.client import ChatClient  # noqa: E402
from haze.network.server import ChatServer  # noqa: E402
from haze.network.web_server import WebChatServer  # noqa: E402

ONION = "a" * 56 + ".onion"
PASSWORD = "s3cret"


class Native:
    def __init__(self, r, w, crypto, nick):
        self.r, self.w, self.crypto, self.nick = r, w, crypto, nick
        self.got: list[dict] = []
        self.closed = asyncio.Event()
        self.task = asyncio.create_task(self._read())

    async def _read(self):
        try:
            while True:
                self.got.append(self.crypto.decrypt(await proto.recv_msg(self.r)))
        except (asyncio.IncompleteReadError, ConnectionError):
            self.closed.set()

    async def send(self, payload):
        await proto.send_msg(self.w, self.crypto.encrypt(payload))


class Web:
    """A browser guest, speaking the page's protocol."""

    def __init__(self, ws, key):
        self.ws, self.key, self.got = ws, key, []
        self.closed = asyncio.Event()
        self.task = asyncio.create_task(self._read())

    async def _read(self):
        async for m in self.ws:
            self.got.append(webe2e.decrypt(self.key, json.loads(m.data)))
        self.closed.set()

    async def send(self, payload):
        await self.ws.send_json(webe2e.encrypt(self.key, payload))


class NetCase(unittest.IsolatedAsyncioTestCase):
    password = ""

    async def asyncSetUp(self):
        self.events: list[dict] = []
        self.chat = ChatServer("host", 0, self.events.append,
                               session_password=self.password, onion_address=ONION)
        self.web = WebChatServer("host", 0, self.chat, self.events.append,
                                 asyncio.get_running_loop(), session_password=self.password,
                                 onion_address=ONION)
        s1, s2 = ports.reserve(), ports.reserve()
        self.port, self.web_port = s1.getsockname()[1], s2.getsockname()[1]
        await self.chat.start(s1)
        await self.web.start(s2)
        self.http = aiohttp.ClientSession()
        self.guests = []

    async def asyncTearDown(self):
        await asyncio.wait_for(asyncio.gather(self.web.stop(), self.chat.stop()), 5)
        for g in self.guests:
            g.task.cancel()
            if isinstance(g, Native):
                g.w.close()
        await self.http.close()

    async def raw_hello(self, nick, password=""):
        r, w = await asyncio.open_connection("127.0.0.1", self.port)
        c = SessionCrypto()
        digest = hashlib.sha256(b"haze-session-v1:" + password.encode()).hexdigest() if password else ""
        await proto.send_msg(w, {"type": "hello", "public_key": c.public_key_b64,
                                 "nick": nick, "password_hash": digest})
        return r, w, c, await asyncio.wait_for(proto.recv_msg(r), 5)

    async def native(self, nick, password="") -> Native:
        r, w, c, welcome = await self.raw_hello(nick, password)
        self.assertEqual(welcome["type"], "welcome")
        c.unwrap_session_key(welcome["public_key"], welcome["nonce"], welcome["ciphertext"])
        g = Native(r, w, c, welcome["nick"])
        self.guests.append(g)
        await self.until(lambda: any(e["type"] == "join" and e["nick"] == g.nick for e in g.got))
        return g

    async def ws(self, headers=None):
        return await self.http.ws_connect(
            f"http://127.0.0.1:{self.web_port}/ws",
            headers=headers or {"Host": ONION, "Origin": f"http://{ONION}"}, max_msg_size=0)

    async def browser(self, nick) -> Web:
        ws = await self.ws()
        priv = X25519PrivateKey.generate()
        raw = serialization.Encoding.Raw, serialization.PublicFormat.Raw
        await ws.send_json({"type": "hello", "alg": "X25519",
                            "pubkey": base64.b64encode(priv.public_key().public_bytes(*raw)).decode()})
        w = json.loads((await ws.receive()).data)
        shared = priv.exchange(X25519PublicKey.from_public_bytes(base64.b64decode(w["pubkey"])))
        wrap = HKDF(SHA256(), 32, None, b"haze-web-handshake-v1").derive(shared)
        key = AESGCM(wrap).decrypt(base64.b64decode(w["nonce"]), base64.b64decode(w["ciphertext"]), None)
        g = Web(ws, key)
        self.guests.append(g)
        await g.send({"type": "join", "nick": nick})
        await self.until(lambda: any(e["type"] == "userlist" for e in g.got))
        return g

    async def until(self, cond, timeout=5.0):
        end = time.monotonic() + timeout
        while not cond():
            if time.monotonic() > end:
                self.fail("timed out waiting")
            await asyncio.sleep(0.01)

    @staticmethod
    def kinds(guest):
        return [e["type"] for e in guest.got]


class GuestTests(NetCase):
    async def test_a_renamed_guest_is_told_its_nick(self):
        self.assertEqual((await self.native("bob")).nick, "bob")
        self.assertEqual((await self.native("bob")).nick, "bob_2")

    async def test_rosters_name_everyone_whichever_way_they_joined(self):
        a = await self.native("alice")
        w = await self.browser("wendy")
        b = await self.native("bob")
        lists = [next(e["users"] for e in g.got if e["type"] == "userlist") for g in (a, w, b)]
        self.assertEqual(lists[0], ["host"])
        self.assertEqual(lists[1], ["host", "alice", "[web]wendy"])
        self.assertEqual(lists[2], ["host", "alice", "[web]wendy"])

    async def test_native_panic_does_not_reach_browsers(self):
        a, w = await self.native("alice"), await self.browser("wendy")
        await a.send({"type": "panic"})
        await self.until(lambda: "leave" in self.kinds(w))
        self.assertNotIn("panic", self.kinds(w), "a guest's panic wiped the browsers")
        self.assertIn({"type": "panic", "nick": "alice"}, self.events)

    async def test_host_panic_reaches_everyone_before_the_host_is_gone(self):
        a, w = await self.native("alice"), await self.browser("wendy")
        await self.chat.send_panic()
        await asyncio.gather(self.web.stop(), self.chat.stop())
        await self.until(lambda: a.closed.is_set() and w.closed.is_set())
        for g in (a, w):
            self.assertIn({"type": "panic", "nick": "host"}, g.got)

    async def test_kick_works_on_native_and_browser_guests(self):
        a, w = await self.native("alice"), await self.browser("wendy")
        for g, nick in ((w, "[web]wendy"), (a, "alice")):
            await self.chat.kick_client(nick)
            await self.until(g.closed.is_set)
            self.assertIn("kicked", self.kinds(g))
            await self.until(lambda n=nick: {"type": "leave", "nick": n} in self.events)
        self.assertEqual(self.chat.roster(), ["host"])

    async def test_an_exploding_message_costs_nobody_their_connection(self):
        a, b = await self.native("alice"), await self.native("bob")
        # ~600 KB as UTF-8, several times that as JSON escapes.
        raw = json.dumps({"type": "chat", "msg_id": "m", "content": "😀" * 150_000,
                          "reply_to_nick": "x", "reply_to_content": "😀" * 10_000,
                          "junk": "y" * 1000}, ensure_ascii=False).encode()
        await self.send_plain(a, raw)
        await a.send({"type": "chat", "msg_id": "m2", "content": "still here"})
        await self.until(lambda: any(e.get("msg_id") == "m2" for e in b.got))
        big = next(e for e in b.got if e.get("msg_id") == "m")
        self.assertEqual(len(big["content"]), proto.MAX_CHAT_CHARS)
        self.assertNotIn("junk", big)
        self.assertFalse(b.closed.is_set())

    async def send_plain(self, g, raw: bytes):
        from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
        nonce = os.urandom(12)
        ct = ChaCha20Poly1305(bytes(g.crypto._session_key)).encrypt(nonce, raw, None)
        await proto.send_msg(g.w, {"type": "encrypted", "nonce": base64.b64encode(nonce).decode(),
                                   "ciphertext": base64.b64encode(ct).decode()})

    async def test_an_oversized_frame_is_skipped_not_fatal(self):
        a = await self.native("alice")
        self.chat._broadcast({"type": "chat", "nick": "host", "content": "x" * 2_000_000})
        await self.chat.send_chat("after")
        await self.until(lambda: any(e.get("content") == "after" for e in a.got))

    async def test_host_files_and_typing_reach_browsers(self):
        a, w = await self.native("alice"), await self.browser("wendy")
        data = os.urandom(proto.CHUNK_SIZE * 3 + 5)
        await self.chat.send_typing(True)
        await self.chat.send_file("f", "x.bin", "application/octet-stream", data)
        for g in (a, w):
            await self.until(lambda g=g: "file_end" in self.kinds(g))
            self.assertIn("typing", self.kinds(g))
            chunks = [e for e in g.got if e["type"] == "file_chunk"]
            self.assertEqual(b"".join(base64.b64decode(c["data"]) for c in chunks), data)

    async def test_browser_messages_reach_all_but_their_author_once(self):
        a, w, v = await self.native("alice"), await self.browser("wendy"), await self.browser("vic")
        await w.send({"type": "chat", "content": "hi", "msg_id": "m1"})
        await self.until(lambda: "chat" in self.kinds(a) and "chat" in self.kinds(v))
        await asyncio.sleep(0.1)
        self.assertEqual([self.kinds(g).count("chat") for g in (a, v, w)], [1, 1, 0])
        self.assertEqual(sum(e["type"] == "chat" for e in self.events), 1)

    async def test_native_file_frames_are_checked(self):
        a, b = await self.native("alice"), await self.native("bob")
        start = {"type": "file_start", "filename": "../../x", "mime": "a/b", "total_size": 5, "total_chunks": 1}
        await a.send({"type": "file_chunk", "file_id": "none", "chunk_index": 0, "data": "AA=="})
        await a.send({**start, "file_id": "huge", "total_chunks": 10**9})
        for i in range(proto.MAX_UPLOADS_PER_SENDER + 5):
            await a.send({**start, "file_id": f"f{i}"})
        await a.send({"type": "file_chunk", "file_id": "f0", "chunk_index": 7, "data": "AA=="})
        await a.send({"type": "file_chunk", "file_id": "f0", "chunk_index": 0, "data": "AA=="})
        await a.send({"type": "file_chunk", "file_id": "f0", "chunk_index": 0, "data": "BB=="})
        await a.send({"type": "chat", "content": "end", "msg_id": "z"})
        await a.send({"type": "file_end", "file_id": "f0"})
        await self.until(lambda: "file_end" in self.kinds(b))
        starts = [e for e in b.got if e["type"] == "file_start"]
        self.assertEqual(len(starts), proto.MAX_UPLOADS_PER_SENDER)
        self.assertEqual(starts[0]["filename"], "x")
        self.assertEqual([e["data"] for e in b.got if e["type"] == "file_chunk"], ["AA=="])

    async def test_stop_is_quick_and_wipes_the_keys(self):
        for i in range(3):
            await self.native(f"n{i}")
        await self.browser("wendy")
        await asyncio.open_connection("127.0.0.1", self.port)      # never says hello
        cryptos = [c for _, _, c in self.chat._clients.values()]
        t0 = time.monotonic()
        await asyncio.gather(self.web.stop(), self.chat.stop())
        self.assertLess(time.monotonic() - t0, 2.5)
        self.assertTrue(all(c._session_key is None for c in cryptos))

    async def test_only_the_onion_page_may_use_the_browser_door(self):
        for headers in ({"Host": f"127.0.0.1:{self.web_port}", "Origin": "http://evil.example"},
                        {"Host": f"localhost:{self.web_port}", "Origin": f"http://localhost:{self.web_port}"},
                        {"Host": ONION, "Origin": "http://evil.example"},
                        {"Host": ONION, "Origin": "null"}):
            with self.assertRaises(aiohttp.WSServerHandshakeError, msg=str(headers)) as cm:
                await self.ws(headers)
            self.assertEqual(cm.exception.status, 403)
        base = f"http://127.0.0.1:{self.web_port}/"
        async with self.http.get(base) as r:
            self.assertEqual(r.status, 403)
        async with self.http.get(base, headers={"Host": ONION}) as r:
            self.assertEqual(r.status, 200)


class PasswordTests(NetCase):
    password = PASSWORD

    async def test_a_wrong_password_disconnects_nobody(self):
        self.chat._pw_throttle._sleep = lambda s: asyncio.sleep(0)
        a = await self.native("alice", PASSWORD)
        *_, answer = await self.raw_hello("alice", "wrong")
        self.assertEqual(answer["type"], "auth_failed")
        await asyncio.sleep(0.1)
        self.assertFalse(a.closed.is_set(), "a stranger threw alice out")
        self.assertIn("alice", self.chat._clients)


class OutboxTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_recipient_that_stops_reading_is_bounded(self):
        gate, sent, dead = asyncio.Event(), [], []

        async def send(p):
            await gate.wait()
            sent.append(p)

        async def on_dead():
            dead.append(1)
        chunk = "A" * proto.MAX_CHUNK_B64
        with mock.patch.object(outbox, "MAX_FILE_BACKLOG", 5 * len(chunk)):
            box = outbox.Outbox(send, on_dead)
            box.put(proto.make_file_start("n", "f", "x", "m", 1, 50))
            for i in range(50):
                box.put(proto.make_file_chunk("n", "f", i, chunk))
            box.put(proto.make_file_end("n", "f"))
            self.assertLess(box.file_backlog, 6 * len(chunk))
            for _ in range(5000):
                box.put(proto.make_typing("n", True))
            box.put({"type": "chat", "content": "hi"})
            self.assertLess(box.control_backlog, 200_000)
            gate.set()
            await box.finish(2)
        kinds = [p["type"] for p in sent]
        self.assertIn("chat", kinds, "a chat was held up by file data")
        self.assertEqual(dead, [])
        self.assertEqual(box.control_backlog, 0)

    async def test_control_overflow_disconnects(self):
        dead = asyncio.Event()

        async def send(p):
            await asyncio.sleep(60)

        async def on_dead():
            dead.set()
        box = outbox.Outbox(send, on_dead)
        for _ in range(400):
            box.put({"type": "chat", "content": "x" * 32000})
        await asyncio.wait_for(dead.wait(), 2)
        self.assertLess(box.control_backlog, outbox.MAX_CONTROL_BACKLOG + 40_000)


class ClientTests(NetCase):
    async def test_the_client_takes_the_nick_it_was_given(self):
        await self.native("bob")
        got: list[dict] = []
        c = ChatClient("bob", ONION, 1, got.append)
        r, w = await asyncio.open_connection("127.0.0.1", self.port)
        await c._handshake(r, w)
        self.assertEqual(got[0], {"type": "connected", "nick": "bob_2"})
        await c.disconnect()


# ── Tor ────────────────────────────────────────────────────────────────────

class TorLaunchTests(unittest.TestCase):
    """With a stand-in for tor, from a worker thread as in the app."""

    def setUp(self):
        self.bin = tempfile.mkdtemp(prefix="bin-")
        self.old = os.environ["PATH"]
        os.environ["PATH"] = f"{self.bin}:{self.old}"
        self.addCleanup(lambda: os.environ.__setitem__("PATH", self.old))

    def fake_tor(self, script: str):
        p = Path(self.bin, "tor")
        p.write_text("#!/bin/bash\n" + script)
        p.chmod(p.stat().st_mode | stat.S_IXUSR)

    def start(self, tor, **kw):
        result: list = []

        def run():
            try:
                tor.start(**kw)
                result.append(None)
            except Exception as exc:
                result.append(exc)
        th = threading.Thread(target=run)
        t0 = time.monotonic()
        th.start()
        th.join(20)
        self.assertFalse(th.is_alive(), "start() hangs")
        return result[0], time.monotonic() - t0

    def test_bridges_work_from_a_worker_thread(self):
        from haze.tor import controller
        self.fake_tor(f'cat > {self.bin}/torrc\necho "[notice] Bootstrapped 100% (done): Done"\nexec sleep 30\n')
        tor, lines = controller.TorController(), []
        with mock.patch.object(controller.stem.control.Controller, "from_port", return_value=mock.Mock()):
            err, _ = self.start(tor, progress_callback=lines.append,
                                bridge_options={"UseBridges": "1", "Bridge": ["obfs4 1", "obfs4 2"]})
        self.assertIsNone(err)
        torrc = Path(self.bin, "torrc").read_text()
        self.assertIn("Bridge obfs4 1\nBridge obfs4 2\n", torrc)
        self.assertIn("Bootstrapped 100%", lines[0])
        first = tor._tor_process
        with mock.patch.object(controller.stem.control.Controller, "from_port", return_value=mock.Mock()):
            err, _ = self.start(tor)             # a retry, e.g. after the onion service failed
        self.assertIsNone(err)
        self.assertIsNotNone(first.poll(), "the previous tor was left running")
        tor.cleanup()

    def test_a_stuck_tor_is_given_up(self):
        from haze.tor import controller
        self.fake_tor('cat >/dev/null\necho "[warn] cannot reach anything"\nexec sleep 60\n')
        tor = controller.TorController()
        with mock.patch.object(controller, "_BRIDGE_TIMEOUT", 0.7):
            err, took = self.start(tor, bridge_options={"UseBridges": "1"})
        self.assertIn("cannot reach anything", str(err))
        self.assertLess(took, 5)
        self.assertIsNone(tor._tor_process)
        self.assertIsNone(tor._data_dir)

    def test_a_tor_that_exits_says_why(self):
        from haze.tor import controller
        self.fake_tor('cat >/dev/null\necho "[err] Reading config failed"\nexit 1\n')
        err, _ = self.start(controller.TorController())
        self.assertIn("Reading config failed", str(err))


if __name__ == "__main__":
    unittest.main(verbosity=2)
