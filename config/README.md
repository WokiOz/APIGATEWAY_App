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

Valider ce dossier avant de le pousser :

```bash
python -m apigw check config
```
