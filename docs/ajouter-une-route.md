# Ajouter une route, de la pull request à la production

Une route est un fichier JSON du dépôt de configuration. Ce guide suit une route du premier
fichier jusqu'au premier appel en production. **Exemple suivi ici** : exposer les membres d'une
équipe GitHub à un portail interne.

| Étape | Ce que vous faites | Où |
|---|---|---|
| 1 | Écrire le fichier de la route | `routes/` |
| 2 | Autoriser le consommateur | `clients/` |
| 3 | Créer les secrets nouveaux, s'il y en a | GitHub, puis le serveur |
| 4 | Valider en local | votre poste |
| 5 | Ouvrir la pull request | GitHub |
| 6 | Fusionner, puis vérifier | GitHub, puis `curl` |

Les champs d'une route sont décrits dans le [README](../README.md#écrire-une-route) ; la mise en place
du dépôt de configuration et de son déploiement dans le
[README du dépôt de routes](../deployment/routes-repo/README.md).

## 1. Écrire le fichier de la route

Créez `routes/github/team-members.json`. Le nom du fichier (sans `.json`) est l'identifiant de la
route : il apparaît dans les logs (`github/team-members`) et dans la page d'administration. Rangez
les routes dans un sous-dossier par API amont.

```json
{
  "description": "Membres d'une équipe GitHub",
  "path": "/github/orgs/{org}/teams/{team}/members",
  "upstream": "https://api.github.com/orgs/{org}/teams/{team}/members",
  "headers": { "Accept": "application/vnd.github+json" },
  "auth": "github",
  "cache_ttl": 300,
  "pagination": { "method": "link_header", "page_size": 100, "max_pages": 10 }
}
```

Ce que dit ce fichier :

- `path` : l'adresse que les consommateurs appellent ; `{org}` et `{team}` sont des paramètres, un
  par segment. Elle commence par `/`, sans `/` final.
- `upstream` : l'API appelée en amont ; les mêmes paramètres y sont repris (ils ne peuvent pas
  figurer dans l'hôte).
- `auth` : le fournisseur d'authentification de `auth/github.json`. La route ne contient aucun
  secret, et ne sait pas comment on s'authentifie ([guide](fournisseurs-auth.md)).
- `cache_ttl` : garde la réponse 5 minutes, pour ne pas solliciter l'amont à chaque appel.
- `pagination` : suit toutes les pages et rend un seul tableau.

Sans `"public": true`, la route est **fermée** : sans clé, la réponse est 401. Les autres champs
(`methods`, `forward_query`, `retries`, `transform`…) ne s'ajoutent que si vous en avez besoin :
tout champ inconnu est refusé, une faute de frappe ne passe jamais inaperçue.

## 2. Autoriser le consommateur

Chaque consommateur (Rundeck, un job CI, un portail…) a sa **propre clé** et la liste des chemins
qu'il peut appeler. Un consommateur déjà déclaré dont la liste couvre le nouveau chemin
(`/github/*`) n'a rien à changer. Pour un nouveau, créez `clients/portail.json` :

```json
{
  "name": "portail",
  "description": "Portail interne : lecture des équipes GitHub.",
  "key": "${secret:CLIENT_PORTAIL_KEY}",
  "routes": ["/github/orgs/*/teams", "/github/orgs/*/teams/*/members"]
}
```

- `key` ne contient jamais la clé, seulement le nom de son secret.
- `routes` : le plus étroit possible. `*` remplace n'importe quelle suite de caractères ; le motif
  est comparé au chemin réellement appelé.
- Une clé valide sur un chemin qui n'est pas dans `routes` reçoit **403** ; sans clé, **401**.

Une route ouverte à tous s'écrit `"public": true` dans la route : elle se justifie en revue, et
ne doit rien exposer de sensible.

## 3. Créer les secrets nouveaux

Ici : la clé du portail, `CLIENT_PORTAIL_KEY`. Une valeur aléatoire suffit, que vous remettez au
portail par un canal sûr :

```bash
openssl rand -hex 32
```

Dans le dépôt de configuration, un secret est un secret GitHub nommé `APIGW_SECRET_<NOM>`, soit
ici `APIGW_SECRET_CLIENT_PORTAIL_KEY` (*Settings → Secrets and variables → Actions*, ou
`gh secret set APIGW_SECRET_CLIENT_PORTAIL_KEY`). Lancez ensuite **Déployer la pile** (*Actions →
Run workflow*) : le fichier `secrets/CLIENT_PORTAIL_KEY` est déposé sur le serveur, sans
redémarrer le conteneur.

**Faites-le avant de fusionner la route.** Dans l'autre ordre, la route existe mais son secret
manque : elle répond `500 misconfigured`, `/health` passe en `degraded`, et le contrôle de santé
du déploiement échoue. Rien de grave (ajouter le secret répare), mais autant l'éviter. Sans
automatisation, le secret est un fichier du dossier `secrets/` du serveur
([README](../README.md#secrets)).

## 4. Valider en local

La validation lancée sur la pull request est la gateway elle-même ; vous pouvez la lancer avant :

```bash
pip install /chemin/vers/APIGATEWAY_App       # une fois
python -m apigw check .
```

```
7 route(s), 2 fournisseur(s) d'authentification, 2 consommateur(s) et 1 schéma(s) valides, 0 erreur(s)
```

Le code de retour est `0` si tout est valide, `1` si un fichier est refusé (une ligne
`ERREUR fichier : message` par fichier). La commande vérifie le JSON, les JSON Schemas, les
références entre fichiers (un `auth` inconnu est refusé), les routes en double et les secrets
écrits en clair. Elle ne vérifie ni que l'API amont existe, ni que les secrets existent sur le
serveur.

Pour essayer la route pour de vrai, lancez la gateway sur ce dossier, les secrets passant par des
variables d'environnement (rien n'est écrit sur le disque) :

```bash
export CONFIG_DIR="$PWD"
export APIGW_SECRET_GITHUB_TOKEN="$(gh auth token)"
export APIGW_SECRET_CLIENT_PORTAIL_KEY="$(openssl rand -hex 32)"
python -m apigw & GATEWAY=$!                       # http://127.0.0.1:18007
sleep 2
curl -H "X-API-Key: $APIGW_SECRET_CLIENT_PORTAIL_KEY" \
  http://127.0.0.1:18007/github/orgs/acme/teams/devs/members
kill $GATEWAY
```

Mettez `"debug": true` dans la route pour lire dans les logs l'appel envoyé à l'amont et la commande
`curl` équivalente, secrets masqués ; retirez-le avant de fusionner.

### Quand la validation refuse un fichier

| Message | Cause |
|---|---|
| `champ inconnu ou non supporté : timout` | Faute de frappe dans un nom de champ. |
| `fournisseur d'authentification inconnu ou refusé : 'gitub'` | `auth` ne désigne aucun fichier de `auth/` (voir son champ `name`), ou ce fichier est lui-même refusé. |
| `'Authorization' ressemble à un secret, écrit en clair` | Une valeur secrète est dans la route : remplacez-la par `${secret:NOM}`. |
| `référence de secret invalide (attendu : ${secret:NOM})` | Le nom ne comporte que des lettres, chiffres et `_` (64 au plus) : `${secret:mon-nom}` est refusé. |
| `conflit : même chemin et même méthode que routes/…` | Deux fichiers exposent le même chemin avec la même méthode. |
| `chemin réservé à la gateway : /health` | `/health` et `/_admin/*` ne sont pas disponibles pour une route. |
| `l'hôte de upstream ne peut contenir ni paramètre ni secret` | Un client ne choisit jamais le serveur appelé. |
| `une route a upstream (API amont) ou local_file (fichier déposé), l'un ou l'autre` | La route n'a ni l'un ni l'autre, ou les deux. |
| `transform_python est désactivé` | Ce champ exige `ALLOW_PYTHON_TRANSFORM=true` ; la variable de dépôt `APIGW_ALLOW_PYTHON_TRANSFORM` règle la validation **et** le serveur. |
| `JSON invalide : … line 1 column 22` | Virgule, guillemet ou accolade en trop ou manquant. |

## 5. Ouvrir la pull request

La validation se lance toute seule (contrôle **validate / Valider la configuration**). Elle
reprend les lignes `ERREUR` ci-dessus dans le journal de l'exécution.

La personne qui relit vérifie ce que la validation ne peut pas savoir :

- [ ] la route fait ce que dit sa `description`, vers la bonne API et le bon chemin ;
- [ ] aucun secret en clair (la validation en repère beaucoup, pas tous) ;
- [ ] `"public": true` est justifié, et la route n'expose rien de sensible ;
- [ ] les `routes` d'un consommateur sont le plus étroites possible ;
- [ ] `forward_query` et `forward_headers` ne laissent passer que le nécessaire ;
- [ ] `verify_ssl` n'est pas à `false` (sinon, une raison écrite) ; `debug` est retiré ;
- [ ] les secrets nouveaux existent déjà (étape 3).

## 6. Fusionner, puis vérifier

À la fusion dans `main`, **Déployer la configuration** se lance (si le changement touche `routes/`,
`auth/`, `clients/` ou `schemas/`) :

1. la configuration est validée une seconde fois ;
2. elle est copiée dans `config/` du serveur : seuls les fichiers changés sont envoyés, tous
   ensemble à la fin ;
3. la gateway la recharge en quelques secondes au plus, sans redémarrage ;
4. le workflow attend que `/health` réponde « ok ».

```
À envoyer : 2 fichier(s). À supprimer : 0 fichier(s) (maximum autorisé : 20).
Synchronisation terminée.
La gateway répond « ok » : {"status":"ok", … }
```

Essayez la route depuis la machine du consommateur :

```bash
curl -H "X-API-Key: $CLE" https://gateway.example.com/github/orgs/acme/teams/devs/members
```

Pour voir ce que la gateway a chargé (routes, secrets présents ou manquants, fichiers refusés),
ouvrez `/_admin/routes` dans un navigateur ou lisez le JSON de `/_admin/routes/details` avec la
clé d'administration ([Administration](../README.md#administration)).

Si le contrôle de santé échoue (`degraded`), le message dit où regarder : `routes.degraded` (un
secret manque), `clients.degraded` (la clé d'un consommateur est introuvable ou inutilisable),
`…errors` (un fichier est refusé). Un fichier refusé n'arrête pas les autres routes, et sa dernière
version valide reste en service.

## Modifier, retirer, revenir en arrière

- **Modifier** une route : la même pull request. Son cache est vidé à chaque modification du fichier.
- **Retirer** une route : supprimez son fichier. Les appels suivants reçoivent 404 : prévenez ses
  consommateurs d'abord. Retirer un fichier de `clients/` retire l'accès de ce consommateur.
- **Revenir en arrière** : `git revert` de la fusion, puis la même pull request. Plus de
  20 suppressions d'un coup arrêtent le déploiement (garde-fou contre une erreur de branche) ; le
  README du dépôt de routes dit comment lever ce plafond.
- **Changer une valeur secrète** ne passe pas par une pull request : mettez à jour le secret
  GitHub et lancez **Déployer la pile**. La nouvelle valeur sert dès l'appel suivant.

## Pour aller plus loin

- [Fournisseurs d'authentification](fournisseurs-auth.md) : comment la gateway se présente à
  l'API amont (GitHub, Aria, Rundeck…).
- [Fichiers déposés](fichiers-deposes.md) : exposer un fichier JSON produit par un job.
- Cache, pagination, nouvelles tentatives et transformations : sections du
  [README](../README.md#cache-pagination-et-fiabilité), et `config/README.md` pour des exemples.
