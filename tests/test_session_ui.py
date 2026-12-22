"""The main window around joining, leaving, panicking and the vault.

    python -m unittest discover -s tests   (Qt offscreen, no Tor, no real $HOME)
"""
from __future__ import annotations

import asyncio
import os
import socket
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

from haze.crypto import session_auth  # noqa: E402
from haze.network import ports  # noqa: E402
from haze.storage import vault  # noqa: E402

ONION = "a" * 56 + ".onion"


class FakeTor:
    def __init__(self):
        self.local_sock, self.http_sock = ports.reserve(), ports.reserve()
        self.local_port = self.local_sock.getsockname()[1]
        self.http_port = self.http_sock.getsockname()[1]
        self.socks_port = 1                 # nothing answers there
        self.service_id = "first"
        self.removed: list[str] = []

    def remove_service(self, sid):
        self.removed.append(sid)

    def renew_circuit(self):
        pass

    def cleanup(self):
        pass


class WindowCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication
        from haze.ui import main_window as mw
        cls.app = QApplication.instance() or QApplication([])
        cls.mw = mw

    def setUp(self):
        self.box = mock.patch.object(self.mw, "QMessageBox").start()
        self.box.question.return_value = self.box.StandardButton.Yes
        self.box.warning.return_value = self.box.StandardButton.Yes
        self.ask = mock.patch.object(self.mw.QInputDialog, "getText").start()
        self.addCleanup(mock.patch.stopall)
        for s in vault.list_sessions():
            vault.delete_session(s["path"])
        self.windows = []

    def tearDown(self):
        for w in self.windows:
            w._stop_all_sessions()
            w._tray.hide()
            w.hide()
            w.deleteLater()

    def window(self, mode="host", **settings):
        tor = FakeTor()
        w = self.mw.MainWindow(mode, "me", tor, onion_url=ONION)
        w._settings.update({"vault_lock_hash": "", "vault_decoy_hash": "",
                            "disappearing_messages": 0, **settings})
        w.show()
        self.windows.append(w)
        return w, w._sessions[0], tor

    def join(self, w, nick="me"):
        """A joined session whose network calls are recorded, not made."""
        s = w._active
        s.bridge.event_received.disconnect()
        s.bridge.stop()
        s.bridge = mock.Mock(stopped=False)
        s.bridge.begin_stop.return_value = []
        w._handle_session_event(s, {"type": "connected", "nick": nick})
        w._handle_session_event(s, {"type": "userlist", "users": ["boss", "me", nick]})
        return s

    def spin(self, cond, timeout=5):
        end = time.monotonic() + timeout
        while not cond():
            self.assertLess(time.monotonic(), end, "timed out")
            self.app.processEvents()
            time.sleep(0.01)

    def texts(self, w):
        from PyQt6.QtWidgets import QLabel
        return [lb.text() for lb in w.findChildren(QLabel)]

    def roster(self, s):
        from PyQt6.QtCore import Qt
        return [s.user_list.item(i).data(Qt.ItemDataRole.UserRole) for i in range(s.user_list.count())]


class SessionTests(WindowCase):
    def test_the_assigned_nick_is_used(self):
        w, _, _ = self.window("join")
        s = self.join(w, "me_2")
        self.assertEqual((s.nick, s.wanted_nick), ("me_2", "me"))
        self.assertEqual(self.roster(s), ["me_2", "boss", "me"])
        w._handle_session_event(s, {"type": "chat", "nick": "me", "msg_id": "1", "content": "I am not you"})
        w._handle_session_event(s, {"type": "file_start", "nick": "me", "file_id": "f", "filename": "x",
                                    "mime": "", "total_size": 1, "total_chunks": 1})
        self.assertIn("f", s.file_buffers, "the other user's file was taken for our own")
        self.assertEqual(s.msg_owners["1"], "me")
        self.assertIn("me_2", s.tab_btn.text())

    def test_unreachable_host_can_be_retried(self):
        w, _, _ = self.window("join")
        s = w._active
        s.bridge.event_received.disconnect()
        w._handle_session_event(s, {"type": "disconnected"})
        texts = " ".join(self.texts(s.content_widget))
        self.assertIn(self.mw.t("host_unreachable"), texts)
        self.assertNotIn(self.mw.t("auth_failed_msg"), texts)
        self.assertIsNotNone(s._reconnect_banner)
        s.msg_input.setEnabled(False)
        w._handle_session_event(s, {"type": "connected", "nick": "me"})
        self.assertTrue(s.msg_input.isEnabled())
        self.assertIsNone(s._reconnect_banner)

    def test_nothing_looks_sent_while_disconnected(self):
        w, _, _ = self.window("join")
        s = self.join(w)
        w._handle_session_event(s, {"type": "disconnected"})
        s.msg_input.setText("important")
        w._send_message(s)
        self.assertEqual(s.msg_input.text(), "important")
        self.assertEqual([m for m in s.messages if m["type"] == "chat"], [])
        s.bridge.send_chat.assert_not_called()

    def send(self, w, s, text):
        s.msg_input.setText(text)
        w._send_message(s)
        return s.messages[-1]["msg_id"]

    def test_own_deleted_edited_and_expired_messages(self):
        w, _, _ = self.window("join")
        s = self.join(w)
        gone, edited = self.send(w, s, "secret one"), self.send(w, s, "secret two")
        w._request_delete(s, gone)
        self.ask.return_value = ("harmless", True)
        w._request_edit(s, edited, "secret two")
        w._settings["disappearing_messages"] = 30
        expiring = self.send(w, s, "secret three")
        s.msg_widgets[expiring]._disappear_timer.timeout.emit()
        self.assertNotIn("secret", repr(s.messages))
        self.assertIn("harmless", repr(s.messages))

    def test_disconnect_button(self):
        w, s, tor = self.window("host")
        w._tab_bar._leave_btn.click()
        self.assertTrue(s.bridge.stopped)
        self.assertFalse(s.connected)
        self.assertEqual(tor.removed, ["first"], "the onion stayed published")
        self.assertFalse(s.msg_input.isEnabled())

    def test_closing_the_first_host_tab_unpublishes_it(self):
        w, s, tor = self.window("host")
        w._add_session(self.mw.ChatSession("join", "me", ONION))
        w._switch_session(s)
        w._tab_bar._leave_btn.click()
        self.assertEqual(tor.removed, ["first"])
        self.assertNotIn(s, w._sessions)

    def test_a_taken_port_is_reported(self):
        busy = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(busy.close)
        w, _, _ = self.window("host")
        s = self.mw.ChatSession("host", "me", ONION, local_port=busy.getsockname()[1], service_id="second")
        w._add_session(s)
        self.assertFalse(s.connected)
        self.assertIn("second", w.tor.removed)
        self.assertTrue(any(self.mw.t("server_start_failed").split("{}")[0] in x
                            for x in self.texts(s.content_widget)))

    def test_panic_reaches_every_session(self):
        w, _, _ = self.window("join")
        first = self.join(w)
        w._add_session(self.mw.ChatSession("join", "me", ONION))
        second = self.join(w)
        with mock.patch.object(w, "_execute_panic_wipe") as wipe:
            for s in (first, second):
                s.bridge.send_panic.return_value = None
            w._trigger_panic()
        first.bridge.send_panic.assert_called_once()
        second.bridge.send_panic.assert_called_once()
        wipe.assert_called_once()

    def test_a_host_and_a_guest_for_real(self):
        """Two windows' worth of plumbing, only Tor left out."""
        w, host, tor = self.window("host")
        from haze.network.client import ChatClient
        got: list[dict] = []
        loop = asyncio.new_event_loop()
        threading.Thread(target=loop.run_forever, daemon=True).start()
        c = ChatClient("me", ONION, 1, got.append)

        async def go():
            await c._handshake(*await asyncio.open_connection("127.0.0.1", tor.local_port))
        asyncio.run_coroutine_threadsafe(go(), loop).result(5)
        self.spin(lambda: "me_2" in self.roster(host))
        host.msg_input.setText("hello")
        w._send_message(host)
        self.spin(lambda: any(e.get("content") == "hello" for e in got))
        t0 = time.monotonic()
        w._stop_all_sessions()
        self.assertLess(time.monotonic() - t0, 2, "stopping still hangs on open connections")
        loop.call_soon_threadsafe(loop.stop)


class TransferTests(WindowCase):
    def start(self, w, s, nick, fid):
        w._handle_session_event(s, {"type": "file_start", "nick": nick, "file_id": fid, "filename": "x",
                                    "mime": "", "total_size": 9, "total_chunks": 2})

    def test_unfinished_transfers_do_not_block_others(self):
        w, _, _ = self.window("join")
        s = self.join(w)
        for i in range(50):
            self.start(w, s, "eve", f"e{i}")
        self.assertEqual(len(s.file_buffers), self.mw.MAX_TRANSFERS_PER_SENDER)
        self.start(w, s, "alice", "a")
        self.assertIn("a", s.file_buffers)
        w._handle_session_event(s, {"type": "leave", "nick": "eve"})
        self.assertEqual(list(s.file_buffers), ["a"])
        widget = s.file_buffers["a"]["widget"]
        s.file_buffers["a"]["last"] -= self.mw.TRANSFER_IDLE_SECS + 1
        self.start(w, s, "bob", "b")
        self.assertEqual(list(s.file_buffers), ["b"])
        self.assertEqual(widget._dl_btn.text(), self.mw.t("file_failed"))

    def test_svg_is_never_drawn(self):
        svg = '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"><g id="a0"><path d="M0 0h9v9z"/></g>'
        for i in range(1, 12):
            svg += f'<g id="a{i}">' + f'<use xlink:href="#a{i-1}"/>' * 8 + "</g>"
        data = (svg + '<use xlink:href="#a11"/></svg>').encode()
        for mime in ("image/svg+xml", "image/png", "image/gif"):
            f = self.mw.FileMessage("eve", "x", len(data), mime)
            t0 = time.monotonic()
            f.set_ready(data)
            self.assertLess(time.monotonic() - t0, 0.5, mime)
            self.assertTrue(f._preview_lbl.isHidden())
            self.assertTrue(f._dl_btn.isEnabled())

    def test_raster_pictures_still_show(self):
        from PyQt6.QtCore import QBuffer
        from PyQt6.QtGui import QImage
        for fmt in ("PNG", "JPG", "BMP", "WEBP"):
            img = QImage(600, 300, QImage.Format.Format_RGB32)
            img.fill(0xFF8800)
            buf = QBuffer()
            buf.open(QBuffer.OpenModeFlag.WriteOnly)
            if not img.save(buf, fmt):
                continue
            f = self.mw.FileMessage("alice", "x", 1, "image/x")
            f.set_ready(bytes(buf.data()))
            self.assertFalse(f._preview_lbl.isHidden(), fmt)
            self.assertEqual(f._preview_lbl.pixmap().width(), 240)
        gif = bytes.fromhex("47494638396101000100800000ff000000000021f90400000000002c00000000010001000002024401003b")
        f = self.mw.FileMessage("alice", "x", 1, "image/gif")
        f.set_ready(gif)
        self.assertFalse(f._preview_lbl.isHidden(), "GIF")


class VaultTests(WindowCase):
    MSGS = [{"type": "chat", "nick": "me", "content": "kept", "time": "10:00"},
            {"type": "chat", "nick": "me", "content": "", "deleted": True}]

    def popup(self, w):
        return self.mw._VaultPopup(w, [dict(m) for m in self.MSGS], ["me"])

    def test_no_lock_means_a_password_is_asked_for(self):
        w, _, _ = self.window()
        p = self.popup(w)
        p._show_save_page()
        self.assertFalse(p._save_pw_box.isHidden())
        p._save_name.setText("s")
        p._do_save()
        self.assertEqual(vault.list_sessions(), [])
        p._save_pw.setText("one")
        p._save_pw2.setText("two")
        p._do_save()
        self.assertEqual(vault.list_sessions(), [])
        p._save_pw2.setText("one")
        p._do_save()
        [entry] = vault.list_sessions()
        self.assertEqual(len(vault.load_session("one", entry["path"])["messages"]), 1)
        with self.assertRaises(Exception):
            vault.load_session("", entry["path"])
        p._start_view(entry)
        self.assertEqual(p._stack.currentIndex(), 3)
        self.assertEqual(p._pass_err.text(), "")
        with self.assertRaises(ValueError):
            vault.save_session("", "s", [], [])

    def unprotected(self):
        with mock.patch.object(vault, "_write_private") as wr:
            vault._private_dir()
            wr.side_effect = lambda p, d: Path(p).write_bytes(d)
            path = vault._VAULT_DIR / "20260101_000000_old.hzv"
            path.write_bytes(vault._seal("", {"session_name": "old", "messages": [], "participants": []}))
        return {"filename": path.name, "path": str(path)}

    def test_old_sessions_without_a_password_get_one(self):
        w, _, _ = self.window()
        old = self.unprotected()
        self.ask.side_effect = [("new", True), ("new", True)]
        p = self.popup(w)
        p._start_view(old)
        self.assertEqual(p._stack.currentIndex(), 4)
        self.assertEqual(vault.load_session("new", old["path"])["session_name"], "old")
        with self.assertRaises(Exception):
            vault.load_session("", old["path"])

    def test_unlocking_protects_them_too(self):
        w, _, _ = self.window(vault_lock_hash=vault.make_lock_hash("lock"))
        old = self.unprotected()
        p = self.popup(w)
        self.assertNotIn("old", self.texts(p), "names are listed before the vault is unlocked")
        p._lock_input.setText("lock")
        p._do_unlock()
        self.assertIn("old", self.texts(p))
        vault.load_session("lock", old["path"])

    def test_duress_password_looks_like_an_empty_vault(self):
        w, _, _ = self.window(vault_lock_hash=vault.make_lock_hash("lock"),
                              vault_decoy_hash=vault.make_decoy_hash("duress"))
        vault.save_session("lock", "affair", [{"type": "chat"}], [])
        p = self.popup(w)
        p._lock_input.setText("duress")
        p._do_unlock()
        texts = " ".join(self.texts(p))
        self.assertNotIn("affair", texts)
        self.assertIn(self.mw.t("vault_empty"), texts)
        self.assertNotIn("ecoy", texts)
        self.assertEqual(vault.list_sessions(), [])

    def test_the_same_password_twice_never_deletes(self):
        w, _, _ = self.window(vault_lock_hash=vault.make_lock_hash("same"),
                              vault_decoy_hash=vault.make_decoy_hash("same"))
        vault.save_session("same", "s", [], [])
        p = self.popup(w)
        p._lock_input.setText("same")
        p._do_unlock()
        self.assertEqual(len(vault.list_sessions()), 1)

    def test_setting_lock_and_duress(self):
        w, _, _ = self.window()
        p = self.mw._SettingsPopup(w)
        self.ask.return_value = ("d", True)
        p._set_vault_decoy()
        self.assertEqual(w._settings["vault_decoy_hash"], "", "a duress password without a lock")
        self.ask.return_value = ("L", True)
        p._set_vault_lock()
        p._set_vault_decoy()                     # the same one
        self.assertEqual(w._settings["vault_decoy_hash"], "")
        self.ask.return_value = ("d", True)
        p._set_vault_decoy()
        p._set_vault_lock()                      # the same one, the other way round
        self.assertTrue(vault.check_lock("L", w._settings["vault_lock_hash"]))
        self.assertTrue(vault.check_decoy("d", w._settings["vault_decoy_hash"]))


class AddressTests(unittest.TestCase):
    def test_what_may_be_dialled(self):
        for typed in (ONION, "a" * 56, f"http://{ONION}/", f" {ONION.upper()}:80 "):
            self.assertEqual(session_auth.valid_onion(typed), ONION, typed)
        for typed in ("", "example.com", "abc.onion", "a" * 55 + "1.onion"):
            self.assertEqual(session_auth.valid_onion(typed), "", typed)


if __name__ == "__main__":
    unittest.main(verbosity=2)
