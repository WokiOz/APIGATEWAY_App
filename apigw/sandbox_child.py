"""Un court code Python de transformation : vérifié au chargement, exécuté dans un processus isolé.

Ce fichier a deux usages :

* importé par la gateway : ``validate(code)`` refuse, au chargement de la route, tout ce qui n'est
  pas dans une liste blanche (pas d'import, pas de ``open``, pas d'attribut « magique »…) ;
* lancé comme script par ``sandbox.py`` (``python -S -B -s -P sandbox_child.py``) : lit une demande
  sur l'entrée standard, abaisse ses limites système (mémoire, temps, fichiers, processus),
  exécute le code avec des builtins restreints et écrit une seule ligne JSON sur la sortie.

Il n'utilise que la bibliothèque standard : le processus enfant n'importe rien d'autre.

Ce n'est pas une frontière de sécurité contre un auteur de route malveillant (aucun bac à sable
Python ne l'est) : c'est une barrière contre l'erreur et la curiosité, qui s'ajoute à la revue du
dépôt de configuration. Voir la section « Transformation des données » du README.
"""

from __future__ import annotations

import ast
import json
import re
import sys
from typing import Any

MAX_NODES = 3000  # taille maximale du code, en nœuds de syntaxe
MAX_PATTERN = 300  # longueur maximale d'une expression régulière

_NODE_NAMES = """
Module Expr Assign AugAssign Delete If For While Break Continue Pass Return FunctionDef Lambda
Try ExceptHandler Raise Assert
BoolOp BinOp UnaryOp IfExp Dict Set ListComp SetComp DictComp GeneratorExp Compare Call JoinedStr
FormattedValue Constant Attribute Subscript Starred Name List Tuple Slice NamedExpr
comprehension arguments arg keyword
And Or Add Sub Mult Div FloorDiv Mod Pow BitOr BitXor BitAnd
Invert Not UAdd USub Eq NotEq Lt LtE Gt GtE Is IsNot In NotIn Load Store Del
"""
ALLOWED_NODES = frozenset(getattr(ast, name) for name in _NODE_NAMES.split())

# Noms lisibles pour les constructions les plus courantes qu'on refuse.
REFUSED_NAMES = {
    "Import": "import",
    "ImportFrom": "import",
    "ClassDef": "class",
    "With": "with",
    "Global": "global",
    "Nonlocal": "nonlocal",
    "Yield": "yield",
    "YieldFrom": "yield",
    "Await": "await",
    "AsyncFunctionDef": "async",
    "AsyncFor": "async",
    "AsyncWith": "async",
    "Match": "match",
    "AnnAssign": "annotation de variable",
    "TryStar": "except*",
}

# Seules méthodes appelables : celles des chaînes, listes, dictionnaires et ensembles qui ne
# donnent accès à rien d'autre (ni ``format``, qui lit des attributs, ni attribut de générateur).
ALLOWED_ATTRIBUTES = frozenset(
    """
    startswith endswith lower upper strip lstrip rstrip split rsplit splitlines join replace find
    rfind index rindex count isdigit isalpha isalnum isspace isupper islower title capitalize
    casefold zfill removeprefix removesuffix partition rpartition center ljust rjust
    append extend insert pop remove sort reverse copy clear
    get keys values items update setdefault popitem fromkeys
    add discard union intersection difference symmetric_difference issubset issuperset
    """.split()
)

SAFE_BUILTINS = (
    "len sorted sum min max any all enumerate zip range map filter reversed list dict set "
    "frozenset tuple str int float bool abs round isinstance divmod "
    "Exception ValueError KeyError IndexError TypeError ZeroDivisionError"
).split()


HELPERS = ("re_sub", "re_search", "re_findall")
GLOBAL_NAMES = frozenset(SAFE_BUILTINS) | frozenset(HELPERS) | {"data", "result"}


class Rejected(ValueError):
    """Code refusé. Le message est lisible et ne cite aucune valeur du code."""


def _identifiers(node: ast.AST) -> list[str]:
    """Les noms que ce nœud introduit ou utilise (variables, attributs, paramètres)."""
    if isinstance(node, ast.Name):
        return [node.id]
    if isinstance(node, ast.Attribute):
        return [node.attr]
    if isinstance(node, ast.FunctionDef):
        return [node.name]
    if isinstance(node, ast.arg):
        return [node.arg]
    if isinstance(node, ast.keyword):
        return [node.arg] if node.arg else []
    if isinstance(node, ast.ExceptHandler):
        return [node.name] if node.name else []
    return []


def _syntax(exc: SyntaxError) -> str:
    return f"syntaxe invalide (ligne {exc.lineno})" if exc.lineno else "syntaxe invalide"


def _bound_names(tree: ast.AST) -> set[str]:
    """Les noms que le code définit lui-même (variables, fonctions, paramètres, exceptions)."""
    bound: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bound.add(node.id)
        elif isinstance(node, ast.FunctionDef):
            bound.add(node.name)
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
    return bound


def validate(code: str):
    """Vérifie le code et rend l'objet compilé. Lève ``Rejected`` s'il sort de la liste blanche.

    Un nom utilisé sans être défini (``open``, ``eval``, une faute de frappe…) est refusé dès le
    chargement : sans cela on ne le découvrirait qu'à la première requête."""
    if "\0" in code:
        raise Rejected("le code contient un caractère nul")
    try:
        tree = ast.parse(code, "<transform>", "exec")
    except SyntaxError as exc:
        raise Rejected(_syntax(exc)) from None
    except (RecursionError, MemoryError, ValueError):
        raise Rejected("code trop complexe ou illisible") from None

    nodes = list(ast.walk(tree))
    if len(nodes) > MAX_NODES:
        raise Rejected(f"code trop long (plus de {MAX_NODES} éléments de syntaxe)")
    known = GLOBAL_NAMES | _bound_names(tree)
    for node in nodes:
        where = f" (ligne {node.lineno})" if getattr(node, "lineno", None) else ""
        if type(node) not in ALLOWED_NODES:
            name = REFUSED_NAMES.get(type(node).__name__, type(node).__name__)
            raise Rejected(f"`{name}` n'est pas autorisé{where}")
        if isinstance(node, ast.FunctionDef) and node.decorator_list:
            raise Rejected(f"les décorateurs ne sont pas autorisés{where}")
        for name in _identifiers(node):
            if "__" in name:
                raise Rejected(f"un nom contenant `__` n'est pas autorisé{where}")
        if isinstance(node, ast.Name) and node.id not in known:
            raise Rejected(f"le nom `{node.id}` n'est pas disponible{where}")
    # Les méthodes en dernier : `os.environ` doit dire que `os` n'existe pas, pas que `.environ`
    # est refusé.
    for node in nodes:
        if isinstance(node, ast.Attribute) and node.attr not in ALLOWED_ATTRIBUTES:
            raise Rejected(f"la méthode `.{node.attr}` n'est pas autorisée (ligne {node.lineno})")
    try:
        return compile(tree, "<transform>", "exec")
    except SyntaxError as exc:  # `return` ou `break` hors de leur contexte, par exemple
        raise Rejected(_syntax(exc)) from None
    except (RecursionError, MemoryError, ValueError):
        raise Rejected("code trop complexe") from None


# ------------------------------------------------------------------- côté processus isolé


def _pattern(value: Any) -> str:
    if not isinstance(value, str) or len(value) > MAX_PATTERN:
        raise ValueError("motif invalide")
    return value


def re_sub(pattern: str, replacement: str, text: str) -> str:
    """Remplace toutes les occurrences d'une expression régulière."""
    return re.sub(_pattern(pattern), replacement, text)


def re_search(pattern: str, text: str) -> list[str | None] | None:
    """Première occurrence : [texte trouvé, groupe 1, groupe 2…], ou None."""
    found = re.search(_pattern(pattern), text)
    return None if found is None else [found.group(0), *found.groups()]


def re_findall(pattern: str, text: str) -> list[Any]:
    """Toutes les occurrences (comme re.findall)."""
    return re.findall(_pattern(pattern), text)


def _apply_limits(memory_mb: int, cpu_s: int) -> None:
    """Abaisse les limites du processus : on ne peut plus les relever ensuite."""
    import resource

    wanted = (
        (resource.RLIMIT_CORE, 0),
        (resource.RLIMIT_FSIZE, 0),  # aucune écriture de fichier
        (resource.RLIMIT_AS, memory_mb * 1024 * 1024),
        (resource.RLIMIT_CPU, cpu_s),
        (resource.RLIMIT_NOFILE, 16),
        (resource.RLIMIT_NPROC, 0),  # aucun nouveau processus (hors root, qui y échappe)
    )
    for which, value in wanted:
        hard = resource.getrlimit(which)[1]
        if hard != resource.RLIM_INFINITY:
            value = min(value, hard)
        resource.setrlimit(which, (value, value))


def _failed_line(exc: BaseException) -> int | None:
    """Ligne du code de la route où l'erreur s'est produite (jamais le texte de l'erreur)."""
    line = None
    tb = exc.__traceback__
    while tb is not None:
        if tb.tb_frame.f_code.co_filename == "<transform>":
            line = tb.tb_lineno
        tb = tb.tb_next
    return line


def _no_constant(name: str) -> None:
    raise ValueError("NaN et Infinity ne sont pas du JSON")


def _answer(payload: dict[str, Any]) -> int:
    sys.stdout.buffer.write(json.dumps(payload, ensure_ascii=True, allow_nan=False).encode())
    sys.stdout.buffer.flush()
    return 0


def main() -> int:
    import builtins

    header = sys.stdin.buffer.readline()
    raw = sys.stdin.buffer.read()
    try:
        request = json.loads(header)
        code, max_out = request["code"], request["max_out"]
        _apply_limits(request["memory_mb"], request["cpu_s"])
        compiled = validate(code)
    except Rejected as exc:
        return _answer({"error": "rejected", "detail": str(exc)})
    except Exception as exc:
        return _answer({"error": "setup", "detail": type(exc).__name__})

    try:
        data = json.loads(raw, parse_constant=_no_constant)
    except (ValueError, RecursionError):
        return _answer({"error": "bad_input"})

    namespace: dict[str, Any] = {
        "__builtins__": {name: getattr(builtins, name) for name in SAFE_BUILTINS},
        "re_sub": re_sub,
        "re_search": re_search,
        "re_findall": re_findall,
        "data": data,
    }
    try:
        exec(compiled, namespace)  # c'est le but de ce processus : il est isolé et borné
    except MemoryError:
        return _answer({"error": "memory"})
    except Exception as exc:
        return _answer(
            {"error": "exception", "detail": type(exc).__name__, "line": _failed_line(exc)}
        )
    if "result" not in namespace:
        return _answer({"error": "no_result"})

    unserializable: list[str] = []

    def refuse(obj: Any) -> None:
        unserializable.append(type(obj).__name__)
        raise TypeError

    try:
        out = json.dumps(
            {"ok": namespace["result"]}, ensure_ascii=True, allow_nan=False, default=refuse
        )
    except MemoryError:
        return _answer({"error": "memory"})
    except RecursionError:
        return _answer({"error": "too_deep"})
    except TypeError:  # un type inconnu de JSON, ou une clé de dictionnaire qui n'est pas un texte
        return _answer({"error": "not_json", "detail": unserializable[0] if unserializable else ""})
    except ValueError:  # nombre infini ou NaN, référence circulaire
        return _answer({"error": "invalid_value"})
    if len(out) > max_out:
        return _answer({"error": "too_big"})
    sys.stdout.buffer.write(out.encode())
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
