"""Fichiers JSON déposés par des producteurs (un job Rundeck, un script…) sous ``FILES_DIR``.

Une route ``local_file`` expose l'un de ces fichiers. Ce module en garantit la lecture :

* **sûre** : le chemin reste sous FILES_DIR (un lien symbolique qui en sort est refusé), jamais de
  fichier caché ni de ``*.tmp``, seulement des fichiers ordinaires, de taille bornée ;
* **à jour** : un ``stat`` à chaque requête (inode, date, taille) ; le fichier n'est relu que s'il
  a changé. Le contenu est aussi comparé de temps en temps sans changement apparent (``recheck_s``),
  pour les disques aux dates grossières ou mises en cache (NFS) ;
* **jamais à moitié écrit** : un contenu qui n'est pas du JSON valide, ou qui ne respecte pas le
  schéma de la route, est refusé. La dernière version valide reste servie et l'erreur est
  journalisée une fois ; sans version valide, la réponse est une 502 explicite.

Les fichiers lus sont gardés en mémoire (borne ``memory_bytes``, les moins récemment utilisés
sortent en premier), avec, pour les routes qui ont un ``cache_ttl``, la réponse déjà transformée :
elle vit et meurt avec la version du fichier dont elle vient, donc elle n'est jamais périmée.

Aucun message d'erreur ne contient une valeur du fichier : des positions, des noms de schéma.
"""

from __future__ import annotations

import asyncio
import email.utils
import hashlib
import json
import logging
import os
import stat
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC
from pathlib import Path

from .errors import GatewayError
from .schema import FileSchema, data_errors
from .transform import strict_loads

log = logging.getLogger("apigw.files")

BOM = b"\xef\xbb\xbf"
IGNORED_SUFFIX = ".tmp"  # fichier en cours d'écriture : jamais servi
OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)  # le dernier élément du chemin n'est pas un lien
    | getattr(os, "O_NONBLOCK", 0)  # un tube nommé ne bloque pas l'ouverture
    | getattr(os, "O_CLOEXEC", 0)
)


class FileNotFound(GatewayError):
    def __init__(self) -> None:
        super().__init__(404, "file_not_found", "Fichier introuvable.")


class FileInvalid(GatewayError):
    """Le fichier existe mais on ne peut pas le servir. ``reason`` : une catégorie, jamais une
    donnée du fichier."""

    def __init__(self, reason: str) -> None:
        super().__init__(
            502,
            "file_invalid",
            f"Le fichier déposé est inutilisable : {reason}. "
            "Transmettez le request_id à l'administrateur.",
        )
        self.reason = reason


# ------------------------------------------------------------------------------------ données


@dataclass(frozen=True)
class Signature:
    """Ce que le système de fichiers dit d'une version d'un fichier, sans le lire."""

    dev: int
    ino: int
    mtime_ns: int
    size: int

    @classmethod
    def of(cls, info: os.stat_result) -> Signature:
        return cls(info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)


@dataclass(frozen=True)
class LoadedFile:
    rel: str
    body: bytes  # le contenu validé (sans BOM) : ce qu'on sert tel quel
    digest: str  # sha256 de ``body``
    mtime: float  # date de modification, en secondes depuis 1970


@dataclass(frozen=True)
class Problem:
    reason: str  # pour le client : une catégorie
    detail: str  # pour les logs : plus précis (positions, emplacements), jamais une valeur
    token: str  # identifie la version refusée : une même erreur n'est journalisée qu'une fois


@dataclass(frozen=True)
class _Fresh:
    sig: Signature
    file: LoadedFile


@dataclass(frozen=True)
class _Same:  # le contenu est celui qu'on a déjà : seule la date a changé
    sig: Signature


@dataclass(frozen=True)
class _Refused:
    sig: Signature
    problem: Problem


@dataclass
class _Output:
    body: bytes
    expires: float


@dataclass
class _Entry:
    good: LoadedFile | None = None  # la dernière version valide
    seen: Signature | None = None  # la dernière version examinée, valide ou refusée
    checked_at: float = 0.0
    problem: Problem | None = None  # la version examinée a été refusée : pourquoi
    outputs: dict[tuple[str, str], _Output] = field(default_factory=dict)
    size: int = 0  # octets comptés dans le budget mémoire

    def current(self, sig: Signature, now: float, recheck_s: float) -> bool:
        return self.seen == sig and now - self.checked_at < recheck_s


@dataclass(frozen=True)
class Served:
    """Une version du fichier prête à servir."""

    file: LoadedFile
    stale: str | None  # une version plus récente a été refusée (pourquoi) : celle-ci reste servie
    key: tuple[str, str] = field(repr=False, compare=False)
    entry: _Entry = field(repr=False, compare=False)


@dataclass(frozen=True)
class FileStatus:
    file: str
    size: int
    mtime: float
    version: str  # début de l'empreinte du contenu
    error: str | None  # la version présente sur le disque est refusée : pourquoi (détail)


# ---------------------------------------------------------------------------------- les noms


def check_name(rel: str) -> None:
    """Refuse (404) ce qui n'est jamais servi : chemins qui sortent, cachés, ``*.tmp``."""
    if not rel or rel.startswith("/") or "\\" in rel or "\0" in rel:
        raise FileNotFound()
    for part in rel.split("/"):
        if part in {"", ".", ".."} or part.startswith(".") or part.lower().endswith(IGNORED_SUFFIX):
            raise FileNotFound()


# ---------------------------------------------------------------------------------- le magasin


class FileStore:
    def __init__(
        self,
        root: Path,
        *,
        max_bytes: int,
        memory_bytes: int,
        recheck_s: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.root = root
        self._max_bytes = max_bytes
        self._memory = memory_bytes
        self._recheck_s = recheck_s
        self._clock = clock
        self._entries: OrderedDict[tuple[str, str], _Entry] = OrderedDict()
        self._total = 0
        self._lock = asyncio.Lock()  # une seule lecture de fichier à la fois (pas le service)
        self._escaped: set[str] = set()

    @property
    def ready(self) -> bool:
        return self.root.is_dir()

    # ----------------------------------------------------------------------------- lecture

    async def get(self, rel: str, schema: FileSchema | None = None) -> Served:
        """La version valide du fichier ``rel`` (relatif à FILES_DIR). Lève FileNotFound (404)
        ou FileInvalid (502). ``schema`` : le JSON Schema que doit respecter le contenu."""
        check_name(rel)
        key = (rel, schema.digest if schema else "")
        try:
            sig = await asyncio.to_thread(self._probe, rel)
        except FileNotFound:
            self._forget(rel)
            raise
        entry = self._entries.get(key)
        if entry is not None and entry.current(sig, self._clock(), self._recheck_s):
            self._entries.move_to_end(key)
            return self._serve(key, entry)
        async with self._lock:
            entry = self._entries.get(key)
            now = self._clock()
            if entry is not None and entry.current(sig, now, self._recheck_s):
                self._entries.move_to_end(key)
                return self._serve(key, entry)
            known = entry.good.digest if entry is not None and entry.good else None
            try:
                result = await asyncio.to_thread(self._inspect, rel, schema, known)
            except FileNotFound:
                self._forget(rel)
                raise
            served = self._apply(key, rel, result, now)
        self._evict()
        return served

    def _serve(self, key: tuple[str, str], entry: _Entry) -> Served:
        if entry.good is None:
            assert entry.problem is not None
            raise FileInvalid(entry.problem.reason)
        return Served(entry.good, entry.problem.reason if entry.problem else None, key, entry)

    def _apply(
        self, key: tuple[str, str], rel: str, result: _Fresh | _Same | _Refused, now: float
    ) -> Served:
        """Range le résultat d'une lecture (toujours depuis la boucle d'événements)."""
        entry = self._entries.get(key)
        if entry is None:
            entry = self._entries[key] = _Entry()
        self._entries.move_to_end(key)
        entry.seen, entry.checked_at = result.sig, now
        if isinstance(result, _Fresh):
            first = entry.good is None
            entry.good = result.file
            entry.outputs.clear()
            entry.problem = None
            self._resize(entry, len(result.file.body))
            log.info(
                "fichier déposé chargé",
                extra={
                    "file": rel,
                    "size_kb": round(len(result.file.body) / 1024, 1),
                    "version": result.file.digest[:12],
                    "first_load": first,
                },
            )
        elif isinstance(result, _Same):
            if entry.problem is not None:
                log.info("fichier déposé de nouveau valide", extra={"file": rel})
            entry.problem = None
        else:
            problem = result.problem
            if entry.problem is None or entry.problem.token != problem.token:
                log.error(
                    "fichier déposé refusé",
                    extra={
                        "file": rel,
                        "reason": problem.reason,
                        "error": problem.detail,
                        "previous_kept": entry.good is not None,
                    },
                )
            entry.problem = problem
        return self._serve(key, entry)

    # --------------------------------------------------------------- disque (dans un thread)

    def _locate(self, rel: str) -> Path:
        """Le vrai chemin du fichier, une fois les liens suivis ; il doit rester sous la racine."""
        root = Path(os.path.realpath(self.root))
        real = Path(os.path.realpath(root / rel))
        if not real.is_relative_to(root):
            if rel not in self._escaped:
                self._escaped.add(rel)
                log.warning(
                    "fichier hors de FILES_DIR refusé (lien symbolique ?)", extra={"file": rel}
                )
            raise FileNotFound()
        return real

    def _probe(self, rel: str) -> Signature:
        return self._stat(rel)[0]

    def _stat(self, rel: str) -> tuple[Signature, Path]:
        path = self._locate(rel)
        try:
            info = os.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            raise FileNotFound() from None
        except OSError as exc:
            log.error("fichier déposé illisible", extra={"file": rel, "error": exc.strerror})
            raise FileInvalid("illisible (droits ?)") from None
        if not stat.S_ISREG(info.st_mode):
            raise FileNotFound()
        return Signature.of(info), path

    def _inspect(
        self, rel: str, schema: FileSchema | None, known_digest: str | None
    ) -> _Fresh | _Same | _Refused:
        """Lit le fichier et dit ce qu'il vaut. Ne touche pas au magasin."""
        sig, path = self._stat(rel)
        try:
            fd = os.open(path, OPEN_FLAGS)
        except (FileNotFoundError, NotADirectoryError):
            raise FileNotFound() from None
        except OSError as exc:
            problem = Problem(
                "illisible (droits ?)",
                f"lecture impossible : {exc.strerror} (le conteneur lit en tant que 10001)",
                repr(sig),
            )
            return _Refused(sig, problem)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise FileNotFound()
            sig = Signature.of(info)  # celle du fichier réellement ouvert
            if info.st_size > self._max_bytes:
                return _Refused(sig, self._too_big(info.st_size, repr(sig)))
            data = handle.read(self._max_bytes + 1)
        if len(data) > self._max_bytes:  # il a grossi depuis le stat
            return _Refused(sig, self._too_big(len(data), repr(sig)))
        body = data.removeprefix(BOM)
        digest = hashlib.sha256(body).hexdigest()
        if digest == known_digest:
            return _Same(sig)
        problem = self._check(body, schema, digest)
        if problem is not None:
            return _Refused(sig, problem)
        return _Fresh(sig, LoadedFile(rel, body, digest, info.st_mtime))

    def _too_big(self, size: int, token: str) -> Problem:
        limit = self._max_bytes // (1024 * 1024)
        return Problem(
            "trop volumineux",
            f"{size // 1024} Ko, maximum {limit} Mo (MAX_FILE_SIZE_MB)",
            token,
        )

    @staticmethod
    def _check(body: bytes, schema: FileSchema | None, digest: str) -> Problem | None:
        if not body.strip():
            return Problem("fichier vide", "le fichier est vide", digest)
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            return Problem("pas de l'UTF-8", f"UTF-8 invalide à l'octet {exc.start}", digest)
        try:
            doc = strict_loads(text)
        except json.JSONDecodeError as exc:
            detail = f"{exc.msg} (ligne {exc.lineno}, colonne {exc.colno})"
            return Problem("JSON invalide", f"JSON invalide : {detail}", digest)
        except RecursionError:
            return Problem("JSON invalide", "JSON trop imbriqué", digest)
        except ValueError:
            return Problem(
                "JSON invalide", "JSON invalide : NaN, Infinity ou nombre démesuré", digest
            )
        if schema is not None:
            try:
                errors = data_errors(schema.validator, doc)
            except RecursionError:
                return Problem(
                    "non conforme à son schéma", "validation impossible : trop imbriqué", digest
                )
            if errors:
                return Problem("non conforme à son schéma", errors, digest)
        return None

    # ----------------------------------------------------------------------------- mémoire

    def _resize(self, entry: _Entry, size: int) -> None:
        self._total += size - entry.size
        entry.size = size

    def _forget(self, rel: str) -> None:
        """Le fichier n'existe plus : on l'oublie (toutes ses variantes de schéma)."""
        for key in [k for k in self._entries if k[0] == rel]:
            self._total -= self._entries.pop(key).size

    def _evict(self) -> None:
        while self._total > self._memory and self._entries:
            _key, entry = self._entries.popitem(last=False)  # le moins récemment utilisé
            self._total -= entry.size

    # ------------------------------------------------------ réponses transformées en mémoire

    def cached_output(self, served: Served, route_id: str, shape: str) -> bytes | None:
        """La réponse déjà transformée pour cette version du fichier, si elle est encore valable."""
        entry = served.entry
        if entry.good is not served.file:  # une version plus récente a pris sa place
            return None
        output = entry.outputs.get((route_id, shape))
        if output is None:
            return None
        if output.expires <= self._clock():
            del entry.outputs[(route_id, shape)]
            self._resize(entry, entry.size - len(output.body))
            return None
        if served.key in self._entries:
            self._entries.move_to_end(served.key)
        return output.body

    def cache_output(
        self, served: Served, route_id: str, shape: str, body: bytes, ttl: float
    ) -> None:
        entry = served.entry
        if entry.good is not served.file or self._entries.get(served.key) is not entry:
            return  # version dépassée ou sortie de la mémoire : rien à rattacher
        if len(body) > self._memory // 4:
            return  # une réponse démesurée ne doit pas chasser tous les fichiers
        now = self._clock()
        for name in [n for n, o in entry.outputs.items() if o.expires <= now]:
            self._resize(entry, entry.size - len(entry.outputs.pop(name).body))
        old = entry.outputs.get((route_id, shape))
        entry.outputs[(route_id, shape)] = _Output(body, now + ttl)
        self._resize(entry, entry.size + len(body) - (len(old.body) if old else 0))
        self._evict()

    def purge(self, route_id: str | None = None) -> int:
        """Oublie les réponses transformées d'une route, ou de toutes. Les fichiers eux-mêmes
        n'ont rien à purger : ils sont relus dès qu'ils changent."""
        removed = 0
        for entry in self._entries.values():
            for name in [n for n in entry.outputs if route_id is None or n[0] == route_id]:
                self._resize(entry, entry.size - len(entry.outputs.pop(name).body))
                removed += 1
        return removed

    # ------------------------------------------------------------------------------- état

    def status(self) -> list[FileStatus]:
        """Les fichiers lus depuis le démarrage (pour l'administration)."""
        out = []
        for (rel, _), entry in self._entries.items():
            good = entry.good
            out.append(
                FileStatus(
                    file=rel,
                    size=len(good.body) if good else 0,
                    mtime=good.mtime if good else 0.0,
                    version=good.digest[:12] if good else "",
                    error=entry.problem.detail if entry.problem else None,
                )
            )
        return sorted(out, key=lambda s: s.file)


# ------------------------------------------------------------------ requêtes conditionnelles


def etag_for(file_digest: str, shape_digest: str) -> str:
    """Validateur de la réponse : le contenu du fichier et la transformation qu'on lui applique.
    Il ne change que si les octets envoyés changent (toucher le fichier ne le change pas)."""
    return '"' + hashlib.sha256(f"{file_digest}:{shape_digest}".encode()).hexdigest()[:32] + '"'


def http_date(timestamp: float) -> str:
    return email.utils.formatdate(int(timestamp), usegmt=True)


def _listed(header: str, etag: str) -> bool:
    if header.strip() == "*":
        return True
    # Comparaison faible (RFC 9110 §8.8.3.2) : `W/"x"` et `"x"` désignent la même version.
    return any(tag.strip().removeprefix("W/") == etag for tag in header.split(","))


def is_not_modified(headers: Mapping[str, str], etag: str, modified: float | None) -> bool:
    """Le client a déjà cette version ? ``If-None-Match`` l'emporte sur ``If-Modified-Since``
    (RFC 9110 §13.2.2) ; une date illisible est ignorée. ``modified`` None : on ne juge que par
    l'ETag (la date ne dit pas tout sur cette réponse)."""
    given = headers.get("if-none-match")
    if given is not None:
        return _listed(given, etag)
    since = headers.get("if-modified-since")
    if since is None or modified is None:
        return False
    try:
        when = email.utils.parsedate_to_datetime(since)
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        return int(modified) <= when.timestamp()
    except (TypeError, ValueError, IndexError, OverflowError, OSError):
        return False
