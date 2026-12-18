"""Configuration courante et rechargement à chaud.

Un fichier JSON = une route (``CONFIG_DIR/routes/**/*.json``), un fournisseur d'authentification
(``CONFIG_DIR/auth/**/*.json``), un consommateur et sa clé d'API (``CONFIG_DIR/clients/**/*.json``)
ou un JSON Schema pour les fichiers déposés (``CONFIG_DIR/schemas/**/*.json``) ; seul le dossier
des routes est obligatoire. Chaque rechargement relit tout, mais ne re-valide que les fichiers dont
le contenu a changé (empreinte).

Règles :
* un fichier invalide est refusé avec une erreur claire dans les logs, sans toucher aux autres ;
* si un fichier déjà chargé devient invalide, sa dernière version valide reste en service ;
* la nouvelle configuration remplace l'ancienne d'un seul coup : une requête en cours finit avec
  celle qu'elle a commencé à utiliser.
"""

from __future__ import annotations

import hashlib
import logging
import time
import traceback
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from .loaders import (
    AuthConfig,
    ClientConfig,
    ConfigError,
    parse_auth,
    parse_client,
    parse_route,
    parse_schema,
)
from .routes import Route, RouteTable, path_shape
from .schema import FileSchema
from .secrets import SecretResolver

log = logging.getLogger("apigw.config")

MAX_CONFIG_BYTES = 256 * 1024
Item = Route | AuthConfig | FileSchema | ClientConfig
PARSERS: dict[str, Callable[..., Item]] = {
    "routes": parse_route,
    "auth": parse_auth,
    "clients": parse_client,
    "schemas": parse_schema,
}
REFUSED = {
    "routes": "route refusée",
    "auth": "fournisseur d'authentification refusé",
    "clients": "consommateur refusé",
    "schemas": "schéma de fichier refusé",
}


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
    auth: Mapping[str, AuthConfig] = field(default_factory=lambda: MappingProxyType({}))
    # JSON Schemas des fichiers déposés, par chemin relatif à CONFIG_DIR (ex. "schemas/x.json")
    schemas: Mapping[str, FileSchema] = field(default_factory=lambda: MappingProxyType({}))
    # Consommateurs (clés d'API) par nom
    clients: Mapping[str, ClientConfig] = field(default_factory=lambda: MappingProxyType({}))


def _json_files(base: Path) -> Iterator[tuple[str, Path]]:
    """Fichiers .json sous `base` (hors cachés), avec leur chemin relatif à CONFIG_DIR."""
    if not base.is_dir():
        return
    for path in sorted(base.rglob("*.json")):
        if any(part.startswith(".") for part in path.relative_to(base).parts):
            continue
        if path.is_file():
            yield path.relative_to(base.parent).as_posix(), path


def _kind(rel: str) -> str:
    return rel.split("/", 1)[0]


def _label(item: Item) -> str:
    if isinstance(item, Route):
        return item.id
    if isinstance(item, AuthConfig):
        return f"auth:{item.name}"
    if isinstance(item, ClientConfig):
        return f"client:{item.name}"
    return f"schema:{item.file.removeprefix('schemas/')}"


class ConfigManager:
    """Détient la configuration courante (``snapshot``) et sait la recharger."""

    def __init__(
        self,
        config_dir: Path,
        secrets: SecretResolver | None = None,
        *,
        allow_python: bool = False,
    ) -> None:
        self.config_dir = config_dir
        self.secrets = secrets
        self.allow_python = allow_python  # `transform_python` accepté dans les routes ?
        self.available = False  # le dossier routes/ existe et se lit
        self.snapshot = Snapshot(RouteTable())
        # fichier -> (empreinte, objet valide) / (empreinte, message d'erreur)
        self._valid: dict[str, tuple[str, Item]] = {}
        self._invalid: dict[str, tuple[str, str]] = {}
        self._conflicts_logged: frozenset[LoadError] = frozenset()
        self._missing_logged: set[tuple[str, str]] = set()
        self._loaded_once = False

    def reload(self) -> Snapshot:
        """Relit les dossiers. Appelé depuis un seul thread à la fois (verrou de la gateway)."""
        routes_dir = self.config_dir / "routes"
        if not routes_dir.is_dir():
            self.available = False
            log.error("dossier de routes introuvable", extra={"dir": str(routes_dir)})
            return self.snapshot
        self.available = True

        files = (
            dict(_json_files(routes_dir))
            | dict(_json_files(self.config_dir / "auth"))
            | dict(_json_files(self.config_dir / "clients"))
            | dict(_json_files(self.config_dir / "schemas"))
        )
        added: list[str] = []
        updated: list[str] = []
        for rel, path in files.items():
            self._load_file(rel, path, added, updated)
        removed = []
        for rel in (self._valid.keys() | self._invalid.keys()) - files.keys():
            if rel in self._valid:
                removed.append(_label(self._valid[rel][1]))
            self._valid.pop(rel, None)
            self._invalid.pop(rel, None)

        auth, auth_conflicts = self._build_auth()
        clients, client_conflicts = self._build_clients()
        schemas = {
            rel: item for rel, (_, item) in self._valid.items() if isinstance(item, FileSchema)
        }
        routes, route_conflicts = self._build_table(auth, schemas)
        conflicts = auth_conflicts + client_conflicts + route_conflicts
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
                log.error(
                    REFUSED[_kind(conflict.file)],
                    extra={"file": conflict.file, "error": conflict.message},
                )
            self._conflicts_logged = frozenset(conflicts)

        self._check_secrets(routes, auth)
        changed = bool(added or updated or removed)
        if changed or errors != self.snapshot.errors or not self._loaded_once:
            self.snapshot = Snapshot(
                routes,
                errors,
                time.time(),
                MappingProxyType(auth),
                MappingProxyType(schemas),
                MappingProxyType(clients),
            )
        if changed or not self._loaded_once:
            log.info(
                "configuration chargée",
                extra={
                    "routes": len(routes),
                    "auth": len(auth),
                    "clients": len(clients),
                    "schemas": len(schemas),
                    "added": added,
                    "updated": updated,
                    "removed": removed,
                    "errors": len(errors),
                },
            )
        self._loaded_once = True
        return self.snapshot

    # ------------------------------------------------------------------------------- secrets

    def missing_secrets(
        self, route: Route, auth: Mapping[str, AuthConfig] | None = None
    ) -> list[str]:
        """Secrets de la route (et de son fournisseur d'authentification) introuvables."""
        providers = self.snapshot.auth if auth is None else auth
        names = set(route.secrets)
        if route.auth in providers:
            names |= providers[route.auth].secrets
        return self._missing(names)

    def _missing(self, names: Iterable[str]) -> list[str]:
        if self.secrets is None:
            return []
        return sorted(name for name in names if not self.secrets.has(name))

    def _check_secrets(self, routes: RouteTable, auth: Mapping[str, AuthConfig]) -> None:
        """Signale (une fois) les routes et fournisseurs dont un secret manque : ils se chargent
        quand même, et répondent 500 tant que le secret n'existe pas ; l'ajouter suffit."""
        # Chacun signale ses propres secrets : ceux d'un fournisseur ne sont dits qu'une fois.
        missing = {(r.id, n) for r in routes for n in self._missing(r.secrets)}
        missing |= {(f"auth:{a.name}", n) for a in auth.values() for n in self._missing(a.secrets)}
        for owner, name in sorted(missing - self._missing_logged):
            where = [p.describe(name) for p in self.secrets.providers] if self.secrets else []
            what = "un fournisseur d'authentification" if owner.startswith("auth:") else "une route"
            log.error(
                f"secret introuvable pour {what}",
                extra={"route" if what == "une route" else "auth": owner, "secret": name}
                | {"searched": where},
            )
        self._missing_logged = missing

    # --------------------------------------------------------------------- lecture des fichiers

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
            item = PARSERS[_kind(rel)](raw, rel, allow_python=self.allow_python)
        except ConfigError as exc:
            self._reject(rel, str(exc), hash_of=digest)
            return
        except Exception as exc:
            # Un fichier ne doit jamais bloquer le rechargement des autres. On ne logge ni le
            # message de l'exception (il pourrait citer une valeur du fichier) ni la trace.
            frame = traceback.extract_tb(exc.__traceback__)[-1]
            log.error(
                "erreur inattendue en lisant un fichier",
                extra={
                    "file": rel,
                    "type": type(exc).__name__,
                    "at": f"{frame.filename}:{frame.lineno}",
                },
            )
            self._reject(rel, "erreur interne en lisant ce fichier (voir les logs)", hash_of=digest)
            return
        (updated if rel in self._valid else added).append(_label(item))
        self._valid[rel] = (digest, item)
        self._invalid.pop(rel, None)

    def _reject(self, rel: str, message: str, hash_of: str | None) -> None:
        self._invalid[rel] = (hash_of or "", message)
        log.error(
            REFUSED[_kind(rel)],
            extra={"file": rel, "error": message, "previous_kept": rel in self._valid},
        )

    # ----------------------------------------------------------------------- assemblage croisé

    def _build_auth(self) -> tuple[dict[str, AuthConfig], list[LoadError]]:
        """Fournisseurs par nom ; un nom déjà pris refuse le second fichier."""
        auth: dict[str, AuthConfig] = {}
        conflicts: list[LoadError] = []
        for rel in sorted(self._valid):
            config = self._valid[rel][1]
            if not isinstance(config, AuthConfig):
                continue
            if config.name in auth:
                owner = auth[config.name].file
                conflicts.append(
                    LoadError(
                        rel, f"conflit : le fournisseur '{config.name}' existe déjà ({owner})"
                    )
                )
                continue
            auth[config.name] = config
        return auth, conflicts

    def _build_clients(self) -> tuple[dict[str, ClientConfig], list[LoadError]]:
        """Consommateurs par nom. Un nom (ou un secret de clé) déjà pris refuse le second fichier :
        deux consommateurs ne partagent ni leur nom ni leur clé."""
        clients: dict[str, ClientConfig] = {}
        by_secret: dict[str, ClientConfig] = {}
        conflicts: list[LoadError] = []
        for rel in sorted(self._valid):
            client = self._valid[rel][1]
            if not isinstance(client, ClientConfig):
                continue
            if client.name in clients:
                owner = clients[client.name].file
                conflicts.append(
                    LoadError(
                        rel, f"conflit : le consommateur '{client.name}' existe déjà ({owner})"
                    )
                )
                continue
            if client.key_secret in by_secret:
                other = by_secret[client.key_secret]
                conflicts.append(
                    LoadError(
                        rel,
                        f"conflit : la clé ${{secret:{client.key_secret}}} est déjà celle du "
                        f"consommateur '{other.name}' ({other.file}) ; une clé par consommateur",
                    )
                )
                continue
            clients[client.name] = client
            by_secret[client.key_secret] = client
        return clients, conflicts

    def _build_table(
        self, auth: Mapping[str, AuthConfig], schemas: Mapping[str, FileSchema]
    ) -> tuple[RouteTable, list[LoadError]]:
        """Assemble la table ; à forme et méthode identiques, la seconde route est refusée.
        Une route dont le fournisseur d'authentification ou le schéma manque (ou est refusé) l'est
        aussi."""
        taken: dict[str, list[tuple[set[str], str]]] = {}
        routes: list[Route] = []
        conflicts: list[LoadError] = []
        for rel in sorted(self._valid):
            route = self._valid[rel][1]
            if not isinstance(route, Route):
                continue
            problem = self._auth_problem(route, auth) or self._schema_problem(route, schemas)
            if problem:
                conflicts.append(LoadError(rel, problem))
                continue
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

    @staticmethod
    def _schema_problem(route: Route, schemas: Mapping[str, FileSchema]) -> str | None:
        if route.schema is None or route.schema in schemas:
            return None
        return f"schéma inconnu ou refusé : '{route.schema}' (voir config/schemas/)"

    @staticmethod
    def _auth_problem(route: Route, auth: Mapping[str, AuthConfig]) -> str | None:
        if route.auth is None:
            return None
        provider = auth.get(route.auth)
        if provider is None:
            return (
                f"fournisseur d'authentification inconnu ou refusé : '{route.auth}' "
                "(voir config/auth/)"
            )
        injected = provider.injection
        if injected.kind == "header" and injected.name.lower() in {
            h.lower() for h in route.headers
        }:
            return (
                f"headers : '{injected.name}' est déjà posé par le fournisseur "
                f"'{provider.name}' (retirez-le de la route)"
            )
        return None
