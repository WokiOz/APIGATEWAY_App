"""Validation à la lecture : cache_ttl, retries et pagination. Ce qui n'a pas de sens est refusé."""

import json

import pytest

from apigw.config import ConfigManager


def load(env):
    return ConfigManager(env.config).reload()


def refusal(env, **fields):
    env.route("r", **fields)
    snapshot = load(env)
    assert len(snapshot.errors) == 1, "la route aurait dû être refusée"
    assert not snapshot.routes
    return snapshot.errors[0].message


FULL = {
    "cache_ttl": 300,
    "cache_errors": True,
    "retries": 3,
    "pagination": {
        "method": "cursor",
        "items_path": "results",
        "next_cursor_path": "meta.next",
        "cursor_param": "after",
        "max_pages": 20,
        "page_size": 50,
        "size_param": "limit",
        "on_partial": "header",
        "timeout": 60,
    },
}


def test_a_route_with_every_new_option_is_loaded(env):
    env.route("r", **FULL)
    snapshot = load(env)
    assert snapshot.errors == ()
    (route,) = snapshot.routes
    assert (route.cache_ttl, route.cache_errors, route.retries) == (300, True, 3)
    spec = route.pagination
    assert (spec.method, spec.max_pages, spec.page_size, spec.size_param) == (
        "cursor",
        20,
        50,
        "limit",
    )
    assert (spec.items_path, spec.next_cursor_path, spec.cursor_param) == (
        "results",
        "meta.next",
        "after",
    )
    assert (spec.on_partial, spec.timeout) == ("header", 60)


def test_the_defaults_are_the_documented_ones(env):
    env.route("r", pagination={"method": "link_header"})
    (route,) = load(env).routes
    assert (route.cache_ttl, route.cache_errors, route.retries) == (None, False, None)
    spec = route.pagination
    assert (spec.max_pages, spec.page_size, spec.on_partial, spec.timeout) == (
        100,
        None,
        "error",
        120,
    )
    assert (spec.size_param, spec.page_param, spec.start) == ("per_page", "page", 1)
    assert (spec.offset_param, spec.limit_param, spec.cursor_param) == ("offset", "limit", "cursor")


# ----------------------------------------------------------------------- cohérence entre champs


def test_cache_errors_needs_cache_ttl(env):
    assert "cache_errors" in refusal(env, cache_errors=True)


@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE"])
def test_a_route_that_modifies_is_never_cached(env, method):
    assert "cache_ttl" in refusal(env, methods=[method], cache_ttl=60)


def test_the_method_sent_upstream_is_what_counts_for_the_cache(env):
    assert "cache_ttl" in refusal(env, methods=["POST"], upstream_method="DELETE", cache_ttl=60)


@pytest.mark.parametrize("methods", [["GET"], ["POST"], ["GET", "POST"]])
def test_get_and_post_routes_may_be_cached(env, methods):
    env.route("r", methods=methods, cache_ttl=60)
    assert load(env).errors == ()


@pytest.mark.parametrize("methods", [["POST"], ["PATCH"], ["POST", "PATCH"]])
def test_retries_are_refused_where_nothing_may_be_replayed(env, methods):
    assert "retries" in refusal(env, methods=methods, retries=2)


@pytest.mark.parametrize(
    "fields",
    [
        {"methods": ["POST"], "retries": 0},
        {"methods": ["POST"]},  # pas de retries : jamais rejoué, rien à refuser
        {"methods": ["GET", "POST"], "retries": 2},  # le GET est rejoué, le POST ne l'est pas
        {"methods": ["PUT"], "retries": 2},
        {"methods": ["DELETE"], "retries": 5},
        {"methods": ["POST"], "upstream_method": "GET", "retries": 2},
    ],
)
def test_retries_are_accepted_when_something_is_replayable(env, fields):
    env.route("r", **fields)
    assert load(env).errors == ()


@pytest.mark.parametrize(
    "fields",
    [
        {"methods": ["POST"]},
        {"methods": ["GET", "POST"]},
        {"methods": ["PUT"]},
        {"upstream_method": "POST"},
    ],
)
def test_pagination_is_for_get_requests_only(env, fields):
    assert "GET" in refusal(env, pagination={"method": "link_header"}, **fields)


# ------------------------------------------------------------------------------- schéma


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"cache_ttl": 0}, "/cache_ttl : valeur trop petite (minimum : 1)"),
        ({"cache_ttl": 604801}, "/cache_ttl : valeur trop grande (maximum : 604800)"),
        ({"cache_ttl": "60"}, "/cache_ttl : type incorrect (attendu : integer)"),
        ({"cache_ttl": 1.5}, "/cache_ttl : type incorrect (attendu : integer)"),
        ({"cache_ttl": 60, "cache_errors": "oui"}, "/cache_errors : type incorrect"),
        ({"retries": 6}, "/retries : valeur trop grande (maximum : 5)"),
        ({"retries": -1}, "/retries : valeur trop petite (minimum : 0)"),
        ({"retries": "2"}, "/retries : type incorrect (attendu : integer)"),
        ({"pagination": {}}, "/pagination : champ requis manquant : method"),
        ({"pagination": "link_header"}, "/pagination : type incorrect (attendu : object)"),
        (
            {"pagination": {"method": "magic"}},
            "/pagination/method : valeur non autorisée (attendu : link_header, page_param, "
            "offset_limit, cursor)",
        ),
        (
            {"pagination": {"method": "link_header", "max_pages": 0}},
            "/pagination/max_pages : valeur trop petite (minimum : 1)",
        ),
        (
            {"pagination": {"method": "link_header", "max_pages": 1001}},
            "/pagination/max_pages : valeur trop grande (maximum : 1000)",
        ),
        (
            {"pagination": {"method": "link_header", "page_size": 0}},
            "/pagination/page_size : valeur trop petite",
        ),
        (
            {"pagination": {"method": "link_header", "on_partial": "ignore"}},
            "/pagination/on_partial : valeur non autorisée (attendu : error, header)",
        ),
        (
            {"pagination": {"method": "link_header", "timeout": 0}},
            "/pagination/timeout : valeur trop petite",
        ),
        (
            {"pagination": {"method": "link_header", "timeout": 601}},
            "/pagination/timeout : valeur trop grande (maximum : 600)",
        ),
        (
            {"pagination": {"method": "link_header", "bogus": 1}},
            "/pagination : champ inconnu ou non supporté : bogus",
        ),
    ],
)
def test_invalid_values_are_explained_in_french(env, fields, expected):
    assert expected in refusal(env, **fields)


@pytest.mark.parametrize(
    ("pagination", "missing"),
    [
        ({"method": "cursor"}, ["items_path", "next_cursor_path"]),
        ({"method": "cursor", "items_path": "results"}, ["next_cursor_path"]),
        ({"method": "cursor", "next_cursor_path": "next"}, ["items_path"]),
    ],
)
def test_a_cursor_walk_needs_to_know_where_the_list_and_the_next_cursor_are(
    env, pagination, missing
):
    message = refusal(env, pagination=pagination)
    for name in missing:
        assert f"champ requis manquant : {name}" in message


@pytest.mark.parametrize(
    "pagination",
    [
        pytest.param({"method": "link_header", "page_param": "p"}, id="link_header+page_param"),
        pytest.param({"method": "link_header", "cursor_param": "c"}, id="link_header+cursor_param"),
        pytest.param({"method": "page_param", "offset_param": "o"}, id="page_param+offset_param"),
        pytest.param(
            {"method": "page_param", "next_cursor_path": "next"}, id="page_param+next_cursor_path"
        ),
        pytest.param({"method": "offset_limit", "page_param": "p"}, id="offset_limit+page_param"),
        pytest.param(
            {"method": "cursor", "items_path": "a", "next_cursor_path": "b", "start": 0},
            id="cursor+start",
        ),
    ],
)
def test_an_option_that_belongs_to_another_method_is_refused_not_ignored(env, pagination):
    assert "champ inconnu ou non supporté" in refusal(env, pagination=pagination)


@pytest.mark.parametrize("start", [0, 1])
def test_pages_may_start_at_zero_or_one(env, start):
    env.route("r", pagination={"method": "page_param", "start": start})
    assert load(env).routes.match("GET", "/r").route.pagination.start == start


def test_pages_cannot_start_elsewhere(env):
    assert "/pagination/start" in refusal(env, pagination={"method": "page_param", "start": 2})


@pytest.mark.parametrize(
    "name", ["a b", "a&b=1", "a=1", "a#", "", "a\nb", "../x", "é", "a?", "a" * 101]
)
@pytest.mark.parametrize("field", ["size_param", "page_param", "offset_param", "limit_param"])
def test_query_parameter_names_cannot_inject_anything(env, field, name):
    method = {"size_param": "link_header", "page_param": "page_param"}.get(field, "offset_limit")
    message = refusal(env, pagination={"method": method, field: name})
    assert f"/pagination/{field} : " in message
    assert "champ inconnu" not in message  # le champ est connu : c'est sa valeur qui est refusée
    if len(name) > 2:
        assert name not in message  # la valeur n'est pas citée


@pytest.mark.parametrize("name", ["page[number]", "filter[name]", "per-page", "page.size", "$top"])
def test_the_usual_query_parameter_names_are_accepted(env, name):
    env.route("r", pagination={"method": "link_header", "size_param": name}, forward_query=[name])
    assert load(env).errors == ()


@pytest.mark.parametrize("path", ["a..b", ".a", "a.", "a b", "", "a" * 201])
def test_dotted_paths_are_restricted(env, path):
    refusal(env, pagination={"method": "link_header", "items_path": path})


@pytest.mark.parametrize("path", ["items", "data.items", "a.0.b", "meta.next-page", "a/b", "x[0]"])
def test_dotted_paths_are_plain_keys_separated_by_dots(env, path):
    env.route("r", pagination={"method": "link_header", "items_path": path})
    assert load(env).errors == ()


def test_a_refused_route_does_not_stop_the_others(env):
    env.route("good", cache_ttl=60)
    env.route("bad", methods=["POST"], pagination={"method": "link_header"})
    snapshot = load(env)
    assert [r.id for r in snapshot.routes] == ["good"]
    assert [e.file for e in snapshot.errors] == ["routes/bad.json"]


def test_the_route_digest_follows_the_definition_and_nothing_else(env):
    env.route("r", cache_ttl=60)
    (first,) = load(env).routes
    env.route("r", cache_ttl=60)  # réécrite à l'identique
    (same,) = load(env).routes
    env.route("r", cache_ttl=61)
    (changed,) = load(env).routes
    assert first.digest == same.digest != changed.digest
    # Indépendant de l'ordre des champs dans le fichier.
    reordered = json.dumps(
        {"cache_ttl": 60, "upstream": "https://up.test/r", "path": "/r", "public": True}
    )
    env.raw("routes/r.json", reordered)
    (reorder,) = load(env).routes
    assert reorder.digest == first.digest
