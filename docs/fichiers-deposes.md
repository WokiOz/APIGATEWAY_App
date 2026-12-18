# Exposer un fichier déposé

Certaines données ne viennent pas d'une API : un job Rundeck exporte la liste de ses jobs, un
script nocturne produit un inventaire. Le producteur **dépose un fichier JSON sur le serveur** ;
la gateway l'expose derrière une route, avec les mêmes contrôles d'accès que n'importe quelle
autre, et peut le valider, le transformer et le mettre en cache.

```
producteur ──écrit──▶ files/inventaire/serveurs.json ──lu par──▶ gateway ──▶ consommateur
 (job, script)           (dossier du serveur)                  (route local_file)  (X-API-Key)
```

La référence complète est dans le [README](../README.md#fichiers-déposés) ; ce guide met en place
un exemple de bout en bout : **l'inventaire des serveurs**, déposé chaque nuit, servi tel quel et
sous forme de menu.

| Étape | Ce que vous faites |
|---|---|
| 1 | Décrire le format du fichier : un JSON Schema |
| 2 | Écrire les routes (dépôt de configuration) |
| 3 | Écrire le producteur : dépôt atomique, droits lisibles |
| 4 | Préparer le serveur : qui peut écrire dans `files/` |
| 5 | Surveiller |

## 1. Décrire le format : `schemas/`

Un schéma est facultatif, mais c'est lui qui garantit qu'un fichier de forme inattendue (le
producteur a changé, un export a échoué à moitié) **n'est jamais servi** : la version précédente
reste en ligne. `schemas/inventaire-serveurs.json` :

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "description": "Inventaire des serveurs : un tableau, un objet par serveur.",
  "type": "array",
  "items": {
    "type": "object",
    "required": ["hostname", "env"],
    "properties": {
      "hostname": { "type": "string", "minLength": 1 },
      "env": { "enum": ["dev", "test", "prod"] },
      "cpu": { "type": "integer", "minimum": 1 }
    }
  }
}
```

Les messages d'erreur disent **où** (`/12/env`) et **quelle règle**, jamais quelle valeur : un
fichier déposé peut contenir des données sensibles, les logs n'en reçoivent aucune.

## 2. Écrire les routes

Une route `local_file` remplace `upstream` : aucun appel réseau, le fichier est lu sur le disque.
`routes/inventaire/serveurs.json` sert le fichier **tel que le producteur l'a écrit** :

```json
{
  "description": "Inventaire des serveurs, déposé chaque nuit par le job « inventaire ».",
  "path": "/inventaire/serveurs",
  "local_file": "inventaire/serveurs.json",
  "schema": "schemas/inventaire-serveurs.json"
}
```

`local_file` est relatif au dossier `files/` du serveur. Un paramètre du chemin peut y figurer
(`inventaire/{site}/serveurs.json`) : le nom du fichier est toujours construit par la route, jamais
par le client, qui ne peut pas sortir de `files/` (`..`, `/` et `\` sont refusés). Seuls les
fichiers qu'une route désigne sont exposés.

Une seconde route sur le **même fichier** peut en tirer un menu pour un formulaire : seuls les
serveurs de production, triés, avec l'option « Tous » en tête. `routes/inventaire/serveurs-prod.json` :

```json
{
  "description": "Menu des serveurs de production : [{name, value}] avec l'option « Tous » en tête.",
  "path": "/inventaire/serveurs/prod",
  "local_file": "inventaire/serveurs.json",
  "schema": "schemas/inventaire-serveurs.json",
  "cache_ttl": 300,
  "transform": "[?env == 'prod'].{name: hostname, value: hostname} | sort_by(@, &name)",
  "inject_data": { "prepend": [{ "name": "Tous", "value": "" }] }
}
```

`transform` (JMESPath), `inject_data` et `transform_python` s'appliquent comme pour une réponse
d'API. `cache_ttl` ne s'accepte qu'avec l'un d'eux : il garde le **résultat transformé**, jamais au-delà
d'une nouvelle version du fichier. Comme toute route, celles-ci sont fermées : ajoutez
`/inventaire/*` à la liste `routes` des consommateurs concernés (`clients/`).

Les champs qui n'ont de sens que pour un appel amont (`headers`, `auth`, `retries`, `pagination`…)
sont refusés sur une route `local_file`.

## 3. Écrire le producteur

La gateway relit un fichier dès qu'il change. Un producteur qui écrit **directement** dans
`serveurs.json` peut être lu à moitié écrit : la gateway le voit (JSON invalide) et garde la version
précédente, mais le plus propre est d'écrire à côté puis de **renommer**, ce qui est atomique sur un
même disque. Un fichier `.tmp` n'est jamais servi. Fin du job « inventaire » :

```bash
#!/bin/sh
set -eu
DEST="/srv/apigw/files/inventaire/serveurs.json"
mkdir -p "$(dirname "$DEST")"
TMP="$DEST.tmp"
mon_inventaire > "$TMP"      # votre commande : elle écrit le JSON sur sa sortie standard
chmod 644 "$TMP"             # mktemp crée en 0600 : le conteneur (utilisateur 10001) ne le lirait pas
mv -f "$TMP" "$DEST"         # remplacement atomique : jamais de fichier à moitié écrit
```

Règles à connaître :

- **Droits** : le conteneur lit en tant qu'utilisateur `10001`, qui n'est ni le propriétaire ni dans
  son groupe : fichiers en `644`, dossiers en `755`.
- **Contenu** : UTF-8, du JSON strict (ni `NaN` ni `Infinity`), plus petit que `MAX_FILE_SIZE_MB`
  (10 Mo par défaut). Un fichier vide, trop gros ou invalide est refusé.
- **Un sous-dossier par producteur** : leurs fichiers ne se marchent pas dessus.
- **Changer le format d'un fichier** : un schéma modifié juge les fichiers à nouveau, et un fichier
  qui ne respecte pas le nouveau schéma répond 502, sans « dernière version valide ». Faites d'abord
  accepter les deux formats au schéma (`anyOf`), déployez-le, changez le producteur, puis resserrez le schéma.

## 4. Préparer le serveur

`files/` est monté en **lecture seule** dans le conteneur : la gateway ne peut rien y écrire. Seuls les
producteurs y écrivent, et **ils doivent être de confiance** (un producteur qui écrit dans `files/` choisit
ce que la gateway lit).

Avec le déploiement Ansible de ce dépôt, deux réglages de `deploy/vars.yml` disent qui peut écrire :

```yaml
apigw_files_group: rundeck     # le groupe du compte qui exécute les jobs
apigw_files_mode: "2775"       # le groupe écrit ; setgid : les sous-dossiers gardent ce groupe
```

Sans Ansible : `chgrp rundeck files && chmod 2775 files`. Avec SELinux (Podman sur RHEL, Fedora…), le
montage porte l'option `z` (`APIGW_MOUNT_OPTS=,z` dans `.env`, voir
[le déploiement](deploiement.md)). Les fichiers déposés ne sont ni sauvegardés ni gérés par le
dépôt de configuration : c'est la production du producteur.

## 5. Surveiller

Un client qui appelle la route reçoit le fichier, avec un `ETag` : il peut le revalider sans le
retélécharger (`If-None-Match` → `304`).

```bash
curl -i -H "X-API-Key: $CLE" https://gateway.example.com/inventaire/serveurs
```

| Situation | Ce que reçoit le client | Où le voir |
|---|---|---|
| Fichier valide | 200, tout de suite après le dépôt | log `fichier déposé chargé` |
| Mise à jour invalide, une version valide connue | **200 avec la dernière version valide** | log `fichier déposé refusé` (une fois), `file_stale` dans la ligne `request` ; `/health` : `files.errors` et `degraded` |
| Fichier invalide dès sa première lecture | **502 `file_invalid`** | idem |
| Fichier absent, nom caché ou `.tmp` | 404 `file_not_found` | la ligne `request` porte `file` |

`/_admin/routes/details` donne, pour chaque fichier lu, sa taille, sa date, sa `version` (début du
SHA-256) et son état : `ok`, `stale` (la dernière version est refusée, la précédente reste servie),
`refused` ou `not_loaded`. Alertez sur `/health` : un `degraded` avec `files.errors` signifie que **le
producteur a un problème** (le client, lui, reçoit encore des données, mais périmées).

La dernière version valide est gardée **en mémoire** : elle est perdue au redémarrage de la
gateway. Le dépannage détaillé (droits, JSON invalide, schéma, ancienne version servie) est dans le
[README](../README.md#dépannage-1), section « Fichiers déposés ».

## Pour aller plus loin

- [Ajouter une route](ajouter-une-route.md) : de la pull request à la production.
- [Sécurité](securite.md) : pourquoi `files/` est en lecture seule, et à qui le confier.
- Un exemple complet est dans `config/` : `routes/rundeck/export.json`, `routes/rundeck/jobs.json`
  et `schemas/rundeck-export.schema.json`.
