#!/usr/bin/env bash
# End-to-end test of the whole Docker stack (linux/arm64), without Cloudflare.
#
#   bash tests/e2e.sh            # builds the images, runs every check, cleans up
#   SKIP_BUILD=1 bash tests/e2e.sh
#
# What it proves:
#   - images are arm64, run as uid 10001, read-only rootfs, all capabilities dropped,
#     no published port in the production compose file;
#   - gsc-bing / ga4 wait for /setup, then start once credentials exist; google-ads (optional) starts
#     once enabled on /setup and stops when disabled;
#   - /setup and the gate only accept a valid Cloudflare Access JWT (signature checked against a
#     fake Access team): forged header, foreign key, expired token and other users are refused;
#   - gsc-bing / ga4 are only reachable through the gate (not on the tunnel network);
#   - /setup stores the OAuth client and the Bing key;
#   - both MCP servers answer initialize + tools/list over Streamable HTTP, through the gate, and really
#     use the stored credentials (Bing API -> InvalidApiKey, Google -> invalid_client
#     because the test credentials are fake);
#   - a change made in /setup restarts the MCP services automatically, and MCP sessions survive it;
#   - with a second Google account and a second Bing key, every tool takes `account` and the list
#     tools query all the accounts (the fake accounts are rejected by Google and Bing: each one's
#     error is expected in the merged answer);
#   - secrets are 0600 in the volume, read-only for MCP services, absent from images
#     and from the logs.
set -euo pipefail
cd "$(dirname "$0")/.."

PROJECT=mcp-seo-geo-stack-e2e
export CLOUDFLARE_TUNNEL_TOKEN=dummy-token-for-tests
DC=(docker compose -p "$PROJECT" -f docker-compose.yml -f tests/docker-compose.test.yml)
ACCESS_DIR="$(mktemp -d)"
FOREIGN_DIR="$(mktemp -d)"
python3 tests/access_token.py init "$ACCESS_DIR"
export JWKS_DIR="$ACCESS_DIR/srv"
token() { python3 tests/access_token.py mint "$@"; }
JWT=$(token "$ACCESS_DIR" owner@example.com --exp 3600)
ACCESS=(-H "Cf-Access-Jwt-Assertion: $JWT")
GATE=http://127.0.0.1:18003
FAKE_REFRESH="1//fake-refresh-token-e2e"
FAKE_REFRESH_2="1//second-refresh-token-e2e"
JAR="$(mktemp)"
passed=0

cleanup() {
  "${DC[@]}" logs --no-color > e2e-logs.txt 2>&1 || true
  "${DC[@]}" down -v --remove-orphans > /dev/null 2>&1 || true
  rm -rf "$JAR" "$ACCESS_DIR" "$FOREIGN_DIR"
}
trap cleanup EXIT

ok()   { passed=$((passed + 1)); echo "PASS  $*"; }
fail() { echo "FAIL  $*" >&2; echo "--- logs" >&2; "${DC[@]}" logs --no-color --tail 80 >&2 || true; exit 1; }
cid()  { "${DC[@]}" ps -q "$1"; }

wait_http() { # url timeout
  local i
  for ((i = 0; i < $2; i++)); do curl -fsS -o /dev/null "$1" 2>/dev/null && return 0; sleep 1; done
  return 1
}

restarts() { docker inspect -f '{{.RestartCount}}' "$(cid "$1")"; }

wait_restarted() { # previous restart counts of gsc-bing and ga4
  for _ in $(seq 1 60); do
    [[ "$(restarts gsc-bing)" -gt "$1" && "$(restarts ga4)" -gt "$2" ]] && break
    sleep 1
  done
  [[ "$(restarts gsc-bing)" -gt "$1" ]] || fail "gsc-bing was not restarted"
  [[ "$(restarts ga4)" -gt "$2" ]] || fail "ga4 was not restarted"
  wait_http http://127.0.0.1:18001/gsc-bing/healthz 90 || fail "gsc-bing did not come back"
  wait_http http://127.0.0.1:18002/ga4/healthz 120 || fail "ga4 did not come back"
}

post() { # path form...
  local path=$1; shift
  local csrf; csrf=$(awk '$6 == "setup_csrf" {print $7}' "$JAR")
  curl -sS -o /dev/null -w '%{redirect_url}' -b "$JAR" -c "$JAR" "${ACCESS[@]}" \
    --data-urlencode "csrf=$csrf" "$@" "http://127.0.0.1:18080$path"
}

urldecode() { python3 -c 'import sys,urllib.parse;print(urllib.parse.unquote_plus(sys.argv[1]))' "$1"; }

echo "== Compose files"
docker compose -f docker-compose.yml config --quiet && ok "docker-compose.yml is valid"
if docker compose -f docker-compose.yml config --format json | python3 -c 'import json,sys; s=json.load(sys.stdin)["services"]; sys.exit(any(v.get("ports") for v in s.values()))'; then
  ok "no port published by the production compose file"
else
  fail "a service publishes a port"
fi

echo "== Build"
if [[ -z "${SKIP_BUILD:-}" ]]; then "${DC[@]}" build; fi
for svc in setup gate gsc-bing ga4 google-ads; do
  arch=$(docker image inspect -f '{{.Architecture}}' "mcp-seo-geo-stack/$svc:latest")
  [[ "$arch" == "arm64" ]] || fail "$svc image is $arch, expected arm64"
done
ok "images are linux/arm64"
docker run --rm --platform linux/arm64 cloudflare/cloudflared:2026.11.0 --version | grep -q "cloudflared version" \
  && ok "cloudflared image runs on arm64"

echo "== Start (unconfigured)"
"${DC[@]}" up -d --wait setup
"${DC[@]}" up -d
sleep 8
for svc in gsc-bing ga4; do
  "${DC[@]}" logs "$svc" | grep -q "Configuration absente" || fail "$svc is not waiting for configuration"
done
grep -q "Google Ads est facultatif" <<< "$("${DC[@]}" logs google-ads)" || fail "google-ads is not waiting for its activation"
ok "gsc-bing, ga4 and google-ads wait for /setup"
curl -fsS -o /dev/null http://127.0.0.1:18001/gsc-bing/healthz 2>/dev/null && fail "gsc-bing should not serve yet"
ok "MCP endpoints closed before configuration"

echo "== Hardening"
for svc in setup gate gsc-bing ga4 google-ads; do
  c=$(cid "$svc")
  [[ "$(docker inspect -f '{{.Config.User}}' "$c")" == "10001:10001" ]] || fail "$svc does not run as 10001"
  [[ "$(docker inspect -f '{{.HostConfig.ReadonlyRootfs}}' "$c")" == "true" ]] || fail "$svc rootfs is writable"
  docker inspect -f '{{.HostConfig.CapDrop}}' "$c" | grep -q ALL || fail "$svc keeps capabilities"
  docker inspect -f '{{.HostConfig.SecurityOpt}}' "$c" | grep -q no-new-privileges || fail "$svc lacks no-new-privileges"
done
ok "non-root uid 10001, read-only rootfs, cap_drop ALL, no-new-privileges"
"${DC[@]}" exec -T gsc-bing sh -c 'touch /data/x 2>/dev/null' && fail "gsc-bing can write the volume"
"${DC[@]}" exec -T ga4 sh -c 'touch /data/x 2>/dev/null' && fail "ga4 can write the volume"
"${DC[@]}" exec -T google-ads sh -c 'touch /data/x 2>/dev/null' && fail "google-ads can write the volume"
"${DC[@]}" exec -T google-ads sh -c 'touch /var/log/google-ads/x && rm /var/log/google-ads/x' || fail "google-ads cannot write its change log"
ok "MCP services mount /data read-only"

echo "== /setup over HTTP"
code=$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:18080/setup)
[[ "$code" == "403" ]] || fail "/setup without Access header returned $code"
ok "/setup refuses requests without the Cloudflare Access header"
code=$(curl -s -o /dev/null -w '%{http_code}' -H "Cf-Access-Authenticated-User-Email: owner@example.com" http://127.0.0.1:18080/setup)
[[ "$code" == "403" ]] || fail "/setup accepted a forged email header ($code)"
code=$(curl -s -o /dev/null -w '%{http_code}' -H "Cf-Access-Jwt-Assertion: $(token "$FOREIGN_DIR" owner@example.com)" http://127.0.0.1:18080/setup)
[[ "$code" == "403" ]] || fail "/setup accepted a JWT signed by another key ($code)"
code=$(curl -s -o /dev/null -w '%{http_code}' -H "Cf-Access-Jwt-Assertion: $(token "$ACCESS_DIR" owner@example.com --exp -120)" http://127.0.0.1:18080/setup)
[[ "$code" == "403" ]] || fail "/setup accepted an expired JWT ($code)"
ok "/setup refuses a forged email header, a foreign-key JWT and an expired JWT"
curl -fsS -c "$JAR" "${ACCESS[@]}" http://127.0.0.1:18080/setup | grep -q "/setup/callback" || fail "home page"
ok "/setup home page renders"
loc=$(post /setup/google-client --data-urlencode "client_id=123-e2e.apps.googleusercontent.com" --data-urlencode "client_secret=GOCSPX-e2e")
[[ "$loc" == *"msg="* ]] || fail "saving OAuth client: $(urldecode "$loc")"
ok "OAuth client saved"
loc=$(post /setup/bing --data-urlencode "bing_api_key=E2EFAKEKEY0123456789")
[[ "$(urldecode "$loc")" == *"InvalidApiKey"* ]] || echo "note: Bing API check said: $(urldecode "$loc")"
ok "Bing key saved (live check: $(urldecode "$loc" | tail -1))"
loc=$(curl -sS -o /dev/null -w '%{redirect_url}' -b "$JAR" -c "$JAR" "${ACCESS[@]}" http://127.0.0.1:18080/setup/login)
[[ "$loc" == https://accounts.google.com/* && "$loc" == *"code_challenge_method=S256"* && "$loc" == *"access_type=offline"* ]] \
  || fail "login redirect: $loc"
ok "Google login redirect (offline, PKCE)"

echo "== Simulated Google callback (real storage functions of app.py)"
"${DC[@]}" exec -T setup python - <<PY
import json, sys
sys.path.insert(0, "/app")
import app
app._write_secret(app.CRED_FILE, json.dumps({
    "type": "authorized_user",
    "client_id": "123-e2e.apps.googleusercontent.com",
    "client_secret": "GOCSPX-e2e",
    "refresh_token": "$FAKE_REFRESH",
}))
cfg = app.load_setup(); cfg.update(google_account="owner@example.com", granted_scopes=app.SCOPES); app.save_setup(cfg)
app.bump_version()
PY
perm=$("${DC[@]}" exec -T setup stat -c '%a %u' /data/google/authorized_user.json /data/bing_api_key /data/setup.json | sort -u)
[[ "$perm" == "600 10001" ]] || fail "secret file permissions: $perm"
ok "secrets stored 0600, owned by 10001"

echo "== MCP servers"
wait_http http://127.0.0.1:18001/gsc-bing/healthz 90 || fail "gsc-bing did not start"
wait_http http://127.0.0.1:18002/ga4/healthz 120 || fail "ga4 did not start"
ok "both MCP services started after configuration"

export MCP_HEADERS="{\"Cf-Access-Jwt-Assertion\":\"$JWT\"}"
TOOL_CALL='{"name":"sites_list","arguments":{"engine":"bing"}}' TOOL_EXPECT='InvalidApiKey|Bing API error' \
  node tests/mcp-smoke.mjs "$GATE/gsc-bing/mcp" 20 sites_list || fail "gsc-bing MCP / Bing key"
ok "gsc-bing (through the gate): MCP handshake, tools/list, Bing API reached with the stored key"
TOOL_CALL='{"name":"sites_list","arguments":{"engine":"google"}}' TOOL_EXPECT='invalid_client|invalid_grant|unauthorized' \
  node tests/mcp-smoke.mjs "$GATE/gsc-bing/mcp" 20 || fail "gsc-bing MCP / Google credentials"
ok "gsc-bing: Google authorized_user credentials loaded"
TOOL_CALL='{"name":"get_account_summaries","arguments":{}}' TOOL_EXPECT='invalid_client|invalid_grant|unauthorized' \
  node tests/mcp-smoke.mjs "$GATE/ga4/mcp" 8 run_report || fail "ga4 MCP"
ok "ga4 (through the gate): MCP handshake, tools/list, same Google credentials loaded"

echo "== 50 simultaneous connections (shared MCP processes, memory bounded)"
TOOL_CALL='{"name":"sites_list","arguments":{"engine":"bing"}}' \
  node tests/mcp-load.mjs "$GATE/gsc-bing/mcp" 50 || fail "gsc-bing under 50 concurrent sessions"
node tests/mcp-load.mjs "$GATE/ga4/mcp" 50 || fail "ga4 under 50 concurrent sessions"
for svc in gsc-bing ga4; do
  n=$("${DC[@]}" exec -T "$svc" sh -c 'ls /proc | grep -c "^[0-9]"')
  [[ "$n" -le 20 ]] || fail "$svc runs $n processes after 50 sessions (expected a few shared ones)"
  mem=$(docker stats --no-stream --format '{{.MemUsage}}' "$(cid "$svc")")
  echo "      $svc: $n processes, memory $mem"
done
ok "50 concurrent sessions per MCP server, served by a few shared processes"

echo "== Gate: no MCP access without a valid Cloudflare Access JWT"
gate_code() { # path [header]
  curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' \
    -H 'Accept: application/json, text/event-stream' ${2:+-H "$2"} \
    --data '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' "$GATE$1"
}
for path in /gsc-bing/mcp /ga4/mcp; do
  [[ "$(gate_code "$path")" == "403" ]] || fail "gate let $path through without a token"
  [[ "$(gate_code "$path" "Cf-Access-Authenticated-User-Email: owner@example.com")" == "403" ]] || fail "gate accepted a forged email header on $path"
  [[ "$(gate_code "$path" "Cf-Access-Jwt-Assertion: $(token "$FOREIGN_DIR" owner@example.com)")" == "403" ]] || fail "gate accepted a foreign-key JWT on $path"
  [[ "$(gate_code "$path" "Cf-Access-Jwt-Assertion: $(token "$ACCESS_DIR" owner@example.com --aud other-app)")" == "403" ]] || fail "gate accepted a JWT for another application on $path"
  [[ "$(gate_code "$path" "Cf-Access-Jwt-Assertion: $(token "$ACCESS_DIR" intruder@example.com)")" == "403" ]] || fail "gate accepted another user on $path"
done
ok "gate refuses: no token, forged header, foreign key, wrong audience, user other than the linked Google account"
"${DC[@]}" exec -T setup python -c 'import socket; socket.getaddrinfo("gsc-bing", 8000)' 2> /dev/null \
  && fail "gsc-bing is reachable from the tunnel network"
"${DC[@]}" exec -T setup python -c 'import socket; socket.getaddrinfo("ga4", 8000)' 2> /dev/null \
  && fail "ga4 is reachable from the tunnel network"
"${DC[@]}" exec -T gate python -c 'import socket; socket.getaddrinfo("gsc-bing", 8000); socket.getaddrinfo("ga4", 8000)' \
  || fail "gate cannot reach the MCP servers"
ok "MCP servers reachable only through the gate (not on the tunnel network)"

echo "== Automatic restart after a change in /setup"
mcp_post() { # path json [curl args...]
  curl -fsS -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" "${ACCESS[@]}" --data "$2" "${@:3}" "$GATE$1"
}
mcp_open() { # path: opens an MCP session through the gate, prints its id
  local sid
  sid=$(mcp_post "$1" '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"e2e","version":"1.0.0"}}}' -D - -o /dev/null \
    | tr -d '\r' | awk 'tolower($1) == "mcp-session-id:" {print $2}')
  [[ -n "$sid" ]] || return 1
  mcp_post "$1" '{"jsonrpc":"2.0","method":"notifications/initialized"}' -o /dev/null -H "Mcp-Session-Id: $sid"
  echo "$sid"
}
mcp_tools() { # path session: prints the tools/list response
  mcp_post "$1" '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}' -H "Mcp-Session-Id: $2"
}
sid_g=$(mcp_open /gsc-bing/mcp) || fail "gsc-bing: cannot open a session"
sid_a=$(mcp_open /ga4/mcp) || fail "ga4: cannot open a session"
before_g=$(restarts gsc-bing); before_a=$(restarts ga4)
loc=$(post /setup/bing --data-urlencode "delete=1")
[[ "$loc" == *"msg="* ]] || fail "delete Bing key: $(urldecode "$loc")"
wait_restarted "$before_g" "$before_a"
node tests/mcp-smoke.mjs "$GATE/gsc-bing/mcp" 20 > /dev/null || fail "gsc-bing after restart"
ok "services restarted and serve again after the change"
grep -q '"sites_list"' <<< "$(mcp_tools /gsc-bing/mcp "$sid_g")" || fail "gsc-bing: session from before the restart is lost"
grep -q '"run_report"' <<< "$(mcp_tools /ga4/mcp "$sid_a")" || fail "ga4: session from before the restart is lost"
ok "MCP sessions opened before the restart still work"

echo "== Several Google accounts and Bing keys"
check_account_param() { # path label...: every tool has an optional `account` listing all the labels
  # (or only the Google ones, for tools that never use Bing, such as AdSense)
  local path=$1 sid out; shift
  sid=$(mcp_open "$path") && out=$(mcp_tools "$path" "$sid") || return 1
  python3 -c '
import json, sys
msgs = [json.loads(l[5:]) for l in sys.stdin if l.startswith("data:") and l[5:].strip()]
tools = next(m for m in msgs if m.get("id") == 2)["result"]["tools"]
labels = set(sys.argv[1:])
google = {label for label in labels if "@" in label}
bad = []
for t in tools:
    s = t["inputSchema"]
    a = s.get("properties", {}).get("account", {})
    if a.get("type") != "string" or set(a.get("enum", [])) not in ([labels] if t["name"] == "sites_list" else [labels, google]) or "account" in s.get("required", []):
        bad.append(t["name"])
sys.exit(f"account parameter missing or wrong on: {bad}" if bad or not tools else 0)' "$@" <<< "$out"
}
before_g=$(restarts gsc-bing); before_a=$(restarts ga4)
"${DC[@]}" exec -T setup python - <<PY
import hashlib, json, os, sys
sys.path.insert(0, "/app")
import app
email, key = "client@example.com", "E2ESECONDKEY9876543210"
gid, bid = (hashlib.sha256(v.encode()).hexdigest()[:12] for v in (email, key))
gfile, bfile = f"google/accounts/{gid}.json", f"bing_keys/{bid}"
put = lambda name, text: app._write_secret(os.path.join(app.DATA_DIR, name), text)
put(gfile, json.dumps({
    "type": "authorized_user",
    "client_id": "123-e2e.apps.googleusercontent.com",
    "client_secret": "GOCSPX-e2e",
    "refresh_token": "$FAKE_REFRESH_2",
}))
put("bing_api_key", "E2EFAKEKEY0123456789")
put(bfile, key)
cfg = app.load_setup()
cfg.update(extra_google_accounts=[{"id": gid, "email": email, "granted_scopes": app.SCOPES, "connected_at": "2026-01-01 00:00 UTC"}],
           bing_label="Bing 1", extra_bing_keys=[{"id": bid, "label": "Client X"}])
app.save_setup(cfg)
put("accounts.json", json.dumps({
    "google": [{"id": "primary", "label": "owner@example.com", "file": "google/authorized_user.json"},
               {"id": gid, "label": email, "file": gfile}],
    "bing": [{"id": "primary", "label": "Bing 1", "file": "bing_api_key"},
             {"id": bid, "label": "Client X", "file": bfile}],
}))
app.bump_version()
PY
wait_restarted "$before_g" "$before_a"
grep -q "client@example.com" <<< "$(curl -fsS "${ACCESS[@]}" http://127.0.0.1:18080/setup)" || fail "/setup does not list the second Google account"
ok "second Google account and second Bing key linked, services restarted"
check_account_param /gsc-bing/mcp owner@example.com client@example.com "Bing 1" "Client X" || fail "gsc-bing: account parameter"
check_account_param /ga4/mcp owner@example.com client@example.com || fail "ga4: account parameter"
ok "every tool takes an optional account, listing the linked accounts"
both() { printf '^(?=[\\s\\S]*%s)(?=[\\s\\S]*%s)(?=[\\s\\S]*(?:%s))' "$@"; } # regex: the 3 patterns, in any order
google_error='invalid_client|invalid_grant|unauthorized'
TOOL_CALL='{"name":"sites_list","arguments":{"engine":"google"}}' TOOL_EXPECT=$(both owner@example.com client@example.com "$google_error") \
  node tests/mcp-smoke.mjs "$GATE/gsc-bing/mcp" 20 sites_list || fail "sites_list does not cover both Google accounts"
TOOL_CALL='{"name":"sites_list","arguments":{"engine":"bing"}}' TOOL_EXPECT=$(both "Bing 1" "Client X" 'InvalidApiKey|Bing API error') \
  node tests/mcp-smoke.mjs "$GATE/gsc-bing/mcp" 20 || fail "sites_list does not cover both Bing keys"
TOOL_CALL='{"name":"get_account_summaries","arguments":{}}' TOOL_EXPECT=$(both owner@example.com client@example.com "$google_error") \
  node tests/mcp-smoke.mjs "$GATE/ga4/mcp" 8 || fail "get_account_summaries does not cover both Google accounts"
ok "sites_list and get_account_summaries query and merge every account"
TOOL_CALL='{"name":"sites_list","arguments":{"engine":"google","account":"client@example.com"}}' TOOL_EXPECT="$google_error" \
  node tests/mcp-smoke.mjs "$GATE/gsc-bing/mcp" 20 || fail "sites_list with an explicit account"
ok "a call with an explicit account goes through"

echo "== Google Ads (optional)"
curl -fsS -o /dev/null http://127.0.0.1:18004/google-ads/healthz 2>/dev/null && fail "google-ads serves although it is not enabled"
loc=$(post /setup/google-ads --data-urlencode "max_daily_budget=12,50")
[[ "$loc" == *"msg="* ]] || fail "enabling Google Ads: $(urldecode "$loc")"
wait_http http://127.0.0.1:18004/google-ads/healthz 120 || fail "google-ads did not start after its activation"
wait_http http://127.0.0.1:18001/gsc-bing/healthz 90 || fail "gsc-bing did not come back"
ok "google-ads starts once enabled on /setup"
loc=$(curl -sS -o /dev/null -w '%{redirect_url}' -b "$JAR" -c "$JAR" "${ACCESS[@]}" http://127.0.0.1:18080/setup/login)
[[ "$loc" == *"auth%2Fadwords"* ]] || fail "login does not ask for the Google Ads permission: $loc"
ok "Google login asks for the Google Ads permission"
# Both fake sign-ins are rejected by Google itself: the real client library reached it with the stored credentials.
TOOL_CALL='{"name":"list_accounts","arguments":{}}' TOOL_EXPECT=$(both owner@example.com client@example.com '"max_daily_budget":12.5') \
  node tests/mcp-smoke.mjs "$GATE/google-ads/mcp" 100 draft_google_ads_api_call || fail "google-ads MCP"
TOOL_CALL='{"name":"list_accounts","arguments":{}}' TOOL_EXPECT='OAuth client saved on /setup no longer exists|sign-in has expired' \
  node tests/mcp-smoke.mjs "$GATE/google-ads/mcp" 100 || fail "google-ads did not reach Google with the stored credentials"
ok "google-ads (through the gate): tools, both Google accounts, budget maximum of /setup"
[[ "$(gate_code /google-ads/mcp)" == "403" ]] || fail "gate let /google-ads/mcp through without a token"
for svc in gsc-bing ga4 setup; do
  "${DC[@]}" exec -T google-ads python -c "import socket; socket.getaddrinfo('$svc', 8000)" 2> /dev/null && fail "google-ads can reach $svc"
done
ok "google-ads: closed without a token, isolated from the other services"
loc=$(post /setup/google-ads-disable)
[[ "$loc" == *"msg="* ]] || fail "disabling Google Ads: $(urldecode "$loc")"
for _ in $(seq 1 60); do curl -fsS -o /dev/null http://127.0.0.1:18004/google-ads/healthz 2>/dev/null || break; sleep 1; done
sleep 8
curl -fsS -o /dev/null http://127.0.0.1:18004/google-ads/healthz 2>/dev/null && fail "google-ads still serves after being disabled"
wait_http http://127.0.0.1:18001/gsc-bing/healthz 90 || fail "gsc-bing did not come back"
ok "google-ads stops when it is disabled"

echo "== No secrets in images or logs"
for svc in setup gate gsc-bing ga4 google-ads; do
  docker image inspect -f '{{json .Config.Env}}' "mcp-seo-geo-stack/$svc:latest" | grep -Eqi 'token|secret|apikey|api_key' \
    && fail "$svc image env contains a secret-looking variable"
  docker run --rm --entrypoint sh "mcp-seo-geo-stack/$svc:latest" -c 'test -z "$(ls -A /data)"' || fail "$svc image ships data"
done
ok "images contain no credentials"
logs=$("${DC[@]}" logs --no-color setup gate gsc-bing ga4 google-ads)
grep -qF "$JWT" <<< "$logs" && fail "Access JWT found in logs"
grep -qF -e "$FAKE_REFRESH" -e "$FAKE_REFRESH_2" <<< "$logs" && fail "refresh token found in logs"
grep -qF -e E2EFAKEKEY0123456789 -e E2ESECONDKEY9876543210 <<< "$logs" && fail "Bing key found in logs"
grep -q '"tools":\[' <<< "$logs" && fail "MCP payloads found in logs"
ok "logs contain no token, key or MCP payload"

echo
echo "All $passed e2e checks passed."
