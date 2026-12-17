"""Chargement, validation et rechargement à chaud de la configuration.

Un fichier JSON = une route (``CONFIG_DIR/routes/**/*.json``). Chaque rechargement relit
tout le dossier, mais ne re-valide que les fichiers dont le contenu a changé (empreinte).

Règles :
* un fichier invalide est refusé avec une erreur claire dans les logs, sans toucher aux autres ;
* si un fichier déjà chargé devient invalide, sa dernière version valide reste en service ;
* la nouvelle table de routes remplace l'ancienne d'un seul coup : une requête en cours
  finit avec la table qu'elle a commencé à utiliser.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

from .routes import (
    NEVER_FORWARD_HEADERS,
    PARAM_RE,
    PROTOCOL_HEADERS,
    Route,
    RouteTable,
    compile_path,
    path_shape,
    segments,
)
from .secrets import SecretResolver, references, secret_errors

log = logging.getLogger("apigw.config")

SCHEMA_DIR = Path(__file__).parent / "schemas"
MAX_CONFIG_BYTES = 256 * 1024
RESERVED_PREFIX = "/_admin"
RESERVED_PATHS = ("/health",)


class ConfigError(ValueError):
    """Fichier de configuration invalide. Le message est lisible et ne contient aucune valeur."""


@dataclass(frozen=True)
class LoadError:
    file: str
    message: str
    kept_previous: bool = False  # True : l'ancienne version valide reste en service


@dataclass(frozen=True)
class Snapshot:
    routes: RouteTable
    errors: tuple[LoadError, ...] = ()
    loaded_at: float = 0.0


# ---------------------------------------------------------------- validation par JSON Schema


@lru_cache
def _validator(kind: str) -> Draft202012Validator:
    schema = json.loads((SCHEMA_DIR / f"{kind}.schema.json").read_text("utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def schema_errors(kind: str, doc: Any) -> list[str]:
    """Erreurs de validation en français, triées par emplacement, sans jamais citer une valeur."""
    found = sorted(
        _validator(kind).iter_errors(doc), key=lambda e: [str(p) for p in e.absolute_path]
    )
    out = []
    for error in found:
        where = "/" + "/".join(str(p) for p in error.absolute_path) if error.absolute_path else "/"
        out.append(f"{where} : {_explain(error)}")
    return out


def _explain(error: ValidationError) -> str:
    kind = error.validator
    if kind == "required":
        name = re.match(r"'(.+?)' is a required property", error.message)
        return f"champ requis manquant : {name.group(1) if name else '?'}"
    if kind == "additionalProperties":
        names = re.findall(r"'([^']+)'", error.message)
        return f"champ inconnu ou non supporté : {', '.join(names)}"
    if kind == "type":
        expected = error.validator_value
        return (
            "type incorrect (attendu : "
            + (", ".join(expected) if isinstance(expected, list) else str(expected))
            + ")"
        )
    if kind == "enum":
        return "valeur non autorisée (attendu : " + ", ".join(map(str, error.validator_value)) + ")"
    if kind == "pattern":
        return str(error.schema.get("description", "format invalide"))
    message = error.message
    if isinstance(error.instance, str):
        message = message.replace(repr(error.instance), "<valeur>")
    return message


# ------------------------------------------------------------------------ construction d'une route


def build_route(doc: dict[str, Any], rel_file: str) -> Route:
    """Contrôles que le JSON Schema ne sait pas exprimer, puis construction de l'objet Route."""
    route_id = rel_file.removeprefix("routes/").removesuffix(".json")
    path = doc["path"]
    if path in RESERVED_PATHS or path == RESERVED_PREFIX or path.startswith(RESERVED_PREFIX + "/"):
        raise ConfigError(f"chemin réservé à la gateway : {path}")
    if any(s in {".", ".."} for s in segments(path)):
        raise ConfigError("'.' et '..' sont interdits dans le chemin")
    names = PARAM_RE.findall(path)
    if len(set(names)) != len(names):
        raise ConfigError("un paramètre de chemin est répété")
    regex, params = compile_path(path)

    upstream = doc["upstream"]
    parts = urlsplit(upstream)
    if "{" in parts.netloc or "}" in parts.netloc:
        raise ConfigError("l'hôte de `upstream` ne peut contenir ni paramètre ni secret")
    if not parts.hostname:
        raise ConfigError("`upstream` : hôte manquant")
    if parts.username or parts.password:
        raise ConfigError("`upstream` : pas d'identifiants dans l'URL (utilisez headers ou auth)")
    for name in PARAM_RE.findall(upstream):
        if name not in params:
            raise ConfigError(f"`upstream` utilise {{{name}}}, absent de `path`")

    headers = doc.get("headers", {})
    for name in doc.get("forward_headers", []):
        if name.lower() in NEVER_FORWARD_HEADERS:
            raise ConfigError(f"forward_headers : '{name}' n'est jamais transmis à l'amont")
    for name in headers:
        if name.lower() in PROTOCOL_HEADERS:
            raise ConfigError(f"headers : '{name}' ne peut pas être défini par une route")
    problems = secret_errors(doc)
    if problems:
        raise ConfigError("; ".join(problems))

    verify_ssl = doc.get("verify_ssl", True)
    if not verify_ssl:
        log.warning(
            "verify_ssl désactivé : le certificat de l'amont n'est pas vérifié",
            extra={"route": route_id, "file": rel_file},
        )
    if parts.scheme == "http":
        log.warning("upstream en HTTP non chiffré", extra={"route": route_id, "file": rel_file})

    return Route(
        id=route_id,
        file=rel_file,
        path=path,
        methods=tuple(doc.get("methods", ["GET"])),
        upstream=upstream,
        upstream_method=doc.get("upstream_method"),
        upstream_body=doc.get("upstream_body"),
        headers=dict(headers),
        forward_headers=frozenset(n.lower() for n in doc.get("forward_headers", [])),
        forward_query=frozenset(doc.get("forward_query", [])),
        public=doc.get("public", False),
        timeout=float(doc.get("timeout", 30)),
        verify_ssl=verify_ssl,
        debug=doc.get("debug", False),
        description=doc.get("description", ""),
        secrets=references([upstream, headers, doc.get("upstream_body")]),
        definition=doc,
        regex=regex,
    )


def parse_route(raw: bytes, rel_file: str) -> Route:
    try:
        doc = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConfigError(f"JSON invalide : {exc}") from None
    if not isinstance(doc, dict):
        raise ConfigError("un objet JSON est attendu à la racine")
    errors = schema_errors("route", doc)
    if errors:
        more = f" (+{len(errors) - 5} autres)" if len(errors) > 5 else ""
        raise ConfigError("; ".join(errors[:5]) + more)
    return build_route(doc, rel_file)


# ---------------------------------------------------------------------------------- le gestionnaire


def _json_files(base: Path) -> Iterator[tuple[str, Path]]:
    """Fichiers .json sous `base` (hors cachés), avec leur chemin relatif à CONFIG_DIR."""
    for path in sorted(base.rglob("*.json")):
        if any(part.startswith(".") for part in path.relative_to(base).parts):
            continue
        if path.is_file():
            yield path.relative_to(base.parent).as_posix(), path


class ConfigManager:
    """Détient la configuration courante (``snapshot``) et sait la recharger."""

    def __init__(self, config_dir: Path, secrets: SecretResolver | None = None) -> None:
        self.config_dir = config_dir
        self.secrets = secrets
        self.available = False  # le dossier routes/ existe et se lit
        self.snapshot = Snapshot(RouteTable())
        self._valid: dict[str, tuple[str, Route]] = {}  # fichier -> (empreinte, route valide)
        self._invalid: dict[str, tuple[str, str]] = {}  # fichier -> (empreinte, message)
        self._conflicts_logged: frozenset[LoadError] = frozenset()
        self._missing_logged: set[tuple[str, str]] = set()
        self._loaded_once = False

    def reload(self) -> Snapshot:
        """Relit le dossier. Appelé depuis un seul thread à la fois (verrou de la gateway)."""
        routes_dir = self.config_dir / "routes"
        if not routes_dir.is_dir():
            self.available = False
            log.error("dossier de routes introuvable", extra={"dir": str(routes_dir)})
            return self.snapshot
        self.available = True

        files = dict(_json_files(routes_dir))
        added: list[str] = []
        updated: list[str] = []
        for rel, path in files.items():
            self._load_file(rel, path, added, updated)
        removed = []
        for rel in (self._valid.keys() | self._invalid.keys()) - files.keys():
            if rel in self._valid:
                removed.append(self._valid[rel][1].id)
            self._valid.pop(rel, None)
            self._invalid.pop(rel, None)

        routes, conflicts = self._build_table()
        errors = tuple(
            sorted(
                [
                    LoadError(rel, message, kept_previous=rel in self._valid)
                    for rel, (_, message) in self._invalid.items()
                ]
                + conflicts,
                key=lambda e: e.file,
            )
        )
        if frozenset(conflicts) != self._conflicts_logged:
            for conflict in conflicts:
                log.error("route refusée", extra={"file": conflict.file, "error": conflict.message})
            self._conflicts_logged = frozenset(conflicts)

        self._check_secrets(routes)
        changed = bool(added or updated or removed)
        if changed or errors != self.snapshot.errors or not self._loaded_once:
            self.snapshot = Snapshot(routes, errors, time.time())
        if changed or not self._loaded_once:
            log.info(
                "configuration chargée",
                extra={
                    "routes": len(routes),
                    "added": added,
                    "updated": updated,
                    "removed": removed,
                    "errors": len(errors),
                },
            )
        self._loaded_once = True
        return self.snapshot

    def missing_secrets(self, route: Route) -> list[str]:
        """Secrets référencés par la route mais introuvables en ce moment."""
        if self.secrets is None:
            return []
        return sorted(name for name in route.secrets if not self.secrets.has(name))

    def _check_secrets(self, routes: RouteTable) -> None:
        """Signale (une fois) les routes dont un secret manque : elles se chargent quand même,
        et répondent 500 tant que le secret n'existe pas ; l'ajouter suffit à les réparer."""
        missing = {(r.id, name) for r in routes for name in self.missing_secrets(r)}
        for route_id, name in sorted(missing - self._missing_logged):
            where = [p.describe(name) for p in self.secrets.providers] if self.secrets else []
            log.error(
                "secret introuvable pour une route",
                extra={"route": route_id, "secret": name, "searched": where},
            )
        self._missing_logged = missing

    def _load_file(self, rel: str, path: Path, added: list[str], updated: list[str]) -> None:
        try:
            with path.open("rb") as handle:
                raw = handle.read(MAX_CONFIG_BYTES + 1)
        except OSError as exc:
            self._reject(rel, f"lecture impossible : {exc.strerror}", hash_of=None)
            return
        digest = hashlib.sha256(raw).hexdigest()
        if rel in self._valid and self._valid[rel][0] == digest:
            self._invalid.pop(rel, None)  # revenu à la version valide
            return
        if rel in self._invalid and self._invalid[rel][0] == digest:
            return  # même contenu invalide : déjà signalé
        try:
            if len(raw) > MAX_CONFIG_BYTES:
                raise ConfigError(f"fichier trop volumineux (max {MAX_CONFIG_BYTES // 1024} Ko)")
            route = parse_route(raw, rel)
        except ConfigError as exc:
            self._reject(rel, str(exc), hash_of=digest)
            return
        (updated if rel in self._valid else added).append(route.id)
        self._valid[rel] = (digest, route)
        self._invalid.pop(rel, None)

    def _reject(self, rel: str, message: str, hash_of: str | None) -> None:
        self._invalid[rel] = (hash_of or "", message)
        log.error(
            "route refusée",
            extra={"file": rel, "error": message, "previous_kept": rel in self._valid},
        )

    def _build_table(self) -> tuple[RouteTable, list[LoadError]]:
        """Assemble la table ; à forme et méthode identiques, la seconde route est refusée."""
        taken: dict[str, list[tuple[set[str], str]]] = {}
        routes: list[Route] = []
        conflicts: list[LoadError] = []
        for rel in sorted(self._valid):
            route = self._valid[rel][1]
            methods = set(route.methods)
            owner = next(
                (file for used, file in taken.get(path_shape(route.path), []) if used & methods),
                None,
            )
            if owner:
                conflicts.append(
                    LoadError(rel, f"conflit : même chemin et même méthode que {owner}")
                )
                continue
            taken.setdefault(path_shape(route.path), []).append((methods, rel))
            routes.append(route)
        return RouteTable(routes), conflicts
