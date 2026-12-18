"""Contrôle des appels entrants.

* Un consommateur = un fichier ``config/clients/<nom>.json`` : sa clé (``${secret:NOM}``, relue à
  chaque appel : la changer ne demande aucun redémarrage) et les chemins qu'il peut appeler.
* Il présente sa clé dans l'en-tête ``X-API-Key`` : 401 si elle manque ou ne correspond à aucun
  consommateur (même réponse dans les deux cas, rien n'indique laquelle est en cause), 403 si elle
  est valide mais que le chemin n'est pas dans sa liste.
* Une route ``"public": true`` n'exige rien. Toute autre route, et tout chemin inconnu, exige une
  clé : sans elle, on ne peut pas deviner quelles routes existent.
* ``/_admin/*`` a sa propre clé, le secret ``ADMIN_KEY`` : aucune clé de consommateur n'y donne
  accès, et la clé d'administration n'ouvre aucune route.

Comparaison en temps constant : on compare des empreintes SHA-256 (de longueur fixe, donc la
longueur de la clé ne fuit pas non plus) avec ``hmac.compare_digest``, et on les compare *toutes* :
le temps de réponse ne dépend ni du consommateur trouvé ni du contenu de la clé présentée.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass

from starlette.requests import Request

from .errors import GatewayError
from .loaders import ClientConfig
from .secrets import SecretError, SecretResolver

log = logging.getLogger("apigw.auth")

API_KEY_HEADER = "x-api-key"
ADMIN_KEY_HEADER = "x-admin-key"
ADMIN_SECRET = "ADMIN_KEY"  # le secret qui contient la clé d'administration
ADMIN_REALM = 'Basic realm="apigw admin", charset="UTF-8"'  # le navigateur demande le mot de passe
# Une clé utilisable : 16 à 256 caractères ASCII imprimables, sans espace. C'est ce qu'un en-tête
# HTTP transporte sans ambiguïté ; une clé plus courte se devine, une espace en bout de fichier
# secret (faute classique) ne passerait jamais l'en-tête.
KEY_RE = re.compile(r"[\x21-\x7e]{16,256}")
KEY_RULE = "16 à 256 caractères ASCII imprimables, sans espace"

OK = "ok"
MISSING = "missing"  # le secret n'existe pas (ou est vide, illisible…)
INVALID = "invalid"  # la clé ne respecte pas KEY_RE
DUPLICATE = "duplicate"  # même clé qu'un autre consommateur (ou que l'administration)


class Denied(GatewayError):
    """Appel refusé : 401 (clé absente ou invalide) ou 403 (chemin non autorisé).

    `reason` ne va que dans les logs ; le client reçoit le même message dans tous les cas 401."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        reason: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(status, code, message, headers)
        self.reason = reason


@dataclass(frozen=True)
class KeyCheck:
    """L'état de la clé d'un consommateur (ou de l'administration). Jamais la clé elle-même :
    seulement son empreinte, qui ne sert qu'à la comparaison."""

    name: str
    state: str  # OK, MISSING, INVALID ou DUPLICATE
    digest: bytes | None = None  # présente seulement si la clé est utilisable
    detail: str = ""  # DUPLICATE : de qui elle est la copie


def _digest(value: str) -> bytes:
    # UTF-8 : deux chaînes différentes ont toujours deux empreintes différentes (un encodage qui
    # « remplace » les caractères inconnus par « ? » confondrait « € » avec une clé faite de « ? »).
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).digest()


class InboundAuth:
    """Vérifie les clés. Les consommateurs viennent de la configuration en cours (``snapshot``) :
    celle qu'une requête a commencé à utiliser est celle qui l'autorise."""

    def __init__(self, secrets: SecretResolver) -> None:
        self._secrets = secrets
        self._reported: frozenset[tuple[str, str]] = frozenset()

    # ---------------------------------------------------------------------- lecture des clés

    def _read(self, secret: str) -> tuple[str, bytes | None]:
        """(état, empreinte) de la clé stockée dans ce secret."""
        try:
            value = self._secrets.get(secret)
        except SecretError:
            return MISSING, None
        if not KEY_RE.fullmatch(value):
            return INVALID, None
        return OK, _digest(value)

    def checks(self, clients: Mapping[str, ClientConfig]) -> tuple[KeyCheck, list[KeyCheck]]:
        """L'état de la clé d'administration, puis celui de chaque consommateur (dans l'ordre de
        leur fichier). Deux consommateurs qui partagent une clé — ou un consommateur qui a celle
        de l'administration — seraient confondus : le premier la garde, les autres sont refusés."""
        state, digest = self._read(ADMIN_SECRET)
        admin = KeyCheck("admin", state, digest)
        taken: dict[bytes, str] = {digest: "de l'administration"} if digest else {}
        found: list[KeyCheck] = []
        for client in clients.values():
            state, digest = self._read(client.key_secret)
            detail = ""
            if digest is not None:
                if digest in taken:
                    state, detail, digest = DUPLICATE, taken[digest], None
                else:
                    taken[digest] = f"du consommateur '{client.name}'"
            found.append(KeyCheck(client.name, state, digest, detail))
        return admin, found

    # ----------------------------------------------------------------- appels des consommateurs

    def authenticate(self, request: Request, clients: Mapping[str, ClientConfig]) -> ClientConfig:
        """Le consommateur qui présente cette clé, ou 401."""
        values = request.headers.getlist(API_KEY_HEADER)
        if len(values) > 1:  # plusieurs en-têtes : on ne devine pas lequel compte
            raise _unauthorized("invalid_key")
        presented = values[0].strip() if values else ""
        if not presented:
            raise _unauthorized("missing_key")
        wanted = _digest(presented)
        owner: str | None = None
        for check in self.checks(clients)[1]:
            # Toutes les empreintes sont comparées, la bonne comprise : pas de sortie anticipée.
            if check.digest is not None and hmac.compare_digest(check.digest, wanted):
                owner = owner or check.name
        if owner is None:
            raise _unauthorized("invalid_key")
        return clients[owner]

    def authorize(self, client: ClientConfig, path: str) -> None:
        """403 si le chemin n'est pas dans la liste de ce consommateur."""
        if not client.allows(path):
            raise Denied(
                403,
                "forbidden",
                "Cette clé n'est pas autorisée sur cette route.",
                "route_not_allowed",
            )

    # ---------------------------------------------------------------- administration (/_admin)

    def authenticate_admin(self, request: Request) -> None:
        """401 sans la clé d'administration, en en-tête ``X-Admin-Key`` ou (pour un navigateur)
        comme mot de passe d'une authentification HTTP Basic (l'identifiant est libre)."""
        _, digest = self._read(ADMIN_SECRET)
        presented = _admin_credential(request)
        if digest is None:
            reason = "admin_disabled"  # pas de clé utilisable : /_admin est fermé à tous
        elif presented is None:
            reason = "missing_key"
        elif hmac.compare_digest(digest, _digest(presented)):
            return
        else:
            reason = "invalid_key"
        raise Denied(
            401,
            "unauthorized",
            "Clé d'administration manquante ou invalide.",
            reason,
            {"WWW-Authenticate": ADMIN_REALM},
        )

    # --------------------------------------------------------------------------- signalement

    def report(self, clients: Mapping[str, ClientConfig]) -> None:
        """Signale (une fois par problème) les clés inutilisables. Ni la clé ni son empreinte n'y
        figurent. Appelé à chaque rechargement : un problème corrigé puis revenu est resignalé."""
        admin, checks = self.checks(clients)
        found: list[tuple[tuple[str, str], int, str, dict[str, object]]] = []
        if admin.state == MISSING:
            found.append(
                (
                    ("_admin", MISSING),
                    logging.WARNING,
                    "clé d'administration absente : /_admin reste fermé",
                    {"secret": ADMIN_SECRET, "searched": self._searched(ADMIN_SECRET)},
                )
            )
        elif admin.state == INVALID:
            found.append(
                (
                    ("_admin", INVALID),
                    logging.ERROR,
                    f"clé d'administration inutilisable ({KEY_RULE}) : /_admin reste fermé",
                    {"secret": ADMIN_SECRET},
                )
            )
        for check in checks:
            secret = clients[check.name].key_secret
            who: dict[str, object] = {"client": check.name, "secret": secret}
            if check.state == MISSING:
                message = "clé introuvable : ce consommateur ne peut pas s'authentifier"
                who["searched"] = self._searched(secret)
            elif check.state == INVALID:
                message = (
                    f"clé inutilisable ({KEY_RULE}) : ce consommateur ne peut pas s'authentifier"
                )
            elif check.state == DUPLICATE:
                message = "clé identique à une autre : ce consommateur est refusé"
                who["same_as"] = check.detail
            else:
                continue
            found.append(((check.name, check.state), logging.ERROR, message, who))
        for key, level, message, extra in found:
            if key not in self._reported:
                log.log(level, message, extra=extra)
        self._reported = frozenset(key for key, *_ in found)

    def _searched(self, secret: str) -> list[str]:
        return [provider.describe(secret) for provider in self._secrets.providers]


def _unauthorized(reason: str) -> Denied:
    return Denied(
        401,
        "unauthorized",
        "Clé d'API manquante ou invalide.",
        reason,
        {"WWW-Authenticate": 'ApiKey realm="apigw"'},
    )


def _admin_credential(request: Request) -> str | None:
    """La clé présentée à l'administration : ``X-Admin-Key``, sinon le mot de passe du Basic."""
    given = request.headers.getlist(ADMIN_KEY_HEADER)
    if given:
        return given[0].strip() if len(given) == 1 and given[0].strip() else None
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        decoded = base64.b64decode(token.strip(), validate=True).decode("utf-8")
    except (binascii.Error, ValueError):  # ValueError : UnicodeDecodeError
        return None
    _, colon, password = decoded.partition(":")
    return password if colon and password else None
