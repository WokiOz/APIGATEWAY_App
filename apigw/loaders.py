"""Un fichier de configuration -> un objet validé : ``Route`` (routes/), ``AuthConfig`` (auth/),
``FileSchema`` (schemas/) ou ``ClientConfig`` (clients/).

Deux niveaux de contrôle : le JSON Schema (forme du fichier, aussi utilisé par les éditeurs et la
CI du dépôt de config), puis les règles qu'un schéma ne sait pas exprimer (hôte sans secret,
paramètres déclarés, secrets jamais écrits en clair…). Un message d'erreur ne cite jamais une
valeur du fichier.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import SplitResult, urlsplit

from .pagination import Pagination
from .routes import (
    NEVER_FORWARD_HEADERS,
    PARAM_RE,
    PROTOCOL_HEADERS,
    Route,
    compile_path,
    glob_match,
    glob_parts,
    segments,
)
from .schema import FileSchema, SchemaProblem, compile_schema, schema_errors, summarize
from .secrets import references, secret_errors
from .transform import InvalidTransform, Transform

log = logging.getLogger("apigw.config")

RESERVED_PREFIX = "/_admin"
RESERVED_PATHS = ("/health",)
IDEMPOTENT = {"GET", "HEAD", "OPTIONS", "PUT", "DELETE"}  # RFC 9110 : on peut les rejouer


class ConfigError(ValueError):
    """Fichier de configuration invalide. Le message est lisible et ne contient aucune valeur."""


def parse_json(raw: bytes) -> dict[str, Any]:
    try:
        doc = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConfigError(f"JSON invalide : {exc}") from None
    if not isinstance(doc, dict):
        raise ConfigError("un objet JSON est attendu à la racine")
    return doc


def _validated(kind: str, raw: bytes) -> dict[str, Any]:
    doc = parse_json(raw)
    errors = schema_errors(kind, doc)
    if errors:
        raise ConfigError(summarize(errors))
    return doc


def _split_url(url: str, what: str) -> SplitResult:
    """Contrôles communs aux URL de la config : hôte fixe, présent, sans identifiants."""
    try:
        parts = urlsplit(url)
    except ValueError:
        raise ConfigError(f"`{what}` : URL invalide") from None
    if "{" in parts.netloc or "}" in parts.netloc:
        raise ConfigError(f"l'hôte de `{what}` ne peut contenir ni paramètre ni secret")
    if not parts.hostname:
        raise ConfigError(f"`{what}` : hôte manquant")
    if parts.username or parts.password:
        raise ConfigError(
            f"`{what}` : pas d'identifiants (user:mdp@) dans l'URL ; utilisez `auth` ou `headers`"
        )
    return parts


def _warn_transport(parts: SplitResult, verify_ssl: bool, where: dict[str, str]) -> None:
    if not verify_ssl:
        log.warning(
            "verify_ssl désactivé : le certificat de l'amont n'est pas vérifié", extra=where
        )
    if parts.scheme == "http":
        log.warning("upstream en HTTP non chiffré", extra=where)


# ---------------------------------------------------------------------------------------- routes


def build_route(doc: dict[str, Any], rel_file: str, *, allow_python: bool = False) -> Route:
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
    if "local_file" in doc:
        return _build_file_route(doc, rel_file, route_id, regex, params, allow_python)
    if "schema" in doc:
        raise ConfigError("`schema` : ne sert qu'avec `local_file` (fichier déposé)")

    upstream = doc["upstream"]
    parts = _split_url(upstream, "upstream")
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
    problems = secret_errors(headers=headers, url=upstream, body=doc.get("upstream_body"))
    if problems:
        raise ConfigError("; ".join(problems))

    verify_ssl = doc.get("verify_ssl", True)
    _warn_transport(parts, verify_ssl, {"route": route_id, "file": rel_file})
    _check_reliability(doc)
    try:
        transform = Transform.from_doc(doc, allow_python=allow_python)
    except InvalidTransform as exc:
        raise ConfigError(str(exc)) from None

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
        auth=doc.get("auth"),
        cache_ttl=doc.get("cache_ttl"),
        cache_errors=doc.get("cache_errors", False),
        retries=doc.get("retries"),
        pagination=Pagination.from_doc(doc["pagination"]) if "pagination" in doc else None,
        transform=transform,
    )


# Ce qui n'a de sens qu'avec un appel à une API amont : refusé, pas ignoré, sur un fichier déposé.
UPSTREAM_ONLY = (
    "upstream_method",
    "upstream_body",
    "headers",
    "forward_headers",
    "forward_query",
    "auth",
    "timeout",
    "verify_ssl",
    "debug",
    "cache_errors",
    "retries",
    "pagination",
)


def _check_file_template(template: str, params: tuple[str, ...]) -> None:
    """`local_file` : un chemin relatif à FILES_DIR, dont seuls les {paramètres} varient."""
    for name in PARAM_RE.findall(template):
        if name not in params:
            raise ConfigError(f"`local_file` utilise {{{name}}}, absent de `path`")
    if "{" in PARAM_RE.sub("", template) or "}" in PARAM_RE.sub("", template):
        raise ConfigError("`local_file` : accolade mal placée (un paramètre s'écrit {nom})")
    for segment in template.split("/"):
        if segment in {"", ".", ".."}:
            raise ConfigError("`local_file` : segment vide, '.' ou '..' interdit")
        if segment.startswith("."):
            raise ConfigError(
                "`local_file` : un fichier ou dossier caché (commençant par '.') n'est jamais servi"
            )
        if segment.lower().endswith(".tmp"):
            raise ConfigError(
                "`local_file` : un fichier *.tmp (écriture en cours) n'est jamais servi"
            )


def _build_file_route(
    doc: dict[str, Any],
    rel_file: str,
    route_id: str,
    regex: Any,
    params: tuple[str, ...],
    allow_python: bool,
) -> Route:
    """Une route qui sert un fichier JSON déposé sous FILES_DIR plutôt qu'une API amont."""
    for name in UPSTREAM_ONLY:
        if name in doc:
            raise ConfigError(f"`{name}` : sans objet avec `local_file` (réservé à `upstream`)")
    if doc.get("methods", ["GET"]) != ["GET"]:
        raise ConfigError("`methods` : une route `local_file` ne sert que GET")
    template = doc["local_file"]
    _check_file_template(template, params)
    schema = doc.get("schema")
    if schema is not None and any(part == "" or part.startswith(".") for part in schema.split("/")):
        raise ConfigError("`schema` : chemin invalide (ni segment caché, ni '.' ni '..')")
    try:
        transform = Transform.from_doc(doc, allow_python=allow_python)
    except InvalidTransform as exc:
        raise ConfigError(str(exc)) from None
    if "cache_ttl" in doc and transform is None:
        raise ConfigError(
            "`cache_ttl` : pour un fichier déposé, le cache évite de refaire la transformation ; "
            "sans `transform`, `transform_python` ni `inject_data` il n'a pas d'objet "
            "(le fichier est déjà gardé en mémoire, et relu dès qu'il change)"
        )
    return Route(
        id=route_id,
        file=rel_file,
        path=doc["path"],
        methods=("GET",),
        upstream=None,
        upstream_method=None,
        upstream_body=None,
        headers={},
        forward_headers=frozenset(),
        forward_query=frozenset(),
        public=doc.get("public", False),
        timeout=30.0,
        verify_ssl=True,
        debug=False,
        description=doc.get("description", ""),
        secrets=frozenset(),
        definition=doc,
        regex=regex,
        cache_ttl=doc.get("cache_ttl"),
        transform=transform,
        local_file=template,
        schema=schema,
    )


def _check_reliability(doc: dict[str, Any]) -> None:
    """Cache, nouvelles tentatives et pagination : ce qui n'a pas de sens est refusé, pas ignoré."""
    sent = {doc.get("upstream_method") or method for method in doc.get("methods", ["GET"])}
    if "cache_errors" in doc and "cache_ttl" not in doc:
        raise ConfigError("`cache_errors` n'a de sens qu'avec `cache_ttl`")
    if "cache_ttl" in doc and sent & {"PUT", "PATCH", "DELETE"}:
        raise ConfigError(
            "`cache_ttl` : pas de cache pour une requête qui modifie (PUT/PATCH/DELETE)"
        )
    if doc.get("retries", 0) > 0 and not sent & IDEMPOTENT:
        raise ConfigError(
            "`retries` : rejouer un POST/PATCH pourrait répéter une action ; "
            "seuls GET, PUT et DELETE sont rejoués"
        )
    if "pagination" in doc and sent != {"GET"}:
        raise ConfigError("`pagination` : seulement pour une requête GET")


def parse_route(raw: bytes, rel_file: str, *, allow_python: bool = False) -> Route:
    return build_route(_validated("route", raw), rel_file, allow_python=allow_python)


# ---------------------------------------------------------------------------- fournisseurs d'auth


@dataclass(frozen=True)
class Injection:
    """Où et comment le jeton est placé dans la requête amont."""

    kind: str  # "header" ou "query"
    name: str
    format: str = "{token}"


BEARER = Injection("header", "Authorization", "Bearer {token}")
BASIC = Injection("header", "Authorization", "Basic {token}")


@dataclass(frozen=True)
class AuthConfig:
    name: str
    type: str
    file: str  # chemin relatif à CONFIG_DIR (ex. "auth/aria.json")
    digest: str  # empreinte du fichier : change dès qu'il est modifié, ce qui renouvelle le jeton
    injection: Injection
    secrets: frozenset[str]  # noms des secrets référencés (jamais leurs valeurs)
    definition: Mapping[str, Any] = field(repr=False, compare=False)  # JSON tel qu'écrit


def _injection(doc: dict[str, Any]) -> Injection:
    kind = doc["type"]
    given = doc.get("inject")
    if given is None:
        return BASIC if kind == "basic" else BEARER  # api_key exige `inject` : voir le schéma
    fmt = given.get("format", "{token}")  # sans `format`, le jeton est posé tel quel
    if "header" in given:
        if given["header"].lower() in PROTOCOL_HEADERS:
            raise ConfigError(f"inject : l'en-tête '{given['header']}' ne peut pas être défini")
        return Injection("header", given["header"], fmt)
    return Injection("query", given["query_param"], fmt)


def build_auth(doc: dict[str, Any], rel_file: str, digest: str) -> AuthConfig:
    where = {"auth": doc["name"], "file": rel_file}
    if doc["type"] == "token_exchange":
        request = doc["token_request"]
        parts = _split_url(request["url"], "token_request.url")
        if PARAM_RE.search(request["url"]):
            raise ConfigError("`token_request.url` : un {paramètre} n'a pas de sens ici")
        method = request.get("method", "POST")
        if "body" in request and "form" in request:
            raise ConfigError("token_request : `body` et `form` sont exclusifs")
        if method == "GET" and ("body" in request or "form" in request):
            raise ConfigError("token_request : une demande GET n'a pas de corps")
        problems = secret_errors(
            headers=request.get("headers"),
            url=request["url"],
            body=request.get("body", request.get("form")),
            body_name="token_request.body" if "body" in request else "token_request.form",
        )
        if problems:
            raise ConfigError("; ".join(problems))
        _warn_transport(parts, request.get("verify_ssl", True), where)

    return AuthConfig(
        name=doc["name"],
        type=doc["type"],
        file=rel_file,
        digest=digest,
        injection=_injection(doc),
        secrets=references(doc),
        definition=doc,
    )


def parse_auth(raw: bytes, rel_file: str, *, allow_python: bool = False) -> AuthConfig:
    # `allow_python` : interface commune des analyseurs, sans objet pour un fournisseur d'auth.
    return build_auth(_validated("auth", raw), rel_file, hashlib.sha256(raw).hexdigest())


# ---------------------------------------------------------------------------- schémas de fichiers


def parse_schema(raw: bytes, rel_file: str, *, allow_python: bool = False) -> FileSchema:
    """Un JSON Schema de ``config/schemas/``. `allow_python` : sans objet ici (voir parse_auth)."""
    try:
        validator = compile_schema(parse_json(raw))
    except SchemaProblem as exc:
        raise ConfigError(str(exc)) from None
    return FileSchema(rel_file, hashlib.sha256(raw).hexdigest(), validator)


# --------------------------------------------------------------------- consommateurs (clés d'API)

MAX_WILDCARDS = 8  # par motif : au-delà, ce n'est plus un motif lisible


@dataclass(frozen=True)
class ClientConfig:
    """Un consommateur de la gateway : sa clé (un secret) et les chemins qu'il peut appeler."""

    name: str
    file: str  # chemin relatif à CONFIG_DIR (ex. "clients/rundeck.json")
    key_secret: str  # nom du secret qui contient la clé (jamais la clé elle-même)
    routes: tuple[str, ...]  # motifs de chemin, tels qu'écrits (ex. "/github/*")
    description: str
    secrets: frozenset[str]  # = {key_secret}
    definition: Mapping[str, Any] = field(repr=False, compare=False)  # JSON tel qu'écrit
    patterns: tuple[tuple[str, ...], ...] = field(repr=False, compare=False, default=())

    def allows(self, path: str) -> bool:
        """Ce consommateur peut-il appeler ce chemin ?"""
        return any(glob_match(parts, path) for parts in self.patterns)


def build_client(doc: dict[str, Any], rel_file: str) -> ClientConfig:
    """Contrôles que le JSON Schema ne sait pas exprimer, puis construction de l'objet."""
    for pattern in doc["routes"]:
        if any(part in {"", ".", ".."} for part in pattern[1:].split("/")):
            raise ConfigError(
                "routes : un motif n'a ni segment vide (// ou / final), ni '.' ni '..' ; "
                "pour tout un préfixe, écrivez /prefixe/*"
            )
        if pattern.count("*") > MAX_WILDCARDS:
            raise ConfigError(f"routes : au plus {MAX_WILDCARDS} * par motif")
    key_secret = next(iter(references(doc["key"])))  # le schéma garantit exactement ${secret:NOM}
    return ClientConfig(
        name=doc["name"],
        file=rel_file,
        key_secret=key_secret,
        routes=tuple(doc["routes"]),
        description=doc.get("description", ""),
        secrets=frozenset({key_secret}),
        definition=doc,
        patterns=tuple(glob_parts(pattern) for pattern in doc["routes"]),
    )


def parse_client(raw: bytes, rel_file: str, *, allow_python: bool = False) -> ClientConfig:
    # `allow_python` : interface commune des analyseurs, sans objet pour un consommateur.
    return build_client(_validated("client", raw), rel_file)
