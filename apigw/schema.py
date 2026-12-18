"""Validation par JSON Schema, avec des messages en français : les fichiers de configuration, et
le contenu des fichiers déposés par les producteurs (``config/schemas/``).

Un message d'erreur ne cite jamais une valeur du fichier : il pourrait s'agir d'un secret mal placé
(configuration) ou d'une donnée métier (fichier déposé).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError
from jsonschema.validators import extend, validator_for

SCHEMA_DIR = Path(__file__).parent / "schemas"


def _end_of_text(pattern: str) -> str:
    """Un ``$`` final désigne la fin du texte en JSON Schema (ECMA 262). En Python il accepte
    aussi un retour à la ligne final : ``"a\\n"`` passerait ``^[a-z]+$``. On le remplace par
    ``\\Z`` (un ``$`` précédé d'un nombre impair de ``\\`` est un ``$`` littéral : on n'y touche
    pas)."""
    if pattern.endswith("$"):
        body = pattern[:-1]
        if (len(body) - len(body.rstrip("\\"))) % 2 == 0:
            return body + "\\Z"
    return pattern


def _pattern(validator: Any, pattern: str, instance: Any, schema: Any) -> Iterator[ValidationError]:
    if validator.is_type(instance, "string") and not re.search(_end_of_text(pattern), instance):
        yield ValidationError(f"{instance!r} does not match {pattern!r}")


@lru_cache
def strict(base: Any) -> Any:
    """La classe de validation `base` avec ``pattern`` appliqué comme le prévoit JSON Schema."""
    return extend(base, {"pattern": _pattern})


@lru_cache
def _validator(kind: str) -> Any:
    schema = json.loads((SCHEMA_DIR / f"{kind}.schema.json").read_text("utf-8"))
    Draft202012Validator.check_schema(schema)
    return strict(Draft202012Validator)(schema)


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


# ------------------------------------------------------------------ schémas des fichiers déposés


class SchemaProblem(ValueError):
    """Un JSON Schema inutilisable. Le message ne cite aucune valeur du fichier."""


@dataclass(frozen=True)
class FileSchema:
    """Un fichier de ``config/schemas/`` : il valide le contenu des fichiers déposés d'une route."""

    file: str  # chemin relatif à CONFIG_DIR (ex. "schemas/rundeck-export.schema.json")
    digest: str  # empreinte du fichier : change dès qu'il est modifié
    validator: Any = field(repr=False, compare=False)


REF_KEYWORDS = frozenset({"$ref", "$dynamicRef", "$recursiveRef"})


def _has_external_ref(node: Any) -> bool:
    """Une référence qui ne commence pas par # irait chercher un autre document, peut-être sur le
    réseau : jamais. (Parcours sans récursion : un schéma peut être très imbriqué.)"""
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            for key, value in current.items():
                if key in REF_KEYWORDS and isinstance(value, str) and not value.startswith("#"):
                    return True
                stack.append(value)
        elif isinstance(current, list):
            stack.extend(current)
    return False


def compile_schema(doc: dict[str, Any]) -> Any:
    """Validateur d'un JSON Schema (le brouillon annoncé par ``$schema``, sinon 2020-12)."""
    if _has_external_ref(doc):
        raise SchemaProblem("références externes interdites : `$ref` doit commencer par #")
    declared = doc.get("$schema")
    kind = validator_for(doc, default=Draft202012Validator) if isinstance(declared, str) else None
    kind = kind or Draft202012Validator
    try:
        kind.check_schema(doc)
    except SchemaError as exc:
        where = "/" + "/".join(str(part) for part in exc.absolute_path)
        raise SchemaProblem(
            f"JSON Schema invalide en {where} : mot-clé « {exc.validator} » incorrect"
        ) from None
    except RecursionError:
        raise SchemaProblem("JSON Schema trop imbriqué") from None
    return strict(kind)(doc)


MAX_COUNTED = 1000  # on arrête de compter les écarts au-delà : un fichier énorme reste rapide


def _short(value: Any, size: int = 100) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= size else text[:size] + "…"


def _where(error: ValidationError) -> str:
    return _short("/" + "/".join(str(part) for part in error.absolute_path), 120)


def _data_message(error: ValidationError) -> str:
    """Le message d'un écart, sans la donnée fautive : seulement ce que le schéma attend."""
    kind = error.validator
    expected = error.validator_value
    declared = error.schema if isinstance(error.schema, dict) else {}
    if kind is None:
        return "valeur interdite par le schéma"
    if kind == "required":
        name = re.match(r"'(.+?)' is a required property", error.message)
        return f"champ requis manquant : {name.group(1) if name else '?'}"
    if kind in {"additionalProperties", "unevaluatedProperties"}:
        return "champ(s) non prévu(s) par le schéma"
    if kind == "type":
        names = ", ".join(expected) if isinstance(expected, list) else str(expected)
        return f"type incorrect (attendu : {names})"
    if kind == "enum":
        return f"valeur non autorisée (attendu : {_short(', '.join(map(str, expected)))})"
    if kind in LIMITS:
        return LIMITS[kind].format(limit=_short(expected))
    if kind == "pattern":
        return "texte hors du format attendu"
    if kind == "format":
        return f"format incorrect (attendu : {_short(expected)})"
    if kind == "multipleOf":
        return f"doit être un multiple de {_short(expected)}"
    if kind in {"oneOf", "anyOf", "not", "if", "then", "else", "contains"}:
        return _short(declared.get("description", "ne correspond pas aux variantes prévues"))
    return f"non conforme au schéma ({kind})"


def data_errors(validator: Any, doc: Any, limit: int = 5) -> str | None:
    """Les écarts d'un document avec son schéma, en une ligne ; None s'il est conforme.

    L'emplacement (``/items/3/id``) est cité, jamais la valeur."""
    found: list[str] = []
    count = 0
    for error in validator.iter_errors(doc):
        count += 1
        if len(found) < limit:
            found.append(f"{_where(error)} : {_data_message(error)}")
        if count >= MAX_COUNTED:
            break
    if not count:
        return None
    more = count - len(found)
    capped = count >= MAX_COUNTED
    suffix = f" ({'plus de ' if capped else '+'}{more} autres)" if more else ""
    return "; ".join(found) + suffix
