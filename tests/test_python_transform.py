"""transform_python : refusé par défaut, vérifié au chargement, exécuté dans un processus isolé
avec un délai et une mémoire bornés. Aucune erreur ne contient une donnée."""

import asyncio
import json
import logging
import os
import sys
from pathlib import Path

import pytest
from helpers import logged, running

from apigw import sandbox
from apigw.__main__ import check
from apigw.config import ConfigManager
from apigw.sandbox import PythonRunner, _read, _stopped
from apigw.sandbox_child import MAX_NODES, Rejected, validate
from apigw.transform import Transform, TransformError, reshape

pytestmark = pytest.mark.anyio

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="limites système et processus : Linux"
)

SENTINEL = "DONNEE-SENSIBLE-4242"
TEAMS = [
    {"parent": {"name": "T_Plateforme"}},
    {"parent": None},
    {"parent": {"name": "T_Infra"}},
    {"parent": {"name": "T_Plateforme"}},
    {"parent": {"name": "Autre"}},
]
CODE = """
parents = [t["parent"]["name"] for t in data if t.get("parent")]
names = sorted({name for name in parents if name.startswith("T_")})
result = [{"name": n, "value": n} for n in names]
"""


def rejection(code: str) -> str:
    with pytest.raises(Rejected) as caught:
        validate(code)
    return str(caught.value)


# ------------------------------------------------------------------ la liste blanche (statique)

ACCEPTED = [
    CODE,
    "result = [x * 2 for x in data if x > 1]",
    "result = {k: v for k, v in data.items()}",
    "result = sorted(data, key=lambda t: t['n'], reverse=True)",
    "def double(x):\n    return x * 2\nresult = [double(x) for x in data]",
    "result = 0\nfor x in data:\n    if x:\n        result += x\n    else:\n        continue",
    "try:\n    result = int(data)\nexcept ValueError as error:\n    result = str(error)",
    "result = f'{len(data):>5} éléments'",
    "result = (a := 3) + a",
    "result = list(dict.fromkeys(data))",
    "result = re_sub(r'^T_', '', data[0])",
    "if not data:\n    raise ValueError('vide')\nresult = data",
    "assert data\nresult = data[::-1]",
    "result = [*data, *data]",
    "result = {**data[0], 'extra': True}",
    "result = 1 if data else 2",
    "result = isinstance(data, (list, dict)) and not any(data)",
    "result = ''.join(sorted(set(data)))",
    "result = data[0].removeprefix('T_').lower().strip()",
    "result = sum(x for x in data)",
    "x = [1, 2]\ndel x[0]\nresult = x",
    "n = 3\nwhile n:\n    n -= 1\n    if n == 1:\n        break\n    pass\nresult = n",
    "result = [7 // 2, 7 % 4, 2 ** 3, 7 / 2, 5 - 1, 3 * 2, 1 | 2, 1 & 3, 1 ^ 3, ~1, not 0, -1, +1]",
    "result = [1 < 2, 1 <= 2, 2 > 1, 2 >= 1, 1 == 1, 1 != 2, None is None, data is not None,"
    " 1 in [1], 1 not in [2], 1 if 1 and 2 or 0 else 3]",
    "result = {x for x in data}",
    "result = sorted({1, 2} | {3})",
    "x = 1\ndel x\nresult = 2",
    "result = [" + ", ".join(["1"] * 2500) + "]",  # sous la limite de taille
    "result = (lambda a, *rest, key=1, **extra: (a, rest, key, extra))(1)",
]


@pytest.mark.parametrize("code", ACCEPTED)
def test_ordinary_code_is_accepted(code):
    validate(code)


REFUSED = [
    ("import os", "`import` n'est pas autorisé (ligne 1)"),
    ("x = 1\nfrom os import path", "`import` n'est pas autorisé (ligne 2)"),
    ("class A:\n    pass", "`class` n'est pas autorisé"),
    ("global x", "`global` n'est pas autorisé"),
    ("def f():\n    nonlocal x", "`nonlocal` n'est pas autorisé"),
    ("with data as f:\n    pass", "`with` n'est pas autorisé"),
    ("async def f():\n    pass", "`async` n'est pas autorisé"),
    ("await data", "`await` n'est pas autorisé"),
    ("yield 1", "`yield` n'est pas autorisé"),
    ("result = (yield)", "`yield` n'est pas autorisé"),
    ("match data:\n    case 1:\n        pass", "`match` n'est pas autorisé"),
    ("x: int = 1", "`annotation de variable` n'est pas autorisé"),
    ("try:\n    pass\nexcept* ValueError:\n    pass", "`except*` n'est pas autorisé"),
    ("@sorted\ndef f():\n    pass", "les décorateurs ne sont pas autorisés"),
    ("result = data.__class__", "un nom contenant `__` n'est pas autorisé"),
    ("__import__('os')", "un nom contenant `__` n'est pas autorisé"),
    ("result = f'{data.__class__}'", "un nom contenant `__` n'est pas autorisé"),
    ("def __init__(self):\n    pass", "un nom contenant `__` n'est pas autorisé"),
    ("result = lambda __x: 1", "un nom contenant `__` n'est pas autorisé"),
    ("result = sorted(data, key=len, __a=1)", "un nom contenant `__` n'est pas autorisé"),
    (
        "try:\n    pass\nexcept Exception as __e:\n    pass",
        "un nom contenant `__` n'est pas autorisé",
    ),
    ("result = '{0.__class__}'.format(data)", "la méthode `.format` n'est pas autorisée"),
    ("result = '{a}'.format_map(data)", "la méthode `.format_map` n'est pas autorisée"),
    ("result = (x for x in data).gi_frame", "la méthode `.gi_frame` n'est pas autorisée"),
    ("result = (x for x in data).gi_code", "la méthode `.gi_code` n'est pas autorisée"),
    ("result = str.mro()", "la méthode `.mro` n'est pas autorisée"),
    ("result = data.f_globals", "la méthode `.f_globals` n'est pas autorisée"),
    ("result = data.tb_frame", "la méthode `.tb_frame` n'est pas autorisée"),
    ("result = data.close()", "la méthode `.close` n'est pas autorisée"),
    ("result = data.send(None)", "la méthode `.send` n'est pas autorisée"),
    ("result = data.encode()", "la méthode `.encode` n'est pas autorisée"),
    ("result = open('/etc/passwd')", "le nom `open` n'est pas disponible"),
    ("result = eval('1')", "le nom `eval` n'est pas disponible"),
    ("exec('x = 1')", "le nom `exec` n'est pas disponible"),
    ("result = getattr(data, 'x')", "le nom `getattr` n'est pas disponible"),
    ("result = type(data)", "le nom `type` n'est pas disponible"),
    ("result = globals()", "le nom `globals` n'est pas disponible"),
    ("result = vars()", "le nom `vars` n'est pas disponible"),
    ("result = compile('1', 'x', 'eval')", "le nom `compile` n'est pas disponible"),
    ("result = object()", "le nom `object` n'est pas disponible"),
    ("print(data)", "le nom `print` n'est pas disponible"),
    ("input()", "le nom `input` n'est pas disponible"),
    ("breakpoint()", "le nom `breakpoint` n'est pas disponible"),
    ("result = os.environ", "le nom `os` n'est pas disponible"),
    ("result = reslt", "le nom `reslt` n'est pas disponible"),
    ("result = [y for x in data]", "le nom `y` n'est pas disponible"),
    ("result = (", "syntaxe invalide (ligne 1)"),
    ("x = 1\nresult = x +", "syntaxe invalide (ligne 2)"),
    ("return 1", "syntaxe invalide (ligne 1)"),
    ("break", "syntaxe invalide (ligne 1)"),
    ("result = 1\0", "le code contient un caractère nul"),
    ("result = " + "(" * 400 + "1" + ")" * 400, "syntaxe invalide"),
    ("result = " + "-" * 10_000 + "1", "code trop complexe"),
    ("del nothing", "le nom `nothing` n'est pas disponible"),
    ("result = [" + ", ".join(["1"] * 3500) + "]", "code trop long"),
]


def test_the_code_size_limit_is_the_documented_one():
    assert MAX_NODES == 3000


@pytest.mark.parametrize(("code", "message"), REFUSED, ids=[c[0][:40] for c in REFUSED])
def test_everything_outside_the_whitelist_is_refused_with_a_clear_message(code, message):
    assert message in rejection(code)


def test_refusal_messages_never_quote_the_code_literals():
    secret = "hunter2-valeur-secrete-xyz"
    for code in (
        f"x = '{secret}'\nimport os",
        f"result = '{secret}'.format()",
        f"x = '{secret}' +",
    ):
        assert secret not in rejection(code)


# --------------------------------------------------- refusé par défaut, accepté sur demande


def test_python_transformations_are_off_by_default(env):
    env.route("py", transform_python="result = data")
    snapshot = ConfigManager(env.config).reload()
    assert snapshot.errors[0].message.startswith("`transform_python` est désactivé")
    assert len(snapshot.routes) == 0


def test_enabling_python_validates_the_code_at_load_with_a_clear_message(env):
    env.route("good", transform_python=CODE, transform_timeout=0.5)
    env.route("bad", transform_python="import os")
    snapshot = ConfigManager(env.config, allow_python=True).reload()
    assert [route.id for route in snapshot.routes] == ["good"]
    assert snapshot.errors[0].message == (
        "`transform_python` : `import` n'est pas autorisé (ligne 1)"
    )
    route = snapshot.routes.match("GET", "/good").route
    assert route.transform.python == CODE
    assert route.transform.timeout == 0.5
    assert route.transform.compiled is None


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"transform_python": ""}, "texte trop court"),
        ({"transform_python": "x" * 5001}, "texte trop long"),
        ({"transform_python": "result = 1", "transform_timeout": 0}, "doit dépasser"),
        ({"transform_python": "result = 1", "transform_timeout": 11}, "valeur trop grande"),
        ({"transform_python": "result = 1", "transform_timeout": "vite"}, "type incorrect"),
        ({"transform_python": "result = ${secret:X}"}, "pas de ${secret:"),
    ],
)
def test_python_fields_are_checked_by_the_schema(env, fields, message):
    env.route("py", **fields)
    snapshot = ConfigManager(env.config, allow_python=True).reload()
    assert message in snapshot.errors[0].message


def test_the_check_command_follows_the_same_setting_as_the_server(env, monkeypatch, capsys):
    env.route("py", transform_python=CODE)
    monkeypatch.delenv("ALLOW_PYTHON_TRANSFORM", raising=False)
    assert check(env.config) == 1
    assert "transform_python` est désactivé" in capsys.readouterr().err
    monkeypatch.setenv("ALLOW_PYTHON_TRANSFORM", "true")
    assert check(env.config) == 0
    monkeypatch.setenv("ALLOW_PYTHON_TRANSFORM", "peut-être")
    assert check(env.config) == 2
    assert "ALLOW_PYTHON_TRANSFORM" in capsys.readouterr().err


# --------------------------------------------------------------------------- l'exécution


@pytest.fixture
async def runner():
    pool = PythonRunner(memory_mb=512)
    yield pool
    await pool.aclose()


def py(code=CODE, **doc):
    return Transform.from_doc({"transform_python": code, **doc}, allow_python=True)


async def run(runner, data, code=CODE, *, limit=10**6, **doc):
    body = data if isinstance(data, bytes) else json.dumps(data).encode()
    return await reshape(py(code, **doc), body, runner=runner, max_bytes=limit)


async def failure(runner, data, code, **doc) -> str:
    with pytest.raises(TransformError) as caught:
        await run(runner, data, code, **doc)
    return caught.value.reason


@linux_only
async def test_the_python_code_builds_the_list(runner):
    out = json.loads(await run(runner, TEAMS))
    assert out == [
        {"name": "T_Infra", "value": "T_Infra"},
        {"name": "T_Plateforme", "value": "T_Plateforme"},
    ]


@linux_only
async def test_data_and_result_round_trip_unicode_numbers_and_nesting(runner):
    data = {"nom": "café — 日本", "n": 12345678901234567890, "f": 1.5, "l": [None, True, {"k": []}]}
    assert json.loads(await run(runner, data, "result = data")) == data


@linux_only
async def test_the_output_is_compact_json_in_utf8(runner):
    assert await run(runner, {"a": "é"}, "result = data") == '{"a":"é"}'.encode()


@linux_only
async def test_inject_data_applies_after_the_python_code(env, upstream):
    env.route("py", transform_python=CODE, inject_data={"prepend": [{"name": "Tous", "value": ""}]})
    upstream.get("https://up.test/py").respond(json=TEAMS)
    async with running(env, allow_python_transform=True) as gw:
        response = await gw.client.get("/py")
    assert response.status_code == 200
    assert response.json()[0] == {"name": "Tous", "value": ""}
    assert [item["name"] for item in response.json()[1:]] == ["T_Infra", "T_Plateforme"]


@linux_only
async def test_the_regex_helpers(runner):
    code = (
        "result = {'sub': re_sub(r'^T_', '', data), 'found': re_search(r'T_(\\w+)', data),"
        " 'none': re_search(r'zzz', data), 'all': re_findall(r'[A-Z]', data)}"
    )
    assert json.loads(await run(runner, "T_Infra", code)) == {
        "sub": "Infra",
        "found": ["T_Infra", "Infra"],
        "none": None,
        "all": ["T", "I"],
    }


@linux_only
async def test_a_regex_pattern_that_is_too_long_fails_cleanly(runner):
    reason = await failure(runner, "x", f"result = re_sub('{'a' * 301}', '', data)")
    assert reason == "le code a levé ValueError à la ligne 1"


@linux_only
async def test_the_order_of_a_set_does_not_change_between_two_runs(runner):
    code = "result = list({'banane', 'pomme', 'kiwi', 'cerise', 'fraise', 'mangue', 'poire'})"
    assert await run(runner, 1, code) == await run(runner, 1, code)
    other = PythonRunner(memory_mb=512)  # un autre processus, un autre dossier de travail
    try:
        assert await run(runner, 1, code) == await run(other, 1, code)
    finally:
        await other.aclose()


# ---------------------------------------------------------------- les échecs, sans donnée


@linux_only
@pytest.mark.parametrize(
    ("code", "data", "reason"),
    [
        ("result = data[9]", [SENTINEL], "le code a levé IndexError à la ligne 1"),
        ("x = 1\nresult = int(data[0])", [SENTINEL], "le code a levé ValueError à la ligne 2"),
        ("result = data[data['a']]", {"a": SENTINEL}, "le code a levé KeyError à la ligne 1"),
        (
            "def f(x):\n    return x / 0\nresult = f(1)",
            1,
            "le code a levé ZeroDivisionError à la ligne 2",
        ),
        ("result = None.upper()", 1, "le code a levé AttributeError à la ligne 1"),
        ("raise ValueError(data)", SENTINEL, "le code a levé ValueError à la ligne 1"),
        ("def f():\n    return f()\nresult = f()", 1, "le code a levé RecursionError à la ligne 2"),
        ("x = 1", 1, "le code doit définir la variable `result`"),
        ("result = {1, 2}", 1, "`result` contient une valeur qui n'est pas du JSON (type set)"),
        (
            "result = [lambda: 1]",
            1,
            "`result` contient une valeur qui n'est pas du JSON (type function)",
        ),
        ("result = {(1, 2): 3}", 1, "`result` contient une valeur qui n'est pas du JSON"),
        ("result = float('inf')", 1, "nombre invalide (NaN, infini)"),
        ("result = float('nan')", 1, "nombre invalide (NaN, infini)"),
        (
            "a = []\na.append(a)\nresult = a",
            1,
            "nombre invalide (NaN, infini) ou se contient lui-même",
        ),
        (
            "x = []\nfor _ in range(100000):\n    x = [x]\nresult = x",
            1,
            "le résultat est trop imbriqué",
        ),
    ],
)
async def test_a_failing_code_gives_an_error_name_and_a_line_never_data(runner, code, data, reason):
    message = await failure(runner, data, code)
    assert reason in message
    assert SENTINEL not in message


@linux_only
async def test_the_result_none_is_a_failure_like_for_jmespath(runner):
    assert "vide (null)" in await failure(runner, 1, "result = None")


@linux_only
async def test_input_that_is_not_json_is_a_failure(runner):
    assert await failure(runner, f"<html>{SENTINEL}".encode(), "result = data") == (
        "la réponse n'est pas du JSON valide"
    )
    assert "pas du JSON" in await failure(runner, b'{"a": NaN}', "result = data")
    assert "vide" in await failure(runner, b"", "result = data")


@linux_only
async def test_an_infinite_loop_is_killed_at_the_deadline_and_leaves_no_process(
    runner, monkeypatch
):
    pids = []
    original = asyncio.create_subprocess_exec

    async def spy(*args, **kwargs):
        proc = await original(*args, **kwargs)
        pids.append(proc.pid)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    started = asyncio.get_running_loop().time()
    reason = await failure(runner, 1, "while True:\n    pass", transform_timeout=0.4)
    elapsed = asyncio.get_running_loop().time() - started
    assert reason == "délai dépassé (0.4 s)"
    assert elapsed < 1.5  # tué au délai, pas par la limite de temps CPU (2 s)
    assert len(pids) == 1
    with pytest.raises(ProcessLookupError):
        os.kill(pids[0], 0)  # tué ET récupéré : il n'en reste pas même un zombie


@linux_only
async def test_the_group_is_killed_so_nothing_survives_the_deadline(runner):
    # Un code qui tourne longtemps sans boucle infinie visible : un calcul démesuré.
    reason = await failure(runner, 1, "result = 7 ** (10 ** 9)", transform_timeout=0.4)
    assert reason in {"délai dépassé (0.4 s)", "mémoire dépassée (limite : 512 Mo)"}


@linux_only
async def test_a_memory_bomb_is_stopped_by_the_memory_limit(runner):
    started = asyncio.get_running_loop().time()
    assert await failure(runner, 1, "result = 'x' * (10 ** 11)") == (
        "mémoire dépassée (limite : 512 Mo)"
    )
    assert await failure(runner, 1, "result = [0] * (10 ** 10)") == (
        "mémoire dépassée (limite : 512 Mo)"
    )
    assert asyncio.get_running_loop().time() - started < 5


@linux_only
async def test_a_lower_memory_limit_is_applied():
    pool = PythonRunner(memory_mb=64)
    try:
        with pytest.raises(TransformError) as caught:
            await pool.run(
                "result = len('x' * (100 * 1024 * 1024))", b"1", timeout=5, max_bytes=10**6
            )
        assert caught.value.reason == "mémoire dépassée (limite : 64 Mo)"
    finally:
        await pool.aclose()


@linux_only
async def test_a_result_over_the_limit_is_refused(runner):
    assert "dépasse la taille maximale" in await failure(
        runner, 1, "result = 'x' * 100000", limit=1000
    )


async def test_the_output_reader_stops_at_the_limit_or_drains_without_keeping_it():
    async def reader(payload: bytes) -> asyncio.StreamReader:
        stream = asyncio.StreamReader()
        stream.feed_data(payload)
        stream.feed_eof()
        return stream

    assert await _read(await reader(b"x" * 1000), 100, stop=True) == (b"x" * 100, True)
    assert await _read(await reader(b"x" * 200_000), 100, stop=False) == (b"x" * 100, True)
    assert await _read(await reader(b"abc"), 100, stop=True) == (b"abc", False)
    assert await _read(await reader(b""), 100, stop=True) == (b"", False)


async def test_the_output_reader_returns_at_the_limit_without_waiting_for_the_end_of_the_stream():
    stream = asyncio.StreamReader()
    stream.feed_data(b"x" * 1000)  # pas de fin de flux : le processus écrit encore
    result = await asyncio.wait_for(_read(stream, 100, stop=True), 1)
    assert result == (b"x" * 100, True)


async def test_the_overflow_callback_is_called_once_even_if_the_reader_keeps_draining():
    stream = asyncio.StreamReader()
    for _ in range(4):
        stream.feed_data(b"x" * 50_000)
    stream.feed_eof()
    calls = []
    result = await _read(stream, 100, stop=False, on_overflow=lambda: calls.append(1))
    assert result == (b"x" * 100, True)
    assert calls == [1]


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        ({"error": "exception", "detail": "KeyError"}, "le code a levé KeyError"),
        (
            {"error": "exception", "detail": "KeyError", "line": 7},
            "le code a levé KeyError à la ligne 7",
        ),
        ({"error": "exception", "detail": "KeyError", "line": "7"}, "le code a levé KeyError"),
        ({"error": "exception", "detail": "KeyError", "line": None}, "le code a levé KeyError"),
        (
            {"error": "exception", "detail": "pas un nom !", "line": 2},
            "le code a levé ? à la ligne 2",
        ),
        ({"error": "exception", "detail": 12}, "le code a levé ?"),
        ({"error": "memory"}, "mémoire dépassée (limite : 512 Mo)"),
        ({"error": "no_result"}, "le code doit définir la variable `result`"),
        (
            {"error": "not_json", "detail": "set"},
            "`result` contient une valeur qui n'est pas du JSON (type set)",
        ),
        (
            {"error": "not_json", "detail": "pas un nom !"},
            "`result` contient une valeur qui n'est pas du JSON (type ?)",
        ),
        (
            {"error": "invalid_value"},
            "`result` contient un nombre invalide (NaN, infini) ou se contient lui-même",
        ),
        ({"error": "too_big"}, "le résultat dépasse la taille maximale"),
        ({"error": "too_deep"}, "le résultat est trop imbriqué"),
        ({"error": "bad_input"}, "la réponse n'est pas du JSON valide"),
        ({"error": "inconnu"}, "erreur interne du processus de transformation (voir les logs)"),
        ({}, "erreur interne du processus de transformation (voir les logs)"),
    ],
)
def test_the_error_reported_by_the_child_is_explained_in_plain_words(reply, reason):
    assert PythonRunner(memory_mb=512)._explain(reply) == reason


# ------------------------------------------------------------------------- l'isolement


@linux_only
async def test_the_process_starts_isolated_without_environment_in_an_empty_directory(
    runner, monkeypatch
):
    monkeypatch.setenv("APIGW_SECRET_TOKEN", "valeur-secrete-de-test")
    seen = {}
    original = asyncio.create_subprocess_exec

    async def spy(*args, **kwargs):
        seen["args"], seen["kwargs"] = args, kwargs
        seen["files"] = os.listdir(kwargs["cwd"])
        return await original(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    await run(runner, 1, "result = data")
    args, kwargs = seen["args"], seen["kwargs"]
    assert args[0] == sys.executable
    assert args[1:5] == ("-S", "-B", "-s", "-P")
    assert Path(args[5]) == sandbox.CHILD
    assert kwargs["env"] == {"PYTHONHASHSEED": "0"}  # pas un secret, pas même PATH
    assert kwargs["env"] is not os.environ
    assert kwargs["start_new_session"] is True
    assert seen["files"] == []  # dossier de travail vide
    assert not os.access(kwargs["cwd"], os.W_OK | os.X_OK) or Path(kwargs["cwd"]).is_dir()


@linux_only
async def test_the_working_directory_is_removed_on_close():
    pool = PythonRunner(memory_mb=512)
    await pool.run("result = data", b"1", timeout=5, max_bytes=1000)
    workdir = Path(pool._workdir)
    assert workdir.is_dir()
    await pool.aclose()
    assert not workdir.exists()
    await pool.aclose()  # sans effet la seconde fois


@linux_only
async def test_the_child_applies_its_own_system_limits():
    """Le processus enfant abaisse ses limites avant d'exécuter quoi que ce soit (lancé à part)."""
    import resource
    import subprocess

    probe = (
        "import json, sys, resource;"
        "sys.path.insert(0, " + repr(str(Path(sandbox.__file__).parent)) + ");"
        "import sandbox_child as c;"
        "c._apply_limits(256, 5);"
        "names = ['RLIMIT_AS', 'RLIMIT_CPU', 'RLIMIT_FSIZE', 'RLIMIT_NOFILE', 'RLIMIT_CORE',"
        " 'RLIMIT_NPROC'];"
        "print(json.dumps({n: resource.getrlimit(getattr(resource, n)) for n in names}))"
    )
    done = subprocess.run(
        [sys.executable, "-S", "-c", probe], capture_output=True, text=True, check=True
    )
    limits = json.loads(done.stdout)
    assert limits["RLIMIT_AS"] == [256 * 1024 * 1024] * 2
    assert limits["RLIMIT_CPU"] == [5, 5]
    assert limits["RLIMIT_FSIZE"] == [0, 0]
    assert limits["RLIMIT_NOFILE"] == [16, 16]
    assert limits["RLIMIT_CORE"] == [0, 0]
    assert limits["RLIMIT_NPROC"] == [0, 0]  # aucun nouveau processus (hors root)
    assert resource.getrlimit(resource.RLIMIT_FSIZE)[0] != 0  # la gateway, elle, n'est pas limitée


# --------------------------------------------- à plusieurs, et quand le processus se comporte mal


async def test_only_a_few_runs_happen_at_the_same_time(monkeypatch):
    pool = PythonRunner(memory_mb=512, parallel=2)
    active = peak = 0

    async def fake(code, body, timeout, max_bytes):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1
        return 1

    monkeypatch.setattr(pool, "_run", fake)
    results = await asyncio.gather(*(pool.run("", b"", timeout=5, max_bytes=1) for _ in range(8)))
    assert results == [1] * 8
    assert peak == 2


async def test_a_run_that_cannot_get_a_slot_in_time_fails_cleanly(monkeypatch):
    pool = PythonRunner(memory_mb=512, parallel=1)
    monkeypatch.setattr(sandbox, "QUEUE_MIN_WAIT_S", 0.05)

    async def slow(code, body, timeout, max_bytes):
        await asyncio.sleep(0.5)
        return 1

    monkeypatch.setattr(pool, "_run", slow)
    first = asyncio.create_task(pool.run("", b"", timeout=0.05, max_bytes=1))
    await asyncio.sleep(0.01)
    with pytest.raises(TransformError, match="trop de transformations Python en cours"):
        await pool.run("", b"", timeout=0.05, max_bytes=1)
    assert await first == 1
    assert await pool.run("", b"", timeout=0.05, max_bytes=1) == 1  # le créneau est rendu


@linux_only
async def test_a_slot_is_released_after_a_failure(monkeypatch):
    pool = PythonRunner(memory_mb=512, parallel=1)
    try:
        for _ in range(3):
            with pytest.raises(TransformError):
                await pool.run("result = [][1]", b"1", timeout=5, max_bytes=1000)
        assert await pool.run("result = 1", b"1", timeout=5, max_bytes=1000) == 1
    finally:
        await pool.aclose()


def fake_child(tmp_path, source: str) -> Path:
    path = tmp_path / "child.py"
    path.write_text(source)
    return path


@linux_only
@pytest.mark.parametrize(
    ("source", "reason"),
    [
        ("import sys; sys.exit(3)", "s'est arrêté de façon inattendue (code 3)"),
        ("import os, signal; os.kill(os.getpid(), signal.SIGSEGV)", "arrêté (SIGSEGV)"),
        ("import os, signal; os.kill(os.getpid(), signal.SIGKILL)", "arrêté (SIGKILL) : mémoire"),
        ("print('pas du json')", "s'est arrêté de façon inattendue (code 0)"),
        ("print('[1, 2]')", "s'est arrêté de façon inattendue (code 0)"),
        ('print(\'{"error": "inconnu"}\')', "erreur interne du processus de transformation"),
        ('print(\'{"error": "exception", "detail": "pas un nom !"}\')', "a levé ?"),
        (
            'print(\'{"error": "exception", "detail": "KeyError", "line": 7}\')',
            "KeyError à la ligne 7",
        ),
    ],
)
async def test_a_misbehaving_child_is_reported_without_leaking_its_output(
    tmp_path, monkeypatch, caplog, source, reason
):
    monkeypatch.setattr(sandbox, "CHILD", fake_child(tmp_path, source + f"  # {SENTINEL}\n"))
    pool = PythonRunner(memory_mb=512)
    try:
        with caplog.at_level(logging.WARNING):
            with pytest.raises(TransformError) as caught:
                await pool.run("result = 1", b"1", timeout=5, max_bytes=1000)
    finally:
        await pool.aclose()
    assert reason in caught.value.reason


@linux_only
async def test_the_error_output_of_a_dead_child_goes_to_the_logs_not_to_the_client(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(
        sandbox,
        "CHILD",
        fake_child(tmp_path, "import sys; sys.stderr.write('trace-interne'); sys.exit(1)\n"),
    )
    pool = PythonRunner(memory_mb=512)
    try:
        with caplog.at_level(logging.WARNING):
            with pytest.raises(TransformError) as caught:
                await pool.run("result = 1", b"1", timeout=5, max_bytes=1000)
    finally:
        await pool.aclose()
    assert "trace-interne" not in caught.value.message
    record = next(r for r in caplog.records if "sans réponse" in r.getMessage())
    assert (record.returncode, record.stderr) == (1, "trace-interne")


@linux_only
async def test_a_child_that_writes_too_much_is_cut_off(tmp_path, monkeypatch):
    monkeypatch.setattr(
        sandbox, "CHILD", fake_child(tmp_path, "import sys\nsys.stdout.write('x' * 10_000_000)\n")
    )
    pool = PythonRunner(memory_mb=512)
    try:
        with pytest.raises(TransformError, match="dépasse la taille maximale"):
            await pool.run("result = 1", b"1", timeout=5, max_bytes=1000)
    finally:
        await pool.aclose()


@linux_only
async def test_a_child_that_never_reads_its_input_does_not_block_the_gateway(tmp_path, monkeypatch):
    monkeypatch.setattr(
        sandbox, "CHILD", fake_child(tmp_path, "import sys\nsys.stdout.write('{\"ok\": 1}')\n")
    )
    pool = PythonRunner(memory_mb=512)
    try:
        assert await pool.run("result = 1", b"x" * 5_000_000, timeout=5, max_bytes=1000) == 1
    finally:
        await pool.aclose()


@linux_only
async def test_a_child_that_is_very_talkative_on_stderr_still_gets_to_answer(tmp_path, monkeypatch):
    source = "import sys\nsys.stderr.write('e' * 5_000_000)\nsys.stdout.write('{\"ok\": 7}')\n"
    monkeypatch.setattr(sandbox, "CHILD", fake_child(tmp_path, source))
    pool = PythonRunner(memory_mb=512)
    try:
        assert await pool.run("result = 1", b"1", timeout=5, max_bytes=1000) == 7
    finally:
        await pool.aclose()


def process_is_alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):
        return False
    return state not in {"Z", "X"}  # un zombie est mort, il attend seulement d'être récupéré


@linux_only
async def test_the_whole_process_group_is_killed_at_the_deadline(tmp_path, monkeypatch):
    """Un code qui parvient à lancer un petit-enfant ne le laisse pas survivre au délai."""
    source = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen(['sleep', '60'])\n"
        "open(sys.argv[-1] + '.pid', 'w').write(str(child.pid))\n"
        "time.sleep(60)\n"
    )
    script = fake_child(tmp_path, source)
    monkeypatch.setattr(sandbox, "CHILD", script)
    pool = PythonRunner(memory_mb=512)
    grandchild = None
    try:
        with pytest.raises(TransformError, match=r"délai dépassé \(0.5 s\)"):
            await pool.run("result = 1", b"1", timeout=0.5, max_bytes=1000)
        grandchild = int((tmp_path / "child.py.pid").read_text())
        for _ in range(40):  # l'arrêt d'un processus tué n'est pas instantané
            if not process_is_alive(grandchild):
                break
            await asyncio.sleep(0.05)
        assert not process_is_alive(grandchild)
    finally:
        if grandchild is not None and process_is_alive(grandchild):
            os.kill(grandchild, 9)  # ne rien laisser derrière soi, même si le test échoue
        await pool.aclose()


async def test_a_child_that_cannot_be_started_is_a_clean_failure(monkeypatch, caplog):
    async def refuse(*args, **kwargs):
        raise FileNotFoundError(2, "No such file", "/chemin/secret")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", refuse)
    pool = PythonRunner(memory_mb=512)
    try:
        with caplog.at_level(logging.ERROR):
            with pytest.raises(TransformError) as caught:
                await pool.run("result = 1", b"1", timeout=5, max_bytes=1000)
    finally:
        await pool.aclose()
    assert caught.value.reason == "le processus de transformation n'a pas pu démarrer"
    assert "/chemin/secret" not in logged(caplog)


def test_stopped_names_the_signal():
    assert "SIGSEGV" in _stopped(-11)
    assert "SIGKILL" in _stopped(-9) and "mémoire ou temps CPU" in _stopped(-9)
    assert "signal 250" in _stopped(-250)
    assert "code 4" in _stopped(4)
    assert "code None" in _stopped(None)


async def test_reshape_without_a_runner_fails_instead_of_returning_raw_data():
    with pytest.raises(TransformError, match="désactivées"):
        await reshape(py(), b"[]", runner=None, max_bytes=1000)


# ---------------------------------------------------------------- de bout en bout (HTTP)


@linux_only
async def test_a_python_route_answers_through_the_gateway(env, upstream, caplog):
    env.route("py", transform_python=CODE)
    upstream.get("https://up.test/py").respond(json=TEAMS)
    with caplog.at_level(logging.INFO):
        async with running(env, allow_python_transform=True) as gw:
            response = await gw.client.get("/py")
    assert response.status_code == 200
    assert [item["name"] for item in response.json()] == ["T_Infra", "T_Plateforme"]
    line = next(r for r in caplog.records if r.getMessage() == "request")
    assert line.transform == "ok"


@linux_only
async def test_a_failing_python_route_is_a_502_with_no_data_and_no_raw_response(
    env, upstream, caplog
):
    env.route("py", transform_python="result = int(data[0]['x'])")
    upstream.get("https://up.test/py").respond(json=[{"x": SENTINEL}])
    with caplog.at_level(logging.INFO):
        async with running(env, allow_python_transform=True) as gw:
            response = await gw.client.get("/py")
    assert response.status_code == 502
    assert response.json()["error"] == "transform_failed"
    assert "ValueError à la ligne 1" in response.json()["message"]
    assert SENTINEL not in response.text
    assert SENTINEL not in logged(caplog)


@linux_only
async def test_a_python_timeout_is_a_502_and_the_gateway_keeps_serving(env, upstream):
    env.route("slow", transform_python="while True:\n    pass", transform_timeout=0.3)
    env.route("fast", transform_python="result = data")
    upstream.get("https://up.test/slow").respond(json=[1])
    upstream.get("https://up.test/fast").respond(json=[1])
    async with running(env, allow_python_transform=True) as gw:
        slow = await gw.client.get("/slow")
        fast = await gw.client.get("/fast")
    assert slow.status_code == 502
    assert "délai dépassé (0.3 s)" in slow.json()["message"]
    assert fast.json() == [1]


@linux_only
async def test_python_runs_on_cached_responses_too(env, upstream):
    env.route("py", cache_ttl=60, transform_python="result = [len(data)]")
    call = upstream.get("https://up.test/py").respond(json=[1, 2, 3])
    async with running(env, allow_python_transform=True) as gw:
        first, second = await gw.client.get("/py"), await gw.client.get("/py")
    assert (first.json(), second.json()) == ([3], [3])
    assert second.headers["x-gateway-cache"] == "hit"
    assert call.call_count == 1


async def test_without_the_setting_there_is_no_runner_and_the_route_is_not_served(env, upstream):
    env.route("py", transform_python="result = data")
    upstream.get("https://up.test/py").respond(json=[1])
    async with running(env) as gw:
        assert gw.gateway.python is None
        response = await gw.client.get("/py")
        health = (await gw.client.get("/health")).json()
    assert response.status_code == 401  # inconnue : fermée par défaut, comme toute route inconnue
    assert health["routes"]["errors"] == 1


# --------------------------------------------------------- ce que reçoit le processus enfant


@linux_only
async def test_the_child_receives_the_limits_the_code_and_the_raw_body(tmp_path, monkeypatch):
    seen = tmp_path / "seen.json"
    source = (
        "import json, sys\n"
        "header = sys.stdin.buffer.readline()\n"
        "rest = sys.stdin.buffer.read()\n"
        "seen = {'h': json.loads(header), 'r': rest.decode()}\n"
        f"open({str(seen)!r}, 'w').write(json.dumps(seen))\n"
        "sys.stdout.write('{\"ok\": 1}')\n"
    )
    monkeypatch.setattr(sandbox, "CHILD", fake_child(tmp_path, source))
    pool = PythonRunner(memory_mb=300)
    try:
        assert await pool.run("result = 1", b'{"a": 1}\n{"b": 2}', timeout=2.5, max_bytes=777) == 1
    finally:
        await pool.aclose()
    got = json.loads(seen.read_text())
    assert got["h"] == {"code": "result = 1", "memory_mb": 300, "cpu_s": 4, "max_out": 777}
    assert got["r"] == '{"a": 1}\n{"b": 2}'  # le corps arrive tel quel, retours à la ligne compris


DANGEROUS = [
    "open", "eval", "exec", "compile", "__import__", "__build_class__", "getattr", "setattr",
    "delattr", "hasattr", "type", "object", "super", "globals", "locals", "vars", "dir", "print",
    "input", "breakpoint", "help", "memoryview", "bytearray", "bytes", "classmethod", "property",
    "staticmethod", "callable", "id", "hash", "iter", "next", "repr", "format", "ord", "chr",
    "exit", "quit", "__builtins__", "__name__", "__loader__", "__spec__",
]  # fmt: skip


@linux_only
@pytest.mark.parametrize("name", DANGEROUS)
def test_even_if_validation_were_bypassed_the_code_would_not_find_dangerous_names(name):
    """Défense en profondeur : on contourne exprès `validate` et on regarde ce que le code voit."""
    import subprocess

    driver = (
        "import sys;"
        f"sys.path.insert(0, {str(Path(sandbox.__file__).parent)!r});"
        "import sandbox_child as c;"
        f"c.validate = lambda code: compile('result = {name}', '<transform>', 'exec');"
        "sys.exit(c.main())"
    )
    request = json.dumps({"code": "x", "memory_mb": 256, "cpu_s": 5, "max_out": 1000}).encode()
    done = subprocess.run(
        [sys.executable, "-S", "-c", driver], input=request + b"\n1", capture_output=True
    )
    reply = json.loads(done.stdout)
    if name == "__builtins__":  # le dictionnaire réduit existe, mais il n'est pas du JSON
        assert reply["error"] == "not_json"
    else:
        assert reply == {"error": "exception", "detail": "NameError", "line": 1}


def test_the_safe_builtins_do_not_include_anything_that_reaches_the_system():
    from apigw.sandbox_child import SAFE_BUILTINS

    assert not set(SAFE_BUILTINS) & set(DANGEROUS)
    assert {"len", "sorted", "isinstance", "range", "dict", "ValueError"} <= set(SAFE_BUILTINS)


# ------------------------------------------------------------ cache, arrêt de la gateway


@linux_only
async def test_changing_the_python_code_or_its_timeout_keeps_the_cache(env, upstream):
    env.route("py", cache_ttl=60, transform_python="result = [len(data)]")
    call = upstream.get("https://up.test/py").respond(json=[1, 2, 3])
    async with running(env, allow_python_transform=True) as gw:
        await gw.client.get("/py")
        env.route("py", cache_ttl=60, transform_python="result = data", transform_timeout=4)
        await gw.gateway.reload()
        after = await gw.client.get("/py")
    assert (after.json(), after.headers["x-gateway-cache"]) == ([1, 2, 3], "hit")
    assert call.call_count == 1


@linux_only
async def test_stopping_the_gateway_removes_the_sandbox_working_directory(env, upstream):
    env.route("py", transform_python="result = data")
    upstream.get("https://up.test/py").respond(json=[1])
    async with running(env, allow_python_transform=True) as gw:
        await gw.client.get("/py")
        workdir = Path(gw.gateway.python._workdir)
        assert workdir.is_dir()
    assert not workdir.exists()


@linux_only
async def test_the_gateway_gives_the_runner_the_configured_memory_limit(env, upstream):
    env.route("py", transform_python="result = len('x' * (100 * 1024 * 1024))")
    upstream.get("https://up.test/py").respond(json=[1])
    async with running(env, allow_python_transform=True, python_transform_mb=64) as gw:
        assert gw.gateway.python.memory_mb == 64
        response = await gw.client.get("/py")
    assert response.status_code == 502
    assert "mémoire dépassée (limite : 64 Mo)" in response.json()["message"]


# ------------------------------------------------------ la liste blanche elle-même


def test_every_allowed_method_is_a_real_method_of_a_plain_type():
    from apigw.sandbox_child import ALLOWED_ATTRIBUTES

    for name in ALLOWED_ATTRIBUTES:
        assert not name.startswith("_")
        assert any(hasattr(kind, name) for kind in (str, list, dict, set)), name


def test_no_allowed_method_reads_attributes_or_reaches_frames():
    from apigw.sandbox_child import ALLOWED_ATTRIBUTES

    reaching_out = {
        "format", "format_map", "encode", "decode", "translate", "maketrans", "mro",
        "send", "throw", "close", "gi_frame", "gi_code", "cr_frame", "f_back", "f_globals",
        "f_locals", "f_builtins", "tb_frame", "tb_next", "co_consts", "with_traceback",
        "add_note", "args", "real", "imag", "to_bytes", "from_bytes", "hex", "fromhex",
    }  # fmt: skip
    assert not ALLOWED_ATTRIBUTES & reaching_out


def test_the_allowed_syntax_has_no_statement_that_reaches_outside():
    import ast

    from apigw.sandbox_child import ALLOWED_NODES

    forbidden = {
        ast.Import, ast.ImportFrom, ast.ClassDef, ast.With, ast.AsyncWith, ast.AsyncFor,
        ast.AsyncFunctionDef, ast.Global, ast.Nonlocal, ast.Await, ast.Yield, ast.YieldFrom,
        ast.Match, ast.AnnAssign, ast.TryStar, ast.LShift, ast.RShift, ast.MatMult,
    }  # fmt: skip
    assert not ALLOWED_NODES & forbidden


# ---------------------------------------------- attente d'un créneau, limites proches


async def test_a_run_waits_for_a_free_slot_even_with_a_short_deadline(monkeypatch):
    pool = PythonRunner(memory_mb=512, parallel=1)
    monkeypatch.setattr(sandbox, "QUEUE_MIN_WAIT_S", 0.6)

    async def slow(code, body, timeout, max_bytes):
        await asyncio.sleep(0.15)
        return 1

    monkeypatch.setattr(pool, "_run", slow)
    first = asyncio.create_task(pool.run("", b"", timeout=0.01, max_bytes=1))
    await asyncio.sleep(0.01)
    assert await pool.run("", b"", timeout=0.01, max_bytes=1) == 1  # a patienté, sans échouer
    assert await first == 1


@linux_only
async def test_a_result_just_under_the_limit_is_accepted(runner):
    assert await run(runner, 1, "result = 'x' * 80", limit=100) == b'"' + b"x" * 80 + b'"'
    assert "dépasse" in await failure(runner, 1, "result = 'x' * 95", limit=100)


@linux_only
@pytest.mark.parametrize("error", ["setup", "rejected"])
async def test_a_child_that_cannot_apply_the_code_is_logged_as_an_error(
    tmp_path, monkeypatch, caplog, error
):
    reply = json.dumps({"error": error, "detail": "OSError"})
    monkeypatch.setattr(
        sandbox, "CHILD", fake_child(tmp_path, f"import sys\nsys.stdout.write({reply!r})\n")
    )
    pool = PythonRunner(memory_mb=512)
    try:
        with caplog.at_level(logging.ERROR):
            with pytest.raises(TransformError) as caught:
                await pool.run("result = 1", b"1", timeout=5, max_bytes=1000)
    finally:
        await pool.aclose()
    assert "erreur interne du processus de transformation" in caught.value.reason
    record = next(r for r in caplog.records if "n'a pas pu appliquer le code" in r.getMessage())
    assert (record.error, record.detail) == (error, "OSError")
