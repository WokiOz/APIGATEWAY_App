# Configuration de l'API gateway

Ce dossier est prêt à devenir **son propre dépôt Git** (par exemple `APIGATEWAY_Routes`) :
toute modification passe par une pull request relue, puis est déployée sans redémarrage.

```
config/
├── routes/        une route = un fichier JSON (sous-dossiers libres, ex. routes/github/…)
└── auth/          un fournisseur d'authentification amont = un fichier JSON (facultatif)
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

Valider ce dossier avant de le pousser :

```bash
python -m apigw check config
```
