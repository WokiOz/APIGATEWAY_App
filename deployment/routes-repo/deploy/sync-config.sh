#!/usr/bin/env bash
# Envoie routes/, auth/, clients/ et schemas/ dans le dossier config/ du serveur.
# La gateway recharge seule la configuration : aucun redémarrage.
#
#   deploy/sync-config.sh [--dry-run] utilisateur@serveur:/srv/apigw/config
#
#   --dry-run   montre ce qui changerait, sans rien envoyer
#
# Variables d'environnement :
#   MAX_DELETE   nombre maximal de fichiers qu'une synchronisation peut supprimer sur le serveur
#                (20 par défaut). Au-delà, rien n'est envoyé.
#   RSYNC_RSH    commande ssh à utiliser, comme pour rsync (ex. « ssh -i ~/.ssh/deploy »).
#
# Ce que fait le script, et pourquoi :
#   - Seuls les fichiers .json de ces quatre dossiers sont concernés. Le reste de config/, et tout
#     fichier caché, n'est jamais envoyé ni supprimé.
#   - Les fichiers sont comparés par leur contenu (pas par leur date) : sans changement, rien n'est
#     touché.
#   - --delay-updates met tous les fichiers en place à la fin du transfert, et --delete-delay ne
#     supprime qu'ensuite : la gateway ne lit jamais une configuration à moitié envoyée.
#   - Supprimer un fichier du dépôt le supprime du serveur : retirer un consommateur (clients/)
#     retire bien son accès.
#   - Droits imposés (dossiers 755, fichiers 644), quel que soit l'umask du serveur : l'utilisateur
#     du conteneur doit pouvoir lire.
#
# Garde-fous : le script s'arrête sans rien envoyer s'il ne trouve aucune route (une copie vide
# effacerait toute la configuration), s'il trouve un lien symbolique, ou s'il doit supprimer plus
# de MAX_DELETE fichiers sur le serveur.
set -euo pipefail

fail() {
  echo "ERREUR : $*" >&2
  exit 1
}

dry_run=false
if [ "${1:-}" = "--dry-run" ]; then
  dry_run=true
  shift
fi
if [ "$#" -ne 1 ]; then
  echo "Usage : $0 [--dry-run] utilisateur@serveur:/srv/apigw/config" >&2
  exit 2
fi

dest="${1%/}"
case "$dest" in
  */config) ;;
  *)
    echo "ERREUR : la destination doit être le dossier config/ du serveur (…/config), reçu : $dest" >&2
    exit 2
    ;;
esac

max_delete="${MAX_DELETE:-20}"
case "$max_delete" in
  '' | *[!0-9]*)
    echo "ERREUR : MAX_DELETE doit être un nombre entier, reçu : $max_delete" >&2
    exit 2
    ;;
esac

cd "$(dirname "$0")/.." # racine du dépôt de routes

kinds=(routes auth clients schemas)

# Garde-fou 1 : sans aucune route, la synchronisation viderait routes/ sur le serveur.
if [ ! -d routes ] || [ -z "$(find routes -type f -name '*.json' ! -path '*/.*' -print -quit)" ]; then
  fail "aucune route (routes/**/*.json) dans ce dépôt : la synchronisation viderait la configuration du serveur. Pour retirer toutes les routes volontairement, supprimez-les sur le serveur."
fi

# Git ne garde pas les dossiers vides : sans fichier, auth/ ou clients/ disparaît du dépôt. Il doit
# quand même être vidé sur le serveur, sinon le dernier consommateur retiré garderait son accès.
for kind in "${kinds[@]}"; do
  [ -d "$kind" ] || mkdir "$kind"
done

# Garde-fou 2 : un lien symbolique serait ignoré en silence (« validé mais pas déployé »).
links=$(find "${kinds[@]}" -type l)
if [ -n "$links" ]; then
  printf '%s\n' "$links" >&2
  fail "liens symboliques refusés (ci-dessus) : remplacez-les par des fichiers."
fi

rules=(--exclude='.*')
for kind in "${kinds[@]}"; do
  rules+=(--include="/$kind/" --include="/$kind/**/" --include="/$kind/**.json")
done
rules+=(--exclude='*')

opts=(-rpc --delay-updates --delete-delay "--chmod=D755,F644" --timeout=120 "${rules[@]}")

# Essai à blanc : ce qui serait envoyé, et surtout ce qui serait supprimé.
if ! plan=$(rsync "${opts[@]}" --dry-run --itemize-changes ./ "$dest/"); then
  fail "rsync a échoué (voir ci-dessus). Le dossier config/ existe-t-il sur le serveur ? Lancez d'abord le déploiement de la pile (Ansible), qui le crée."
fi
# rsync annonce « created directory » quand la destination n'existe pas : le serveur n'a pas été
# préparé. On s'arrête plutôt que de laisser rsync créer config/ avec les droits de l'utilisateur.
if grep -q '^created directory' <<<"$plan"; then
  fail "le dossier config/ n'existe pas sur le serveur. Lancez d'abord le déploiement de la pile (Ansible), qui le prépare."
fi
if [ -z "$plan" ]; then
  echo "Le serveur est déjà à jour : rien à envoyer."
  exit 0
fi

printf '%s\n' "$plan"
# Les dossiers vidés (lignes qui finissent par « / ») ne comptent pas : on compte des fichiers.
deletions=$(grep -c '^\*deleting .*[^/]$' <<<"$plan" || true)
sends=$(grep -c '^[<>]f' <<<"$plan" || true)
echo "À envoyer : $sends fichier(s). À supprimer : $deletions fichier(s) (maximum autorisé : $max_delete)."

# Garde-fou 3 : une suppression massive est presque toujours une erreur (mauvaise branche, dépôt
# tronqué). rsync --max-delete n'est PAS un garde-fou : il supprime jusqu'à la limite puis s'arrête,
# ce qui laisserait le serveur à moitié nettoyé. D'où l'essai à blanc.
if [ "$deletions" -gt "$max_delete" ]; then
  fail "$deletions fichier(s) à supprimer sur le serveur, plus que le maximum ($max_delete) : rien n'a été envoyé. Si c'est voulu, relancez avec MAX_DELETE=$deletions (ou plus)."
fi

if $dry_run; then
  echo "(essai à blanc : rien n'a été envoyé)"
  exit 0
fi

rsync "${opts[@]}" ./ "$dest/"
echo "Synchronisation terminée."
