"""Validation des fichiers de configuration par JSON Schema, avec des messages en français.

Un message d'erreur ne cite jamais une valeur du fichier : il pourrait s'agir d'un secret mal placé.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

SCHEMA_DIR = Path(__file__).parent / "schemas"


@lru_cache
def _validator(kind: str) -> Draft202012Validator:
    schema = json.loads((SCHEMA_DIR / f"{kind}.schema.json").read_text("utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def schema_errors(kind: str, doc: Any) -> list[str]:
    """Erreurs de validation (`kind` : route, auth…), triées par emplacement."""
    found = sorted(
        _validator(kind).iter_errors(doc), key=lambda e: [str(p) for p in e.absolute_path]
    )
    out = []
    for error in found:
        where = "/" + "/".join(str(p) for p in error.absolute_path) if error.absolute_path else "/"
        out.append(f"{where} : {_explain(error)}")
    return out


def summarize(errors: list[str], limit: int = 5) -> str:
    more = f" (+{len(errors) - limit} autres)" if len(errors) > limit else ""
    return "; ".join(errors[:limit]) + more


def _explain(error: ValidationError) -> str:
    kind = error.validator
    if kind == "required":
        name = re.match(r"'(.+?)' is a required property", error.message)
        return f"champ requis manquant : {name.group(1) if name else '?'}"
    if kind in {"additionalProperties", "unevaluatedProperties"}:
        names = re.findall(r"'([^']+)'", error.message)
        return f"champ inconnu ou non supporté : {', '.join(names)}"
    if kind == "type":
        expected = error.validator_value
        return (
            "type incorrect (attendu : "
            + (", ".join(expected) if isinstance(expected, list) else str(expected))
            + ")"
        )
    if kind == "enum":
        return "valeur non autorisée (attendu : " + ", ".join(map(str, error.validator_value)) + ")"
    if kind in {"pattern", "oneOf", "anyOf", "not"}:
        return str(error.schema.get("description", "valeur ou combinaison de champs invalide"))
    message = error.message
    if isinstance(error.instance, str):
        message = message.replace(repr(error.instance), "<valeur>")
    return message
