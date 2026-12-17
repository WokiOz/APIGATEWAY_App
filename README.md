# API Gateway légère

Point d'entrée unique, pour usage interne, vers des API amont (GitHub, Aria Automation, Rundeck…).
**Une route = un fichier JSON** : ajouter ou modifier une route ne demande ni code ni redémarrage.

- Python 3.12+, 6 dépendances : Starlette, uvicorn, httpx, watchfiles, jsonschema, jmespath. Pas de base de données.
- Code (ce dépôt) et configuration (`config/`, destinée à son propre dépôt Git) sont séparés.
- Sécurisé par défaut : toute route exige une authentification, sauf `"public": true`.
- Les secrets ne sont jamais dans le dépôt ni dans les logs.

> **État d'avancement** — livraison par lots, un commit par lot (voir la fin de ce document).
> Disponible : socle, routes, proxy, rechargement à chaud, logs, `/health`, conteneur, CI, secrets,
> authentification amont (dont l'auth en 2 étapes), cache disque, pagination automatique,
> nouvelles tentatives, surveillance des limites de débit et transformation des réponses
> (JMESPath, `inject_data`, Python facultatif).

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
| `auth` | aucune | Nom d'un fournisseur de `config/auth/` : il ajoute le jeton à chaque appel amont. |
| `public` | `false` | `true` : route ouverte, sans clé. |
| `timeout` | `30` | Secondes, pour chaque appel amont. |
| `cache_ttl` | aucun | Garde la réponse amont ce nombre de secondes (1 à 604 800), voir « Cache ». |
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
vidage à la demande (`POST /_admin/cache/purge`) arrive avec l'administration (lot 7) ; en
attendant, vider le volume `cache` suffit. Une entrée abîmée est ignorée et remplacée.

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

## Rechargement à chaud

La gateway surveille `CONFIG_DIR` (`routes/` et `auth/`) : un fichier ajouté, modifié ou supprimé est pris en compte
après `RELOAD_DEBOUNCE_MS` (300 ms par défaut), sans redémarrage ni coupure.

- Un fichier **invalide est refusé** avec une erreur claire dans les logs ; les autres routes ne
  sont pas touchées. S'il était déjà chargé, **sa dernière version valide reste en service**.
- Deux routes de même chemin et de même méthode : la seconde (ordre alphabétique) est refusée.
  Deux fichiers de `auth/` de même `name` : idem. Une route dont le fournisseur n'existe pas (ou
  est refusé) est refusée, et redevient valide dès que le fournisseur arrive.
- Un rescan de sécurité tourne toutes les `RELOAD_INTERVAL_S` secondes, au cas où le disque ne
  remonterait pas les événements (NFS…). `WATCH_POLLING=true` force la surveillance par scrutation.
- `/health` passe en `degraded` (toujours HTTP 200) tant qu'un fichier est refusé :
  `{"status": "degraded", "routes": {"loaded", "errors", "degraded"}, "auth": {"loaded", "errors"},
  "cache": {"routes", "ready"}}` (`cache.routes` : routes avec `cache_ttl` ; `ready: false` : dossier
  du cache inutilisable, donc `degraded` si une route en a besoin).
- Les certificats d'entreprise (`CERTS_DIR`) ne sont lus qu'au démarrage.

Pour synchroniser le dossier depuis un autre serveur, écrivez **dans** le dossier existant
(`rsync --delay-updates`, par exemple) plutôt que de le remplacer : un dossier remplacé n'est plus
surveillé.

## Variables d'environnement

| Variable | Défaut | Rôle |
|---|---|---|
| `PORT` | `18007` | Port d'écoute. |
| `HOST` | `127.0.0.1` (`0.0.0.0` dans l'image) | Adresse d'écoute. |
| `CONFIG_DIR` | `./config` (`/code/config`) | Dossier de configuration (contient `routes/` et, facultatif, `auth/`). |
| `SECRETS_DIR` | `./secrets` (`/code/secrets`) | Dossier des secrets : un fichier par secret. |
| `APIGW_SECRET_<NOM>` | | Valeur du secret `NOM` si aucun fichier `SECRETS_DIR/NOM` n'existe. |
| `CERTS_DIR` | `./certs` (`/code/certs`) | CA d'entreprise ajoutées aux certificats système (`.crt`, `.pem`, `.cer`). |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`. |
| `WATCH_POLLING` | `false` | Surveillance par scrutation (montages sans événements). |
| `RELOAD_DEBOUNCE_MS` | `300` | Attente après le dernier événement avant de recharger. |
| `RELOAD_INTERVAL_S` | `60` | Rescan de sécurité. |
| `MAX_BODY_MB` | `5` | Taille max du corps envoyé par un client. |
| `MAX_UPSTREAM_MB` | `50` | Taille max d'une réponse amont (toutes pages d'une pagination comprises). |
| `CACHE_DIR` | `./cache` (`/code/cache`) | Dossier du cache disque (en écriture). |
| `CACHE_MAX_MB` | `500` | Taille totale du cache disque. |
| `ALLOW_PYTHON_TRANSFORM` | `false` | Autorise `transform_python` dans les routes (voir « Transformation des données »). |
| `PYTHON_TRANSFORM_MB` | `512` | Mémoire maximale du processus qui exécute un `transform_python` (64 à 16384). |

`.env.example` les liste toutes. Les variables d'environnement standard `HTTPS_PROXY` / `NO_PROXY`
sont respectées pour les appels vers l'amont.

## Logs

Une ligne JSON par événement sur la sortie standard. Chaque requête produit une ligne `request` :

```json
{"ts": "2026-12-17T15:03:41.227Z", "level": "INFO", "logger": "apigw.gateway", "msg": "request",
 "request_id": "b18e28f947ad4fbf", "method": "GET", "path": "/github/rate-limit", "status": 200,
 "duration_ms": 3.7, "route": "github/rate-limit", "upstream_status": 200}
```

Selon le cas s'ajoutent `auth` (fournisseur utilisé), `auth_retry: true` (l'appel a été rejoué
après un 401), `error` (code de l'erreur renvoyée), `auth_reason` (pourquoi le jeton n'a pas pu
être obtenu), `cache` (`hit`, `miss`, `shared`) et `cache_age_s`, `pages` (pagination), `partial`
(pourquoi une pagination a été interrompue), `retries` (nouvelles tentatives faites),
`transform` (`ok` ou `failed`), `transform_ms` et `transform_reason` (pourquoi elle a échoué).

La query string n'est jamais loggée. Tout secret connu de la gateway est masqué (`***`) dans
tous les champs de tous les logs, exceptions comprises.

## Structure du dépôt

```
apigw/            le code (≈ 20 modules courts)
  app.py            assemblage Starlette, lifespan
  gateway.py        le chemin d'une requête : route → contrôle d'accès → jeton → amont → réponse
  config.py         rechargement à chaud (routes/ et auth/), assemblage routes ↔ fournisseurs
  loaders.py        un fichier JSON → une Route ou un AuthConfig, avec tous les contrôles
  schema.py         validation JSON Schema, messages en français sans valeur citée
  auth_upstream.py  fournisseurs d'authentification amont, jeton en mémoire, renouvellement
  routes.py         route, correspondance des chemins, paramètres sûrs
  proxy.py          appel amont, liste blanche d'en-têtes, TLS d'entreprise, Retry-After
  upstream.py       l'appel amont complet : jeton, nouvelles tentatives, pagination, limites de débit
  cache.py          cache disque (entrées, nettoyage) et regroupement des demandes identiques
  pagination.py     les quatre méthodes de pagination, agrégation, interruption
  ratelimit.py      avertissement quand le quota amont s'épuise
  dotted.py         notation pointée sur du JSON
  transform.py      JMESPath, inject_data, un seul chemin pour l'amont, le cache et les fichiers
  sandbox.py        lance transform_python dans un processus isolé (délai, mémoire, sortie bornés)
  sandbox_child.py  le code du processus isolé : liste blanche, builtins réduits, limites système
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
pytest              # ≈ 825 tests, une quinzaine de secondes
ruff check . && ruff format --check .
```

## Feuille de route

| Lot | Contenu | État |
|---|---|---|
| 1 | Socle : routes, proxy, rechargement à chaud, logs, `/health`, conteneur, CI | ✅ |
| 2 | Secrets `${secret:NOM}` (fichier ou variable d'environnement), mode debug | ✅ |
| 3 | Authentification amont : `bearer`, `basic`, `api_key`, `token_exchange` (2 étapes) | ✅ |
| 4 | Cache disque, pagination, retries, limites de débit amont | ✅ |
| 5 | Transformation : JMESPath, `inject_data`, Python facultatif et isolé | ✅ |
| 6 | Fichiers JSON déposés (`local_file`) | à venir |
| 7 | Clés clients, administration | à venir |
| 8 | Déploiement Ansible, guides, sécurité | à venir |
