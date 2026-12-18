# Sécurité

La gateway est un point d'entrée unique devant des API qui détiennent des données et des
droits. Elle tient **les identifiants de l'amont** (jetons, mots de passe) pour que ses
consommateurs n'en aient jamais : la protéger, c'est protéger ces identifiants. Cette page dit
ce qu'elle garantit, ce qu'elle ne garantit pas, et ce qui reste à faire autour d'elle.

## Principes

- **Fermée par défaut** : une route sans `"public": true` exige une clé d'API. Un chemin inconnu
  répond 401 comme une route protégée : impossible de deviner les routes.
- **Aucun secret dans le dépôt, les logs, les réponses ni les pages d'administration** : les
  fichiers de configuration ne contiennent que des références `${secret:NOM}` ; une valeur en
  clair les fait refuser.
- **Le moins de privilèges** : un consommateur = une clé = une liste de chemins ; un conteneur
  sans privilèges ; un fournisseur d'authentification aux droits minimaux.
- **Un seul chemin pour tout** : la même liste blanche d'en-têtes, le même masque de logs et le même
  contrôle d'accès pour une API amont, un résultat en cache ou un fichier déposé.

| Réglage | Valeur par défaut, sûre | Pour l'assouplir |
|---|---|---|
| Accès à une route | clé `X-API-Key` exigée | `"public": true` dans la route |
| Chemin inconnu | 401 | |
| Administration (`/_admin`) | fermée tant que le secret `ADMIN_KEY` n'existe pas | créer ce secret |
| Paramètres et en-têtes du client | aucun ne passe à l'amont | `forward_query`, `forward_headers` |
| Certificats de l'amont | vérifiés | `"verify_ssl": false` (avertissement dans les logs) |
| `transform_python` | refusé | `ALLOW_PYTHON_TRANSFORM=true` |
| Fichiers déposés | seuls ceux qu'une route désigne, en lecture seule | |
| Conteneur | utilisateur 10001, système de fichiers en lecture seule, aucune capacité Linux, `no-new-privileges` | |

## Qui peut quoi

| Rôle | Peut | Ne peut pas |
|---|---|---|
| **Consommateur** (Rundeck, un job, un portail) | appeler les chemins de sa liste `routes` avec sa clé | lire la configuration, les secrets, l'administration ; appeler un autre chemin (403) |
| **Administrateur** (`ADMIN_KEY`) | lire l'état de la gateway, purger le cache | appeler une route ; modifier la configuration |
| **Auteur d'une route** (pull request) | décider ce que la gateway expose et vers quel hôte elle appelle | rien, une fois la relecture faite : **c'est la frontière de confiance** |
| **Producteur de fichiers** | écrire dans `files/` | |
| **Déploiement** (GitHub Actions) | écrire `config/` et `secrets/`, piloter le conteneur | |
| **Opérateur du serveur** (root) | tout | |

Un consommateur autorisé sur une route voit **tout ce que le jeton de la gateway voit** à cet endroit :
la gateway lui prête les droits de son fournisseur, par construction. Donnez donc aux fournisseurs
des jetons à droits minimaux, et aux consommateurs les chemins les plus étroits possible.

## Les clés

- **Une clé par consommateur**, dans l'en-tête `X-API-Key` (jamais dans l'adresse, où elle finirait
  dans les journaux des proxys). Une clé fait 16 à 256 caractères imprimables : `openssl rand -hex 32`
  en donne 64, soit 256 bits, qu'aucun essai ne devine.
- **Comparaison en temps constant** : la clé présentée est réduite à une empreinte SHA-256, comparée à
  celle de chaque consommateur sans s'arrêter au premier qui correspond. Le temps de réponse ne
  trahit ni la clé, ni sa longueur, ni le consommateur.
- **Le même 401** pour une clé absente, inconnue ou périmée, sur une route protégée comme sur un
  chemin qui n'existe pas. La cause exacte (`denied` : `missing_key`, `invalid_key`,
  `route_not_allowed`) n'est que dans les logs.
- **Jamais retransmise** : `Authorization`, `X-API-Key`, `X-Admin-Key`, `Cookie` et
  `Proxy-Authorization` du client ne partent jamais vers l'amont, quoi que dise une route.
- **Administration séparée** : `/_admin` a sa propre clé (`ADMIN_KEY`), qui n'ouvre aucune route ; une clé
  de consommateur n'ouvre pas l'administration ; un consommateur ne peut pas avoir la clé
  d'administration. Sans `ADMIN_KEY`, tout `/_admin` répond 401 pour tout le monde.
- **Rotation à chaud** : la clé est relue à chaque appel ; changer le secret change la clé à
  l'instant (l'ancienne répond 401).

## Les secrets

- Une route ne porte que `${secret:NOM}`. La valeur est lue **au moment de l'appel**, dans le fichier
  `secrets/NOM` du serveur (ou la variable `APIGW_SECRET_NOM`).
- Sur le serveur, `secrets/` est un dossier `0500` et ses fichiers `0400`, au nom de l'utilisateur du
  conteneur (10001) : ni les autres comptes du serveur, ni le groupe n'y lisent. Montés en lecture
  seule dans le conteneur.
- Dans le dépôt de configuration, les valeurs sont des **secrets GitHub** (`APIGW_SECRET_<NOM>`) ; le
  déploiement les écrit en fichiers, jamais en variables ni en arguments de commande, et n'affiche
  que leurs noms.
- **Masque** : toute valeur lue est remplacée par `***` dans tous les logs, exceptions et mode debug
  compris, et dans les pages d'administration. Le masque connaît les valeurs que la gateway a lues ;
  une donnée sensible que l'amont renvoie sans que la gateway l'ait jamais lue n'est pas masquée
  par ce mécanisme (c'est pourquoi les logs de requêtes ne contiennent jamais de corps).
- **Au chargement**, un en-tête `Authorization`, `X-API-Key`, `Cookie`, un paramètre d'URL `api_key` ou
  `token`, un champ de corps `password` ou `secret` écrit en clair fait refuser le fichier. C'est un
  filet : la relecture reste nécessaire.

## Python dans les routes : `transform_python`

Désactivé par défaut. Quand il est activé, le code est restreint à une liste blanche (ni `import`, ni
`open`, ni nom contenant `__`) et s'exécute dans un processus séparé, sans variable d'environnement
(donc sans secret), avec des limites de mémoire, de temps, de sortie, sans écriture de fichier ni
nouveau processus. **Ce n'est pas une frontière de sécurité contre un auteur de route malveillant** :
c'est une protection contre l'erreur et la curiosité, en plus de la relecture de la pull request. Ne
l'activez que si tous ceux qui écrivent des routes sont de confiance, et préférez `transform` (JMESPath),
qui ne sait rien faire de dangereux. La variable est une seule valeur pour la validation et le
serveur (`APIGW_ALLOW_PYTHON_TRANSFORM` dans le dépôt de configuration).

## Les logs

- Une ligne JSON par événement, avec un `request_id` que le client reçoit aussi dans ses erreurs.
- **Jamais** : la query string, les corps, les en-têtes, les valeurs de secrets, les jetons, le contenu
  d'un fichier déposé (une erreur de schéma dit où et quelle règle, jamais quelle valeur).
- **Oui** : le chemin appelé, le consommateur (son nom), le motif d'un refus, la route, les durées.
  Un chemin peut contenir des valeurs que le client a choisies (`/github/orgs/acme/…`).
- Le mode `"debug": true` d'une route écrit l'appel amont (masqué par le nom des champs et par la
  valeur des secrets connus) et, si l'amont répond en erreur, le début de sa réponse : à réserver à un
  essai, jamais à laisser en production.
- Les logs arrivent sur la sortie standard : confiez-les à un collecteur, avec les droits qu'il faut
  (ils nomment les consommateurs et les routes).

## Le conteneur et le serveur

Le `docker-compose.yml` fourni : utilisateur `10001` sans shell, système de fichiers en lecture
seule (seuls `/tmp` et le volume du cache sont inscriptibles), toutes les capacités Linux retirées,
`no-new-privileges`, `config/`, `secrets/`, `certs/` et `files/` montés en lecture seule, aucun socket
Docker, aucun mode privilégié.

À faire autour :

- **Un reverse proxy HTTPS devant la gateway.** Elle parle HTTP : les clés circulent dans les en-têtes,
  en clair sans TLS. Le proxy termine le TLS, plafonne le débit et la taille des corps. Exemple nginx,
  vérifié avec `nginx -t` et essayé devant la gateway :

  ```nginx
  # Limite le débit par adresse : freine un abus, ou la recherche d'une clé à force d'essais.
  limit_req_zone $binary_remote_addr zone=gateway:10m rate=20r/s;

  server {
      listen 443 ssl;
      server_name gateway.example.com;

      ssl_certificate     /etc/ssl/certs/gateway.example.com.crt;
      ssl_certificate_key /etc/ssl/private/gateway.example.com.key;

      client_max_body_size 5m;     # comme MAX_BODY_MB
      proxy_read_timeout 130s;     # plus long que le plus long appel amont (timeout, pagination)

      location / {
          limit_req zone=gateway burst=40 nodelay;
          proxy_pass http://127.0.0.1:18007;
          proxy_set_header Host $host;
      }
  }
  ```

- **Ne publiez pas le port 18007 au-delà du proxy.** Le compose le publie sur toutes les interfaces :
  avec un proxy sur le même serveur, remplacez sa ligne `ports` par `"127.0.0.1:${PORT:-18007}:${PORT:-18007}"`
  dans votre copie du compose (`apigw_compose_src` pour Ansible), ou fermez le port au pare-feu.
- **`FILES_DIR` n'est inscriptible que par des producteurs de confiance** : ils décident de ce que la gateway lit.
- **Des certificats d'entreprise** pour l'amont : déposez la CA (`.crt`, `.pem`, `.cer`) dans `certs/`
  plutôt que de passer à `"verify_ssl": false`.

## Ce que la gateway ne fait pas

À savoir, et à compenser ailleurs :

- **Pas de limitation de débit** : ni par consommateur, ni sur les tentatives de clé ratées. Un consommateur
  autorisé peut saturer l'amont ou la gateway ; une clé de 256 bits ne se devine pas, mais rien
  ne ralentit les essais. Plafonnez au reverse proxy (exemple ci-dessus), ou avec `fail2ban` sur ses logs.
- **Pas de TLS** : voir le reverse proxy.
- **Pas de filtre sur l'hôte appelé** : l'hôte d'une route est celui que son auteur a écrit. Une
  pull request peut donc pointer vers n'importe quel service joignable depuis le serveur (réseau interne
  compris) : c'est la relecture qui l'empêche. Le client, lui, ne choisit jamais l'hôte (pas de
  paramètre dans l'hôte d'`upstream`).
- **Pas de contrôle des données** : la gateway n'examine pas ce que l'amont répond (hors `schema` des
  fichiers déposés). Une réponse sensible est servie à tout consommateur autorisé sur la route.
- **Une seule instance** : pas de haute disponibilité ; les caches (mémoire, disque) ne se partagent pas.
- **Les dépendances et les actions GitHub ne sont pas verrouillées** : les dépendances Python sont
  bornées par une version minimale (l'image est reconstruite à chaque publication), les actions par
  une version majeure. Pour un environnement exigeant, verrouillez les dépendances, épinglez les actions
  par SHA et suivez les mises à jour de sécurité (Dependabot, par exemple).

## Le déploiement

- **Une clé SSH dédiée** au déploiement, sans phrase secrète ; le serveur est reconnu à son
  empreinte (jamais « sur parole »).
- **`main` protégée** : pull request obligatoire, contrôle « validate » obligatoire. Le déploiement
  ne se lance que depuis `main`, même à la main. Un environnement GitHub `production` avec des relecteurs
  ajoute une approbation humaine avant chaque déploiement.
- **Le compte de déploiement est puissant** (`sudo` sans mot de passe pour piloter Docker) : traitez sa clé
  comme celle d'un administrateur.
- **Une copie vide ou massive est refusée** : pas de route, des liens symboliques, plus de 20 suppressions.

## Révoquer, remplacer, réagir

| Événement | Que faire |
|---|---|
| Clé d'un **consommateur** perdue ou divulguée | Nouvelle valeur dans le secret (`openssl rand -hex 32`), déployez-le, remettez-la au consommateur. L'ancienne répond 401 à l'instant. |
| Jeton d'un **fournisseur amont** compromis | Révoquez-le **chez l'amont d'abord**, puis posez le nouveau dans le secret : il sert dès l'appel suivant. |
| **`ADMIN_KEY`** divulguée | Nouvelle valeur dans le secret. |
| Un secret **écrit dans le dépôt** | Considérez-le compromis, révoquez-le : le retirer de l'historique n'efface pas ce qui a été lu. |
| **Clé SSH de déploiement** divulguée | Retirez sa clé publique de `authorized_keys`, créez-en une, remplacez le secret `APIGW_DEPLOY_SSH_KEY`. |
| Un **consommateur n'a plus lieu d'être** | Supprimez son fichier de `clients/` : son accès disparaît à la fusion. |
| Comportement suspect | `/_admin/routes/details` (état de chaque route, fournisseur, consommateur) ; les logs disent `consumer`, `route`, `denied` pour chaque appel ; `docker compose stop` ferme tout. |

## Liste de contrôle avant la mise en production

- [ ] **HTTPS** : un reverse proxy termine le TLS ; le port de la gateway n'est joignable que par lui.
- [ ] **Clés** : une par consommateur, aléatoires (`openssl rand -hex 32`), listes `routes` étroites.
- [ ] **Routes publiques** : la liste est connue et justifiée
  (`curl -H "X-Admin-Key: $ADMIN_KEY" …/_admin/routes/details`, cherchez `"public": true`).
- [ ] **`ADMIN_KEY`** : définie, différente de toute clé de consommateur, ou administration volontairement fermée.
- [ ] **Secrets** : `ls -ln secrets/` montre `0400` et le propriétaire `10001` ; aucun dans le dépôt.
- [ ] **Fournisseurs** : jetons à droits minimaux, en lecture seule quand c'est possible.
- [ ] **`ALLOW_PYTHON_TRANSFORM=false`** (sauf besoin et auteurs de confiance).
- [ ] **Aucun `verify_ssl: false`**, aucun `debug: true` laissé dans `routes/` ou `auth/`.
- [ ] **Versions figées** : un tag de la gateway pour `APIGW_GATEWAY_REF` et pour `@` dans les workflows.
- [ ] **Dépôt de configuration** : `main` protégée, validation obligatoire, relecture obligatoire.
- [ ] **Déploiement** : clé SSH dédiée, empreinte du serveur vérifiée, environnement `production` si besoin.
- [ ] **Supervision** : `/health` surveillé (« degraded » : un secret manque ou un fichier est refusé) ;
  logs collectés.
- [ ] **Compte de service amont** : un compte dédié, dont on connaît les droits et le propriétaire.
