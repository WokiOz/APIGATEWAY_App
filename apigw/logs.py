"""Logs JSON sur la sortie standard, avec masquage des secrets.

Règle d'or : un secret n'est jamais loggé volontairement. Le masque ci-dessous est une
seconde barrière : toute valeur secrète connue (``masker.add``) est remplacée par ``***``
dans tous les champs de tous les logs, exceptions comprises.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import threading
from datetime import UTC, datetime
from typing import Any


class SecretMasker:
    """Registre des valeurs secrètes à masquer."""

    MIN_LENGTH = 4  # en dessous, masquer détruirait la lisibilité des logs
    MAX_VALUES = 256  # on garde les plus récentes (tokens renouvelés, secrets tournés)

    def __init__(self) -> None:
        self._values: dict[str, None] = {}
        self._pattern: re.Pattern[str] | None = None
        self._lock = threading.Lock()

    def add(self, value: str) -> None:
        if len(value) < self.MIN_LENGTH:
            return
        with self._lock:
            if value in self._values:
                # Relu = utilisé récemment : il passe en fin de liste et survit à l'éviction, même
                # si des centaines de jetons de courte durée sont passés depuis sa première lecture.
                del self._values[value]
                self._values[value] = None
                return
            self._values[value] = None
            while len(self._values) > self.MAX_VALUES:
                del self._values[next(iter(self._values))]
            longest_first = sorted(self._values, key=len, reverse=True)
            self._pattern = re.compile("|".join(re.escape(v) for v in longest_first))

    def clear(self) -> None:
        with self._lock:
            self._values.clear()
            self._pattern = None

    def mask(self, text: str) -> str:
        pattern = self._pattern
        return pattern.sub("***", text) if pattern else text

    def mask_obj(self, obj: Any) -> Any:
        """Masque récursivement ; tout objet inconnu est converti en texte avant masquage."""
        if isinstance(obj, str):
            return self.mask(obj)
        if obj is None or isinstance(obj, bool | int | float):
            return obj
        if isinstance(obj, dict):
            return {str(k): self.mask_obj(v) for k, v in obj.items()}
        if isinstance(obj, list | tuple | set | frozenset):
            return [self.mask_obj(v) for v in obj]
        return self.mask(str(obj))


masker = SecretMasker()

_STANDARD_ATTRIBUTES = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {
    "message",
    "asctime",
    "taskName",
    "color_message",  # ajouté par uvicorn, avec des codes ANSI
}


class JsonFormatter(logging.Formatter):
    """Une ligne JSON par log : ts, level, logger, msg + tous les champs passés via ``extra``."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key not in _STANDARD_ATTRIBUTES and not key.startswith("_"):
                payload[key] = value
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(masker.mask_obj(payload), ensure_ascii=False)


def setup_logging(level: str = "INFO") -> None:
    """Configure le logging de tout le processus (appelé une fois, au démarrage)."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    # httpx logge l'URL complète de chaque appel (jetons en paramètre de requête compris) :
    # on s'appuie sur nos propres logs, qui ne les contiennent jamais.
    for noisy in ("httpx", "httpcore", "watchfiles"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
