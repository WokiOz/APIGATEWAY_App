# Déployer la gateway

La gateway tourne dans un conteneur, sur le **port 18007**, à partir d'un `docker-compose.yml`
qui fonctionne avec `docker compose` comme avec `podman-compose`. Deux dépôts, deux rythmes :

```
 dépôt de la gateway (le code)                   dépôt de configuration (routes, auth, clients)
        │ tests, lint, image                                │ pull request → validation
        ▼                                                   ▼ fusion dans main
 ghcr.io/wokioz/apigateway_app:<tag>             GitHub Actions ── rsync ─▶ /srv/apigw/config
        │                                                   │             (rechargé à chaud)
        │ docker compose pull / up -d                       └── Ansible ─▶ /srv/apigw/{docker-compose.yml, .env, secrets}
        ▼
 /srv/apigw  ──▶  conteneur apigw  ──▶  http://serveur:18007
```

- **Le code** change rarement et se déploie en changeant de version d'image : un redémarrage.
- **La configuration** change tous les jours, par pull request, et se déploie **sans redémarrage**.
- **Les secrets** ne sont dans aucun des deux dépôts : ce sont des secrets GitHub, écrits en
  fichiers sur le serveur.

Trois façons de l'installer, de la plus simple à la plus complète :

| Façon | Pour | Voir |
|---|---|---|
| Sans conteneur | développer, écrire des routes, lancer `pytest` | [README](../README.md#démarrage-rapide) |
| `docker compose up -d` à la main | un essai, un serveur de test | ci-dessous |
| Ansible + GitHub Actions | un serveur de production : tout est automatique | [README du dépôt de routes](../deployment/routes-repo/README.md) |

## Ce qu'il y a sur le serveur

```
/srv/apigw/
├── docker-compose.yml    copié du dépôt de la gateway
├── .env                  réglages sans secret (port, niveau de logs, version de l'image…)
├── config/               routes/ auth/ clients/ schemas/ : le dépôt de configuration
├── secrets/              un fichier par secret : GITHUB_TOKEN, ADMIN_KEY, CLIENT_RUNDECK_KEY…
├── certs/                autorités de certification d'entreprise (facultatif)
└── files/                fichiers JSON déposés par les producteurs (facultatif)
```

Et un volume Docker nommé, `cache` : le cache disque des réponses, **le seul endroit où le
conteneur écrit**. Il se jette sans dommage.

| Dossier | Propriétaire | Droits | Monté dans le conteneur |
|---|---|---|---|
| `config/` | l'utilisateur de déploiement (rsync) | dossiers `755`, fichiers `644` | `/code/config`, lecture seule |
| `secrets/` | `10001` (l'utilisateur du conteneur) | dossier `500`, fichiers `400` | `/code/secrets`, lecture seule |
| `files/` | les producteurs (groupe au choix) | dossiers `755`, fichiers `644` | `/code/files`, lecture seule |
| `certs/` | l'utilisateur de déploiement | `644` | `/code/certs`, lecture seule |

## À la main

Sur le serveur, avec Docker (le plugin `docker compose`) ou Podman (`podman-compose`) :

```bash
sudo mkdir -p /srv/apigw/{config,secrets,certs,files} && cd /srv/apigw
# docker-compose.yml : celui du dépôt de la gateway
# config/            : routes/ auth/ clients/ schemas/ (le dépôt de configuration)
printf '%s' "$GITHUB_TOKEN" | sudo tee secrets/GITHUB_TOKEN >/dev/null
openssl rand -hex 32 | sudo tee secrets/ADMIN_KEY >/dev/null
sudo chmod 400 secrets/*                    # d'abord les fichiers : ensuite, seul 10001 lit le dossier
sudo chown -R 10001:10001 secrets && sudo chmod 500 secrets
docker compose up -d
curl http://127.0.0.1:18007/health
```

Un fichier `.env` à côté du compose règle le reste (le modèle est `.env.example`) :
`PORT`, `LOG_LEVEL`, `APIGW_IMAGE_TAG` (`latest`, `main` ou une version comme `1.2.3`)… La liste
complète des variables est dans le [README](../README.md#variables-denvironnement).

- **Mettre à jour la gateway** : `docker compose pull && docker compose up -d`. Pour une version
  précise, `APIGW_IMAGE_TAG=1.2.3` dans `.env` : revenir en arrière, c'est remettre l'ancienne.
- **Mettre à jour la configuration** : écrire dans `config/` (de préférence avec
  `rsync --delay-updates`, qui met tous les fichiers en place d'un coup). La gateway recharge toute
  seule. Ne remplacez pas le dossier `config/` lui-même : un dossier remplacé n'est plus surveillé.
- **Changer un secret** : réécrire son fichier. Il est relu à chaque appel : pas de redémarrage.
- **Construire l'image depuis les sources** : `docker compose up -d --build`.

## Automatisé : Ansible et GitHub Actions

Le dossier `deployment/` de ce dépôt contient :

- `deployment/ansible/` : le **playbook** qui prépare le serveur (dossiers, droits, `docker-compose.yml`,
  `.env`, secrets), télécharge l'image, démarre la pile et attend que `/health` réponde. Il se
  relance sans risque : s'il n'y a rien à changer, rien n'est redémarré.
- `deployment/routes-repo/` : le **modèle de dépôt de configuration** : les workflows GitHub
  (validation sur chaque pull request, copie de la configuration à chaque fusion, déploiement de la
  pile à la demande), les scripts qu'ils appellent et un README prêt à l'emploi.
- `.github/workflows/validate-config.yml` : le workflow **réutilisable** qui valide une configuration avec
  la gateway elle-même (`python -m apigw check`), appelé par le dépôt de configuration.

Le [README du dépôt de routes](../deployment/routes-repo/README.md) est le mode d'emploi : variables et
secrets à créer, clé SSH, premier déploiement. Le [README de `deployment/`](../deployment/README.md)
décrit le playbook et ses variables pour qui préfère le lancer à la main.

### Ce qui se passe, et quand

| Événement | Workflow | Effet sur le serveur |
|---|---|---|
| Pull request | Valider la configuration | aucun |
| Fusion dans `main` (routes, auth, clients, schémas) | Déployer la configuration | copie dans `config/`, rechargement à chaud, **pas de redémarrage** |
| À la demande | Déployer la pile | dossiers, compose, `.env`, secrets, image ; le conteneur redémarre **seulement** si l'image, le compose ou le `.env` changent |
| Un secret change | Déployer la pile | le fichier est remplacé ; **pas de redémarrage** |
| Nouvelle version de la gateway | Déployer la pile (avec `APIGW_GATEWAY_REF`) | nouvelle image, redémarrage |

## Versions de l'image

La CI de ce dépôt publie sur `ghcr.io/wokioz/apigateway_app` à chaque push sur `main` et à chaque tag
`v*` (jamais depuis une pull request, qui construit et teste l'image sans la publier) :

| Tag de l'image | Contenu |
|---|---|
| `main` et `latest` | le dernier push sur `main` : la version en cours de développement |
| `1.2.3` | le tag Git `v1.2.3` |

`latest` n'est donc **pas** « la dernière version publiée » mais la tête de `main`. En production,
**figez une version** (`1.2.3`) : un déploiement est alors un changement de version relu, et un retour
en arrière est un retour au tag précédent.

## Surveiller

- **`GET /health`** (public, des compteurs seulement) : `ok`, `degraded` (un secret manque, un fichier ou
  la clé d'un consommateur est refusé) ou `error` (503 : `config/routes/` introuvable). C'est ce que le
  déploiement attend, et ce qu'il faut surveiller.
- **L'état du conteneur** : `docker compose ps` indique `healthy` (la sonde du conteneur appelle `/health`).
- **Les logs** : `docker compose logs -f apigw`, une ligne JSON par requête (voir le
  [README](../README.md#logs)). Confiez-les à un collecteur. Le pilote de logs par défaut de Docker
  ne les fait pas tourner : réglez `max-size` et `max-file` (ou le pilote `local`) dans
  `/etc/docker/daemon.json`, sinon le disque finit par se remplir.
- **La page d'administration** `/_admin/routes` (clé d'administration) : ce qui est chargé, ce qui
  est refusé et pourquoi, l'état des secrets et des fournisseurs.

## Podman et SELinux

- `apigw_engine: podman` (Ansible) ou `podman-compose up -d` (à la main) : même compose, même
  commandes. Ansible pilote Podman **en root** ; en rootless, déposez les secrets avec
  `podman unshare chown 10001:10001 secrets/*`.
- Sur un serveur où SELinux est actif (RHEL, Fedora…), les dossiers montés doivent porter l'option
  `z` : `APIGW_MOUNT_OPTS=,z` dans `.env` (`apigw_selinux: true` avec Ansible). Sans cela, le conteneur
  ne lit ni `config/` ni `secrets/`.

## Dépannage

| Constat | Cause probable |
|---|---|
| `docker compose ps` : `unhealthy`, ou `/health` : 503 | `config/routes/` manque ou n'est pas un dossier : le montage de `config/` est faux. |
| `/health` : `degraded` | Lisez les compteurs : `routes.degraded` (un secret manque), `clients.degraded` (clé introuvable ou inutilisable), `…errors` (un fichier de configuration est refusé : les logs disent lequel). |
| Les routes qui ont un secret répondent `500 misconfigured` | Les secrets sont illisibles ou absents : `ls -ln secrets/` doit montrer le propriétaire `10001` et `0400`. Avec SELinux, voir `APIGW_MOUNT_OPTS`. |
| 401 partout, `/_admin` compris | Aucune clé fournie (en-tête `X-API-Key`, et `X-Admin-Key` pour l'administration), ou les clés sont illisibles : `/health` indique alors `clients.degraded`. |
| Une route modifiée n'est pas prise en compte | Le dossier `config/` a été remplacé plutôt que modifié ; ou un montage réseau sans événements (`WATCH_POLLING=true`). `RELOAD_INTERVAL_S` (60 s) le rattrape de toute façon. |
| Le port 18007 est déjà pris | Changez `PORT` dans `.env` (il vaut dans le conteneur **et** sur l'hôte). |

## Sauvegardes

Presque rien n'est à sauvegarder : la configuration est dans Git, les secrets dans GitHub (ou
votre coffre), le cache se jette, `.env` et le compose se régénèrent. Restent les **fichiers déposés**
(`files/`) si leurs producteurs ne savent pas les reproduire.
