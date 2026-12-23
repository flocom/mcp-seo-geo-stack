"""Page /setup de mcp-seo-geo-stack.

- Saisie du client OAuth Google (type « Application Web ») et de la clé API Bing.
- Connexion Google dans le navigateur, via le tunnel : redirection vers
  https://<domaine>/setup/callback, un seul consentement pour
  webmasters.readonly + analytics.readonly.
- Écrit dans le volume /data un fichier « authorized_user » que lisent à la fois
  search-console-mcp (GOOGLE_APPLICATION_CREDENTIALS) et analytics-mcp
  (google.auth.default), puis incrémente /data/.version pour que les services
  MCP redémarrent et relisent les identifiants.
- Le propriétaire (compte Google = identité Cloudflare Access) peut ensuite lier
  d'autres comptes Google (google/accounts/<id>.json) et d'autres clés Bing
  (bing_keys/<id>). /data/accounts.json les liste, sans aucun secret.
- Option Google Ads, désactivée par défaut : une fois activée, la connexion Google
  demande aussi l'autorisation adwords, et /data/google_ads.json (non secret) donne
  le budget quotidien maximal par campagne. Ce fichier n'existe que si elle est activée.

Bibliothèque standard uniquement : aucune dépendance à maintenir.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import html
import http.client
import json
import os
import re
import secrets
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# access_jwt.py : copié à côté de app.py dans l'image, dans services/common/ dans le dépôt.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "common"))
import access_jwt  # noqa: E402

DATA_DIR = os.environ.get("DATA_DIR", "/data")
SETUP_FILE = os.path.join(DATA_DIR, "setup.json")
CRED_FILE = os.path.join(DATA_DIR, "google", "authorized_user.json")
BING_FILE = os.path.join(DATA_DIR, "bing_api_key")
GOOGLE_EXTRA_DIR = os.path.join(DATA_DIR, "google", "accounts")
BING_EXTRA_DIR = os.path.join(DATA_DIR, "bing_keys")
MANIFEST_FILE = os.path.join(DATA_DIR, "accounts.json")
ADS_FILE = os.path.join(DATA_DIR, "google_ads.json")
VERSION_FILE = os.path.join(DATA_DIR, ".version")

PORT = int(os.environ.get("PORT", "8080"))
# Refuse toute requête sans jeton Cloudflare Access valide (Cf-Access-Jwt-Assertion,
# signature vérifiée, voir services/common/access_jwt.py). Mettre à 0 uniquement pour un
# test local : l'adresse est alors lue, sans vérification, dans Cf-Access-Authenticated-User-Email.
REQUIRE_ACCESS = os.environ.get("SETUP_REQUIRE_ACCESS", "1") != "0"

SCOPE_GSC = "https://www.googleapis.com/auth/webmasters.readonly"
SCOPE_GA = "https://www.googleapis.com/auth/analytics.readonly"
SCOPE_ADS = "https://www.googleapis.com/auth/adwords"  # demandé seulement si Google Ads est activé
SCOPES = ["openid", "email", SCOPE_GSC, SCOPE_GA]

# Points de terminaison externes. Surchargeables par variable d'environnement
# uniquement pour les tests (faux Google : tests/test_setup_flow.py).
_E = os.environ.get
GOOGLE_AUTH_URL = _E("SETUP_GOOGLE_AUTH_URL", "https://accounts.google.com/o/oauth2/v2/auth")
GOOGLE_TOKEN_URL = _E("SETUP_GOOGLE_TOKEN_URL", "https://oauth2.googleapis.com/token")
GOOGLE_REVOKE_URL = _E("SETUP_GOOGLE_REVOKE_URL", "https://oauth2.googleapis.com/revoke")
GOOGLE_USERINFO_URL = _E("SETUP_GOOGLE_USERINFO_URL", "https://openidconnect.googleapis.com/v1/userinfo")
GSC_SITES_URL = _E("SETUP_GSC_SITES_URL", "https://www.googleapis.com/webmasters/v3/sites")
GA_SUMMARIES_URL = _E("SETUP_GA_SUMMARIES_URL", "https://analyticsadmin.googleapis.com/v1beta/accountSummaries?pageSize=200")
BING_SITES_URL = _E("SETUP_BING_SITES_URL", "https://ssl.bing.com/webmaster/api.svc/json/GetUserSites?apikey=")

HOST_RE = re.compile(r"^[A-Za-z0-9.-]+(:\d{1,5})?$")
CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9-]+\.apps\.googleusercontent\.com$")
BING_KEY_RE = re.compile(r"^[A-Za-z0-9]{16,128}$")
ID_RE = re.compile(r"[a-f0-9]{12}")  # toujours avec fullmatch : l'identifiant devient un nom de fichier
LABEL_MAX = 40
BUDGET_RE = re.compile(r"[0-9]{1,6}([.,][0-9]{1,2})?")
BUDGET_MIN, BUDGET_MAX, BUDGET_DEFAULT = 1, 100_000, 50
COOKIE_RE = re.compile(r"[A-Za-z0-9_-]{32}")  # secrets.token_urlsafe(24)
BODY_MAX = 16_384
CLIENT_TIMEOUT = float(os.environ.get("SETUP_CLIENT_TIMEOUT", "20"))  # s : client muet ou trop lent

os.umask(0o077)
_lock = threading.Lock()
# state OAuth -> (expiration, code_verifier, redirect_uri, ajout d'un compte supplémentaire, identité Access)
_pending: dict[str, tuple[float, str, str, bool, str]] = {}


class NotOwner(Exception):
    """L'instance appartient à un autre compte que celui de la requête."""


# --------------------------------------------------------------------------- #
# Stockage
# --------------------------------------------------------------------------- #
def _write_secret(path: str, content: str) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.tmp-{secrets.token_hex(4)}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.replace(tmp, path)


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def load_setup() -> dict:
    try:
        with open(SETUP_FILE, encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_setup(data: dict) -> None:
    _write_secret(SETUP_FILE, json.dumps(data, indent=2))


def bump_version() -> None:
    """Réécrit accounts.json et google_ads.json puis signale aux services MCP qu'ils doivent redémarrer.

    Ces fichiers sont lus au redémarrage : setup.json doit être enregistré avant l'appel.
    """
    write_manifest()
    write_ads()
    _write_secret(VERSION_FILE, f"{time.time_ns()}\n")


def bing_key(path: str = BING_FILE) -> str:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except FileNotFoundError:
        return ""


# --------------------------------------------------------------------------- #
# Comptes multiples
# --------------------------------------------------------------------------- #
def short_id(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:12]


def google_path(account_id: str) -> str:
    return os.path.join(GOOGLE_EXTRA_DIR, f"{account_id}.json")


def bing_path(account_id: str) -> str:
    return os.path.join(BING_EXTRA_DIR, account_id)


def _present(path: str) -> bool:
    try:
        return os.path.getsize(path) > 0
    except OSError:
        return False


def extras(cfg: dict, kind: str) -> list[dict]:
    """Comptes supplémentaires de setup.json (kind : google_accounts ou bing_keys)."""
    items = cfg.get(f"extra_{kind}") or []
    return [i for i in items if isinstance(i, dict) and ID_RE.fullmatch(str(i.get("id", "")))]


def find(items: list[dict], account_id: str) -> dict | None:
    return next((i for i in items if i["id"] == account_id), None)


def without(items: list[dict], account_id: str) -> list[dict]:
    return [i for i in items if i["id"] != account_id]


def printable(raw: str) -> str:
    """Une ligne, sans caractère de contrôle ou invisible."""
    text = "".join(" " if c.isspace() else c for c in unicodedata.normalize("NFKC", raw))
    return " ".join("".join(c for c in text if c.isprintable()).split())


def clean_label(raw: str) -> str:
    return printable(raw)[:LABEL_MAX].strip()


def label_is_secret(raw: str, key: str) -> bool:
    """Clé API collée dans le champ libellé, qui serait affichée et écrite en clair dans accounts.json.

    Un long nom de domaine sans chiffre (24 lettres ou plus, puis « .com ») reste accepté.
    """
    text = printable(raw)
    compact = re.sub(r"[^A-Za-z0-9]", "", text)
    known = [key, bing_key(), *(bing_key(bing_path(i["id"])) for i in extras(load_setup(), "bing_keys"))]
    return bool(
        re.fullmatch(r"[A-Za-z0-9]{24,}", text)
        or any(re.search(r"\d", token) for token in re.findall(r"[A-Za-z0-9]{24,}", text))
        or re.search(r"[0-9A-Fa-f]{32}", compact)
        or any(len(k) >= 16 and k in compact for k in known)
    )


def unique_label(label: str, taken: set[str]) -> str:
    out, n = label, 2
    while out.casefold() in taken:
        suffix = f" ({n})"
        out = label[: LABEL_MAX - len(suffix)].rstrip() + suffix
        n += 1
    return out


def accounts(cfg: dict) -> dict[str, list[dict]]:
    """Tous les comptes connus, principal en tête, libellés uniques (Google et Bing confondus)."""
    taken: set[str] = set()

    def entry(account_id: str, label: str, path: str, meta: dict) -> dict:
        label = unique_label(label, taken)
        taken.add(label.casefold())
        return {"id": account_id, "label": label, "file": os.path.relpath(path, DATA_DIR), "present": _present(path), "meta": meta}

    google = [entry("primary", cfg.get("google_account") or "Google 1", CRED_FILE, cfg)]
    google += [entry(i["id"], i.get("email") or i["id"], google_path(i["id"]), i) for i in extras(cfg, "google_accounts")]
    bing = [entry("primary", cfg.get("bing_label") or "Bing 1", BING_FILE, {})]
    bing += [entry(i["id"], i.get("label") or "Bing 2", bing_path(i["id"]), i) for i in extras(cfg, "bing_keys")]
    return {"google": google, "bing": bing}


def write_manifest() -> None:
    """accounts.json : comptes utilisables, SANS secret, lu par les services MCP à leur démarrage."""
    manifest = {
        kind: [{k: e[k] for k in ("id", "label", "file")} for e in entries if e["present"]]
        for kind, entries in accounts(load_setup()).items()
    }
    _write_secret(MANIFEST_FILE, json.dumps(manifest, indent=2, ensure_ascii=False))


def owner_linked(cfg: dict) -> bool:
    """Propriétaire connu et compte principal connecté : condition pour lier d'autres comptes."""
    return bool(cfg.get("google_account")) and _present(CRED_FILE)


# --------------------------------------------------------------------------- #
# Google Ads (facultatif)
# --------------------------------------------------------------------------- #
def parse_budget(raw: str) -> int | float | None:
    """Montant saisi, virgule ou point décimal ; None s'il est invalide ou hors limites."""
    raw = raw.strip()
    if not BUDGET_RE.fullmatch(raw):
        return None
    value = float(raw.replace(",", "."))
    if not BUDGET_MIN <= value <= BUDGET_MAX:
        return None
    return int(value) if value.is_integer() else value


def format_budget(value: int | float) -> str:
    return str(value) if isinstance(value, int) else f"{value:.2f}".replace(".", ",")


def ads_budget(cfg: dict) -> int | float | None:
    """Budget quotidien maximal ; None si Google Ads n'est pas activé (ou n'a plus de propriétaire)."""
    ads = cfg.get("google_ads")
    if not cfg.get("google_account") or not isinstance(ads, dict):
        return None
    return parse_budget(str(ads.get("max_daily_budget", "")))


def write_ads() -> None:
    """google_ads.json : présent seulement si Google Ads est activé, sans secret, lu par le service MCP."""
    budget = ads_budget(load_setup())
    if budget is None:
        _remove(ADS_FILE)
    else:
        _write_secret(ADS_FILE, json.dumps({"max_daily_budget": budget}))


def oauth_scopes(cfg: dict) -> list[str]:
    return SCOPES if ads_budget(cfg) is None else [*SCOPES, SCOPE_ADS]


def missing_scopes(granted: list[str]) -> list[str]:
    return [s.rsplit("/", 1)[-1] for s in (SCOPE_GSC, SCOPE_GA) if s not in granted]


# --------------------------------------------------------------------------- #
# HTTP vers Google / Bing
# --------------------------------------------------------------------------- #
def _http(url: str, data: dict | None = None, token: str | None = None, timeout: int = 15):
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body)
    req.add_header("User-Agent", "mcp-seo-geo-stack-setup")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if body is not None:
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status, raw = resp.status, resp.read().decode() or "{}"
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read().decode(errors="replace")
            try:
                payload = json.loads(raw)
            except ValueError:
                payload = {"error": raw[:300]}
        else:
            payload = json.loads(raw)
    except (OSError, ValueError, http.client.HTTPException) as exc:
        # Injoignable ou réponse illisible. Pas de str(exc) : il peut citer l'URL, donc la clé Bing.
        return 0, {"error": f"service injoignable ou réponse illisible ({type(exc).__name__})"}
    return status, payload if isinstance(payload, dict) else {"error": "réponse inattendue"}


def _api_error(payload: dict) -> str:
    err = payload.get("error")
    if isinstance(err, dict):
        return str(err.get("message") or err.get("status") or err)
    return str(payload.get("error_description") or err or payload)[:300]


def revoke(token: str) -> bool:
    status, payload = _http(GOOGLE_REVOKE_URL, {"token": token})
    return status == 200 or payload.get("error") == "invalid_token"  # déjà révoqué ou expiré


def check_google(access_token: str) -> list[str]:
    """Vérifie l'accès aux API et renvoie des lignes de diagnostic."""
    lines = []
    status, payload = _http(GSC_SITES_URL, token=access_token)
    if status == 200:
        lines.append(f"Search Console : {len(payload.get('siteEntry', []))} propriété(s) accessible(s).")
    else:
        lines.append(f"Search Console : erreur {status} – {_api_error(payload)}")
    status, payload = _http(GA_SUMMARIES_URL, token=access_token)
    if status == 200:
        props = sum(len(a.get("propertySummaries", [])) for a in payload.get("accountSummaries", []))
        lines.append(f"Google Analytics : {props} propriété(s) GA4 accessible(s).")
    else:
        lines.append(f"Google Analytics : erreur {status} – {_api_error(payload)}")
    return lines


def check_bing(key: str) -> str:
    status, payload = _http(BING_SITES_URL + urllib.parse.quote(key))
    if status == 200:
        return f"Bing Webmaster : {len(payload.get('d') or [])} site(s) accessible(s)."
    return f"Bing Webmaster : erreur {status} – {_api_error(payload)}"


# --------------------------------------------------------------------------- #
# Rendu HTML
# --------------------------------------------------------------------------- #
CSS = """
:root{--bg:#f6f7f9;--card:#fff;--fg:#1d2330;--muted:#5e6778;--line:#dde1e8;--accent:#1a5fd6;--ok:#137a3a;--warn:#a15c00;--err:#b42318}
@media (prefers-color-scheme:dark){:root{--bg:#12151b;--card:#1b2029;--fg:#e7eaf0;--muted:#9aa3b2;--line:#2c3340;--accent:#6ea0ff;--ok:#4cc27a;--warn:#f0a43c;--err:#ff6b5e}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
main{max-width:760px;margin:0 auto;padding:24px 16px 48px}h1{font-size:22px;margin:0 0 4px}h2{font-size:17px;margin:0 0 12px}
.sub{color:var(--muted);margin:0 0 20px}.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:18px;margin:0 0 16px}
label{display:block;font-weight:600;margin:10px 0 4px}input[type=text],input[type=password]{width:100%;padding:9px 10px;border:1px solid var(--line);border-radius:7px;background:var(--bg);color:var(--fg);font:inherit}
button,.btn{display:inline-block;margin-top:12px;padding:9px 16px;border:0;border-radius:7px;background:var(--accent);color:#fff;font:inherit;font-weight:600;cursor:pointer;text-decoration:none}
button.secondary{background:transparent;color:var(--err);border:1px solid var(--line)}code{background:var(--bg);border:1px solid var(--line);border-radius:5px;padding:1px 6px;word-break:break-all}
.ok{color:var(--ok)}.warn{color:var(--warn)}.err{color:var(--err)}.msg{border-left:4px solid var(--accent);padding:10px 14px;background:var(--card);border-radius:6px;margin:0 0 16px}
.acct{border-top:1px solid var(--line);margin-top:14px;padding-top:12px}.acct p{margin:0}summary{cursor:pointer;font-weight:600}
.msg.err{border-color:var(--err)}ul{margin:6px 0 0;padding-left:20px}.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
"""


def esc(value) -> str:
    return html.escape(str(value), quote=True)


def page(title: str, body: str) -> bytes:
    doc = f"""<!doctype html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>{esc(title)}</title><style>{CSS}</style></head><body><main>{body}</main></body></html>"""
    return doc.encode()


# --------------------------------------------------------------------------- #
# Handler
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "mcp-seo-geo-stack-setup"
    sys_version = ""
    timeout = CLIENT_TIMEOUT  # délai de chaque lecture ou écriture sur la connexion

    # Pas de query string dans les logs (le code OAuth y transite).
    def log_message(self, fmt, *args):
        path = getattr(self, "path", "-").split("?", 1)[0]  # absent si la requête est illisible
        sys.stderr.write(f"{self.address_string()} {getattr(self, 'command', '-')} {path} -> {args[1] if len(args) > 1 else ''}\n")

    # ---- utilitaires ---------------------------------------------------- #
    def _host(self) -> str | None:
        host = (self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "").strip()
        return host if HOST_RE.match(host) else None

    def _base_url(self) -> str | None:
        host = self._host()
        if not host:
            return None
        local = host.split(":")[0] in ("localhost", "127.0.0.1")
        return f"{'http' if local else 'https'}://{host}"

    def _access_email(self) -> str:
        """Adresse authentifiée par Cloudflare Access, établie par _guard()."""
        return getattr(self, "access_email", "")

    # En https, préfixe __Host- : le navigateur refuse ce cookie à tout autre hôte, un
    # sous-domaine voisin ne peut donc pas imposer le sien (Domain=example.com).
    def _https(self) -> bool:
        return (self._base_url() or "https").startswith("https")

    def _cookie_name(self, name: str) -> str:
        return f"__Host-{name}" if self._https() else name

    def _cookie(self, name: str) -> str:
        """Valeur du cookie ; vide s'il est absent, mal formé ou présent plusieurs fois.

        Pas de http.cookies : il coupe aussi sur les espaces, si bien qu'un cookie voisin
        « a=1 __Host-setup_csrf=x » y passerait pour le nôtre.
        """
        pairs = [part.strip().partition("=") for part in self.headers.get("Cookie", "").split(";")]
        values = [value for key, _, value in pairs if key == self._cookie_name(name)]
        return values[0] if len(values) == 1 and COOKIE_RE.fullmatch(values[0]) else ""

    def _set_cookie(self, name: str, value: str, same_site: str, max_age: int | None = None) -> str:
        path, secure = ("/", "; Secure") if self._https() else ("/setup", "")
        age = "" if max_age is None else f"; Max-Age={max_age}"
        return f"{self._cookie_name(name)}={value}; Path={path}{age}; HttpOnly; SameSite={same_site}{secure}"

    def _send(self, status: int, body: bytes, headers: dict | None = None, ctype="text/html; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        # no-transform : sans lui, Cloudflare (Email Address Obfuscation) remplace les adresses de la page
        # par « [email protected] », et la CSP bloque le script qui les réaffiche.
        self.send_header("Cache-Control", "no-store, no-transform")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self' https://accounts.google.com; frame-ancestors 'none'")
        for key, value in (headers or {}).items():
            if isinstance(value, list):
                for item in value:
                    self.send_header(key, item)
            else:
                self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _redirect(self, location: str, extra: dict | None = None):
        headers = {"Location": location}
        headers.update(extra or {})
        self._send(303, b"", headers)

    def _flash_redirect(self, msg: str, error: bool = False):
        q = urllib.parse.urlencode({"err" if error else "msg": msg})
        self._redirect(f"/setup?{q}")

    def _form(self) -> dict:
        """Formulaire reçu ; vide s'il est trop gros ou incomplet, TimeoutError s'il traîne."""
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 <= length <= BODY_MAX:
            return {}
        raw, deadline = b"", time.monotonic() + CLIENT_TIMEOUT
        while len(raw) < length:
            chunk = self.rfile.read1(length - len(raw))
            if not chunk:
                return {}
            raw += chunk
            if time.monotonic() > deadline:
                raise TimeoutError("corps de requête trop lent")
        return {k: v[0] for k, v in urllib.parse.parse_qs(raw.decode(errors="replace"), keep_blank_values=True).items()}

    def _is_owner(self, cfg: dict) -> bool:
        owner = cfg.get("google_account", "")
        return not REQUIRE_ACCESS or not owner or owner.lower() == self._access_email().lower()

    @contextlib.contextmanager
    def _owned(self):
        """Verrou d'écriture : donne setup.json, relu, si l'instance est (encore) à l'appelant.

        _guard() ne suffit pas : un autre compte a pu être lié depuis le début de la requête.
        """
        with _lock:
            cfg = load_setup()
            if not self._is_owner(cfg):
                raise NotOwner
            yield cfg

    def _deny(self, reason: str, headers: dict | None = None):
        self._send(403, page("Accès refusé", f"<h1>Accès refusé</h1><p class='sub'>{esc(reason)}</p>"), headers)

    def _deny_not_owner(self, headers: dict | None = None):
        self._deny("Cette instance appartient à un autre compte.", headers)

    def _guard(self) -> bool:
        """Contrôle d'accès : la requête doit venir de Cloudflare Access."""
        if not REQUIRE_ACCESS:
            self.access_email = (self.headers.get("Cf-Access-Authenticated-User-Email") or "").strip()
            return True
        if not access_jwt.configured():
            self._send(503, page("Configuration requise", "<h1>Cloudflare Access n'est pas configuré</h1><p class='sub'>Renseignez <code>ACCESS_TEAM_DOMAIN</code> (ex. <code>mon-equipe.cloudflareaccess.com</code>) et <code>ACCESS_AUD</code> (Application Audience Tag de l'application Access) dans <code>.env</code>, puis <code>docker compose up -d</code>. Tant que ce n'est pas fait, tout accès est refusé.</p>"))
            return False
        try:
            email = access_jwt.email_from((self.headers.get("Cf-Access-Jwt-Assertion") or "").strip())
        except access_jwt.AccessError as exc:
            sys.stderr.write(f"accès refusé : {exc}\n")
            self._deny(f"Cette page doit être servie derrière Cloudflare Access : {exc}. Vérifiez l'application Access du domaine.")
            return False
        self.access_email = email
        if not self._is_owner(load_setup()):
            self._deny_not_owner()
            return False
        return True

    def _csrf_ok(self, form: dict) -> bool:
        cookie = self._cookie("setup_csrf")
        return bool(cookie) and secrets.compare_digest(cookie.encode(), form.get("csrf", "").encode())

    # ---- routes --------------------------------------------------------- #
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path, _, query = self.path.partition("?")
        params = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
        if path == "/setup/healthz":
            return self._send(200, b"ok", ctype="text/plain")
        if path in ("/", ""):
            return self._redirect("/setup")
        if not self._guard():
            return
        if path in ("/setup", "/setup/"):
            return self.render_home(params)
        if path == "/setup/login":
            return self.start_login()
        if path == "/setup/callback":
            return self.finish_login(params)
        self._send(404, page("Introuvable", "<h1>Introuvable</h1>"))

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        form = self._form()  # avant _guard : l'accès est vérifié une fois la requête entièrement reçue
        if not self._guard():
            return
        # Envoyé par les navigateurs, non falsifiable par une page. Origin serait « null » (no-referrer).
        if self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin":
            return self._deny("Formulaire envoyé depuis un autre site.")
        if not self._csrf_ok(form):
            return self._flash_redirect("Session expirée, réessayez.", error=True)
        routes = {
            "/setup/google-client": self.save_google_client,
            "/setup/google-add": self.add_google,
            "/setup/bing": self.save_bing,
            "/setup/bing-add": self.add_bing,
            "/setup/google-disconnect": self.disconnect_google,
            "/setup/google-ads": self.save_ads,
            "/setup/google-ads-disable": self.disable_ads,
        }
        handler = routes.get(path)
        if not handler:
            return self._send(404, page("Introuvable", "<h1>Introuvable</h1>"))
        try:
            handler(form)
        except NotOwner:
            self._deny_not_owner()

    # ---- page d'accueil ------------------------------------------------- #
    def render_home(self, params: dict):
        base = self._base_url()
        if not base:
            return self._send(400, page("Erreur", "<h1>En-tête Host invalide</h1>"))
        cfg = load_setup()
        if not self._is_owner(cfg):
            return self._deny_not_owner()
        csrf = self._cookie("setup_csrf") or secrets.token_urlsafe(24)
        hidden = f"<input type='hidden' name='csrf' value='{esc(csrf)}'>"
        redirect_uri = f"{base}/setup/callback"
        client_id = cfg.get("client_id", "")
        connected = os.path.exists(CRED_FILE)
        bkey = bing_key()
        known = accounts(cfg)
        budget = ads_budget(cfg)

        parts = [
            "<h1>mcp-seo-geo-stack – configuration</h1>",
            f"<p class='sub'>Connecté via Cloudflare Access en tant que <b>{esc(self._access_email() or 'inconnu (Access désactivé)')}</b>.</p>",
        ]
        if params.get("msg"):
            parts.append(f"<div class='msg'>{esc(params['msg']).replace(chr(10), '<br>')}</div>")
        if params.get("err"):
            parts.append(f"<div class='msg err'>{esc(params['err']).replace(chr(10), '<br>')}</div>")

        # 1. Client OAuth
        status = f"<span class='ok'>configuré</span> (<code>{esc(client_id[:12])}…</code>)" if client_id else "<span class='warn'>à renseigner</span>"
        parts.append(f"""<section class="card"><h2>1. Client OAuth Google – {status}</h2>
<p>Dans Google Cloud Console → <i>APIs &amp; Services → Credentials</i>, créez un « ID client OAuth » de type <b>Application Web</b> avec cet URI de redirection autorisé :</p>
<p><code>{esc(redirect_uri)}</code></p>
<form method="post" action="/setup/google-client">{hidden}
<label for="cid">ID client</label><input id="cid" type="text" name="client_id" value="{esc(client_id)}" placeholder="xxxx.apps.googleusercontent.com" autocomplete="off" required>
<label for="cs">Code secret du client</label><input id="cs" type="password" name="client_secret" placeholder="{'•••••• (laisser vide pour conserver)' if client_id else 'GOCSPX-…'}" autocomplete="off">
<button type="submit">Enregistrer</button></form></section>""")

        # 2. Comptes Google
        def scope_warning(granted: list[str]) -> str:
            missing = missing_scopes(granted)
            return f"<p class='warn'>Autorisations manquantes : {esc(', '.join(missing))}. Reconnectez-vous en cochant toutes les cases.</p>" if missing else ""

        if connected:
            title = "<span class='ok'>connecté</span>"
            body = f"""<p>Compte : <b>{esc(cfg.get('google_account', '?'))}</b> · depuis le {esc(cfg.get('connected_at', '?'))}</p>{scope_warning(cfg.get('granted_scopes', []))}
<div class="row"><a class="btn" href="/setup/login">Reconnecter</a>
<form method="post" action="/setup/google-disconnect">{hidden}<button class="secondary" type="submit">Déconnecter et révoquer</button></form></div>"""
        else:
            title = "<span class='warn'>non connecté</span>"
            action = "<a class='btn' href='/setup/login'>Se connecter avec Google</a>" if client_id else "<p class='warn'>Renseignez d'abord le client OAuth (étape 1).</p>"
            body = f"""<p>Un seul consentement pour Search Console (<code>webmasters.readonly</code>) et Analytics (<code>analytics.readonly</code>){'' if budget is None else ', plus Google Ads (<code>adwords</code>)'}.</p>{action}"""
        can_add = bool(client_id) and owner_linked(cfg)
        for acc in known["google"][1:]:
            meta = acc["meta"]
            if acc["present"]:
                state = f"<span class='ok'>connecté</span> depuis le {esc(meta.get('connected_at', '?'))}"
                warn = scope_warning(meta.get("granted_scopes", []))
            else:
                state, warn = "<span class='warn'>à reconnecter</span>", ""
            again = f"""<form method="post" action="/setup/google-add">{hidden}<input type="hidden" name="email" value="{esc(meta.get('email', ''))}"><button type="submit">Reconnecter</button></form>""" if can_add else ""
            body += f"""<div class="acct"><p>Compte supplémentaire : <b>{esc(acc['label'])}</b> · {state}</p>{warn}<div class="row">{again}
<form method="post" action="/setup/google-disconnect">{hidden}<input type="hidden" name="id" value="{esc(acc['id'])}"><button class="secondary" type="submit">{'Déconnecter et révoquer' if acc['present'] else 'Retirer'}</button></form></div></div>"""
        if can_add:
            body += f"""<div class="acct"><p>Un autre compte Google (client, second compte) peut être lié à cette instance. Vous seul y accédez.</p>
<form method="post" action="/setup/google-add">{hidden}<button type="submit">Ajouter un compte Google</button></form></div>"""
        elif known["google"][1:]:
            body += "<p class='warn'>Reconnectez d'abord le compte principal pour ajouter ou reconnecter un autre compte.</p>"
        parts.append(f"""<section class="card"><h2>2. Compte Google – {title}</h2>
{body}</section>""")

        # 3. Clés Bing
        bstatus = f"<span class='ok'>enregistrée</span> (…{esc(bkey[-4:])})" if bkey else "<span class='warn'>non renseignée</span>"
        body = f"""<p>Bing Webmaster Tools → <i>Paramètres → Accès API → Clé API</i>.</p>
<form method="post" action="/setup/bing">{hidden}
<label for="bk">Clé API</label><input id="bk" type="password" name="bing_api_key" autocomplete="off" placeholder="{'•••••• (laisser vide pour conserver)' if bkey else ''}">
<label for="bl">Libellé (facultatif)</label><input id="bl" type="text" name="label" maxlength="{LABEL_MAX}" value="{esc(cfg.get('bing_label', ''))}" placeholder="{esc(known['bing'][0]['label'])}" autocomplete="off">
<label><input type="checkbox" name="delete" value="1"> Supprimer la clé enregistrée</label>
<button type="submit">Enregistrer</button></form>"""
        for acc in known["bing"][1:]:
            tail = f"…{esc(bing_key(bing_path(acc['id']))[-4:])}" if acc["present"] else "<span class='warn'>clé absente</span>"
            body += f"""<div class="acct"><p>Clé supplémentaire : <b>{esc(acc['label'])}</b> ({tail})</p>
<form method="post" action="/setup/bing">{hidden}<input type="hidden" name="id" value="{esc(acc['id'])}">
<label for="l-{esc(acc['id'])}">Libellé</label><input id="l-{esc(acc['id'])}" type="text" name="label" maxlength="{LABEL_MAX}" value="{esc(acc['label'])}" autocomplete="off">
<div class="row"><button type="submit">Renommer</button><button class="secondary" type="submit" name="delete" value="1">Supprimer</button></div></form></div>"""
        if any(acc["present"] for acc in known["bing"]):
            body += f"""<details class="acct"><summary>Ajouter une autre clé Bing</summary>
<form method="post" action="/setup/bing-add">{hidden}
<label for="abk">Clé API</label><input id="abk" type="password" name="bing_api_key" autocomplete="off" required>
<label for="abl">Libellé (facultatif)</label><input id="abl" type="text" name="label" maxlength="{LABEL_MAX}" placeholder="ex. Client X" autocomplete="off">
<button type="submit">Ajouter la clé</button></form></details>"""
        parts.append(f"""<section class="card"><h2>3. Clé API Bing Webmaster – {bstatus}</h2>
{body}</section>""")

        # 4. Google Ads
        if owner_linked(cfg) or budget is not None:
            field = f"""<label for="ab">Budget quotidien maximal par campagne</label><input id="ab" type="text" inputmode="decimal" name="max_daily_budget" value="{esc(format_budget(BUDGET_DEFAULT if budget is None else budget))}" autocomplete="off" required>
<p class="sub">Dans la devise du compte Google Ads, de {BUDGET_MIN} à {BUDGET_MAX}.</p>"""
            body = """<p>Permet à Claude de lire <b>et de modifier</b> vos campagnes Google Ads. Chaque changement est d'abord présenté en aperçu, les nouvelles campagnes sont créées en pause et tout budget quotidien supérieur au maximum est refusé (budget total : maximum multiplié par la durée de la campagne).</p>"""
            body += """<details><summary>À faire une fois chez Google, dans le projet du client OAuth (étape 1)</summary>
<ol><li>Activez l'<a href="https://console.cloud.google.com/apis/library/googleads.googleapis.com" target="_blank" rel="noopener">API Google Ads</a>.</li>
<li>Demandez l'accès <b>Explorer</b> ou <b>Basic</b> sur la <a href="https://console.cloud.google.com/google/ads-apis/overview" target="_blank" rel="noopener">page Google Ads API du projet</a> : l'accès Test ne lit que des comptes de test.</li></ol></details>"""
            if budget is None:
                title = "désactivé"
                body += f"""<form method="post" action="/setup/google-ads">{hidden}{field}<button type="submit">Activer Google Ads</button></form>"""
            else:
                title = "<span class='ok'>activé</span>"
                body += f"""<p>Maximum actuel : <b>{esc(format_budget(budget))}</b> par jour et par campagne.</p>
<form method="post" action="/setup/google-ads">{hidden}{field}<button type="submit">Modifier le maximum</button></form>"""
                for acc in known["google"]:
                    if not acc["present"]:
                        state = "<span class='warn'>à reconnecter</span> (étape 2)"
                    elif SCOPE_ADS in acc["meta"].get("granted_scopes", []):
                        state = "<span class='ok'>autorisation Google Ads accordée</span>"
                    elif acc["id"] == "primary":
                        state = "<span class='warn'>autorisation Google Ads manquante. Cliquez sur « Reconnecter » (étape 2) en cochant toutes les cases.</span>"
                    else:
                        state = "sans autorisation Google Ads. Rien à faire si ce compte ne sert pas à Google Ads ; sinon, cliquez sur « Reconnecter » (étape 2) en cochant toutes les cases."
                    body += f"""<div class="acct"><p><b>{esc(acc['label'])}</b> · {state}</p></div>"""
                body += f"""<form method="post" action="/setup/google-ads-disable">{hidden}<button class="secondary" type="submit">Désactiver</button></form>"""
            parts.append(f"""<section class="card"><h2>4. Google Ads (facultatif) – {title}</h2>
{body}</section>""")

        # 5. Connecteurs
        ads_url = ads_note = ""
        if budget is not None:
            ads_url = f"\n<li>Google Ads : <code>{esc(base)}/google-ads/mcp</code></li>"
            ads_note = "\n<p>Google Ads : le tunnel Cloudflare doit avoir une route <code>^/google-ads/</code> vers <code>http://gate:8080</code>, comme les deux autres.</p>"
        parts.append(f"""<section class="card"><h2>5. Connecteurs Claude</h2>
<p>Réglages Claude → <i>Connecteurs</i> → <i>Ajouter un connecteur personnalisé</i> :</p>
<ul><li>Search Console + Bing : <code>{esc(base)}/gsc-bing/mcp</code></li>
<li>Google Analytics 4 : <code>{esc(base)}/ga4/mcp</code></li>{ads_url}</ul>{ads_note}
<p class="sub">Ou une seule URL via un portail MCP Cloudflare (voir le README). Les services redémarrent automatiquement après chaque modification ici.</p></section>""")

        self._send(200, page("mcp-seo-geo-stack – configuration", "".join(parts)), {"Set-Cookie": self._set_cookie("setup_csrf", csrf, "Strict")})

    # ---- actions -------------------------------------------------------- #
    def save_google_client(self, form: dict):
        client_id = form.get("client_id", "").strip()
        client_secret = form.get("client_secret", "").strip()
        if not CLIENT_ID_RE.match(client_id):
            return self._flash_redirect("ID client invalide (attendu : …apps.googleusercontent.com).", error=True)
        with self._owned() as cfg:
            changed = cfg.get("client_id") != client_id
            if not client_secret:
                if changed or not cfg.get("client_secret"):
                    return self._flash_redirect("Le code secret du client est requis.", error=True)
                client_secret = cfg["client_secret"]
            cfg.update(client_id=client_id, client_secret=client_secret)
            files = [CRED_FILE]
            if os.path.isdir(GOOGLE_EXTRA_DIR):
                files += [os.path.join(GOOGLE_EXTRA_DIR, name) for name in os.listdir(GOOGLE_EXTRA_DIR)]
            changed = changed and any(os.path.exists(f) for f in files)
            linked_extras = extras(cfg, "google_accounts")
            if changed:
                # Les jetons existants sont liés à l'ancien client : il faut reconnecter TOUS les comptes.
                for path in files:
                    _remove(path)
                cfg.pop("granted_scopes", None)
                if linked_extras:
                    cfg["extra_google_accounts"] = [{"id": i["id"], "email": i.get("email", "")} for i in linked_extras]
            save_setup(cfg)
            if changed:
                bump_version()
        hint = " Reconnectez les comptes Google, le principal d'abord." if linked_extras else " Reconnectez le compte Google."
        self._flash_redirect("Client OAuth enregistré." + (hint if changed else ""))

    def start_login(self):
        self._start_oauth("consent", self._access_email())

    def add_google(self, form: dict):
        """Lie un compte Google supplémentaire (ou reconnecte un compte déjà connu : champ email)."""
        cfg = load_setup()
        if not owner_linked(cfg):
            return self._flash_redirect("Connectez d'abord le compte Google principal.", error=True)
        email = form.get("email", "").strip()
        if email and not find(extras(cfg, "google_accounts"), short_id(email.lower())):
            return self._flash_redirect("Compte Google supplémentaire inconnu.", error=True)
        self._start_oauth("select_account consent", email, add=True)

    def _start_oauth(self, prompt: str, login_hint: str, add: bool = False):
        cfg = load_setup()
        base = self._base_url()
        if not cfg.get("client_id") or not base:
            return self._flash_redirect("Renseignez d'abord le client OAuth.", error=True)
        state = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        redirect_uri = f"{base}/setup/callback"
        now = time.time()
        with _lock:
            for key in [k for k, v in _pending.items() if v[0] < now]:
                del _pending[key]
            _pending[state] = (now + 600, verifier, redirect_uri, add, self._access_email())
        query = urllib.parse.urlencode({
            "client_id": cfg["client_id"],
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(oauth_scopes(cfg)),
            "access_type": "offline",
            "prompt": prompt,
            "include_granted_scopes": "true",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            **({"login_hint": login_hint} if login_hint else {}),
        })
        # SameSite=Lax : le cookie doit revenir lors de la redirection depuis accounts.google.com.
        self._redirect(f"{GOOGLE_AUTH_URL}?{query}", {"Set-Cookie": self._set_cookie("setup_oauth", state, "Lax", 600)})

    def finish_login(self, params: dict):
        clear = {"Set-Cookie": self._set_cookie("setup_oauth", "", "Lax", 0)}
        state = params.get("state", "")
        with _lock:
            pending = _pending.pop(state, None)
        cookie_state = self._cookie("setup_oauth")
        if not pending or not cookie_state or not secrets.compare_digest(cookie_state, state) or pending[0] < time.time() or pending[4] != self._access_email():
            return self._redirect("/setup?" + urllib.parse.urlencode({"err": "État OAuth invalide ou expiré, recommencez."}), clear)
        if params.get("error"):
            return self._redirect("/setup?" + urllib.parse.urlencode({"err": f"Google a refusé : {params['error']}"}), clear)
        _, verifier, redirect_uri, add, _ = pending
        cfg = load_setup()
        status, tok = _http(GOOGLE_TOKEN_URL, {
            "code": params.get("code", ""),
            "client_id": cfg.get("client_id", ""),
            "client_secret": cfg.get("client_secret", ""),
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
            "code_verifier": verifier,
        })
        if status != 200:
            return self._redirect("/setup?" + urllib.parse.urlencode({"err": f"Échange du code refusé ({status}) : {_api_error(tok)}"}), clear)
        refresh_token = tok.get("refresh_token")
        access_token = tok.get("access_token", "")
        if not refresh_token:
            return self._redirect("/setup?" + urllib.parse.urlencode({"err": "Google n'a pas renvoyé de refresh token. Retirez l'accès de l'application sur myaccount.google.com/permissions puis recommencez."}), clear)

        status, info = _http(GOOGLE_USERINFO_URL, token=access_token)
        email = (info.get("email") or "").strip() if status == 200 else ""
        if not email or not info.get("email_verified", False):
            return self._redirect("/setup?" + urllib.parse.urlencode({"err": "Impossible de lire l'adresse e-mail vérifiée du compte Google."}), clear)
        # Identité attendue pour le compte principal ; Access désactivé (test) : adresse déjà liée.
        expected = self._access_email() or (cfg.get("google_account", "") if add else "")
        primary = not expected or expected.lower() == email.lower()
        account_id = short_id(email.lower())
        granted = (tok.get("scope") or "").split()
        now = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
        refusal = ""
        with _lock:
            used_client = cfg.get("client_id")
            cfg = load_setup()  # a pu changer pendant les échanges avec Google
            others = extras(cfg, "google_accounts")
            owned = self._is_owner(cfg)
            if not owned:
                refusal = "Cette instance appartient à un autre compte."
            elif not primary and not add:
                refusal = f"Compte Google {email} différent du compte autorisé par Cloudflare Access ({expected})."
            elif not primary and not owner_linked(cfg):
                refusal = "Connectez d'abord le compte Google principal."
            elif cfg.get("client_id") != used_client:
                refusal = "Le client OAuth a changé pendant la connexion, recommencez."
            else:
                _write_secret(CRED_FILE if primary else google_path(account_id), json.dumps({
                    "type": "authorized_user",
                    "client_id": cfg["client_id"],
                    "client_secret": cfg["client_secret"],
                    "refresh_token": refresh_token,
                }, indent=2))
                if primary:
                    if cfg.get("google_account", "").lower() != email.lower():
                        cfg.pop("google_ads", None)  # nouveau propriétaire : à lui de réactiver Google Ads
                    cfg.update(google_account=email, granted_scopes=granted, connected_at=now)
                    if find(others, account_id):  # n'était que supplémentaire : pas de doublon
                        _remove(google_path(account_id))
                        cfg["extra_google_accounts"] = without(others, account_id)
                else:
                    item = {"id": account_id, "email": email, "granted_scopes": granted, "connected_at": now}
                    cfg["extra_google_accounts"] = [item if i["id"] == account_id else i for i in others] if find(others, account_id) else [*others, item]
                save_setup(cfg)
                bump_version()
            is_primary = email.lower() == cfg.get("google_account", "").lower()
            already_linked = _present(CRED_FILE) if is_primary else bool(find(others, account_id)) and _present(google_path(account_id))
        if refusal:
            # Google révoque l'accès du compte entier, pas un seul jeton : ne pas couper un
            # compte déjà lié. Le jeton refusé n'est de toute façon écrit nulle part.
            if already_linked:
                refusal += " Ce compte Google reste lié."
            else:
                refusal += " Jeton révoqué." if revoke(refresh_token) else " Révocation non confirmée par Google : vérifiez myaccount.google.com/permissions."
            if not owned:
                return self._deny(refusal, clear)
            return self._redirect("/setup?" + urllib.parse.urlencode({"err": refusal}), clear)
        report = "\n".join([f"Compte Google {email} connecté."] + check_google(access_token))
        self._redirect("/setup?" + urllib.parse.urlencode({"msg": report}), clear)

    def disconnect_google(self, form: dict):
        """Sans champ id : compte principal (le propriétaire reste lié). Sinon, un compte supplémentaire."""
        account_id = form.get("id", "primary")
        with self._owned() as cfg:
            others = extras(cfg, "google_accounts")
            if account_id == "primary":
                path, name = CRED_FILE, ""
                for key in ("granted_scopes", "connected_at"):
                    cfg.pop(key, None)
            else:
                item = find(others, account_id) if ID_RE.fullmatch(account_id) else None
                if not item:
                    return self._flash_redirect("Compte Google inconnu.", error=True)
                path, name = google_path(account_id), f" {item.get('email', '')}"
                cfg["extra_google_accounts"] = without(others, account_id)
            token = None
            try:
                with open(path, encoding="utf-8") as fh:
                    token = json.load(fh).get("refresh_token")
            except (OSError, ValueError, AttributeError):
                pass
            # D'abord en local : le compte est retiré même si Google ne répond pas.
            _remove(path)
            save_setup(cfg)
            bump_version()
            revoked = revoke(token) if token else True
        if not revoked:
            return self._flash_redirect(f"Compte Google{name} déconnecté, mais révocation non confirmée par Google : vérifiez myaccount.google.com/permissions.", error=True)
        self._flash_redirect(f"Compte Google{name} déconnecté" + (" et jeton révoqué." if token else "."))

    def save_ads(self, form: dict):
        """Active Google Ads, ou change le budget quotidien maximal s'il est déjà activé."""
        budget = parse_budget(form.get("max_daily_budget", ""))
        with self._owned() as cfg:
            if not owner_linked(cfg):
                return self._flash_redirect("Connectez d'abord le compte Google principal.", error=True)
            if budget is None:
                return self._flash_redirect(f"Budget maximal invalide : un montant de {BUDGET_MIN} à {BUDGET_MAX}, deux décimales au plus. Rien n'a été modifié.", error=True)
            enabled = ads_budget(cfg) is not None
            cfg["google_ads"] = {"max_daily_budget": budget}
            save_setup(cfg)
            bump_version()
        if enabled:
            return self._flash_redirect(f"Budget quotidien maximal par campagne : {format_budget(budget)}.")
        self._flash_redirect(f"Google Ads activé, budget quotidien maximal par campagne : {format_budget(budget)}.\nCliquez maintenant sur « Reconnecter » (étape 2) et cochez toutes les cases pour accorder l'autorisation Google Ads.")

    def disable_ads(self, form: dict):
        with self._owned() as cfg:
            cfg.pop("google_ads", None)
            save_setup(cfg)
            bump_version()
        # Google ne retire pas une seule autorisation : le jeton déjà accordé la garde.
        self._flash_redirect("Google Ads désactivé. L'autorisation déjà accordée reste enregistrée chez Google : pour la retirer aussi, utilisez « Déconnecter et révoquer » puis reconnectez le compte.")

    def _label_refused(self, form: dict, key: str = "") -> bool:
        """Refuse un libellé qui ressemble à une clé, sans jamais le répéter (page, URL, journaux)."""
        if not label_is_secret(form.get("label", ""), key):
            return False
        self._flash_redirect("Libellé refusé : il ressemble à une clé API. Rien n'a été enregistré.", error=True)
        return True

    def _bing_label(self, cfg: dict, form: dict, account_id: str) -> str:
        """Libellé saisi, nettoyé et unique parmi les AUTRES comptes ; vide s'il n'y en a pas."""
        label = clean_label(form.get("label", ""))
        if not label:
            return ""
        known = accounts(cfg)
        taken = {e["label"].casefold() for e in known["google"]}
        taken |= {e["label"].casefold() for e in known["bing"] if e["id"] != account_id and (e["present"] or e["id"] != "primary")}
        return unique_label(label, taken)

    def _set_primary_bing(self, cfg: dict, form: dict, key: str) -> None:
        """Enregistre key comme clé principale ; si elle était supplémentaire, elle est déplacée."""
        others = extras(cfg, "bing_keys")
        moved = find(others, short_id(key))
        if moved:
            cfg["extra_bing_keys"] = without(others, moved["id"])
        label = self._bing_label(cfg, form, "primary")
        if not label and moved:
            label = moved.get("label", "")
        elif not label and "label" not in form:
            label = cfg.get("bing_label", "")
        cfg.pop("bing_label", None)
        if label:
            cfg["bing_label"] = label
        _write_secret(BING_FILE, key)
        if moved:
            _remove(bing_path(moved["id"]))

    def save_bing(self, form: dict):
        """Clé principale : enregistre (remplace), renomme ou supprime. Avec id : clé supplémentaire."""
        if "id" in form:
            return self._edit_extra_bing(form)
        if form.get("delete") == "1":
            with self._owned() as cfg:
                _remove(BING_FILE)
                if cfg.pop("bing_label", None):
                    save_setup(cfg)
                bump_version()
            return self._flash_redirect("Clé Bing supprimée.")
        key = form.get("bing_api_key", "").strip()
        rename = not key and "label" in form
        if self._label_refused(form, key):
            return
        with self._owned() as cfg:
            if rename:
                key = bing_key()
            if not BING_KEY_RE.fullmatch(key):
                return self._flash_redirect("Clé Bing invalide (caractères alphanumériques attendus).", error=True)
            self._set_primary_bing(cfg, form, key)
            save_setup(cfg)
            bump_version()
        self._flash_redirect("Libellé enregistré." if rename else "Clé Bing enregistrée.\n" + check_bing(key))

    def _edit_extra_bing(self, form: dict):
        account_id = form["id"]
        if form.get("delete") != "1" and self._label_refused(form):
            return
        with self._owned() as cfg:
            others = extras(cfg, "bing_keys")
            item = find(others, account_id) if ID_RE.fullmatch(account_id) else None
            if not item:
                return self._flash_redirect("Clé Bing inconnue.", error=True)
            if form.get("delete") == "1":
                _remove(bing_path(account_id))
                cfg["extra_bing_keys"] = without(others, account_id)
                msg = f"Clé Bing « {item.get('label', '')} » supprimée."
            else:
                label = self._bing_label(cfg, form, account_id)
                if not label:
                    return self._flash_redirect("Libellé invalide.", error=True)
                item["label"] = label
                msg = f"Clé Bing renommée « {label} »."
            save_setup(cfg)
            bump_version()
        self._flash_redirect(msg)

    def add_bing(self, form: dict):
        """Ajoute une clé sans toucher aux autres. Une clé déjà connue n'est pas dupliquée."""
        key = form.get("bing_api_key", "").strip()
        if not BING_KEY_RE.fullmatch(key):
            return self._flash_redirect("Clé Bing invalide (caractères alphanumériques attendus).", error=True)
        if self._label_refused(form, key):
            return
        account_id = short_id(key)
        if not clean_label(form.get("label", "")):
            form.pop("label", None)  # laissé vide : conserver le libellé d'une clé déjà connue
        with self._owned() as cfg:
            others = extras(cfg, "bing_keys")
            item = find(others, account_id)
            if not item and bing_key() in ("", key):
                # Première clé, ou clé principale ressaisie : emplacement principal.
                self._set_primary_bing(cfg, form, key)
                account_id = "primary"
            else:
                label = self._bing_label(cfg, form, account_id)
                if item:
                    item["label"] = label or item.get("label", "")
                else:
                    if not label:
                        taken = {e["label"].casefold() for kind in accounts(cfg).values() for e in kind}
                        label = next(f"Bing {n}" for n in range(2, len(taken) + 3) if f"bing {n}" not in taken)
                    cfg["extra_bing_keys"] = [*others, {"id": account_id, "label": label}]
                _write_secret(bing_path(account_id), key)
            save_setup(cfg)
            bump_version()
            label = find(accounts(cfg)["bing"], account_id)["label"]
        self._flash_redirect(f"Clé Bing « {label} » enregistrée.\n" + check_bing(key))


def main() -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    if not os.access(DATA_DIR, os.W_OK):
        sys.exit(f"{DATA_DIR} n'est pas accessible en écriture")
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    state = "NON requis (test)" if not REQUIRE_ACCESS else (f"requis, équipe {access_jwt.TEAM_DOMAIN}" if access_jwt.configured() else "NON CONFIGURÉ : tout accès refusé")
    print(f"setup : écoute sur :{PORT} (Cloudflare Access {state})", file=sys.stderr)
    server.serve_forever()


if __name__ == "__main__":
    main()
