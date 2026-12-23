#!/bin/sh
# Lanceur commun aux services MCP (gsc-bing, ga4, google-ads).
#
# 1. Attend que la page /setup ait écrit les identifiants dans le volume /data.
# 2. Exporte GOOGLE_APPLICATION_CREDENTIALS (fichier "authorized_user") et
#    BING_API_KEY, que lisent search-console-mcp et analytics-mcp : compte principal,
#    sinon le premier compte supplémentaire. Le choix entre plusieurs comptes est fait
#    par mux.mjs, à partir de $DATA_DIR/accounts.json.
# 3. Lance la commande (supergateway) et surveille /data/.version : quand /setup
#    modifie la configuration, le processus s'arrête et Docker relance le
#    conteneur (restart: unless-stopped), qui relit les nouveaux identifiants.
#    Aucun accès au socket Docker n'est nécessaire.
set -eu

export DATA_DIR="${DATA_DIR:-/data}"
GOOGLE_CRED="$DATA_DIR/google/authorized_user.json"
BING_FILE="$DATA_DIR/bing_api_key"
VERSION_FILE="$DATA_DIR/.version"
# google : le service a besoin du jeton Google (ga4)
# google-or-bing : l'un ou l'autre suffit (gsc-bing)
# google-ads : le jeton Google, et Google Ads activé sur /setup (google-ads)
REQUIRES="${REQUIRES:-google}"

log() { echo "[entrypoint] $*" >&2; }

# credential <fichier principal> <dossier des supplémentaires> <suffixe> : affiche le
# premier fichier utilisable. Les noms sont <12 chiffres hexadécimaux><suffixe> ; tout
# autre fichier (écriture en cours par /setup) est ignoré.
credential() {
  if [ -s "$1" ]; then
    echo "$1"
    return 0
  fi
  for file in "$2"/*"$3"; do
    id="${file##*/}"
    id="${id%"$3"}"
    case "$id" in *[!0123456789abcdef]*) continue ;; esac
    if [ "${#id}" -eq 12 ] && [ -s "$file" ]; then
      echo "$file"
      return 0
    fi
  done
  return 1
}

google_credential() { credential "$GOOGLE_CRED" "$DATA_DIR/google/accounts" .json; }
bing_credential() { credential "$BING_FILE" "$DATA_DIR/bing_keys" ""; }

ready() {
  case "$REQUIRES" in
    google) google_credential > /dev/null ;;
    google-ads) [ -s "$DATA_DIR/google_ads.json" ] && google_credential > /dev/null ;;
    google-or-bing) google_credential > /dev/null || bing_credential > /dev/null ;;
    *) log "REQUIRES invalide : $REQUIRES"; exit 2 ;;
  esac
}

version() { cat "$VERSION_FILE" 2>/dev/null || echo none; }

stop_requested=0
trap 'stop_requested=1' TERM INT

if ! ready; then
  [ "$REQUIRES" != google-ads ] || log "Google Ads est facultatif : il s'active sur /setup."
  log "Configuration absente : ouvrez https://<votre-domaine>/setup pour connecter Google et saisir la clé Bing."
  while ! ready; do
    sleep 5 &
    wait $! || true
    [ "$stop_requested" -eq 1 ] && exit 0
  done
  log "Configuration détectée."
fi

if cred="$(google_credential)"; then
  export GOOGLE_APPLICATION_CREDENTIALS="$cred"
else
  unset GOOGLE_APPLICATION_CREDENTIALS 2>/dev/null || true
fi

if cred="$(bing_credential)"; then
  BING_API_KEY="$(cat "$cred")"
  export BING_API_KEY
fi

started="$(version)"
"$@" &
child=$!

while kill -0 "$child" 2>/dev/null; do
  sleep 5 &
  wait $! || true
  if [ "$stop_requested" -eq 1 ]; then
    kill -TERM "$child" 2>/dev/null || true
    wait "$child" || true
    exit 0
  fi
  if [ "$(version)" != "$started" ]; then
    log "Configuration modifiée depuis /setup : redémarrage du service."
    kill -TERM "$child" 2>/dev/null || true
    wait "$child" || true
    exit 0
  fi
done

set +e
wait "$child"
code=$?
log "Le serveur s'est arrêté (code $code)."
exit "$code"
