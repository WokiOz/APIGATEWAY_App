"""Réglages de l'application, lus dans les variables d'environnement."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")


class SettingsError(ValueError):
    """Variable d'environnement invalide (le message dit laquelle et pourquoi)."""


def _int(env: Mapping[str, str], name: str, default: int, low: int, high: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise SettingsError(f"{name} : entier attendu, reçu {raw!r}") from None
    if not low <= value <= high:
        raise SettingsError(f"{name} : doit être compris entre {low} et {high}")
    return value


def _bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise SettingsError(f"{name} : booléen attendu (true/false), reçu {raw!r}")


@dataclass(frozen=True)
class Settings:
    host: str = "127.0.0.1"
    port: int = 18007
    config_dir: Path = Path("config")
    certs_dir: Path = Path("certs")
    secrets_dir: Path = Path("secrets")
    cache_dir: Path = Path("cache")
    files_dir: Path = Path("files")  # fichiers JSON déposés par les producteurs (lecture seule)
    log_level: str = "INFO"
    # Rechargement à chaud : délai de regroupement des événements, et rescan de sécurité
    # (utile si le disque ne remonte pas les événements : NFS, certains montages).
    watch_polling: bool = False
    reload_debounce_ms: int = 300
    reload_interval_s: int = 60
    # Limites
    max_body_mb: int = 5  # corps envoyé par le client (POST/PUT/PATCH)
    max_upstream_mb: int = 50  # réponse de l'API amont
    cache_max_mb: int = 500  # taille totale du cache disque
    max_file_mb: int = 10  # un fichier déposé (au-delà : refusé, la version précédente reste)
    files_memory_mb: int = 256  # fichiers déposés gardés en mémoire (les moins récents sortent)
    # Transformation par du code Python (`transform_python`) : désactivée par défaut
    allow_python_transform: bool = False
    python_transform_mb: int = 512  # mémoire maximale du processus qui exécute ce code

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        level = env.get("LOG_LEVEL", "INFO").strip().upper() or "INFO"
        if level not in LOG_LEVELS:
            raise SettingsError(f"LOG_LEVEL : une valeur parmi {', '.join(LOG_LEVELS)}")
        return cls(
            host=env.get("HOST", cls.host).strip() or cls.host,
            port=_int(env, "PORT", cls.port, 1, 65535),
            config_dir=Path(env.get("CONFIG_DIR", "").strip() or cls.config_dir),
            certs_dir=Path(env.get("CERTS_DIR", "").strip() or cls.certs_dir),
            secrets_dir=Path(env.get("SECRETS_DIR", "").strip() or cls.secrets_dir),
            cache_dir=Path(env.get("CACHE_DIR", "").strip() or cls.cache_dir),
            files_dir=Path(env.get("FILES_DIR", "").strip() or cls.files_dir),
            log_level=level,
            watch_polling=_bool(env, "WATCH_POLLING", cls.watch_polling),
            reload_debounce_ms=_int(env, "RELOAD_DEBOUNCE_MS", cls.reload_debounce_ms, 50, 10_000),
            reload_interval_s=_int(env, "RELOAD_INTERVAL_S", cls.reload_interval_s, 5, 86_400),
            max_body_mb=_int(env, "MAX_BODY_MB", cls.max_body_mb, 1, 100),
            max_upstream_mb=_int(env, "MAX_UPSTREAM_MB", cls.max_upstream_mb, 1, 1_000),
            cache_max_mb=_int(env, "CACHE_MAX_MB", cls.cache_max_mb, 1, 1_000_000),
            max_file_mb=_int(env, "MAX_FILE_SIZE_MB", cls.max_file_mb, 1, 1_000),
            files_memory_mb=_int(env, "FILES_MEMORY_MB", cls.files_memory_mb, 16, 1_000_000),
            allow_python_transform=_bool(env, "ALLOW_PYTHON_TRANSFORM", cls.allow_python_transform),
            python_transform_mb=_int(
                env, "PYTHON_TRANSFORM_MB", cls.python_transform_mb, 64, 16_384
            ),
        )
