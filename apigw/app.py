"""Assemblage de l'application Starlette : /health + une route "attrape-tout" vers la gateway."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager

from starlette.applications import Starlette
from starlette.convertors import Convertor, register_url_convertor
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from .gateway import Gateway
from .secrets import SecretProvider
from .settings import Settings

HTTP_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]


class _AnyPath(Convertor[str]):
    """Comme `path`, mais `.` accepte aussi les sauts de ligne : tout chemin arrive jusqu'à nous."""

    regex = r"(?s:.*)"

    def convert(self, value: str) -> str:
        return str(value)

    def to_string(self, value: str) -> str:
        return str(value)


register_url_convertor("anypath", _AnyPath())


def create_app(
    settings: Settings | None = None,
    *,
    watch: bool = True,
    secret_providers: Sequence[SecretProvider] | None = None,
) -> Starlette:
    """`watch=False` désactive la surveillance des dossiers (utile dans les tests).

    `secret_providers` remplace la chaîne par défaut (fichier puis variable d'environnement) :
    c'est ici qu'on branche un coffre-fort.
    """
    gateway = Gateway(settings or Settings.from_env(), secret_providers)

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        await gateway.start(watch=watch)
        try:
            yield
        finally:
            await gateway.stop()

    async def health(_request: Request) -> Response:
        return gateway.health()

    async def catch_all(request: Request) -> Response:
        return await gateway.handle(request)

    app = Starlette(
        routes=[
            Route("/health", health, methods=["GET"]),
            Route("/{path:anypath}", catch_all, methods=HTTP_METHODS),
        ],
        lifespan=lifespan,
    )
    app.state.gateway = gateway
    return app
