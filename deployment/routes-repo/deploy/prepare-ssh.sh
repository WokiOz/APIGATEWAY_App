#!/usr/bin/env bash
# Prépare la connexion SSH d'un workflow : écrit la clé privée et known_hosts dans ~/.ssh, puis
# affiche sur la sortie standard les variables à ajouter à $GITHUB_ENV pour les étapes suivantes :
#
#   deploy/prepare-ssh.sh >> "$GITHUB_ENV"
#
# Variables d'entrée (le workflow les tire des variables et secrets du dépôt) :
#   DEPLOY_HOST   nom ou adresse du serveur          variable APIGW_DEPLOY_HOST
#   DEPLOY_USER   utilisateur SSH                    variable APIGW_DEPLOY_USER
#   SSH_KEY       clé privée au format OpenSSH       secret   APIGW_DEPLOY_SSH_KEY
#   KNOWN_HOSTS   empreinte(s) du serveur            variable APIGW_DEPLOY_KNOWN_HOSTS
#   SSH_PORT      port SSH (22 par défaut)           variable APIGW_DEPLOY_SSH_PORT
#
# Variables affichées :
#   DEPLOY_TARGET            utilisateur@serveur
#   RSYNC_RSH                la commande ssh complète (lue par rsync et par check-health.sh)
#   DEPLOY_SSH_KEY_FILE      la clé privée écrite
#   DEPLOY_KNOWN_HOSTS_FILE  le known_hosts écrit
#
# Le serveur n'est jamais accepté « sur parole » (StrictHostKeyChecking=yes) : sans empreinte
# connue, rien ne part. La clé privée n'est jamais affichée.
set -euo pipefail

fail() {
  echo "ERREUR : $*" >&2
  exit 1
}

host="${DEPLOY_HOST:-}"
user="${DEPLOY_USER:-}"
key="${SSH_KEY:-}"
known_hosts="${KNOWN_HOSTS:-}"
port="${SSH_PORT:-22}"

[ -n "$host" ] || fail "variable APIGW_DEPLOY_HOST manquante (nom ou adresse du serveur)."
[ -n "$user" ] || fail "variable APIGW_DEPLOY_USER manquante (utilisateur SSH)."
[ -n "$key" ] || fail "secret APIGW_DEPLOY_SSH_KEY manquant (clé privée de déploiement)."
[ -n "$known_hosts" ] || fail "variable APIGW_DEPLOY_KNOWN_HOSTS manquante : lancez « ssh-keyscan -t ed25519 $host », vérifiez l'empreinte sur le serveur, puis collez la ligne obtenue."

# Ces valeurs finissent sur une ligne de commande et dans un inventaire : on n'accepte que des
# caractères sans signification pour un shell ou pour YAML.
[[ "$host" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]] || fail "APIGW_DEPLOY_HOST n'est pas un nom de serveur ou une adresse IPv4 valide."
[[ "$user" =~ ^[A-Za-z_][A-Za-z0-9_.-]{0,31}$ ]] || fail "APIGW_DEPLOY_USER n'est pas un nom d'utilisateur valide."
[[ "$port" =~ ^[0-9]{1,5}$ ]] && [ "$port" -ge 1 ] && [ "$port" -le 65535 ] || fail "APIGW_DEPLOY_SSH_PORT doit être un port entre 1 et 65535."

umask 077
ssh_dir="$HOME/.ssh"
mkdir -p "$ssh_dir"
key_file="$ssh_dir/apigw_deploy"
known_hosts_file="$ssh_dir/apigw_known_hosts"
# Les secrets collés depuis Windows portent parfois des fins de ligne \r. La substitution de
# commande retire aussi les retours à la ligne finaux : le fichier en reçoit exactement un.
key="$(printf '%s' "${key//$'\r'/}")"
known_hosts="$(printf '%s' "${known_hosts//$'\r'/}")"
printf '%s\n' "$key" >"$key_file"
printf '%s\n' "$known_hosts" >"$known_hosts_file"

if command -v ssh-keygen >/dev/null 2>&1; then
  # -P "" : une clé protégée par une phrase secrète est refusée au lieu de bloquer en attendant sa saisie.
  ssh-keygen -y -P "" -f "$key_file" >/dev/null 2>&1 \
    || fail "la clé privée APIGW_DEPLOY_SSH_KEY est illisible ou protégée par une phrase secrète : utilisez une clé OpenSSH sans phrase secrète, réservée au déploiement."
fi

ssh_opts="-o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=$known_hosts_file"
echo "DEPLOY_TARGET=$user@$host"
echo "RSYNC_RSH=ssh -i $key_file -p $port $ssh_opts"
echo "DEPLOY_SSH_KEY_FILE=$key_file"
echo "DEPLOY_KNOWN_HOSTS_FILE=$known_hosts_file"
echo "SSH prêt : $user@$host (port $port), serveur vérifié par son empreinte." >&2
