#!/usr/bin/env python3
"""Test of the MCP session cap in services/gate/gate.py (standard library + openssl).

The gate must keep at most
GATE_MAX_SESSIONS sessions open per MCP server: a new session closes the least recently used
idle one first (DELETE upstream), never a session with a request in flight, and is refused
with 503 + Retry-After when every session is busy.

    python3 tests/test_gate_sessions.py
"""

from __future__ import annotations

import http.client
import itertools
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GATE = os.path.join(ROOT, "services", "gate", "gate.py")
sys.path.insert(0, os.path.join(ROOT, "tests"))
from access_token import DEFAULT_AUD, Key, mint  # noqa: E402
from test_gate import check, free_port, results, wait_port  # noqa: E402

KEY = Key(tempfile.mkdtemp(prefix="access-key-"))
INIT = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}).encode()
CALL = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "slow"}}).encode()
STREAMS_DONE = threading.Event()


class FakeGateway(BaseHTTPRequestHandler):
    """Like services/mux: initialize opens a session, an unknown id is recreated, an id ended by its client -> 404."""

    protocol_version = "HTTP/1.1"
    ids = itertools.count(1)
    open: set[str] = set()
    deleted: list[str] = []
    ended: set[str] = set()  # by the client, without X-Mux-Evict
    refuse: set[str] = set()  # sessions with a call that just started: eviction answered 409
    lock = threading.Lock()

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/certs":
            return self._send(200, json.dumps(KEY.jwks()).encode())
        sid = self.headers.get("Mcp-Session-Id")
        if self.path == "/mcp/mcp" and sid:  # SSE stream, open until the test ends
            with self.lock:
                self.open.add(sid)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"d\r\n: keepalive\n\n\r\n")
            self.wfile.flush()
            STREAMS_DONE.wait(20)
            self.close_connection = True
            return None
        return self._send(404, b"{}")

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        sid = self.headers.get("Mcp-Session-Id")
        if not sid:
            with self.lock:
                new = f"s{next(self.ids)}"
                self.open.add(new)
            return self._send(200, b'{"result":{}}', {"Mcp-Session-Id": new})
        with self.lock:
            if sid in self.ended:
                return self._send(404, b'{"error":"Session not found"}')
            self.open.add(sid)
        if b'"slow"' in body:
            time.sleep(1.5)
        self._send(200, b'{"result":"ok"}')

    def do_DELETE(self):
        sid = self.headers.get("Mcp-Session-Id")
        with self.lock:
            if sid in self.refuse and self.headers.get("X-Mux-Evict") == "1":
                self.refuse.discard(sid)
                return self._send(409, b"")
            known = sid in self.open
            self.open.discard(sid)
            if known:
                self.deleted.append(sid)
            if self.headers.get("X-Mux-Evict") != "1":
                self.ended.add(sid)
        self._send(200 if known else 404, b"")

    def _send(self, status, body, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> int:
    up_port, gate_port = free_port(), free_port()
    upstream = ThreadingHTTPServer(("127.0.0.1", up_port), FakeGateway)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    env = dict(os.environ, PORT=str(gate_port), DATA_DIR=tempfile.mkdtemp(prefix="gate-data-"),
               GATE_ROUTES=f"/mcp/=127.0.0.1:{up_port}", GATE_MAX_SESSIONS="2",
               ACCESS_TEAM_DOMAIN="e2e.cloudflareaccess.com", ACCESS_AUD=DEFAULT_AUD,
               ACCESS_CERTS_URL=f"http://127.0.0.1:{up_port}/certs")
    proc = subprocess.Popen([sys.executable, GATE], env=env, stderr=subprocess.PIPE, text=True)
    wait_port(gate_port)
    token = mint(KEY, "owner@example.com")

    def post(body, sid=None):
        conn = http.client.HTTPConnection("127.0.0.1", gate_port, timeout=15)
        headers = {"Cf-Access-Jwt-Assertion": token, "Content-Type": "application/json"}
        if sid:
            headers["Mcp-Session-Id"] = sid
        conn.request("POST", "/mcp/mcp", body=body, headers=headers)
        resp = conn.getresponse()
        resp.read()
        return resp

    try:
        a = post(INIT).getheader("Mcp-Session-Id")
        b = post(INIT).getheader("Mcp-Session-Id")
        check("two sessions open under the cap", {a, b} == FakeGateway.open, FakeGateway.open)
        post(CALL, a)  # a becomes the most recently used
        c = post(INIT).getheader("Mcp-Session-Id")
        check("third session closes the least recently used idle one (b)",
              FakeGateway.deleted == [b] and FakeGateway.open == {a, c}, (FakeGateway.deleted, FakeGateway.open))
        FAST = CALL.replace(b"slow", b"fast")
        check("the evicted session keeps working for its client", post(FAST, b).status == 200)
        check("the returning session takes a slot back (least recently used idle one closed)",
              FakeGateway.open == {b, c} and FakeGateway.deleted == [b, a], (FakeGateway.deleted, FakeGateway.open))
        post(FAST, a)
        post(FAST, c)
        check("still never more than the cap", FakeGateway.open == {a, c}, FakeGateway.open)

        # a and c both busy: no room for a new session.
        slow = [threading.Thread(target=post, args=(json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                                                                 "params": {"name": "slow"}}).encode(), s))
                for s in (a, c)]
        for t in slow:
            t.start()
        time.sleep(0.4)
        check("every session busy -> returning session refused, 503", post(FAST, b).status == 503)
        refused = post(INIT)
        check("every session busy -> new session refused, 503 + Retry-After",
              refused.status == 503 and refused.getheader("Retry-After") == "5", refused.status)
        check("busy sessions never closed", FakeGateway.open == {a, c}, FakeGateway.open)
        for t in slow:
            t.join()
        check("once idle again, a new session is accepted", post(INIT).status == 200)
        check("never more than GATE_MAX_SESSIONS sessions upstream", len(FakeGateway.open) == 2, FakeGateway.open)

        conn = http.client.HTTPConnection("127.0.0.1", gate_port, timeout=15)
        sid = sorted(FakeGateway.open)[0]
        conn.request("DELETE", "/mcp/mcp", headers={"Cf-Access-Jwt-Assertion": token, "Mcp-Session-Id": sid,
                                                    "X-Mux-Evict": "1"})  # stripped: reserved to the gate
        conn.getresponse().read()
        check("a session ended by its client stays closed (404)", post(FAST, sid).status == 404)
        evicted = len(FakeGateway.deleted)
        d = post(INIT).getheader("Mcp-Session-Id")
        check("a session ended by its client frees its slot (no eviction needed)",
              d and len(FakeGateway.deleted) == evicted and len(FakeGateway.open) == 2,
              (FakeGateway.deleted, FakeGateway.open))

        # A session with an open GET stream is kept in preference to one without.
        def stream(sid):
            conn = http.client.HTTPConnection("127.0.0.1", gate_port, timeout=15)
            conn.request("GET", "/mcp/mcp", headers={"Cf-Access-Jwt-Assertion": token, "Mcp-Session-Id": sid})
            return conn, conn.getresponse()

        other = next(x for x in FakeGateway.open if x != d)
        kept = stream(d)
        post(FAST, other)  # d is now the least recently used, but it has a stream
        e = post(INIT).getheader("Mcp-Session-Id")
        check("session without a stream evicted first", FakeGateway.deleted[-1] == other and FakeGateway.open == {d, e},
              (FakeGateway.deleted, FakeGateway.open))
        evicted = len(FakeGateway.deleted)
        back = stream(other)
        check("a stream that reopens at the cap evicts nobody (no eviction loop)",
              back[1].status == 200 and len(FakeGateway.deleted) == evicted, FakeGateway.deleted)

        FakeGateway.refuse.add(e)
        check("eviction refused because a call just started (409): the new session still opens", post(INIT).status == 200)
        check("the session with that call is kept", e in FakeGateway.open and post(FAST, e).status == 200, FakeGateway.open)
        del kept, back
    finally:
        STREAMS_DONE.set()
        proc.terminate()
        proc.communicate(timeout=5)
        upstream.shutdown()

    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
