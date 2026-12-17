"""Notation pointée sur du JSON : ``data.items.0.token``."""

from __future__ import annotations

from typing import Any


def dig(data: Any, path: str) -> Any:
    """La valeur au bout du chemin, ou None s'il n'existe pas. Un nombre indexe une liste."""
    for part in path.split("."):
        if isinstance(data, dict) and part in data:
            data = data[part]
        elif isinstance(data, list) and part.isdecimal() and int(part) < len(data):
            data = data[int(part)]
        else:
            return None
    return data
