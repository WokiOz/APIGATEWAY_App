# Déploiement : Ansible et dépôt de configuration

Ce dossier contient tout ce qu'il faut pour installer la gateway sur un serveur et pour
déployer sa configuration sans redémarrage.

```
deployment/
├── ansible/                     le playbook et son rôle : prépare le serveur et démarre la pile
│   ├── deploy.yml
│   ├── inventory.example.yml    à copier : le serveur
│   ├── vars.example.yml         à copier : les réglages
│   └── roles/apigw/             defaults/, tasks/, templates/env.j2
└── routes-repo/                 le modèle du dépôt de configuration (routes, auth, clients)
    ├── README.md                son mode d'emploi, à lire en premier
    ├── .github/workflows/       validation, copie de la configuration, déploiement de la pile
    └── deploy/                  les scripts et réglages que ces workflows appellent
```

Le tour d'horizon (qui déploie quoi, quand) est dans [docs/deploiement.md](../docs/deploiement.md).
Si vous voulez l'automatisation complète, **suivez le
[README du dépôt de routes](routes-repo/README.md)** : il lance ce playbook pour vous. Ce
fichier-ci décrit le playbook lui-même, pour le lancer à la main ou l'intégrer à votre outillage.

## Lancer le playbook

Sur la machine qui lance Ansible : Python 3.12 ou plus et `ansible-core` (2.22 est celui de la CI :
`pip install "ansible-core>=2.22,<2.23"`). Aucune collection n'est nécessaire.

Sur le serveur : Python 3, Docker avec le plugin `docker compose` (ou Podman et `podman-compose`),
un accès SSH, et `sudo` sans mot de passe pour cet utilisateur (ou la connexion directe en root,
avec `apigw_become: false`).

```bash
cp deployment/ansible/inventory.example.yml inventory.yml     # le serveur et l'utilisateur SSH
cp deployment/ansible/vars.example.yml vars.yml               # les réglages
mkdir -m 700 secrets                                          # un fichier par secret
printf '%s' "$GITHUB_TOKEN" > secrets/GITHUB_TOKEN

ansible-playbook -i inventory.yml -e @vars.yml -e apigw_secrets_src="$PWD/secrets" \
  deployment/ansible/deploy.yml
```

Avec `--check --diff` le playbook montre ce qui changerait, sans rien modifier ni toucher au
conteneur (les valeurs des secrets ne s'affichent pas, même là). L'application répond ensuite sur
le port 18007 (`apigw_port`).

Ne mettez jamais ce dossier dans Git. Le workflow « Déployer la pile » du dépôt de routes le fabrique
à partir des secrets GitHub, puis l'efface.

## Ce que fait le rôle

1. Vérifie les réglages (moteur, dossier, port, noms de secrets) **avant** de toucher au serveur.
2. Crée les dossiers : `config/` (au nom de l'utilisateur de déploiement, qui y dépose les routes),
   `certs/`, `files/` et `secrets/` (`0500`, au nom de l'utilisateur du conteneur, 10001).
3. Copie `docker-compose.yml`, écrit `.env` (réglages sans secret : port, niveau de logs, version
   de l'image…) et copie les certificats d'entreprise.
4. Dépose les secrets : un fichier par fichier de `apigw_secrets_src`, copié **tel quel**, en `0400`.
5. Se connecte au registre d'images si `apigw_registry_user` est défini.
6. Télécharge l'image, lance `up -d`, puis attend que `/health` réponde et, par défaut, qu'il dise « ok ».

Il est **idempotent** : relancé sans changement, il ne modifie rien et ne redémarre rien. Un secret
modifié remplace seulement son fichier (la gateway le relit à chaque appel). Une nouvelle image, un
compose ou un `.env` modifiés recréent le conteneur.

## Les secrets sont des fichiers

`apigw_secrets_src` désigne un dossier de la machine qui lance Ansible : le **nom** de chaque fichier
est le nom du secret (`${secret:NOM}` dans une route), son **contenu** la valeur, octet pour octet.
Les noms sont des lettres, chiffres et `_` (64 caractères au plus) ; un fichier vide, un
sous-dossier ou un lien symbolique est refusé, **avec son nom seulement dans le message**.

Pourquoi pas des variables Ansible ? Une variable subit ce qu'un fichier ne subit pas : Ansible
interprète `{{ … }}` dans une valeur, convertit `true` ou `null` en autre chose, enlève les espaces de
fin, et cite des morceaux du fichier de variables dans ses messages d'erreur. Un secret qui contient
l'un de ces cas serait déformé ou affiché. Un fichier copié par `copy` ne passe par rien de tout
cela. Le mot de passe du registre suit la même règle (`apigw_registry_password_file`).

## Les variables du rôle

À donner dans `vars.yml` (ou `-e`). Toutes ont une valeur par défaut, dans
`roles/apigw/defaults/main.yml`.

| Variable | Défaut | Rôle |
|---|---|---|
| `apigw_dir` | `/srv/apigw` | Dossier d'installation (chemin absolu, sans espace). |
| `apigw_port` | `18007` | Port de la gateway, dans le conteneur et sur l'hôte. |
| `apigw_engine` | `docker` | `docker` (`docker compose`) ou `podman` (`podman-compose`, en root). |
| `apigw_image_tag` | `latest` | Version de l'image : `main`, `1.2.3`… Figez-la en production. |
| `apigw_log_level` | `INFO` | `LOG_LEVEL`. |
| `apigw_allow_python_transform` | `false` | `ALLOW_PYTHON_TRANSFORM` : même valeur que la validation de la configuration. |
| `apigw_selinux` | `false` | `true` : options de montage `z` (SELinux actif). |
| `apigw_env` | `{}` | Autres réglages de `.env.example`, `NOM: valeur` (MAJUSCULES, jamais de secret). |
| `apigw_owner` | `ansible_user` | Propriétaire de `config/`, du compose et de `.env`. |
| `apigw_uid`, `apigw_gid` | `10001` | L'utilisateur du conteneur : il lit `secrets/`. À ne changer que si l'image est reconstruite autrement. |
| `apigw_files_owner` | `apigw_owner` | Propriétaire de `files/`. |
| `apigw_files_group` | vide | Groupe de `files/` (ex. `rundeck`). |
| `apigw_files_mode` | `0755` | Droits de `files/` (ex. `2775` : le groupe écrit). |
| `apigw_certs_src` | vide | Dossier local de certificats (`*.crt`, `*.pem`, `*.cer`) à copier dans `certs/`. |
| `apigw_compose_src` | le compose de ce dépôt | Fichier copié en `docker-compose.yml` : changez-le pour une copie modifiée. |
| `apigw_secrets_src` | vide | Dossier local des secrets, un fichier chacun. |
| `apigw_registry` | `ghcr.io` | Registre d'images. |
| `apigw_registry_user` | vide | Compte du registre : vide pour une image publique (pas de connexion). |
| `apigw_registry_password_file` | vide | Fichier local qui contient le jeton du registre (droit `read:packages` pour ghcr.io). |
| `apigw_pull` | `true` | Télécharger l'image avant de démarrer. |
| `apigw_require_healthy` | `true` | Échouer si `/health` répond autre chose que « ok » (par exemple un secret manquant). |
| `apigw_health_retries`, `apigw_health_delay` | `30`, `2` | Attente de la gateway : tentatives, secondes entre deux. |
| `apigw_become` | `true` | `false` pour une connexion directe en root. Réglage du playbook (`deploy.yml`). |

## Cas particuliers

- **Podman** : `apigw_engine: podman`, en root. Podman sans privilèges n'est pas automatisé : déposez les
  secrets à la main (`podman unshare chown 10001:10001 secrets/*`).
- **SELinux** : `apigw_selinux: true` ajoute `APIGW_MOUNT_OPTS=,z` au `.env`. Sans lui, le conteneur
  ne lit pas les dossiers montés.
- **Image privée** (ghcr.io) : `apigw_registry_user` et un fichier qui contient le jeton. Le jeton est
  utilisé par `docker login --password-stdin` et jamais affiché ; `docker login` en garde une copie
  (encodée) dans `~/.docker/config.json` de root, sur le serveur : un paquet public évite ce stockage.
- **Port publié** : le compose publie le port sur toutes les interfaces. Avec un reverse proxy sur le
  même serveur, copiez le compose, remplacez la ligne `ports` par `"127.0.0.1:${PORT:-18007}:${PORT:-18007}"`
  et pointez `apigw_compose_src` dessus.
- **Fichiers déposés** : `apigw_files_group` et `apigw_files_mode` disent qui peut y écrire
  ([guide](../docs/fichiers-deposes.md)).

## Limites

- Un secret retiré de `apigw_secrets_src` **reste sur le serveur** : le rôle dépose et remplace, il
  n'efface pas. Supprimez le fichier à la main.
- Le rôle ne gère pas le contenu de `config/` (c'est le rôle du dépôt de configuration) ni celui de
  `files/` (les producteurs).
- Un changement de `.env` ou du compose recrée le conteneur : prévoyez une brève interruption (un
  changement de configuration, lui, n'en provoque aucune).
- Il n'installe ni Docker, ni Podman, ni le reverse proxy : ils font partie du serveur.
