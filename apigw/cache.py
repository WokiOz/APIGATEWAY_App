"""Cache disque des réponses amont, par route, avec nettoyage et anti-ruée.

Pourquoi le disque plutôt que la mémoire : les réponses amont peuvent peser des dizaines de Mo
(un cache mémoire grossirait sans borne), le cache survit à un redémarrage (une API lente n'est
pas rappelée à froid à chaque déploiement) et le cache de pages du système garde les entrées
chaudes en mémoire de toute façon. Coût : un volume en écriture (`CACHE_DIR`).

Une entrée = un fichier ``CACHE_DIR/<route>/<clé>.cache`` : une ligne JSON (statut, type de
contenu, taille, date) puis le corps tel que l'amont l'a rendu. La date d'expiration est la date de
modification du fichier : le nettoyage n'a besoin que d'un ``stat``. Les écritures sont atomiques
(fichier temporaire puis renommage) : on ne lit jamais une entrée à moitié écrite.

Ce que contient le cache : ce qui a été reçu de l'amont (jamais la requête, donc jamais de
jeton ni de secret). La clé en est un hachage.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import secrets
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

import httpx

from .proxy import UpstreamResponse

log = logging.getLogger("apigw.cache")

SUFFIX = ".cache"
TMP_MARK = ".tmp"
FORMAT = 1
DIR_RE = re.compile(r"[a-z0-9._-]+-[0-9a-f]{8}")
STALE_TMP_S = 600
SWEEP_EVERY_S = 60.0
LOW_WATER = 0.9  # quand le budget est dépassé, on libère jusqu'à 90 % de sa valeur
T = TypeVar("T")


@dataclass(frozen=True)
class Hit:
    response: UpstreamResponse
    age: float  # secondes depuis le stockage


@dataclass
class SweepResult:
    expired: int = 0
    evicted: int = 0
    freed: int = 0  # octets
    kept: int = 0  # entrées restantes
    size: int = 0  # octets restants


def _remove(path: Path) -> None:
    """Supprime un fichier du cache ; un échec (déjà parti, droits) n'a jamais à remonter."""
    with contextlib.suppress(OSError):
        path.unlink()


def make_key(*parts: str | bytes) -> str:
    """Hachage de tout ce qui rend une réponse différente d'une autre."""
    digest = hashlib.sha256()
    for part in parts:
        data = part.encode() if isinstance(part, str) else part
        digest.update(len(data).to_bytes(8, "big") + data)  # longueur d'abord : pas d'ambiguïté
    return digest.hexdigest()


class DiskCache:
    """Toutes les méthodes sont synchrones (disque) : l'appelant les lance dans un thread."""

    def __init__(
        self, directory: Path, max_bytes: int, clock: Callable[[], float] = time.time
    ) -> None:
        self.directory = directory
        self.max_bytes = max_bytes
        self.clock = clock
        self.ready = False
        self._approx_size = 0
        self._warned_at = -3600.0

    # ---------------------------------------------------------------------------- préparation

    def prepare(self) -> bool:
        """Crée le dossier et vérifie qu'on peut y écrire. Sinon le cache est désactivé."""
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            probe = self.directory / f".probe-{secrets.token_hex(4)}{TMP_MARK}"
            probe.write_bytes(b"ok")
            probe.unlink()
        except OSError as exc:
            self.ready = False
            log.error(
                "cache désactivé : dossier inutilisable",
                extra={"dir": str(self.directory), "error": exc.strerror or str(exc)},
            )
            return False
        self.ready = True
        return True

    # ------------------------------------------------------------------------------- chemins

    def _route_dir(self, route_id: str) -> Path:
        slug = re.sub(r"[^a-z0-9._-]+", "_", route_id.lower()).strip("._")[:40] or "route"
        suffix = hashlib.sha256(route_id.encode()).hexdigest()[:8]
        return self.directory / f"{slug}-{suffix}"

    def _route_dirs(self) -> Iterable[Path]:
        try:
            children = list(self.directory.iterdir())
        except OSError:
            return []
        # On ne touche qu'à nos propres dossiers : un CACHE_DIR mal choisi ne coûte rien d'autre.
        return [c for c in children if c.is_dir() and DIR_RE.fullmatch(c.name)]

    # ---------------------------------------------------------------------------------- accès

    def get(self, route_id: str, key: str) -> Hit | None:
        path = self._route_dir(route_id) / f"{key}{SUFFIX}"
        now = self.clock()
        try:
            if path.stat().st_mtime <= now:  # la date de modification est la date d'expiration
                _remove(path)
                return None
            raw = path.read_bytes()
            header, _, body = raw.partition(b"\n")
            meta = json.loads(header)
            if meta["v"] != FORMAT or meta["size"] != len(body):
                raise ValueError("entrée incohérente")
            headers = httpx.Headers({"content-type": meta["type"]} if meta["type"] else {})
            return Hit(UpstreamResponse(int(meta["status"]), headers, body), now - meta["at"])
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError):
            # Entrée corrompue ou tronquée : comme si elle n'existait pas.
            _remove(path)
            return None

    def put(self, route_id: str, key: str, response: UpstreamResponse, ttl: float) -> bool:
        """Écrit l'entrée. Renvoie False si elle est trop grosse ou si l'écriture échoue."""
        if len(response.body) > self.max_bytes // 4:
            self._warn("réponse trop volumineuse pour le cache", {"route": route_id})
            return False
        directory = self._route_dir(route_id)
        now = self.clock()
        header = json.dumps(
            {
                "v": FORMAT,
                "status": response.status,
                "type": response.headers.get("content-type", ""),
                "size": len(response.body),
                "at": now,
            }
        ).encode()
        tmp = directory / f".{key}.{secrets.token_hex(4)}{TMP_MARK}"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            tmp.write_bytes(header + b"\n" + response.body)
            os.utime(tmp, (now, now + ttl))
            os.replace(tmp, directory / f"{key}{SUFFIX}")
        except OSError as exc:
            _remove(tmp)
            self._warn("écriture dans le cache impossible", {"error": exc.strerror or str(exc)})
            return False
        self._approx_size += len(header) + 1 + len(response.body)
        return True

    @property
    def over_budget(self) -> bool:
        return self._approx_size > self.max_bytes

    def _warn(self, message: str, extra: dict[str, object]) -> None:
        if time.monotonic() - self._warned_at > 60:  # pas un log par requête
            self._warned_at = time.monotonic()
            log.warning(message, extra=extra)

    # ---------------------------------------------------------------------------- entretien

    def purge(self, route_id: str | None = None) -> int:
        """Supprime les entrées d'une route, ou toutes. Renvoie leur nombre."""
        directories = (
            [self._route_dir(route_id)] if route_id is not None else list(self._route_dirs())
        )
        removed = 0
        for directory in directories:
            try:
                files = list(directory.iterdir())
            except OSError:
                continue
            for path in files:
                if path.name.endswith((SUFFIX, TMP_MARK)):
                    removed += path.name.endswith(SUFFIX)
                    _remove(path)
            try:
                directory.rmdir()
            except OSError:
                pass
        if route_id is None:
            self._approx_size = 0
        return removed

    def sweep(self) -> SweepResult:
        """Retire les entrées expirées, puis les plus proches de l'expiration si le budget de
        taille est dépassé. Retire aussi les fichiers temporaires abandonnés."""
        now = self.clock()
        result = SweepResult()
        alive: list[tuple[float, int, Path]] = []
        for directory in self._route_dirs():
            try:
                files = list(directory.iterdir())
            except OSError:
                continue
            for path in files:
                try:
                    stat = path.stat()
                    if path.name.endswith(TMP_MARK):
                        # ctime : l'écriture d'une entrée finit par un changement de date, donc
                        # un fichier laissé là depuis plus de 10 min est bien abandonné.
                        if now - stat.st_ctime > STALE_TMP_S:
                            _remove(path)
                    elif path.name.endswith(SUFFIX):
                        if stat.st_mtime <= now:
                            _remove(path)
                            result.expired += 1
                            result.freed += stat.st_size
                        else:
                            alive.append((stat.st_mtime, stat.st_size, path))
                except FileNotFoundError:
                    continue
        total = sum(size for _, size, _ in alive)
        if total > self.max_bytes:
            for _expires, size, path in sorted(alive):  # les plus proches de l'expiration d'abord
                if total <= self.max_bytes * LOW_WATER:
                    break
                _remove(path)
                total -= size
                result.evicted += 1
                result.freed += size
        for directory in self._route_dirs():
            try:
                directory.rmdir()  # ne réussit que s'il est vide
            except OSError:
                pass
        result.kept = len(alive) - result.evicted
        result.size = total
        self._approx_size = total
        return result


class SingleFlight:
    """Anti-ruée : des demandes identiques simultanées partagent un seul appel, erreurs comprises.

    L'appel tourne dans sa propre tâche : si le client qui l'a lancé se déconnecte, les autres
    reçoivent quand même le résultat.
    """

    def __init__(self) -> None:
        self._flights: dict[str, asyncio.Task[object]] = {}

    async def run(self, key: str, factory: Callable[[], Awaitable[T]]) -> tuple[T, bool]:
        """(résultat, True si c'est cet appel qui l'a obtenu)."""
        task = self._flights.get(key)
        leader = task is None
        if task is None:
            task = asyncio.ensure_future(factory())
            self._flights[key] = task
            task.add_done_callback(lambda done, k=key: self._finished(k, done))
        result = await asyncio.shield(task)
        return result, leader  # type: ignore[return-value]

    def _finished(self, key: str, task: asyncio.Future[object]) -> None:
        self._flights.pop(key, None)
        if not task.cancelled():
            task.exception()  # l'erreur a été (ou sera) transmise aux demandeurs : pas d'alerte
