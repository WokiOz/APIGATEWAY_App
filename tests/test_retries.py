"""Fiabilité : nouvelles tentatives à délai croissant, Retry-After, limites de débit amont."""

import email.utils
import logging
import time

import httpx
import pytest
from helpers import logged, running

from apigw.proxy import retry_after

pytestmark = pytest.mark.anyio


def script(upstream, url, *answers):
    """Amont qui répond dans l'ordre aux appels successifs (la dernière réponse se répète).
    Une exception est levée au lieu d'être renvoyée. Renvoie la liste des requêtes reçues."""
    calls: list[httpx.Request] = []

    def handle(request):
        calls.append(request)
        answer = answers[min(len(calls), len(answers)) - 1]
        if callable(answer):
            answer = answer()
        if isinstance(answer, Exception):
            raise answer
        return answer

    upstream.route(method=request_method(url), url=url.split(" ", 1)[-1]).mock(side_effect=handle)
    return calls


def request_method(url):
    return url.split(" ", 1)[0] if " " in url else "GET"


def unavailable(**headers):
    return lambda: httpx.Response(503, json={"message": "indisponible"}, headers=headers)


def ok():
    return httpx.Response(200, json={"ok": True})


# ------------------------------------------------------------------------------ le principe


async def test_a_503_is_retried_with_a_growing_delay_until_it_succeeds(env, upstream):
    env.route("r", retries=3)
    calls = script(upstream, "https://up.test/r", unavailable(), unavailable(), ok)
    async with running(env) as gw:
        response = await gw.client.get("/r")
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert len(calls) == 3
    assert gw.sleeps == [0.5, 1.0]


async def test_the_delay_doubles_at_each_attempt(env, upstream):
    env.route("r", retries=5)
    calls = script(upstream, "https://up.test/r", unavailable())
    async with running(env) as gw:
        response = await gw.client.get("/r")
    assert response.status_code == 503  # toutes les tentatives ont échoué
    assert len(calls) == 6
    assert gw.sleeps == [0.5, 1.0, 2.0, 4.0, 8.0]


async def test_by_default_a_route_retries_twice(env, upstream):
    env.route("r")
    calls = script(upstream, "https://up.test/r", unavailable())
    async with running(env) as gw:
        response = await gw.client.get("/r")
    assert (response.status_code, len(calls), gw.sleeps) == (503, 3, [0.5, 1.0])
    assert response.json() == {"message": "indisponible"}  # la dernière réponse est relayée


async def test_retries_can_be_disabled_per_route(env, upstream):
    env.route("r", retries=0)
    calls = script(upstream, "https://up.test/r", unavailable())
    async with running(env) as gw:
        response = await gw.client.get("/r")
    assert (response.status_code, len(calls), gw.sleeps) == (503, 1, [])


@pytest.mark.parametrize("status", [429, 502, 503, 504])
async def test_these_statuses_are_retried(env, upstream, status):
    env.route("r")
    calls = script(upstream, "https://up.test/r", lambda: httpx.Response(status), ok)
    async with running(env) as gw:
        response = await gw.client.get("/r")
    assert (response.status_code, len(calls)) == (200, 2)


@pytest.mark.parametrize("status", [400, 403, 404, 409, 422, 500, 501])
async def test_other_errors_are_not_retried(env, upstream, status):
    env.route("r")
    calls = script(upstream, "https://up.test/r", lambda: httpx.Response(status), ok)
    async with running(env) as gw:
        response = await gw.client.get("/r")
    assert (response.status_code, len(calls)) == (status, 1)


async def test_the_log_counts_the_retries_and_says_why(env, upstream, caplog):
    caplog.set_level(logging.INFO)
    env.route("r")
    script(upstream, "https://up.test/r", unavailable(), unavailable(), ok)
    async with running(env) as gw:
        await gw.client.get("/r")
    access = next(r for r in caplog.records if r.getMessage() == "request")
    assert access.retries == 2
    attempts = [r for r in caplog.records if r.getMessage() == "nouvelle tentative vers l'amont"]
    assert [(a.attempt, a.reason, a.wait_s) for a in attempts] == [
        (2, "HTTP 503", 0.5),
        (3, "HTTP 503", 1.0),
    ]


async def test_a_request_that_needed_no_retry_has_no_retries_field(env, upstream, caplog):
    caplog.set_level(logging.INFO)
    env.route("r")
    script(upstream, "https://up.test/r", ok)
    async with running(env) as gw:
        await gw.client.get("/r")
    access = next(r for r in caplog.records if r.getMessage() == "request")
    assert not hasattr(access, "retries")


# ------------------------------------------------------------------------------ Retry-After


async def test_retry_after_in_seconds_is_waited_for_instead_of_the_default_delay(env, upstream):
    env.route("r")
    script(upstream, "https://up.test/r", unavailable(**{"Retry-After": "3"}), ok)
    async with running(env) as gw:
        response = await gw.client.get("/r")
    assert response.status_code == 200
    assert gw.sleeps == [3.0]


async def test_retry_after_never_shortens_the_growing_delay(env, upstream):
    env.route("r", retries=3)
    script(
        upstream,
        "https://up.test/r",
        unavailable(),
        unavailable(),
        unavailable(**{"Retry-After": "1"}),
        ok,
    )
    async with running(env) as gw:
        await gw.client.get("/r")
    assert gw.sleeps == [0.5, 1.0, 2.0]  # le 3e délai (2 s) l'emporte sur « 1 s »


async def test_retry_after_as_an_http_date(env, upstream):
    env.route("r")
    date = email.utils.formatdate(time.time() + 10, usegmt=True)
    script(upstream, "https://up.test/r", unavailable(**{"Retry-After": date}), ok)
    async with running(env) as gw:
        await gw.client.get("/r")
    assert 8.0 <= gw.sleeps[0] <= 10.0


async def test_a_retry_after_that_is_too_long_is_not_waited_for(env, upstream):
    env.route("r")
    calls = script(
        upstream,
        "https://up.test/r",
        lambda: httpx.Response(429, headers={"Retry-After": "120"}),
        ok,
    )
    async with running(env) as gw:
        response = await gw.client.get("/r")
    assert (response.status_code, len(calls), gw.sleeps) == (429, 1, [])
    assert response.headers["retry-after"] == "120"  # au client de décider


async def test_a_retry_after_of_exactly_the_limit_is_still_waited_for(env, upstream):
    env.route("r")
    script(
        upstream,
        "https://up.test/r",
        lambda: httpx.Response(429, headers={"Retry-After": "30"}),
        ok,
    )
    async with running(env) as gw:
        response = await gw.client.get("/r")
    assert (response.status_code, gw.sleeps) == (200, [30.0])


@pytest.mark.parametrize("status", [429, 503])
async def test_the_last_retry_after_is_relayed_to_the_client(env, upstream, status):
    env.route("r", retries=1)
    script(
        upstream, "https://up.test/r", lambda: httpx.Response(status, headers={"Retry-After": "7"})
    )
    async with running(env) as gw:
        response = await gw.client.get("/r")
    assert (response.status_code, response.headers["retry-after"]) == (status, "7")


@pytest.mark.parametrize("status", [502, 504, 500])
async def test_retry_after_is_relayed_only_on_429_and_503(env, upstream, status):
    env.route("r", retries=0)
    script(
        upstream, "https://up.test/r", lambda: httpx.Response(status, headers={"Retry-After": "7"})
    )
    async with running(env) as gw:
        response = await gw.client.get("/r")
    assert "retry-after" not in response.headers


@pytest.mark.parametrize(
    "value",
    ["", "abc", "-5", "1.5", "Mon, 99 Foo 2020", "٣٣", "9" * 5000, "Fri, 31 Dec 9999 23:59:59 GMT"],
)
async def test_an_absurd_retry_after_is_ignored_or_capped_never_a_crash(env, upstream, value):
    env.route("r", retries=0)
    raw = [(b"Retry-After", value.encode())]  # des octets : certaines valeurs ne sont pas ASCII
    script(upstream, "https://up.test/r", lambda: httpx.Response(503, headers=raw))
    async with running(env) as gw:
        response = await gw.client.get("/r")
    assert response.status_code == 503
    if "retry-after" in response.headers:
        assert int(response.headers["retry-after"]) <= 86_400


def test_a_date_the_platform_cannot_convert_is_ignored(monkeypatch):
    class Unconvertible:
        def timestamp(self):
            raise OverflowError("timestamp out of range for platform time_t")

    monkeypatch.setattr(email.utils, "parsedate_to_datetime", lambda value: Unconvertible())
    assert retry_after(httpx.Headers({"Retry-After": "Fri, 31 Dec 9999 23:59:59 GMT"})) is None


def test_retry_after_parsing():
    def parse(value, now=1_800_000_000.0):
        return retry_after(httpx.Headers({"Retry-After": value}), now)

    assert parse("5") == 5.0
    assert parse(" 5 ") == 5.0
    assert parse("0") == 0.0
    assert parse("9" * 20) == 86_400.0  # borné à un jour
    assert parse("-1") is None and parse("1.5") is None and parse("soon") is None
    when = email.utils.formatdate(1_800_000_030.0, usegmt=True)
    assert parse(when) == 30.0
    assert parse(email.utils.formatdate(1_799_999_000.0, usegmt=True)) == 0.0  # déjà passé
    assert retry_after(httpx.Headers()) is None


# --------------------------------------------------------------- méthodes et sortes d'erreurs


async def test_a_post_is_never_retried(env, upstream):
    env.route("r", methods=["POST"])
    calls = script(upstream, "POST https://up.test/r", unavailable(), ok)
    async with running(env) as gw:
        response = await gw.client.post("/r", content=b"{}")
    assert (response.status_code, len(calls), gw.sleeps) == (503, 1, [])


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
async def test_idempotent_methods_are_retried(env, upstream, method):
    env.route("r", methods=[method])
    calls = script(upstream, f"{method} https://up.test/r", unavailable(), ok)
    async with running(env) as gw:
        response = await gw.client.request(method, "/r", content=b"{}")
    assert (response.status_code, len(calls)) == (200, 2)


async def test_a_get_turned_into_a_post_upstream_is_not_retried(env, upstream):
    """C'est la méthode envoyée à l'amont qui compte, pas celle du client."""
    env.route("r", upstream_method="POST", upstream_body={"q": 1})
    calls = script(upstream, "POST https://up.test/r", unavailable(), ok)
    async with running(env) as gw:
        response = await gw.client.get("/r")
    assert (response.status_code, len(calls)) == (503, 1)


async def test_a_post_turned_into_a_get_upstream_is_retried(env, upstream):
    env.route("r", methods=["POST"], upstream_method="GET")
    calls = script(upstream, "https://up.test/r", unavailable(), ok)
    async with running(env) as gw:
        response = await gw.client.post("/r", content=b"")
    assert (response.status_code, len(calls)) == (200, 2)


async def test_a_connection_error_is_retried(env, upstream):
    env.route("r")
    calls = script(upstream, "https://up.test/r", lambda: httpx.ConnectError("refusé"), ok)
    async with running(env) as gw:
        response = await gw.client.get("/r")
    assert (response.status_code, len(calls), gw.sleeps) == (200, 2, [0.5])


async def test_a_permanent_connection_error_ends_as_the_usual_502(env, upstream):
    env.route("r")
    calls = script(upstream, "https://up.test/r", lambda: httpx.ConnectError("refusé"))
    async with running(env) as gw:
        response = await gw.client.get("/r")
    assert (response.status_code, response.json()["error"]) == (502, "upstream_unreachable")
    assert len(calls) == 3


async def test_a_connection_error_is_not_retried_for_a_post(env, upstream):
    env.route("r", methods=["POST"])
    calls = script(upstream, "POST https://up.test/r", lambda: httpx.ConnectError("refusé"), ok)
    async with running(env) as gw:
        response = await gw.client.post("/r", content=b"{}")
    assert (response.status_code, len(calls)) == (502, 1)


@pytest.mark.parametrize(
    ("failure", "status", "code"),
    [
        (httpx.ReadTimeout("lent"), 504, "upstream_timeout"),
        (httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED]"), 502, "upstream_tls_error"),
    ],
)
async def test_timeouts_and_certificate_errors_are_not_retried(
    env, upstream, failure, status, code
):
    env.route("r")
    calls = script(upstream, "https://up.test/r", lambda: failure, ok)
    async with running(env) as gw:
        response = await gw.client.get("/r")
    assert (response.status_code, response.json()["error"]) == (status, code)
    assert len(calls) == 1


async def test_a_401_renewal_is_not_a_retry_and_a_5xx_after_it_still_is(env, upstream):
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
    )
    env.route("r", auth="idp")
    logins = []

    def login(request):
        logins.append(request)
        return httpx.Response(200, json={"access_token": f"tok-{len(logins)}"})

    upstream.post("https://idp.test/login").mock(side_effect=login)
    calls = script(upstream, "https://up.test/r", lambda: httpx.Response(401), unavailable(), ok)
    async with running(env) as gw:
        # Un jeton tout frais n'est pas renouvelé sur 401 (voir auth) : on le laisse vieillir.
        now = [1000.0]
        gw.gateway.auth.clock.mono = lambda: now[0]
        gw.gateway.auth.clock.wall = lambda: 1_800_000_000.0 + now[0]
        await gw.gateway.auth.get("idp").credential()
        now[0] += 60
        response = await gw.client.get("/r")
    assert response.status_code == 200
    assert len(logins) == 2
    assert [c.headers["authorization"] for c in calls] == [
        "Bearer tok-1",
        "Bearer tok-2",
        "Bearer tok-2",
    ]


# -------------------------------------------------------------------- limites de débit amont


def limited(remaining, limit=5000, **extra):
    headers = {
        "X-RateLimit-Limit": str(limit),
        "X-RateLimit-Remaining": str(remaining),
        **extra,
    }
    return lambda: httpx.Response(200, json={}, headers=headers)


def warnings(caplog):
    return [r for r in caplog.records if r.name == "apigw.ratelimit"]


async def test_a_warning_is_logged_when_the_upstream_quota_is_nearly_used_up(env, upstream, caplog):
    env.route("r")
    script(upstream, "https://up.test/r", limited(400, **{"X-RateLimit-Reset": "1800003600"}))
    async with running(env) as gw:
        response = await gw.client.get("/r")
    (warning,) = warnings(caplog)
    assert warning.levelno == logging.WARNING
    assert warning.getMessage() == "limite de débit amont proche"
    assert (warning.route, warning.limit, warning.remaining) == ("r", 5000, 400)
    assert warning.reset_at == "2027-01-15T09:00:00+00:00"
    assert "x-ratelimit-remaining" not in response.headers  # rien n'est relayé au client


async def test_the_warning_says_when_the_quota_is_exhausted(env, upstream, caplog):
    env.route("r")
    script(upstream, "https://up.test/r", limited(0, **{"X-RateLimit-Reset": "60"}))
    async with running(env) as gw:
        await gw.client.get("/r")
    (warning,) = warnings(caplog)
    assert warning.getMessage() == "limite de débit amont atteinte"
    assert warning.reset_in_s == 60  # un petit nombre : des secondes


@pytest.mark.parametrize(
    ("remaining", "limit", "warns"),
    [
        (500, 5000, True),
        (501, 5000, False),
        (4999, 5000, False),
        (0, 100, True),
        (10, 100, True),
        (11, 100, False),
    ],
)
async def test_the_threshold_is_ten_percent_of_the_quota(
    env, upstream, caplog, remaining, limit, warns
):
    env.route("r")
    script(upstream, "https://up.test/r", limited(remaining, limit))
    async with running(env) as gw:
        await gw.client.get("/r")
    assert bool(warnings(caplog)) is warns


async def test_standard_headers_without_the_x_prefix_are_understood(env, upstream, caplog):
    env.route("r")
    script(
        upstream,
        "https://up.test/r",
        lambda: httpx.Response(
            200, json={}, headers={"RateLimit-Limit": "100", "RateLimit-Remaining": "3"}
        ),
    )
    async with running(env) as gw:
        await gw.client.get("/r")
    assert len(warnings(caplog)) == 1


async def test_at_most_one_warning_per_minute_and_per_route(env, upstream, caplog):
    env.route("a")
    env.route("b")
    script(upstream, "https://up.test/a", limited(1))
    script(upstream, "https://up.test/b", limited(1))
    async with running(env) as gw:
        clock = [1000.0]
        gw.gateway.upstream.rate_limits.clock = lambda: clock[0]
        for _ in range(5):
            await gw.client.get("/a")
        assert [w.route for w in warnings(caplog)] == ["a"]
        await gw.client.get("/b")  # une autre route a droit à son propre avertissement
        assert [w.route for w in warnings(caplog)] == ["a", "b"]
        clock[0] += 59
        await gw.client.get("/a")
        assert len(warnings(caplog)) == 2
        clock[0] += 2  # plus d'une minute depuis le premier
        await gw.client.get("/a")
        assert [w.route for w in warnings(caplog)] == ["a", "b", "a"]


async def test_the_warning_appears_for_every_page_of_a_walk_only_once_per_minute(
    env, upstream, caplog
):
    env.route("r", pagination={"method": "page_param", "page_size": 1})
    script(
        upstream,
        "https://up.test/r",
        lambda: httpx.Response(
            200, json=[1], headers={"X-RateLimit-Limit": "100", "X-RateLimit-Remaining": "5"}
        ),
        lambda: httpx.Response(
            200, json=[], headers={"X-RateLimit-Limit": "100", "X-RateLimit-Remaining": "4"}
        ),
    )
    async with running(env) as gw:
        response = await gw.client.get("/r")
    assert response.json() == [1]
    assert len(warnings(caplog)) == 1


@pytest.mark.parametrize(
    "headers",
    [
        {"X-RateLimit-Limit": "abc", "X-RateLimit-Remaining": "1"},
        {"X-RateLimit-Limit": "100"},
        {"X-RateLimit-Remaining": "1"},
        {"X-RateLimit-Limit": "0", "X-RateLimit-Remaining": "0"},
        {"X-RateLimit-Limit": "-5", "X-RateLimit-Remaining": "-1"},
        {"X-RateLimit-Limit": "9" * 5000, "X-RateLimit-Remaining": "1"},
        {"X-RateLimit-Limit": "100", "X-RateLimit-Remaining": "9" * 5000},
        {"X-RateLimit-Limit": "100", "X-RateLimit-Remaining": "1", "X-RateLimit-Reset": "9" * 14},
        {"X-RateLimit-Limit": "100", "X-RateLimit-Remaining": "1", "X-RateLimit-Reset": "9" * 5000},
    ],
    ids=[
        "text",
        "no-remaining",
        "no-limit",
        "zero-limit",
        "negative",
        "huge-limit",
        "huge-remaining",
        "absurd-date",
        "huge-reset",
    ],
)
async def test_strange_rate_limit_headers_never_break_the_request(env, upstream, caplog, headers):
    env.route("r")
    script(
        upstream, "https://up.test/r", lambda: httpx.Response(200, json={"ok": 1}, headers=headers)
    )
    async with running(env) as gw:
        response = await gw.client.get("/r")
    assert (response.status_code, response.json()) == (200, {"ok": 1})
    assert all(r.levelno < logging.ERROR for r in caplog.records)
    assert "Traceback" not in logged(caplog)
