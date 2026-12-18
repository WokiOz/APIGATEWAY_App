"""Une route, la table de correspondance des chemins, et l'injection sûre des paramètres."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any
from urllib.parse import quote

from .errors import GatewayError
from .pagination import Pagination
from .transform import Transform

# {nom} dans un chemin ou dans une URL amont. Le (?<!\$) laisse ${secret:X} tranquille.
PARAM_RE = re.compile(r"(?<!\$)\{([A-Za-z_][A-Za-z0-9_]*)\}")

# Valeurs acceptées pour un paramètre de chemin : pas de "/", pas d'espace, pas de "%".
SAFE_VALUE = re.compile(r"[A-Za-z0-9._~@+:,=-]{1,200}")

# En-têtes du client transmis à l'amont par défaut (liste blanche).
DEFAULT_FORWARD_HEADERS = frozenset({"accept", "content-type", "user-agent", "accept-language"})

# En-têtes gérés par le protocole HTTP : aucune route ne peut les définir.
PROTOCOL_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "keep-alive",
        "te",
        "trailer",
        "upgrade",
    }
)

# En-têtes du client qu'aucune route ne peut transmettre : son identité ne passe jamais à l'amont.
# (Une route peut en revanche définir ses propres `Authorization` ou `X-API-Key`, avec un secret.)
NEVER_FORWARD_HEADERS = PROTOCOL_HEADERS | frozenset(
    {"authorization", "proxy-authorization", "x-api-key", "x-admin-key", "cookie"}
)


# Champs d'une route qui n'agissent qu'une fois la réponse de l'amont reçue (ou qui ne servent
# qu'à la lire) : les modifier ne change pas ce qu'on demande à l'amont.
AFTER_FETCH_FIELDS = frozenset(
    {"transform", "transform_python", "transform_timeout", "inject_data", "description", "$schema"}
)

# Ce qui fait la forme de la réponse : le même fichier, passé par la même transformation, donne
# toujours les mêmes octets. Sert d'empreinte (ETag) aux routes `local_file`.
SHAPE_FIELDS = frozenset({"transform", "transform_python", "inject_data"})


@dataclass(frozen=True)
class Route:
    id: str  # chemin du fichier sous routes/, sans .json (ex. "github/repos")
    file: str  # chemin relatif à CONFIG_DIR (ex. "routes/github/repos.json")
    path: str
    methods: tuple[str, ...]
    upstream: str | None  # None : route `local_file`
    upstream_method: str | None
    upstream_body: Any
    headers: Mapping[str, str]
    forward_headers: frozenset[str]
    forward_query: frozenset[str]
    public: bool
    timeout: float
    verify_ssl: bool
    debug: bool
    description: str
    secrets: frozenset[str]  # noms des secrets référencés (jamais leurs valeurs)
    definition: Mapping[str, Any] = field(repr=False, compare=False)  # JSON tel qu'écrit
    regex: re.Pattern[str] = field(repr=False, compare=False)
    auth: str | None = None  # nom du fournisseur d'authentification amont (config/auth/)
    cache_ttl: int | None = None  # secondes ; None : pas de cache
    cache_errors: bool = False  # mettre aussi en cache les réponses 4xx/5xx de l'amont
    retries: int | None = None  # nouvelles tentatives ; None : valeur par défaut (méthodes sûres)
    pagination: Pagination | None = None
    transform: Transform | None = None  # remodelage de la réponse JSON avant de la renvoyer
    local_file: str | None = None  # fichier déposé sous FILES_DIR ({param} permis) ; sans upstream
    schema: str | None = None  # JSON Schema (config/schemas/) que doit respecter le fichier

    @cached_property
    def digest(self) -> str:
        """Empreinte de toute la définition de la route."""
        return _fingerprint(self.definition)

    @cached_property
    def upstream_definition(self) -> dict[str, Any]:
        """La définition sans ce qui n'agit qu'après l'appel (transformation, description)."""
        return {k: v for k, v in self.definition.items() if k not in AFTER_FETCH_FIELDS}

    @cached_property
    def shape_digest(self) -> str:
        """Empreinte de ce qui fait la forme de la réponse (transformation, ajouts)."""
        return _fingerprint({k: v for k, v in self.definition.items() if k in SHAPE_FIELDS})

    @cached_property
    def fetch_digest(self) -> str:
        """Empreinte de ce qui détermine la réponse de l'amont : sert de clé de cache. Le cache
        garde la réponse brute ; changer ``transform`` ne la vide donc pas."""
        return _fingerprint(self.upstream_definition)


def _fingerprint(definition: Mapping[str, Any]) -> str:
    canonical = json.dumps(definition, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def segments(path: str) -> list[str]:
    return path.strip("/").split("/")


def compile_path(path: str) -> tuple[re.Pattern[str], tuple[str, ...]]:
    """'/orgs/{org}/repos' -> (regex, ('org',)). Un paramètre = un seul segment."""
    names: list[str] = []
    parts: list[str] = []
    for segment in segments(path):
        match = PARAM_RE.fullmatch(segment)
        if match:
            names.append(match.group(1))
            parts.append(f"(?P<{match.group(1)}>[^/]+)")
        else:
            parts.append(re.escape(segment))
    return re.compile("/" + "/".join(parts)), tuple(names)


def path_shape(path: str) -> str:
    """Forme d'un chemin sans les noms de paramètres : sert à détecter les doublons."""
    return PARAM_RE.sub("{}", path)


def glob_parts(pattern: str) -> tuple[str, ...]:
    """Un motif de chemin (``/github/*``) découpé sur ses ``*``, prêt pour `glob_match`."""
    return tuple(pattern.split("*"))


def glob_match(parts: tuple[str, ...], text: str) -> bool:
    """`text` correspond-il au motif ? Seul ``*`` est spécial : il remplace n'importe quelle suite
    de caractères (vide ou non, ``/`` compris). Sans expression régulière : le temps de calcul
    reste proportionnel à la taille du chemin, quel que soit le motif."""
    first, *rest = parts
    if not rest:
        return text == first
    last = rest.pop()
    if len(text) < len(first) + len(last) or not text.startswith(first) or not text.endswith(last):
        return False
    position, end = len(first), len(text) - len(last)
    # Chaque morceau du milieu, dans l'ordre, au plus tôt : c'est toujours le meilleur choix pour
    # laisser de la place aux suivants.
    for part in rest:
        found = text.find(part, position, end)
        if found < 0:
            return False
        position = found + len(part)
    return True


@dataclass(frozen=True)
class Match:
    route: Route | None
    params: dict[str, str]
    allowed: frozenset[str]  # méthodes acceptées sur ce chemin, pour répondre 405
    open_path: bool = False  # chemin connu, mauvaise méthode, et toutes ses routes sont publiques


class RouteTable:
    """Routes triées : à chemin égal, un segment littéral l'emporte sur un {paramètre}."""

    def __init__(self, routes: Iterable[Route] = ()) -> None:
        def specificity(route: Route) -> tuple[Any, ...]:
            return (
                tuple(1 if PARAM_RE.fullmatch(s) else 0 for s in segments(route.path)),
                route.id,
            )

        self._routes = sorted(routes, key=specificity)

    def __len__(self) -> int:
        return len(self._routes)

    def __iter__(self) -> Iterator[Route]:
        return iter(self._routes)

    def match(self, method: str, path: str) -> Match:
        candidates: list[Route] = []
        for route in self._routes:
            found = route.regex.fullmatch(path)
            if not found:
                continue
            candidates.append(route)
            if method in route.methods:
                return Match(route, found.groupdict(), frozenset(route.methods))
        allowed = frozenset(m for route in candidates for m in route.methods)
        return Match(
            None, {}, allowed, open_path=bool(candidates) and all(r.public for r in candidates)
        )


def clean_params(raw: Mapping[str, str]) -> dict[str, str]:
    """Refuse toute valeur de paramètre douteuse (.., /, %, espaces, caractères de contrôle)."""
    for name, value in raw.items():
        if value in {".", ".."} or not SAFE_VALUE.fullmatch(value):
            raise GatewayError(400, "bad_parameter", f"Valeur invalide pour le paramètre '{name}'.")
    return dict(raw)


def substitute(template: str, params: Mapping[str, str], *, encode: bool = False) -> str:
    """Remplace {nom} par sa valeur (encodée pour une URL si encode=True)."""

    def replace(match: re.Match[str]) -> str:
        value = params.get(match.group(1))
        if value is None:
            return match.group(0)
        return quote(value, safe="") if encode else value

    return PARAM_RE.sub(replace, template)


def substitute_deep(value: Any, params: Mapping[str, str]) -> Any:
    """Même chose dans toutes les chaînes d'une structure JSON (les clés ne changent pas)."""
    if isinstance(value, str):
        return substitute(value, params)
    if isinstance(value, list):
        return [substitute_deep(v, params) for v in value]
    if isinstance(value, dict):
        return {k: substitute_deep(v, params) for k, v in value.items()}
    return value
