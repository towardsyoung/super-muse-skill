"""纯 Python 标准库 RFC 6455 WebSocket 与 Chrome DevTools Protocol (CDP) 客户端。

零外部依赖，专为本机回环 ws://127.0.0.1:<port>/devtools/... 通信设计：
- 完整支持客户端掩码、7/16/64-bit 载荷长度、分片重组、Ping 自动回 Pong；
- 针对大载荷（如 60MB+ 视频 Base64 提取）使用块读与大整数整块掩码，低开销高吞吐；
- 本机 HTTP 探针强制绕过环境代理，避免因系统设置 HTTP_PROXY 导致连不上 127.0.0.1。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import threading
import time
import urllib.request
from typing import Any, Callable, Dict, Optional
from urllib.parse import urlsplit

_WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_RECV_CHUNK = 262144  # 256 KiB


class CDPError(RuntimeError):
    """CDP 协议层或 JS 执行错误。"""


class CDPClosedError(CDPError):
    """WebSocket 连接已关闭。"""


def _apply_mask(data: bytes, mask_key: bytes) -> bytes:
    """用 4 字节掩码对数据进行快速 XOR（基于 CPython 大整数底层 C 实现）。"""
    length = len(data)
    if length == 0:
        return b""
    reps = (length + 3) // 4
    full_mask = (mask_key * reps)[:length]
    masked_int = int.from_bytes(data, "big") ^ int.from_bytes(full_mask, "big")
    return masked_int.to_bytes(length, "big")


def http_get_json(url: str, timeout: float = 5.0) -> Any:
    """直连本机 CDP HTTP 端点（强制忽略系统代理）。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, method="GET")
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class LocalWebSocket:
    """精简 RFC 6455 客户端（面向本地回环 ws://）。"""

    def __init__(self, ws_url: str, timeout: float = 90.0):
        parsed = urlsplit(ws_url)
        if parsed.scheme != "ws":
            raise CDPError(f"仅支持本机 ws:// 协议，收到: {ws_url}")
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        self.ws_url = ws_url
        self.timeout = timeout
        self._closed = False
        self._buf = bytearray()
        self._buf_pos = 0

        sock = socket.create_connection((host, port), timeout=min(timeout, 15.0))
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        self._sock = sock

        try:
            self._handshake(host, port, path)
        except Exception:
            self.close()
            raise

    def _handshake(self, host: str, port: int, path: str) -> None:
        key_bytes = os.urandom(16)
        ws_key = base64.b64encode(key_bytes).decode("ascii")
        expected_accept = base64.b64encode(
            hashlib.sha1((ws_key + _WS_MAGIC).encode("ascii")).digest()
        ).decode("ascii")

        host_header = f"{host}:{port}"
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"\r\n"
        ).encode("ascii")
        self._sock.sendall(request)

        raw = bytearray()
        deadline = time.monotonic() + min(self.timeout, 15.0)
        while b"\r\n\r\n" not in raw:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("WebSocket 握手超时")
            self._sock.settimeout(rem)
            chunk = self._sock.recv(4096)
            if not chunk:
                raise CDPClosedError("WebSocket 握手期间连接被关闭")
            raw.extend(chunk)
            if len(raw) > 65536:
                raise CDPError("WebSocket 握手响应头过长")

        sep = raw.index(b"\r\n\r\n")
        header_bytes = bytes(raw[:sep])
        leftover = bytes(raw[sep + 4 :])
        if leftover:
            self._buf.extend(leftover)

        lines = header_bytes.decode("latin-1").split("\r\n")
        if not lines or "101" not in lines[0]:
            raise CDPError(f"WebSocket 握手被拒绝: {lines[0] if lines else 'empty'}")

        headers: Dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        if headers.get("sec-websocket-accept") != expected_accept:
            raise CDPError("WebSocket Sec-WebSocket-Accept 校验失败")

    def _read_exact(self, n: int, deadline: float) -> bytes:
        if n == 0:
            return b""
        avail = len(self._buf) - self._buf_pos
        if avail >= n:
            start = self._buf_pos
            self._buf_pos += n
            data = bytes(self._buf[start : self._buf_pos])
            if self._buf_pos == len(self._buf):
                self._buf.clear()
                self._buf_pos = 0
            elif self._buf_pos > 1048576:
                del self._buf[: self._buf_pos]
                self._buf_pos = 0
            return data

        parts = []
        if avail > 0:
            parts.append(bytes(self._buf[self._buf_pos :]))
            self._buf.clear()
            self._buf_pos = 0
            need = n - avail
        else:
            need = n

        while need > 0:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("WebSocket 读取超时")
            self._sock.settimeout(rem)
            try:
                chunk = self._sock.recv(max(need, _RECV_CHUNK) if need < _RECV_CHUNK else _RECV_CHUNK)
            except socket.timeout:
                raise TimeoutError("WebSocket 读取超时") from None
            if not chunk:
                self._closed = True
                raise CDPClosedError("WebSocket 连接已由对端关闭")
            if len(chunk) <= need:
                parts.append(chunk)
                need -= len(chunk)
            else:
                parts.append(chunk[:need])
                self._buf.extend(chunk[need:])
                need = 0
        return b"".join(parts)

    def send_frame(self, opcode: int, payload: bytes) -> None:
        if self._closed:
            raise CDPClosedError("WebSocket 已关闭，无法发送")
        length = len(payload)
        header = bytearray()
        header.append(0x80 | (opcode & 0x0F))
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        mask_key = os.urandom(4)
        header.extend(mask_key)
        masked = _apply_mask(payload, mask_key)
        self._sock.settimeout(self.timeout)
        self._sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self.send_frame(0x1, text.encode("utf-8"))

    def recv_text(self, timeout: Optional[float] = None) -> str:
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        fragments = []
        msg_opcode = None

        while True:
            head = self._read_exact(2, deadline)
            b1, b2 = head[0], head[1]
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F

            if length == 126:
                length = struct.unpack("!H", self._read_exact(2, deadline))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8, deadline))[0]

            mask_key = self._read_exact(4, deadline) if masked else b""
            payload = self._read_exact(length, deadline)
            if masked:
                payload = _apply_mask(payload, mask_key)

            # 控制帧可能穿插在分片数据帧中间，必须立即处理
            if opcode == 0x9:  # Ping
                try:
                    self.send_frame(0xA, payload)
                except Exception:
                    pass
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode == 0x8:  # Close
                self._closed = True
                try:
                    self.send_frame(0x8, b"")
                except Exception:
                    pass
                raise CDPClosedError("WebSocket 收到 Close 帧")

            if opcode in (0x1, 0x2):
                msg_opcode = opcode
                fragments = [payload]
            elif opcode == 0x0:
                if msg_opcode is None:
                    raise CDPError("收到意外的 WebSocket 续片帧")
                fragments.append(payload)
            else:
                raise CDPError(f"不支持的 WebSocket opcode: {opcode}")

            if fin:
                raw = b"".join(fragments)
                return raw.decode("utf-8", errors="replace")

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                self._sock.settimeout(1.0)
                # 发送标准关闭帧，忽略已断开错误
                self._sock.sendall(b"\x88\x80\x00\x00\x00\x00")
            except OSError:
                pass
        try:
            self._sock.close()
        except OSError:
            pass


class CDPClient:
    """线程安全的 Chrome DevTools Protocol 客户端。"""

    def __init__(self, ws_url: str, timeout: float = 120.0):
        self.ws = LocalWebSocket(ws_url, timeout=timeout)
        self.timeout = timeout
        self._id = 0
        self._lock = threading.Lock()
        self.on_event: Optional[Callable[[Dict[str, Any]], None]] = None

    def send(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            self._id += 1
            mid = self._id
            req = {"id": mid, "method": method, "params": params or {}}
            self.ws.send_text(json.dumps(req, separators=(",", ":")))

            wait_sec = self.timeout if timeout is None else timeout
            deadline = time.monotonic() + wait_sec
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError(f"CDP {method} 超时 ({wait_sec:.0f}s)")
                raw = self.ws.recv_text(timeout=rem)
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if msg.get("id") == mid:
                    if "error" in msg:
                        raise CDPError(f"CDP {method} 错误: {msg['error']}")
                    return msg
                if "method" in msg and self.on_event is not None:
                    try:
                        self.on_event(msg)
                    except Exception:
                        pass

    def js(
        self,
        expression: str,
        await_promise: bool = False,
        timeout: Optional[float] = None,
    ) -> Any:
        resp = self.send(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
            timeout=timeout,
        )
        result_box = resp.get("result") or {}
        if "exceptionDetails" in result_box:
            exc = result_box["exceptionDetails"]
            desc = (exc.get("exception") or {}).get("description") or exc.get("text") or str(exc)
            raise CDPError(f"JS 执行异常: {desc[:300]}")
        inner = result_box.get("result") or {}
        if "value" in inner:
            return inner["value"]
        if inner.get("type") == "undefined":
            return None
        return inner

    def close(self) -> None:
        with self._lock:
            self.ws.close()
