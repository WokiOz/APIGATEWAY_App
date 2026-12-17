"""Limites de débit de l'amont : un avertissement dans les logs quand elles approchent.

Lit les en-têtes ``X-RateLimit-Limit/Remaining/Reset`` (GitHub, GitLab…) ou leur variante sans
``X-``. Au plus un avertissement par minute et par route.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime

import httpx

log = logging.getLogger("apigw.ratelimit")

WARN_BELOW = 0.10  # avertir quand il reste 10 % du quota, ou moins
WARN_EVERY_S = 60.0


def _number(headers: httpx.Headers, *names: str) -> int | None:
    for name in names:
        value = headers.get(name, "").strip()
        if value.isascii() and value.isdecimal() and len(value) <= 15:  # vient de l'amont
            return int(value)
    return None


class RateLimitWatcher:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._last_warning: dict[str, float] = {}

    def observe(self, route_id: str, headers: httpx.Headers) -> None:
        limit = _number(headers, "x-ratelimit-limit", "ratelimit-limit")
        remaining = _number(headers, "x-ratelimit-remaining", "ratelimit-remaining")
        if not limit or remaining is None or remaining > limit * WARN_BELOW:
            return
        now = self.clock()
        if now - self._last_warning.get(route_id, -WARN_EVERY_S) < WARN_EVERY_S:
            return
        self._last_warning[route_id] = now
        extra = {"route": route_id, "limit": limit, "remaining": remaining}
        reset = _number(headers, "x-ratelimit-reset", "ratelimit-reset")
        if reset and reset > 1_000_000_000:  # une date (GitHub) ; sinon un nombre de secondes
            try:
                extra["reset_at"] = datetime.fromtimestamp(reset, UTC).isoformat(timespec="seconds")
            except (OverflowError, OSError, ValueError):
                pass  # une date absurde : on avertit quand même, sans elle
        elif reset:
            extra["reset_in_s"] = reset
        message = (
            "limite de débit amont atteinte" if remaining == 0 else "limite de débit amont proche"
        )
        log.warning(message, extra=extra)
