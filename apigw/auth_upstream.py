"""Authentification de la gateway auprès des API amont (``CONFIG_DIR/auth/*.json``).

Un fournisseur sait produire un *jeton* et le poser dans la requête amont (en-tête ou paramètre
d'URL). Types fournis :

* ``bearer``, ``basic``, ``api_key`` : le jeton se déduit de secrets, relus à chaque requête
  (un secret tourné est donc utilisé immédiatement) ;
* ``token_exchange`` : un appel de connexion (étape 1) donne un jeton, ensuite envoyé à l'API
  (étape 2). Le jeton reste en mémoire et se renouvelle avant son expiration.

Ajouter un type (OAuth2 client_credentials, GitHub App…) : une classe qui hérite de ``Provider``,
une entrée dans ``PROVIDER_TYPES`` et un bloc dans ``schemas/auth.schema.json``.

Le jeton n'est ni loggé, ni renvoyé, ni affiché : il est enregistré dans le masque des logs dès
qu'il est connu, et ``status()`` n'en donne que l'état (présent, expiration, dernière erreur).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from . import __version__
from .debug import describe_request, describe_response
from .errors import GatewayError
from .loaders import AuthConfig
from .logs import masker
from .proxy import HttpClients, UpstreamRequest, fetch, header_value
from .secrets import SecretNotFound, SecretResolver

log = logging.getLogger("apigw.auth")

MAX_TTL_S = 86400.0
MAX_TOKEN_CHARS = 16 * 1024
MAX_TOKEN_RESPONSE_BYTES = 1024 * 1024


@dataclass
class Clock:
    """Horloges injectables : les tests font avancer le temps sans attendre."""

    mono: Callable[[], float] = time.monotonic  # durées (ne recule jamais)
    wall: Callable[[], float] = time.time  # dates affichées


@dataclass(frozen=True)
class Credential:
    token: str = field(repr=False)  # jamais dans un repr, donc jamais dans une trace


class AuthError(GatewayError):
    """Le jeton n'a pas pu être obtenu. Le client reçoit un 502 générique, les logs le détail."""

    def __init__(self, provider: str, reason: str, *, retry_after: float = 5.0) -> None:
        super().__init__(
            502,
            "auth_failed",
            "Authentification auprès de l'API amont impossible. "
            "Transmettez le request_id à l'administrateur.",
        )
        self.provider = provider
        self.reason = reason  # ne contient jamais de secret : seulement des constats
        self.retry_after = retry_after  # délai avant de réessayer, pour ne pas harceler


def dig(data: Any, path: str) -> Any:
    """Notation pointée : ``data.items.0.token``. None si le chemin n'existe pas."""
    for part in path.split("."):
        if isinstance(data, dict) and part in data:
            data = data[part]
        elif isinstance(data, list) and part.isdecimal() and int(part) < len(data):
            data = data[int(part)]
        else:
            return None
    return data


# ------------------------------------------------------------------------------- l'interface


class Provider:
    """Un fournisseur d'authentification chargé. Un nouveau type implémente `credential`."""

    refreshable = False  # un 401 de l'amont peut-il se réparer en redemandant un jeton ?

    def __init__(
        self, config: AuthConfig, secrets: SecretResolver, http: HttpClients, clock: Clock
    ) -> None:
        self.config = config
        self.secrets = secrets
        self.http = http
        self.clock = clock

    @property
    def name(self) -> str:
        return self.config.name

    async def credential(self) -> Credential:
        """Le jeton à utiliser maintenant (le renouvelle s'il le faut)."""
        raise NotImplementedError

    async def rejected(self, credential: Credential) -> Credential | None:
        """L'amont a répondu 401 avec ce jeton. Un jeton de remplacement, ou None."""
        return None

    def status(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": self.config.type,
            "file": self.config.file,
            "refreshable": self.refreshable,
        }

    def apply(self, request: UpstreamRequest, credential: Credential) -> UpstreamRequest:
        """Copie de la requête avec le jeton posé. Il écrase toute valeur déjà présente."""
        injection = self.config.injection
        value = injection.format.replace("{token}", credential.token)
        masker.add(credential.token)  # en service : reste parmi les valeurs les plus récentes
        masker.add(quote(credential.token, safe=""))  # la forme encodée d'un paramètre d'URL
        if injection.kind == "header":
            headers = dict(request.headers)
            headers[injection.name.lower()] = header_value(f"auth {self.name}", value)
            return replace(request, headers=headers)
        url = httpx.URL(request.url).copy_set_param(injection.name, value)
        return replace(request, url=str(url))


# -------------------------------------------------------------------------- jetons statiques


class StaticProvider(Provider):
    """bearer, basic, api_key : le jeton vient directement des secrets, relus à chaque requête."""

    async def credential(self) -> Credential:
        definition = self.config.definition
        match self.config.type:
            case "bearer":
                token = self.secrets.resolve(definition["token"])
            case "api_key":
                token = self.secrets.resolve(definition["key"])
            case _:  # basic
                user = self.secrets.resolve(definition["username"])
                password = self.secrets.resolve(definition["password"])
                token = base64.b64encode(f"{user}:{password}".encode()).decode()
        masker.add(token)
        return Credential(token)


# --------------------------------------------------------------- échange de jeton en 2 étapes

_FETCH_REASONS = {
    "upstream_timeout": "le service de jetons n'a pas répondu à temps",
    "upstream_tls_error": "certificat du service de jetons refusé (CA d'entreprise dans certs/ ?)",
    "upstream_unreachable": "service de jetons injoignable",
    "upstream_too_large": "réponse du service de jetons trop volumineuse",
}


class TokenExchangeProvider(Provider):
    """Échange des secrets contre un jeton, le garde en mémoire et le renouvelle à temps.

    * un verrou : 50 requêtes simultanées sur un jeton absent ou expiré = 1 seul appel ;
    * renouvellement `MARGIN_S` avant l'expiration (au plus la moitié de la durée de vie) ;
    * échec = pause (`retry_after`) avant de redemander, pour ne pas harceler le service ni
      verrouiller un compte avec des identifiants faux ; corriger le secret lève la pause ;
    * modifier un secret de la demande renouvelle le jeton ; modifier le fichier crée un
      nouveau fournisseur (voir `AuthManager.update`).
    """

    refreshable = True
    MARGIN_S = 60.0
    REJECT_GRACE_S = 10.0  # un jeton obtenu depuis moins de 10 s et refusé : inutile d'insister
    PAUSE_REFUSED_S = 60.0  # le service de jetons refuse les identifiants (400, 401, 403)

    def __init__(
        self, config: AuthConfig, secrets: SecretResolver, http: HttpClients, clock: Clock
    ) -> None:
        super().__init__(config, secrets, http, clock)
        self._lock = asyncio.Lock()
        self._credential: Credential | None = None
        self._obtained_at = 0.0  # horloge monotone
        self._refresh_at = 0.0
        self._expires_at = 0.0
        self._fingerprint: str | None = None  # empreinte des secrets utilisés pour ce jeton
        self._pause_until = 0.0
        self._pause_error: tuple[str, float] | None = None  # (raison, durée de la pause)
        self._pause_fingerprint: str | None = None
        self._last_error: str | None = None
        self._last_refresh: float | None = None  # horloge murale
        self._refreshes = 0

    # ---------------------------------------------------------------------------- jeton

    async def credential(self) -> Credential:
        current = self._usable()
        if current is not None:
            return current
        async with self._lock:
            return self._usable() or await self._refresh()

    async def rejected(self, credential: Credential) -> Credential | None:
        async with self._lock:
            current = self._credential
            if current is not None and current.token == credential.token:
                if self.clock.mono() - self._obtained_at < self.REJECT_GRACE_S:
                    return None  # jeton tout neuf refusé : le problème n'est pas l'expiration
                self._credential = None
                log.warning(
                    "jeton refusé par l'API amont : renouvellement", extra={"auth": self.name}
                )
            # Si un autre appel l'a déjà remplacé, on reprend le sien : un seul renouvellement.
            return self._usable() or await self._refresh()

    def _usable(self) -> Credential | None:
        """Le jeton en mémoire s'il est encore bon : non expiré, secrets inchangés."""
        if self._credential is None or self.clock.mono() >= self._refresh_at:
            return None
        fingerprint = self._secrets_fingerprint()
        if fingerprint is not None and self._fingerprint not in (None, fingerprint):
            log.info("secret modifié : jeton oublié", extra={"auth": self.name})
            self._credential = None
            return None
        return self._credential

    async def _refresh(self) -> Credential:
        """Appelé sous verrou. Met à jour l'état seulement si l'échange réussit."""
        now = self.clock.mono()
        fingerprint = self._secrets_fingerprint()
        if self._pause_error and now < self._pause_until and fingerprint == self._pause_fingerprint:
            reason, pause = self._pause_error  # on ne rappelle pas le service avant la fin
            raise AuthError(self.name, reason, retry_after=pause)
        try:
            token, ttl = await self._exchange()
        except AuthError as exc:
            self._pause_error = (exc.reason, exc.retry_after)
            self._pause_until = now + exc.retry_after
            self._pause_fingerprint = fingerprint
            self._last_error = exc.reason
            log.error("échec d'obtention du jeton", extra={"auth": self.name, "reason": exc.reason})
            raise
        margin = min(self.MARGIN_S, ttl / 2)
        now = self.clock.mono()
        self._credential = Credential(token)
        self._obtained_at = now
        self._refresh_at = now + ttl - margin
        self._expires_at = now + ttl
        self._fingerprint = fingerprint
        self._pause_error = None
        self._last_error = None
        self._last_refresh = self.clock.wall()
        self._refreshes += 1
        masker.add(token)
        masker.add(quote(token, safe=""))
        log.info("jeton obtenu", extra={"auth": self.name, "expires_in": round(ttl)})
        return self._credential

    def _secrets_fingerprint(self) -> str | None:
        """Empreinte des secrets de la demande ; None si l'un d'eux manque en ce moment (on ne
        casse alors rien : le jeton en mémoire reste utilisable jusqu'à son expiration)."""
        digest = hashlib.sha256()
        for name in sorted(self.config.secrets):
            try:
                digest.update(f"{name}={self.secrets.get(name)}\0".encode())
            except SecretNotFound:
                return None
        return digest.hexdigest()

    # --------------------------------------------------------------------- l'échange lui-même

    async def _exchange(self) -> tuple[str, float]:
        """Étape 1 : la demande de jeton. Renvoie (jeton, durée de vie en secondes)."""
        definition = self.config.definition
        spec = definition["token_request"]
        request = self._token_request(spec)
        debug = bool(definition.get("debug"))
        if debug:
            log.info(
                "debug : demande de jeton", extra={"auth": self.name} | describe_request(request)
            )
        try:
            response = await fetch(
                self.http.client(spec.get("verify_ssl", True)),
                request,
                timeout=float(spec.get("timeout", 15)),
                max_bytes=MAX_TOKEN_RESPONSE_BYTES,
            )
        except GatewayError as exc:
            raise AuthError(self.name, _FETCH_REASONS.get(exc.code, "appel impossible")) from None
        if debug:
            log.info(
                "debug : réponse du service de jetons",
                extra={"auth": self.name, "response": describe_response(response)},
            )
        if not 200 <= response.status < 300:
            refused = response.status in {400, 401, 403}
            reason = f"le service de jetons répond HTTP {response.status}" + (
                " (identifiants refusés ?)" if refused else ""
            )
            raise AuthError(self.name, reason, retry_after=self.PAUSE_REFUSED_S if refused else 5.0)
        try:
            payload = json.loads(response.body)
        except ValueError:
            raise AuthError(
                self.name, "réponse du service de jetons illisible (JSON attendu)"
            ) from None
        return self._extract(payload, definition)

    def _token_request(self, spec: Mapping[str, Any]) -> UpstreamRequest:
        resolve = self.secrets.resolve
        headers = {
            name.lower(): header_value(f"token_request {name}", resolve(value))
            for name, value in spec.get("headers", {}).items()
        }
        headers.setdefault("accept", "application/json")
        headers.setdefault("user-agent", f"apigw/{__version__}")
        content: bytes | None = None
        if "body" in spec:
            content = json.dumps(resolve(spec["body"]), ensure_ascii=False).encode()
            headers.setdefault("content-type", "application/json")
        elif "form" in spec:
            content = urlencode(resolve(spec["form"])).encode()
            headers.setdefault("content-type", "application/x-www-form-urlencoded")
        url = resolve(spec["url"], encode=True)
        return UpstreamRequest(spec.get("method", "POST"), url, headers, content)

    def _extract(self, payload: Any, definition: Mapping[str, Any]) -> tuple[str, float]:
        path = definition["token_path"]
        found = dig(payload, path)
        if isinstance(found, bool) or not isinstance(found, str | int):
            raise AuthError(self.name, f"jeton introuvable à l'emplacement '{path}' de la réponse")
        token = str(found)
        if not token.strip() or len(token) > MAX_TOKEN_CHARS or any(c in token for c in "\r\n\x00"):
            raise AuthError(self.name, f"le jeton à '{path}' est vide, trop long ou mal formé")
        ttl = float(definition.get("default_ttl", 1800))
        if "expires_in_path" in definition:
            given = dig(payload, definition["expires_in_path"])
            if isinstance(given, str) and given.isdecimal():
                given = int(given)
            if isinstance(given, int | float) and not isinstance(given, bool) and given > 0:
                ttl = float(given)
            else:
                log.warning(
                    "durée de vie absente ou invalide : default_ttl utilisé",
                    extra={"auth": self.name, "path": definition["expires_in_path"]},
                )
        return token, min(ttl, MAX_TTL_S)

    # ------------------------------------------------------------------------------- état

    def status(self) -> dict[str, Any]:
        """L'état du jeton, jamais sa valeur."""
        now = self.clock.mono()
        present = self._credential is not None and now < self._expires_at
        info = super().status() | {
            "token_present": present,
            "refreshes": self._refreshes,
            "last_error": self._last_error,
        }
        if present:
            info["expires_at"] = _iso(self.clock.wall() + (self._expires_at - now))
        if self._last_refresh is not None:
            info["last_refresh"] = _iso(self._last_refresh)
        if self._pause_error is not None and now < self._pause_until:
            info["retry_in"] = round(self._pause_until - now)
        return info


def _iso(timestamp: float) -> str:
    stamp = datetime.fromtimestamp(timestamp, UTC).isoformat(timespec="seconds")
    return stamp.replace("+00:00", "Z")


# ------------------------------------------------------------------------------ le gestionnaire

PROVIDER_TYPES: dict[str, type[Provider]] = {
    "bearer": StaticProvider,
    "basic": StaticProvider,
    "api_key": StaticProvider,
    "token_exchange": TokenExchangeProvider,
}


class AuthManager:
    """Les fournisseurs en service. Suit la configuration rechargée à chaud."""

    def __init__(self, secrets: SecretResolver, http: HttpClients, clock: Clock | None = None):
        self.secrets = secrets
        self.http = http
        self.clock = clock or Clock()
        self._providers: dict[str, Provider] = {}

    def update(self, configs: Mapping[str, AuthConfig]) -> None:
        """Fournisseur inchangé : on le garde, et son jeton avec. Fichier modifié : nouveau
        fournisseur, donc jeton oublié. Fichier supprimé : fournisseur retiré."""
        fresh: dict[str, Provider] = {}
        for name, config in configs.items():
            old = self._providers.get(name)
            if old is not None and old.config == config:
                fresh[name] = old
                continue
            fresh[name] = PROVIDER_TYPES[config.type](config, self.secrets, self.http, self.clock)
            if old is not None:
                log.info(
                    "fournisseur d'authentification modifié : jeton oublié", extra={"auth": name}
                )
        self._providers = fresh

    def get(self, name: str) -> Provider | None:
        return self._providers.get(name)

    def status(self) -> list[dict[str, Any]]:
        return [self._providers[name].status() for name in sorted(self._providers)]
