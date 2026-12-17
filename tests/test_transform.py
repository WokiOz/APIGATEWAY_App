"""Transformation JMESPath et inject_data : remodeler la réponse, jamais de données brutes en cas
d'échec, et le même code pour l'amont et le cache."""

import json
import logging
from pathlib import Path

import pytest
from helpers import logged, running
from jmespath import exceptions as jmes_errors

from apigw.config import ConfigManager
from apigw.transform import InvalidTransform, Transform, TransformError, reshape

pytestmark = pytest.mark.anyio

SENTINEL = "DONNEE-SENSIBLE-4242"  # ne doit jamais apparaître dans une erreur ni dans les logs

TEAMS = [
    {
        "name": "backend",
        "slug": "backend",
        "parent": {"name": "T_Plateforme", "slug": "t-plateforme"},
    },
    {
        "name": "frontend",
        "slug": "frontend",
        "parent": {"name": "T_Plateforme", "slug": "t-plateforme"},
    },
    {"name": "ops", "slug": "ops", "parent": {"name": "T_Infra", "slug": "t-infra"}},
    {"name": "compta", "slug": "compta", "parent": None},
    {"name": "autre", "slug": "autre", "parent": {"name": "Autre", "slug": "autre"}},
    {"name": "seule", "slug": "seule"},  # pas de clé « parent » du tout
]
PARENTS = (
    "[?parent && starts_with(parent.name, 'T_')].parent"
    " | unique_by(@, &slug) | sort_by(@, &name)[*].{name: name, value: slug}"
)
TOUS = {"name": "Tous", "value": ""}
EXPECTED = [
    {"name": "T_Infra", "value": "t-infra"},
    {"name": "T_Plateforme", "value": "t-plateforme"},
]


def spec(**doc):
    found = Transform.from_doc(doc, allow_python=False)
    assert found is not None
    return found


async def shaped(data, **doc):
    """Le corps renvoyé pour ces données JSON (ou le texte brut si on passe des octets)."""
    body = data if isinstance(data, bytes) else json.dumps(data).encode()
    out = await reshape(spec(**doc), body, runner=None, max_bytes=10_000_000)
    return json.loads(out)


def served_from(response):
    return response.headers.get("x-gateway-cache")


def cache_files(env):
    return sorted(env.cache.glob("*/*.cache"))


# ------------------------------------------------------- le besoin réel : les équipes GitHub


async def test_github_teams_become_a_deduplicated_name_value_list(env, upstream):
    env.route("teams", transform=PARENTS)
    upstream.get("https://up.test/teams").respond(json=TEAMS, headers={"X-Secret-Up": "no"})
    async with running(env) as gw:
        response = await gw.client.get("/teams")
    assert response.status_code == 200
    assert response.json() == EXPECTED
    assert response.headers["content-type"] == "application/json"
    assert "x-secret-up" not in response.headers


async def test_inject_data_puts_a_fixed_option_in_front_of_the_list(env, upstream):
    env.route(
        "teams",
        transform=PARENTS,
        inject_data={"prepend": [TOUS], "append": [{"name": "Autre", "value": "autre"}]},
    )
    upstream.get("https://up.test/teams").respond(json=TEAMS)
    async with running(env) as gw:
        response = await gw.client.get("/teams")
    assert response.json() == [TOUS, *EXPECTED, {"name": "Autre", "value": "autre"}]


async def test_inject_data_alone_adds_to_the_list_as_it_is(env, upstream):
    env.route("plain", inject_data={"prepend": [TOUS]})
    upstream.get("https://up.test/plain").respond(json=[{"name": "a", "value": "1"}])
    async with running(env) as gw:
        response = await gw.client.get("/plain")
    assert response.json() == [TOUS, {"name": "a", "value": "1"}]


async def test_the_injected_items_are_not_run_through_the_transformation(env, upstream):
    env.route("t", transform="[*].name", inject_data={"prepend": [{"name": "x", "extra": 1}]})
    upstream.get("https://up.test/t").respond(json=[{"name": "a"}])
    async with running(env) as gw:
        response = await gw.client.get("/t")
    assert response.json() == [{"name": "x", "extra": 1}, "a"]


async def test_an_empty_list_is_a_valid_result_and_inject_data_still_applies(env, upstream):
    env.route("t", transform="[?name == 'zzz']", inject_data={"prepend": [TOUS]})
    upstream.get("https://up.test/t").respond(json=[{"name": "a"}])
    env.route("u", transform="[?name == 'zzz']")
    upstream.get("https://up.test/u").respond(json=[{"name": "a"}])
    async with running(env) as gw:
        with_inject, bare = await gw.client.get("/t"), await gw.client.get("/u")
    assert with_inject.json() == [TOUS]
    assert (bare.status_code, bare.json()) == (200, [])


async def test_the_example_route_builds_the_expected_list_from_real_looking_data():
    manager = ConfigManager(Path(__file__).parent.parent / "config")
    snapshot = manager.reload()
    route = next(r for r in snapshot.routes if r.id == "github/org-teams")
    assert route.transform is not None
    out = json.loads(
        await reshape(route.transform, json.dumps(TEAMS).encode(), runner=None, max_bytes=10**7)
    )
    assert out[0] == {"name": "Tous", "value": ""}
    assert out[1:] == EXPECTED


# --------------------------------------------------------------- les fonctions ajoutées


@pytest.mark.parametrize(
    ("expression", "data", "expected"),
    [
        ("unique(@)", [3, 1, 3, 2, 1], [3, 1, 2]),
        ("unique(@)", [{"a": 1, "b": 2}, {"b": 2, "a": 1}, {"a": 1}], [{"a": 1, "b": 2}, {"a": 1}]),
        ("unique(@)", [1, True, "1", 1.5, None, None], [1, True, "1", 1.5, None]),
        ("unique(@)", [], []),
        (
            "unique_by(@, &k)",
            [{"k": 1, "v": "a"}, {"k": 1, "v": "b"}, {"k": 2, "v": "c"}],
            [{"k": 1, "v": "a"}, {"k": 2, "v": "c"}],
        ),
        ("unique_by(@, &k)", [{"v": 1}, {"v": 2}, {"k": 1}], [{"v": 1}, {"k": 1}]),
        ("[*].lower(@)", ["AbC", "É"], ["abc", "é"]),
        ("[*].upper(@)", ["abc"], ["ABC"]),
        ("[*].trim(@)", ["  a b \n"], ["a b"]),
        ("[*].strip_prefix(@, 'T_')", ["T_a", "T_T_b", "c"], ["a", "T_b", "c"]),
        ("[*].strip_suffix(@, '-x')", ["a-x", "b", "-x-x"], ["a", "b", "-x"]),
        ("[*].replace(@, '_', ' ')", ["a_b_c"], ["a b c"]),
        ("[*].replace(@, '', 'x')", ["abc"], ["abc"]),
        ("split(@, ',')", "a,b,,c", ["a", "b", "", "c"]),
        ("split(@, '')", "abc", ["a", "b", "c"]),
    ],
)
async def test_added_functions(expression, data, expected):
    assert await shaped(data, transform=expression) == expected


@pytest.mark.parametrize(
    ("expression", "data", "expected"),
    [
        ("[?active].name", [{"name": "a", "active": True}, {"name": "b", "active": False}], ["a"]),
        ("map(&name, @)", [{"name": "a"}, {"name": "b"}], ["a", "b"]),
        ("sort_by(@, &n)[*].n", [{"n": 2}, {"n": 1}], [1, 2]),
        ("{total: length(@), first: [0].n}", [{"n": 7}, {"n": 8}], {"total": 2, "first": 7}),
        ("merge(a, b)", {"a": {"x": 1}, "b": {"y": 2}}, {"x": 1, "y": 2}),
        ("not_null(a, b, 'défaut')", {"a": None}, "défaut"),
        ("items[].{id: id}", {"items": [{"id": 1, "x": 0}, {"id": 2}]}, [{"id": 1}, {"id": 2}]),
    ],
)
async def test_standard_jmespath_still_works(expression, data, expected):
    assert await shaped(data, transform=expression) == expected


async def test_an_allowed_deep_expression_runs_without_hitting_the_recursion_limit():
    deepest_allowed = "abs(" * 99 + "@" + ")" * 99
    assert await shaped(-1, transform=deepest_allowed) == 1


async def test_unicode_is_kept_readable_and_lone_surrogates_stay_escaped():
    out = await reshape(
        spec(transform="[*].n"),
        json.dumps([{"n": "café — 日本"}]).encode(),
        runner=None,
        max_bytes=10**6,
    )
    assert out == '["café — 日本"]'.encode()
    broken = await reshape(
        spec(transform="[*].n"), b'[{"n": "a\\ud800b"}]', runner=None, max_bytes=10**6
    )
    assert json.loads(broken) == ["a\ud800b"]  # JSON valide, l'échappement est conservé


async def test_output_is_compact_json():
    out = await reshape(spec(transform="@"), b'{ "a" : [ 1 , 2 ] }', runner=None, max_bytes=10**6)
    assert out == b'{"a":[1,2]}'


# ------------------------------------------------------- une erreur n'est jamais un 200


FAILURES = [
    pytest.param(
        "a",
        f"<html>{SENTINEL}</html>".encode(),
        "la réponse n'est pas du JSON valide",
        id="not-json",
    ),
    pytest.param("a", b"", "la réponse est vide", id="empty-body"),
    pytest.param("a", b"   \n", "la réponse est vide", id="blank-body"),
    pytest.param("missing.path", {"x": SENTINEL}, "vide (null)", id="path-not-found"),
    pytest.param("sort(@)", {"k": SENTINEL}, "la fonction sort() attend", id="wrong-type"),
    pytest.param(
        "sort(@)",
        [{"k": SENTINEL}],
        "attend un tableau de chaînes ou un tableau de nombres, reçu un objet",
        id="element-type",
    ),
    pytest.param("sum(a)", {"a": SENTINEL}, "la fonction sum() attend", id="sum-of-string"),
    pytest.param(
        "a",
        f'{{"a": NaN, "s": "{SENTINEL}"}}'.encode(),
        "la réponse n'est pas du JSON valide",
        id="nan",
    ),
    pytest.param(
        "a",
        b'{"a": ' + b"9" * 5000 + f', "s": "{SENTINEL}"}}'.encode(),
        "la réponse n'est pas du JSON valide",
        id="huge-integer",
    ),
    pytest.param(
        "a",
        b"[" * 200_000 + f'"{SENTINEL}"'.encode() + b"]" * 200_000,
        "trop imbriquée",
        id="too-deep",
    ),
]


@pytest.mark.parametrize(("expression", "upstream_body", "reason"), FAILURES)
async def test_a_failing_transformation_is_a_502_with_no_data_and_no_raw_response(
    env, upstream, caplog, expression, upstream_body, reason
):
    env.route("t", transform=expression)
    if isinstance(upstream_body, bytes):
        upstream.get("https://up.test/t").respond(content=upstream_body)
    else:
        upstream.get("https://up.test/t").respond(json=upstream_body)
    with caplog.at_level(logging.INFO):
        async with running(env) as gw:
            response = await gw.client.get("/t")
    assert response.status_code == 502
    body = response.json()
    assert body["error"] == "transform_failed"
    assert reason in body["message"]
    assert body["request_id"] == response.headers["x-request-id"]
    assert SENTINEL not in response.text
    assert SENTINEL not in logged(caplog)
    record = next(r for r in caplog.records if r.getMessage() == "transformation en échec")
    assert record.levelno == logging.WARNING
    assert (record.route, record.reason) == (
        "t",
        body["message"].split(" : ", 1)[1].split(". Transmettez")[0],
    )
    request_line = next(r for r in caplog.records if r.getMessage() == "request")
    assert (request_line.status, request_line.transform) == (502, "failed")


async def test_inject_data_needs_a_list(env, upstream):
    env.route("t", transform="@", inject_data={"prepend": [TOUS]})
    upstream.get("https://up.test/t").respond(json={"k": SENTINEL})
    async with running(env) as gw:
        response = await gw.client.get("/t")
    assert response.status_code == 502
    assert "inject_data demande une liste, le résultat est un objet" in response.json()["message"]
    assert SENTINEL not in response.text


async def test_inject_data_needs_a_list_even_for_a_plain_value(env, upstream):
    env.route("t", transform="length(@)", inject_data={"append": [TOUS]})
    upstream.get("https://up.test/t").respond(json=[1, 2, 3])
    async with running(env) as gw:
        response = await gw.client.get("/t")
    assert response.status_code == 502
    assert "le résultat est une valeur simple" in response.json()["message"]


async def test_a_result_larger_than_the_limit_is_refused(env, upstream):
    env.route("t", transform="[@, @, @, @]")
    upstream.get("https://up.test/t").respond(json=["x" * 300_000])
    async with running(env, max_upstream_mb=1) as gw:
        response = await gw.client.get("/t")
    assert response.status_code == 502
    assert "dépasse la taille maximale" in response.json()["message"]


async def test_an_unexpected_bug_in_the_transformation_is_a_500_not_the_raw_data(
    env, upstream, monkeypatch, caplog
):
    def boom(spec, body, max_bytes):
        raise RuntimeError(SENTINEL)

    monkeypatch.setattr("apigw.transform._jmespath_chain", boom)
    env.route("t", transform="a")
    upstream.get("https://up.test/t").respond(json={"a": SENTINEL})
    async with running(env) as gw:
        response = await gw.client.get("/t")
    assert response.status_code == 500
    assert response.json()["error"] == "internal_error"
    assert SENTINEL not in response.text


# ----------------------------------------------- les erreurs de l'amont ne sont pas transformées


@pytest.mark.parametrize("status", [400, 404, 429, 500, 503])
async def test_an_upstream_error_is_relayed_as_it_is(env, upstream, status):
    env.route("t", transform="[*].name", inject_data={"prepend": [TOUS]}, retries=0)
    upstream.get("https://up.test/t").respond(status, json={"message": "Not Found"})
    async with running(env) as gw:
        response = await gw.client.get("/t")
    assert response.status_code == status
    assert response.json() == {"message": "Not Found"}


async def test_a_2xx_without_content_cannot_be_transformed(env, upstream):
    env.route("t", transform="a")
    upstream.get("https://up.test/t").respond(204)
    async with running(env) as gw:
        response = await gw.client.get("/t")
    assert response.status_code == 502
    assert "la réponse est vide" in response.json()["message"]


async def test_a_redirect_is_still_a_clear_502_not_a_transform_failure(env, upstream):
    env.route("t", transform="a")
    upstream.get("https://up.test/t").respond(302, headers={"Location": "https://elsewhere.test"})
    async with running(env) as gw:
        response = await gw.client.get("/t")
    assert response.json()["error"] == "upstream_redirect"


# --------------------------------------------------------------------- cache et pagination


async def test_the_cache_keeps_the_raw_response_and_the_transformation_runs_on_every_hit(
    env, upstream
):
    env.route("t", cache_ttl=60, transform="[*].name")
    call = upstream.get("https://up.test/t").respond(json=[{"name": "a", "brut": "champ-brut"}])
    async with running(env) as gw:
        first, second = await gw.client.get("/t"), await gw.client.get("/t")
    assert (served_from(first), served_from(second)) == ("miss", "hit")
    assert first.json() == second.json() == ["a"]
    assert call.call_count == 1
    assert b"champ-brut" in b"".join(path.read_bytes() for path in cache_files(env))


async def test_changing_only_the_transformation_keeps_the_cache(env, upstream):
    env.route("t", cache_ttl=60, transform="[*].name")
    call = upstream.get("https://up.test/t").respond(json=[{"name": "a", "id": 1}])
    async with running(env) as gw:
        await gw.client.get("/t")
        env.route(
            "t",
            cache_ttl=60,
            transform="[*].id",
            inject_data={"append": [0]},
            description="v2",
            **{"$schema": "../../schema/route.json"},
        )
        await gw.gateway.reload()
        assert cache_files(env)
        after = await gw.client.get("/t")
    assert served_from(after) == "hit"
    assert after.json() == [1, 0]
    assert call.call_count == 1


async def test_changing_the_upstream_part_empties_the_cache(env, upstream):
    env.route("t", cache_ttl=60, transform="[*].name")
    call = upstream.get("https://up.test/t").respond(json=[{"name": "a"}])
    async with running(env) as gw:
        await gw.client.get("/t")
        env.route("t", cache_ttl=60, transform="[*].name", headers={"X-Plus": "1"})
        await gw.gateway.reload()
        assert not cache_files(env)
        after = await gw.client.get("/t")
    assert served_from(after) == "miss"
    assert call.call_count == 2


async def test_removing_the_transformation_serves_the_cached_raw_data(env, upstream):
    env.route("t", cache_ttl=60, transform="[*].name")
    upstream.get("https://up.test/t").respond(json=[{"name": "a"}])
    async with running(env) as gw:
        await gw.client.get("/t")
        env.route("t", cache_ttl=60)
        await gw.gateway.reload()
        after = await gw.client.get("/t")
    assert served_from(after) == "hit"
    assert after.json() == [{"name": "a"}]


async def test_a_failing_transformation_on_a_cached_response_is_still_a_502(env, upstream, caplog):
    env.route("t", cache_ttl=60, transform="sum(@)")
    call = upstream.get("https://up.test/t").respond(json=[{"name": SENTINEL}])
    with caplog.at_level(logging.INFO):
        async with running(env) as gw:
            first, second = await gw.client.get("/t"), await gw.client.get("/t")
    assert (first.status_code, second.status_code) == (502, 502)
    assert call.call_count == 1  # la réponse brute est bien en cache, mais jamais servie
    lines = [r for r in caplog.records if r.getMessage() == "request"]
    assert [line.cache for line in lines] == ["miss", "hit"]
    assert SENTINEL not in second.text
    assert SENTINEL not in logged(caplog)


async def test_the_transformation_applies_to_the_aggregated_pages(env, upstream):
    env.route(
        "t", pagination={"method": "link_header"}, transform="[*].id", inject_data={"prepend": [0]}
    )
    upstream.get("https://up.test/t", params={"page": "2"}).respond(json=[{"id": 3}])
    upstream.get("https://up.test/t").respond(
        json=[{"id": 1}, {"id": 2}],
        headers={"Link": '<https://up.test/t?page=2>; rel="next"'},
    )
    async with running(env) as gw:
        response = await gw.client.get("/t")
    assert response.json() == [0, 1, 2, 3]


async def test_a_partial_pagination_result_is_still_transformed_and_flagged(env, upstream):
    env.route(
        "t",
        pagination={"method": "link_header", "max_pages": 1, "on_partial": "header"},
        transform="[*].id",
    )
    upstream.get("https://up.test/t").respond(
        json=[{"id": 1}], headers={"Link": '<https://up.test/t?page=2>; rel="next"'}
    )
    async with running(env) as gw:
        response = await gw.client.get("/t")
    assert response.json() == [1]
    assert response.headers["x-gateway-partial"] == "true"


# -------------------------------------------------------------------------- logs et sécurité


async def test_a_successful_transformation_is_visible_in_the_access_log(env, upstream, caplog):
    env.route("t", transform="[*].name")
    upstream.get("https://up.test/t").respond(json=[{"name": "a"}])
    with caplog.at_level(logging.INFO):
        async with running(env) as gw:
            await gw.client.get("/t")
    line = next(r for r in caplog.records if r.getMessage() == "request")
    assert line.transform == "ok"
    assert line.transform_ms >= 0
    assert not any(r.getMessage() == "transformation en échec" for r in caplog.records)


async def test_a_route_without_transformation_is_not_reformatted(env, upstream):
    env.route("t")
    upstream.get("https://up.test/t").respond(
        content=b'{ "a" :  1 }', headers={"Content-Type": "application/vnd.x+json"}
    )
    async with running(env) as gw:
        response = await gw.client.get("/t")
    assert response.content == b'{ "a" :  1 }'
    assert response.headers["content-type"] == "application/vnd.x+json"


# ----------------------------------------------------------------- refus au chargement


def load(env, **fields):
    env.route("r", **fields)
    return ConfigManager(env.config).reload()


def only_error(snapshot):
    assert [r.id for r in snapshot.routes] == []
    return snapshot.errors[0].message


REFUSED = [
    pytest.param({"transform": "[*"}, "expression incomplète", id="incomplete"),
    pytest.param({"transform": "a b"}, "expression JMESPath invalide (colonne 3)", id="syntax"),
    pytest.param({"transform": "a |"}, "expression incomplète", id="trailing-pipe"),
    pytest.param({"transform": ""}, "texte trop court", id="empty"),
    pytest.param({"transform": "   "}, "`transform` : expression incomplète", id="blank"),
    pytest.param({"transform": "x" * 2001}, "texte trop long", id="too-long"),
    pytest.param({"transform": 5}, "type incorrect", id="not-a-string"),
    pytest.param(
        {"transform": "nope(@)"}, "la fonction nope() n'existe pas", id="unknown-function"
    ),
    pytest.param(
        {"transform": "sort(@, @)"}, "sort() attend 1 argument(s), 2 donné(s)", id="too-many"
    ),
    pytest.param({"transform": "starts_with(a)"}, "starts_with() attend 2", id="too-few"),
    pytest.param({"transform": "not_null()"}, "not_null() attend au moins 1", id="variadic-min"),
    pytest.param({"transform": "[*].replace(@, 'a')"}, "replace() attend 3", id="custom-arity"),
    pytest.param(
        {"transform": "a[?nope(b)]"}, "la fonction nope() n'existe pas", id="nested-unknown"
    ),
    pytest.param({"transform": "abs(" * 100 + "@" + ")" * 100}, "trop imbriquée", id="deep"),
    pytest.param(
        {"transform": "a", "transform_python": "result = 1"}, "exclusifs", id="both-kinds"
    ),
    pytest.param(
        {"transform_timeout": 3}, "n'a de sens qu'avec `transform_python`", id="lone-timeout"
    ),
    pytest.param(
        {"transform": "a", "transform_timeout": 3},
        "n'a de sens qu'avec",
        id="timeout-with-jmespath",
    ),
    pytest.param({"inject_data": {}}, "objet trop court", id="inject-empty"),
    pytest.param({"inject_data": {"prepend": []}}, "liste trop courte", id="inject-empty-list"),
    pytest.param({"inject_data": {"middle": [1]}}, "champ inconnu", id="inject-unknown-key"),
    pytest.param({"inject_data": {"prepend": 1}}, "type incorrect", id="inject-not-a-list"),
    pytest.param(
        {"inject_data": {"prepend": list(range(101))}}, "trop longue", id="inject-100-max"
    ),
    pytest.param({"transform": "a", "transform_zzz": 1}, "champ inconnu", id="unknown-field"),
    pytest.param({"transform": "a.${secret:TOKEN}"}, "pas de ${secret:", id="secret-in-transform"),
    pytest.param(
        {"inject_data": {"prepend": [{"k": "${secret:TOKEN}"}]}},
        "pas de ${secret:",
        id="secret-in-inject",
    ),
    pytest.param(
        {"inject_data": {"prepend": [{"k": "${secret:"}]}}, "pas de ${secret:", id="half-secret"
    ),
]


@pytest.mark.parametrize(("fields", "message"), REFUSED)
def test_invalid_transformations_are_refused_at_load_with_a_clear_message(env, fields, message):
    assert message in only_error(load(env, **fields))


def test_load_errors_never_quote_the_expression(env):
    snapshot = load(env, transform="starts_with('hunter2-valeur-secrete-xyz')")
    message = only_error(snapshot)
    assert "starts_with() attend 2" in message
    assert "hunter2" not in message
    snapshot = load(env, transform="foo('hunter2-valeur-secrete-xyz' bar")
    assert "hunter2" not in only_error(snapshot)
    snapshot = load(env, transform_python="x = 'hunter2-valeur-secrete-xyz'")
    assert "hunter2" not in only_error(snapshot)


def test_python_transformations_are_refused_unless_the_gateway_allows_them(env):
    message = only_error(load(env, transform_python="result = data"))
    assert "ALLOW_PYTHON_TRANSFORM=true" in message
    env.route("r", transform_python="result = data")
    allowed = ConfigManager(env.config, allow_python=True).reload()
    assert [r.id for r in allowed.routes] == ["r"]


def test_a_valid_route_exposes_its_compiled_transformation(env):
    snapshot = load(env, transform=PARENTS, inject_data={"prepend": [TOUS], "append": [TOUS]})
    route = snapshot.routes.match("GET", "/r").route
    assert route.transform.expression == PARENTS
    assert route.transform.compiled is not None
    assert route.transform.prepend == (TOUS,)
    assert route.transform.append == (TOUS,)
    assert route.transform.python is None


def test_a_route_without_any_transformation_has_none(env):
    assert load(env).routes.match("GET", "/r").route.transform is None


def test_a_transformation_error_carries_a_reason_without_data():
    error = TransformError("raison")
    assert (error.status, error.code, error.reason) == (502, "transform_failed", "raison")
    assert "raison" in error.message


def test_an_empty_expression_is_refused_even_without_the_schema():
    with pytest.raises(InvalidTransform, match="expression vide"):
        Transform.from_doc({"transform": ""}, allow_python=False)


def test_invalid_transform_is_a_value_error():
    with pytest.raises(InvalidTransform):
        Transform.from_doc({"transform": "nope(@)"}, allow_python=False)


class _Exploding:
    """Une expression compilée qui échoue de la façon choisie, avec une donnée dans le message."""

    def __init__(self, error):
        self.error = error

    def search(self, data, options=None):
        raise self.error


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (jmes_errors.JMESPathError(f"boom {SENTINEL}"), "l'expression a échoué (JMESPathError)"),
        (jmes_errors.UnknownFunctionError(f"nope {SENTINEL}"), "(UnknownFunctionError)"),
        (RecursionError(SENTINEL), "l'expression est trop imbriquée pour ces données"),
    ],
)
async def test_an_unexpected_jmespath_failure_is_a_502_naming_the_class_not_the_message(
    error, reason
):
    broken = Transform(expression="x", compiled=_Exploding(error))
    with pytest.raises(TransformError) as caught:
        await reshape(broken, b"[1]", runner=None, max_bytes=1000)
    assert reason in caught.value.reason
    assert SENTINEL not in caught.value.reason
