"""Exécute ``transform_python`` dans un processus séparé : temps, mémoire et sortie bornés.

Pourquoi un processus : un code qui boucle ne peut pas être interrompu dans un fil, et une limite
de mémoire ne se pose que sur un processus. Chaque exécution lance ``sandbox_child.py`` avec un
interpréteur sans site-packages, sans variables d'environnement (donc sans secret), dans un
dossier vide, dans son propre groupe de processus que l'on tue en bloc au bout du délai.

Quelques exécutions seulement à la fois : une rafale de requêtes ne lance pas des dizaines de
processus ; les autres attendent un créneau, puis échouent proprement.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import re
import shutil
import signal
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .transform import TransformError

log = logging.getLogger("apigw.sandbox")

CHILD = Path(__file__).with_name("sandbox_child.py")
MAX_PARALLEL = 4
QUEUE_MIN_WAIT_S = 1.0  # attente d'un créneau libre : au moins ceci, même avec un délai plus court
STDERR_KEEP = 2048  # octets de la sortie d'erreur gardés pour les logs (jamais renvoyés au client)
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,40}")
# Tout l'environnement du processus : rien d'hérité de la gateway (donc aucun secret). La graine
# fixe évite que l'ordre d'un `set` change d'un appel à l'autre.
CHILD_ENV = {"PYTHONHASHSEED": "0"}


class PythonRunner:
    def __init__(self, *, memory_mb: int, parallel: int = MAX_PARALLEL) -> None:
        self.memory_mb = memory_mb
        self._slots = asyncio.Semaphore(parallel)
        self._workdir: str | None = None

    async def run(self, code: str, body: bytes, *, timeout: float, max_bytes: int) -> Any:
        """Le ``result`` du code, appliqué aux données JSON de ``body``. Lève TransformError."""
        try:
            await asyncio.wait_for(self._slots.acquire(), max(timeout, QUEUE_MIN_WAIT_S))
        except TimeoutError:
            raise TransformError("trop de transformations Python en cours, réessayez") from None
        try:
            return await self._run(code, body, timeout, max_bytes)
        finally:
            self._slots.release()

    async def aclose(self) -> None:
        if self._workdir:
            shutil.rmtree(self._workdir, ignore_errors=True)
            self._workdir = None

    # ---------------------------------------------------------------------------- internes

    def _cwd(self) -> str:
        if self._workdir is None:
            self._workdir = tempfile.mkdtemp(prefix="apigw-sandbox-")
        return self._workdir

    async def _run(self, code: str, body: bytes, timeout: float, max_bytes: int) -> Any:
        request = {
            "code": code,
            "memory_mb": self.memory_mb,
            "cpu_s": math.ceil(timeout) + 1,  # filet de sécurité : le délai ci-dessous passe avant
            "max_out": max_bytes,
        }
        payload = json.dumps(request).encode() + b"\n" + body
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-S",  # pas de site-packages
                "-B",  # pas de fichiers .pyc
                "-s",
                "-P",  # ni dossier utilisateur ni dossier courant dans le chemin d'import
                str(CHILD),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=CHILD_ENV,
                cwd=self._cwd(),
                start_new_session=True,
            )
        except OSError as exc:
            log.error(
                "lancement du processus de transformation impossible", extra={"errno": exc.errno}
            )
            raise TransformError("le processus de transformation n'a pas pu démarrer") from None
        try:
            out, truncated, err = await asyncio.wait_for(
                self._exchange(proc, payload, max_bytes), timeout
            )
        except TimeoutError:
            raise TransformError(f"délai dépassé ({timeout:g} s)") from None
        finally:
            _kill(proc)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), 5)
        return self._interpret(out, truncated, err, proc.returncode)

    @staticmethod
    async def _exchange(
        proc: asyncio.subprocess.Process, payload: bytes, max_bytes: int
    ) -> tuple[bytes, bool, bytes]:
        async def feed() -> None:
            assert proc.stdin is not None
            try:
                proc.stdin.write(payload)
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass  # il s'est arrêté sans tout lire : sa sortie dira pourquoi
            finally:
                with contextlib.suppress(Exception):
                    proc.stdin.close()

        assert proc.stdout is not None and proc.stderr is not None
        # Une sortie démesurée : on tue le processus tout de suite, sinon il resterait bloqué
        # à écrire dans un tuyau que plus personne ne lit.
        (out, truncated), (err, _), _ = await asyncio.gather(
            _read(proc.stdout, max_bytes + 64, stop=True, on_overflow=lambda: _kill(proc)),
            _read(proc.stderr, STDERR_KEEP, stop=False),
            feed(),
        )
        return out, truncated, err

    def _interpret(self, out: bytes, truncated: bool, err: bytes, returncode: int | None) -> Any:
        if truncated:
            raise TransformError("le résultat dépasse la taille maximale")
        try:
            reply = json.loads(out)
        except ValueError:
            reply = None
        if not isinstance(reply, dict):
            log.warning(
                "le processus de transformation s'est arrêté sans réponse",
                extra={"returncode": returncode, "stderr": err.decode("utf-8", "replace")},
            )
            raise TransformError(_stopped(returncode))
        if "ok" in reply:
            return reply["ok"]
        if reply.get("error") in {"setup", "rejected"}:
            log.error(
                "le processus de transformation n'a pas pu appliquer le code",
                extra={"error": reply["error"], "detail": str(reply.get("detail"))[:200]},
            )
        raise TransformError(self._explain(reply))

    def _explain(self, reply: dict[str, Any]) -> str:
        detail = reply.get("detail")
        detail = detail if isinstance(detail, str) and IDENTIFIER.fullmatch(detail) else "?"
        line = reply.get("line")
        match reply.get("error"):
            case "exception":
                where = f" à la ligne {line}" if isinstance(line, int) else ""
                return f"le code a levé {detail}{where}"
            case "memory":
                return f"mémoire dépassée (limite : {self.memory_mb} Mo)"
            case "no_result":
                return "le code doit définir la variable `result`"
            case "not_json":
                return f"`result` contient une valeur qui n'est pas du JSON (type {detail})"
            case "invalid_value":
                return "`result` contient un nombre invalide (NaN, infini) ou se contient lui-même"
            case "too_big":
                return "le résultat dépasse la taille maximale"
            case "too_deep":
                return "le résultat est trop imbriqué"
            case "bad_input":
                return "la réponse n'est pas du JSON valide"
            case _:
                return "erreur interne du processus de transformation (voir les logs)"


async def _read(
    stream: asyncio.StreamReader,
    cap: int,
    *,
    stop: bool,
    on_overflow: Callable[[], None] | None = None,
) -> tuple[bytes, bool]:
    """Lit jusqu'à la fin du flux en gardant ``cap`` octets au plus. ``stop`` : s'arrête dès que
    la limite est dépassée (sinon on continue de lire, pour ne pas bloquer le processus)."""
    chunks: list[bytes] = []
    size = 0
    truncated = False
    while chunk := await stream.read(65536):
        if size < cap:
            chunks.append(chunk[: cap - size])
        size += len(chunk)
        if size > cap and not truncated:
            truncated = True
            if on_overflow:
                on_overflow()
            if stop:
                break
    return b"".join(chunks), truncated


def _kill(proc: asyncio.subprocess.Process) -> None:
    """Tue le processus et tout son groupe, s'il tourne encore."""
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)


def _stopped(returncode: int | None) -> str:
    if returncode is not None and returncode < 0:
        try:
            name = signal.Signals(-returncode).name
        except ValueError:
            name = f"signal {-returncode}"
        hint = (
            " : mémoire ou temps CPU dépassé" if name in {"SIGKILL", "SIGXCPU", "SIGSEGV"} else ""
        )
        return f"le processus de transformation a été arrêté ({name}){hint}"
    return f"le processus de transformation s'est arrêté de façon inattendue (code {returncode})"
