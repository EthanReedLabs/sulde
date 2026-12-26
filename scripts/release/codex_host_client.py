"""Bounded local WebSocket RPC for a running Codex host, without starting a host.

The native Unix control socket speaks WebSocket, not JSONL. This client never
answers approval requests and never changes configuration merely by connecting.
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import socket
import stat
import struct
import time

from codex_hook_trust import TrustError, NativeRejected

LIMIT = 8 * 1024 * 1024


class HostClient:
    def __init__(self, socket_path, *, timeout=20, expected_pid=None):
        path = Path(socket_path)
        self.timeout, self.identifier = timeout, 0
        self.buffer = bytearray()
        if os.name == "nt":
            from windows_host_socket import connect
            self.socket = connect(path, timeout=timeout, expected_pid=expected_pid)
        else:
            metadata = path.lstat()
            if (not path.is_absolute() or path.resolve() != path
                    or not stat.S_ISSOCK(metadata.st_mode) or metadata.st_uid != os.getuid()):
                raise TrustError("native control socket ownership or type differs")
            self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.socket.settimeout(timeout)
        self.deadline = time.monotonic() + timeout
        try:
            if os.name != "nt":
                self.socket.connect(str(path))
            nonce = base64.b64encode(os.urandom(16)).decode()
            self.socket.sendall(("GET / HTTP/1.1\r\nHost: localhost\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {nonce}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
            while b"\r\n\r\n" not in self.buffer:
                self._receive()
                if len(self.buffer) > 16384:
                    raise TrustError("native control handshake exceeds bound")
            header, _, tail = self.buffer.partition(b"\r\n\r\n")
            self.buffer[:] = tail
            lines = header.decode("ascii").split("\r\n")
            fields = dict(line.split(":", 1) for line in lines[1:])
            fields = {key.lower(): value.strip() for key, value in fields.items()}
            expected = base64.b64encode(hashlib.sha1(
                (nonce + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
            if (lines[0].split()[1] != "101" or fields.get("sec-websocket-accept") != expected
                    or fields.get("upgrade", "").lower() != "websocket"):
                raise TrustError("native control WebSocket handshake rejected")
            self.call("initialize", {"clientInfo": {"name": "sulde_host_reload", "version": "1"},
                                     "capabilities": {"experimentalApi": True}})
            self.send({"method": "initialized", "params": {}})
        except BaseException:
            self.socket.close()
            raise

    def _receive(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TrustError("native control response timed out")
        self.socket.settimeout(remaining)
        chunk = self.socket.recv(65536)
        if not chunk:
            raise TrustError("native control socket closed before response")
        self.buffer.extend(chunk)
        if len(self.buffer) > LIMIT + 14:
            raise TrustError("native control frame exceeds bound")

    def _read(self, size):
        while len(self.buffer) < size:
            self._receive()
        result = bytes(self.buffer[:size])
        del self.buffer[:size]
        return result

    def _send_frame(self, data, opcode=1):
        if len(data) > LIMIT:
            raise TrustError("native control input exceeds bound")
        header = bytes([0x80 | opcode])
        size = len(data)
        header += (bytes([0x80 | size]) if size < 126 else
                   b"\xfe" + struct.pack("!H", size) if size < 65536 else
                   b"\xff" + struct.pack("!Q", size))
        mask = os.urandom(4)
        self.socket.sendall(header + mask + bytes(value ^ mask[i % 4] for i, value in enumerate(data)))

    def send(self, value):
        self._send_frame(json.dumps(value, separators=(",", ":")).encode())

    def _message(self):
        parts = bytearray()
        started = False
        for _ in range(4096):
            first, second = self._read(2)
            final, opcode = bool(first & 0x80), first & 0x0f
            if first & 0x70 or second & 0x80:
                raise TrustError("unsupported native control frame")
            size = second & 0x7f
            if size == 126:
                size = struct.unpack("!H", self._read(2))[0]
            elif size == 127:
                size = struct.unpack("!Q", self._read(8))[0]
            if size > LIMIT or len(parts) + size > LIMIT:
                raise TrustError("native control message exceeds bound")
            if opcode >= 8 and (not final or size > 125):
                raise TrustError("invalid native control frame")
            data = self._read(size)
            if opcode == 8:
                raise TrustError("native control peer closed connection")
            if opcode == 9:
                self._send_frame(data, 10)
                continue
            if opcode == 10:
                continue
            if opcode not in (0, 1) or (opcode == 0) != started:
                raise TrustError("invalid native control message continuation")
            started = True
            parts.extend(data)
            if final:
                value = json.loads(parts)
                if not isinstance(value, dict):
                    raise TrustError("native control response is not an object")
                return value
        raise TrustError("native control frame count exceeds bound")

    def call(self, method, params):
        self.identifier += 1
        identifier = self.identifier
        self.deadline = time.monotonic() + self.timeout
        self.send({"id": identifier, "method": method, "params": params})
        for _ in range(4096):
            response = self._message()
            if "id" in response and "method" in response:
                raise TrustError("unexpected native decision request; no automatic answer")
            if response.get("id") != identifier:
                continue
            if "error" in response:
                error = response["error"]
                raise NativeRejected(f"native {method} rejected: {str(error)[:600]}",
                                     error.get("code") if isinstance(error, dict) else None)
            result = response.get("result")
            if not isinstance(result, dict):
                raise TrustError("native control result is malformed")
            return result
        raise TrustError("native control response count exceeds bound")

    def close(self):
        self.socket.close()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()
