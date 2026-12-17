"""Le cœur : le chemin suivi par chaque requête, de l'arrivée à la réponse."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
import uuid
from collections.abc import Sequence
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import __version__
from .auth_inbound import InboundAuth
from .auth_upstream import AuthError, AuthManager
from .config import ConfigManager
from .debug import describe_request, describe_response
from .errors import GatewayError
from .proxy import HttpClients, UpstreamRequest, UpstreamResponse, build_request, fetch, to_response
from .routes import Route, clean_params
from .secrets import (
    EnvSecrets,
    FileSecrets,
    SecretError,
    SecretNotFound,
    SecretProvider,
    SecretResolver,
)
from .settings import Settings
from .watcher import watch_loop

log = logging.getLogger("apigw.gateway")

REQUEST_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
BODY_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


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
        self.config = ConfigManager(settings.config_dir, self.secrets)
        self.inbound = InboundAuth()
        self.http = HttpClients(settings.certs_dir)
        self.auth = AuthManager(self.secrets, self.http)
        self._reload_lock = asyncio.Lock()
        self._watch_task: asyncio.Task[None] | None = None

    # ------------------------------------------------------------------------ cycle de vie

    async def start(self, *, watch: bool = True) -> None:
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
        if self._watch_task:
            self._watch_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._watch_task
        await self.http.aclose()

    async def reload(self) -> None:
        """Recharge la configuration (un seul rechargement à la fois, hors de la boucle)."""
        async with self._reload_lock:
            try:
                snapshot = await asyncio.to_thread(self.config.reload)
                self.auth.update(
                    snapshot.auth
                )  # sans await : aucune requête n'intervient entre deux
            except Exception:
                log.exception("échec du rechargement de la configuration")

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
        match = self.config.snapshot.routes.match(method, request.scope["path"])
        route = match.route

        # Fermé par défaut : sans clé valide, même une route inconnue répond 401 (pas
        # d'énumération des routes). Seules les routes "public": true échappent au contrôle.
        if route is None and match.open_path:
            raise _method_not_allowed(match.allowed)
        if route is None or not route.public:
            self.inbound.authenticate(request)
        if route is None:
            if match.allowed:
                raise _method_not_allowed(match.allowed)
            raise GatewayError(404, "not_found", "Route inconnue.")

        fields["route"] = route.id
        provider = None
        if route.auth:
            provider = self.auth.get(route.auth)
            if (
                provider is None
            ):  # quelques ms après l'ajout d'un fournisseur, le temps du rechargement
                raise GatewayError(
                    503,
                    "auth_unavailable",
                    "Fournisseur d'authentification en cours de chargement : réessayez.",
                    {"Retry-After": "1"},
                )
            fields["auth"] = provider.name

        params = clean_params(match.params)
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
        credential = await provider.credential() if provider else None
        upstream = await self._call(
            route,
            provider.apply(prepared, credential) if provider and credential else prepared,
            request_id,
        )
        if upstream.status == 401 and provider and credential and provider.refreshable:
            # Jeton refusé (expiré, révoqué) : un seul renouvellement, une seule nouvelle tentative.
            fresh = await provider.rejected(credential)
            if fresh is not None:
                fields["auth_retry"] = True
                upstream = await self._call(route, provider.apply(prepared, fresh), request_id)
        fields["upstream_status"] = upstream.status
        if not route.verify_ssl:
            fields["verify_ssl"] = False
        return to_response(upstream)

    async def _call(
        self, route: Route, request: UpstreamRequest, request_id: str
    ) -> UpstreamResponse:
        """Un appel à l'API amont, avec les logs du mode debug de la route."""
        if route.debug:
            log.info(
                "debug : appel amont",
                extra={"request_id": request_id, "route": route.id} | describe_request(request),
            )
        upstream = await fetch(
            self.http.for_route(route),
            request,
            timeout=route.timeout,
            max_bytes=self.settings.max_upstream_mb * 1024 * 1024,
        )
        if route.debug:
            log.info(
                "debug : réponse amont",
                extra={"request_id": request_id, "route": route.id}
                | {"response": describe_response(upstream)},
            )
        return upstream

    async def _read_body(self, request: Request) -> bytes:
        limit = self.settings.max_body_mb * 1024 * 1024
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
        """Compteurs seulement : l'endpoint est public (sonde du conteneur)."""
        snapshot = self.config.snapshot
        degraded = sum(1 for route in snapshot.routes if self.config.missing_secrets(route))
        auth_errors = sum(1 for e in snapshot.errors if e.file.startswith("auth/"))
        if not self.config.available:
            status, code = "error", 503
        elif snapshot.errors or degraded:
            status, code = "degraded", 200
        else:
            status, code = "ok", 200
        body = {
            "status": status,
            "version": __version__,
            "routes": {
                "loaded": len(snapshot.routes),
                "errors": len(snapshot.errors) - auth_errors,
                "degraded": degraded,  # routes dont un secret manque
            },
            "auth": {"loaded": len(snapshot.auth), "errors": auth_errors},
        }
        return JSONResponse(body, status_code=code)


def _method_not_allowed(allowed: frozenset[str]) -> GatewayError:
    return GatewayError(
        405,
        "method_not_allowed",
        "Méthode non autorisée sur cette route.",
        {"Allow": ", ".join(sorted(allowed))},
    )


def _request_id(request: Request) -> str:
    given = request.headers.get("x-request-id", "")
    return given if REQUEST_ID_RE.fullmatch(given) else uuid.uuid4().hex[:16]
