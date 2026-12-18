# Configuration de l'API Gateway

Ce dépôt est la **configuration** d'une [API Gateway](https://github.com/WokiOz/APIGATEWAY_App) :
**un fichier JSON par route**, les fournisseurs d'authentification, les consommateurs et les
schémas. Il ne contient **aucun secret** : les routes les désignent par `${secret:NOM}`, et leurs
valeurs sont des secrets GitHub.

Ajouter ou modifier une route, c'est une pull request. À la fusion dans `main` :

1. la gateway elle-même **valide** la configuration (JSON, JSON Schemas, références entre
   fichiers, routes en double) ;
2. si elle est valide, et seulement alors, `rsync` la **copie** dans `config/` du serveur ;
3. la gateway la **recharge à chaud** : ni redémarrage ni coupure ;
4. le workflow interroge `/health` et échoue si la gateway n'est pas « ok ».

Une configuration refusée par la validation n'atteint jamais le serveur.

## Ce que contient le dépôt

```
routes/              une route = un fichier JSON (sous-dossiers libres)
auth/                fournisseurs d'authentification vers l'amont
clients/             consommateurs de la gateway (une clé d'API chacun, lue dans un secret)
schemas/             JSON Schemas des fichiers déposés (facultatif)
certs/               certificats d'entreprise publics (facultatif)
deploy/              scripts et réglages du déploiement
.github/workflows/
  validate.yml       valide chaque pull request
  deploy-config.yml  valide, puis copie la configuration à chaque fusion dans main
  deploy-stack.yml   à lancer à la main : installe ou met à jour le conteneur sur le serveur
```

Seuls `routes/`, `auth/`, `clients/` et `schemas/` sont copiés sur le serveur, et seulement leurs
fichiers `.json`. Les formats sont décrits dans le
[README de la gateway](https://github.com/WokiOz/APIGATEWAY_App#readme) et dans le
[guide « Ajouter une route »](https://github.com/WokiOz/APIGATEWAY_App/blob/main/docs/ajouter-une-route.md).

## Mise en place (une seule fois)

### 1. Copier ce modèle

Copiez le contenu de `deployment/routes-repo/` du dépôt de la gateway à la racine de ce dépôt
(`deploy/`, `.github/`, ce README), puis ajoutez vos dossiers `routes/`, `auth/`…

```bash
cp -r /chemin/vers/APIGATEWAY_App/deployment/routes-repo/. .
```

Les workflows désignent le dépôt `WokiOz/APIGATEWAY_App`. Si votre copie de la gateway est ailleurs,
remplacez ce nom dans les trois workflows et ajoutez `gateway_repository: votre-compte/votre-depot`
aux appels de la validation.

### 2. Préparer le serveur

Sur le serveur :

- un accès SSH pour un **utilisateur dédié** au déploiement (`deploy`, par exemple) ;
- `rsync`, `curl` et `python3` ;
- Docker avec le plugin `docker compose`, ou Podman avec `podman-compose` (en root : Podman
  rootless n'est pas automatisé) ;
- les droits root pour cet utilisateur : `sudo` **sans mot de passe** (Ansible crée `secrets/` au
  nom de l'utilisateur du conteneur et pilote Docker). Connexion directe en `root` : ajoutez
  `apigw_become: false` dans `deploy/vars.yml`.

Le compte de déploiement est puissant : réservez-lui une clé qui ne sert qu'à cela (étape 3) et
protégez `main` (étape 7). L'environnement GitHub facultatif de la section « Protéger le
déploiement » ajoute une approbation humaine.

Le dossier `/srv/apigw` et tout ce qu'il contient sont créés par le premier déploiement de la
pile (étape 6).

### 3. Créer la clé de déploiement

```bash
ssh-keygen -t ed25519 -N "" -C "apigw-deploy" -f apigw_deploy
ssh-copy-id -i apigw_deploy.pub deploy@gateway.example.com
```

(ou ajoutez le contenu de `apigw_deploy.pub` à `~/.ssh/authorized_keys` de l'utilisateur de
déploiement). La clé privée `apigw_deploy` devient le secret `APIGW_DEPLOY_SSH_KEY` (étape 5) :
supprimez ensuite les deux fichiers de votre poste. Une clé protégée par une phrase secrète est
refusée par le workflow.

### 4. Relever l'empreinte du serveur

Le workflow ne fait jamais confiance à un serveur « sur parole » : il se connecte seulement si
l'empreinte attendue correspond. Relevez-la **et comparez-la** avec celle du serveur :

```bash
ssh-keyscan -t ed25519 gateway.example.com > known_hosts.txt
ssh-keygen -lf known_hosts.txt                                # vue depuis votre poste
ssh deploy@gateway.example.com ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub   # vue du serveur
```

Les deux empreintes `SHA256:…` doivent être identiques. Le contenu de `known_hosts.txt` (une
ligne) est la valeur de la variable `APIGW_DEPLOY_KNOWN_HOSTS`. Avec un port SSH autre que 22,
ajoutez `-p 2222` à `ssh-keyscan` : la ligne obtenue porte le port (`[serveur]:2222 …`).

### 5. Enregistrer les variables et les secrets

Dans GitHub : *Settings → Secrets and variables → Actions*, onglets **Variables** et **Secrets**
(ou la commande `gh` indiquée).

**Variables** (des réglages, pas des secrets) :

| Nom | Requis | Défaut | Rôle |
|---|---|---|---|
| `APIGW_DEPLOY_HOST` | oui | | Nom ou adresse IPv4 du serveur. |
| `APIGW_DEPLOY_USER` | oui | | Utilisateur SSH de déploiement. |
| `APIGW_DEPLOY_KNOWN_HOSTS` | oui | | La ligne `known_hosts` du serveur (étape 4). |
| `APIGW_DEPLOY_DIR` | non | `/srv/apigw` | Dossier d'installation sur le serveur. |
| `APIGW_DEPLOY_SSH_PORT` | non | `22` | Port SSH. |
| `APIGW_PORT` | non | `18007` | Port de la gateway sur le serveur. |
| `APIGW_GATEWAY_REF` | non | `main` | Version de la gateway : un tag (`v1.2.3`) en production. Il choisit à la fois le code qui valide et l'image qui tourne (`v1.2.3` → image `1.2.3`). |
| `APIGW_ALLOW_PYTHON_TRANSFORM` | non | `false` | `true` autorise `transform_python` dans les routes. **Une seule valeur** pour la validation et le serveur : sinon une route serait acceptée ici et refusée là-bas. |

**Secrets** :

| Nom | Requis | Rôle |
|---|---|---|
| `APIGW_DEPLOY_SSH_KEY` | oui | La clé privée de l'étape 3, en entier. |
| `APIGW_SECRET_<NOM>` | un par secret | Devient le fichier `secrets/<NOM>` du serveur : `APIGW_SECRET_GITHUB_TOKEN` répond à `${secret:GITHUB_TOKEN}`. Le nom reste en MAJUSCULES (GitHub les affiche ainsi) et se limite à des lettres, chiffres et `_`. |
| `APIGW_REGISTRY_PASSWORD` | si l'image est privée | Jeton d'accès au registre d'images (droit `read:packages`). |
| `APIGW_GATEWAY_TOKEN` | si le dépôt de la gateway est privé | Jeton qui lit le code de la gateway. |

```bash
gh variable set APIGW_DEPLOY_HOST --body gateway.example.com
gh variable set APIGW_DEPLOY_USER --body deploy
gh variable set APIGW_DEPLOY_KNOWN_HOSTS < known_hosts.txt
gh secret set APIGW_DEPLOY_SSH_KEY < apigw_deploy
gh secret set APIGW_SECRET_GITHUB_TOKEN          # la valeur se saisit sans s'afficher
```

Une clé pour un consommateur de la gateway est un secret comme un autre :
`openssl rand -hex 32`, puis `gh secret set APIGW_SECRET_CLIENT_RUNDECK_KEY`, et le fichier de
`clients/` écrit `"key": "${secret:CLIENT_RUNDECK_KEY}"`.

### 6. Premier déploiement

Dans *Actions*, lancez **Déployer la pile** (*Run workflow*, branche `main`). Il crée les dossiers
du serveur, y dépose `docker-compose.yml`, `.env` et les secrets, télécharge l'image et démarre le
conteneur, puis attend que `/health` réponde. Avec **Essai à blanc**, il montre ce qui changerait
sans rien modifier.

Ensuite seulement, lancez **Déployer la configuration** (ou fusionnez un changement dans `routes/`) :
la configuration est copiée et la gateway la charge.

Dans cet ordre : sans la pile, le serveur n'a pas de dossier `config/`, et la copie s'arrête avec
un message qui le dit.

### 7. Rendre la validation obligatoire

*Settings → Branches → Add rule* sur `main` : exigez une pull request et le contrôle
**validate / Valider la configuration** (il apparaît dans la liste après une première exécution
de `validate.yml`). Sans cela, rien n'empêche de fusionner une configuration invalide (elle ne
serait pas déployée, mais `main` serait bloquée).

## Au quotidien

**Ajouter ou modifier une route** : une branche, le fichier `routes/…/ma-route.json`, une pull
request. La validation répond en une minute ; à la fusion, la route est en ligne quelques secondes
plus tard. Le détail, avec un exemple complet, est dans le
[guide « Ajouter une route »](https://github.com/WokiOz/APIGATEWAY_App/blob/main/docs/ajouter-une-route.md).

**Une route qui exige un nouveau secret** : créez d'abord le secret `APIGW_SECRET_<NOM>`, lancez
**Déployer la pile** (le conteneur n'est pas redémarré : la gateway relit ses secrets à chaque
appel), puis fusionnez la route. Dans l'autre ordre, le contrôle de santé échoue (`degraded` :
le secret manque) jusqu'à ce que le secret arrive.

**Changer la valeur d'un secret** : mettez à jour le secret GitHub, lancez **Déployer la pile**.
La nouvelle valeur sert dès l'appel suivant.

**Retirer une route ou un consommateur** : supprimez son fichier. Il disparaît du serveur à la
fusion ; retirer un consommateur retire son accès.

**Revenir en arrière** : `git revert` de la fusion, puis la même pull request.

**Changer de version de la gateway** : modifiez `APIGW_GATEWAY_REF` (un tag), lancez
**Déployer la pile**.

## Ce qui protège le serveur

| Garde-fou | Effet |
|---|---|
| Validation par la gateway | Un fichier invalide, une référence manquante ou une route en double bloque le déploiement. |
| `main` seulement | Les deux workflows de déploiement refusent de s'exécuter sur une autre branche, même lancés à la main. |
| Un déploiement à la fois | La configuration et la pile partagent un même créneau : rien ne se chevauche, rien n'est annulé en cours de route. |
| Serveur reconnu | La connexion SSH exige l'empreinte de `APIGW_DEPLOY_KNOWN_HOSTS` : jamais d'acceptation automatique. |
| Copie atomique | Les fichiers sont mis en place tous ensemble à la fin du transfert, après comparaison de leur contenu : la gateway ne lit jamais une configuration à moitié envoyée. |
| Suppressions plafonnées | Plus de 20 fichiers à supprimer arrête la copie **avant** tout envoi (mauvaise branche, dépôt tronqué). Voulu ? Lancez **Déployer la configuration** à la main avec `max_delete`. |
| Pas de dépôt vide | Sans aucune route, la copie est refusée : elle viderait la configuration du serveur. |
| Pas de lien symbolique | Un lien serait ignoré en silence (« validé mais pas déployé ») : il est refusé. |
| Serveur préparé | Si `config/` n'existe pas sur le serveur, la copie s'arrête au lieu de le créer. |
| Droits imposés | Dossiers `755`, fichiers `644`, quel que soit l'`umask` du serveur : l'utilisateur du conteneur doit pouvoir lire. |
| Contrôle de santé | Le workflow échoue si `/health` n'est pas « ok » : un secret manque, un fichier est refusé… |
| Secrets en fichiers | Jamais dans une variable, une ligne de commande ou un journal. Seuls les **noms** s'affichent. |

Même une configuration refusée par la gateway (fichier invalide malgré la validation) n'arrête
pas le service : les autres routes ne sont pas touchées, et la dernière version valide du fichier
reste servie.

## Lancer à la main

Depuis votre poste, avec la clé de déploiement (`RSYNC_RSH` dit à `rsync` et au contrôle de santé
quelle commande `ssh` utiliser) :

```bash
export RSYNC_RSH="ssh -i $HOME/.ssh/apigw_deploy"
deploy/sync-config.sh --dry-run deploy@gateway.example.com:/srv/apigw/config   # ce qui changerait
deploy/sync-config.sh deploy@gateway.example.com:/srv/apigw/config             # copier
deploy/check-health.sh deploy@gateway.example.com 18007                        # /health est « ok » ?
```

La validation seule, sans serveur, depuis un clone de la gateway :

```bash
pip install /chemin/vers/APIGATEWAY_App
python -m apigw check .
```

La pile, avec Ansible (les mêmes variables que le workflow, un dossier de secrets avec un fichier
par secret) :

```bash
export DEPLOY_HOST=gateway.example.com DEPLOY_USER=deploy
export DEPLOY_SSH_KEY_FILE="$HOME/.ssh/apigw_deploy" DEPLOY_KNOWN_HOSTS_FILE="$HOME/.ssh/known_hosts"
ansible-playbook -i deploy/inventory.yml -e @deploy/vars.yml \
  -e apigw_secrets_src=/chemin/vers/secrets \
  /chemin/vers/APIGATEWAY_App/deployment/ansible/deploy.yml
```

Ajoutez `--check --diff` pour un essai à blanc.

## Dépôts privés

- **Dépôt de la gateway privé** : dans ce dépôt de la gateway, *Settings → Actions → General →
  Access* doit autoriser les dépôts de votre compte ou organisation à utiliser ses workflows.
  Le secret `APIGW_GATEWAY_TOKEN` (jeton à lecture seule du contenu de ce dépôt) permet de
  télécharger son code.
- **Image privée** (ghcr.io) : renseignez `apigw_registry_user` dans `deploy/vars.yml` et le
  secret `APIGW_REGISTRY_PASSWORD` (jeton classique avec le droit `read:packages`). Plus simple :
  rendez le paquet public (*Package settings → Change visibility*) : l'image ne contient ni
  configuration ni secret.

## Figer les versions

Sur `main`, la gateway suit la dernière version : pratique pour essayer, imprévisible en
production. Pour figer :

1. donnez un tag à la gateway (`v1.0.0`) ;
2. remplacez `@main` par ce tag dans `validate.yml` et `deploy-config.yml` ;
3. donnez ce même tag à la variable `APIGW_GATEWAY_REF` ;
4. lancez **Déployer la pile**.

La validation et le serveur utilisent alors exactement le même code. Une mise à jour est un
changement de tag, relu comme une pull request.

## Protéger le déploiement

Pour qu'un humain approuve chaque déploiement, créez l'environnement `production`
(*Settings → Environments*, avec des relecteurs obligatoires), et décommentez la ligne
`# environment: production` des jobs `deploy` de `deploy-config.yml` et `deploy-stack.yml`.
Vous pouvez alors y déplacer `APIGW_DEPLOY_SSH_KEY` et les secrets `APIGW_SECRET_<NOM>`. Les
variables et le secret lus par la validation (`APIGW_GATEWAY_REF`, `APIGW_ALLOW_PYTHON_TRANSFORM`,
`APIGW_GATEWAY_TOKEN`) restent au niveau du dépôt : le job de validation n'a pas d'environnement.

## Dépannage

| Message | Cause et remède |
|---|---|
| `variable APIGW_DEPLOY_HOST manquante` (ou `…_USER`, `…_KNOWN_HOSTS`, secret `…_SSH_KEY`) | La variable ou le secret n'existe pas, ou se trouve dans un environnement que le job n'utilise pas. |
| `la clé privée … est illisible ou protégée par une phrase secrète` | Collez la clé entière (de `-----BEGIN` à `-----END`), créée sans phrase secrète (`-N ""`). |
| `Host key verification failed` | `APIGW_DEPLOY_KNOWN_HOSTS` ne correspond pas au serveur : il a été réinstallé, ou le port n'est pas dans la ligne (étape 4). |
| `Permission denied (publickey)` | La clé publique n'est pas dans `~/.ssh/authorized_keys` de l'utilisateur de déploiement. |
| `aucune route (routes/**/*.json) dans ce dépôt` | Le dépôt n'a pas de route : mauvaise branche ou dossier mal copié. |
| `N fichier(s) à supprimer sur le serveur, plus que le maximum` | Voulu : relancez **Déployer la configuration** avec `max_delete`. Sinon, vérifiez la branche. |
| `liens symboliques refusés` | Remplacez-les par des fichiers. |
| `le dossier config/ n'existe pas sur le serveur` | Lancez d'abord **Déployer la pile**. |
| `rsync: command not found` | Installez `rsync` sur le serveur. |
| `La gateway n'est pas « ok »` | Le détail est dans le message : `routes.degraded` et `clients.degraded` = un secret manque ou une clé est inutilisable ; `…errors` = un fichier est refusé. Les logs du conteneur disent lequel. |
| `la gateway ne répond pas sur 127.0.0.1:18007` | Le conteneur est arrêté, ou le port n'est pas celui de `APIGW_PORT`. |
| `sudo: a password is required` | L'utilisateur de déploiement doit avoir `sudo` sans mot de passe (étape 2). |
| `Noms refusés : …` (Ansible) | Un secret `APIGW_SECRET_<NOM>` a un nom que la gateway ne lirait pas (lettres, chiffres et `_` seulement, 64 caractères au plus) ou une valeur vide. |

## Limites

- Un secret supprimé de GitHub **reste sur le serveur** : retirez son fichier à la main
  (`sudo rm /srv/apigw/secrets/NOM`).
- Les noms de secrets sont en majuscules, et ne commencent pas par `GITHUB_` (interdit par GitHub).
- Le serveur se désigne par un nom ou une adresse IPv4 : pas d'adresse IPv6.
- Podman n'est géré qu'en root (`apigw_engine: podman`, voir `deploy/vars.yml`).
- La pile (conteneur, `.env`, secrets) ne se met à jour que par **Déployer la pile** : un
  changement de `deploy/vars.yml` n'a d'effet qu'à ce moment.
- La gateway écoute en HTTP : placez un reverse proxy HTTPS devant elle dès qu'elle n'est plus sur
  un réseau de confiance ([page sécurité](https://github.com/WokiOz/APIGATEWAY_App/blob/main/docs/securite.md)).

## Aller plus loin

- [Ajouter une route, de la pull request à la production](https://github.com/WokiOz/APIGATEWAY_App/blob/main/docs/ajouter-une-route.md)
- [Fournisseurs d'authentification : GitHub, Aria, Rundeck…](https://github.com/WokiOz/APIGATEWAY_App/blob/main/docs/fournisseurs-auth.md)
- [Fichiers déposés](https://github.com/WokiOz/APIGATEWAY_App/blob/main/docs/fichiers-deposes.md)
- [Sécurité](https://github.com/WokiOz/APIGATEWAY_App/blob/main/docs/securite.md)
- [Déploiement : Ansible et conteneur](https://github.com/WokiOz/APIGATEWAY_App/blob/main/docs/deploiement.md)
