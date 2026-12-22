"""
Wire framing: 4-byte big-endian length prefix + JSON payload.
Max message size: 1 MB.
File chunks are 256 KB raw → ~341 KB base64 → ~470 KB after session-encryption,
which fits comfortably within the 1 MB envelope limit.
"""

import json
import struct
import asyncio
import uuid as _uuid
from typing import Any

_MAX_SIZE = 1 * 1024 * 1024  # 1 MB
_PREFIX = 4

CHUNK_SIZE = 256 * 1024  # 256 KB raw per file chunk

# Transfer ceilings, enforced by every receiver rather than trusted from the
# sender's header. Kept in sync with the mobile client (ChatViewModel.kt) and
# the browser client (assets/web/index.html) so a transfer refused on one
# platform is refused on all of them.
MAX_FILE_BYTES = 100 * 1024 * 1024
MAX_FILE_CHUNKS = 512
# base64 of one CHUNK_SIZE block, plus slack for padding/whitespace.
MAX_CHUNK_B64 = (CHUNK_SIZE * 4) // 3 + 1024
# Uploads one participant may have open at a time. Each costs every receiver a
# reassembly buffer.
MAX_UPLOADS_PER_SENDER = 8

# Text limits, applied by the host to what a guest sends. Re-encoding can make
# a message several times larger (one emoji is 12 bytes as JSON escapes), so
# without them a frame that fitted on the way in did not fit on the way out.
MAX_CHAT_CHARS = 32767          # what the desktop input field holds
MAX_REPLY_CHARS = 500
MAX_ID_CHARS = 64
MAX_NICK_CHARS = 40             # "[web]" + 20 + "_<n>"
MAX_DISAPPEAR_SECS = 7 * 24 * 3600


class FrameTooLarge(ValueError):
    """This frame cannot be sent; the connection itself is fine."""


async def send_msg(writer: asyncio.StreamWriter, data: dict) -> None:
    payload = json.dumps(data).encode()
    if len(payload) > _MAX_SIZE:
        raise FrameTooLarge("Message exceeds max size")
    writer.write(struct.pack(">I", len(payload)) + payload)
    await writer.drain()


async def recv_msg(reader: asyncio.StreamReader) -> dict:
    header = await reader.readexactly(_PREFIX)
    length = struct.unpack(">I", header)[0]
    if length > _MAX_SIZE:
        raise ValueError("Incoming message exceeds max size")
    payload = await reader.readexactly(length)
    return json.loads(payload.decode())


# ------------------------------------------------------------------
# Inner message constructors (plaintext payloads, will be encrypted)
# ------------------------------------------------------------------

def make_chat(nick: str, content: str, msg_id: str | None = None,
              reply_to_nick: str | None = None, reply_to_content: str | None = None,
              disappear_secs: int = 0) -> dict:
    d = {"type": "chat", "nick": nick, "content": content,
         "msg_id": msg_id or str(_uuid.uuid4())}
    if reply_to_nick:
        d["reply_to_nick"] = reply_to_nick
        d["reply_to_content"] = (reply_to_content or "")[:MAX_REPLY_CHARS]
    if disappear_secs > 0:
        d["disappear_secs"] = disappear_secs
    return d

def make_join(nick: str) -> dict:
    return {"type": "join", "nick": nick}

def make_leave(nick: str) -> dict:
    return {"type": "leave", "nick": nick}

def make_panic(nick: str) -> dict:
    return {"type": "panic", "nick": nick}

def make_userlist(users: list[str]) -> dict:
    return {"type": "userlist", "users": users}

def make_kicked() -> dict:
    return {"type": "kicked"}

def make_file_start(nick: str, file_id: str, filename: str, mime: str,
                    total_size: int, total_chunks: int) -> dict:
    return {
        "type": "file_start",
        "nick": nick,
        "file_id": file_id,
        "filename": filename,
        "mime": mime,
        "total_size": total_size,
        "total_chunks": total_chunks,
    }

def make_file_chunk(nick: str, file_id: str, chunk_index: int, data_b64: str) -> dict:
    return {
        "type": "file_chunk",
        "nick": nick,
        "file_id": file_id,
        "chunk_index": chunk_index,
        "data": data_b64,
    }

def make_file_end(nick: str, file_id: str) -> dict:
    return {"type": "file_end", "nick": nick, "file_id": file_id}

def make_typing(nick: str, is_typing: bool) -> dict:
    return {"type": "typing", "nick": nick, "state": is_typing}

def make_delete(nick: str, msg_id: str) -> dict:
    return {"type": "delete", "nick": nick, "msg_id": msg_id}

def make_edit(nick: str, msg_id: str, content: str) -> dict:
    return {"type": "edit", "nick": nick, "msg_id": msg_id, "content": content}

def make_ping(ts: float) -> dict:
    return {"type": "ping", "ts": ts}

def make_pong(ts: float) -> dict:
    return {"type": "pong", "ts": ts}


# ------------------------------------------------------------------
# What the host accepts from a guest
# ------------------------------------------------------------------

def _text(value: Any, limit: int) -> str:
    return value[:limit] if isinstance(value, str) else ""


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def clean_guest_event(nick: str, data: dict, max_chars: int = MAX_CHAT_CHARS) -> dict | None:
    """Rebuild a chat/typing/delete/edit event from the fields it may have.

    Only known fields survive, each bounded, stamped with the sender's own
    nick. None if there is nothing valid to relay.
    """
    kind = data.get("type")
    msg_id = _text(data.get("msg_id"), MAX_ID_CHARS)
    if kind == "typing":
        return make_typing(nick, bool(data.get("state")))
    if kind == "delete":
        return make_delete(nick, msg_id) if msg_id else None
    content = _text(data.get("content"), max_chars)
    if not content:
        return None
    if kind == "edit":
        return make_edit(nick, msg_id, content) if msg_id else None
    if kind == "chat":
        secs = _int(data.get("disappear_secs", 0)) or 0
        return make_chat(
            nick, content, msg_id or None,
            reply_to_nick=_text(data.get("reply_to_nick"), MAX_NICK_CHARS) or None,
            reply_to_content=_text(data.get("reply_to_content"), MAX_REPLY_CHARS) or None,
            disappear_secs=max(0, min(secs, MAX_DISAPPEAR_SECS)),
        )
    return None


class UploadGate:
    """Checks one sender's file frames before the host relays them.

    Every limit counts what actually arrives rather than trusting the sender's
    header: a declared one-chunk file must not be followed by unlimited chunks.
    Used for native and browser guests alike.
    """

    def __init__(self, nick: str) -> None:
        self._nick = nick
        self._open: dict[str, dict] = {}

    def accept(self, data: dict) -> dict | None:
        """The frame to relay, or None to drop it."""
        kind = data.get("type")
        file_id = _text(data.get("file_id"), MAX_ID_CHARS)
        if not file_id:
            return None

        if kind == "file_start":
            if file_id in self._open or len(self._open) >= MAX_UPLOADS_PER_SENDER:
                return None
            total_size, total_chunks = _int(data.get("total_size")), _int(data.get("total_chunks"))
            if total_size is None or not 0 < total_size <= MAX_FILE_BYTES:
                return None
            if total_chunks is None or not 0 < total_chunks <= MAX_FILE_CHUNKS:
                return None
            # Shown, and offered as a download name, by every client: strip
            # anything that could escape a directory when saved.
            name = _text(data.get("filename"), 1024).replace("\\", "/").rsplit("/", 1)[-1]
            name = name.strip()[-120:] or "file"
            mime = _text(data.get("mime"), 100) or "application/octet-stream"
            self._open[file_id] = {"bytes": 0, "chunks": total_chunks, "seen": set()}
            return make_file_start(self._nick, file_id, name, mime, total_size, total_chunks)

        upload = self._open.get(file_id)
        if upload is None:
            return None

        if kind == "file_chunk":
            index, chunk = _int(data.get("chunk_index")), data.get("data")
            if index is None or not 0 <= index < upload["chunks"] or index in upload["seen"]:
                return None
            if not isinstance(chunk, str) or len(chunk) > MAX_CHUNK_B64:
                return None
            upload["bytes"] += (len(chunk) * 3) // 4
            if upload["bytes"] > MAX_FILE_BYTES + 1024:
                del self._open[file_id]
                # Tell the receivers it is over, so they drop their buffers.
                return make_file_end(self._nick, file_id)
            upload["seen"].add(index)
            return make_file_chunk(self._nick, file_id, index, chunk)

        if kind == "file_end":
            del self._open[file_id]
            return make_file_end(self._nick, file_id)
        return None
