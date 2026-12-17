"""Contrôle des appels entrants.

Lot 1 : aucune clé client n'existe encore, donc tout est refusé sauf les routes déclarées
``"public": true`` (fermé par défaut). Les clés ``X-API-Key`` par consommateur arrivent au Lot 7.
"""

from __future__ import annotations

from starlette.requests import Request

from .errors import GatewayError


class InboundAuth:
    def authenticate(self, request: Request) -> None:
        raise GatewayError(401, "unauthorized", "Clé d'API manquante ou invalide.")
