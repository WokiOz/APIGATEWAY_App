"""Point d'entrée : ``python -m apigw`` (serveur) ou ``python -m apigw check <config_dir>``."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from .config import ConfigManager
from .logs import setup_logging
from .settings import Settings, SettingsError


def run() -> int:
    import uvicorn

    from .app import create_app

    try:
        settings = Settings.from_env()
    except SettingsError as exc:
        print(f"Configuration invalide : {exc}", file=sys.stderr)
        return 2
    setup_logging(settings.log_level)
    uvicorn.run(
        create_app(settings),
        host=settings.host,
        port=settings.port,
        log_config=None,  # nos logs JSON, pas ceux d'uvicorn
        access_log=False,  # la gateway écrit sa propre ligne d'accès
        server_header=False,
        timeout_graceful_shutdown=10,
    )
    return 0


def check(config_dir: Path) -> int:
    """Valide un dossier de configuration (utilisé par la CI du dépôt de routes)."""
    try:
        # Même réglage que le serveur : `transform_python` n'est valide que s'il l'autorise.
        allow_python = Settings.from_env().allow_python_transform
    except SettingsError as exc:
        print(f"Configuration invalide : {exc}", file=sys.stderr)
        return 2
    logging.disable(logging.CRITICAL)  # on affiche les erreurs nous-mêmes
    try:
        manager = ConfigManager(config_dir, allow_python=allow_python)
        snapshot = manager.reload()
    finally:
        logging.disable(logging.NOTSET)
    if not manager.available:
        print(f"ERREUR : dossier introuvable : {config_dir / 'routes'}", file=sys.stderr)
        return 2
    for error in snapshot.errors:
        print(f"ERREUR {error.file} : {error.message}", file=sys.stderr)
    print(
        f"{len(snapshot.routes)} route(s), {len(snapshot.auth)} fournisseur(s) "
        f"d'authentification, {len(snapshot.clients)} consommateur(s) et "
        f"{len(snapshot.schemas)} schéma(s) valides, {len(snapshot.errors)} erreur(s)"
    )
    return 1 if snapshot.errors else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="apigw", description="API gateway légère")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("run", help="démarre le serveur (par défaut)")
    check_parser = commands.add_parser("check", help="valide un dossier de configuration")
    check_parser.add_argument("config_dir", type=Path)
    args = parser.parse_args(argv)
    if args.command == "check":
        return check(args.config_dir)
    return run()


if __name__ == "__main__":
    sys.exit(main())
