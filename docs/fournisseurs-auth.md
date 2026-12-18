# Fournisseurs d'authentification

Une API amont veut savoir **qui** l'appelle : un jeton, un identifiant et un mot de passe, une
clé. Cela ne regarde pas les routes. Un **fournisseur** (un fichier de `auth/`) sait comment la
gateway se présente ; une route écrit seulement `"auth": "<nom>"`. Changer de mode d'authentification
ou de secret, c'est modifier un fichier, pas dix routes ; plusieurs routes partagent un fournisseur.

```
consommateur ──X-API-Key──▶ gateway ──(1) connexion, avec les secrets──▶ service de jetons
                              │  ◀────────────── jeton, gardé en mémoire ──────┘
                              └──(2) l'appel, avec le jeton posé ──────────────▶ API amont
```

L'étape (1) n'existe que pour les API qui demandent d'abord un jeton (`token_exchange`). Le
consommateur ne voit rien de tout cela, et ses propres identifiants ne sont jamais transmis à
l'amont. La référence complète (champs, comportements, dépannage) est dans le
[README](../README.md#authentification-vers-lamont) ; ce guide donne un fichier prêt à adapter
par cas courant.

## Quel type choisir

| L'API amont demande… | `type` | Exemple ci-dessous |
|---|---|---|
| un jeton fixe, en `Authorization: Bearer …` | `bearer` | GitHub |
| une clé fixe dans un en-tête qui lui est propre | `api_key`, `inject.header` | Rundeck |
| un identifiant et un mot de passe (HTTP Basic) | `basic` | Jenkins |
| une clé dans l'adresse (`?api_key=…`) | `api_key`, `inject.query_param` | API historique |
| de se connecter d'abord pour obtenir un jeton qui expire | `token_exchange` | Aria Automation |

Dans tous les cas, `token`, `key` et `password` ne s'écrivent que sous la forme `${secret:NOM}` :
une valeur en clair fait refuser le fichier. `NOM` : lettres, chiffres et `_`, 64 caractères au
plus. Un fournisseur se désigne par son champ `name`, unique, qui peut différer du nom du fichier.

## GitHub : un jeton fixe (`bearer`)

`auth/github.json` :

```json
{
  "name": "github",
  "type": "bearer",
  "token": "${secret:GITHUB_TOKEN}"
}
```

La gateway envoie `Authorization: Bearer <jeton>`. Créez un jeton à **droits minimaux** (un
*fine-grained personal access token* en lecture seule, limité aux organisations et aux dépôts
utiles) : tout ce que ce jeton peut lire, la gateway peut l'exposer. Un jeton d'installation de
GitHub App convient aussi, mais il expire au bout d'une heure : la gateway ne sait pas le renouveler
(il faudrait signer un JWT), il faut donc le remplacer régulièrement.

## Rundeck : une clé dans un en-tête propre (`api_key`)

`auth/rundeck.json` :

```json
{
  "name": "rundeck",
  "type": "api_key",
  "key": "${secret:RUNDECK_TOKEN}",
  "inject": { "header": "X-Rundeck-Auth-Token" }
}
```

`routes/rundeck-api/projects.json`, une route qui l'utilise :

```json
{
  "description": "Projets Rundeck, tels que les voit le jeton de la gateway",
  "path": "/rundeck-api/projects",
  "upstream": "https://rundeck.example.com/api/41/projects",
  "headers": { "Accept": "application/json" },
  "auth": "rundeck",
  "cache_ttl": 60
}
```

Créez le jeton dans Rundeck (*User profile → User API Tokens*), pour un compte de service dont
les droits se limitent à ce qu'il faut. Remplacez l'hôte, et le numéro de version de l'API par
celui de votre Rundeck. Pour un consommateur de la gateway, `clients/` doit autoriser le
chemin `/rundeck-api/*` : le motif `/rundeck/*` ne le couvre pas.

## Jenkins et consorts : identifiant et mot de passe (`basic`)

`auth/jenkins.json` :

```json
{
  "name": "jenkins",
  "type": "basic",
  "username": "svc-gateway",
  "password": "${secret:JENKINS_TOKEN}"
}
```

La gateway envoie `Authorization: Basic base64(identifiant:mot de passe)`. L'identifiant est un
texte (ou une référence `${secret:NOM}`, si vous préférez le garder secret) ; avec Jenkins, le
« mot de passe » est le jeton d'API du compte, pas son mot de passe de connexion.

## Une clé dans l'adresse (`api_key` avec `query_param`)

`auth/legacy-api.json` :

```json
{
  "name": "legacy-api",
  "type": "api_key",
  "key": "${secret:LEGACY_API_KEY}",
  "inject": { "query_param": "api_key" }
}
```

À réserver aux API qui n'acceptent pas d'en-tête : une clé dans l'adresse finit dans les journaux
de l'amont et des proxys intermédiaires. La gateway, elle, ne journalise jamais la query string,
et masque la clé partout.

## Aria Automation : se connecter, puis appeler (`token_exchange`)

C'est le cas des API qui échangent d'abord des identifiants contre un jeton qui expire.
`auth/aria.json` :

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

- **Étape 1** : `token_request` est l'équivalent du `curl` de connexion. `token_path` dit où lire le
  jeton dans la réponse JSON (`access_token`, `data.token`, `items.0.value`) ; `expires_in_path`,
  où lire sa durée de vie en secondes, sinon `default_ttl` s'applique.
- **Étape 2** : `inject` dit où poser le jeton sur chaque appel. Celui de cet exemple est la valeur
  par défaut : sans `inject`, le jeton part en `Authorization: Bearer {token}`.
- La gateway ne se connecte qu'**une fois** même sous 50 appels simultanés, renouvelle le jeton
  une minute avant son expiration, le rejoue une fois si l'amont répond 401, et ne le montre
  jamais (ni logs, ni réponses, ni `/health`).

Une variante fréquente part d'un **jeton d'API** (*refresh token*) plutôt que d'un mot de passe :
`auth/aria-api-token.json`.

```json
{
  "name": "aria-api-token",
  "type": "token_exchange",
  "token_request": {
    "method": "POST",
    "url": "https://aria.example/iaas/api/login",
    "headers": { "Content-Type": "application/json" },
    "body": { "refreshToken": "${secret:ARIA_API_TOKEN}" }
  },
  "token_path": "token",
  "default_ttl": 1500
}
```

Les noms de champs et les durées de vie dépendent de la version du produit : essayez d'abord la
connexion avec `curl`, et recopiez dans le fichier ce que vous voyez dans la réponse. Remplacez
l'hôte `aria.example` dans les deux cas.

`routes/aria/networks.json`, une route qui utilise l'un ou l'autre :

```json
{
  "description": "Réseaux d'Aria Automation (liste paginée par $skip et $top)",
  "path": "/aria/networks",
  "upstream": "https://aria.example/iaas/api/networks",
  "headers": { "Accept": "application/json" },
  "auth": "aria",
  "cache_ttl": 120,
  "pagination": {
    "method": "offset_limit",
    "offset_param": "$skip",
    "limit_param": "$top",
    "page_size": 100,
    "items_path": "content"
  }
}
```

## Les secrets de ces fournisseurs

La gateway lit `${secret:NOM}` dans le fichier `secrets/NOM` du serveur, au moment de l'appel.
Avec le dépôt de configuration, chaque secret est un secret GitHub nommé `APIGW_SECRET_<NOM>`,
déposé sur le serveur par **Déployer la pile** (voir le
[README du dépôt de routes](../deployment/routes-repo/README.md)).

| Fournisseur | Secrets à créer | Secrets GitHub |
|---|---|---|
| `github` | `GITHUB_TOKEN` | `APIGW_SECRET_GITHUB_TOKEN` |
| `rundeck` | `RUNDECK_TOKEN` | `APIGW_SECRET_RUNDECK_TOKEN` |
| `jenkins` | `JENKINS_TOKEN` | `APIGW_SECRET_JENKINS_TOKEN` |
| `legacy-api` | `LEGACY_API_KEY` | `APIGW_SECRET_LEGACY_API_KEY` |
| `aria` | `ARIA_USER`, `ARIA_PASSWORD` | `APIGW_SECRET_ARIA_USER`, `APIGW_SECRET_ARIA_PASSWORD` |
| `aria-api-token` | `ARIA_API_TOKEN` | `APIGW_SECRET_ARIA_API_TOKEN` |

Le préfixe `APIGW_SECRET_` règle aussi un détail : GitHub refuse un nom de secret qui commence
par `GITHUB_`, alors que `${secret:GITHUB_TOKEN}` est un nom tout à fait valable pour la gateway.

## Vérifier un fournisseur

1. **`"debug": true`** sur une route qui l'utilise : les logs montrent l'appel envoyé à l'amont, sa
   réponse résumée et la commande `curl` équivalente. Les valeurs secrètes y sont remplacées par `***`.
   Pour un fournisseur `token_exchange`, `"debug": true` dans le fichier du fournisseur journalise de
   même la demande de connexion. Retirez-les ensuite.
2. **`/_admin/routes/details`** (clé d'administration) : pour chaque fournisseur, `token_present`,
   `expires_at`, `last_refresh`, `refreshes`, `last_error` (la catégorie de l'erreur, jamais la réponse
   de l'amont) et l'état de ses secrets (`present` ou `missing`).
3. **`/health`** (public) : `auth.failing` compte les fournisseurs dont la dernière connexion a échoué.

```bash
curl -H "X-Admin-Key: $ADMIN_KEY" https://gateway.example.com/_admin/routes/details
```

## Changer ou faire tourner un identifiant

- **Fournisseur statique** (`bearer`, `basic`, `api_key`) : le secret est relu à chaque appel. Changez la
  valeur (secret GitHub, puis **Déployer la pile**) : l'appel suivant l'utilise. Ni redémarrage, ni cache à purger.
- **`token_exchange`** : modifier un secret de connexion, ou le fichier du fournisseur (même juste sa
  description), fait oublier le jeton en mémoire : la connexion repart tout de suite avec les valeurs
  actuelles. Si l'amont refuse des identifiants (400, 401, 403), la gateway n'insiste que toutes les
  60 secondes, pour ne pas verrouiller le compte.
- **Un identifiant compromis** : révoquez-le d'abord chez l'amont, puis posez le nouveau dans le secret.

## Quand l'amont refuse

| Réponse du client | Signification |
|---|---|
| `502 auth_failed` | La connexion à l'amont a échoué (service injoignable, identifiants refusés, `token_path` qui ne trouve rien). Les logs disent pourquoi : cherchez `échec d'obtention du jeton`, champ `reason`. |
| `502 upstream_unauthorized` | L'API refuse le jeton que la gateway lui présente : droits insuffisants, ou `inject` qui ne correspond pas à ce que l'API attend. Le client n'y est pour rien. |
| `500 misconfigured` | Un secret du fournisseur manque sur le serveur. Ajoutez-le : la route fonctionne aussitôt. |

Le tableau de dépannage complet termine la section
[« Authentification vers l'amont »](../README.md#authentification-vers-lamont) du README.

## Un type que la gateway ne connaît pas

OAuth2 `client_credentials`, signature de requêtes… : un type de fournisseur est une classe courte
dans `apigw/auth_upstream.py`, une ligne dans `PROVIDER_TYPES` et un bloc dans
`apigw/schemas/auth.schema.json` (voir [le README](../README.md#ajouter-un-type-de-fournisseur)). Pour
une API qui échange un identifiant contre un jeton avec une requête simple, `token_exchange` suffit
souvent.
