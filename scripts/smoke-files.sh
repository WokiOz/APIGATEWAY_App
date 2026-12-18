#!/bin/sh
# Contrôle de bout en bout des fichiers déposés, contre une gateway en marche (CI : conteneur
# durci ; en local : un `python -m apigw`).
#
#   scripts/smoke-files.sh URL DOSSIER_FILES
#
# La gateway doit avoir une route PUBLIQUE :
#   {"path": "/files/{project}", "local_file": "{project}/export.json", "public": true}
# et lire DOSSIER_FILES (le même dossier, vu de son côté). Le script joue le producteur : il
# dépose les fichiers comme le README le conseille (écrire à côté, chmod 644, puis mv).
set -eu

URL=${1:?URL de la gateway, ex. http://127.0.0.1:18007}
FILES=${2:?dossier FILES_DIR vu depuis cette machine}
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

fail() { echo "ÉCHEC : $*" >&2; exit 1; }
ok() { echo "ok : $*"; }

# drop CONTENU : dépôt atomique de {FILES}/demo/export.json
drop() {
  mkdir -p "$FILES/demo"
  chmod 755 "$FILES/demo"
  printf '%s' "$1" > "$FILES/demo/export.json.tmp"
  chmod 644 "$FILES/demo/export.json.tmp"
  mv -f "$FILES/demo/export.json.tmp" "$FILES/demo/export.json"
}

# get CHEMIN [option curl…] : affiche le statut ; corps dans $WORK/body, en-têtes dans $WORK/head
get() {
  path=$1
  shift
  rm -f "$WORK/body" "$WORK/head"  # curl n'écrit rien sur un 304 : pas de corps d'une réponse précédente
  curl -sS -o "$WORK/body" -D "$WORK/head" -w '%{http_code}' "$@" "$URL$path"
}

# header NOM : valeur d'un en-tête de la dernière réponse
header() {
  tr -d '\r' < "$WORK/head" | awk -F': ' -v want="$1" 'tolower($1) == want { print $2; exit }'
}

# expect_body ATTENDU : le corps de la dernière réponse (quelques essais : le montage peut tarder)
expect_body() {
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    status=$(get /files/demo)
    if [ "$status" = 200 ] && [ "$(cat "$WORK/body")" = "$1" ]; then return 0; fi
    sleep 0.5
  done
  fail "corps attendu $1, reçu (statut $status) : $(cat "$WORK/body")"
}

V1='{"version": 1}'
V2='{"version": 2, "jobs": ["a", "b"]}'

# 1. un fichier déposé est servi tel quel, avec de quoi ne pas le retélécharger
drop "$V1"
expect_body "$V1"
ETAG1=$(header etag)
[ -n "$ETAG1" ] || fail "pas d'ETag"
[ -n "$(header last-modified)" ] || fail "pas de Last-Modified"
[ "$(header cache-control)" = "no-cache" ] || fail "Cache-Control : $(header cache-control)"
ok "fichier servi tel quel ($ETAG1)"

# 2. le client qui a déjà cette version reçoit un 304 sans corps
status=$(get /files/demo -H "If-None-Match: $ETAG1")
[ "$status" = 304 ] || fail "If-None-Match : statut $status au lieu de 304"
[ ! -s "$WORK/body" ] || fail "un 304 ne doit pas avoir de corps"
ok "304 sur If-None-Match"

# 3. un nouveau dépôt atomique est vu aussitôt, avec un nouvel ETag
drop "$V2"
expect_body "$V2"
ETAG2=$(header etag)
[ "$ETAG2" != "$ETAG1" ] || fail "l'ETag n'a pas changé avec le contenu"
status=$(get /files/demo -H "If-None-Match: $ETAG1")
[ "$status" = 200 ] || fail "l'ancien ETag devait donner 200, pas $status"
ok "nouveau dépôt vu tout de suite"

# 4. un dépôt invalide ne remplace pas la dernière version valide
drop '{"version": 3, "jobs": ['
expect_body "$V2"
ok "dépôt invalide : la dernière version valide reste en service"

# 5. un fichier qui n'a pas de route, ou un nom suspect, ne sort jamais
printf '%s' '{"secret": true}' > "$FILES/demo/secret.json"
chmod 644 "$FILES/demo/secret.json"
for path in /files/demo/secret.json /files/..%2Fdemo /files/.git /files/x.tmp; do
  status=$(get "$path")
  case $status in
    400|401|404) ;;
    *) fail "$path : statut $status" ;;
  esac
done
ok "rien d'autre que les fichiers désignés n'est servi"

# 6. fichier supprimé : 404 ; redéposé : de nouveau servi
rm -f "$FILES/demo/export.json"
status=$(get /files/demo)
[ "$status" = 404 ] || fail "fichier supprimé : statut $status au lieu de 404"
drop "$V1"
expect_body "$V1"
ok "suppression puis nouveau dépôt"

echo "Fichiers déposés : tout est bon."
