#!/usr/bin/env python3
"""Écrit les secrets de la gateway en fichiers, à partir des secrets GitHub.

    SECRETS_JSON="<toJSON(secrets)>" python3 deploy/write-secrets.py DOSSIER

Les secrets du dépôt dont le nom commence par APIGW_SECRET_ sont retenus, sans ce préfixe :
APIGW_SECRET_GITHUB_TOKEN devient le fichier DOSSIER/GITHUB_TOKEN, que le playbook copie dans
secrets/ du serveur ; les routes le désignent par ${secret:GITHUB_TOKEN}. Tous les autres secrets
(clé SSH, jeton du workflow...) sont ignorés.

Un fichier par secret, au contenu exact de la valeur (UTF-8, rien n'est ajouté), lisible par le seul
propriétaire. Pourquoi des fichiers et pas des variables Ansible : une variable verrait un secret
qui contient « {{ » interprété comme un gabarit, et « true » ou « null » convertis.

DOSSIER doit être absent ou vide. Seuls les NOMS sont affichés, jamais une valeur, pas même dans
un message d'erreur.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

PREFIX = "APIGW_SECRET_"
NAME = re.compile(r"[A-Za-z0-9_]{1,64}")  # la règle de la gateway et du playbook


def collect(secrets: dict[str, object]) -> tuple[dict[str, str], list[str], list[str]]:
    """(secrets retenus, noms vides, noms refusés)."""
    kept: dict[str, str] = {}
    empty: list[str] = []
    refused: list[str] = []
    for key, value in secrets.items():
        if not key.upper().startswith(PREFIX):
            continue
        name = key[len(PREFIX) :]
        if not NAME.fullmatch(name):
            refused.append(key)
        elif not isinstance(value, str) or value == "":
            empty.append(name)
        else:
            kept[name] = value
    return kept, sorted(empty), sorted(refused)


def write_all(folder: Path, secrets: dict[str, str]) -> list[str]:
    """Écrit les fichiers ; renvoie les noms dont la valeur n'est pas encodable en UTF-8."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    unencodable: list[str] = []
    for name, value in secrets.items():
        try:
            data = value.encode("utf-8")
        except UnicodeEncodeError:
            unencodable.append(name)
            continue
        descriptor = os.open(folder / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
    return sorted(unencodable)


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("Usage : SECRETS_JSON=... write-secrets.py DOSSIER", file=sys.stderr)
        return 2
    folder = Path(argv[1])
    if folder.exists() and (not folder.is_dir() or any(folder.iterdir())):
        print(f"ERREUR : {folder} existe et n'est pas un dossier vide.", file=sys.stderr)
        return 1
    try:
        secrets = json.loads(os.environ.get("SECRETS_JSON", ""))
    except ValueError:
        # Un message de json ne reprend pas le contenu, mais on ne prend aucun risque.
        print("ERREUR : SECRETS_JSON n'est pas du JSON (contenu non affiché).", file=sys.stderr)
        return 1
    if not isinstance(secrets, dict):
        print(
            "ERREUR : SECRETS_JSON doit être un objet JSON (contenu non affiché).", file=sys.stderr
        )
        return 1

    kept, empty, refused = collect(secrets)
    if refused:
        print(
            f"ERREUR : noms de secrets refusés (après {PREFIX}, lettres, chiffres et _, "
            f"64 caractères au plus) : {', '.join(refused)}",
            file=sys.stderr,
        )
        return 1
    unencodable = write_all(folder, kept)
    if unencodable:
        print(
            f"ERREUR : valeurs non encodables en UTF-8 (contenu non affiché) : "
            f"{', '.join(unencodable)}",
            file=sys.stderr,
        )
        return 1

    if empty:
        print(f"Secrets vides, ignorés : {', '.join(empty)}", file=sys.stderr)
    names = ", ".join(sorted(kept)) or "aucun"
    print(f"Secrets de la gateway écrits pour Ansible ({len(kept)}) : {names}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
