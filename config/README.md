# Configuration de l'API gateway

Ce dossier est prêt à devenir **son propre dépôt Git** (par exemple `APIGATEWAY_Routes`) :
toute modification passe par une pull request relue, puis est déployée sans redémarrage.

```
config/
├── routes/        une route = un fichier JSON (sous-dossiers libres, ex. routes/github/…)
├── auth/          un fournisseur d'authentification amont = un fichier JSON (facultatif)
├── clients/       un consommateur de la gateway = un fichier JSON : sa clé et ses routes
└── schemas/       un JSON Schema par sorte de fichier déposé (facultatif)
```

Le nom du fichier (sans `.json`) est l'identifiant de la route : `routes/github/rate-limit.json`
devient `github/rate-limit` dans les logs. Un fournisseur se désigne par son champ `name` :
une route écrit `"auth": "aria"` pour utiliser `auth/aria.json`.

Les fichiers cachés (commençant par un point) sont ignorés. Un fichier invalide est refusé avec
une erreur dans les logs, sans toucher aux autres routes ; s'il était déjà chargé, sa dernière
version valide reste en service.

Les routes ne contiennent **jamais** de valeur secrète, seulement des références
`${secret:NOM}` (voir « Secrets » dans le README du code). Un en-tête `Authorization`,
`X-API-Key`… écrit en clair est refusé au chargement.

## Qui peut appeler quoi : `clients/`

Toute route est **fermée par défaut** : sans clé d'API valide, la gateway répond 401. Chaque
consommateur (Rundeck, un job CI, un portail…) a son fichier dans `clients/` : sa clé et les
chemins qu'il peut appeler. La clé n'est jamais écrite dans le fichier, seulement le nom du secret :

```json
{
  "name": "rundeck",
  "description": "Jobs Rundeck : routes GitHub et Rundeck.",
  "key": "${secret:CLIENT_RUNDECK_KEY}",
  "routes": ["/github/*", "/rundeck/*"]
}
```

- `routes` : des chemins où `*` remplace n'importe quelle suite de caractères (`/github/*` couvre
  `/github/rate-limit` et `/github/orgs/acme/repos`, pas `/github`). Le motif est comparé au chemin
  réellement appelé.
- Un consommateur appelle avec `X-API-Key: <sa clé>` : **401** si elle manque ou est invalide,
  **403** si elle est valide mais que le chemin n'est pas dans `routes`.
- Une route ouverte à tous s'écrit `"public": true` **dans la route**, pas ici.
- Créer ou changer le secret `CLIENT_RUNDECK_KEY` se fait côté serveur (`secrets/CLIENT_RUNDECK_KEY`,
  16 à 256 caractères imprimables : `openssl rand -hex 32`). Le dépôt de configuration ne contient
  jamais de clé, et la clé d'administration (`ADMIN_KEY`) n'a pas de fichier ici.
- Deux consommateurs ne peuvent ni porter le même `name`, ni partager le même secret.

Tout est dans « Sécurité des appels entrants » du README du code.

## Cache, pagination, nouvelles tentatives

Trois champs facultatifs d'une route, expliqués dans le README du code :

```json
{
  "cache_ttl": 300,
  "retries": 2,
  "pagination": { "method": "link_header", "page_size": 100, "max_pages": 20, "on_partial": "error" }
}
```

- `cache_ttl` : garde la réponse de l'amont (en secondes). Modifier le fichier de la route vide
  son cache.
- `retries` : nouvelles tentatives sur 429/502/503/504 (2 par défaut, 0 pour aucune) ; jamais pour un POST.
- `pagination` : suit toutes les pages et rend un seul tableau. `on_partial` choisit ce qui se passe
  si la liste est incomplète : `"error"` (502, le plus sûr) ou `"header"` (données partielles,
  signalées par `X-Gateway-Partial: true`).

Exemples : `routes/github/org-repos.json` (en-tête `Link`) et `routes/aria/projects.json` (`$skip`/`$top`).

## Transformer la réponse

Trois champs facultatifs, expliqués dans « Transformation des données » du README du code :

```json
{
  "transform": "[?parent && starts_with(parent.name, 'T_')].parent | unique_by(@, &slug) | sort_by(@, &name)[*].{name: name, value: slug}",
  "inject_data": { "prepend": [{ "name": "Tous", "value": "" }] }
}
```

- `transform` : une expression [JMESPath](https://jmespath.org/tutorial.html) qui filtre, renomme,
  dédoublonne et restructure le JSON (`unique`, `unique_by`, `lower`, `upper`, `trim`,
  `strip_prefix`, `strip_suffix`, `replace` et `split` s'ajoutent aux fonctions de JMESPath).
- `inject_data` : des éléments fixes ajoutés au résultat, `prepend` (début) ou `append` (fin).
- `transform_python` : un court code Python (`data` en entrée, `result` en sortie), **refusé tant
  que la gateway n'est pas lancée avec `ALLOW_PYTHON_TRANSFORM=true`**. Préférez `transform`.

Une transformation qui échoue (réponse qui n'est pas du JSON, résultat `null`…) renvoie une
**502 `transform_failed`**, jamais les données brutes. Le cache garde la réponse brute : modifier
la transformation prend effet tout de suite, sans vider le cache.

Exemple : `routes/github/org-teams.json`.

## Exposer un fichier déposé

Une route peut servir un fichier JSON déposé sur le serveur (dossier `files/`, par exemple par un
job Rundeck) au lieu d'appeler une API. `local_file` remplace `upstream` ; `schema` (facultatif)
désigne un fichier de `schemas/` que le contenu doit respecter :

```json
{
  "path": "/rundeck/{project}/export",
  "local_file": "rundeck/{project}/export.json",
  "schema": "schemas/rundeck-export.schema.json"
}
```

- `{project}` est un paramètre du chemin ; le nom du fichier est toujours construit par la route,
  jamais par le client. Seuls les fichiers désignés par une route sont exposés.
- `transform`, `transform_python` et `inject_data` s'appliquent comme pour une API. `cache_ttl`
  n'est accepté qu'avec l'un d'eux (il garde le résultat transformé, jamais au-delà d'une nouvelle
  version du fichier).
- Les champs réservés à un appel amont (`headers`, `auth`, `retries`, `pagination`…) sont refusés.
- Un fichier qui change est repris tout de suite. S'il devient invalide (JSON coupé, schéma non
  respecté), la dernière version valide reste servie et l'erreur est dans les logs.

Exemples : `routes/rundeck/export.json` (fichier tel quel, avec schéma) et `routes/rundeck/jobs.json`
(menu `[{name, value}]` tiré du même fichier). Le dépôt de code explique comment déposer un fichier
sans risque (écriture atomique) dans « Fichiers déposés ».

Valider ce dossier avant de le pousser :

```bash
python -m apigw check config
```
