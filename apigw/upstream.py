"""L'appel vers l'API amont, de « la requête est prête » à « on a la réponse ».

Pour chaque appel : jeton du fournisseur d'authentification, envoi, un renouvellement du jeton
sur 401, nouvelles tentatives avec délai croissant sur 429/502/503/504 (méthodes rejouables
seulement), avertissement quand la limite de débit amont approche. Une route paginée répète ce
cycle page après page et rend une réponse unique.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from .auth_upstream import AuthManager, Provider
from .debug import describe_request, describe_response
from .errors import GatewayError
from .loaders import IDEMPOTENT
from .pagination import paginate
from .proxy import HttpClients, UpstreamRequest, UpstreamResponse, fetch, retry_after
from .ratelimit import RateLimitWatcher
from .routes import Route

log = logging.getLogger("apigw.upstream")

DEFAULT_RETRIES = 2
RETRY_STATUSES = frozenset({429, 502, 503, 504})
RETRY_BASE_S = 0.5  # 0,5 s, 1 s, 2 s, 4 s, 8 s : le délai double (5 tentatives au plus)
RETRY_AFTER_MAX_S = 30.0  # un Retry-After plus long : on rend l'erreur au lieu de faire attendre


@dataclass
class Outcome:
    """Ce qu'on a obtenu de l'amont pour une requête du client."""

    response: UpstreamResponse
    partial: bool = False  # pagination interrompue, données partielles (on_partial: header)


class Upstream:
    def __init__(
        self,
        http: HttpClients,
        auth: AuthManager,
        *,
        max_bytes: int,
        sleep: Callable[[float], Any] = asyncio.sleep,
    ) -> None:
        self.http = http
        self.auth = auth
        self.max_bytes = max_bytes
        self.sleep = sleep  # remplaçable : les tests n'attendent pas vraiment
        self.rate_limits = RateLimitWatcher()

    def provider(self, route: Route) -> Provider | None:
        if not route.auth:
            return None
        provider = self.auth.get(route.auth)
        if provider is None:  # quelques ms après l'ajout d'un fournisseur, le temps du rechargement
            raise GatewayError(
                503,
                "auth_unavailable",
                "Fournisseur d'authentification en cours de chargement : réessayez.",
                {"Retry-After": "1"},
            )
        return provider

    # ------------------------------------------------------------------------------- l'appel

    async def fetch(
        self, route: Route, request: UpstreamRequest, request_id: str, fields: dict[str, Any]
    ) -> Outcome:
        provider = self.provider(route)
        if provider:
            fields["auth"] = provider.name

        async def one(page: UpstreamRequest) -> UpstreamResponse:
            return await self._with_retries(route, provider, page, request_id, fields)

        spec = route.pagination
        if spec is None:
            return Outcome(await one(request))
        paged = await paginate(spec, request, one, max_bytes=self.max_bytes)
        if paged.items is None:  # la première page n'est pas un succès : relayée telle quelle
            return Outcome(paged.first)
        fields["pages"] = paged.pages
        merged = aggregate(paged.items)
        if paged.problem is None:
            return Outcome(merged)
        log.warning(
            "pagination interrompue",
            extra={"route": route.id, "request_id": request_id, "reason": paged.problem},
        )
        fields["partial"] = paged.problem
        if spec.on_partial == "header":
            return Outcome(merged, partial=True)
        raise GatewayError(
            502,
            "pagination_incomplete",
            "Pagination interrompue : la liste est incomplète. "
            "Transmettez le request_id à l'administrateur.",
        )

    async def _with_retries(
        self,
        route: Route,
        provider: Provider | None,
        request: UpstreamRequest,
        request_id: str,
        fields: dict[str, Any],
    ) -> UpstreamResponse:
        allowed = route.retries if route.retries is not None else DEFAULT_RETRIES
        allowed = allowed if request.method in IDEMPOTENT else 0
        attempt = 0
        while True:
            try:
                response = await self._attempt(route, provider, request, request_id, fields)
            except GatewayError as exc:
                # Connexion impossible : la requête n'est pas partie, on peut réessayer. Un délai
                # dépassé ou un certificat refusé ne s'arrangeront pas en insistant.
                if exc.code != "upstream_unreachable" or attempt >= allowed:
                    raise
                delay = RETRY_BASE_S * 2**attempt
                why = exc.code
            else:
                if response.status not in RETRY_STATUSES or attempt >= allowed:
                    return response
                asked = retry_after(response.headers)
                if asked is not None and asked > RETRY_AFTER_MAX_S:
                    return response  # l'amont demande d'attendre trop : le client décidera
                delay = max(RETRY_BASE_S * 2**attempt, asked or 0.0)
                why = f"HTTP {response.status}"
            attempt += 1
            fields["retries"] = attempt
            log.info(
                "nouvelle tentative vers l'amont",
                extra={
                    "route": route.id,
                    "request_id": request_id,
                    "attempt": attempt + 1,
                    "reason": why,
                    "wait_s": round(delay, 2),
                },
            )
            await self.sleep(delay)

    async def _attempt(
        self,
        route: Route,
        provider: Provider | None,
        request: UpstreamRequest,
        request_id: str,
        fields: dict[str, Any],
    ) -> UpstreamResponse:
        """Un envoi, avec le jeton ; sur 401, un renouvellement du jeton et un seul renvoi."""
        if provider is None:
            return await self._send(route, request, request_id)
        credential = await provider.credential()
        response = await self._send(route, provider.apply(request, credential), request_id)
        if response.status == 401 and provider.refreshable:
            fresh = await provider.rejected(credential)
            if fresh is not None:
                fields["auth_retry"] = True
                response = await self._send(route, provider.apply(request, fresh), request_id)
        return response

    async def _send(
        self, route: Route, request: UpstreamRequest, request_id: str
    ) -> UpstreamResponse:
        if route.debug:
            log.info(
                "debug : appel amont",
                extra={"request_id": request_id, "route": route.id} | describe_request(request),
            )
        response = await fetch(
            self.http.for_route(route), request, timeout=route.timeout, max_bytes=self.max_bytes
        )
        if route.debug:
            log.info(
                "debug : réponse amont",
                extra={"request_id": request_id, "route": route.id}
                | {"response": describe_response(response)},
            )
        self.rate_limits.observe(route.id, response.headers)
        return response


def aggregate(items: list[Any]) -> UpstreamResponse:
    """La réponse unique d'une route paginée : un tableau JSON de tous les éléments."""
    body = json.dumps(items, ensure_ascii=False, separators=(",", ":")).encode()
    return UpstreamResponse(200, httpx.Headers({"content-type": "application/json"}), body)
