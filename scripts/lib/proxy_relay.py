"""纯 Python 标准库本地回环代理中继（支持 HTTP / SOCKS5 及用户名密码认证）。

设计原则：
- Chrome 的 --proxy-server 不支持直接写明文 HTTP/SOCKS5 账密，因此对绑定了独立代理的 Profile
  启动一个短生命周期的 127.0.0.1:<随机端口> 中继；
- 任何上游代理失败均返回 HTTP 502 Bad Gateway，绝不静默回退直连，确保多账号出口严格隔离。
"""
from __future__ import annotations

import base64
import ipaddress
import select
import socket
import socketserver
import threading
from typing import Any, Dict, Optional
from urllib.parse import unquote, urlsplit


def normalize_proxy_server(value: str) -> str:
    """校验并标准化无认证信息的代理地址：http://host:port 或 socks5[h]://host:port。"""
    try:
        parsed = urlsplit(value.strip())
        port = parsed.port
        if port is None:
            port = 1080 if parsed.scheme in ("socks5", "socks5h") else 80
        host = parsed.hostname
        if (
            parsed.scheme not in ("http", "socks5", "socks5h")
            or not host
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
            or not (1 <= port <= 65535)
            or any(c.isspace() or ord(c) < 32 for c in value)
            or any(c in host for c in "/\\@%")
        ):
            raise ValueError
        host = f"[{host}]" if ":" in host else host.encode("idna").decode("ascii")
        return f"{parsed.scheme}://{host}:{port}"
    except (ValueError, UnicodeError):
        raise ValueError(
            "代理格式无效，请使用 http://[user:pass@]host:port 或 socks5[h]://[user:pass@]host:port"
        ) from None


def parse_proxy_url(raw: str) -> Dict[str, str]:
    """解析完整代理 URL，拆分出 server / username / password。"""
    text = (raw or "").strip()
    if not text:
        raise ValueError("代理地址不能为空")
    try:
        parsed = urlsplit(text)
        if parsed.username is None and parsed.password is None:
            return {"server": normalize_proxy_server(text), "username": "", "password": ""}
        origin = parsed._replace(netloc=parsed.netloc.rsplit("@", 1)[-1]).geturl()
        return {
            "server": normalize_proxy_server(origin),
            "username": unquote(parsed.username or "", errors="strict"),
            "password": unquote(parsed.password or "", errors="strict"),
        }
    except (ValueError, UnicodeError):
        raise ValueError(
            "代理 URL 无效，请使用 http://[user:pass@]host:port 或 socks5[h]://[user:pass@]host:port"
        ) from None


def redact_proxy(proxy: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """对外展示用的脱敏代理信息（隐藏密码）。"""
    if not proxy or not proxy.get("server"):
        return None
    return {
        "server": proxy["server"],
        "username": proxy.get("username", ""),
        "has_password": bool(proxy.get("password")),
    }


class _RelayServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    block_on_close = False

    def handle_error(self, request, client_address):
        # 禁止打印可能含凭据的异常栈
        pass


class _RelayHandler(socketserver.BaseRequestHandler):
    def handle(self):
        relay: HTTPProxyRelay = self.server.relay  # type: ignore[attr-defined]
        client: socket.socket = self.request
        upstream: Optional[socket.socket] = None
        try:
            if not relay.track(client):
                return
            client.settimeout(15)
            head = bytearray()
            while not head.endswith(b"\r\n\r\n"):
                byte = client.recv(1)
                if not byte:
                    return
                head.extend(byte)
                if len(head) > 65536:
                    return

            lines = bytes(head[:-4]).split(b"\r\n")
            if not lines:
                return
            parts = lines[0].split(b" ", 2)
            if len(parts) != 3:
                return
            method, target, version = parts
            if method != b"CONNECT" and urlsplit(target.decode("ascii")).scheme != "http":
                return

            headers = [
                line
                for line in lines[1:]
                if line.split(b":", 1)[0].lower()
                not in (b"proxy-authorization", b"proxy-connection", b"connection")
            ]

            if relay.scheme in ("socks5", "socks5h"):
                parsed = urlsplit(("//" if method == b"CONNECT" else "") + target.decode("ascii"))
                host = parsed.hostname
                port = parsed.port or (443 if method == b"CONNECT" else 80)
                if not host or parsed.username is not None or not (1 <= port <= 65535):
                    return
                upstream = relay.connect_socks(host, port)
                if not relay.track(upstream):
                    return
                if method == b"CONNECT":
                    client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                else:
                    path = parsed.path or "/"
                    if parsed.query:
                        path += "?" + parsed.query
                    req_line = b" ".join((method, path.encode("ascii"), version))
                    headers.append(b"Connection: close")
                    upstream.sendall(b"\r\n".join([req_line] + headers) + b"\r\n\r\n")
            else:
                upstream = socket.create_connection(relay.address, timeout=15)
                if not relay.track(upstream):
                    return
                if relay.authorization:
                    headers.append(b"Proxy-Authorization: " + relay.authorization)
                if method != b"CONNECT":
                    headers.append(b"Connection: close")
                upstream.sendall(b"\r\n".join([lines[0]] + headers) + b"\r\n\r\n")

            client.settimeout(30)
            upstream.settimeout(30)
            while not relay.closed:
                readable, _, _ = select.select([client, upstream], [], [], 1.0)
                for src in readable:
                    data = src.recv(65536)
                    if not data:
                        return
                    dst = upstream if src is client else client
                    dst.sendall(data)
        except (OSError, ValueError, UnicodeError):
            try:
                client.sendall(
                    b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"
                )
            except OSError:
                pass
        finally:
            for s in (client, upstream):
                if s is not None:
                    relay.untrack(s)
                    try:
                        s.close()
                    except OSError:
                        pass


class HTTPProxyRelay:
    """将 Chrome 请求转发至指定 HTTP 或 SOCKS5 上游代理；失败绝不回退直连。"""

    def __init__(self, proxy: Dict[str, Any]):
        parsed = urlsplit(normalize_proxy_server(proxy["server"]))
        self.address = (parsed.hostname or "127.0.0.1", parsed.port or 80)
        self.scheme = parsed.scheme
        self.username = str(proxy.get("username", "")).encode("latin-1")
        self.password = str(proxy.get("password", "")).encode("latin-1")
        if self.scheme in ("socks5", "socks5h") and (
            len(self.username) > 255 or len(self.password) > 255
        ):
            raise ValueError("SOCKS5 认证用户名或密码长度不得超过 255 字节")

        self.authorization: Optional[bytes] = None
        if proxy.get("username") or proxy.get("password"):
            creds = (
                str(proxy.get("username", "")) + ":" + str(proxy.get("password", ""))
            ).encode("latin-1")
            self.authorization = b"Basic " + base64.b64encode(creds)

        self.closed = False
        self._sockets = set()
        self._lock = threading.Lock()
        self.server = _RelayServer(("127.0.0.1", 0), _RelayHandler)
        self.server.relay = self  # type: ignore[attr-defined]
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.1},
            daemon=True,
        )
        self.thread.start()

    @staticmethod
    def _read_exact(sock: socket.socket, size: int) -> bytes:
        data = bytearray()
        while len(data) < size:
            chunk = sock.recv(size - len(data))
            if not chunk:
                raise OSError("SOCKS5 代理提前断开连接")
            data.extend(chunk)
        return bytes(data)

    def connect_socks(self, host: str, port: int) -> socket.socket:
        sock = socket.create_connection(self.address, timeout=15)
        try:
            method = 2 if (self.username or self.password) else 0
            sock.sendall(bytes((5, 1, method)))
            if self._read_exact(sock, 2) != bytes((5, method)):
                raise OSError("SOCKS5 认证方式被拒绝")
            if method == 2:
                sock.sendall(
                    bytes((1, len(self.username)))
                    + self.username
                    + bytes((len(self.password),))
                    + self.password
                )
                if self._read_exact(sock, 2) != bytes((1, 0)):
                    raise OSError("SOCKS5 用户名或密码认证失败")
            try:
                addr = ipaddress.ip_address(host)
            except ValueError:
                domain = host.encode("idna")
                if not (1 <= len(domain) <= 255):
                    raise OSError("SOCKS5 目标域名非法")
                dest = bytes((3, len(domain))) + domain
            else:
                dest = bytes((1 if addr.version == 4 else 4,)) + addr.packed
            sock.sendall(bytes((5, 1, 0)) + dest + int(port).to_bytes(2, "big"))
            reply = self._read_exact(sock, 4)
            if reply[:3] != bytes((5, 0, 0)):
                raise OSError(f"SOCKS5 连接被拒绝 (code={reply[1]})")
            addr_type = reply[3]
            length = {1: 4, 4: 16}.get(addr_type)
            if addr_type == 3:
                length = self._read_exact(sock, 1)[0]
            if length is None:
                raise OSError("SOCKS5 响应格式异常")
            self._read_exact(sock, length + 2)
            return sock
        except Exception:
            sock.close()
            raise

    def track(self, sock: socket.socket) -> bool:
        with self._lock:
            if self.closed:
                sock.close()
                return False
            self._sockets.add(sock)
            return True

    def untrack(self, sock: socket.socket) -> None:
        with self._lock:
            self._sockets.discard(sock)

    def close(self) -> None:
        with self._lock:
            if self.closed:
                return
            self.closed = True
            sockets = list(self._sockets)
            self._sockets.clear()
        for s in sockets:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass
        try:
            self.server.shutdown()
            self.server.server_close()
        except Exception:
            pass
        self.thread.join(timeout=2.0)
