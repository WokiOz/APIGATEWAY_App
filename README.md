# API Gateway légère

Point d'entrée unique, pour usage interne, vers des API amont (GitHub, Aria Automation, Rundeck…).
**Une route = un fichier JSON** : ajouter ou modifier une route ne demande ni code ni redémarrage.

- Python 3.12+, 6 dépendances : Starlette, uvicorn, httpx, watchfiles, jsonschema, jmespath. Pas de base de données.
- Code (ce dépôt) et configuration (`config/`, destinée à son propre dépôt Git) sont séparés.
- Sécurisé par défaut : toute route exige une clé d'API (`X-API-Key`), sauf `"public": true`.
- Les secrets ne sont jamais dans le dépôt ni dans les logs.
- Déploiement automatisé : playbook Ansible, et workflows GitHub qui valident la configuration à chaque
  pull request puis la copient sur le serveur à chaque fusion, sans redémarrage.

> **État d'avancement** — livré par lots, un commit par lot (voir la fin de ce document).
> Disponible : socle, routes, proxy, rechargement à chaud, logs, `/health`, conteneur, CI, secrets,
> authentification amont (dont l'auth en 2 étapes), cache disque, pagination automatique,
> nouvelles tentatives, surveillance des limites de débit, transformation des réponses
> (JMESPath, `inject_data`, Python facultatif), fichiers JSON déposés (`local_file`), clés d'API
> par consommateur et administration (`/_admin`), déploiement Ansible et workflows GitHub, guides
> et page sécurité.

## Documentation

| Pour… | Lisez |
|---|---|
| Installer et lancer la gateway | [Démarrage rapide](#démarrage-rapide) |
| **Ajouter une route**, de la pull request à la production | [docs/ajouter-une-route.md](docs/ajouter-une-route.md) |
| Configurer l'authentification vers GitHub, Aria, Rundeck… | [docs/fournisseurs-auth.md](docs/fournisseurs-auth.md) |
| Exposer un fichier déposé par un job | [docs/fichiers-deposes.md](docs/fichiers-deposes.md) |
| Sécuriser la gateway et la mettre en production | [docs/securite.md](docs/securite.md) |
| Déployer sur un serveur (conteneur, Ansible, GitHub Actions) | [docs/deploiement.md](docs/deploiement.md) |
| Mettre en place le dépôt de configuration (workflows, secrets GitHub) | [deployment/routes-repo/README.md](deployment/routes-repo/README.md) |
| Lancer le playbook Ansible à la main, ses variables | [deployment/README.md](deployment/README.md) |
| Les formats des fichiers de configuration, des exemples | [config/README.md](config/README.md) et les sections de ce document |

## Démarrage rapide

### Avec un conteneur (Docker ou Podman)

```bash
mkdir -p secrets
openssl rand -hex 32 > secrets/CLIENT_RUNDECK_KEY   # la clé du consommateur « rundeck » (config/clients/)
openssl rand -hex 32 > secrets/ADMIN_KEY            # la clé d'administration (facultative)
sudo chown 10001 secrets/* && chmod 400 secrets/*   # lisibles par l'utilisateur du conteneur
docker compose up -d
curl http://localhost:18007/health
curl -H "X-API-Key: $(sudo cat secrets/CLIENT_RUNDECK_KEY)" http://localhost:18007/github/rate-limit
```

`podman-compose up -d` fonctionne de la même façon. L'application écoute sur le port **18007**
(variable `PORT`). Le compose monte `./config`, `./secrets`, `./certs` et `./files` en lecture
seule ; seul le cache disque est en écriture.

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
  "headers": { "Accept": "application/vnd.github+json" },
  "auth": "github",
  "forward_query": ["type"],
  "timeout": 30
}
```

`"auth": "github"` désigne le fournisseur `config/auth/github.json` (voir
[Authentification vers l'amont](#authentification-vers-lamont)) : la route ne sait pas comment on
s'authentifie, et ne contient aucun secret.

Quelques secondes après l'enregistrement, la route est en ligne. Elle n'est pas publique : un appel
sans clé reçoit **401**, et seuls les consommateurs dont la liste `routes` la couvre (voir
[Sécurité des appels entrants](#sécurité-des-appels-entrants)) peuvent l'appeler. Pour une route
ouverte à tous, ajoutez `"public": true`.

| Champ | Défaut | Rôle |
|---|---|---|
| `path` *(requis)* | | Chemin exposé. `{param}` = un segment. `/health` et `/_admin/*` sont réservés. |
| `upstream` *(requis, ou `local_file`)* | | URL amont. `{param}` et `${secret:NOM}` sont encodés dans l'URL, jamais dans l'hôte. |
| `local_file` *(requis, ou `upstream`)* | | Fichier JSON déposé sur le serveur, au lieu d'un appel amont : voir « Fichiers déposés ». |
| `schema` | aucun | Avec `local_file` : JSON Schema (`config/schemas/…`) que le fichier doit respecter. |
| `methods` | `["GET"]` | Méthodes exposées : GET, POST, PUT, PATCH, DELETE. |
| `upstream_method` | méthode reçue | Ex. exposer un GET qui fait un POST en amont. |
| `upstream_body` | corps du client | Corps JSON fixe envoyé à l'amont (`{param}` et `${secret:NOM}` possibles dans les textes). |
| `headers` | `{}` | En-têtes ajoutés vers l'amont ; ils l'emportent sur ceux du client. `${secret:NOM}` possible. |
| `forward_headers` | `[]` | En-têtes du client autorisés en plus de `Accept`, `Content-Type`, `User-Agent`, `Accept-Language`. |
| `forward_query` | `[]` | Paramètres de requête du client autorisés à passer (aucun par défaut). |
| `auth` | aucune | Nom d'un fournisseur de `config/auth/` : il ajoute le jeton à chaque appel amont. |
| `public` | `false` | `true` : route ouverte à tous, sans clé `X-API-Key`. |
| `timeout` | `30` | Secondes, pour chaque appel amont. |
| `cache_ttl` | aucun | Garde la réponse amont ce nombre de secondes (1 à 604 800), voir « Cache ». Avec `local_file` : seulement si la route transforme. |
| `cache_errors` | `false` | Garde aussi les erreurs 4xx/5xx (jamais le 401). Demande `cache_ttl`. |
| `retries` | `2` | Nouvelles tentatives sur 429/502/503/504 et connexion impossible (0 à 5), voir « Fiabilité ». |
| `pagination` | aucune | Suit toutes les pages d'une liste et rend un seul tableau, voir « Pagination ». |
| `transform` | aucune | Expression JMESPath qui remodèle la réponse JSON, voir « Transformation des données ». |
| `inject_data` | aucune | Éléments fixes ajoutés à la liste : `{"prepend": [...], "append": [...]}`. |
| `transform_python` | aucune | Court code Python à la place de `transform` (désactivé par défaut). |
| `transform_timeout` | `2` | Secondes accordées au code `transform_python` (0,1 à 10). |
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
- **Clés** : la clé du consommateur (`X-API-Key`) et celle de l'administration ne sont jamais
  transmises à l'amont, ni écrites dans les logs.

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

## Sécurité des appels entrants

Toute route est **fermée par défaut** : sans clé d'API valide la réponse est **401**, y compris
pour un chemin qui n'existe pas (impossible de deviner les routes). Seule une route
`"public": true` s'ouvre sans clé. Chaque consommateur (Rundeck, un job CI, un portail…) a **sa
propre clé** et la liste des chemins qu'il peut appeler : un fichier de `config/clients/`.

```json
{
  "name": "rundeck",
  "description": "Jobs Rundeck : routes GitHub et Rundeck.",
  "key": "${secret:CLIENT_RUNDECK_KEY}",
  "routes": ["/github/*", "/rundeck/*"]
}
```

| Champ | Rôle |
|---|---|
| `name` *(requis)* | Nom du consommateur, repris dans les logs (`consumer`). Lettres, chiffres, `-`, `_` ; ne commence pas par `_` ; unique. |
| `key` *(requis)* | `${secret:NOM}` : la clé n'est jamais écrite dans le fichier (une valeur en clair le fait refuser). Une clé par consommateur. |
| `routes` *(requis)* | De 1 à 100 chemins autorisés. `*` remplace n'importe quelle suite de caractères, `/` compris. |
| `description` | Texte libre. |

Le consommateur envoie sa clé dans l'en-tête `X-API-Key` :

```bash
curl -H "X-API-Key: $CLE" http://gateway:18007/github/orgs/acme/repos
```

| Réponse | Quand |
|---|---|
| **401** `unauthorized` | clé absente ou qui ne correspond à aucun consommateur : même message dans les deux cas, sur une route protégée comme sur un chemin inconnu |
| **403** `forbidden` | la clé est valide, mais le chemin n'est pas dans la liste `routes` du consommateur |
| **404** / **405** | clé valide et chemin autorisé, mais route inconnue / méthode non prévue |

Les clés ne sont lues que dans l'en-tête `X-API-Key` (jamais dans l'URL, où elles finiraient dans
les logs des proxys) : `Authorization`, un cookie ou un paramètre ne comptent pas, et deux en-têtes
`X-API-Key` sont refusés. Une route `"public": true` ignore la clé qu'on lui présente.

### Les motifs de `routes`

Un motif est un chemin où `*` remplace n'importe quelle suite de caractères (vide, ou plusieurs
segments). Le chemin appelé est comparé tel quel, valeurs de paramètres comprises :

| Motif | Autorise | N'autorise pas |
|---|---|---|
| `/github/*` | `/github/rate-limit`, `/github/orgs/acme/repos` | `/github` (sans `/`), `/githubx/…` |
| `/rundeck/projects/prod/*` | `/rundeck/projects/prod/jobs` | `/rundeck/projects/dev/jobs`, `/rundeck/projects/production/jobs` |
| `/github/*/repos` | `/github/orgs/acme/repos` | `/github/orgs/acme/teams` |
| `/status` | `/status` | `/status/x` |
| `/*` | toutes les routes (jamais `/_admin`) | |

Pas de `//`, de `/` final, de `.` ni de `..` dans un motif (le fichier est refusé), au plus 8 `*`.

### Les clés

- **Format** : 16 à 256 caractères ASCII imprimables, sans espace. Générez-les :
  `openssl rand -hex 32`. Une clé plus courte, ou avec une espace (un secret terminé par une
  espace est la faute classique), rend le consommateur inutilisable.
- **Rotation à chaud** : la clé est relue à chaque appel, comme tout secret. Changer le fichier
  `secrets/CLIENT_RUNDECK_KEY` change la clé *immédiatement* (l'ancienne répond 401). Pour une
  rotation sans coupure, ajoutez un second fichier de `clients/` avec la nouvelle clé et les mêmes
  `routes`, basculez le consommateur, puis supprimez l'ancien.
- **Un consommateur dont la clé est introuvable, inutilisable ou identique à une autre** ne peut
  pas appeler la gateway (401) ; les autres ne sont pas touchés. Une erreur claire est écrite une
  fois dans les logs (consommateur, nom du secret, endroits cherchés) et `/health` passe en
  `degraded` (`clients.degraded`). Deux consommateurs ne partagent pas leur clé : si cela arrive,
  le premier fichier la garde. Un consommateur ne peut pas non plus avoir la clé d'administration.
- **Temps constant** : la clé présentée est réduite à une empreinte SHA-256, comparée avec
  `hmac.compare_digest` à celle de *chaque* consommateur, sans s'arrêter au premier qui correspond.
  Le temps de réponse ne dépend ni du contenu de la clé, ni de sa longueur, ni du consommateur.
- **Jamais divulguée** : la clé n'est ni transmise à l'amont, ni écrite dans les logs (le masque
  la remplace par `***` dès qu'elle est lue), ni affichée par l'administration.
- **Dans les logs** : la ligne `request` porte `consumer` (le nom, y compris pour un 403) ; pour un
  refus, `denied` dit pourquoi : `missing_key`, `invalid_key`, `route_not_allowed`. Le client,
  lui, reçoit le même 401 dans tous les cas : il n'apprend pas si sa clé existe.
- **Coût** : les clés sont relues à chaque requête (environ 13 µs par consommateur déclaré) : prévu
  pour quelques dizaines de consommateurs.

Les clés circulent dans les en-têtes : dès que la gateway n'est plus sur un réseau de confiance,
mettez un reverse proxy HTTPS devant elle.

## Administration

`/_admin/*` a **sa propre clé**, distincte de celles des consommateurs : le secret `ADMIN_KEY`
(fichier `secrets/ADMIN_KEY`, ou variable `APIGW_SECRET_ADMIN_KEY`), au même format que les clés
des consommateurs. **Sans ce secret l'administration est fermée** (401 pour tout le monde) et un
avertissement le dit dans les logs. Une clé de consommateur n'ouvre pas l'administration, la clé
d'administration n'ouvre aucune route.

```bash
openssl rand -hex 32 > secrets/ADMIN_KEY
curl -H "X-Admin-Key: $(cat secrets/ADMIN_KEY)" http://localhost:18007/_admin/routes/details
```

Dans un navigateur, ouvrez `/_admin/routes` : il demande un identifiant (libre) et un mot de
passe (la clé d'administration), puis vous reste ouvert pour les autres pages `/_admin`.

| Requête | Réponse |
|---|---|
| `GET /health` *(public)* | Compteurs seulement, pour la sonde du conteneur : voir « Rechargement à chaud ». |
| `GET /_admin/routes` | Une page HTML : méthodes, chemin (cliquable quand on peut l'ouvrir tel quel), accès (publique ou clé requise), source (hôte amont ou fichier déposé), description, et les fichiers de configuration refusés. |
| `GET /_admin/routes/details` | Le détail en JSON (ci-dessous). |
| `POST /_admin/cache/purge` | Vide tout le cache : `{"purged": 12, "route": null}`. |
| `POST /_admin/cache/purge?route=github/org-repos` | Vide celui d'une route (son identifiant) : `{"purged": 3, "route": "github/org-repos"}`. Une route inconnue répond 404 et ne vide rien. |

Le JSON détaillé contient, **sans jamais une valeur secrète** :

- `routes` : pour chacune, `id`, `file`, `path`, `methods`, `public`, `type` (`upstream` ou
  `local_file`), `degraded` (un secret manque), `secrets` (`{"GITHUB_TOKEN": "present"}`), sa
  définition telle qu'écrite (donc avec ses `${secret:NOM}`), son fournisseur d'authentification et,
  pour un fichier déposé, ses fichiers ;
- `auth` : chaque fournisseur : `token_present`, `expires_at`, `last_refresh`, `refreshes`,
  `last_error` (la catégorie de la dernière erreur, jamais la réponse de l'amont) et l'état de
  ses secrets ;
- `files` : chaque fichier déposé lu : `size`, `modified`, `version` (début du SHA-256) et `state` :
  `ok`, `stale` (la dernière version est refusée, la précédente reste servie, `error` dit où),
  `refused` (aucune version valide) ou `not_loaded` (pas encore demandé) ;
- `clients` : chaque consommateur, ses `routes` et l'état de sa clé (`ok`, `missing`, `invalid`,
  `duplicate`) ; jamais la clé ;
- `errors` : les fichiers de configuration refusés, avec `previous_kept` quand la dernière version
  valide reste en service.

Tout ce que l'administration renvoie passe par le masque des logs : une valeur secrète connue y
serait remplacée par `***`. La page HTML échappe tout ce qu'elle affiche, ne contient aucun script
et se protège (`Content-Security-Policy`, `X-Frame-Options`, `no-store`).

## Authentification vers l'amont

Une route n'a pas à savoir *comment* la gateway s'authentifie auprès de l'API amont : elle écrit
`"auth": "aria"`, et le fournisseur `aria` (un fichier de `config/auth/`, identifié par son champ
`name`) ajoute le jeton à chaque appel. Changer de mode d'authentification, c'est modifier un
fichier, pas dix routes ; plusieurs routes partagent un fournisseur.

| `type` | Champs | Ce qui part vers l'amont |
|---|---|---|
| `bearer` | `token` | `Authorization: Bearer <token>` (ou l'`inject` choisi) |
| `basic` | `username`, `password` | `Authorization: Basic base64(identifiant:mot de passe)` |
| `api_key` | `key`, `inject` *(requis)* | la clé, dans l'en-tête ou le paramètre d'URL choisi |
| `token_exchange` | `token_request`, `token_path`, … | un jeton obtenu par un appel de connexion (ci-dessous) |

`token`, `key` et `password` ne s'écrivent que sous la forme `${secret:NOM}` : une valeur en clair
fait refuser le fichier. Les types statiques relisent leur secret à chaque requête (rotation
immédiate). Le schéma complet est
[`apigw/schemas/auth.schema.json`](apigw/schemas/auth.schema.json).

### Auth en 2 étapes (`token_exchange`)

Étape 1 : un appel de connexion (l'équivalent d'un `curl` de login) échange des secrets contre un
jeton. Étape 2 : ce jeton accompagne l'appel vers l'API. `config/auth/aria.json` :

```json
{
  "name": "aria",
  "type": "token_exchange",
  "token_request": {
    "method": "POST",
    "url": "https://aria.example/csp/gateway/am/api/login?access_token",
    "headers": { "Content-Type": "application/json" },
    "body": { "username": "${secret:ARIA_USER}", "password": "${secret:ARIA_PASSWORD}" }
  },
  "token_path": "access_token",
  "expires_in_path": "expires_in",
  "default_ttl": 1800,
  "inject": { "header": "Authorization", "format": "Bearer {token}" }
}
```

| Champ | Défaut | Rôle |
|---|---|---|
| `token_request.url` *(requis)* | | Service de jetons. Pas de `{param}`, pas de secret dans l'hôte. |
| `token_request.method` | `POST` | `POST` ou `GET`. |
| `token_request.body` / `form` | | Corps JSON, **ou** formulaire `application/x-www-form-urlencoded`. `${secret:NOM}` partout. |
| `token_request.headers` | `{}` | En-têtes de la demande de connexion. |
| `token_request.timeout` | `15` | Secondes. `verify_ssl` : comme pour une route. |
| `token_path` *(requis)* | | Où lire le jeton dans la réponse JSON, en notation pointée : `access_token`, `data.token`, `items.0.value`. |
| `expires_in_path` | | Où lire la durée de vie, en secondes (nombre ou texte). |
| `default_ttl` | `1800` | Durée de vie (s) quand la réponse n'en donne pas. 86 400 max. |
| `inject` | `Authorization: Bearer {token}` | Où poser le jeton, voir plus bas. |
| `debug` | `false` | Journalise la demande de connexion (secrets masqués) et un résumé de la réponse. |

**Ce que fait la gateway**

- **Un seul appel de connexion**, même si 50 requêtes arrivent en même temps : un verrou par
  fournisseur, les autres attendent le jeton.
- **Renouvellement 60 s avant l'expiration** (au plus la moitié de la durée de vie, pour les jetons
  courts). Le jeton vit en mémoire, jamais sur disque.
- **L'amont répond 401** : le jeton est invalidé, un nouveau est demandé, l'appel est rejoué
  **une seule fois**. Si 20 requêtes reçoivent ce 401 ensemble, il n'y a qu'un renouvellement.
  Un jeton obtenu il y a moins de 10 s et déjà refusé n'est pas renouvelé (le problème n'est pas
  l'expiration : inutile d'insister) ; un type statique n'est jamais rejoué. Dans les deux cas le
  client reçoit `502 upstream_unauthorized`.
- **Modifier le fichier du fournisseur** (même juste la description) fait oublier son jeton.
  **Modifier un secret de connexion** aussi ; corriger un mot de passe refusé relance donc la
  connexion immédiatement.
- **Service de jetons en panne** : `502 auth_failed`, avec un message générique et un `request_id` ;
  la raison précise est dans les logs (`échec d'obtention du jeton`, champ `reason`, et `auth_reason`
  dans la ligne `request`). La gateway ne rappelle pas le service pendant **5 s**, et **60 s** quand
  il refuse les identifiants (400, 401, 403) : ni harcèlement, ni compte verrouillé par des
  tentatives répétées.
- **Le jeton n'apparaît jamais** : ni dans les logs (il est masqué dès qu'il est connu), ni dans les
  réponses, ni dans `/health`. L'état d'un fournisseur ne donne que : jeton présent ou non, date
  d'expiration, dernière connexion, dernière erreur.
- **Les identifiants du client ne passent jamais** : si le client envoie lui-même l'en-tête (ou le
  paramètre) que le fournisseur pose, sa valeur est écrasée.

### Où le jeton est posé (`inject`)

```json
{ "header": "Authorization", "format": "Bearer {token}" }
{ "header": "X-API-Key" }
{ "query_param": "access_token" }
```

`format` contient `{token}` ; sans `format`, le jeton est posé tel quel. Par défaut : `Authorization:
Bearer {token}`. Une route ne peut pas définir elle-même (dans `headers`) l'en-tête que son
fournisseur pose : elle est refusée au chargement, plutôt que de laisser deviner qui l'emporte.

### Dépannage

| Constat | Cause probable |
|---|---|
| `502 auth_failed` | voir la ligne `échec d'obtention du jeton` dans les logs : `reason` dit si le service est injoignable, lent, s'il refuse les identifiants, ou si `token_path` ne trouve rien. |
| `502 upstream_unauthorized` | l'API refuse le jeton obtenu (mauvais droits, mauvais `inject`). Mettez `"debug": true` sur la route : le `curl` équivalent est dans les logs. |
| `500 misconfigured` | un secret du fournisseur manque (`secret introuvable pour un fournisseur d'authentification`). |
| `route refusée … fournisseur inconnu` | le `name` du fichier de `config/auth/` ne correspond pas à `"auth"`, ou ce fichier est refusé (cherchez `fournisseur d'authentification refusé`). |

### Ajouter un type de fournisseur

(OAuth2 `client_credentials`, GitHub App…) : une classe qui hérite de `Provider` dans
`apigw/auth_upstream.py` (méthode `credential()`, et `rejected()` si un 401 peut se réparer), une
ligne dans `PROVIDER_TYPES`, et un bloc `if/then` dans `auth.schema.json`.

## Cache, pagination et fiabilité

### Cache (`cache_ttl`)

```json
{ "path": "/github/orgs/{org}/repos", "upstream": "https://api.github.com/orgs/{org}/repos",
  "cache_ttl": 300 }
```

La réponse de l'amont est gardée `cache_ttl` secondes ; les demandes suivantes ne dérangent plus
l'API. La réponse porte `X-Gateway-Cache: hit` (servie du cache), `miss` (venue de l'amont) ou
`shared` (voir « une seule requête amont »), et le log de la requête dit `cache` et `cache_age_s`.

**Pourquoi sur disque.** Les réponses amont peuvent peser des dizaines de Mo : un cache en mémoire
grossirait sans borne. Le disque survit à un redémarrage (une API lente n'est pas rappelée à froid
à chaque déploiement) et le système garde de toute façon les fichiers récents en mémoire. Le prix :
un volume en écriture (`CACHE_DIR`, nommé `cache` dans `docker-compose.yml`), borné par `CACHE_MAX_MB`.
Si ce dossier est inutilisable au démarrage, **la gateway fonctionne sans cache** : les requêtes sont
servies normalement, `/health` passe en `degraded` et l'erreur est dans les logs.

**Ce qui fait la clé** : la route (et sa définition), le fournisseur d'authentification, la méthode,
l'URL amont complète (paramètres compris), le corps envoyé et les en-têtes envoyés (donc `Accept`).
Deux demandes qui diffèrent sur l'un d'eux ne se confondent jamais. Le jeton n'en fait pas partie :
il change toutes les 30 minutes sans changer la réponse, et un renouvellement ne vide pas le cache.
Les valeurs des secrets, elles, y entrent : changer un secret change la clé, donc une réponse obtenue
avec l'ancien n'est plus servie. La clé est un hachage SHA-256 : aucun nom de fichier ne contient
d'adresse, de paramètre ni de secret lisible.

**Ce qui n'est jamais gardé** : les erreurs 4xx/5xx (sauf `cache_errors: true`), le 401 (c'est la
gateway qui est refusée), les redirections, les réponses de pagination interrompue, les réponses
de plus du quart de `CACHE_MAX_MB`. `cache_ttl` est refusé pour PUT, PATCH et DELETE.

**Une seule requête amont.** Si dix clients demandent la même chose pendant que l'amont répond,
un seul appel part et les autres reçoivent son résultat (`shared`), erreur comprise : une API qui
chancelle n'est pas bombardée.

**Vidage et nettoyage.** Modifier ou supprimer le fichier d'une route vide son cache aussitôt
(inutile de redémarrer). Les entrées expirées sont retirées chaque minute ; si la taille dépasse
`CACHE_MAX_MB`, on retire d'abord celles qui expirent le plus tôt, jusqu'à 90 % du budget. Le
vidage à la demande se fait par l'[administration](#administration) :
`POST /_admin/cache/purge` (tout le cache) ou `POST /_admin/cache/purge?route=<id>` (une route).
Une entrée abîmée est ignorée et remplacée.

Un fichier du cache ne contient que ce que l'amont a répondu : jamais la requête, de jeton ni de secret.

### Pagination

```json
{ "path": "/github/orgs/{org}/repos", "upstream": "https://api.github.com/orgs/{org}/repos",
  "pagination": { "method": "link_header", "page_size": 100, "max_pages": 20 } }
```

La gateway suit les pages (GET seulement), dans l'ordre, et rend **un seul tableau JSON**. Chaque
page repasse par l'authentification et les nouvelles tentatives ; le cache garde le résultat
complet, une seule fois.

| `method` | L'amont… | Options (en plus des communes) |
|---|---|---|
| `link_header` | donne la page suivante dans l'en-tête `Link: <…>; rel="next"` (GitHub, GitLab) | |
| `page_param` | numérote les pages : `?page=1`, `?page=2`… | `page_param` (`page`), `start` (`1`, ou `0`) |
| `offset_limit` | se lit par tranches : `?offset=0&limit=100`, puis `offset=100`… | `offset_param` (`offset`), `limit_param` (`limit`) |
| `cursor` | rend un curseur à renvoyer pour la page suivante | `cursor_param` (`cursor`), `next_cursor_path` *(requis)* |

Options communes : `page_size` (taille demandée à l'amont ; avec `page_param`, une page plus courte
termine la liste), `size_param` (`per_page`), `items_path` (où est la liste quand la page est un
objet : `data.items` ; *requis* avec `cursor`), `max_pages` (100), `timeout` (durée totale, 120 s) et
`on_partial`. Les noms de paramètres peuvent être ceux d'OData (`$skip`, `$top`) ou de JSON:API
(`page[number]`).

**Jamais de liste tronquée en silence.** Si une page échoue, si le délai total ou `max_pages` est
atteint, la liste est incomplète et `on_partial` décide : `"error"` (défaut) → **502**
`pagination_incomplete`, rien d'autre n'est renvoyé ; `"header"` → **200** avec les éléments déjà
lus et l'en-tête `X-Gateway-Partial: true`, que le client doit tester. Dans les deux cas le log
dit pourquoi (`pagination interrompue`, champ `reason`). Si c'est la **première** page qui est en
erreur, la réponse de l'amont est relayée telle quelle ; si elle n'est pas une liste JSON : 502
`pagination_failed`.

Protections : le lien `next` doit rester sur le même serveur (schéma, hôte, port) ; une page
demandée deux fois (boucle) arrête le parcours ; la taille totale est bornée par `MAX_UPSTREAM_MB`.

### Fiabilité : nouvelles tentatives (`retries`)

Un appel qui échoue est rejoué, avec un délai qui double : **0,5 s, 1 s, 2 s, 4 s, 8 s**. Par défaut
2 nouvelles tentatives ; `"retries": 0` les supprime, 5 au plus.

- **Quand** : réponses 429, 502, 503, 504, ou connexion impossible. Pas pour un délai dépassé ni
  pour un certificat refusé (insister n'y change rien), ni pour un 500 ou un 4xx.
- **`Retry-After`** (nombre de secondes ou date HTTP) est respecté : on attend le plus long du délai
  et de ce que demande l'amont. Au-delà de 30 s, la gateway ne fait pas patienter le client :
  elle lui rend la réponse. Sur 429 et 503, `Retry-After` est relayé au client.
- **Seulement les méthodes sûres à rejouer** : GET, PUT, DELETE (selon la méthode **envoyée à
  l'amont**). Un POST n'est jamais rejoué ; `retries` > 0 est refusé au chargement pour une route
  qui n'enverrait que des POST/PATCH.
- Le renouvellement du jeton sur 401 n'est pas une nouvelle tentative et ne compte pas. Avec la
  pagination, chaque page a ses propres tentatives.
- Le log de la requête porte `retries` ; chaque tentative est journalisée (`nouvelle tentative
  vers l'amont`, avec `reason` et `wait_s`).

### Limites de débit de l'amont

Quand l'amont annonce `X-RateLimit-Limit` / `X-RateLimit-Remaining` (ou `RateLimit-*`) et qu'il
reste **10 % du quota ou moins**, la gateway écrit un avertissement (`limite de débit amont proche`,
ou `atteinte` à 0) avec la route, le quota, ce qui reste et l'heure de remise à zéro. Au plus un
par minute et par route. Ces en-têtes ne sont pas relayés au client.

## Transformation des données

Une route peut **remodeler la réponse JSON** avant de la renvoyer : filtrer, renommer,
dédoublonner, restructurer. Cas réel : à partir des équipes d'une organisation GitHub, fabriquer
un menu `[{"name", "value"}]` dédoublonné d'après les équipes **parentes** dont le nom commence
par `T_`, avec une option « Tous » en tête (`config/routes/github/org-teams.json`) :

```json
{
  "path": "/github/orgs/{org}/teams",
  "upstream": "https://api.github.com/orgs/{org}/teams",
  "auth": "github",
  "cache_ttl": 300,
  "pagination": { "method": "link_header", "page_size": 100 },
  "transform": "[?parent && starts_with(parent.name, 'T_')].parent | unique_by(@, &slug) | sort_by(@, &name)[*].{name: name, value: slug}",
  "inject_data": { "prepend": [{ "name": "Tous", "value": "" }] }
}
```

```json
[{"name":"Tous","value":""},{"name":"T_Infra","value":"t-infra"},{"name":"T_Plateforme","value":"t-plateforme"}]
```

| Champ | Rôle |
|---|---|
| `transform` | Une expression [JMESPath](https://jmespath.org/tutorial.html) : purement déclarative, **aucun code n'est exécuté**. À privilégier. |
| `transform_python` | Un court code Python, pour ce que JMESPath exprime mal. **Désactivé par défaut** (voir plus bas). |
| `inject_data` | Éléments fixes ajoutés au résultat : `prepend` (au début), `append` (à la fin). Ils ne passent pas par la transformation. |

`transform` et `transform_python` s'excluent. L'ordre est toujours : transformation, puis
`inject_data` (qui exige une **liste**).

### JMESPath en dix lignes

| Besoin | Expression |
|---|---|
| un champ, un sous-champ | `name`, `parent.name` |
| un champ de chaque élément | `[*].name` (ou `[].name`) |
| filtrer | `[?active && starts_with(name, 'T_')]` |
| nouvel objet, renommer | `[*].{name: name, value: slug}` |
| enchaîner | `[?active] \| sort_by(@, &name) \| [*].name` |
| compter, premier, tranche | `length(@)`, `[0]`, `[:10]` |
| valeur par défaut | `not_null(description, 'sans description')` |

Fonctions de JMESPath : `abs avg ceil contains ends_with floor join keys length map max max_by
merge min min_by not_null reverse sort sort_by starts_with sum to_array to_number to_string type
values`. La gateway en ajoute neuf :

| Fonction | Rôle | Exemple |
|---|---|---|
| `unique(tableau)` | retire les doublons, garde l'ordre | `unique([3,1,3])` → `[3,1]` |
| `unique_by(tableau, &expr)` | un seul élément par valeur de `expr` | `unique_by(@, &slug)` |
| `lower(t)` `upper(t)` `trim(t)` | casse, espaces autour | `[*].lower(name)` |
| `strip_prefix(t, p)` `strip_suffix(t, s)` | retire un préfixe ou un suffixe (s'il est là) | `strip_prefix(name, 'T_')` |
| `replace(t, ancien, nouveau)` | remplace toutes les occurrences | `replace(name, '_', ' ')` |
| `split(t, séparateur)` | découpe en tableau | `split(path, '/')` |

Pour essayer une expression : `python -c "import jmespath, json; print(jmespath.search('[*].name', json.load(open('reponse.json'))))"`.
Les données de l'entreprise n'ont rien à faire sur un site en ligne.

### Quand ça ne marche pas

- **Au chargement** : expression incomplète, fonction inconnue, mauvais nombre d'arguments,
  `${secret:…}` dans un de ces champs (une réponse ne contient jamais de secret), `transform` +
  `transform_python` ensemble : la route est refusée avec la colonne de l'erreur (jamais le texte
  de l'expression), et sa version précédente reste en service.
- **À l'exécution** : réponse vide ou qui n'est pas du JSON, fonction appelée sur le mauvais
  type, résultat `null` (le chemin ne correspond plus à la réponse : l'amont a changé ?),
  `inject_data` sur autre chose qu'une liste, résultat plus gros que `MAX_UPSTREAM_MB` →
  **502 `transform_failed`** avec la raison, **jamais les données brutes avec un 200**. Un `[]`
  est un résultat valide ; `null` est une erreur.
- Le message d'erreur et les logs ne citent **aucune valeur** de la réponse : un type, un nom de
  fonction, une ligne de code. Le log `transformation en échec` porte `route` et `reason` ; la
  ligne de la requête porte `transform` (`ok` ou `failed`) et `transform_ms`.
- Une **erreur de l'amont** (statut hors 2xx) est relayée telle quelle, sans transformation.
- Avec `pagination`, la transformation s'applique à la liste complète, une fois les pages réunies.

### Cache

Le cache garde la réponse **brute** de l'amont ; la transformation est refaite à chaque requête,
par le même code pour une réponse fraîche et une réponse en cache. Conséquence : modifier
`transform`, `inject_data` ou `description` ne vide pas le cache et agit tout de suite ;
modifier ce qui change l'appel à l'amont (URL, en-têtes, pagination…) le vide, comme avant.
La transformation d'une réponse de plusieurs Mo coûte quelques millisecondes.

### `transform_python` (désactivé par défaut)

Pour une logique que JMESPath exprime mal. Il faut l'autoriser sur la gateway
(`ALLOW_PYTHON_TRANSFORM=true`) ; sans cela, une route qui l'utilise est **refusée au chargement**.
La validation du dépôt de config (`python -m apigw check`) doit avoir la même variable.

```json
{
  "transform_python": "parents = [t['parent']['name'] for t in data if t.get('parent')]\nresult = sorted({n for n in parents if n.startswith('T_')})",
  "transform_timeout": 2
}
```

**Le contrat** : le JSON de la réponse est dans `data` ; le code doit définir `result` (du JSON,
pas `None`). Disponible : `len sorted sum min max any all enumerate zip range map filter reversed
list dict set frozenset tuple str int float bool abs round isinstance divmod`, les exceptions
`Exception ValueError KeyError IndexError TypeError ZeroDivisionError`, les méthodes usuelles des
chaînes, listes, dictionnaires et ensembles, les f-strings, compréhensions, `def`, `lambda`,
`try`/`except`, et trois aides pour les expressions régulières : `re_sub(motif, remplacement,
texte)`, `re_search(motif, texte)` (→ `[texte trouvé, groupe 1, …]` ou `None`) et
`re_findall(motif, texte)`. L'ordre des éléments d'un `set` n'a pas de sens : utilisez `sorted`.

**Refusé au chargement, avec un message qui donne la ligne** : `import`, `class`, `with`, `global`,
`async`, `yield`, `match`, les décorateurs, tout nom contenant `__`, tout nom qui n'est pas défini
par le code ou fourni (`open`, `eval`, `exec`, `getattr`, `type`, `print`, `os`… et les fautes de
frappe), et les méthodes hors liste (`format`, `gi_frame`…).

**Comment il s'exécute** : un processus Python séparé par exécution, lancé **sans aucune variable
d'environnement** (donc sans secret), dans un dossier vide, sans `site-packages`. Au bout de
`transform_timeout` secondes tout son groupe de processus est tué. Limites système : mémoire
(`PYTHON_TRANSFORM_MB`, 512 par défaut), temps CPU, aucune écriture de fichier, aucun nouveau
processus. 4 exécutions simultanées au plus ; la sortie est bornée par `MAX_UPSTREAM_MB`. Les
erreurs disent le nom de l'exception et la ligne (`le code a levé KeyError à la ligne 2`),
jamais la valeur.

> **À savoir avant de l'activer.** Aucun bac à sable Python n'est une frontière de sécurité
> contre un auteur de route malveillant : celui-ci est une protection contre l'erreur et la
> curiosité, en plus de la revue (pull request) du dépôt de configuration. N'activez
> `ALLOW_PYTHON_TRANSFORM` que si ceux qui écrivent les routes sont de confiance. Linux
> seulement (limites système `resource`) ; une exécution coûte une trentaine de millisecondes.

## Fichiers déposés

Un producteur (un job Rundeck, un script…) dépose un fichier JSON sur le serveur ; la gateway
l'expose derrière une route, avec les mêmes contrôles d'accès que n'importe quelle autre.
Une route **`local_file`** remplace `upstream` : aucun appel réseau, le fichier est lu sur le disque
(`config/routes/rundeck/export.json`) :

```json
{
  "description": "Export des jobs d'un projet Rundeck",
  "path": "/rundeck/{project}/export",
  "local_file": "rundeck/{project}/export.json",
  "schema": "schemas/rundeck-export.schema.json"
}
```

`GET /rundeck/demo/export` sert `files/rundeck/demo/export.json`. Les fichiers vivent dans
`FILES_DIR` (`./files`, `/code/files` dans le conteneur, monté en **lecture seule**), un sous-dossier
par producteur. Ajouter ou modifier la route, le schéma ou le fichier est pris en compte sans
redémarrage.

| Champ | Rôle |
|---|---|
| `local_file` *(à la place de `upstream`)* | Chemin du fichier **relatif à `FILES_DIR`**. `{param}` (un paramètre du `path`) peut remplacer un segment entier ou une partie de segment (`exports/{env}-latest.json`). |
| `schema` | Chemin d'un JSON Schema de `config/schemas/` que le fichier doit respecter pour être servi. |
| `transform`, `transform_python`, `inject_data` | Comme pour une réponse amont (voir « Transformation des données »). |
| `cache_ttl` | Seulement avec une transformation, voir « Transformation et cache » plus bas. |
| `methods` | `GET` seulement (`HEAD` suit). |

Les champs qui n'ont de sens que pour un appel amont (`upstream_method`, `upstream_body`,
`headers`, `forward_headers`, `forward_query`, `auth`, `timeout`, `verify_ssl`, `debug`,
`cache_errors`, `retries`, `pagination`) sont **refusés** sur une route `local_file` plutôt
qu'ignorés en silence : le message de chargement dit lequel.

### Ce qui est exposé, et ce qui ne l'est jamais

- Seuls les fichiers **désignés par une route** sont servis. Un fichier de `FILES_DIR` sans route
  n'existe pas pour les clients.
- Le nom du fichier est construit par la route, jamais par le client : une valeur de paramètre ne
  peut contenir ni `/`, ni `\`, ni `..`, ni caractère de contrôle (400). Un segment qui commence
  par un point (`.git`, `.cache`) ou qui finit par `.tmp` n'est jamais servi, même s'il existe (404).
- Un lien symbolique qui sort de `FILES_DIR` n'est pas suivi (404, avertissement dans les logs) ; un
  lien qui reste dans le dossier l'est. Tout ce qui n'est pas un fichier ordinaire (dossier, tube…) est un 404.
- Un 404 ne dit jamais où la gateway cherche : `{"error": "file_not_found", "message": "Fichier introuvable."}`.
- Comme toute route, une route `local_file` exige une clé client sauf `"public": true`.

### Déposer un fichier sans risque

La gateway relit un fichier dès qu'il change. Un producteur qui écrit **directement** dans
`export.json` peut être lu à moitié écrit : la gateway s'en aperçoit (JSON invalide) et continue de
servir la version précédente, mais le plus propre est d'écrire à côté puis de **renommer** (atomique
sur un même disque). Un fichier `.tmp` n'est jamais servi. Exemple, à la fin d'un job Rundeck :

```bash
#!/bin/sh
set -eu
DEST="/srv/apigw/files/rundeck/${RD_JOB_PROJECT}/export.json"
mkdir -p "$(dirname "$DEST")"
TMP="$DEST.tmp"
mon_export_json > "$TMP"     # ← votre commande, qui écrit le JSON sur sa sortie standard
chmod 644 "$TMP"             # mktemp crée en 0600 : le conteneur (utilisateur 10001) ne le lirait pas
mv -f "$TMP" "$DEST"         # remplacement atomique : jamais de fichier à moitié écrit
```

Le conteneur lit en tant qu'utilisateur `10001` : les fichiers doivent être lisibles (644) et les
dossiers traversables (755). Si SELinux est actif (Podman), montez avec `./files:/code/files:ro,z`.
`FILES_DIR` ne doit être inscriptible que par les producteurs de confiance.

### Quand un fichier est mauvais

| Situation | Ce que reçoit le client | Dans les logs |
|---|---|---|
| Nouveau fichier valide | 200, tout de suite | `fichier déposé chargé` (`version` = 12 premiers caractères du SHA-256) |
| Mise à jour invalide (JSON coupé, schéma non respecté, trop gros…) et une version valide connue | **200 avec la dernière version valide** | `fichier déposé refusé` une fois par version invalide (pas une par requête), puis `file_stale` dans la ligne `request` |
| Fichier invalide dès sa première lecture | **502 `file_invalid`** (la catégorie du problème, jamais une donnée) | idem |
| Fichier absent ou supprimé | 404 `file_not_found` | |
| Fichier corrigé | 200 à nouveau | `fichier déposé de nouveau valide` |

Sont refusés : fichier vide, plus gros que `MAX_FILE_SIZE_MB`, qui n'est pas de l'UTF-8, qui n'est
pas du JSON strict (`NaN`, `Infinity`, imbrication démesurée), ou qui ne respecte pas son schéma.
La dernière version valide est gardée **en mémoire** : elle est perdue au redémarrage de la gateway,
ou quand le fichier sort de la mémoire (`FILES_MEMORY_MB`, les moins demandés d'abord).

### Schéma de validation (`config/schemas/`)

Pour qu'un fichier de forme inattendue ne soit jamais servi, déposez un JSON Schema dans
`config/schemas/` (sous-dossiers libres) et désignez-le par `"schema": "schemas/….json"`. Il se
recharge à chaud comme une route ; un schéma invalide est refusé, et les routes qui l'utilisent avec lui
(`/health` passe en `degraded`).

- JSON Schema 2020-12 par défaut ; `$schema` permet un autre brouillon (draft-07…).
- Les `$ref` sont **internes** (`#/$defs/…`) : un schéma ne lit ni le réseau ni le disque.
- Les messages disent **où** (`/0/id`) et **quelle règle** (« champ requis manquant : name »), jamais
  **quelle valeur** : un fichier déposé peut contenir des données sensibles, les logs n'en reçoivent aucune.
- `format` n'est qu'une annotation (non vérifié). Une expression `pattern` pathologique reste de la
  responsabilité de l'auteur du schéma.
- Modifier un schéma fait juger les fichiers à nouveau : un fichier qui ne respecte pas le nouveau
  schéma répond 502, sans « dernière version valide » (elle l'était pour l'ancien schéma).

### Transformation et cache

- `transform`, `transform_python` et `inject_data` s'appliquent à un fichier **comme à une réponse
  amont**, par le même code. Un échec donne une 502 `transform_failed`, jamais le fichier brut. Sans
  transformation, le fichier est servi **tel que le producteur l'a écrit** (mêmes octets).
- Le fichier est déjà gardé en mémoire et relu dès qu'il change : un `cache_ttl` seul n'aurait aucun
  sens et est **refusé**. Avec une transformation, `cache_ttl: 300` garde le **résultat transformé**
  en mémoire jusqu'à 300 s, et **jamais au-delà d'une nouvelle version du fichier** : le cache ne sert
  pas de périmé. Utile surtout pour `transform_python`. La réponse porte `X-Gateway-Cache`
  (`hit`, `miss` ou `shared`) ; modifier la transformation de la route repart d'un résultat neuf.

### Ne pas retélécharger (`ETag`, `304`)

Chaque réponse porte `ETag`, `Last-Modified` (la date du fichier, jamais dans le futur) et
`Cache-Control: no-cache` : le client garde sa copie mais la revalide à chaque fois, et la gateway
répond alors `304` sans corps. `If-None-Match` est vérifié en premier. `If-Modified-Since` ne sert
que pour un fichier servi tel quel : avec une transformation, la date du fichier ne dit pas si la
transformation a changé, seul l'`ETag` (qui en tient compte) décide. Toucher un fichier sans changer
son contenu ne change pas son `ETag`.

### Limites à connaître

- **Détection des changements** : un `stat` à chaque requête (taille, date, inode) et une relecture
  du contenu au plus toutes les `RELOAD_INTERVAL_S` secondes (60 par défaut). Une réécriture *sur
  place* qui garde la même taille et la même date (à la seconde, sur un disque à date grossière ou un
  montage réseau) peut donc attendre jusqu'à `RELOAD_INTERVAL_S`. Le remplacement par `mv` est vu tout de suite.
- **Liens symboliques** : contrôlés à chaque lecture, mais un producteur qui a le droit d'écrire dans
  `FILES_DIR` et qui joue sur le temps entre le contrôle et la lecture n'est pas arrêté. C'est
  pourquoi `FILES_DIR` n'est inscriptible que par des producteurs de confiance.
- **Logs** : ils peuvent citer le chemin d'un élément du fichier (`/0/id`) ou le nom d'un champ,
  jamais une valeur.

### Dépannage

| Symptôme | Cause probable |
|---|---|
| 404 `file_not_found` | Mauvais nom de projet ; fichier absent ; nom caché ou `.tmp` ; lien symbolique sortant. La ligne `request` porte `file`. |
| 502 `file_invalid` : « illisible (droits ?) » | Droits : fichier en 644, dossiers en 755, lisibles par l'utilisateur 10001. |
| 502 `file_invalid` : « JSON invalide » | Le producteur a écrit à moitié ou a échoué ; le log `fichier déposé refusé` donne la ligne et la colonne. |
| 502 `file_invalid` : « trop volumineux » | Fichier au-delà de `MAX_FILE_SIZE_MB`. |
| 502 `file_invalid` : « non conforme à son schéma » | Le log dit où (`/0/id`) et quelle règle. |
| Le client reçoit une ancienne version | Cherchez `file_stale` dans la ligne `request`, et `fichier déposé refusé` juste avant. |
| `/health` : `files.ready: false` | `FILES_DIR` n'existe pas ou n'est pas un dossier (montage manquant ?). |

## Rechargement à chaud

La gateway surveille `CONFIG_DIR` (`routes/`, `auth/`, `clients/` et `schemas/`) : un fichier ajouté, modifié ou
supprimé est pris en compte après `RELOAD_DEBOUNCE_MS` (300 ms par défaut), sans redémarrage ni
coupure. (Les fichiers déposés dans `FILES_DIR` ne passent pas par là : ils sont relus dès qu'ils
changent, voir « Fichiers déposés ».)

- Un fichier **invalide est refusé** avec une erreur claire dans les logs ; les autres routes ne
  sont pas touchées. S'il était déjà chargé, **sa dernière version valide reste en service**.
- Deux routes de même chemin et de même méthode : la seconde (ordre alphabétique) est refusée.
  Deux fichiers de `auth/` de même `name`, ou de `clients/` de même `name` ou de même `key` :
  idem. Une route dont le fournisseur n'existe pas (ou
  est refusé) est refusée, et redevient valide dès que le fournisseur arrive ; de même pour un
  `schema` inconnu ou refusé.
- Un rescan de sécurité tourne toutes les `RELOAD_INTERVAL_S` secondes, au cas où le disque ne
  remonterait pas les événements (NFS…). `WATCH_POLLING=true` force la surveillance par scrutation.
- `/health` (public : des compteurs, jamais un nom) passe en `degraded` (toujours HTTP 200) tant
  qu'un fichier est refusé, qu'un secret manque ou qu'une clé de consommateur est inutilisable :
  `{"status": "degraded", "routes": {"loaded", "errors", "degraded"}, "auth": {"loaded", "errors",
  "failing"}, "clients": {"loaded", "errors", "degraded"}, "cache": {"routes", "ready"},
  "files": {"routes", "ready", "errors"}}`. `routes.degraded` : routes dont un secret manque ;
  `auth.failing` : fournisseurs dont la dernière demande de jeton a échoué (information : l'amont
  a pu revenir, on ne le sait qu'à la requête suivante, donc sans `degraded`) ;
  `clients.degraded` : consommateurs dont la clé est introuvable, inutilisable ou en double ;
  `cache.routes` : routes amont avec `cache_ttl` (`ready: false` : dossier du cache inutilisable,
  donc `degraded` si une route en a besoin) ; `files.routes` : routes `local_file` (`ready: false` :
  `FILES_DIR` n'est pas un dossier, donc `degraded` si une route en a besoin) ; `files.errors` :
  fichiers déposés dont la dernière version est refusée (`degraded` : le producteur a un problème).
  L'absence de clé d'administration n'est pas un défaut.
- Les certificats d'entreprise (`CERTS_DIR`) ne sont lus qu'au démarrage.

Pour synchroniser le dossier depuis un autre serveur, écrivez **dans** le dossier existant
(`rsync --delay-updates`, par exemple) plutôt que de le remplacer : un dossier remplacé n'est plus
surveillé.

## Variables d'environnement

| Variable | Défaut | Rôle |
|---|---|---|
| `PORT` | `18007` | Port d'écoute. |
| `HOST` | `127.0.0.1` (`0.0.0.0` dans l'image) | Adresse d'écoute. |
| `CONFIG_DIR` | `./config` (`/code/config`) | Dossier de configuration (contient `routes/` et, facultatifs, `auth/`, `clients/`, `schemas/`). |
| `SECRETS_DIR` | `./secrets` (`/code/secrets`) | Dossier des secrets : un fichier par secret. |
| `APIGW_SECRET_<NOM>` | | Valeur du secret `NOM` si aucun fichier `SECRETS_DIR/NOM` n'existe. Ex. `APIGW_SECRET_ADMIN_KEY`. |
| `CERTS_DIR` | `./certs` (`/code/certs`) | CA d'entreprise ajoutées aux certificats système (`.crt`, `.pem`, `.cer`). |
| `FILES_DIR` | `./files` (`/code/files`) | Fichiers JSON déposés par les producteurs (routes `local_file`), en lecture seule. |
| `MAX_FILE_SIZE_MB` | `10` | Taille max d'un fichier déposé (1 à 1000). |
| `FILES_MEMORY_MB` | `256` | Mémoire max des fichiers déposés lus et de leurs réponses transformées gardées (16 à 1 000 000). |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`. |
| `WATCH_POLLING` | `false` | Surveillance par scrutation (montages sans événements). |
| `RELOAD_DEBOUNCE_MS` | `300` | Attente après le dernier événement avant de recharger. |
| `RELOAD_INTERVAL_S` | `60` | Rescan de sécurité de la configuration, et relecture périodique du contenu des fichiers déposés. |
| `MAX_BODY_MB` | `5` | Taille max du corps envoyé par un client. |
| `MAX_UPSTREAM_MB` | `50` | Taille max d'une réponse amont (toutes pages d'une pagination comprises). |
| `CACHE_DIR` | `./cache` (`/code/cache`) | Dossier du cache disque (en écriture). |
| `CACHE_MAX_MB` | `500` | Taille totale du cache disque. |
| `ALLOW_PYTHON_TRANSFORM` | `false` | Autorise `transform_python` dans les routes (voir « Transformation des données »). |
| `PYTHON_TRANSFORM_MB` | `512` | Mémoire maximale du processus qui exécute un `transform_python` (64 à 16384). |

`.env.example` les liste toutes. Les variables d'environnement standard `HTTPS_PROXY` / `NO_PROXY`
sont respectées pour les appels vers l'amont.

Le `docker-compose.yml` lit en plus deux variables qui ne concernent pas l'application :
`APIGW_IMAGE_TAG` (la version de l'image : `latest`, `main`, `1.2.3`) et `APIGW_MOUNT_OPTS` (`,z` :
options de montage d'un serveur où SELinux est actif).

## Logs

Une ligne JSON par événement sur la sortie standard. Chaque requête produit une ligne `request` :

```json
{"ts": "2026-12-17T15:03:41.227Z", "level": "INFO", "logger": "apigw.gateway", "msg": "request",
 "request_id": "b18e28f947ad4fbf", "method": "GET", "path": "/github/rate-limit", "status": 200,
 "duration_ms": 3.7, "route": "github/rate-limit", "upstream_status": 200}
```

Selon le cas s'ajoutent `consumer` (le consommateur authentifié, `_admin` pour l'administration),
`denied` (pourquoi un appel est refusé : `missing_key`, `invalid_key`, `route_not_allowed`,
`admin_disabled` : jamais dit au client), `auth` (fournisseur utilisé), `auth_retry: true` (l'appel a été rejoué
après un 401), `error` (code de l'erreur renvoyée), `auth_reason` (pourquoi le jeton n'a pas pu
être obtenu), `cache` (`hit`, `miss`, `shared`) et `cache_age_s`, `pages` (pagination), `partial`
(pourquoi une pagination a été interrompue), `retries` (nouvelles tentatives faites),
`transform` (`ok` ou `failed`), `transform_ms` et `transform_reason` (pourquoi elle a échoué).
Pour un fichier déposé : `file` (chemin relatif à `FILES_DIR`), `file_version` (12 premiers
caractères du SHA-256), `file_stale` (pourquoi la dernière version valide est servie à la place de
la plus récente), `not_modified` (réponse 304) et `cache` pour un résultat transformé gardé.

La query string n'est jamais loggée. Tout secret connu de la gateway est masqué (`***`) dans
tous les champs de tous les logs, exceptions comprises.

## Structure du dépôt

```
apigw/            le code (≈ 20 modules courts)
  app.py            assemblage Starlette, lifespan
  gateway.py        le chemin d'une requête : route → contrôle d'accès → jeton → amont → réponse
  config.py         rechargement à chaud (routes/, auth/, clients/, schemas/), assemblage des quatre sortes de fichiers
  loaders.py        un fichier JSON → une Route, un AuthConfig, un ClientConfig…, avec tous les contrôles
  schema.py         validation JSON Schema (configuration et fichiers déposés), messages sans valeur citée
  auth_upstream.py  fournisseurs d'authentification amont, jeton en mémoire, renouvellement
  routes.py         route, correspondance des chemins, paramètres sûrs
  proxy.py          appel amont, liste blanche d'en-têtes, TLS d'entreprise, Retry-After
  upstream.py       l'appel amont complet : jeton, nouvelles tentatives, pagination, limites de débit
  cache.py          cache disque (entrées, nettoyage) et regroupement des demandes identiques
  files.py          fichiers déposés : lecture sûre, dernière version valide, mémoire bornée, ETag
  pagination.py     les quatre méthodes de pagination, agrégation, interruption
  ratelimit.py      avertissement quand le quota amont s'épuise
  dotted.py         notation pointée sur du JSON
  transform.py      JMESPath, inject_data, un seul chemin pour l'amont, le cache et les fichiers
  sandbox.py        lance transform_python dans un processus isolé (délai, mémoire, sortie bornés)
  sandbox_child.py  le code du processus isolé : liste blanche, builtins réduits, limites système
  secrets.py        ${secret:NOM} : fournisseurs (fichier, variable), résolveur, masque
  debug.py          mode debug : appel amont et curl masqués
  auth_inbound.py   contrôle des appels entrants : clés X-API-Key (401/403), clé d'administration
  admin.py          /_admin : page des routes, détail JSON, purge du cache
  watcher.py        surveillance des dossiers
  logs.py settings.py errors.py
  schemas/          JSON Schema des fichiers de configuration
config/           exemple de dépôt de routes, prêt à être sorti dans son propre dépôt Git
docs/             guides : ajouter une route, fournisseurs d'authentification, fichiers déposés, sécurité, déploiement
deployment/       ansible/ (playbook et rôle) et routes-repo/ (modèle du dépôt de configuration : workflows, scripts, README)
scripts/          scripts de la CI
files/            fichiers déposés par les producteurs (vide dans le dépôt)
tests/            pytest (aucun accès réseau : l'amont est simulé avec respx)
Dockerfile  docker-compose.yml  .env.example  .yamllint.yml
.github/workflows/
  ci.yml              lint, tests, contrôle des fichiers de déploiement, image conteneur
  validate-config.yml workflow réutilisable : valide un dépôt de configuration avec la gateway elle-même
```

## Tests

```bash
pip install -e ".[dev]"
pytest              # ≈ 1 800 tests, une quarantaine de secondes
ruff check . && ruff format --check .
```

Les tests couvrent aussi les fichiers de déploiement : les scripts du dépôt de routes sont essayés
pour de vrai (rsync local, faux `ssh`, faux `/health`), les workflows et le rôle Ansible sont vérifiés
dans leur cohérence (chaque variable lue est définie et documentée), et chaque exemple des guides
est chargé par la gateway. Ils ne demandent ni Docker ni Podman (ceux des scripts sont ignorés si
`rsync`, `curl` ou `ssh-keygen` manquent). La CI lance en plus `yamllint`, `actionlint`, `shellcheck`
et `ansible-lint`, puis construit l'image et la fait tourner.

## Feuille de route

| Lot | Contenu | État |
|---|---|---|
| 1 | Socle : routes, proxy, rechargement à chaud, logs, `/health`, conteneur, CI | ✅ |
| 2 | Secrets `${secret:NOM}` (fichier ou variable d'environnement), mode debug | ✅ |
| 3 | Authentification amont : `bearer`, `basic`, `api_key`, `token_exchange` (2 étapes) | ✅ |
| 4 | Cache disque, pagination, retries, limites de débit amont | ✅ |
| 5 | Transformation : JMESPath, `inject_data`, Python facultatif et isolé | ✅ |
| 6 | Fichiers JSON déposés (`local_file`), schémas de validation, `ETag`/304 | ✅ |
| 7 | Clés d'API par consommateur (401/403), administration (`/_admin`), `/health` complet | ✅ |
| 8 | Déploiement : playbook Ansible, workflows GitHub (validation, copie de la configuration sans redémarrage, pile), guides, page sécurité | ✅ |
