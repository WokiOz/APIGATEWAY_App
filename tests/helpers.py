"""Outils de test : un environnement de dossiers temporaires et une gateway en mémoire."""

import json
import os
import re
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
    """Dossiers d'une instance de test : config/routes, certs, secrets, files."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.config = root / "config"
        self.certs = root / "certs"
        self.secrets = root / "secrets"
        self.cache = root / "cache"
        self.files = root / "files"
        (self.config / "routes").mkdir(parents=True)
        self.certs.mkdir()
        self.secrets.mkdir()
        self.files.mkdir()

    def settings(self, **overrides) -> Settings:
        values = {
            "config_dir": self.config,
            "certs_dir": self.certs,
            "secrets_dir": self.secrets,
            "cache_dir": self.cache,
            "files_dir": self.files,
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

    def file_route(self, name: str, local_file: str, **fields) -> Path:
        """Écrit routes/<name>.json : une route `local_file`. Publique par défaut."""
        doc = {"path": f"/{name}", "local_file": local_file, "public": True, **fields}
        doc = {key: value for key, value in doc.items() if value is not None}
        return self.raw(f"routes/{name}.json", json.dumps(doc))

    def client(self, name: str, routes=("/*",), *, key: bool = True, secret=None, **fields) -> str:
        """Écrit clients/<name>.json et (sauf `key=False`) le secret qui contient sa clé ; renvoie
        cette clé. Une valeur None retire le champ."""
        secret = secret or "CLIENT_" + re.sub(r"\W", "_", name).upper() + "_KEY"
        value = f"key-of-{name}-0123456789abcdef"
        if key:
            self.secret(secret, value)
        doc = {"name": name, "key": "${secret:" + secret + "}", "routes": list(routes), **fields}
        doc = {key: val for key, val in doc.items() if val is not None}
        self.raw(f"clients/{name}.json", json.dumps(doc))
        return value

    def admin_key(self, value: str = "admin-key-0123456789abcdef") -> str:
        """Pose la clé d'administration (le secret ADMIN_KEY) ; renvoie sa valeur."""
        self.secret("ADMIN_KEY", value)
        return value

    def schema(self, name: str, doc: object) -> Path:
        """Écrit schemas/<name> (un JSON Schema pour les fichiers déposés)."""
        return self.raw(f"schemas/{name}", json.dumps(doc))

    def drop(self, rel: str, content: object, *, atomic: bool = True) -> Path:
        """Dépose un fichier sous files/ comme le ferait un producteur : on écrit un `.tmp` puis
        on renomme (le contenu n'est jamais vu à moitié écrit). `atomic=False` : écriture sur
        place, le fichier garde son identité (inode)."""
        path = self.files / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        data = (
            content
            if isinstance(content, bytes)
            else (content.encode() if isinstance(content, str) else json.dumps(content).encode())
        )
        if atomic:
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_bytes(data)
            os.replace(tmp, path)
        else:
            path.write_bytes(data)
        return path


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
