"""Appel de l'API amont : URL sûre, en-têtes en liste blanche, TLS d'entreprise, erreurs claires."""

from __future__ import annotations

import email.utils
import http.cookiejar
import json
import logging
import ssl
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from starlette.datastructures import Headers, QueryParams
from starlette.responses import Response

from . import __version__
from .errors import GatewayError
from .routes import (
    DEFAULT_FORWARD_HEADERS,
    NEVER_FORWARD_HEADERS,
    Route,
    substitute,
    substitute_deep,
)
from .secrets import SecretError, SecretResolver

log = logging.getLogger("apigw.proxy")

CERT_SUFFIXES = {".crt", ".pem", ".cer"}


# ---------------------------------------------------------------------------------- clients HTTP


class _NoCookies(http.cookiejar.CookiePolicy):
    """Refuse tous les cookies : un appel ne doit jamais influencer le suivant."""

    netscape = True
    rfc2965 = False
    hide_cookie2 = False

    def set_ok(self, cookie: Any, request: Any) -> bool:
        return False

    def return_ok(self, cookie: Any, request: Any) -> bool:
        return False

    def domain_return_ok(self, domain: str, request: Any) -> bool:
        return False

    def path_return_ok(self, path: str, request: Any) -> bool:
        return False


def build_ssl_context(certs_dir: Path) -> ssl.SSLContext:
    """Certificats du système + CA d'entreprise du dossier `certs_dir` (.crt, .pem, .cer)."""
    context = ssl.create_default_context()
    loaded: list[str] = []
    if certs_dir.is_dir():
        for path in sorted(certs_dir.iterdir()):
            if path.suffix.lower() not in CERT_SUFFIXES or not path.is_file():
                continue
            try:
                context.load_verify_locations(cafile=str(path))
                loaded.append(path.name)
            except (ssl.SSLError, OSError) as exc:
                log.error("certificat ignoré", extra={"file": path.name, "error": str(exc)})
    log.info("certificats d'entreprise chargés", extra={"files": loaded})
    return context


class HttpClients:
    """Deux clients httpx : vérification TLS normale, ou désactivée (route `verify_ssl: false`)."""

    def __init__(self, certs_dir: Path) -> None:
        self._verified = self._new(build_ssl_context(certs_dir))
        self._unverified = self._new(False)

    @staticmethod
    def _new(verify: ssl.SSLContext | bool) -> httpx.AsyncClient:
        client = httpx.AsyncClient(
            verify=verify,
            follow_redirects=False,
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
        )
        client.cookies.jar.set_policy(_NoCookies())
        return client

    def client(self, verify_ssl: bool = True) -> httpx.AsyncClient:
        return self._verified if verify_ssl else self._unverified

    def for_route(self, route: Route) -> httpx.AsyncClient:
        return self.client(route.verify_ssl)

    async def aclose(self) -> None:
        await self._verified.aclose()
        await self._unverified.aclose()


# --------------------------------------------------------------------------- requête et réponse


def header_value(name: str, value: str) -> str:
    """Refuse une valeur d'en-tête avec saut de ligne (injection d'en-tête, secret mal formé)."""
    if any(char in value for char in "\r\n\x00"):
        raise SecretError(name, "valeur avec saut de ligne (secret mal formé ?)")
    return value


@dataclass
class UpstreamRequest:
    method: str
    url: str
    headers: dict[str, str]
    content: bytes | None = None


@dataclass
class UpstreamResponse:
    status: int
    headers: httpx.Headers
    body: bytes


def build_request(
    route: Route,
    params: dict[str, str],
    secrets: SecretResolver,
    *,
    method: str,
    headers: Headers,
    query: QueryParams,
    body: bytes,
) -> UpstreamRequest:
    """Construit l'appel amont. Les paramètres ont déjà été validés par `clean_params`.

    Ordre voulu : d'abord les {paramètres}, puis les ${secret:…}. Une valeur de paramètre ne peut
    pas contenir `$`, `{` ni `}` : un client ne peut donc pas déclencher la lecture d'un secret.
    """
    assert route.upstream is not None  # une route `local_file` ne passe jamais ici
    url = httpx.URL(secrets.resolve(substitute(route.upstream, params, encode=True), encode=True))
    extra = [(k, v) for k, v in query.multi_items() if k in route.forward_query]
    if extra:
        url = url.copy_merge_params(extra)

    # Liste blanche : seuls ces en-têtes du client passent. Jamais Authorization ni X-API-Key.
    allowed = (DEFAULT_FORWARD_HEADERS | route.forward_headers) - NEVER_FORWARD_HEADERS
    out = {name: value for name, value in headers.items() if name in allowed}
    if not out.get("user-agent"):
        out["user-agent"] = f"apigw/{__version__}"
    for name, value in route.headers.items():  # les en-têtes de la route l'emportent
        out[name.lower()] = header_value(
            f"en-tête {name}", secrets.resolve(substitute(value, params))
        )

    content: bytes | None = None
    if route.upstream_body is not None:
        payload = secrets.resolve(substitute_deep(route.upstream_body, params))
        content = json.dumps(payload, ensure_ascii=False).encode()
        if "content-type" not in {name.lower() for name in route.headers}:
            out["content-type"] = "application/json"
    elif body:
        content = body
    return UpstreamRequest(route.upstream_method or method, str(url), out, content)


async def fetch(
    client: httpx.AsyncClient, request: UpstreamRequest, *, timeout: float, max_bytes: int
) -> UpstreamResponse:
    """Un appel amont. Le délai `timeout` s'applique à chaque phase de cet appel."""
    try:
        async with client.stream(
            request.method,
            request.url,
            headers=request.headers,
            content=request.content,
            timeout=httpx.Timeout(timeout, connect=min(timeout, 10.0)),
        ) as response:
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > max_bytes:
                    raise GatewayError(
                        502,
                        "upstream_too_large",
                        f"La réponse de l'API amont dépasse {max_bytes // (1024 * 1024)} Mo.",
                    )
                chunks.append(chunk)
            return UpstreamResponse(response.status_code, response.headers, b"".join(chunks))
    except httpx.TimeoutException:
        raise GatewayError(
            504, "upstream_timeout", "L'API amont n'a pas répondu à temps."
        ) from None
    except httpx.HTTPError as exc:
        log.warning("appel amont impossible", extra={"error": f"{type(exc).__name__}: {exc}"})
        if "CERTIFICATE_VERIFY_FAILED" in str(exc):
            raise GatewayError(
                502,
                "upstream_tls_error",
                "Certificat de l'API amont refusé (CA d'entreprise absente de certs/ ?).",
            ) from None
        raise GatewayError(502, "upstream_unreachable", "L'API amont est injoignable.") from None


RETRY_AFTER_CAP_S = 86_400.0  # au-delà d'un jour, l'indication ne veut plus rien dire


def retry_after(headers: httpx.Headers, now: float | None = None) -> float | None:
    """`Retry-After` en secondes (nombre ou date HTTP), None s'il est absent ou illisible.
    Vient de l'amont : ne lève jamais d'exception, et borné à un jour."""
    value = headers.get("retry-after", "").strip()
    if not value:
        return None
    if value.isascii() and value.isdecimal():
        return min(float(value), RETRY_AFTER_CAP_S)
    try:
        when = email.utils.parsedate_to_datetime(value)
        seconds = when.timestamp() - (time.time() if now is None else now)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return min(max(0.0, seconds), RETRY_AFTER_CAP_S)


def to_response(upstream: UpstreamResponse, extra: dict[str, str] | None = None) -> Response:
    """Réponse envoyée au client : statut et corps de l'amont. Aucun en-tête de l'amont n'est
    relayé, sauf le type de contenu et, sur 429/503, le délai demandé (`Retry-After`)."""
    if 300 <= upstream.status < 400:
        raise GatewayError(
            502,
            "upstream_redirect",
            f"L'API amont redirige (HTTP {upstream.status}) : corrigez `upstream` dans la route.",
        )
    if upstream.status == 401:
        # Le client n'a pas envoyé ses identifiants à l'amont : c'est la gateway qui est refusée.
        raise GatewayError(
            502, "upstream_unauthorized", "L'API amont a refusé l'authentification de la gateway."
        )
    headers = {}
    if "content-type" in upstream.headers:
        headers["content-type"] = upstream.headers["content-type"]
    wait = retry_after(upstream.headers) if upstream.status in {429, 503} else None
    if wait is not None:
        headers["retry-after"] = str(round(wait))
    return Response(upstream.body, status_code=upstream.status, headers=headers | (extra or {}))
