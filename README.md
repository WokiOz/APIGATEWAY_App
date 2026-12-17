# API Gateway légère

Point d'entrée unique, pour usage interne, vers des API amont (GitHub, Aria Automation, Rundeck…).
**Une route = un fichier JSON** : ajouter ou modifier une route ne demande ni code ni redémarrage.

- Python 3.12+, 5 dépendances : Starlette, uvicorn, httpx, watchfiles, jsonschema. Pas de base de données.
- Code (ce dépôt) et configuration (`config/`, destinée à son propre dépôt Git) sont séparés.
- Sécurisé par défaut : toute route exige une authentification, sauf `"public": true`.
- Les secrets ne sont jamais dans le dépôt ni dans les logs.

> **État d'avancement** — livraison par lots, un commit par lot (voir la fin de ce document).
> Disponible : socle, routes, proxy, rechargement à chaud, logs, `/health`, conteneur, CI, secrets.

## Démarrage rapide

### Avec un conteneur (Docker ou Podman)

```bash
docker compose up -d
curl http://localhost:18007/health
```

`podman-compose up -d` fonctionne de la même façon. L'application écoute sur le port **18007**
(variable `PORT`). Le compose monte `./config` et `./certs` en lecture seule.

### Sans conteneur (VS Code Remote-SSH, poste de dev)

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest                      # les tests tournent nativement
python -m apigw             # http://127.0.0.1:18007, lit ./config
curl http://127.0.0.1:18007/github/rate-limit
```

Valider un dossier de configuration (utilisé aussi par la CI) :

```bash
python -m apigw check config
```

## Écrire une route

Créez `config/routes/github/org-repos.json` (le nom du fichier est l'identifiant de la route) :

```json
{
  "description": "Dépôts d'une organisation",
  "path": "/github/orgs/{org}/repos",
  "upstream": "https://api.github.com/orgs/{org}/repos",
  "headers": {
    "Accept": "application/vnd.github+json",
    "Authorization": "Bearer ${secret:GITHUB_TOKEN}"
  },
  "forward_query": ["type"],
  "timeout": 30
}
```

Quelques secondes après l'enregistrement, la route est en ligne. Elle n'est pas publique : un appel
sans clé reçoit **401** (les clés clients arrivent avec le Lot 7). Pour une route ouverte, ajoutez
`"public": true`.

| Champ | Défaut | Rôle |
|---|---|---|
| `path` *(requis)* | | Chemin exposé. `{param}` = un segment. `/health` et `/_admin/*` sont réservés. |
| `upstream` *(requis)* | | URL amont. `{param}` et `${secret:NOM}` sont encodés dans l'URL, jamais dans l'hôte. |
| `methods` | `["GET"]` | Méthodes exposées : GET, POST, PUT, PATCH, DELETE. |
| `upstream_method` | méthode reçue | Ex. exposer un GET qui fait un POST en amont. |
| `upstream_body` | corps du client | Corps JSON fixe envoyé à l'amont (`{param}` et `${secret:NOM}` possibles dans les textes). |
| `headers` | `{}` | En-têtes ajoutés vers l'amont ; ils l'emportent sur ceux du client. `${secret:NOM}` possible. |
| `forward_headers` | `[]` | En-têtes du client autorisés en plus de `Accept`, `Content-Type`, `User-Agent`, `Accept-Language`. |
| `forward_query` | `[]` | Paramètres de requête du client autorisés à passer (aucun par défaut). |
| `public` | `false` | `true` : route ouverte, sans clé. |
| `timeout` | `30` | Secondes, pour chaque appel amont. |
| `debug` | `false` | Logs détaillés de l'appel amont et commande `curl` équivalente, secrets masqués. |
| `verify_ssl` | `true` | `false` désactive la vérification TLS (avertissement dans les logs). |
| `description` | | Texte libre. |

Le schéma complet est dans [`apigw/schemas/route.schema.json`](apigw/schemas/route.schema.json) :
tout champ inconnu est refusé, pour qu'une faute de frappe ne passe jamais inaperçue.

### Ce que la gateway garantit

- **Paramètres de chemin** : `..`, `/`, `%`, espaces et caractères de contrôle sont refusés (400),
  le reste est encodé avant d'être placé dans l'URL amont.
- **En-têtes** : seuls `Accept`, `Content-Type`, `User-Agent`, `Accept-Language` (et ceux de
  `forward_headers`) sont transmis. `Authorization`, `X-API-Key` et `Cookie` du client ne le sont
  jamais, et aucune route ne peut le demander. Aucun en-tête de l'amont n'est renvoyé au client.
- **Aucun état** : les cookies de l'amont sont ignorés, les redirections ne sont pas suivies (502 explicite).
- **Erreurs** : JSON `{"error", "message", "request_id"}`. Un 401 de l'amont devient un 502
  (c'est la gateway qui est refusée, pas le client) ; timeout → 504 ; amont injoignable → 502.
- **Pas d'énumération** : sans clé valide, une route inconnue répond 401 comme une route protégée.

## Secrets

Une route ne contient jamais de valeur secrète : seulement `${secret:NOM}` (`NOM` : lettres,
chiffres, `_`, 64 caractères max). La valeur est lue **au moment de l'appel**, dans cet ordre :

1. le fichier `SECRETS_DIR/NOM` (dossier monté en lecture seule, `./secrets` avec le compose) ;
2. sinon la variable d'environnement `APIGW_SECRET_NOM`.

```bash
mkdir -p secrets
printf '%s' 'ghp_votre_token' > secrets/GITHUB_TOKEN     # un retour à la ligne final est ignoré
sudo chown 10001 secrets/* && chmod 400 secrets/*        # lisible par l'utilisateur du conteneur
```

Avec Podman rootless : `podman unshare chown 10001:10001 secrets/*`.

- **Rotation à chaud** : le fichier est relu à chaque utilisation, la requête suivante utilise la
  nouvelle valeur. Pas de redémarrage, pas de cache à purger.
- **Secret introuvable** (ou fichier vide, illisible) : la route se charge quand même, une erreur
  claire est écrite dans les logs (route, nom du secret, endroits cherchés), et chaque appel
  répond `500 misconfigured` avec un `request_id` — sans dire quel secret manque. Ajouter le
  secret suffit à réparer la route. `/health` passe en `degraded` tant qu'un secret manque.
- **Jamais en clair** : un en-tête `Authorization`, `X-API-Key`, `Cookie`, un paramètre d'URL
  `api_key`/`token`… ou un champ `password`/`secret` du corps écrit en clair fait refuser le
  fichier, avec l'indication de la correction. Une référence mal écrite (`${secret:mon-nom}`)
  est refusée plutôt qu'envoyée telle quelle à l'amont.
- **Jamais affiché** : toute valeur lue est enregistrée dans un masque qui la remplace par `***`
  dans tous les logs (exceptions et mode debug compris). Un client ne peut pas non plus
  déclencher la lecture d'un secret : les valeurs de paramètres de chemin n'acceptent ni `$`, ni `{`.
- **Coffre-fort** : les sources sont des objets à deux méthodes (`get`, `describe`, voir
  `apigw/secrets.py`). Pour Vault ou Azure Key Vault, écrivez une classe et passez-la à
  `create_app(secret_providers=[FileSecrets(...), EnvSecrets(), MonCoffre()])`.
- Des secrets passés en variables d'environnement avec Docker : ajoutez `APIGW_SECRET_NOM`
  sous `environment:` (ou un `env_file:`) du compose.

### Mode debug

`"debug": true` dans une route écrit dans les logs l'appel envoyé à l'amont (URL, en-têtes, corps),
un résumé de la réponse (le début du corps seulement si l'amont répond en erreur) et la commande
`curl` équivalente :

```
curl -X POST 'https://api.example/orgs/acme?api_key=***' -H 'authorization: ***' --data-raw '{"password":"***"}'
```

Les valeurs sont masquées deux fois : par le nom (`Authorization`, `password`, `token`… toujours
remplacés) et par la valeur (tout secret connu). Rien de tout cela n'est jamais renvoyé au
client. Les logs de debug sont de niveau `INFO` : ils exigent `LOG_LEVEL` ≤ `INFO`.

## Rechargement à chaud

La gateway surveille `CONFIG_DIR` : un fichier ajouté, modifié ou supprimé est pris en compte
après `RELOAD_DEBOUNCE_MS` (300 ms par défaut), sans redémarrage ni coupure.

- Un fichier **invalide est refusé** avec une erreur claire dans les logs ; les autres routes ne
  sont pas touchées. S'il était déjà chargé, **sa dernière version valide reste en service**.
- Deux routes de même chemin et de même méthode : la seconde (ordre alphabétique) est refusée.
- Un rescan de sécurité tourne toutes les `RELOAD_INTERVAL_S` secondes, au cas où le disque ne
  remonterait pas les événements (NFS…). `WATCH_POLLING=true` force la surveillance par scrutation.
- `/health` passe en `degraded` (toujours HTTP 200) tant qu'un fichier est refusé.
- Les certificats d'entreprise (`CERTS_DIR`) ne sont lus qu'au démarrage.

Pour synchroniser le dossier depuis un autre serveur, écrivez **dans** le dossier existant
(`rsync --delay-updates`, par exemple) plutôt que de le remplacer : un dossier remplacé n'est plus
surveillé.

## Variables d'environnement

| Variable | Défaut | Rôle |
|---|---|---|
| `PORT` | `18007` | Port d'écoute. |
| `HOST` | `127.0.0.1` (`0.0.0.0` dans l'image) | Adresse d'écoute. |
| `CONFIG_DIR` | `./config` (`/code/config`) | Dossier de configuration (contient `routes/`). |
| `SECRETS_DIR` | `./secrets` (`/code/secrets`) | Dossier des secrets : un fichier par secret. |
| `APIGW_SECRET_<NOM>` | | Valeur du secret `NOM` si aucun fichier `SECRETS_DIR/NOM` n'existe. |
| `CERTS_DIR` | `./certs` (`/code/certs`) | CA d'entreprise ajoutées aux certificats système (`.crt`, `.pem`, `.cer`). |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`. |
| `WATCH_POLLING` | `false` | Surveillance par scrutation (montages sans événements). |
| `RELOAD_DEBOUNCE_MS` | `300` | Attente après le dernier événement avant de recharger. |
| `RELOAD_INTERVAL_S` | `60` | Rescan de sécurité. |
| `MAX_BODY_MB` | `5` | Taille max du corps envoyé par un client. |
| `MAX_UPSTREAM_MB` | `50` | Taille max d'une réponse amont. |

`.env.example` les liste toutes. Les variables d'environnement standard `HTTPS_PROXY` / `NO_PROXY`
sont respectées pour les appels vers l'amont.

## Logs

Une ligne JSON par événement sur la sortie standard. Chaque requête produit une ligne `request` :

```json
{"ts": "2026-12-17T15:03:41.227Z", "level": "INFO", "logger": "apigw.gateway", "msg": "request",
 "request_id": "b18e28f947ad4fbf", "method": "GET", "path": "/github/rate-limit", "status": 200,
 "duration_ms": 3.7, "route": "github/rate-limit", "upstream_status": 200}
```

La query string n'est jamais loggée. Tout secret connu de la gateway est masqué (`***`) dans
tous les champs de tous les logs, exceptions comprises.

## Structure du dépôt

```
apigw/            le code (≈ 10 modules courts)
  app.py            assemblage Starlette, lifespan
  gateway.py        le chemin d'une requête : route → contrôle d'accès → amont → réponse
  config.py         chargement, validation, rechargement à chaud
  routes.py         route, correspondance des chemins, paramètres sûrs
  proxy.py          appel amont, liste blanche d'en-têtes, TLS d'entreprise
  secrets.py        ${secret:NOM} : fournisseurs (fichier, variable), résolveur, masque
  debug.py          mode debug : appel amont et curl masqués
  auth_inbound.py   contrôle des appels entrants
  watcher.py        surveillance des dossiers
  logs.py settings.py errors.py
  schemas/          JSON Schema des fichiers de configuration
config/           exemple de dépôt de routes, prêt à être sorti dans son propre dépôt Git
tests/            pytest (aucun accès réseau : l'amont est simulé avec respx)
Dockerfile  docker-compose.yml  .env.example
.github/workflows/ci.yml
```

## Tests

```bash
pip install -e ".[dev]"
pytest              # ≈ 140 tests, quelques secondes
ruff check . && ruff format --check .
```

## Feuille de route

| Lot | Contenu | État |
|---|---|---|
| 1 | Socle : routes, proxy, rechargement à chaud, logs, `/health`, conteneur, CI | ✅ |
| 2 | Secrets `${secret:NOM}` (fichier ou variable d'environnement), mode debug | ✅ |
| 3 | Authentification amont, dont l'auth en 2 étapes | à venir |
| 4 | Cache, pagination, retries | à venir |
| 5 | Transformation des données | à venir |
| 6 | Fichiers JSON déposés (`local_file`) | à venir |
| 7 | Clés clients, administration | à venir |
| 8 | Déploiement Ansible, guides, sécurité | à venir |
