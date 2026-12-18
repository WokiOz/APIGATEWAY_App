"""Erreurs renvoyées au client : un statut, un code stable et un message sans secret."""

from __future__ import annotations

from starlette.responses import JSONResponse


class GatewayError(Exception):
    """Erreur "métier" de la gateway. Le message est destiné au client : rien de sensible dedans."""

    def __init__(
        self, status: int, code: str, message: str, headers: dict[str, str] | None = None
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.headers = headers or {}

    def response(self, request_id: str) -> JSONResponse:
        body = {"error": self.code, "message": self.message, "request_id": request_id}
        return JSONResponse(body, status_code=self.status, headers=self.headers)


def method_not_allowed(allowed: frozenset[str] | set[str]) -> GatewayError:
    """405 avec l'en-tête `Allow` (les méthodes acceptées sur ce chemin)."""
    return GatewayError(
        405,
        "method_not_allowed",
        "Méthode non autorisée sur cette route.",
        {"Allow": ", ".join(sorted(allowed))},
    )
