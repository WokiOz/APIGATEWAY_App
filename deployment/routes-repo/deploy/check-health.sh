#!/usr/bin/env bash
# Vérifie, depuis le serveur, que la gateway répond « ok » sur /health.
#
#   deploy/check-health.sh utilisateur@serveur [port]        (port : 18007 par défaut)
#
# À lancer après une synchronisation : la gateway recharge seule la configuration, et /health dit
# si elle l'a acceptée. « degraded » veut dire qu'un secret manque (routes.degraded), qu'un
# consommateur n'a pas de clé utilisable (clients.degraded) ou qu'un fichier est refusé
# (routes.errors, auth.errors, clients.errors, files.errors). /health ne contient que des compteurs.
#
# Variables d'environnement :
#   RSYNC_RSH      commande ssh à utiliser (la même que pour sync-config.sh) ; sinon « ssh »
#   HEALTH_WAIT    secondes d'attente maximum avant d'abandonner (30 par défaut)
#   HEALTH_SETTLE  secondes d'attente avant la première mesure (3 par défaut) : laisse à la gateway
#                  le temps de voir les fichiers (RELOAD_DEBOUNCE_MS, 0,3 s par défaut)
#   HEALTH_INTERVAL  secondes entre deux mesures (2 par défaut)
#
# Le serveur doit disposer de curl, et la machine qui lance ce script de python3.
set -euo pipefail

fail() {
  echo "ERREUR : $*" >&2
  exit 1
}

if [ "$#" -lt 1 ] || [ "$#" -gt 2 ]; then
  echo "Usage : $0 utilisateur@serveur [port]" >&2
  exit 2
fi
target="$1"
port="${2:-18007}"
wait_s="${HEALTH_WAIT:-30}"
settle="${HEALTH_SETTLE:-3}"
interval="${HEALTH_INTERVAL:-2}"
for value in "$port" "$wait_s" "$settle" "$interval"; do
  case "$value" in
    '' | *[!0-9]*)
      echo "ERREUR : nombre entier attendu, reçu : $value" >&2
      exit 2
      ;;
  esac
done

read -r -a ssh_cmd <<<"${RSYNC_RSH:-ssh}"

sleep "$settle"
deadline=$((SECONDS + wait_s))
body=""
while :; do
  rc=0
  # Pas d'option -f : sur une erreur (503), /health renvoie quand même son JSON, que l'on veut voir.
  body=$("${ssh_cmd[@]}" "$target" "curl -sS --max-time 5 http://127.0.0.1:${port}/health") || rc=$?
  if [ "$rc" -eq 255 ]; then
    fail "connexion SSH impossible (voir ci-dessus)."
  fi
  if [ "$rc" -eq 0 ]; then
    status=$(python3 -c '
import json
import sys

try:
    print(json.load(sys.stdin).get("status", ""))
except (ValueError, AttributeError):
    print("")
' <<<"$body")
    if [ "$status" = "ok" ]; then
      echo "La gateway répond « ok » : $body"
      exit 0
    fi
  fi
  if [ "$SECONDS" -ge "$deadline" ]; then
    break
  fi
  sleep "$interval"
done

if [ -n "$body" ]; then
  echo "La gateway n'est pas « ok » après ${wait_s} s : $body" >&2
  echo "  routes.degraded ou clients.degraded : un secret ou une clé manque sur le serveur ;" >&2
  echo "  routes.errors, auth.errors, clients.errors ou files.errors : un fichier est refusé ;" >&2
  echo "  le détail est dans les logs du conteneur et dans /_admin/routes (clé d'administration)." >&2
  exit 1
fi
fail "la gateway ne répond pas sur 127.0.0.1:${port} depuis le serveur (conteneur arrêté ? autre port ?)."
