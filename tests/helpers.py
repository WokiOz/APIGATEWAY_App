"""Outils de test : un environnement de dossiers temporaires et une gateway en mémoire."""

import json
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx

from apigw.app import create_app
from apigw.gateway import Gateway
from apigw.logs import JsonFormatter
from apigw.settings import Settings


def logged(caplog) -> str:
    """Tout ce qui aurait été écrit sur la sortie standard, une fois formaté en JSON."""
    formatter = JsonFormatter()
    return "\n".join(formatter.format(record) for record in caplog.records)


class Env:
    """Dossiers d'une instance de test : config/routes, certs."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.config = root / "config"
        self.certs = root / "certs"
        self.secrets = root / "secrets"
        self.cache = root / "cache"
        (self.config / "routes").mkdir(parents=True)
        self.certs.mkdir()
        self.secrets.mkdir()

    def settings(self, **overrides) -> Settings:
        values = {
            "config_dir": self.config,
            "certs_dir": self.certs,
            "secrets_dir": self.secrets,
            "cache_dir": self.cache,
            **overrides,
        }
        return Settings(**values)

    def secret(self, name: str, value: str) -> Path:
        path = self.secrets / name
        path.write_text(value, encoding="utf-8")
        return path

    def raw(self, rel: str, text: str) -> Path:
        path = self.config / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def auth(self, name: str, **fields) -> Path:
        """Écrit auth/<name>.json : un fournisseur de ce nom. Une valeur None retire le champ."""
        doc = {key: value for key, value in {"name": name, **fields}.items() if value is not None}
        return self.raw(f"auth/{name}.json", json.dumps(doc))

    def route(self, name: str, **fields) -> Path:
        """Écrit routes/<name>.json. Une valeur None retire le champ. Publique par défaut."""
        doc = {
            "path": f"/{name}",
            "upstream": f"https://up.test/{name}",
            "public": True,
            **fields,
        }
        doc = {key: value for key, value in doc.items() if value is not None}
        return self.raw(f"routes/{name}.json", json.dumps(doc))


@dataclass
class Running:
    client: httpx.AsyncClient
    gateway: Gateway
    sleeps: list[float]  # les attentes entre deux tentatives, que les tests ne subissent pas


@asynccontextmanager
async def running(env: Env, *, watch: bool = False, secret_providers=None, **settings):
    """Démarre la gateway (lifespan compris) et fournit un client HTTP branché dessus."""
    app = create_app(env.settings(**settings), watch=watch, secret_providers=secret_providers)
    sleeps: list[float] = []

    async def no_wait(seconds: float) -> None:
        sleeps.append(seconds)

    async with app.router.lifespan_context(app):
        app.state.gateway.upstream.sleep = no_wait
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gw.test") as client:
            yield Running(client, app.state.gateway, sleeps)
