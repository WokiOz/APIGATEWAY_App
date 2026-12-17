"""Pagination : toutes les pages en une réponse, et un échec n'est jamais silencieux."""

import logging

import httpx
import pytest
from helpers import running

from apigw.pagination import Pagination, paginate
from apigw.proxy import UpstreamRequest, UpstreamResponse

pytestmark = pytest.mark.anyio

MB = 1024 * 1024
ITEMS = [{"id": n} for n in range(1, 6)]  # 5 éléments : 3 pages de 2
LINK = {"method": "link_header"}


def reply(answer):
    """Une réponse prévue (ou une panne à lever, ou une fabrique de réponse)."""
    if callable(answer):
        answer = answer()
    if isinstance(answer, Exception):
        raise answer
    return answer


def link_api(
    upstream,
    items=ITEMS,
    *,
    per_page=2,
    fail_on=None,
    reject=None,
    before=None,
    base="https://up.test/items",
):
    """Amont paginé par en-tête Link, comme GitHub. Renvoie la liste des requêtes reçues.

    fail_on : {numéro de page: réponse}. Une liste de réponses est jouée dans l'ordre, puis la
    page est servie normalement. reject(page, jeton) : True pour répondre 401.
    before(page) : appelé à chaque requête."""
    calls: list[httpx.Request] = []
    scripted = {
        page: list(answer) if isinstance(answer, list) else answer
        for page, answer in (fail_on or {}).items()
    }

    def handle(request):
        calls.append(request)
        page = int(request.url.params.get("page", "1"))
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        if before:
            before(page)
        if reject and reject(page, token):
            return httpx.Response(401, json={})
        answer = scripted.get(page)
        if isinstance(answer, list):
            if answer:
                return reply(answer.pop(0))
        elif answer is not None:
            return reply(answer)
        headers = {}
        if page * per_page < len(items):
            headers["Link"] = (
                f'<{base}?per_page={per_page}&page={page + 1}>; rel="next", '
                f'<{base}?per_page={per_page}&page=99>; rel="last"'
            )
        return httpx.Response(
            200, json=items[(page - 1) * per_page : page * per_page], headers=headers
        )

    upstream.get(base).mock(side_effect=handle)
    return calls


def partial_flag(response):
    return response.headers.get("x-gateway-partial")


# ------------------------------------------------------------------------------ link_header


async def test_link_header_walks_every_page_and_returns_one_array(env, upstream, caplog):
    caplog.set_level(logging.INFO)
    env.route("items", pagination=LINK)
    calls = link_api(upstream)
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert response.status_code == 200
    assert response.json() == ITEMS
    assert response.headers["content-type"].startswith("application/json")
    assert partial_flag(response) is None
    assert "link" not in response.headers  # ce qui vient de l'amont n'est pas relayé
    assert [c.url.params.get("page") for c in calls] == [None, "2", "3"]
    access = next(r for r in caplog.records if r.getMessage() == "request")
    assert access.pages == 3
    assert not hasattr(access, "partial")


async def test_a_single_page_is_still_an_array(env, upstream):
    env.route("items", pagination=LINK)
    calls = link_api(upstream, items=[{"id": 1}])
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert response.json() == [{"id": 1}]
    assert len(calls) == 1


async def test_an_empty_list_is_an_empty_array(env, upstream):
    env.route("items", pagination=LINK)
    link_api(upstream, items=[])
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert (response.status_code, response.json()) == (200, [])


async def test_a_relative_next_link_is_followed(env, upstream):
    env.route("items", pagination=LINK)
    second = upstream.get("https://up.test/items?page=2").respond(json=[{"id": 2}])
    upstream.get("https://up.test/items").respond(
        json=[{"id": 1}], headers={"Link": '</items?page=2>; rel="next"'}
    )
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert response.json() == [{"id": 1}, {"id": 2}]
    assert second.call_count == 1


async def test_the_link_header_may_list_several_links_in_any_order(env, upstream):
    env.route("items", pagination=LINK)
    upstream.get("https://up.test/items?page=2").respond(json=[2])
    upstream.get("https://up.test/items").respond(
        json=[1],
        headers={
            "Link": '<https://up.test/items?page=9>; rel="last", '
            '<https://up.test/items?page=2>; rel="first next"'
        },
    )
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert response.json() == [1, 2]


@pytest.mark.parametrize("mode, status", [("error", 502), ("header", 200)])
async def test_a_next_link_to_another_server_is_never_followed(env, upstream, mode, status):
    env.route("items", pagination={**LINK, "on_partial": mode})
    elsewhere = upstream.get(host="evil.test").respond(json=[{"stolen": True}])
    upstream.get("https://up.test/items").respond(
        json=[{"id": 1}], headers={"Link": '<https://evil.test/items?page=2>; rel="next"'}
    )
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert elsewhere.call_count == 0
    assert response.status_code == status
    if mode == "header":
        assert response.json() == [{"id": 1}]  # la page déjà lue n'est pas perdue
        assert partial_flag(response) == "true"


@pytest.mark.parametrize(
    "link",
    [
        '<http://up.test/items?page=2>; rel="next"',  # http au lieu de https
        '<https://up.test:8443/items?page=2>; rel="next"',  # autre port
        '<http://up.test:443/items?page=2>; rel="next"',  # même port, autre schéma
        '<https://up.test.evil.test/items?page=2>; rel="next"',
        '<https://user@evil.test/items?page=2>; rel="next"',
    ],
)
async def test_the_next_link_must_keep_scheme_host_and_port(env, upstream, link):
    env.route("items", pagination={**LINK, "on_partial": "header"})
    # Tout appel de la page 2, vers n'importe quel hôte, ferait sonner ce piège.
    other = upstream.route(path="/items", params__contains={"page": "2"}).respond(json=[{"id": 2}])
    upstream.get("https://up.test/items").respond(json=[{"id": 1}], headers={"Link": link})
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert other.call_count == 0
    assert response.json() == [{"id": 1}]
    assert partial_flag(response) == "true"


# ------------------------------------------------------------------- pagination interrompue


async def test_max_pages_reached_is_an_error_by_default(env, upstream):
    env.route("items", pagination={**LINK, "max_pages": 2})
    calls = link_api(upstream)
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert response.status_code == 502
    assert response.json()["error"] == "pagination_incomplete"
    assert len(calls) == 2
    # Ni donnée partielle ni adresse amont dans le message d'erreur.
    assert '"id"' not in response.text and "up.test" not in response.text


async def test_max_pages_reached_can_return_the_partial_data_flagged_by_a_header(
    env, upstream, caplog
):
    caplog.set_level(logging.INFO)
    env.route("items", pagination={**LINK, "max_pages": 2, "on_partial": "header"})
    link_api(upstream)
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert response.status_code == 200
    assert response.json() == ITEMS[:4]
    assert partial_flag(response) == "true"
    warning = next(r for r in caplog.records if r.getMessage() == "pagination interrompue")
    assert warning.reason == "max_pages (2) atteint"


async def test_a_list_that_ends_exactly_at_max_pages_is_complete(env, upstream):
    env.route("items", pagination={**LINK, "max_pages": 3})
    link_api(upstream)
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert response.json() == ITEMS
    assert partial_flag(response) is None


FAILURES = [
    pytest.param(lambda: httpx.Response(500, json={"message": "boom"}), id="http-500"),
    pytest.param(lambda: httpx.Response(404, json={"message": "gone"}), id="http-404"),
    pytest.param(lambda: httpx.Response(503, headers={"Retry-After": "1"}), id="http-503"),
    pytest.param(lambda: httpx.ConnectError("refused"), id="connection"),
    pytest.param(lambda: httpx.ReadTimeout("slow"), id="timeout"),
]


@pytest.mark.parametrize("failure", FAILURES)
async def test_a_failing_page_is_never_a_silent_truncation(env, upstream, failure):
    env.route("items", pagination=LINK)
    link_api(upstream, fail_on={2: failure})
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert response.status_code == 502
    assert response.json()["error"] == "pagination_incomplete"


@pytest.mark.parametrize("failure", FAILURES)
async def test_a_failing_page_returns_what_was_read_when_the_route_allows_it(
    env, upstream, failure
):
    env.route("items", pagination={**LINK, "on_partial": "header"})
    link_api(upstream, fail_on={2: failure})
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert response.status_code == 200
    assert response.json() == ITEMS[:2]
    assert partial_flag(response) == "true"


async def test_partial_data_is_never_cached(env, upstream):
    env.route("items", cache_ttl=60, pagination={**LINK, "on_partial": "header"})
    calls = link_api(upstream, fail_on={2: httpx.Response(500)})
    async with running(env) as gw:
        first = await gw.client.get("/items")
        second = await gw.client.get("/items")
    assert [partial_flag(r) for r in (first, second)] == ["true", "true"]
    assert [r.headers["x-gateway-cache"] for r in (first, second)] == ["miss", "miss"]
    assert len(calls) == 4  # deux pages, deux fois
    assert not list(env.cache.rglob("*.cache"))


async def test_the_complete_list_is_cached_as_one_entry(env, upstream):
    env.route("items", cache_ttl=60, pagination=LINK)
    calls = link_api(upstream)
    async with running(env) as gw:
        first = await gw.client.get("/items")
        second = await gw.client.get("/items")
    assert (first.headers["x-gateway-cache"], second.headers["x-gateway-cache"]) == ("miss", "hit")
    assert second.json() == ITEMS
    assert len(calls) == 3  # les trois pages une seule fois
    assert len(list(env.cache.rglob("*.cache"))) == 1


async def test_a_loop_in_the_links_is_detected(env, upstream):
    env.route("items", pagination={**LINK, "on_partial": "header"})
    calls = []

    def always_the_same_next(request):
        calls.append(request)
        return httpx.Response(
            200, json=[len(calls)], headers={"Link": '<https://up.test/items?page=2>; rel="next"'}
        )

    upstream.get("https://up.test/items").mock(side_effect=always_the_same_next)
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert partial_flag(response) == "true"
    assert len(calls) == 2  # page 2 se désigne elle-même : on s'arrête
    assert response.json() == [1, 2]


async def test_a_later_page_that_is_not_a_list_stops_the_walk(env, upstream):
    env.route("items", pagination={**LINK, "on_partial": "header"})
    link_api(upstream, fail_on={2: httpx.Response(200, json={"message": "rate limited"})})
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert response.json() == ITEMS[:2]
    assert partial_flag(response) == "true"


async def test_a_later_page_that_is_not_json_stops_the_walk(env, upstream):
    env.route("items", pagination=LINK)
    link_api(upstream, fail_on={2: httpx.Response(200, text="<html>maintenance</html>")})
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert response.status_code == 502
    assert response.json()["error"] == "pagination_incomplete"
    assert "maintenance" not in response.text


async def test_the_total_size_of_all_pages_is_bounded(env, upstream):
    env.route("items", pagination={**LINK, "on_partial": "header"})
    big = [{"id": n, "blob": "x" * 400_000} for n in range(4)]  # 4 pages de 400 Ko
    calls = link_api(upstream, items=big, per_page=1)
    async with running(env, max_upstream_mb=1) as gw:
        response = await gw.client.get("/items")
    assert len(response.json()) == 2  # la troisième page dépasserait 1 Mo au total
    assert partial_flag(response) == "true"
    assert len(calls) == 3


async def test_the_total_time_is_bounded():
    spec = Pagination(method="link_header", timeout=10)
    now = [0.0]
    seen = []

    async def slow(request):
        now[0] += 6
        seen.append(request.url)
        link = f'<https://up.test/items?page={len(seen) + 1}>; rel="next"'
        return UpstreamResponse(200, httpx.Headers({"link": link}), b"[1]")

    paged = await paginate(
        spec,
        UpstreamRequest("GET", "https://up.test/items", {}),
        slow,
        max_bytes=MB,
        clock=lambda: now[0],
    )
    assert paged.pages == 2  # 12 s > 10 s après la deuxième page
    assert paged.problem == "délai total de 10 s dépassé"
    assert paged.items == [1, 1]


# ------------------------------------------------------------------------ première page


async def test_an_error_on_the_first_page_is_relayed_as_without_pagination(env, upstream):
    env.route("items", pagination=LINK)
    link_api(upstream, fail_on={1: httpx.Response(404, json={"message": "Not Found"})})
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert (response.status_code, response.json()) == (404, {"message": "Not Found"})
    assert partial_flag(response) is None


@pytest.mark.parametrize(
    "first_page",
    [
        pytest.param(httpx.Response(200, text="<html>login</html>"), id="html"),
        pytest.param(httpx.Response(200, json={"items": [1]}), id="object-without-items-path"),
        pytest.param(httpx.Response(200, json="text"), id="scalar"),
        pytest.param(httpx.Response(200, content=b""), id="empty"),
    ],
)
async def test_an_unusable_first_page_is_a_clear_error_not_an_empty_list(env, upstream, first_page):
    env.route("items", pagination={**LINK, "on_partial": "header"})
    link_api(upstream, fail_on={1: first_page})
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert response.status_code == 502
    assert response.json()["error"] == "pagination_failed"
    assert "login" not in response.text


async def test_a_connection_failure_on_the_first_page_is_the_usual_error(env, upstream):
    env.route("items", pagination={**LINK, "on_partial": "header"})
    link_api(upstream, fail_on={1: httpx.ConnectError("refused")})
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert (response.status_code, response.json()["error"]) == (502, "upstream_unreachable")


# ------------------------------------------------------------------------ autres méthodes


def numbered_api(upstream, items, *, style, size=2, base="https://up.test/items"):
    """page_param : ?page=N ; offset_limit : ?offset=O&limit=L ; cursor : ?cursor=C."""
    calls: list[httpx.QueryParams] = []

    def handle(request):
        params = request.url.params
        calls.append(params)
        if style == "page":
            page = int(params.get("page", "1"))
            return httpx.Response(200, json=items[(page - 1) * size : page * size])
        if style == "page0":
            page = int(params.get("page", "0"))
            return httpx.Response(200, json=items[page * size : (page + 1) * size])
        if style == "offset":
            offset, limit = int(params.get("offset", "0")), int(params.get("limit", "100"))
            return httpx.Response(200, json=items[offset : offset + limit])
        start = int(params.get("cursor", "0"))  # le curseur est la position, rendue en texte
        end = start + size
        nxt = str(end) if end < len(items) else None
        return httpx.Response(200, json={"results": items[start:end], "meta": {"next": nxt}})

    upstream.get(base).mock(side_effect=handle)
    return calls


async def test_page_param_with_a_page_size_stops_on_a_short_page(env, upstream):
    env.route("items", pagination={"method": "page_param", "page_size": 2})
    calls = numbered_api(upstream, ITEMS, style="page")
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert response.json() == ITEMS
    assert [(c["page"], c["per_page"]) for c in calls] == [("1", "2"), ("2", "2"), ("3", "2")]


async def test_page_param_without_a_page_size_stops_on_an_empty_page(env, upstream):
    env.route("items", pagination={"method": "page_param"})
    calls = numbered_api(upstream, ITEMS[:4], style="page")
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert response.json() == ITEMS[:4]
    assert [c["page"] for c in calls] == ["1", "2", "3"]  # la page 3 est vide


async def test_page_param_custom_names_and_zero_based_start(env, upstream):
    env.route(
        "items",
        pagination={
            "method": "page_param",
            "page_param": "p",
            "start": 0,
            "page_size": 2,
            "size_param": "size",
        },
    )
    calls = []

    def handle(request):
        calls.append(request.url.params)
        page = int(request.url.params["p"])
        return httpx.Response(200, json=ITEMS[page * 2 : page * 2 + 2])

    upstream.get("https://up.test/items").mock(side_effect=handle)
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert response.json() == ITEMS
    assert [(c["p"], c["size"]) for c in calls] == [("0", "2"), ("1", "2"), ("2", "2")]


async def test_offset_limit_advances_by_the_number_of_items_received(env, upstream):
    env.route("items", pagination={"method": "offset_limit", "page_size": 2})
    calls = numbered_api(upstream, ITEMS, style="offset")
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert response.json() == ITEMS
    assert [(c["offset"], c["limit"]) for c in calls] == [("0", "2"), ("2", "2"), ("4", "2")]


async def test_offset_limit_defaults_to_pages_of_100(env, upstream):
    env.route("items", pagination={"method": "offset_limit"})
    many = [{"id": n} for n in range(230)]
    calls = numbered_api(upstream, many, style="offset")
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert response.json() == many
    assert [(c["offset"], c["limit"]) for c in calls] == [
        ("0", "100"),
        ("100", "100"),
        ("200", "100"),
    ]


async def test_cursor_follows_the_cursor_until_it_is_empty(env, upstream):
    env.route(
        "items",
        pagination={"method": "cursor", "items_path": "results", "next_cursor_path": "meta.next"},
    )
    calls = numbered_api(upstream, ITEMS, style="cursor")
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert response.json() == ITEMS
    assert [c.get("cursor") for c in calls] == [None, "2", "4"]


async def test_cursor_custom_parameter_name(env, upstream):
    env.route(
        "items",
        pagination={
            "method": "cursor",
            "cursor_param": "after",
            "items_path": "results",
            "next_cursor_path": "meta.next",
        },
    )
    calls = []

    def handle(request):
        calls.append(dict(request.url.params))
        after = request.url.params.get("after")
        if after:
            return httpx.Response(200, json={"results": [1], "meta": {"next": None}})
        return httpx.Response(200, json={"results": [0], "meta": {"next": 7}})  # curseur numérique

    upstream.get("https://up.test/items").mock(side_effect=handle)
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert response.json() == [0, 1]
    assert calls == [{}, {"after": "7"}]


@pytest.mark.parametrize(
    "cursor", [{"a": 1}, [1], True, "x" * 3000], ids=["object", "list", "bool", "too-long"]
)
async def test_a_strange_cursor_stops_the_walk(env, upstream, cursor):
    env.route(
        "items",
        pagination={
            "method": "cursor",
            "items_path": "results",
            "next_cursor_path": "next",
            "on_partial": "header",
        },
    )
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(200, json={"results": [1], "next": cursor})

    upstream.get("https://up.test/items").mock(side_effect=handle)
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert len(calls) == 1
    assert response.json() == [1]
    assert partial_flag(response) == "true"


async def test_a_cursor_that_repeats_is_a_loop(env, upstream):
    env.route(
        "items",
        pagination={
            "method": "cursor",
            "items_path": "results",
            "next_cursor_path": "next",
            "on_partial": "header",
        },
    )
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(200, json={"results": [len(calls)], "next": "same"})

    upstream.get("https://up.test/items").mock(side_effect=handle)
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert len(calls) == 2
    assert partial_flag(response) == "true"


async def test_items_path_extracts_the_list_from_an_object(env, upstream):
    env.route(
        "items", pagination={"method": "page_param", "items_path": "data.items", "page_size": 2}
    )
    calls = []

    def handle(request):
        calls.append(request)
        page = int(request.url.params["page"])
        window = [1, 2, 3][(page - 1) * 2 : page * 2]
        return httpx.Response(200, json={"total": 3, "data": {"items": window}})

    upstream.get("https://up.test/items").mock(side_effect=handle)
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert response.json() == [1, 2, 3]
    assert len(calls) == 2


async def test_items_path_that_does_not_lead_to_a_list_is_an_error(env, upstream):
    env.route("items", pagination={"method": "page_param", "items_path": "data.items"})
    upstream.get("https://up.test/items").respond(json={"data": {"items": "oops"}})
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert (response.status_code, response.json()["error"]) == (502, "pagination_failed")


async def test_the_page_size_is_sent_on_every_request_of_a_link_header_walk(env, upstream):
    env.route("items", pagination={**LINK, "page_size": 50, "size_param": "limit"})
    calls = link_api(upstream)
    async with running(env) as gw:
        await gw.client.get("/items")
    assert calls[0].url.params["limit"] == "50"


async def test_the_query_of_the_route_is_kept_on_every_page(env, upstream):
    env.route(
        "items",
        upstream="https://up.test/items?state=open",
        pagination={"method": "page_param", "page_size": 2},
    )
    calls = numbered_api(upstream, ITEMS, style="page")
    async with running(env) as gw:
        await gw.client.get("/items")
    assert [c["state"] for c in calls] == ["open"] * 3


# --------------------------------------------------------- authentification, nouvelles tentatives


def with_token(env, upstream):
    env.secret("IDP_PASS", "idp-pass-9z")
    env.auth(
        "idp",
        type="token_exchange",
        token_request={
            "method": "POST",
            "url": "https://idp.test/login",
            "body": {"password": "${secret:IDP_PASS}"},
        },
        token_path="access_token",
        expires_in_path="expires_in",
    )
    logins = []

    def login(request):
        logins.append(request)
        return httpx.Response(200, json={"access_token": f"tok-{len(logins)}", "expires_in": 3600})

    upstream.post("https://idp.test/login").mock(side_effect=login)
    return logins


async def test_the_token_is_sent_on_every_page_and_obtained_once(env, upstream):
    env.route("items", auth="idp", pagination=LINK)
    logins = with_token(env, upstream)
    calls = link_api(upstream)
    async with running(env) as gw:
        response = await gw.client.get("/items")
    assert response.json() == ITEMS
    assert [c.headers["authorization"] for c in calls] == ["Bearer tok-1"] * 3
    assert len(logins) == 1


async def test_a_token_rejected_in_the_middle_of_a_walk_is_renewed_and_the_walk_resumes(
    env, upstream, caplog
):
    caplog.set_level(logging.INFO)
    env.route("items", auth="idp", pagination=LINK)
    logins = with_token(env, upstream)
    now = [1000.0]

    def slow_page(page):
        now[0] += 20  # chaque page prend 20 s : le jeton de la page 1 n'est plus « tout frais »

    # tok-1 est refusé à partir de la page 2 (révoqué entre-temps) ; tok-2 est accepté.
    calls = link_api(
        upstream, reject=lambda page, token: page >= 2 and token == "tok-1", before=slow_page
    )
    async with running(env) as gw:
        gw.gateway.auth.clock.mono = lambda: now[0]
        gw.gateway.auth.clock.wall = lambda: 1_800_000_000.0 + now[0]
        response = await gw.client.get("/items")
    assert response.json() == ITEMS
    assert len(logins) == 2
    tokens = [c.headers["authorization"] for c in calls]
    assert tokens == ["Bearer tok-1", "Bearer tok-1", "Bearer tok-2", "Bearer tok-2"]
    access = next(r for r in caplog.records if r.getMessage() == "request")
    assert access.auth_retry is True


async def test_each_page_gets_its_own_retries(env, upstream, caplog):
    caplog.set_level(logging.INFO)
    env.route("items", pagination=LINK)
    calls = link_api(upstream, fail_on={2: [httpx.Response(503)]})  # la page 2 échoue une fois
    async with running(env) as gw:
        response = await gw.client.get("/items")
        sleeps = list(gw.sleeps)
    assert response.json() == ITEMS
    assert sleeps == [0.5]
    assert [c.url.params.get("page") for c in calls] == [None, "2", "2", "3"]
    access = next(r for r in caplog.records if r.getMessage() == "request")
    assert access.retries == 1
    assert partial_flag(response) is None
