"""Remodeler la réponse JSON avant de la renvoyer : filtrer, renommer, dédoublonner, restructurer.

Trois outils, dans cet ordre :

1. ``transform`` : une expression JMESPath (https://jmespath.org), purement déclarative ;
   ``transform_python`` : un court code Python, désactivé par défaut (voir ``sandbox.py``).
2. ``inject_data`` : des éléments fixes ajoutés avant (``prepend``) ou après (``append``) la liste.

Un seul chemin pour toutes les sources : ``reshape()`` reçoit les octets d'une réponse (amont,
cache ou fichier déposé) et rend ceux de la réponse transformée, ou lève ``TransformError``.
Une transformation en échec ne renvoie jamais les données brutes avec un 200. Aucun message
d'erreur ne contient une valeur des données : seulement des types, des noms et des positions.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any, Protocol

import jmespath
from jmespath import exceptions as jmes_errors
from jmespath import functions as jmes_functions

from .errors import GatewayError
from .sandbox_child import Rejected, validate

MAX_DEPTH = 100  # imbrication maximale d'une expression (l'interpréteur JMESPath est récursif)
DEFAULT_TIMEOUT_S = 2.0


class InvalidTransform(ValueError):
    """Transformation invalide dans un fichier de route. Le message ne cite aucune valeur."""


class TransformError(GatewayError):
    """La transformation a échoué : 502, jamais les données brutes. ``reason`` : aucune donnée."""

    def __init__(self, reason: str) -> None:
        super().__init__(
            502,
            "transform_failed",
            f"La transformation de la réponse a échoué : {reason}. "
            "Transmettez le request_id à l'administrateur.",
        )
        self.reason = reason


class PythonRun(Protocol):
    """Ce que ``reshape`` attend de ``sandbox.PythonRunner``."""

    async def run(self, code: str, body: bytes, *, timeout: float, max_bytes: int) -> Any: ...


# --------------------------------------------------------------------- fonctions JMESPath en plus


def _canonical(value: Any) -> str:
    """Forme texte stable d'une valeur JSON : deux valeurs égales donnent le même texte."""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


class _Functions(jmes_functions.Functions):
    """Les fonctions de JMESPath, plus quelques-unes qui servent tout le temps ici."""

    @jmes_functions.signature({"types": ["array"]})
    def _func_unique(self, items: list[Any]) -> list[Any]:
        """Retire les doublons (le premier de chaque groupe reste, l'ordre est conservé)."""
        seen: set[str] = set()
        kept = []
        for item in items:
            key = _canonical(item)
            if key not in seen:
                seen.add(key)
                kept.append(item)
        return kept

    @jmes_functions.signature({"types": ["array"]}, {"types": ["expref"]})
    def _func_unique_by(self, items: list[Any], expref: Any) -> list[Any]:
        """Un seul élément par valeur de l'expression (un élément sans valeur compte comme un
        groupe, comme NULL en SQL)."""
        seen: set[str] = set()
        kept = []
        for item in items:
            key = _canonical(expref.visit(expref.expression, item))
            if key not in seen:
                seen.add(key)
                kept.append(item)
        return kept

    @jmes_functions.signature({"types": ["string"]})
    def _func_lower(self, text: str) -> str:
        return text.lower()

    @jmes_functions.signature({"types": ["string"]})
    def _func_upper(self, text: str) -> str:
        return text.upper()

    @jmes_functions.signature({"types": ["string"]})
    def _func_trim(self, text: str) -> str:
        return text.strip()

    @jmes_functions.signature({"types": ["string"]}, {"types": ["string"]})
    def _func_strip_prefix(self, text: str, prefix: str) -> str:
        return text.removeprefix(prefix)

    @jmes_functions.signature({"types": ["string"]}, {"types": ["string"]})
    def _func_strip_suffix(self, text: str, suffix: str) -> str:
        return text.removesuffix(suffix)

    @jmes_functions.signature({"types": ["string"]}, {"types": ["string"]}, {"types": ["string"]})
    def _func_replace(self, text: str, old: str, new: str) -> str:
        return text.replace(old, new) if old else text

    @jmes_functions.signature({"types": ["string"]}, {"types": ["string"]})
    def _func_split(self, text: str, separator: str) -> list[str]:
        return text.split(separator) if separator else list(text)


FUNCTIONS = _Functions.FUNCTION_TABLE
OPTIONS = jmespath.Options(custom_functions=_Functions())

# Pour les messages : « la fonction sort() attend un tableau de nombres ou de chaînes ».
TYPE_NAMES = {
    "array": "un tableau",
    "object": "un objet",
    "string": "une chaîne",
    "number": "un nombre",
    "boolean": "un booléen",
    "null": "null",
    "expref": "une expression (&…)",
    "any": "une valeur",
    "array-string": "un tableau de chaînes",
    "array-number": "un tableau de nombres",
}


# JMESPath donne parfois le nom Python du type d'un élément (ex. dict) : on le traduit.
PYTHON_TYPES = {
    "dict": "object",
    "list": "array",
    "str": "string",
    "int": "number",
    "float": "number",
    "bool": "boolean",
    "NoneType": "null",
}


def _types(names: list[str]) -> str:
    return " ou ".join(TYPE_NAMES.get(name, name) for name in names)


def _check_expression(parsed: dict[str, Any]) -> None:
    """Fonctions inconnues, nombre d'arguments et imbrication, vus au chargement : sans cela
    l'erreur n'apparaîtrait qu'à la première requête qui atteint cette partie de l'expression."""
    stack = [(parsed, 1)]
    while stack:
        node, depth = stack.pop()
        if depth > MAX_DEPTH:
            raise InvalidTransform("`transform` : expression trop imbriquée")
        if node["type"] == "function_expression":
            name = node["value"]
            if name not in FUNCTIONS:
                raise InvalidTransform(f"`transform` : la fonction {name}() n'existe pas")
            signature = FUNCTIONS[name]["signature"]
            given = len(node["children"])
            variadic = bool(signature) and bool(signature[-1].get("variadic"))
            if given < len(signature) or (given > len(signature) and not variadic):
                wanted = f"au moins {len(signature)}" if variadic else str(len(signature))
                raise InvalidTransform(
                    f"`transform` : {name}() attend {wanted} argument(s), {given} donné(s)"
                )
        stack.extend((child, depth + 1) for child in node["children"])


def compile_expression(expression: str) -> Any:
    """Expression JMESPath compilée et vérifiée. Les messages donnent la colonne, pas le texte."""
    try:
        compiled = jmespath.compile(expression)
    except jmes_errors.EmptyExpressionError:
        raise InvalidTransform("`transform` : expression vide") from None
    except jmes_errors.IncompleteExpressionError:
        raise InvalidTransform("`transform` : expression incomplète") from None
    except jmes_errors.ParseError as exc:
        column = int(getattr(exc, "lex_position", 0) or 0) + 1
        raise InvalidTransform(
            f"`transform` : expression JMESPath invalide (colonne {column})"
        ) from None
    except (RecursionError, MemoryError):
        raise InvalidTransform("`transform` : expression trop imbriquée") from None
    _check_expression(compiled.parsed)
    return compiled


# ------------------------------------------------------------------------------- la définition


@dataclass(frozen=True)
class Transform:
    """Ce qu'une route fait de la réponse avant de la renvoyer."""

    expression: str | None = None  # JMESPath
    python: str | None = None  # code Python (sandbox)
    prepend: tuple[Any, ...] = ()
    append: tuple[Any, ...] = ()
    timeout: float = DEFAULT_TIMEOUT_S  # Python seulement
    compiled: Any = field(default=None, repr=False, compare=False)  # expression JMESPath

    @classmethod
    def from_doc(cls, doc: dict[str, Any], *, allow_python: bool) -> Transform | None:
        """Contrôles du fichier de route. ``None`` : la route ne transforme rien."""
        expression = doc.get("transform")
        code = doc.get("transform_python")
        inject = doc.get("inject_data", {})
        if expression is None and code is None and not inject:
            if "transform_timeout" in doc:
                raise InvalidTransform("`transform_timeout` n'a de sens qu'avec `transform_python`")
            return None
        if expression is not None and code is not None:
            raise InvalidTransform("`transform` et `transform_python` sont exclusifs")
        if "transform_timeout" in doc and code is None:
            raise InvalidTransform("`transform_timeout` n'a de sens qu'avec `transform_python`")
        if "${secret:" in json.dumps([expression, code, inject]):
            raise InvalidTransform(
                "pas de ${secret:…} dans transform, transform_python ni inject_data : "
                "une réponse ne doit jamais contenir un secret"
            )
        compiled = compile_expression(expression) if expression is not None else None
        if code is not None:
            if not allow_python:
                raise InvalidTransform(
                    "`transform_python` est désactivé : définissez ALLOW_PYTHON_TRANSFORM=true sur "
                    "la gateway pour l'autoriser (voir « Transformation des données » du README)"
                )
            try:
                validate(code)
            except Rejected as exc:
                raise InvalidTransform(f"`transform_python` : {exc}") from None
        return cls(
            expression=expression,
            python=code,
            prepend=tuple(inject.get("prepend", ())),
            append=tuple(inject.get("append", ())),
            timeout=float(doc.get("transform_timeout", DEFAULT_TIMEOUT_S)),
            compiled=compiled,
        )


# -------------------------------------------------------------------------------- l'exécution


def strict_loads(body: bytes | str) -> Any:
    """``json.loads`` sans NaN ni Infinity (ce n'est pas du JSON). Lève ValueError (dont
    JSONDecodeError) ou RecursionError : à l'appelant de les dire à sa façon."""
    return json.loads(body, parse_constant=_no_constant)


def parse_json(body: bytes) -> Any:
    try:
        return strict_loads(body)
    except RecursionError:
        raise TransformError("la réponse JSON est trop imbriquée") from None
    except ValueError:  # JSON invalide, encodage illisible, entier démesuré, NaN
        raise TransformError("la réponse n'est pas du JSON valide") from None


def _no_constant(name: str) -> None:
    raise ValueError("NaN et Infinity ne sont pas du JSON")


def _search(spec: Transform, data: Any) -> Any:
    try:
        return spec.compiled.search(data, options=OPTIONS)
    except jmes_errors.JMESPathTypeError as exc:
        actual = PYTHON_TYPES.get(exc.actual_type, exc.actual_type)
        raise TransformError(
            f"la fonction {exc.function_name}() attend {_types(exc.expected_types)}, "
            f"reçu {TYPE_NAMES.get(actual, actual)}"
        ) from None
    except jmes_errors.JMESPathError as exc:
        raise TransformError(f"l'expression a échoué ({type(exc).__name__})") from None
    except RecursionError:
        raise TransformError("l'expression est trop imbriquée pour ces données") from None


def _finish(spec: Transform, result: Any, max_bytes: int) -> bytes:
    """Contrôle du résultat, ``inject_data``, puis JSON compact en UTF-8."""
    if result is None:
        raise TransformError(
            "le résultat est vide (null) : le chemin ne correspond plus à la réponse ?"
        )
    if spec.prepend or spec.append:
        if not isinstance(result, list):
            kind = "un objet" if isinstance(result, dict) else "une valeur simple"
            raise TransformError(f"inject_data demande une liste, le résultat est {kind}")
        result = [*spec.prepend, *result, *spec.append]
    try:
        try:
            out = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            body = out.encode()
        except UnicodeEncodeError:  # texte avec un demi-codet (\ud800) : on garde l'échappement
            body = json.dumps(result, allow_nan=False, separators=(",", ":")).encode()
    except (ValueError, TypeError, RecursionError):
        raise TransformError("le résultat n'est pas du JSON valide") from None
    if len(body) > max_bytes:
        raise TransformError("le résultat dépasse la taille maximale")
    return body


def _jmespath_chain(spec: Transform, body: bytes, max_bytes: int) -> bytes:
    data = parse_json(body)
    result = _search(spec, data) if spec.compiled is not None else data
    return _finish(spec, result, max_bytes)


async def reshape(
    spec: Transform, body: bytes, *, runner: PythonRun | None, max_bytes: int
) -> bytes:
    """Le corps transformé (JSON). Lève ``TransformError`` : l'appelant ne renvoie alors jamais
    ``body``. Même code pour la réponse de l'amont, celle du cache et un fichier déposé."""
    if not body.strip():
        raise TransformError("la réponse est vide")
    if spec.python is None:
        return await asyncio.to_thread(_jmespath_chain, spec, body, max_bytes)
    if runner is None:  # ne doit pas arriver : le chargement refuse transform_python sinon
        raise TransformError("les transformations Python sont désactivées")
    result = await runner.run(spec.python, body, timeout=spec.timeout, max_bytes=max_bytes)
    return await asyncio.to_thread(_finish, spec, result, max_bytes)
