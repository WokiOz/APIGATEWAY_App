"""Surveillance des dossiers : déclenche un rechargement quand un fichier change."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

from watchfiles import awatch

log = logging.getLogger("apigw.watcher")

RETRY_DELAY_S = 5


async def watch_loop(
    path: Path,
    on_change: Callable[[], Awaitable[None]],
    *,
    debounce_ms: int,
    interval_s: int,
    polling: bool,
) -> None:
    """Appelle `on_change` à chaque modification de `path`, et au moins toutes les `interval_s`.

    Le rescan périodique est un filet de sécurité : sur un montage réseau, les événements
    de fichiers déposés depuis une autre machine n'arrivent pas toujours.
    Cette fonction ne s'arrête que par annulation de sa tâche.
    """
    while True:
        try:
            if not path.is_dir():
                log.warning("dossier à surveiller introuvable", extra={"dir": str(path)})
                await asyncio.sleep(RETRY_DELAY_S)
                continue
            await on_change()  # rattrape ce qui a pu changer pendant une coupure
            async for _changes in awatch(
                path,
                step=debounce_ms,
                debounce=max(5_000, debounce_ms * 5),
                rust_timeout=interval_s * 1000,
                yield_on_timeout=True,
                force_polling=polling or None,
                ignore_permission_denied=True,
            ):
                await on_change()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("surveillance interrompue, nouvelle tentative bientôt")
            await asyncio.sleep(RETRY_DELAY_S)
