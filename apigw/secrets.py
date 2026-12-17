"""Secrets : on écrit ``${secret:NOM}`` dans la configuration, la valeur est lue à l'appel.

Une valeur secrète n'est jamais écrite dans un fichier de configuration ni affichée. Elle vient,
dans l'ordre, de :

1. un fichier ``SECRETS_DIR/NOM`` (dossier monté en lecture seule) ;
2. la variable d'environnement ``APIGW_SECRET_NOM``.

Le fichier est relu à chaque utilisation : modifier un secret n'exige aucun redémarrage.

Brancher un coffre-fort (Vault, Azure Key Vault…) : écrire une classe qui respecte
``SecretProvider`` (deux méthodes) et la passer à ``create_app(secret_providers=[...])``.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qsl, quote, urlsplit

from .logs import masker

log = logging.getLogger("apigw.secrets")

NAME = r"[A-Za-z0-9_]{1,64}"
NAME_RE = re.compile(NAME)
SECRET_REF = re.compile(r"\$\{secret:(" + NAME + r")\}")
MAX_SECRET_BYTES = 64 * 1024


# ------------------------------------------------------------------------------------ erreurs


class SecretError(Exception):
    """Un secret est inutilisable. Le client reçoit un 500 générique ; les logs ont le détail."""

    def __init__(self, name: str, reason: str) -> None:
        super().__init__(f"secret {name} : {reason}")
        self.name = name
        self.reason = reason


class SecretNotFound(SecretError):
    def __init__(self, name: str, searched: list[str]) -> None:
        super().__init__(name, "introuvable")
        self.searched = searched


# --------------------------------------------------------------------------------- fournisseurs


class SecretProvider(Protocol):
    """Une source de secrets. Renvoie None quand elle ne connaît pas le secret demandé."""

    def get(self, name: str) -> str | None: ...

    def describe(self, name: str) -> str:
        """Où ce fournisseur cherche `name` (pour les logs : jamais la valeur)."""
        ...


class FileSecrets:
    """Un secret = un fichier ``directory/NOM``. Un retour à la ligne final est ignoré."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._reported: set[tuple[str, str]] = set()

    def describe(self, name: str) -> str:
        return f"fichier {self.directory / name}"

    def get(self, name: str) -> str | None:
        if not NAME_RE.fullmatch(name):  # pas de "/" ni ".." : aucune évasion possible
            return None
        try:
            with (self.directory / name).open("rb") as handle:
                raw = handle.read(MAX_SECRET_BYTES + 1)
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            return None
        except PermissionError:
            self._report(name, "fichier illisible : permission refusée (droits du fichier ?)")
            return None
        except OSError as exc:
            self._report(name, f"fichier illisible : {exc.strerror}")
            return None
        if len(raw) > MAX_SECRET_BYTES:
            self._report(name, f"fichier trop volumineux (max {MAX_SECRET_BYTES // 1024} Ko)")
            return None
        try:
            value = raw.decode("utf-8").rstrip("\r\n")
        except UnicodeDecodeError:
            self._report(name, "le fichier n'est pas de l'UTF-8")
            return None
        if not value:
            # Cas typique : un secret GitHub non défini, déployé comme un fichier vide.
            self._report(name, "fichier vide")
            return None
        return value

    def _report(self, name: str, reason: str) -> None:
        if (name, reason) not in self._reported:  # une seule fois, pas à chaque requête
            self._reported.add((name, reason))
            log.error("secret inutilisable", extra={"secret": name, "reason": reason})


class EnvSecrets:
    """Un secret = la variable d'environnement ``APIGW_SECRET_NOM``."""

    PREFIX = "APIGW_SECRET_"

    def __init__(self, env: Mapping[str, str] | None = None) -> None:
        self.env = os.environ if env is None else env

    def describe(self, name: str) -> str:
        return f"variable {self.PREFIX}{name}"

    def get(self, name: str) -> str | None:
        if not NAME_RE.fullmatch(name):
            return None
        return self.env.get(self.PREFIX + name) or None


# ----------------------------------------------------------------------------------- résolveur


class SecretResolver:
    """Interroge les fournisseurs dans l'ordre et remplace les ``${secret:NOM}`` d'une valeur."""

    def __init__(self, providers: Sequence[SecretProvider]) -> None:
        self.providers = list(providers)

    def get(self, name: str) -> str:
        for provider in self.providers:
            value = provider.get(name)
            if value is not None:
                masker.add(value)  # dès qu'une valeur est lue, elle disparaît de tous les logs
                return value
        raise SecretNotFound(name, [p.describe(name) for p in self.providers])

    def has(self, name: str) -> bool:
        try:
            self.get(name)
        except SecretNotFound:
            return False
        return True

    def resolve(self, value: Any, *, encode: bool = False) -> Any:
        """Remplace les références dans un texte, ou dans les textes d'une structure JSON.

        `encode=True` : encodage pour une URL. Seules les *valeurs* sont traitées, jamais les clés.
        """
        if isinstance(value, str):
            return SECRET_REF.sub(lambda m: self._substitute(m.group(1), encode), value)
        if isinstance(value, list):
            return [self.resolve(v, encode=encode) for v in value]
        if isinstance(value, dict):
            return {k: self.resolve(v, encode=encode) for k, v in value.items()}
        return value

    def _substitute(self, name: str, encode: bool) -> str:
        value = self.get(name)
        if not encode:
            return value
        encoded = quote(value, safe="")
        masker.add(encoded)
        return encoded


def references(value: Any) -> frozenset[str]:
    """Noms de tous les secrets référencés dans un texte ou une structure JSON."""
    found: set[str] = set()
    for text in _strings(value):
        found.update(SECRET_REF.findall(text))
    return frozenset(found)


def _strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)


# ------------------------------------------------------- aucun secret en clair dans la config

_ALWAYS_SECRET = {"token", "secret", "password", "passwd", "apikey", "authorization", "cookie"}
_NAMED_SECRET = _ALWAYS_SECRET | {"key", "auth"}  # pour un en-tête ou un paramètre d'URL
_KEY_QUALIFIERS = {"api", "private", "secret", "access", "client", "signing", "auth"}


def _segments(name: str) -> list[str]:
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name)  # clientSecret -> client_Secret
    return [s for s in re.split(r"[-_.\[\]\s]+", spaced.lower()) if s]


def looks_sensitive(name: str, *, strict: bool = True) -> bool:
    """Le nom désigne-t-il un secret ? On regarde son dernier mot : `x-api-key`, `access_token`,
    `clientSecret` oui ; `token_type`, `author` non. `strict` ajoute `key` et `auth`."""
    parts = _segments(name)
    if not parts:
        return False
    if parts[-1] == "key" and len(parts) > 1 and parts[-2] in _KEY_QUALIFIERS:
        return True  # api_key, private_key, client-key… même dans un corps JSON
    return parts[-1] in (_NAMED_SECRET if strict else _ALWAYS_SECRET)


def secret_errors(
    *, headers: Any, url: str, body: Any, body_name: str = "upstream_body"
) -> list[str]:
    """Problèmes de secrets dans une requête décrite par la config : référence mal écrite,
    secret écrit en clair (en-tête, paramètre d'URL ou champ du corps à nom sensible)."""
    errors: list[str] = []
    parts = {"headers": headers, "upstream": url, body_name: body}
    for where, value in parts.items():
        for text in _strings(value):
            if text.count("${secret:") != len(SECRET_REF.findall(text)):
                errors.append(f"{where} : référence de secret invalide (attendu : ${{secret:NOM}})")
                break

    for name, value in (headers or {}).items():
        if looks_sensitive(name) and value and "${secret:" not in value:
            errors.append(f"headers : '{name}' ressemble à un secret, écrit en clair")
    for name, value in parse_qsl(urlsplit(url).query, keep_blank_values=True):
        if looks_sensitive(name) and value and "${secret:" not in value:
            errors.append(f"upstream : le paramètre '{name}' ressemble à un secret, écrit en clair")
    errors.extend(_literal_in_body(body, body_name))
    if any("en clair" in e for e in errors):
        errors.append("remplacez chaque valeur secrète par ${secret:NOM}")
    return errors


def _literal_in_body(value: Any, where: str) -> list[str]:
    errors: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            path = f"{where}.{key}"
            if isinstance(item, str):
                if looks_sensitive(key, strict=False) and item and "${secret:" not in item:
                    errors.append(f"{path} ressemble à un secret, écrit en clair")
            else:
                errors.extend(_literal_in_body(item, path))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            errors.extend(_literal_in_body(item, f"{where}[{index}]"))
    return errors
