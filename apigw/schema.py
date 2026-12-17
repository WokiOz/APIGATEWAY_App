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
    invalid = [tuple(e.absolute_path) for e in found if e.validator != "unevaluatedProperties"]
    out = []
    for error in found:
        text = _explain(error, invalid)
        if text:
            where = (
                "/" + "/".join(str(p) for p in error.absolute_path) if error.absolute_path else "/"
            )
            out.append(f"{where} : {text}")
    return out


def summarize(errors: list[str], limit: int = 5) -> str:
    more = f" (+{len(errors) - limit} autres)" if len(errors) > limit else ""
    return "; ".join(errors[:limit]) + more


LIMITS = {
    "minimum": "valeur trop petite (minimum : {limit})",
    "maximum": "valeur trop grande (maximum : {limit})",
    "exclusiveMinimum": "valeur trop petite (doit dépasser {limit})",
    "exclusiveMaximum": "valeur trop grande (doit rester sous {limit})",
    "minLength": "texte trop court (au moins {limit} caractères)",
    "maxLength": "texte trop long (au plus {limit} caractères)",
    "minItems": "liste trop courte (au moins {limit} élément(s))",
    "maxItems": "liste trop longue (au plus {limit} élément(s))",
    "uniqueItems": "la liste contient des doublons",
    "minProperties": "objet trop court (au moins {limit} champ(s))",
    "maxProperties": "objet trop long (au plus {limit} champ(s))",
    "const": "valeur non autorisée (attendu : {limit})",
}


def _explain(error: ValidationError, invalid: list[tuple[Any, ...]]) -> str | None:
    """Le message en français ; None pour une erreur qui n'apporte rien (déjà dite ailleurs)."""
    kind = error.validator
    if kind == "required":
        name = re.match(r"'(.+?)' is a required property", error.message)
        return f"champ requis manquant : {name.group(1) if name else '?'}"
    if kind in {"additionalProperties", "unevaluatedProperties"}:
        names = re.findall(r"'([^']+)'", error.message)
        if kind == "unevaluatedProperties":
            # Un champ dont la valeur est invalide n'est pas « évalué » : il est signalé ici à tort
            # comme inconnu alors que sa propre erreur (plus précise) figure déjà dans la liste.
            base = tuple(error.absolute_path)
            names = [n for n in names if not any(p[: len(base) + 1] == (*base, n) for p in invalid)]
            if not names:
                return None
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
    if kind in LIMITS:  # les bornes viennent du schéma, jamais du fichier : on peut les citer
        return LIMITS[kind].format(limit=error.validator_value)
    message = error.message
    if isinstance(error.instance, str):
        message = message.replace(repr(error.instance), "<valeur>")
    return message
