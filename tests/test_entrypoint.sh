#!/usr/bin/env bash
# Tests services/common/entrypoint.sh (launcher of the MCP services) without Docker.
#
#   bash tests/test_entrypoint.sh
#
# With a temporary DATA_DIR: when the launcher considers itself configured (REQUIRES), and which
# GOOGLE_APPLICATION_CREDENTIALS / BING_API_KEY it exports for a primary account only, an
# additional account only, or both. Also checks the stop on a .version change.
set -euo pipefail

ENTRYPOINT="$(cd "$(dirname "$0")/.." && pwd)/services/common/entrypoint.sh"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
passed=0 failed=0
PRIMARY=google/authorized_user.json
ID1=0123456789ab ID2=fedcba987654
# Expanded by the command that the launcher starts, not here.
# shellcheck disable=SC2016
SHOW='echo "google=${GOOGLE_APPLICATION_CREDENTIALS-unset} bing=${BING_API_KEY-unset} data=${DATA_DIR-unset}"'

# The launcher polls every 5 s: shorten its sleeps.
SLEEP="$(command -v sleep)"
mkdir "$WORK/bin"
printf '#!/bin/sh\nexec %s 0.1\n' "$SLEEP" > "$WORK/bin/sleep"
chmod +x "$WORK/bin/sleep"

check() { # name, expected, got
  if [[ "$2" == "$3" ]]; then
    passed=$((passed + 1)); echo "PASS  $1"
  else
    failed=$((failed + 1)); printf 'FAIL  %s\n      expected: %s\n      got:      %s\n' "$1" "$2" "$3"
  fi
}

new_data() { # file...: fresh DATA_DIR (space in its path), each file contains key-<its name>
  local f
  D="$(mktemp -d "$WORK/data XXXX")"
  for f in "$@"; do
    mkdir -p "$(dirname "$D/$f")"
    printf 'key-%s' "${f##*/}" > "$D/$f"
  done
}

launch() { # REQUIRES, command... (always called in a pipeline or in the background: exec)
  requires="$1"; shift
  unset GOOGLE_APPLICATION_CREDENTIALS BING_API_KEY
  export DATA_DIR="$D" REQUIRES="$requires" PATH="$WORK/bin:$PATH"
  exec sh "$ENTRYPOINT" "$@"
}

exported() { launch "$1" sh -c "$SHOW" 2> /dev/null < /dev/null | sed "s|$D|DATA|g"; }

waits() { # REQUIRES: "waiting" if the command is not started and SIGTERM ends the wait with code 0
  local pid code=0
  launch "$1" echo started > "$WORK/out" 2> "$WORK/err" &
  pid=$!
  "$SLEEP" 0.5
  kill -TERM "$pid" 2> /dev/null || true
  wait "$pid" || code=$?
  if [[ $code -eq 0 && ! -s "$WORK/out" ]] && grep -q /setup "$WORK/err"; then echo waiting; else echo "code $code, output: $(cat "$WORK/out")"; fi
}

# --- Readiness
new_data
check "nothing configured: google waits" waiting "$(waits google)"
check "nothing configured: google-or-bing waits" waiting "$(waits google-or-bing)"
new_data bing_api_key "bing_keys/$ID1"
check "Bing keys only: google waits" waiting "$(waits google)"
new_data "google/accounts/$ID1.json.tmp-0a1b2c3d" google/accounts/notes.json "bing_keys/$ID1.tmp-0a1b2c3d" bing_keys/0123
: > "$D/bing_keys/$ID2"
check "files being written, foreign or empty are ignored" waiting "$(waits google-or-bing)"

new_data "$PRIMARY"
check "Google Ads not enabled: google-ads waits" waiting "$(waits google-ads)"
new_data google_ads.json
check "Google Ads enabled without a Google account: google-ads waits" waiting "$(waits google-ads)"

# --- Exported environment
new_data "$PRIMARY" google_ads.json
check "Google Ads enabled" "google=DATA/$PRIMARY bing=unset data=DATA" "$(exported google-ads)"
new_data "$PRIMARY" bing_api_key
check "primary only" "google=DATA/$PRIMARY bing=key-bing_api_key data=DATA" "$(exported google)"
new_data "$PRIMARY"
check "primary Google only, no Bing key" "google=DATA/$PRIMARY bing=unset data=DATA" "$(exported google-or-bing)"
new_data bing_api_key
check "primary Bing only" "google=unset bing=key-bing_api_key data=DATA" "$(exported google-or-bing)"
new_data "google/accounts/$ID2.json" "google/accounts/$ID1.json" "bing_keys/$ID1"
check "additional only (google)" "google=DATA/google/accounts/$ID1.json bing=key-$ID1 data=DATA" "$(exported google)"
check "additional only (google-or-bing)" "google=DATA/google/accounts/$ID1.json bing=key-$ID1 data=DATA" "$(exported google-or-bing)"
new_data "bing_keys/$ID2"
check "additional Bing key only" "google=unset bing=key-$ID2 data=DATA" "$(exported google-or-bing)"
new_data "$PRIMARY" bing_api_key "google/accounts/$ID1.json" "bing_keys/$ID1"
check "both: the primary wins" "google=DATA/$PRIMARY bing=key-bing_api_key data=DATA" "$(exported google-or-bing)"

# --- Configured while waiting, then stopped by a .version change
new_data
launch google sh -c "$SHOW; exec $SLEEP 30" > "$WORK/out" 2> "$WORK/err" &
pid=$!
"$SLEEP" 0.5
mkdir -p "$D/google/accounts"
echo '{}' > "$D/google/accounts/$ID1.json"
"$SLEEP" 1
check "starts once an additional account appears" "google=$D/google/accounts/$ID1.json bing=unset data=$D" "$(cat "$WORK/out")"
echo 2 > "$D/.version"
code=0
wait "$pid" || code=$?
check ".version change stops the service (Docker restarts it)" "0 1" "$code $(grep -c 'redémarrage du service' "$WORK/err")"

echo
echo "$passed/$((passed + failed)) checks passed"
[[ $failed -eq 0 ]]
