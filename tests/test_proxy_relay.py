"""纯标准库 HTTPProxyRelay 认证注入与不回退直连测试。"""
from __future__ import annotations

import base64
import os
import socket
import socketserver
import sys
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts")))

from lib.proxy_relay import HTTPProxyRelay, parse_proxy_url, redact_proxy


class _MockUpstreamHandler(socketserver.BaseRequestHandler):
    def handle(self):
        data = bytearray()
        while b"\r\n\r\n" not in data:
            chunk = self.request.recv(4096)
            if not chunk:
                return
            data.extend(chunk)
        self.server.seen_headers.append(data.decode("latin-1"))  # type: ignore[attr-defined]
        body = b"proxied-ok"
        resp = (
            b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
            + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
            + body
        )
        self.request.sendall(resp)


class _MockUpstream(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class TestProxyRelay(unittest.TestCase):
    def test_parse_and_redact(self):
        parsed = parse_proxy_url("socks5h://u%401:p%3A2@proxy.example.com:1080")
        self.assertEqual(parsed["server"], "socks5h://proxy.example.com:1080")
        self.assertEqual(parsed["username"], "u@1")
        self.assertEqual(parsed["password"], "p:2")
        pub = redact_proxy(parsed)
        self.assertTrue(pub["has_password"])
        self.assertNotIn("password", pub)
        with self.assertRaises(ValueError):
            parse_proxy_url("ftp://example.com:21")

    def test_http_relay_injects_auth(self):
        upstream = _MockUpstream(("127.0.0.1", 0), _MockUpstreamHandler)
        upstream.seen_headers = []
        t = threading.Thread(target=upstream.serve_forever, daemon=True)
        t.start()
        port = upstream.server_address[1]
        relay = HTTPProxyRelay(parse_proxy_url(f"http://bob:pw99@127.0.0.1:{port}"))
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": relay.url}))
            with opener.open("http://example.invalid/hello", timeout=5) as resp:
                self.assertEqual(resp.read(), b"proxied-ok")
            expected = "Proxy-Authorization: Basic " + base64.b64encode(b"bob:pw99").decode("ascii")
            self.assertTrue(any(expected in h for h in upstream.seen_headers))
        finally:
            relay.close()
            upstream.shutdown()
            upstream.server_close()

    def test_dead_upstream_returns_502_never_direct(self):
        # 找一个确定未监听的本地端口
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        dead_port = s.getsockname()[1]
        s.close()

        relay = HTTPProxyRelay(parse_proxy_url(f"http://127.0.0.1:{dead_port}"))
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": relay.url}))
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                opener.open("http://example.invalid/fail", timeout=5)
            self.assertEqual(ctx.exception.code, 502)
        finally:
            relay.close()


if __name__ == "__main__":
    unittest.main()
