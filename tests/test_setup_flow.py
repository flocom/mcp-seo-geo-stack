#!/usr/bin/env python3
"""End-to-end test of the /setup app against a mock Google + Bing.

Runs services/setup/app.py as a subprocess (standard library only, Python >= 3.10),
then drives the full flow: Cloudflare Access guard (signed JWT: forged, expired,
wrong audience/issuer/key are refused), CSRF, OAuth client storage,
Google login (state + PKCE S256 verified by the mock), callback, account lock,
revocation, Bing key, restart signal (/data/.version) and file permissions, then
several accounts: additional Google accounts and Bing keys, accounts.json manifest,
and attacks: cookie tossing, ownership taken during a request, API key typed as a label.
Also the Google Ads option: off by default, budget limit, extra scope, owner change,
and the Cloudflare tunnel routes added with a one-time API token.

    python3 tests/test_setup_flow.py
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import secrets
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "services", "setup", "app.py")
sys.path.insert(0, os.path.join(ROOT, "tests"))
from access_token import DEFAULT_AUD, Key, mint  # noqa: E402

KEY = Key(tempfile.mkdtemp(prefix="access-key-"))
FOREIGN_KEY = Key(tempfile.mkdtemp(prefix="access-foreign-"))  # same kid, not published
OWNER = "owner@example.com"
CLIENT_ID = "123-test.apps.googleusercontent.com"
CLIENT_SECRET = "GOCSPX-test-secret"
GOOD_BING_KEY = "GOODKEY0123456789ABCDEF"
GSC = "https://www.googleapis.com/auth/webmasters.readonly"
GA = "https://www.googleapis.com/auth/analytics.readonly"
ADS = "https://www.googleapis.com/auth/adwords"
CF_ACCOUNT, CF_TUNNEL = "a" * 32, "11111111-2222-3333-4444-555555555555"
CF_TOKEN = "cfut_" + "T0ken-_" * 6
TUNNEL_TOKEN = base64.b64encode(json.dumps({"a": CF_ACCOUNT, "t": CF_TUNNEL, "s": "TUNNELSECRET"}).encode()).decode()


# --------------------------------------------------------------------------- #
# Mock Google / Bing
# --------------------------------------------------------------------------- #
class Mock:
    codes: dict[str, dict] = {}       # code -> {challenge, redirect_uri[, email, delay]}
    tokens: dict[str, str] = {}       # access_token -> email
    revoked: list[str] = []
    email = OWNER
    give_refresh = True
    revoke_response = (200, {})       # dict: sent as JSON, bytes: sent as is
    revoke_delay = 0
    scope = f"openid email {GSC} {GA}"
    tunnel: dict = {}                 # Cloudflare tunnel configuration
    tunnel_puts: list[dict] = []
    tunnel_put_status = 200


class MockHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, status, payload):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _form(self):
        n = int(self.headers.get("Content-Length") or 0)
        return {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(n).decode()).items()}

    def _bearer_ok(self):
        auth = self.headers.get("Authorization", "")
        return auth.startswith("Bearer ") and auth[7:] in Mock.tokens

    def do_POST(self):
        form = self._form()
        if self.path == "/token":
            entry = Mock.codes.pop(form.get("code", ""), None)
            if (form.get("grant_type") != "authorization_code" or form.get("client_id") != CLIENT_ID
                    or form.get("client_secret") != CLIENT_SECRET or not entry
                    or form.get("redirect_uri") != entry["redirect_uri"]):
                return self._json(400, {"error": "invalid_grant"})
            challenge = base64.urlsafe_b64encode(hashlib.sha256(form.get("code_verifier", "").encode()).digest()).rstrip(b"=").decode()
            if challenge != entry["challenge"]:
                return self._json(400, {"error": "invalid_grant", "error_description": "PKCE mismatch"})
            time.sleep(entry.get("delay", 0))
            access = "ya29." + secrets.token_hex(8)
            Mock.tokens[access] = entry.get("email", Mock.email)
            resp = {"access_token": access, "expires_in": 3599, "scope": Mock.scope, "token_type": "Bearer"}
            if Mock.give_refresh:
                resp["refresh_token"] = "1//refresh-" + secrets.token_hex(6)
            return self._json(200, resp)
        if self.path == "/revoke":
            Mock.revoked.append(form.get("token", ""))
            time.sleep(Mock.revoke_delay)
            return self._json(*Mock.revoke_response)
        self._json(404, {})

    def _tunnel(self, status=200):
        if self.path != f"/cf/accounts/{CF_ACCOUNT}/cfd_tunnel/{CF_TUNNEL}/configurations":
            return self._json(404, {"success": False, "errors": [{"code": 7003}], "result": None})
        if self.headers.get("Authorization") != f"Bearer {CF_TOKEN}":
            return self._json(403, {"success": False, "errors": [{"code": 10000, "message": "Authentication error"}], "result": None})
        self._json(status, {"success": status == 200, "errors": [], "result": Mock.tunnel})

    def do_PUT(self):
        sent = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Mock.tunnel_puts.append(sent)
        if Mock.tunnel_put_status == 200:
            Mock.tunnel = {**Mock.tunnel, **sent}
        self._tunnel(Mock.tunnel_put_status)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path.startswith("/cf/"):
            return self._tunnel()
        if path == "/certs":
            return self._json(200, KEY.jwks())
        if path == "/userinfo":
            if not self._bearer_ok():
                return self._json(401, {"error": "unauthorized"})
            return self._json(200, {"email": Mock.tokens[self.headers["Authorization"][7:]], "email_verified": True})
        if path == "/gsc":
            return self._json(200, {"siteEntry": [{"siteUrl": "sc-domain:example.com"}, {"siteUrl": "https://example.org/"}]}) if self._bearer_ok() else self._json(401, {})
        if path == "/ga":
            return self._json(200, {"accountSummaries": [{"propertySummaries": [{}, {}, {}]}]}) if self._bearer_ok() else self._json(401, {})
        if path == "/bing":
            key = urllib.parse.parse_qs(self.path.split("?", 1)[1]).get("apikey", [""])[0]
            return self._json(200, {"d": [{"Url": "https://example.com/"}]}) if key == GOOD_BING_KEY else self._json(400, {"ErrorCode": 3, "Message": "ERROR!!! InvalidApiKey"})
        self._json(404, {})


# --------------------------------------------------------------------------- #
# Client helpers
# --------------------------------------------------------------------------- #
def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Client:
    def __init__(self, port: int, email: str | None = OWNER, host: str | None = None):
        self.port, self.email, self.jar = port, email, {}
        self.host = {"Host": host} if host else {}  # any host but localhost: https behind the tunnel

    def req(self, method, path, form=None, **extra):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = dict(self.host)
        if self.email:
            headers["Cf-Access-Jwt-Assertion"] = mint(KEY, self.email)
        if self.jar:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.jar.items())
        body = None
        if form is not None:
            body = urllib.parse.urlencode(form)
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        headers.update({k.replace("_", "-"): v for k, v in extra.items()})
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        data = resp.read().decode()
        for raw in resp.headers.get_all("Set-Cookie") or []:
            c = cookies.SimpleCookie(raw)
            for k, m in c.items():
                if m["max-age"] == "0" or m.value == "":
                    self.jar.pop(k, None)
                else:
                    self.jar[k] = m.value
        return resp.status, resp.headers, data

    def flash(self, headers):
        q = urllib.parse.urlparse(headers.get("Location", "")).query
        params = urllib.parse.parse_qs(q)
        return (params.get("msg") or params.get("err") or [""])[0], "err" in params

    def csrf(self):
        name = "__Host-setup_csrf" if self.host else "setup_csrf"
        if name not in self.jar:
            self.req("GET", "/setup")
        return self.jar[name]

    def post(self, path, **form):
        form.setdefault("csrf", self.csrf())
        return self.req("POST", path, form)

    def login(self):
        """Simulates the browser round trip through Google."""
        return self.google(self.req("GET", "/setup/login"))

    def add(self, picked, before_callback=None, **form):
        """Same round trip for an additional account: `picked` is chosen at Google."""
        started = self.post("/setup/google-add", **form)
        Mock.email = picked
        try:
            return self.google(started, before_callback)
        finally:
            Mock.email = OWNER

    def google(self, started, before_callback=None):
        status, headers, _ = started
        assert status == 303, status
        loc = urllib.parse.urlparse(headers["Location"])
        q = {k: v[0] for k, v in urllib.parse.parse_qs(loc.query).items()}
        code = "4/code-" + secrets.token_hex(6)
        Mock.codes[code] = {"challenge": q["code_challenge"], "redirect_uri": q["redirect_uri"]}
        if before_callback:
            before_callback()
        return q, self.req("GET", "/setup/callback?" + urllib.parse.urlencode({"state": q["state"], "code": code}))


# --------------------------------------------------------------------------- #
# Test runner
# --------------------------------------------------------------------------- #
results: list[tuple[str, bool, str]] = []


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    print(f"{'PASS' if cond else 'FAIL'}  {name}{'' if cond else '  -> ' + str(detail)}")


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def short_id(value):
    return hashlib.sha256(value.encode()).hexdigest()[:12]


def start_app(env, port):
    proc = subprocess.Popen([sys.executable, APP], env=dict(env, PORT=str(port)), stderr=subprocess.PIPE, text=True)
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    return proc


def test_accounts(c, data):
    """Several Google accounts and Bing keys. Starts with the owner linked and no Bing key;
    leaves one additional Google account and two Bing keys for the client change that follows."""
    def path(*parts):
        return os.path.join(data, *parts)

    def read(*parts):
        with open(path(*parts), encoding="utf-8") as fh:
            return fh.read()

    def token(*parts):
        return json.loads(read(*parts))["refresh_token"]

    def manifest():
        return json.loads(read("accounts.json"))

    def labels(kind):
        return [a["label"] for a in manifest()[kind]]

    cred = ("google", "authorized_user.json")
    client1, client2 = "Client.One@example.net", "two@example.net"
    id1, id2 = short_id(client1.lower()), short_id(client2)
    file1, file2 = ("google", "accounts", f"{id1}.json"), ("google", "accounts", f"{id2}.json")
    owner_entry = {"id": "primary", "label": OWNER, "file": "google/authorized_user.json"}
    owner_token = token(*cred)

    # --- Single account: manifest and page
    check("manifest of a single-account install", manifest() == {"google": [owner_entry], "bing": []}, manifest())
    _, _, body = c.req("GET", "/setup")
    check("page offers to add a Google account once the owner is linked", "/setup/google-add" in body and "supplémentaire" not in body)

    # --- Add flow
    _, h, _ = c.post("/setup/google-add", csrf="wrong")
    check("google-add with bad CSRF token refused", c.flash(h)[1] and "accounts.google.com" not in h["Location"], h["Location"])
    st, _, _ = c.req("GET", "/setup/google-add")
    check("google-add is POST only", st == 404, st)
    st, _, _ = Client(c.port, email="someone@else.com").req("POST", "/setup/google-add", {"csrf": "x"})
    check("google-add refused to another Access identity", st == 403, st)
    v = read(".version")
    q, (_, h, _) = c.add(client1)
    msg, err = c.flash(h)
    check("additional account linked", not err and client1 in msg, msg)
    check("add flow asks which account, without login_hint", q["prompt"] == "select_account consent" and "login_hint" not in q, q)
    au = json.loads(read(*file1))
    check("additional credential: same authorized_user format, 0600 in a 0700 dir",
          au["type"] == "authorized_user" and au["client_id"] == CLIENT_ID and mode(path(*file1)) == 0o600 and mode(path("google", "accounts")) == 0o700, au.keys())
    cfg = json.loads(read("setup.json"))
    check("owner and primary credential untouched by the add", cfg["google_account"] == OWNER and token(*cred) == owner_token, cfg["google_account"])
    entry = cfg["extra_google_accounts"][0]
    check("setup.json records the additional account", entry["id"] == id1 and entry["email"] == client1 and GA in entry["granted_scopes"] and entry["connected_at"], entry)
    extra_entry = {"id": id1, "label": client1, "file": f"google/accounts/{id1}.json"}
    check("manifest lists both, primary first, mode 0600", manifest()["google"] == [owner_entry, extra_entry] and mode(path("accounts.json")) == 0o600, manifest())
    check("restart signalled after the add", read(".version") != v)

    # --- The ordinary login keeps refusing a foreign account
    Mock.email = client2
    before = len(Mock.revoked)
    _, (_, h, _) = c.login()
    check("foreign account outside add mode still refused and revoked", c.flash(h)[1] and len(Mock.revoked) == before + 1 and not os.path.exists(path(*file2)), c.flash(h))
    q, _ = c.login()
    _, h, _ = c.req("GET", "/setup/callback?" + urllib.parse.urlencode({"state": q["state"], "code": "x", "add": "1", "mode": "add"}))
    check("add mode cannot be requested through the callback URL", c.flash(h)[1] and not os.path.exists(path(*file2)), c.flash(h))
    Mock.email = client1
    before, kept = len(Mock.revoked), token(*file1)
    _, (_, h, _) = c.login()
    check("ordinary login with a linked additional account: refused, its access is not revoked",
          c.flash(h)[1] and len(Mock.revoked) == before and token(*file1) == kept and token(*cred) == owner_token, c.flash(h))
    Mock.email = OWNER

    # --- Same account again, owner in add mode
    Mock.scope = f"openid email {GSC}"
    q, _ = c.add(client1.upper(), email=client1)
    check("reconnecting a known account passes login_hint", q.get("login_hint") == client1, q)
    check("no duplicate when an account is added again", len(manifest()["google"]) == 2 and token(*file1) != kept, manifest())
    _, _, body = c.req("GET", "/setup")
    check("missing scopes flagged for the additional account", "manquantes" in body and "analytics.readonly" in body.split("supplémentaire", 1)[1])
    Mock.scope = f"openid email {GSC} {GA}"
    c.add(client1)
    _, h, _ = c.post("/setup/google-add", email="unknown@example.net")
    check("login_hint limited to known accounts", c.flash(h)[1], h["Location"])
    c.add(OWNER.upper())
    check("owner in add mode refreshes the primary", token(*cred) != owner_token and len(manifest()["google"]) == 2 and not os.path.exists(path("google", "accounts", f"{short_id(OWNER)}.json")), manifest())
    owner_token = token(*cred)

    # --- Individual disconnect
    c.add(client2)
    check("third account linked", [a["id"] for a in manifest()["google"]] == ["primary", id1, id2], manifest())
    _, _, body = c.req("GET", "/setup")
    check("page lists every account", client1 in body and client2 in body and body.count("Compte supplémentaire") == 2)
    check("page shows no token", not any(t in body for t in (token(*cred), token(*file1), token(*file2))))
    state = {f: read(f) for f in ("setup.json", ".version", "accounts.json")}
    victims = [cred, file1, file2]
    for bad in ("../authorized_user", f"../accounts/{id1}", f"{id1}.json", f"{id1}\n", id1.upper(), "0" * 12, "", "primary/"):
        _, h, _ = c.post("/setup/google-disconnect", id=bad)
        check(f"google-disconnect refuses id {bad!r}", c.flash(h)[1] and all(os.path.exists(path(*f)) for f in victims) and all(read(f) == v for f, v in state.items()), c.flash(h))
    _, h, _ = c.post("/setup/google-disconnect", id=id1, csrf="wrong")
    check("google-disconnect of an additional account needs CSRF", c.flash(h)[1] and os.path.exists(path(*file1)))
    t1, before = token(*file1), len(Mock.revoked)
    _, h, _ = c.post("/setup/google-disconnect", id=id1)
    check("individual disconnect revokes only that token", Mock.revoked[before:] == [t1] and not os.path.exists(path(*file1)) and token(*cred) == owner_token and os.path.exists(path(*file2)), c.flash(h))
    check("manifest and setup.json follow the disconnect", [a["id"] for a in manifest()["google"]] == ["primary", id2] and [a["id"] for a in json.loads(read("setup.json"))["extra_google_accounts"]] == [id2], manifest())
    c.add(client1)
    Mock.revoke_response = (503, {"error": "unavailable"})
    _, h, _ = c.post("/setup/google-disconnect", id=id1)
    check("failed revocation is reported, token deleted anyway", c.flash(h)[1] and "non confirmée" in c.flash(h)[0] and not os.path.exists(path(*file1)), c.flash(h))
    Mock.revoke_response = (400, {"error": "invalid_token"})
    c.add(client1)
    _, h, _ = c.post("/setup/google-disconnect", id=id1)
    check("token already revoked at Google counts as revoked", not c.flash(h)[1], c.flash(h))
    Mock.revoke_response = (200, {})

    # --- Primary disconnected: additional accounts keep working, none can be added
    before = len(Mock.revoked)
    _, (_, h, _) = c.add(client1, before_callback=lambda: c.post("/setup/google-disconnect"))
    check("primary disconnected during an add: refused and revoked", c.flash(h)[1] and not os.path.exists(path(*file1)) and Mock.revoked[before] == owner_token and len(Mock.revoked) == before + 2, c.flash(h))
    check("primary disconnect keeps owner and additional account", json.loads(read("setup.json"))["google_account"].lower() == OWNER and [a["id"] for a in manifest()["google"]] == [id2] and os.path.exists(path(*file2)), manifest())
    _, h, _ = c.post("/setup/google-add")
    check("add refused while the primary is disconnected", c.flash(h)[1] and "accounts.google.com" not in h["Location"], h["Location"])
    st, _, _ = Client(c.port, email=client2).req("GET", "/setup")
    check("an additional account gives no access to /setup", st == 403, st)
    c.login()
    check("primary reconnected in first position", [a["id"] for a in manifest()["google"]] == ["primary", id2], manifest())

    # --- Bing: several keys
    k1, k2, k3 = GOOD_BING_KEY, "SECONDKEY0123456789ABCD", "THIRDKEY0123456789ABCDE"
    b2 = short_id(k2)
    _, h, _ = c.post("/setup/bing-add", bing_api_key="bad key!")
    check("bing-add rejects a malformed key", c.flash(h)[1] and manifest()["bing"] == [], c.flash(h))
    c.post("/setup/bing-add", bing_api_key=k1)
    check("first added key becomes the primary", manifest()["bing"] == [{"id": "primary", "label": "Bing 1", "file": "bing_api_key"}] and read("bing_api_key") == k1, manifest())
    _, h, _ = c.post("/setup/bing-add", bing_api_key=k2, label="  Client\t<b>X</b>\u202e\x00  ")
    check("second key stored apart, label cleaned", manifest()["bing"][1] == {"id": b2, "label": "Client <b>X</b>", "file": f"bing_keys/{b2}"} and read("bing_keys", b2) == k2 and read("bing_api_key") == k1, manifest())
    check("additional Bing key: 0600 in a 0700 dir", mode(path("bing_keys", b2)) == 0o600 and mode(path("bing_keys")) == 0o700)
    _, _, body = c.req("GET", "/setup")
    check("labels escaped, keys never shown in full", "&lt;b&gt;X" in body and "<b>X</b>" not in body and k1 not in body and k2 not in body and k2[-4:] in body)
    check("manifest contains no secret", not any(x in read("accounts.json") for x in (k1, k2, CLIENT_SECRET, "1//")))
    c.post("/setup/bing-add", bing_api_key=k2)
    c.post("/setup/bing-add", bing_api_key=k1)
    check("known keys are not duplicated, labels kept", labels("bing") == ["Bing 1", "Client <b>X</b>"] and os.listdir(path("bing_keys")) == [b2], manifest())
    c.post("/setup/bing-add", bing_api_key=k3)
    check("default label", labels("bing") == ["Bing 1", "Client <b>X</b>", "Bing 2"], manifest())
    c.post("/setup/bing-add", bing_api_key=k3, label="cLIENT <B>x</b>")
    c.post("/setup/bing", id=b2, label=OWNER.upper())
    check("labels unique across Google and Bing, ignoring case", labels("bing") == ["Bing 1", OWNER.upper() + " (2)", "cLIENT <B>x</b> (2)"], manifest())
    c.post("/setup/bing", id=b2, label="é" * 200)
    check("label length bounded", labels("bing")[1] == "é" * 40, manifest())
    _, h, _ = c.post("/setup/bing-add", bing_api_key=k3, label=f"key {k3}")
    check("a key pasted as its own label is refused", c.flash(h)[1] and k3 not in h["Location"] and k3 not in read("setup.json") and k3 not in read("accounts.json"))
    _, h, _ = c.post("/setup/bing", id=b2, label=" ")
    check("renaming to an empty label refused", c.flash(h)[1] and labels("bing")[1] == "é" * 40, c.flash(h))
    c.post("/setup/bing", label="Main site", bing_api_key="")
    check("primary renamed without typing the key again", labels("bing")[0] == "Main site" and read("bing_api_key") == k1, manifest())
    k4 = "FOURTHKEY0123456789ABCD"
    c.post("/setup/bing", bing_api_key=k4)
    check("plain save replaces the primary key only", read("bing_api_key") == k4 and len(manifest()["bing"]) == 3 and labels("bing")[0] == "Main site", manifest())
    c.post("/setup/bing", bing_api_key=k2)
    check("plain save of an additional key moves it, no duplicate", read("bing_api_key") == k2 and [a["id"] for a in manifest()["bing"]] == ["primary", short_id(k3)] and not os.path.exists(path("bing_keys", b2)), manifest())
    c.post("/setup/bing-add", bing_api_key=k1, label="Client Y")
    b1, state = short_id(k1), {f: read(f) for f in ("setup.json", ".version", "accounts.json")}
    for bad in ("../bing_api_key", f"../bing_keys/{b1}", "../setup.json", "primary", "", "0" * 12):
        _, h, _ = c.post("/setup/bing", id=bad, delete="1")
        check(f"bing deletion refuses id {bad!r}", c.flash(h)[1] and all(read(f) == v for f, v in state.items()) and os.path.exists(path("bing_api_key")), c.flash(h))
    c.post("/setup/bing", id=short_id(k3), delete="1")
    check("additional Bing key deleted alone", [a["id"] for a in manifest()["bing"]] == ["primary", b1] and os.listdir(path("bing_keys")) == [b1], manifest())
    c.post("/setup/bing", delete="1")
    check("legacy delete=1 removes the primary only", not os.path.exists(path("bing_api_key")) and [a["id"] for a in manifest()["bing"]] == [b1], manifest())
    c.post("/setup/bing", bing_api_key=k4)


def test_security(env):
    """Attacks by another subdomain of the same domain, or by a colleague let in by Access."""
    proc = None
    colleague = "colleague@example.com"
    logs = []

    def launch():
        nonlocal proc
        if proc:
            stop()
        data, port = tempfile.mkdtemp(prefix="seo-sec-"), free_port()
        proc = start_app(dict(env, DATA_DIR=data, SETUP_CLIENT_TIMEOUT="2"), port)
        c = Client(port)
        c.post("/setup/google-client", client_id=CLIENT_ID, client_secret=CLIENT_SECRET)
        return c, lambda *parts: os.path.join(data, *parts)

    def stop():
        proc.kill()
        logs.append(proc.communicate()[1])

    def read(path):
        with open(path, encoding="utf-8") as fh:
            return fh.read()

    def authorize(c, path="/setup/login", **code):
        """Starts a login, returns the callback URL that Google would redirect to."""
        _, h, _ = c.req("GET", path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(h["Location"]).query).items()}
        code_id = "4/code-" + secrets.token_hex(6)
        Mock.codes[code_id] = {"challenge": q["code_challenge"], "redirect_uri": q["redirect_uri"], **code}
        return "/setup/callback?" + urllib.parse.urlencode({"state": q["state"], "code": code_id})

    def hold(c, path, **form):
        """Sends a POST without the last byte of its body; the returned function completes it."""
        body = urllib.parse.urlencode({"csrf": c.csrf(), **form}).encode()
        s = socket.create_connection(("127.0.0.1", c.port), timeout=10)
        s.sendall(f"POST {path} HTTP/1.1\r\nHost: localhost\r\nCf-Access-Jwt-Assertion: {mint(KEY, c.email)}\r\n"
                  f"Cookie: setup_csrf={c.csrf()}\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body[:-1])

        def finish():
            s.sendall(body[-1:])
            return s.recv(4096).split(b"\r\n")[0].decode()
        finish.socket = s
        return finish

    try:
        # --- CSRF: cookies planted by a sibling subdomain (Domain=example.com)
        c, path = launch()
        c.login()
        cred = path("google", "authorized_user.json")
        forged = {"csrf": "A" * 32}
        for site in ("same-site", "cross-site", "none"):
            st, _, _ = c.req("POST", "/setup/google-disconnect", {"csrf": c.csrf()}, Sec_Fetch_Site=site)
            check(f"POST with Sec-Fetch-Site: {site} refused even with a valid CSRF token", st == 403 and os.path.exists(cred), st)
        c.req("POST", "/setup/google-disconnect", forged, Cookie=f"setup_csrf={c.csrf()}; setup_csrf={'A' * 32}")
        check("second CSRF cookie refused (http)", os.path.exists(cred))
        web = Client(c.port, host="seo.example.com")
        _, h, _ = web.req("GET", "/setup")
        check("https: CSRF cookie is __Host-, Secure, Path=/, no Domain", h["Set-Cookie"].startswith("__Host-setup_csrf=") and "; Path=/;" in h["Set-Cookie"]
              and "; Secure" in h["Set-Cookie"] and "Domain" not in h["Set-Cookie"], h["Set-Cookie"])
        real = web.jar["__Host-setup_csrf"]
        for name, planted in (("without the prefix", "setup_csrf={}"), ("smuggled in another cookie", "a=1 __Host-setup_csrf={}"),
                              ("quoted", 'a="1" __Host-setup_csrf={}'), ("duplicated", "__Host-setup_csrf={}")):
            planted = planted.format("A" * 32)
            for jar in (planted, f"__Host-setup_csrf={real}; {planted}", f"{planted}; __Host-setup_csrf={real}"):
                if jar != "__Host-setup_csrf=" + "A" * 32:  # a browser never accepts that one from a sibling
                    web.req("POST", "/setup/google-disconnect", forged, Cookie=jar)
            check(f"https: planted CSRF cookie refused ({name})", os.path.exists(cred))
        _, h, _ = c.req("GET", "/setup", Cookie='setup_csrf="a\\015\\012X-Injected: 1"')
        check("CSRF cookie value cannot inject a header", h.get("X-Injected") is None and "X-Injected" not in h["Set-Cookie"], h["Set-Cookie"])
        st, _, _ = c.req("POST", "/setup/google-disconnect", {"csrf": "é"})
        check("non-ASCII CSRF token refused cleanly", st == 303 and os.path.exists(cred), st)
        old = read(cred)
        callback = authorize(web, email=OWNER)
        state = urllib.parse.parse_qs(callback.split("?")[1])["state"][0]
        check("https: OAuth state cookie is __Host-", web.jar.get("__Host-setup_oauth") == state, web.jar)
        other = Client(c.port, host="seo.example.com")
        for planted in (f"setup_oauth={state}", f"a=1 __Host-setup_oauth={state}"):
            _, h, _ = other.req("GET", callback, Cookie=planted)
            callback = authorize(web, email=OWNER)
            state = urllib.parse.parse_qs(callback.split("?")[1])["state"][0]
            check(f"https: planted OAuth state cookie refused ({planted.split('=')[0]})", c.flash(h)[1] and read(cred) == old, c.flash(h))
        _, h, _ = web.req("GET", callback)
        check("https: login works with the __Host- cookies", not web.flash(h)[1] and read(cred) != old and "__Host-setup_oauth" not in web.jar, web.flash(h))
        _, h, _ = web.req("POST", "/setup/bing", {"csrf": web.jar["__Host-setup_csrf"], "bing_api_key": GOOD_BING_KEY}, Sec_Fetch_Site="same-origin")
        check("https: same-origin form accepted", not web.flash(h)[1] and os.path.exists(path("bing_api_key")), web.flash(h))

        # --- Revocation answers that cannot be parsed
        for name, answer in (("200 with a text body", (200, b"OK")), ("400 with a JSON list", (400, [])), ("invalid UTF-8", (200, b"\xff\xfe"))):
            c.add("client@example.net")
            extra = path("google", "accounts", f"{short_id('client@example.net')}.json")
            linked = os.path.exists(extra)
            Mock.revoke_response = answer
            try:
                st, h, _ = c.post("/setup/google-disconnect", id=short_id("client@example.net"))
            except http.client.HTTPException as exc:
                st = repr(exc)
            Mock.revoke_response = (200, {})
            check(f"disconnect deletes the credential when Google answers {name}", linked and st == 303 and not os.path.exists(extra) and "client@" not in read(path("accounts.json")), st)

        # --- API key typed in the label field
        hexkey, longkey = "0123456789abcdef0123456789ABCDEF", "Zz" * 11 + "42"
        files = ("setup.json", "accounts.json", ".version", "bing_api_key")
        c.post("/setup/bing-add", bing_api_key="SECONDKEY0123456789ABCD", label="Client X")
        b2 = short_id("SECONDKEY0123456789ABCD")
        before = [read(path(f)) for f in files]
        spaced = " ".join(hexkey[i:i + 8] for i in range(0, 32, 8))
        for label in (hexkey, longkey, "abcdefghijklmnopqrstuvwxyz", f"Client {hexkey}", f"key:{longkey}", spaced, hexkey[:9] + "\u200b" + hexkey[9:], "SECONDKEY0123456789ABCD"):
            for url, form in (("/setup/bing", {"bing_api_key": ""}), ("/setup/bing", {"id": b2}), ("/setup/bing", {"bing_api_key": "OTHERKEY0123456789"}), ("/setup/bing-add", {"bing_api_key": "OTHERKEY0123456789"})):
                _, h, _ = c.post(url, label=label, **form)
                where = urllib.parse.unquote_plus(h["Location"])
                if not c.flash(h)[1] or label in where or [read(path(f)) for f in files] != before:
                    break
            else:
                continue
            check(f"label that looks like a key refused: {label!r} on {url} {form}", False, where)
            break
        else:
            check("labels that look like a key refused everywhere, nothing written, value not echoed", True)
        _, h, _ = c.post("/setup/bing", id=b2, label="ladbrokegrovedungeonsuite-example.com")
        check("long domain name accepted as label", not c.flash(h)[1] and "ladbrokegrovedungeonsuite" in read(path("accounts.json")), c.flash(h))

        # --- Ownership taken while a request is in progress
        writers = (("OAuth client", "/setup/google-client", {"client_id": "evil-1.apps.googleusercontent.com", "client_secret": "evil"}),
                   ("Google disconnect", "/setup/google-disconnect", {}),
                   ("Bing key", "/setup/bing", {"bing_api_key": "EVILKEY0123456789"}), ("Bing deletion", "/setup/bing", {"delete": "1"}),
                   ("Bing addition", "/setup/bing-add", {"bing_api_key": "EVILKEY0123456789"}),
                   ("Bing label", "/setup/bing", {"id": b2, "label": "evil"}),
                   ("Google Ads", "/setup/google-ads", {"max_daily_budget": "99999"}), ("Google Ads deactivation", "/setup/google-ads-disable", {}))
        for name, url, form in writers:
            c, path = launch()
            finish = hold(Client(c.port, email=colleague), url, **form)
            time.sleep(0.2)
            c.login()
            c.post("/setup/bing", bing_api_key=GOOD_BING_KEY)
            before = [read(path(f)) for f in files]
            status = finish()
            time.sleep(0.2)
            check(f"held POST refused once another owner is linked ({name})", " 403 " in status and [read(path(f)) for f in files] == before
                  and os.path.exists(path("google", "authorized_user.json")), status)

        # Same, once past the access check: each request waits for the write lock, held by a slow
        # revocation, and the owner appears in setup.json before the lock is released.
        c, path = launch()
        rivals = [(name, url, form, Client(c.port, email=colleague)) for name, url, form in writers]
        for *_, rival in rivals:
            rival.csrf()
        os.makedirs(path("google"), exist_ok=True)
        with open(path("google", "authorized_user.json"), "w") as fh:
            json.dump({"refresh_token": "1//refresh-leftover"}, fh)
        Mock.revoke_delay, answers = 1.5, {}
        threads = [threading.Thread(target=c.post, args=("/setup/google-disconnect",))]
        threads += [threading.Thread(target=lambda n=n, u=u, f=f, r=r: answers.update({n: r.post(u, **f)[0]})) for n, u, f, r in rivals]
        for i, thread in enumerate(threads):
            thread.start()
            time.sleep(0.5 if i == 0 else 0.05)
        waiting = not answers
        cfg = dict(json.loads(read(path("setup.json"))), google_account=OWNER)
        with open(path("setup.json"), "w") as fh:
            json.dump(cfg, fh)
        for thread in threads:
            thread.join()
        Mock.revoke_delay = 0
        check("ownership checked again under the write lock, by every action", waiting and answers == {n: 403 for n, *_ in writers}
              and json.loads(read(path("setup.json"))) == cfg and not os.path.exists(path("bing_api_key")) and not os.path.exists(path("google_ads.json")), answers)

        c, path = launch()
        rival = Client(c.port, email=colleague)
        callback, answers = authorize(rival, email=colleague, delay=1), []
        slow = threading.Thread(target=lambda: answers.append(rival.req("GET", callback)))
        slow.start()
        time.sleep(0.3)
        c.login()
        owner_files, before = [read(path(f)) for f in files[:3]], len(Mock.revoked)
        slow.join()
        check("slow first login cannot replace the owner linked meanwhile, its token is revoked", answers[0][0] == 403 and len(Mock.revoked) == before + 1
              and [read(path(f)) for f in files[:3]] == owner_files and json.loads(read(path("setup.json")))["google_account"] == OWNER, answers[0][0])

        c, path = launch()
        rival = Client(c.port, email=colleague)
        callback, answers = authorize(rival, email=OWNER, delay=1), []
        slow = threading.Thread(target=lambda: answers.append(rival.req("GET", callback)))
        slow.start()
        time.sleep(0.3)
        c.login()
        before = len(Mock.revoked)
        slow.join()
        check("refused token of an account linked meanwhile is not revoked (it would cut the link)", answers[0][0] == 403 and len(Mock.revoked) == before, (answers[0][0], Mock.revoked[before:]))

        c, path = launch()
        rival = Client(c.port, email=colleague)
        callback = authorize(rival, email=OWNER)
        c.jar["setup_oauth"] = rival.jar["setup_oauth"]
        _, h, _ = c.req("GET", callback)
        check("OAuth state started by another Access identity refused", c.flash(h)[1] and not os.path.exists(path("google", "authorized_user.json")), c.flash(h))

        # --- Slow clients (SETUP_CLIENT_TIMEOUT=2)
        finish = hold(c, "/setup/bing", bing_api_key=GOOD_BING_KEY)
        started = time.monotonic()
        closed = finish.socket.recv(100) == b""
        check("connection closed when the body never arrives", closed and time.monotonic() - started < 5, time.monotonic() - started)
        cut = hold(c, "/setup/bing", bing_api_key=GOOD_BING_KEY, padding="x" * 100).socket
        cut.shutdown(socket.SHUT_WR)
        cut.recv(4096)
        s = socket.create_connection(("127.0.0.1", c.port), timeout=10)
        s.sendall(b"POST /setup/bing HTTP/1.1\r\nHost: localhost\r\nContent-Length: 1000\r\n\r\n")
        started = time.monotonic()
        try:
            while time.monotonic() - started < 8:
                s.sendall(b"x")
                time.sleep(0.3)
        except OSError:
            pass
        check("connection closed when the body trickles in", time.monotonic() - started < 5, time.monotonic() - started)
        time.sleep(0.2)
        check("truncated body changes nothing", not os.path.exists(path("bing_api_key")))
    finally:
        if proc:
            stop()
    text = "".join(logs)
    check("no key in the logs, no unhandled error", "Traceback" not in text and not any(k in text for k in (hexkey, longkey, GOOD_BING_KEY)), text[-1500:])


def test_tunnel_routes(env, port):
    """Missing tunnel routes added with an API token that is used once and never stored."""
    data = tempfile.mkdtemp(prefix="seo-tunnel-")
    proc = start_app(dict(env, DATA_DIR=data), port)
    host, access = "seo.example.com", {"access": {"required": True, "teamName": "e2e", "audTag": ["x"]}}
    gate = lambda name: {"hostname": host, "path": f"^/{name}/", "service": "http://gate:8080", "originRequest": access}  # noqa: E731
    setup_rule = {"hostname": host, "path": "^/setup", "service": "http://setup:8080"}
    other, last = {"hostname": "blog.example.com", "service": "http://blog:80"}, {"service": "http_status:404"}

    def run(ingress, token=CF_TOKEN, source="cloudflare", put_status=200, client=None):
        Mock.tunnel = {"source": source, "version": 3, "config": {"ingress": ingress, "warp-routing": {"enabled": True}, "originRequest": {"connectTimeout": 9}}}
        Mock.tunnel_puts, Mock.tunnel_put_status = [], put_status
        _, h, _ = (client or c).post("/setup/tunnel-routes", cloudflare_token=token)
        return (client or c).flash(h)

    try:
        c = Client(port, host=host)
        page = c.req("GET", "/setup")[2]
        check("tunnel: page offers the button and the manual way", "/setup/tunnel-routes" in page and "^/google-ads/" in page and "http://gate:8080" in page)
        msg, err = run([setup_rule, gate("gsc-bing"), gate("ga4"), other, last])
        sent = Mock.tunnel_puts[0]["config"] if Mock.tunnel_puts else {}
        check("tunnel: only the missing route is added, with the same Access protection, the rest untouched", not err and len(Mock.tunnel_puts) == 1 and sent == {
            "ingress": [setup_rule, gate("gsc-bing"), gate("ga4"), other, gate("google-ads"), last], "warp-routing": {"enabled": True}, "originRequest": {"connectTimeout": 9}}, (msg, sent))
        files = "".join(open(os.path.join(root, f), encoding="utf-8").read() for root, _, names in os.walk(data) for f in names)
        check("tunnel: neither the API token nor the tunnel token is stored or shown", CF_TOKEN not in files + msg + c.req("GET", "/setup")[2] and "TUNNELSECRET" not in files + page and TUNNEL_TOKEN not in files + page)
        check("tunnel: page says the routes are in place", "Routes en place" in c.req("GET", "/setup")[2])
        msg, err = run(Mock.tunnel["config"]["ingress"])
        check("tunnel: nothing sent when nothing is missing", not err and not Mock.tunnel_puts and "Aucune route" in msg, msg)

        everything = {"hostname": host, "service": "http://setup:8080"}
        run([gate("gsc-bing"), gate("ga4"), everything, last])
        check("tunnel: route placed before one that would catch it", Mock.tunnel["config"]["ingress"][2:4] == [gate("google-ads"), everything], Mock.tunnel)
        run([gate("gsc-bing"), gate("ga4"), {"hostname": "*.example.com", "service": "http://x"}, last])
        check("tunnel: same before a wildcard host", Mock.tunnel["config"]["ingress"][2] == gate("google-ads"), Mock.tunnel)
        outside = [{**setup_rule, "service": "http://localhost:8019"}, {"hostname": host, "path": "^/(gsc-bing|ga4)/", "service": "http://localhost:8021", "originRequest": access},
                   {"hostname": host, "service": "http_status:404"}, last]
        msg, err = run(outside)
        check("tunnel: cloudflared outside the stack: same address as the existing connectors", not err and Mock.tunnel["config"]["ingress"] == [
            *outside[:2], {**gate("google-ads"), "service": "http://localhost:8021"}, *outside[2:]] and "ailleurs" not in msg and "autre service" not in msg, (msg, Mock.tunnel))
        run([outside[0], {**outside[1], "path": "^/(gsc-bing|ga4|google-ads)/"}, *outside[2:]])
        check("tunnel: one route for all connectors is recognised", not Mock.tunnel_puts)
        custom = {"hostname": host, "path": "/google-ads", "service": "http://mine:9"}
        msg, err = run([gate("gsc-bing"), gate("ga4"), custom, last])
        check("tunnel: a route the owner sent elsewhere is left alone and reported", not err and not Mock.tunnel_puts and "^/google-ads/" in msg, msg)

        for name, args in {"other tunnel": ([other, last],), "wrong API token": ([setup_rule, last], "x" * 40), "not a token": ([setup_rule, last], "a b\r\nX: y"),
                           "locally managed tunnel": ([setup_rule, last], CF_TOKEN, "local"), "no configuration": (None,)}.items():
            msg, err = run(*args)
            check(f"tunnel: {name} refused, nothing sent", err and not Mock.tunnel_puts and "Rien n'a été modifié" in msg, msg)
        msg, err = run([setup_rule, last], put_status=500)
        check("tunnel: unconfirmed change is not reported as done", err and "pas confirmé" in msg, msg)

        c.jar.clear()
        Mock.tunnel_puts = []
        for name, kw, form in (("bad CSRF token", {}, {"csrf": "wrong"}), ("another site", {"Sec_Fetch_Site": "cross-site"}, {"csrf": c.csrf()})):
            c.req("POST", "/setup/tunnel-routes", {**form, "cloudflare_token": CF_TOKEN}, **kw)
            check(f"tunnel: {name} refused", not Mock.tunnel_puts)
    finally:
        proc.terminate()
        _, logs = proc.communicate(timeout=5)
    check("tunnel: tokens never logged", CF_TOKEN not in logs and "TUNNELSECRET" not in logs and TUNNEL_TOKEN not in logs)

    proc = start_app(dict(env, DATA_DIR=data, CLOUDFLARE_TUNNEL_TOKEN="dummy"), port)
    try:
        c = Client(port, host=host)
        page = c.req("GET", "/setup")[2]
        _, h, _ = c.post("/setup/tunnel-routes", cloudflare_token=CF_TOKEN)
        check("tunnel: unreadable tunnel token leaves the manual way only", "/setup/tunnel-routes" not in page and "^/google-ads/" in page and c.flash(h)[1])
    finally:
        proc.terminate()
        proc.communicate(timeout=5)


def test_google_ads(env, port):
    """Google Ads option: off by default, then enabled, changed, disabled, and dropped with the owner."""
    data = tempfile.mkdtemp(prefix="seo-ads-")
    proc = start_app(dict(env, DATA_DIR=data), port)
    files = ("setup.json", "google_ads.json", ".version")
    ads_file = os.path.join(data, "google_ads.json")
    connector, full_scope = "/google-ads/mcp", f"openid email {GSC} {GA} {ADS}"
    to_enable = "<h3>Google Ads</h3><div class=\"state\"><span class='warn'>activez d'abord Google Ads"  # connector listed, but not usable yet
    client = "client@example.net"

    def read(name):
        with open(os.path.join(data, name), encoding="utf-8") as fh:
            return fh.read()

    def state():
        return [read(f) if os.path.exists(os.path.join(data, f)) else None for f in files]

    def home():
        return c.req("GET", "/setup")[2]

    def card():
        return home().split("4. Google Ads", 1)[1].split("5. Connecteurs", 1)[0]

    try:
        c = Client(port)
        c.post("/setup/google-client", client_id=CLIENT_ID, client_secret=CLIENT_SECRET)
        before = state()
        _, h, _ = c.post("/setup/google-ads", max_daily_budget="50")
        check("ads: refused before the owner is linked, not offered", c.flash(h)[1] and state() == before and "/setup/google-ads" not in home(), c.flash(h))

        # --- Disabled by default
        q, _ = c.login()
        q2, _ = c.add(client)
        body = home()
        check("ads: scope not requested by default", {*q["scope"].split()} == {*q2["scope"].split()} == {"openid", "email", GSC, GA}, (q["scope"], q2["scope"]))
        check("ads: disabled by default, no file, no key, connector listed as to be enabled", not os.path.exists(ads_file) and "google_ads" not in json.loads(read("setup.json")) and to_enable in body)
        check("ads: card offers to enable, default maximum 50", "Activer Google Ads" in body and 'value="50"' in card() and "google-ads-disable" not in body and "5. Connecteurs Claude" in body)

        # --- Refused requests
        before = state()
        for url in ("/setup/google-ads", "/setup/google-ads-disable"):
            _, h, _ = c.post(url, max_daily_budget="70", csrf="wrong")
            check(f"ads: {url} with bad CSRF token refused", c.flash(h)[1] and state() == before, c.flash(h))
            st, _, _ = c.req("POST", url, {"csrf": c.csrf(), "max_daily_budget": "70"}, Sec_Fetch_Site="cross-site")
            check(f"ads: {url} from another site refused", st == 403 and state() == before, st)
            st, _, _ = Client(port, email=client).req("POST", url, {"csrf": "x", "max_daily_budget": "70"})
            check(f"ads: {url} refused to another Access identity", st == 403 and state() == before, st)
            st, _, _ = c.req("GET", url)
            check(f"ads: {url} is POST only", st == 404 and state() == before, st)

        # --- Enable
        _, h, _ = c.post("/setup/google-ads", max_daily_budget="50")
        msg, err = c.flash(h)
        check("ads: enabled, asks to reconnect", not err and "Reconnecter" in msg, msg)
        check("ads: file holds only the maximum, mode 0600", json.loads(read("google_ads.json")) == {"max_daily_budget": 50} and mode(ads_file) == 0o600, read("google_ads.json"))
        check("ads: setup.json updated, restart signalled", json.loads(read("setup.json"))["google_ads"] == {"max_daily_budget": 50} and read(".version") != before[2])
        body, text = home(), card()
        check("ads: connector URL and tunnel route shown", to_enable not in body and f"http://127.0.0.1:{port}{connector}" in body and "^/google-ads/" in body and "http://gate:8080" in body)
        check("ads: missing permission flagged for the primary, neutral for the additional account",
              text.count("autorisation Google Ads manquante") == 1 and text.count("sans autorisation Google Ads") == 1 and text.count("class='warn'") == 1, text)
        check("ads: other scope warnings unchanged", "manquantes" not in body)

        # --- Scope requested, then granted
        q, _ = c.login()
        check("ads: scope requested on login", q["scope"].split() == ["openid", "email", GSC, GA, ADS], q["scope"])
        check("ads: still flagged when the box was left unticked", "autorisation Google Ads manquante" in card())
        Mock.scope = full_scope
        c.login()
        text = card()
        check("ads: no warning once granted", "class='warn'" not in text and text.count("autorisation Google Ads accordée") == 1 and text.count("sans autorisation Google Ads") == 1, text)
        q, _ = c.add(client, email=client)
        text = card()
        check("ads: scope requested on google-add", ADS in q["scope"].split(), q["scope"])
        check("ads: granted for both accounts", text.count("autorisation Google Ads accordée") == 2 and "sans autorisation" not in text, text)

        # --- Maximum
        for raw, stored in (("120", "120"), ("49,99", "49.99"), ("49.5", "49.5"), (" 75,00 ", "75"), ("1", "1"), ("100000", "100000"), ("100000.00", "100000")):
            before = read(".version")
            _, h, _ = c.post("/setup/google-ads", max_daily_budget=raw)
            check(f"ads: maximum {raw!r} accepted", not c.flash(h)[1] and read("google_ads.json") == f'{{"max_daily_budget": {stored}}}'
                  and json.loads(read("setup.json"))["google_ads"] == json.loads(read("google_ads.json")) and read(".version") != before, read("google_ads.json"))
        c.post("/setup/google-ads", max_daily_budget="49,5")
        check("ads: current maximum shown", "<b>49,50</b>" in card() and 'value="49,50"' in card(), card())
        before = state()
        for kind, values in (("empty", ("", " ")), ("not a number", ("abc", "<b>5</b>", "5 €", "0x10", "\uff15\uff10")), ("NaN or infinite", ("NaN", "nan", "inf", "Infinity", "-inf")),
                             ("exponent", ("1e3", "1E3", "5e-1")), ("signed", ("-5", "+5")), ("too low", ("0", "0,99", "0.00")), ("too high", ("100000,01", "100001", "9" * 400)),
                             ("too many decimals", ("10.123", "10,000")), ("bad separators", ("1,000.50", "1 000", "10.", ".5", "1.2.3", "1_000"))):
            answers = {v: c.flash(c.post("/setup/google-ads", max_daily_budget=v)[1]) for v in values}
            check(f"ads: maximum refused, nothing changed ({kind})", all(err for _, err in answers.values()) and state() == before, answers)
        _, h, _ = c.post("/setup/google-ads")
        check("ads: maximum refused, nothing changed (field missing)", c.flash(h)[1] and state() == before, c.flash(h))

        # --- Other settings leave it alone; primary disconnected: owner unchanged, option kept
        c.post("/setup/bing", bing_api_key=GOOD_BING_KEY)
        c.post("/setup/google-disconnect")
        check("ads: kept, and can still be disabled, while the owner's account is disconnected", json.loads(read("google_ads.json")) == {"max_daily_budget": 49.5} and "4. Google Ads" in home())
        q, _ = c.login()
        check("ads: kept when the same owner reconnects", ADS in q["scope"].split() and json.loads(read("google_ads.json")) == {"max_daily_budget": 49.5}, q["scope"])

        # --- Disable
        before = read(".version")
        _, h, _ = c.post("/setup/google-ads-disable")
        check("ads: disabling removes the file and the key, restart signalled", not c.flash(h)[1] and not os.path.exists(ads_file) and "google_ads" not in json.loads(read("setup.json")) and read(".version") != before, c.flash(h))
        Mock.scope = f"openid email {GSC} {GA}"
        q, _ = c.login()
        check("ads: scope gone and connector to be enabled again once disabled", ADS not in q["scope"].split() and to_enable in home() and "Activer Google Ads" in home(), q["scope"])

        # --- Owner reset (google_account removed from setup.json): the next owner opts in again
        c.post("/setup/google-ads", max_daily_budget="80")
        cfg = json.loads(read("setup.json"))
        cfg.pop("google_account")
        with open(os.path.join(data, "setup.json"), "w") as fh:
            json.dump(cfg, fh)
        c, Mock.email = Client(port, email="new@example.com"), "new@example.com"
        q, (_, h, _) = c.login()
        check("ads: owner reset removes the file and the key, scope not requested from the new owner", not c.flash(h)[1] and json.loads(read("setup.json"))["google_account"] == "new@example.com"
              and not os.path.exists(ads_file) and "google_ads" not in json.loads(read("setup.json")) and ADS not in q["scope"].split() and to_enable in home(), q["scope"])
    finally:
        Mock.email, Mock.scope = OWNER, f"openid email {GSC} {GA}"
        proc.kill()
        _, stderr = proc.communicate()
    check("ads: no unhandled error", "Traceback" not in stderr, stderr[-1500:])


def test_legacy(env, port):
    """Install made before accounts.json existed: nothing to migrate."""
    data = tempfile.mkdtemp(prefix="seo-legacy-")
    os.makedirs(os.path.join(data, "google"))
    cred = os.path.join(data, "google", "authorized_user.json")
    cfg = {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET, "google_account": OWNER, "granted_scopes": [GSC, GA], "connected_at": "2026-01-01 00:00 UTC"}
    for path, content in ((os.path.join(data, "setup.json"), json.dumps(cfg)), (cred, json.dumps({"refresh_token": "1//refresh-legacy"})),
                          (os.path.join(data, "bing_api_key"), GOOD_BING_KEY), (os.path.join(data, ".version"), "1\n")):
        with open(path, "w") as fh:
            fh.write(content)
    proc = start_app(dict(env, DATA_DIR=data), port)
    try:
        c = Client(port)
        st, _, body = c.req("GET", "/setup")
        check("legacy install: page renders with both accounts", st == 200 and OWNER in body and "enregistrée" in body and "manquantes" not in body, st)
        check("legacy install: reading writes nothing", not os.path.exists(os.path.join(data, "accounts.json")) and open(os.path.join(data, ".version")).read() == "1\n")
        _, (_, h, _) = c.add("client@example.net")
        manifest = json.load(open(os.path.join(data, "accounts.json")))
        check("legacy install: an account can be added", [a["label"] for a in manifest["google"]] == [OWNER, "client@example.net"]
              and manifest["bing"] == [{"id": "primary", "label": "Bing 1", "file": "bing_api_key"}], manifest)
        check("legacy install: primary files unchanged", json.load(open(cred))["refresh_token"] == "1//refresh-legacy" and open(os.path.join(data, "bing_api_key")).read() == GOOD_BING_KEY)
    finally:
        proc.kill()
        proc.communicate()


def main() -> int:
    mock_port, app_port = free_port(), free_port()
    mock = ThreadingHTTPServer(("127.0.0.1", mock_port), MockHandler)
    threading.Thread(target=mock.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{mock_port}"
    data = tempfile.mkdtemp(prefix="seo-data-")
    env = dict(os.environ, DATA_DIR=data, PORT=str(app_port),
               SETUP_GOOGLE_TOKEN_URL=f"{base}/token", SETUP_GOOGLE_REVOKE_URL=f"{base}/revoke",
               SETUP_GOOGLE_USERINFO_URL=f"{base}/userinfo", SETUP_GSC_SITES_URL=f"{base}/gsc",
               SETUP_GA_SUMMARIES_URL=f"{base}/ga", SETUP_BING_SITES_URL=f"{base}/bing?apikey=",
               SETUP_CLOUDFLARE_API=f"{base}/cf", CLOUDFLARE_TUNNEL_TOKEN=TUNNEL_TOKEN,
               ACCESS_TEAM_DOMAIN="e2e.cloudflareaccess.com", ACCESS_AUD=DEFAULT_AUD,
               ACCESS_CERTS_URL=f"{base}/certs")
    env.pop("SETUP_REQUIRE_ACCESS", None)
    proc = subprocess.Popen([sys.executable, APP], env=env, stderr=subprocess.PIPE, text=True)
    try:
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", app_port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        cred = os.path.join(data, "google", "authorized_user.json")
        version = os.path.join(data, ".version")
        c = Client(app_port)

        # --- Access guard / basics
        st, _, _ = Client(app_port, email=None).req("GET", "/setup")
        check("refuse request without Cloudflare Access header", st == 403, st)

        def status_with(headers):
            conn = http.client.HTTPConnection("127.0.0.1", app_port, timeout=10)
            conn.request("GET", "/setup", headers=headers)
            return conn.getresponse().status

        good = mint(KEY, OWNER)
        h64, p64, s64 = good.split(".")
        claims = json.loads(base64.urlsafe_b64decode(p64 + "=" * (-len(p64) % 4)))
        claims["email"] = "attacker@example.com"
        tampered = f"{h64}.{base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b'=').decode()}.{s64}"
        jwt_cases = [
            ("forged email header alone", {"Cf-Access-Authenticated-User-Email": OWNER}),
            ("JWT signed by another key", {"Cf-Access-Jwt-Assertion": mint(FOREIGN_KEY, OWNER)}),
            ("expired JWT", {"Cf-Access-Jwt-Assertion": mint(KEY, OWNER, exp=-120)}),
            ("JWT for another application (aud)", {"Cf-Access-Jwt-Assertion": mint(KEY, OWNER, aud="other-app")}),
            ("JWT from another team (iss)", {"Cf-Access-Jwt-Assertion": mint(KEY, OWNER, iss="https://evil.cloudflareaccess.com")}),
            ("unsigned JWT (alg none)", {"Cf-Access-Jwt-Assertion": mint(KEY, OWNER, alg="none")}),
            ("JWT with tampered payload", {"Cf-Access-Jwt-Assertion": tampered}),
            ("JWT with unknown key id", {"Cf-Access-Jwt-Assertion": mint(KEY, OWNER, kid="unknown")}),
            ("service token JWT (no email)", {"Cf-Access-Jwt-Assertion": mint(KEY, None)}),
            ("garbage JWT", {"Cf-Access-Jwt-Assertion": "not.a.jwt"}),
        ]
        for name, headers in jwt_cases:
            st = status_with(headers)
            check(f"refuse {name}", st == 403, st)
        check("accept valid Access JWT", status_with({"Cf-Access-Jwt-Assertion": good}) == 200)

        # Access not configured: everything refused (fail closed)
        bare_port = free_port()
        bare_env = {k: v for k, v in env.items() if not k.startswith("ACCESS_")}
        bare_env["PORT"] = str(bare_port)
        bare = subprocess.Popen([sys.executable, APP], env=bare_env, stderr=subprocess.DEVNULL)
        try:
            for _ in range(50):
                try:
                    socket.create_connection(("127.0.0.1", bare_port), timeout=0.2).close()
                    break
                except OSError:
                    time.sleep(0.1)
            conn = http.client.HTTPConnection("127.0.0.1", bare_port, timeout=10)
            conn.request("GET", "/setup", headers={"Cf-Access-Jwt-Assertion": good})
            check("without ACCESS_TEAM_DOMAIN/ACCESS_AUD everything is refused", conn.getresponse().status == 503)
        finally:
            bare.kill()
        st, _, body = Client(app_port, email=None).req("GET", "/setup/healthz")
        check("healthz open without Access (docker healthcheck)", st == 200 and body == "ok", st)
        st, h, body = c.req("GET", "/setup")
        check("home page renders", st == 200 and "/setup/callback" in body and "non connecté" in body, st)
        check("csrf cookie is HttpOnly SameSite=Strict", "HttpOnly" in h["Set-Cookie"] and "SameSite=Strict" in h["Set-Cookie"], h["Set-Cookie"])
        check("security headers present", "frame-ancestors 'none'" in h.get("Content-Security-Policy", "") and h.get("X-Frame-Options") == "DENY")
        st, h, body = c.req("GET", "/setup", None)
        conn = http.client.HTTPConnection("127.0.0.1", app_port)
        conn.request("GET", "/setup", headers={"Host": "evil.com/\"><script>", "Cf-Access-Jwt-Assertion": mint(KEY, OWNER)})
        r = conn.getresponse()
        check("invalid Host header rejected", r.status == 400, r.status)

        # --- CSRF
        st, h, _ = c.req("POST", "/setup/google-client", {"csrf": "wrong", "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET})
        msg, err = c.flash(h)
        check("POST with bad CSRF token refused", err and not os.path.exists(os.path.join(data, "setup.json")), msg)

        # --- Login before client configured
        st, h, _ = c.req("GET", "/setup/login")
        check("login refused before client configured", "err=" in h.get("Location", ""), h.get("Location"))
        st, h, _ = c.post("/setup/google-add")
        check("google-add refused before any owner is bound", c.flash(h)[1] and "accounts.google.com" not in h["Location"], h["Location"])

        # --- OAuth client
        st, h, _ = c.post("/setup/google-client", client_id="not-a-client", client_secret="x")
        check("invalid client_id rejected", c.flash(h)[1])
        st, h, _ = c.post("/setup/google-client", client_id=CLIENT_ID, client_secret="")
        check("client_secret required on first save", c.flash(h)[1])
        st, h, _ = c.post("/setup/google-client", client_id=CLIENT_ID, client_secret=CLIENT_SECRET)
        msg, err = c.flash(h)
        check("client saved (no reconnect hint on first save)", not err and "Reconnectez" not in msg, msg)
        cfg = json.load(open(os.path.join(data, "setup.json")))
        check("setup.json stores client, mode 0600", cfg["client_id"] == CLIENT_ID and mode(os.path.join(data, "setup.json")) == 0o600, oct(mode(os.path.join(data, "setup.json"))))
        st, h, _ = c.post("/setup/google-client", client_id=CLIENT_ID, client_secret="")
        check("empty secret keeps the stored one", not c.flash(h)[1] and json.load(open(os.path.join(data, "setup.json")))["client_secret"] == CLIENT_SECRET)

        st, h, _ = c.post("/setup/google-add")
        check("google-add refused before the primary account is linked", c.flash(h)[1] and "accounts.google.com" not in h["Location"], h["Location"])

        # --- Google login: authorization request
        st, h, _ = c.req("GET", "/setup/login")
        loc = urllib.parse.urlparse(h["Location"])
        q = {k: v[0] for k, v in urllib.parse.parse_qs(loc.query).items()}
        check("redirects to Google authorize endpoint", loc.netloc == "accounts.google.com", loc.netloc)
        check("requests offline access + consent", q.get("access_type") == "offline" and q.get("prompt") == "consent", q)
        check("requests exactly the read-only scopes", set(q["scope"].split()) == {"openid", "email", GSC, GA}, q["scope"])
        check("uses PKCE S256", q.get("code_challenge_method") == "S256" and len(q.get("code_challenge", "")) >= 43)
        check("redirect_uri is <host>/setup/callback", q["redirect_uri"] == f"http://127.0.0.1:{app_port}/setup/callback", q["redirect_uri"])
        check("login_hint = Access email", q.get("login_hint") == OWNER, q.get("login_hint"))
        check("oauth state cookie is SameSite=Lax (survives Google redirect)", "SameSite=Lax" in h["Set-Cookie"], h["Set-Cookie"])

        # --- Callback errors
        st, h, _ = c.req("GET", "/setup/callback?state=forged&code=x")
        check("callback with forged state refused", c.flash(h)[1] and not os.path.exists(cred))
        q, (st, h, _) = c.login()
        st2, h2, _ = c.req("GET", "/setup/callback?" + urllib.parse.urlencode({"state": q["state"], "code": "replay"}))
        check("state is single-use", c.flash(h2)[1], c.flash(h2))
        os.remove(cred)  # reset (the first login above succeeded)
        cfg = json.load(open(os.path.join(data, "setup.json")))
        cfg.pop("google_account", None)
        json.dump(cfg, open(os.path.join(data, "setup.json"), "w"))

        Mock.give_refresh = False
        q, (st, h, _) = c.login()
        check("missing refresh_token reported", c.flash(h)[1] and "refresh token" in c.flash(h)[0] and not os.path.exists(cred), c.flash(h))
        Mock.give_refresh = True

        Mock.email = "intruder@example.com"
        before = len(Mock.revoked)
        q, (st, h, _) = c.login()
        check("other Google account refused and token revoked", c.flash(h)[1] and not os.path.exists(cred) and len(Mock.revoked) == before + 1, c.flash(h))
        Mock.email = OWNER

        # --- Successful login
        v0 = open(version).read() if os.path.exists(version) else None
        q, (st, h, _) = c.login()
        msg, err = c.flash(h)
        check("login succeeds", not err and OWNER in msg, msg)
        check("connection report counts GSC + GA4 properties", "2 propriété(s)" in msg and "3 propriété(s) GA4" in msg, msg)
        au = json.load(open(cred))
        check("authorized_user file has the right shape", au["type"] == "authorized_user" and au["client_id"] == CLIENT_ID and au["client_secret"] == CLIENT_SECRET and au["refresh_token"].startswith("1//"), au.keys())
        check("credential file mode 0600, dir 0700", mode(cred) == 0o600 and mode(os.path.dirname(cred)) == 0o700, (oct(mode(cred)), oct(mode(os.path.dirname(cred)))))
        check("restart signal written (.version changed)", os.path.exists(version) and open(version).read() != v0)
        check("oauth cookie cleared after callback", "setup_oauth" not in c.jar, c.jar)
        st, _, body = c.req("GET", "/setup")
        check("home shows connected account", "connecté" in body and OWNER in body and "manquantes" not in body)
        _, page_headers, _ = c.req("GET", "/setup")
        check("Cloudflare told not to rewrite the page (email addresses stay readable)",
              "no-transform" in (page_headers.get("Cache-Control") or ""), page_headers.get("Cache-Control"))

        # google-auth must accept the file (same libs as analytics-mcp / search-console-mcp)
        try:
            from google.oauth2.credentials import Credentials  # type: ignore
            creds = Credentials.from_authorized_user_file(cred)
            check("google-auth parses authorized_user file", creds.refresh_token == au["refresh_token"])
        except ImportError:
            print("SKIP  google-auth not installed")

        # --- Account lock: another Access identity is now refused
        st, _, _ = Client(app_port, email="someone@else.com").req("GET", "/setup")
        check("other Access identity refused once owner is set", st == 403, st)
        st, _, _ = Client(app_port, email=OWNER.upper()).req("GET", "/setup")
        check("owner match is case-insensitive", st == 200, st)

        # --- Partial scopes
        Mock.scope = f"openid email {GSC}"
        q, (st, h, _) = c.login()
        st, _, body = c.req("GET", "/setup")
        check("missing analytics scope is flagged", "analytics.readonly" in body and "manquantes" in body)
        Mock.scope = f"openid email {GSC} {GA}"
        c.login()

        # --- Bing
        st, h, _ = c.post("/setup/bing", bing_api_key="bad key!")
        check("malformed Bing key rejected", c.flash(h)[1] and not os.path.exists(os.path.join(data, "bing_api_key")))
        v1 = open(version).read()
        st, h, _ = c.post("/setup/bing", bing_api_key="WRONGKEY0123456789")
        check("invalid Bing key stored but API error reported", "InvalidApiKey" in c.flash(h)[0], c.flash(h))
        st, h, _ = c.post("/setup/bing", bing_api_key=GOOD_BING_KEY)
        bing = os.path.join(data, "bing_api_key")
        check("valid Bing key verified against API", "1 site(s)" in c.flash(h)[0], c.flash(h))
        check("Bing key stored, mode 0600, restart signalled", open(bing).read() == GOOD_BING_KEY and mode(bing) == 0o600 and open(version).read() != v1)
        st, _, body = c.req("GET", "/setup")
        check("page never shows full secrets", GOOD_BING_KEY not in body and CLIENT_SECRET not in body and au["refresh_token"] not in body)
        st, h, _ = c.post("/setup/bing", delete="1")
        check("Bing key deletion", not os.path.exists(bing))

        # --- Several accounts
        test_accounts(c, data)
        extra_files = [os.path.join(data, "google", "accounts", f) for f in os.listdir(os.path.join(data, "google", "accounts"))]

        # --- Client change invalidates the token
        st, h, _ = c.post("/setup/google-client", client_id="999-other.apps.googleusercontent.com", client_secret="GOCSPX-other")
        check("changing OAuth client removes old token and asks to reconnect", "Reconnectez" in c.flash(h)[0] and not os.path.exists(cred), c.flash(h))
        manifest = json.load(open(os.path.join(data, "accounts.json")))
        check("changing OAuth client removes additional Google tokens too, Bing keys stay", len(extra_files) == 1 and not os.path.exists(extra_files[0])
              and manifest["google"] == [] and len(manifest["bing"]) == 2, manifest)
        st, _, body = c.req("GET", "/setup")
        check("additional account still listed, to reconnect", "two@example.net" in body and "à reconnecter" in body)
        json.dump(dict(json.load(open(os.path.join(data, "setup.json"))), client_id=CLIENT_ID, client_secret=CLIENT_SECRET), open(os.path.join(data, "setup.json"), "w"))
        c.login()

        c.add("two@example.net", email="two@example.net")
        check("additional account reconnected after the client change", [os.path.exists(f) for f in extra_files] == [True])

        # --- Disconnect
        refresh = json.load(open(cred))["refresh_token"]
        st, h, _ = c.post("/setup/google-disconnect")
        check("disconnect revokes and deletes token", refresh in Mock.revoked and not os.path.exists(cred), c.flash(h))

        test_tunnel_routes(env, free_port())
        test_google_ads(env, free_port())
        test_legacy(env, free_port())
        test_security(env)

        # --- Logs never contain the OAuth code or secrets
        proc.terminate()
        _, stderr = proc.communicate(timeout=5)
        check("logs contain no OAuth code / secrets", "4/code-" not in stderr and CLIENT_SECRET not in stderr and "refresh-" not in stderr, stderr[-500:])
    finally:
        if proc.poll() is None:
            proc.kill()
        mock.shutdown()

    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
