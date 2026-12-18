"""Le cœur : le chemin suivi par chaque requête, de l'arrivée à la réponse."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import __version__
from .admin import Admin
from .auth_inbound import OK, Denied, InboundAuth
from .auth_upstream import AuthError, AuthManager
from .cache import SWEEP_EVERY_S, DiskCache, SingleFlight, make_key
from .config import ConfigManager, Snapshot
from .errors import GatewayError, method_not_allowed
from .files import FileStore, Served, etag_for, http_date, is_not_modified
from .loaders import RESERVED_PREFIX
from .proxy import HttpClients, UpstreamRequest, UpstreamResponse, build_request, to_response
from .routes import Route, clean_params, substitute
from .sandbox import PythonRunner
from .schema import FileSchema
from .secrets import (
    EnvSecrets,
    FileSecrets,
    SecretError,
    SecretNotFound,
    SecretProvider,
    SecretResolver,
)
from .settings import Settings
from .transform import TransformError, reshape
from .upstream import Outcome, Upstream
from .watcher import watch_loop

log = logging.getLogger("apigw.gateway")

REQUEST_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
BODY_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
MB = 1024 * 1024


class Gateway:
    def __init__(
        self, settings: Settings, secret_providers: Sequence[SecretProvider] | None = None
    ) -> None:
        self.settings = settings
        self.secrets = SecretResolver(
            secret_providers
            if secret_providers is not None
            else [FileSecrets(settings.secrets_dir), EnvSecrets()]
        )
        self.config = ConfigManager(
            settings.config_dir, self.secrets, allow_python=settings.allow_python_transform
        )
        self.inbound = InboundAuth(self.secrets)
        self.admin = Admin(self)
        self.http = HttpClients(settings.certs_dir)
        self.auth = AuthManager(self.secrets, self.http)
        self.upstream = Upstream(self.http, self.auth, max_bytes=settings.max_upstream_mb * MB)
        self.cache = DiskCache(settings.cache_dir, settings.cache_max_mb * MB)
        self.flights = SingleFlight()
        self.files = FileStore(
            settings.files_dir,
            max_bytes=settings.max_file_mb * MB,
            memory_bytes=settings.files_memory_mb * MB,
            recheck_s=settings.reload_interval_s,
        )
        self.python = (
            PythonRunner(memory_mb=settings.python_transform_mb)
            if settings.allow_python_transform
            else None
        )
        self._reload_lock = asyncio.Lock()
        self._watch_task: asyncio.Task[None] | None = None
        self._sweep_task: asyncio.Task[None] | None = None
        self._sweep_now = asyncio.Event()

    # ------------------------------------------------------------------------ cycle de vie

    async def start(self, *, watch: bool = True) -> None:
        if await asyncio.to_thread(self.cache.prepare):
            self._sweep_task = asyncio.create_task(self._sweep_loop(), name="cache-sweeper")
        await self.reload()
        if watch:
            self._watch_task = asyncio.create_task(
                watch_loop(
                    self.settings.config_dir,
                    self.reload,
                    debounce_ms=self.settings.reload_debounce_ms,
                    interval_s=self.settings.reload_interval_s,
                    polling=self.settings.watch_polling,
                ),
                name="config-watcher",
            )

    async def stop(self) -> None:
        for task in (self._watch_task, self._sweep_task):
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        await self.http.aclose()
        if self.python:
            await self.python.aclose()

    async def reload(self) -> None:
        """Recharge la configuration (un seul rechargement à la fois, hors de la boucle)."""
        async with self._reload_lock:
            try:
                before = {
                    route.id: route.upstream_definition for route in self.config.snapshot.routes
                }
                snapshot = await asyncio.to_thread(self.config.reload)
                # Pas d'await entre la nouvelle table de routes et les nouveaux fournisseurs.
                self.auth.update(snapshot.auth)
                self.inbound.report(snapshot.clients)  # clés manquantes ou inutilisables
                await self._purge_changed(before, snapshot)
            except Exception:
                log.exception("échec du rechargement de la configuration")

    async def _purge_changed(self, before: dict[str, Any], snapshot: Snapshot) -> None:
        """Une route modifiée ou supprimée ne doit pas servir son ancien cache. Seul ce qui change
        l'appel à l'amont compte : modifier la transformation garde le cache (il est brut)."""
        if not self.cache.ready:
            return
        now = {route.id: route.upstream_definition for route in snapshot.routes}
        for route_id, definition in before.items():
            if now.get(route_id) != definition:
                await asyncio.to_thread(self.cache.purge, route_id)

    async def purge_cache(self, route_id: str | None = None) -> int:
        """Vide le cache d'une route, ou tout le cache (réponses amont gardées sur disque et
        réponses de fichiers transformées gardées en mémoire). Renvoie le nombre d'entrées."""
        removed = await asyncio.to_thread(self.cache.purge, route_id) if self.cache.ready else 0
        return removed + self.files.purge(route_id)

    async def _sweep_loop(self) -> None:
        """Nettoie le cache : au démarrage, puis chaque minute ou dès que le budget déborde."""
        while True:
            try:
                result = await asyncio.to_thread(self.cache.sweep)
                if result.expired or result.evicted:
                    log.info(
                        "cache nettoyé",
                        extra={
                            "expired": result.expired,
                            "evicted": result.evicted,
                            "freed_kb": result.freed // 1024,
                            "entries": result.kept,
                            "size_kb": result.size // 1024,
                        },
                    )
            except Exception:
                log.exception("échec du nettoyage du cache")
            self._sweep_now.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._sweep_now.wait(), SWEEP_EVERY_S)

    # ------------------------------------------------------------------------------ requêtes

    async def handle(self, request: Request) -> Response:
        started = time.perf_counter()
        request_id = _request_id(request)
        fields: dict[str, Any] = {}
        try:
            response = await self._dispatch(request, fields, request_id)
        except GatewayError as exc:
            response = exc.response(request_id)
            fields["error"] = exc.code
            if isinstance(exc, AuthError):
                fields["auth_reason"] = exc.reason
            elif isinstance(exc, Denied):
                fields["denied"] = exc.reason  # dans les logs seulement : le client n'apprend rien
        except SecretError as exc:
            # Le client n'apprend rien : ni quel secret, ni où on le cherche. Les logs, si.
            extra: dict[str, Any] = {
                "request_id": request_id,
                "route": fields.get("route"),
                "secret": exc.name,
                "reason": exc.reason,
            }
            if isinstance(exc, SecretNotFound):
                extra["searched"] = exc.searched
            log.error("secret inutilisable pour cette requête", extra=extra)
            response = GatewayError(
                500,
                "misconfigured",
                "Route mal configurée : une valeur secrète est indisponible. "
                "Transmettez le request_id à l'administrateur.",
            ).response(request_id)
            fields["error"] = "misconfigured"
        except Exception:
            log.exception("erreur interne", extra={"request_id": request_id})
            response = GatewayError(500, "internal_error", "Erreur interne.").response(request_id)
            fields["error"] = "internal_error"
        response.headers["X-Request-Id"] = request_id
        log.info(
            "request",
            extra={
                "request_id": request_id,
                "method": request.method,
                "path": request.scope["path"][:300],
                "status": response.status_code,
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                **fields,
            },
        )
        return response

    async def _dispatch(
        self, request: Request, fields: dict[str, Any], request_id: str
    ) -> Response:
        method = "GET" if request.method == "HEAD" else request.method
        # scope["path"] est le chemin décodé tel que reçu ; request.url.path, lui, passe par
        # urlsplit qui supprime silencieusement les sauts de ligne.
        path = request.scope["path"]
        if path == RESERVED_PREFIX or path.startswith(RESERVED_PREFIX + "/"):
            return await self.admin.handle(request, fields)  # sa propre clé, ses propres règles
        snapshot = self.config.snapshot  # lu une fois : routes, schémas et clients : un même état
        match = snapshot.routes.match(method, path)
        route = match.route

        # Fermé par défaut : sans clé valide, même une route inconnue répond 401 (pas
        # d'énumération des routes). Seules les routes "public": true échappent au contrôle.
        if route is None and match.open_path:
            raise method_not_allowed(match.allowed)
        if route is None or not route.public:
            client = self.inbound.authenticate(request, snapshot.clients)
            fields["consumer"] = client.name
            self.inbound.authorize(client, path)  # 403 : clé valide, mais pas pour ce chemin
        if route is None:
            if match.allowed:
                raise method_not_allowed(match.allowed)
            raise GatewayError(404, "not_found", "Route inconnue.")

        fields["route"] = route.id
        params = clean_params(match.params)
        if route.local_file is not None:
            return await self._serve_file(
                request, route, params, snapshot.schemas, fields, request_id
            )
        body = await self._read_body(request) if method in BODY_METHODS else b""
        prepared = build_request(
            route,
            params,
            self.secrets,
            method=method,
            headers=request.headers,
            query=request.query_params,
            body=body,
        )
        outcome = await self._outcome(route, prepared, request_id, fields)
        fields["upstream_status"] = outcome.response.status
        if not route.verify_ssl:
            fields["verify_ssl"] = False
        extra = {}
        if "cache" in fields:
            extra["x-gateway-cache"] = fields["cache"]
        if outcome.partial:
            extra["x-gateway-partial"] = "true"
        response = outcome.response
        if route.transform and 200 <= response.status < 300:
            response = await self._reshape(route, response, request_id, fields)
        return to_response(response, extra)

    # ------------------------------------------------------------------------ fichiers déposés

    async def _serve_file(
        self,
        request: Request,
        route: Route,
        params: dict[str, str],
        schemas: Mapping[str, FileSchema],
        fields: dict[str, Any],
        request_id: str,
    ) -> Response:
        """Une route `local_file` : le fichier déposé (relu dès qu'il change), éventuellement
        transformé, avec de quoi ne pas le retélécharger (ETag, Last-Modified, 304)."""
        assert route.local_file is not None
        rel = substitute(route.local_file, params)
        schema = None
        if route.schema:
            schema = schemas.get(route.schema)
            if schema is None:  # le schéma vient d'être retiré : la route l'est aussi, à l'instant
                raise GatewayError(
                    503,
                    "config_unavailable",
                    "Configuration en cours de rechargement : réessayez.",
                    {"Retry-After": "1"},
                )
        fields["file"] = rel
        served = await self.files.get(rel, schema)
        file = served.file
        fields["file_version"] = file.digest[:12]
        if served.stale:  # une version plus récente est refusée : on sert la dernière valide
            fields["file_stale"] = served.stale
        etag = etag_for(file.digest, route.shape_digest)
        modified = min(file.mtime, time.time())  # jamais dans le futur (horloges décalées)
        headers = {"ETag": etag, "Last-Modified": http_date(modified), "Cache-Control": "no-cache"}
        # `Last-Modified` dit quand les données ont changé, pas quand la transformation de la
        # route a changé : avec une transformation, seul l'ETag (qui en tient compte) décide d'un
        # 304.
        if is_not_modified(request.headers, etag, None if route.transform else modified):
            fields["not_modified"] = True
            return Response(status_code=304, headers=headers)
        response = UpstreamResponse(
            200, httpx.Headers({"content-type": "application/json"}), file.body
        )
        if route.transform:
            response = await self._shape_file(route, served, response, request_id, fields)
        if "cache" in fields:
            headers["x-gateway-cache"] = fields["cache"]
        return to_response(response, headers)

    async def _shape_file(
        self,
        route: Route,
        served: Served,
        response: UpstreamResponse,
        request_id: str,
        fields: dict[str, Any],
    ) -> UpstreamResponse:
        """La transformation d'un fichier est celle d'une réponse amont (`_reshape`). Avec
        `cache_ttl`, la réponse transformée est gardée en mémoire tant que le fichier garde la
        même version : on ne refait pas le travail, et on ne sert jamais du périmé."""
        if not route.cache_ttl:
            return await self._reshape(route, response, request_id, fields)
        cached = self.files.cached_output(served, route.id, route.shape_digest)
        if cached is not None:
            fields["cache"] = "hit"
            return UpstreamResponse(
                200, httpx.Headers({"content-type": "application/json"}), cached
            )

        async def compute() -> UpstreamResponse:
            shaped = await self._reshape(route, response, request_id, fields)
            self.files.cache_output(
                served, route.id, route.shape_digest, shaped.body, route.cache_ttl
            )
            return shaped

        key = make_key("file", route.id, route.shape_digest, served.file.rel, served.file.digest)
        shaped, leader = await self.flights.run(key, compute)
        fields["cache"] = "miss" if leader else "shared"
        return shaped

    async def _reshape(
        self, route: Route, response: UpstreamResponse, request_id: str, fields: dict[str, Any]
    ) -> UpstreamResponse:
        """Applique la transformation de la route (même code pour l'amont et le cache). Une
        erreur de l'amont (non 2xx) n'est jamais transformée : elle est relayée telle quelle."""
        assert route.transform
        started = time.perf_counter()
        try:
            body = await reshape(
                route.transform,
                response.body,
                runner=self.python,
                max_bytes=self.settings.max_upstream_mb * MB,
            )
        except TransformError as exc:
            fields["transform"] = "failed"
            fields["transform_reason"] = exc.reason
            log.warning(
                "transformation en échec",
                extra={"request_id": request_id, "route": route.id, "reason": exc.reason},
            )
            raise
        fields["transform"] = "ok"
        fields["transform_ms"] = round((time.perf_counter() - started) * 1000, 1)
        headers = httpx.Headers({"content-type": "application/json"})
        return UpstreamResponse(response.status, headers, body)

    # ----------------------------------------------------------------------- cache et amont

    async def _outcome(
        self, route: Route, request: UpstreamRequest, request_id: str, fields: dict[str, Any]
    ) -> Outcome:
        """La réponse de l'amont, ou celle du cache. Un seul appel pour des demandes identiques
        simultanées : les autres attendent son résultat (le cache n'est pas encore rempli)."""
        if not route.cache_ttl or not self.cache.ready:
            return await self.upstream.fetch(route, request, request_id, fields)
        key = self._cache_key(route, request)
        hit = await asyncio.to_thread(self.cache.get, route.id, key)
        if hit is not None:
            fields["cache"] = "hit"
            fields["cache_age_s"] = round(hit.age)
            return Outcome(hit.response)
        (outcome, source), leader = await self.flights.run(
            key, lambda: self._fill(route, request, key, request_id, fields)
        )
        fields["cache"] = source if leader else "shared"
        return outcome

    async def _fill(
        self,
        route: Route,
        request: UpstreamRequest,
        key: str,
        request_id: str,
        fields: dict[str, Any],
    ) -> tuple[Outcome, str]:
        """Appelle l'amont et range la réponse dans le cache si elle le mérite."""
        again = await asyncio.to_thread(self.cache.get, route.id, key)  # rempli entre-temps ?
        if again is not None:
            return Outcome(again.response), "hit"
        outcome = await self.upstream.fetch(route, request, request_id, fields)
        if _cacheable(route, outcome):
            assert route.cache_ttl
            await asyncio.to_thread(
                self.cache.put, route.id, key, outcome.response, route.cache_ttl
            )
            if self.cache.over_budget:
                self._sweep_now.set()
        return outcome, "miss"

    def _cache_key(self, route: Route, request: UpstreamRequest) -> str:
        """Tout ce qui rend la réponse différente : route (et sa définition), fournisseur
        d'authentification, méthode, URL amont, corps et en-têtes envoyés. Le jeton lui-même n'y
        entre pas : il change toutes les 30 minutes sans changer la réponse."""
        provider = self.auth.get(route.auth) if route.auth else None
        headers = "\n".join(
            f"{name}:{value}"
            for name, value in sorted(request.headers.items())
            if name != "user-agent"
        )
        return make_key(
            route.id,
            route.fetch_digest,
            provider.config.digest if provider else "",
            request.method,
            request.url,
            request.content or b"",
            headers,
        )

    async def _read_body(self, request: Request) -> bytes:
        limit = self.settings.max_body_mb * MB
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > limit:
            raise GatewayError(413, "body_too_large", "Corps de requête trop volumineux.")
        chunks: list[bytes] = []
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise GatewayError(413, "body_too_large", "Corps de requête trop volumineux.")
            chunks.append(chunk)
        return b"".join(chunks)

    # ------------------------------------------------------------------------------ santé

    def health(self) -> JSONResponse:
        code, body = self.health_report()
        return JSONResponse(body, status_code=code)

    def health_report(self) -> tuple[int, dict[str, Any]]:
        """Compteurs seulement : l'endpoint est public (sonde du conteneur)."""
        snapshot = self.config.snapshot
        degraded = sum(1 for route in snapshot.routes if self.config.missing_secrets(route))
        auth_errors = sum(1 for e in snapshot.errors if e.file.startswith("auth/"))
        client_errors = sum(1 for e in snapshot.errors if e.file.startswith("clients/"))
        # Un consommateur dont la clé manque, est inutilisable ou copie une autre ne peut plus
        # appeler la gateway : signalé ici comme un secret manquant de route.
        unusable = sum(1 for check in self.inbound.checks(snapshot.clients)[1] if check.state != OK)
        cached_routes = sum(1 for route in snapshot.routes if route.cache_ttl and route.upstream)
        file_routes = sum(1 for route in snapshot.routes if route.local_file)
        files_ready = self.files.ready
        # Un fichier déposé dont la dernière version est refusée : sa version précédente (s'il y en
        # a une) reste servie, mais le producteur a un problème à corriger.
        refused_files = sum(1 for status in self.files.status() if status.error is not None)
        # Un fournisseur dont la dernière demande de jeton a échoué : renseigné, sans dégrader
        # (l'amont peut être revenu : on ne le sait qu'à la prochaine requête).
        failing = sum(1 for status in self.auth.status() if status.get("last_error"))
        if not self.config.available:
            status, code = "error", 503
        elif (
            snapshot.errors
            or degraded
            or unusable
            or refused_files
            or (cached_routes and not self.cache.ready)
            or (file_routes and not files_ready)
        ):
            status, code = "degraded", 200
        else:
            status, code = "ok", 200
        body = {
            "status": status,
            "version": __version__,
            "routes": {
                "loaded": len(snapshot.routes),
                "errors": len(snapshot.errors) - auth_errors - client_errors,
                "degraded": degraded,  # routes dont un secret manque
            },
            "auth": {"loaded": len(snapshot.auth), "errors": auth_errors, "failing": failing},
            "clients": {
                "loaded": len(snapshot.clients),
                "errors": client_errors,
                "degraded": unusable,  # consommateurs dont la clé est inutilisable
            },
            "cache": {"routes": cached_routes, "ready": self.cache.ready},
            "files": {"routes": file_routes, "ready": files_ready, "errors": refused_files},
        }
        return code, body


def _cacheable(route: Route, outcome: Outcome) -> bool:
    """Succès : oui. Erreur 4xx/5xx : seulement si la route le demande. Jamais une redirection,
    un 401 (c'est la gateway qui est refusée) ni une réponse partielle."""
    status = outcome.response.status
    if outcome.partial:
        return False
    if 200 <= status < 300:
        return True
    return route.cache_errors and 400 <= status < 600 and status != 401


def _request_id(request: Request) -> str:
    given = request.headers.get("x-request-id", "")
    return given if REQUEST_ID_RE.fullmatch(given) else uuid.uuid4().hex[:16]
