"""纯标准库 RFC 6455 WebSocket 与 CDPClient 单元测试。"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import sys
import threading
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts")))

from lib.cdp import CDPClient, CDPError, _apply_mask

_WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _ws_server_frame(opcode: int, payload: bytes, fin: bool = True) -> bytes:
    b1 = (0x80 if fin else 0x00) | (opcode & 0x0F)
    length = len(payload)
    if length < 126:
        head = bytes((b1, length))
    elif length < 65536:
        head = struct.pack("!BBH", b1, 126, length)
    else:
        head = struct.pack("!BBQ", b1, 127, length)
    return head + payload


def _read_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("closed")
        buf.extend(chunk)
    return bytes(buf)


def _recv_client_frame(sock: socket.socket):
    b1, b2 = _read_exact(sock, 2)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        length = struct.unpack("!H", _read_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _read_exact(sock, 8))[0]
    mask = _read_exact(sock, 4) if masked else b""
    payload = _read_exact(sock, length)
    if masked:
        payload = _apply_mask(payload, mask)
    return opcode, payload


class _MockCDPServer:
    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.sock.listen(4)
        self.pongs = []
        self._stop = False
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        self.sock.settimeout(0.5)
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket):
        try:
            conn.settimeout(5.0)
            req = bytearray()
            while b"\r\n\r\n" not in req:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                req.extend(chunk)
            headers = {}
            for line in req.decode("latin-1").split("\r\n")[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            accept = base64.b64encode(
                hashlib.sha1((headers["sec-websocket-key"] + _WS_MAGIC).encode("ascii")).digest()
            ).decode("ascii")
            handshake = (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
            ).encode("ascii")
            # 模拟握手与首个异步事件黏包到达
            ev = json.dumps({"method": "Page.frameNavigated", "params": {"ok": True}}).encode("utf-8")
            conn.sendall(handshake + _ws_server_frame(0x1, ev))

            while not self._stop:
                opcode, payload = _recv_client_frame(conn)
                if opcode == 0x8:
                    break
                if opcode == 0xA:
                    self.pongs.append(payload)
                    continue
                msg = json.loads(payload.decode("utf-8"))
                mid = msg["id"]
                method = msg["method"]
                if method == "Test.large":
                    big = "A" * 200000
                    body = json.dumps({"id": mid, "result": {"data": big}}).encode("utf-8")
                    # 拆分为两片，中间穿插一条 Ping 控制帧
                    half = len(body) // 2
                    conn.sendall(_ws_server_frame(0x1, body[:half], fin=False))
                    conn.sendall(_ws_server_frame(0x9, b"ping-token", fin=True))
                    conn.sendall(_ws_server_frame(0x0, body[half:], fin=True))
                elif method == "Runtime.evaluate":
                    expr = msg["params"]["expression"]
                    if expr == "throw_err":
                        resp = {
                            "id": mid,
                            "result": {"exceptionDetails": {"text": "Uncaught ReferenceError: boom"}},
                        }
                    else:
                        resp = {"id": mid, "result": {"result": {"type": "number", "value": 42}}}
                    conn.sendall(_ws_server_frame(0x1, json.dumps(resp).encode("utf-8")))
                else:
                    resp = {"id": mid, "result": {"echo": method}}
                    conn.sendall(_ws_server_frame(0x1, json.dumps(resp).encode("utf-8")))
        except Exception:
            pass
        finally:
            conn.close()

    def close(self):
        self._stop = True
        try:
            self.sock.close()
        except OSError:
            pass


class TestCDPClient(unittest.TestCase):
    def setUp(self):
        self.server = _MockCDPServer()

    def tearDown(self):
        self.server.close()

    def test_cdp_handshake_events_fragmentation_ping_and_large_frame(self):
        events = []
        client = CDPClient(f"ws://127.0.0.1:{self.server.port}/devtools/page/1", timeout=5.0)
        client.on_event = events.append
        try:
            r1 = client.send("Echo.ping")
            self.assertEqual(r1["result"]["echo"], "Echo.ping")
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["method"], "Page.frameNavigated")

            # 大载荷 + 分片 + 中间穿插 Ping -> Pong
            r2 = client.send("Test.large")
            self.assertEqual(len(r2["result"]["data"]), 200000)

            # JS 正常返回与异常捕获
            self.assertEqual(client.js("21 * 2"), 42)
            with self.assertRaises(CDPError):
                client.js("throw_err")
        finally:
            client.close()

        self.assertIn(b"ping-token", self.server.pongs)


if __name__ == "__main__":
    unittest.main()
