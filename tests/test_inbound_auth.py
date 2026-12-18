"""Les appels entrants : clé ``X-API-Key`` par consommateur, 401, 403, routes publiques."""

import base64
import hmac
import logging

import pytest
from helpers import logged, running

pytestmark = pytest.mark.anyio

WRONG = "wrong-key-0123456789abcdef"


async def call(gw, path="/a", key=None, *, method="GET", headers=None, **kwargs):
    sent = dict(headers or {})
    if key is not None:
        sent["X-API-Key"] = key
    return await gw.client.request(method, path, headers=sent, **kwargs)


def accesses(caplog):
    return [r for r in caplog.records if r.name == "apigw.gateway" and r.getMessage() == "request"]


def closed(env, name="a", **fields):
    """Une route fermée (sans `public`) dont l'amont répond 200."""
    return env.route(name, public=None, **fields)


# ------------------------------------------------------------------------------- 200, 401, 403


async def test_a_valid_key_opens_a_route_of_its_list(env, upstream):
    closed(env)
    key = env.client("rundeck", ["/a"])
    upstream.get("https://up.test/a").respond(json={"ok": True})
    async with running(env) as gw:
        response = await call(gw, "/a", key)
    assert response.status_code == 200
    assert response.json() == {"ok": True}


async def test_a_missing_key_is_401(env, upstream):
    closed(env)
    env.client("rundeck", ["/a"])
    sent = upstream.get("https://up.test/a").respond(json={})
    async with running(env) as gw:
        response = await call(gw)
    assert response.status_code == 401
    body = response.json()
    assert body["error"] == "unauthorized"
    assert body["message"] == "Clé d'API manquante ou invalide."
    assert body["request_id"] == response.headers["x-request-id"]
    assert response.headers["www-authenticate"] == 'ApiKey realm="apigw"'
    assert sent.call_count == 0


async def test_a_wrong_key_is_401_and_says_the_same_as_a_missing_key(env, upstream):
    closed(env)
    env.client("rundeck", ["/a"])
    async with running(env) as gw:
        missing = await call(gw)
        wrong = await call(gw, "/a", WRONG)
    assert wrong.status_code == missing.status_code == 401
    assert wrong.json()["error"] == missing.json()["error"]
    assert wrong.json()["message"] == missing.json()["message"]
    assert wrong.headers["www-authenticate"] == missing.headers["www-authenticate"]
    assert set(wrong.headers) == set(missing.headers)


@pytest.mark.parametrize(
    "key",
    [
        "key-of-rundeck-0123456789abcde",  # un caractère de moins
        "key-of-rundeck-0123456789abcdefg",  # un caractère de plus
        "KEY-OF-RUNDECK-0123456789ABCDEF",  # autre casse
        "key-of-rundeck-0123456789abcdeF",  # le dernier caractère diffère
        "xey-of-rundeck-0123456789abcdef",  # le premier caractère diffère
        "key-of-rundeck",  # un préfixe de la bonne clé
        "x",
        b"\xe9",  # un octet hors ASCII, tel qu'un client peut l'envoyer
        b"key-of-rundeck-0123456789abcdef\x00",
        b"key-of-rundeck-0123456789abcdef\xe9",  # la bonne clé suivie d'un octet hors ASCII
        b"key-of-rundeck-0123456789abcdef\x7f",
    ],
)
async def test_only_the_exact_key_is_accepted(env, upstream, key):
    closed(env)
    good = env.client("rundeck", ["/a"])
    assert good == "key-of-rundeck-0123456789abcdef"
    upstream.get("https://up.test/a").respond(json={})
    async with running(env) as gw:
        response = await call(gw, "/a", key)
    assert response.status_code == 401


async def test_a_valid_key_outside_its_list_is_403(env, upstream):
    closed(env, "a")
    closed(env, "b")
    key = env.client("rundeck", ["/a"])
    upstream.get("https://up.test/b").respond(json={})
    async with running(env) as gw:
        response = await call(gw, "/b", key)
    assert response.status_code == 403
    body = response.json()
    assert body["error"] == "forbidden"
    assert body["request_id"] == response.headers["x-request-id"]
    assert "www-authenticate" not in response.headers


async def test_403_is_the_same_for_a_route_that_exists_and_one_that_does_not(env):
    closed(env, "a")
    closed(env, "b")
    key = env.client("rundeck", ["/a"])
    async with running(env) as gw:
        existing = await call(gw, "/b", key)
        unknown = await call(gw, "/does-not-exist", key)
    assert existing.status_code == unknown.status_code == 403
    assert existing.json()["message"] == unknown.json()["message"]


async def test_an_unknown_path_inside_the_list_is_404(env):
    closed(env, "a")
    key = env.client("rundeck", ["/a", "/github/*"])
    async with running(env) as gw:
        response = await call(gw, "/github/unknown", key)
    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


async def test_an_unknown_path_without_a_key_is_401_not_404(env):
    env.client("rundeck", ["/*"])
    async with running(env) as gw:
        response = await call(gw, "/github/unknown")
    assert response.status_code == 401


async def test_the_method_is_checked_after_the_key(env):
    closed(env, "a")
    key = env.client("rundeck", ["/a"])
    other = env.client("other", ["/zzz"])
    async with running(env) as gw:
        no_key = await call(gw, "/a", method="DELETE")
        not_allowed = await call(gw, "/a", other, method="DELETE")
        allowed = await call(gw, "/a", key, method="DELETE")
    assert no_key.status_code == 401
    assert not_allowed.status_code == 403
    assert allowed.status_code == 405
    assert allowed.headers["allow"] == "GET"


async def test_head_needs_a_key_like_get(env, upstream):
    closed(env)
    key = env.client("rundeck", ["/a"])
    upstream.get("https://up.test/a").respond(json={})
    async with running(env) as gw:
        assert (await call(gw, method="HEAD")).status_code == 401
        assert (await call(gw, key=key, method="HEAD")).status_code == 200


# ------------------------------------------------------------------------------ routes publiques


async def test_a_public_route_needs_no_key(env, upstream):
    env.route("open")
    upstream.get("https://up.test/open").respond(json={"ok": 1})
    async with running(env) as gw:
        response = await call(gw, "/open")
    assert response.status_code == 200


async def test_a_public_route_ignores_the_key_it_is_given(env, upstream):
    env.route("open")
    key = env.client("rundeck", ["/other"])  # même un consommateur qui n'y a pas droit
    upstream.get("https://up.test/open").respond(json={})
    async with running(env) as gw:
        assert (await call(gw, "/open", WRONG)).status_code == 200
        assert (await call(gw, "/open", key)).status_code == 200


async def test_public_and_closed_routes_live_side_by_side(env, upstream):
    env.route("open")
    closed(env, "private")
    upstream.get("https://up.test/open").respond(json={})
    upstream.get("https://up.test/private").respond(json={})
    async with running(env) as gw:
        assert (await call(gw, "/open")).status_code == 200
        assert (await call(gw, "/private")).status_code == 401


async def test_a_route_is_closed_unless_it_says_public_true(env):
    env.route("explicit-false", public=False)
    env.route("implicit", public=None)
    async with running(env) as gw:
        assert (await call(gw, "/explicit-false")).status_code == 401
        assert (await call(gw, "/implicit")).status_code == 401


async def test_health_stays_open(env):
    async with running(env) as gw:
        assert (await call(gw, "/health")).status_code in {200, 503}


# ------------------------------------------------------------------------------- les motifs


async def test_patterns_select_by_prefix_and_parameter_value(env, upstream):
    env.route("projects", path="/rundeck/projects/{project}/jobs", public=None)
    key = env.client("prod-only", ["/rundeck/projects/prod/*"])
    upstream.route(host="up.test").respond(json={})
    async with running(env) as gw:
        assert (await call(gw, "/rundeck/projects/prod/jobs", key)).status_code == 200
        assert (await call(gw, "/rundeck/projects/dev/jobs", key)).status_code == 403
        assert (await call(gw, "/rundeck/projects/production/jobs", key)).status_code == 403


async def test_the_wildcard_crosses_slashes_but_not_the_prefix(env, upstream):
    env.route("deep", path="/github/orgs/{org}/repos", public=None)
    key = env.client("gh", ["/github/*"])
    upstream.route(host="up.test").respond(json={})
    async with running(env) as gw:
        assert (await call(gw, "/github/orgs/acme/repos", key)).status_code == 200
        assert (await call(gw, "/githubx/orgs/acme/repos", key)).status_code == 403


async def test_a_star_alone_opens_every_route_but_not_the_administration(env, upstream):
    closed(env, "a")
    closed(env, "b")
    key = env.client("root", ["/*"])
    env.admin_key()
    upstream.route(host="up.test").respond(json={})
    async with running(env) as gw:
        assert (await call(gw, "/a", key)).status_code == 200
        assert (await call(gw, "/b", key)).status_code == 200
        assert (await call(gw, "/_admin/routes", key)).status_code == 401


async def test_each_consumer_has_its_own_list(env, upstream):
    closed(env, "a")
    closed(env, "b")
    key_a = env.client("alice", ["/a"])
    key_b = env.client("bob", ["/b"])
    upstream.route(host="up.test").respond(json={})
    async with running(env) as gw:
        assert (await call(gw, "/a", key_a)).status_code == 200
        assert (await call(gw, "/b", key_a)).status_code == 403
        assert (await call(gw, "/b", key_b)).status_code == 200
        assert (await call(gw, "/a", key_b)).status_code == 403


async def test_the_right_consumer_is_found_among_many(env, upstream):
    closed(env, "a")
    keys = {}
    for i in range(40):
        routes = [f"/x{i}", "/a"] if i == 17 else [f"/x{i}"]
        keys[f"c{i:02d}"] = env.client(f"c{i:02d}", routes)
    upstream.route(host="up.test").respond(json={})
    async with running(env) as gw:
        assert (await call(gw, "/a", keys["c17"])).status_code == 200
        assert (await call(gw, "/a", keys["c18"])).status_code == 403
        assert (await call(gw, "/a", keys["c00"])).status_code == 403
        assert (await call(gw, "/a", WRONG)).status_code == 401


# ------------------------------------------------------------ comment la clé est présentée


async def test_the_header_name_is_case_insensitive_and_the_value_is_trimmed(env, upstream):
    closed(env)
    key = env.client("rundeck", ["/a"])
    upstream.get("https://up.test/a").respond(json={})
    async with running(env) as gw:
        lower = await gw.client.get("/a", headers={"x-api-key": key})
        padded = await gw.client.get("/a", headers={"X-API-KEY": f"  {key}  "})
    assert lower.status_code == padded.status_code == 200


@pytest.mark.parametrize("value", ["", "   "])
async def test_an_empty_key_counts_as_missing(env, caplog, value):
    closed(env)
    env.client("rundeck", ["/a"])
    caplog.set_level(logging.INFO)
    async with running(env) as gw:
        response = await gw.client.get("/a", headers={"X-API-Key": value})
    assert response.status_code == 401
    assert accesses(caplog)[-1].denied == "missing_key"


async def test_two_key_headers_are_refused_even_if_one_is_right(env, upstream, caplog):
    closed(env)
    key = env.client("rundeck", ["/a"])
    upstream.get("https://up.test/a").respond(json={})
    caplog.set_level(logging.INFO)
    async with running(env) as gw:
        response = await gw.client.get("/a", headers=[("X-API-Key", key), ("X-API-Key", key)])
        reverse = await gw.client.get("/a", headers=[("X-API-Key", WRONG), ("X-API-Key", key)])
    assert response.status_code == reverse.status_code == 401
    assert accesses(caplog)[-1].denied == "invalid_key"


async def test_the_key_is_only_read_from_x_api_key(env, upstream):
    closed(env)
    key = env.client("rundeck", ["/a"])
    env.admin_key()
    upstream.get("https://up.test/a").respond(json={})
    async with running(env) as gw:
        for headers in (
            {"Authorization": f"Bearer {key}"},
            {"Authorization": key},
            {"Authorization": "Basic " + base64.b64encode(f"u:{key}".encode()).decode()},
            {"X-Admin-Key": key},
            {"Cookie": f"X-API-Key={key}"},
            {"X-Api-Key-Extra": key},
            {"Api-Key": key},
            {"X-Forwarded-For": key},
        ):
            response = await gw.client.get("/a", headers=headers)
            assert response.status_code == 401, headers
        in_query = await gw.client.get("/a", params={"api_key": key, "key": key, "X-API-Key": key})
        assert in_query.status_code == 401


async def test_the_key_is_never_sent_upstream(env, upstream):
    closed(env)
    key = env.client("rundeck", ["/a"])
    sent = upstream.get("https://up.test/a").respond(json={})
    async with running(env) as gw:
        await call(gw, "/a", key, headers={"Authorization": "Bearer client-token-0123456789"})
    request = sent.calls.last.request
    assert "x-api-key" not in request.headers
    assert "authorization" not in request.headers
    assert key not in str(request.headers) + str(request.url) + request.content.decode()


async def test_a_route_cannot_forward_the_key_even_if_it_asks_to(env):
    closed(env, forward_headers=["X-API-Key"])
    async with running(env) as gw:
        health = (await gw.client.get("/health")).json()
    assert health["routes"] == {"loaded": 0, "errors": 1, "degraded": 0}


# ------------------------------------------------------------------ rotation et secrets absents


async def test_changing_the_secret_changes_the_key_at_once(env, upstream):
    closed(env)
    old = env.client("rundeck", ["/a"])
    upstream.get("https://up.test/a").respond(json={})
    async with running(env) as gw:
        assert (await call(gw, "/a", old)).status_code == 200
        new = "rotated-key-0123456789abcdef"
        env.secret("CLIENT_RUNDECK_KEY", new)  # ni rechargement ni redémarrage
        assert (await call(gw, "/a", old)).status_code == 401
        assert (await call(gw, "/a", new)).status_code == 200


async def test_a_trailing_newline_in_the_secret_file_is_ignored(env, upstream):
    closed(env)
    env.client("rundeck", ["/a"])
    env.secret("CLIENT_RUNDECK_KEY", "file-key-0123456789abcdef\n")
    upstream.get("https://up.test/a").respond(json={})
    async with running(env) as gw:
        assert (await call(gw, "/a", "file-key-0123456789abcdef")).status_code == 200


async def test_the_key_can_come_from_an_environment_variable(env, upstream, monkeypatch):
    closed(env)
    env.client("rundeck", ["/a"], key=False)
    monkeypatch.setenv("APIGW_SECRET_CLIENT_RUNDECK_KEY", "env-key-0123456789abcdef")
    upstream.get("https://up.test/a").respond(json={})
    async with running(env) as gw:
        assert (await call(gw, "/a", "env-key-0123456789abcdef")).status_code == 200


async def test_a_consumer_whose_secret_is_missing_cannot_log_in_but_others_can(
    env, upstream, caplog
):
    closed(env)
    broken = env.client("broken", ["/a"], key=False)
    good = env.client("good", ["/a"])
    upstream.get("https://up.test/a").respond(json={})
    caplog.set_level(logging.INFO)
    async with running(env) as gw:
        assert (await call(gw, "/a", broken)).status_code == 401
        assert (await call(gw, "/a", good)).status_code == 200
        health = (await gw.client.get("/health")).json()
        env.secret("CLIENT_BROKEN_KEY", broken)  # le secret arrive : plus rien à faire
        assert (await call(gw, "/a", broken)).status_code == 200
        assert (await gw.client.get("/health")).json()["status"] == "ok"
    assert health["status"] == "degraded"
    assert health["clients"] == {"loaded": 2, "errors": 0, "degraded": 1}


async def test_a_missing_secret_is_reported_once_with_where_it_was_searched(env, caplog):
    closed(env)
    env.client("broken", ["/a"], key=False)
    caplog.set_level(logging.INFO)
    async with running(env) as gw:
        for _ in range(5):
            await call(gw, "/a", WRONG)
            await gw.gateway.reload()
    errors = [r for r in caplog.records if "clé introuvable" in r.getMessage()]
    assert len(errors) == 1
    assert errors[0].client == "broken"
    assert errors[0].secret == "CLIENT_BROKEN_KEY"
    assert any("CLIENT_BROKEN_KEY" in place for place in errors[0].searched)


async def test_a_problem_that_goes_away_and_comes_back_is_reported_again(env, caplog):
    closed(env)
    env.client("flaky", ["/a"], key=False)
    caplog.set_level(logging.INFO)
    async with running(env) as gw:
        env.secret("CLIENT_FLAKY_KEY", "flaky-key-0123456789abcdef")
        await gw.gateway.reload()
        (env.secrets / "CLIENT_FLAKY_KEY").unlink()
        await gw.gateway.reload()
    assert len([r for r in caplog.records if "clé introuvable" in r.getMessage()]) == 2


@pytest.mark.parametrize(
    "value",
    [
        "short",
        "has a space inside 0123456789",
        "tab\tinside-0123456789abcdef",
        "ünïcödé-0123456789abcdef",
        "x" * 257,
        "trailing-space-0123456789 ",
        " leading-space-0123456789",
        "del-char-0123456789\x7fabc",  # DEL n'est pas imprimable
        "mid\x00dle-0123456789abcdef",
    ],
)
async def test_a_key_that_is_too_weak_or_malformed_disables_its_consumer(
    env, upstream, caplog, value
):
    closed(env)
    env.client("weak", ["/a"])
    env.secret("CLIENT_WEAK_KEY", value)
    upstream.get("https://up.test/a").respond(json={})
    caplog.set_level(logging.INFO)
    async with running(env) as gw:
        response = await call(gw, "/a", value.strip().encode())  # octets : il y a du non-ASCII
        health = (await gw.client.get("/health")).json()
    assert response.status_code == 401
    assert health["clients"]["degraded"] == 1
    message = next(r for r in caplog.records if "clé inutilisable" in r.getMessage())
    assert "16 à 256 caractères" in message.getMessage()
    assert message.client == "weak"
    assert value.strip() not in logged(caplog)


@pytest.mark.parametrize("length", [16, 17, 64, 256])
async def test_keys_between_16_and_256_printable_characters_work(env, upstream, length):
    closed(env)
    env.client("ok", ["/a"])
    key = ("Aa1!" * 100)[:length]
    env.secret("CLIENT_OK_KEY", key)
    upstream.get("https://up.test/a").respond(json={})
    async with running(env) as gw:
        assert (await call(gw, "/a", key)).status_code == 200


async def test_a_15_character_key_is_refused(env):
    closed(env)
    env.client("short", ["/a"])
    env.secret("CLIENT_SHORT_KEY", "a" * 15)
    async with running(env) as gw:
        assert (await call(gw, "/a", "a" * 15)).status_code == 401


# ------------------------------------------------------------------------ clés en double


async def test_two_consumers_with_the_same_key_value_keep_only_the_first(env, upstream, caplog):
    closed(env)
    closed(env, "b")
    env.client("alice", ["/a", "/b"])
    env.client("bob", ["/b"], secret="BOB_KEY")
    env.secret("BOB_KEY", "key-of-alice-0123456789abcdef")  # la même valeur que celle d'alice
    upstream.route(host="up.test").respond(json={})
    caplog.set_level(logging.INFO)
    async with running(env) as gw:
        response = await call(gw, "/a", "key-of-alice-0123456789abcdef")
        health = (await gw.client.get("/health")).json()
    assert response.status_code == 200  # alice (le premier fichier), jamais bob
    assert health["clients"]["degraded"] == 1
    error = next(r for r in caplog.records if "identique à une autre" in r.getMessage())
    assert error.client == "bob"
    assert error.same_as == "du consommateur 'alice'"


async def test_a_consumer_cannot_have_the_administration_key(env, upstream, caplog):
    closed(env)
    admin = env.admin_key()
    env.client("sneaky", ["/a"])
    env.secret("CLIENT_SNEAKY_KEY", admin)
    upstream.get("https://up.test/a").respond(json={})
    caplog.set_level(logging.INFO)
    async with running(env) as gw:
        as_client = await call(gw, "/a", admin)
        as_admin = await gw.client.get("/_admin/routes/details", headers={"X-Admin-Key": admin})
    assert as_client.status_code == 401
    assert as_admin.status_code == 200
    error = next(r for r in caplog.records if "identique à une autre" in r.getMessage())
    assert error.same_as == "de l'administration"


# ---------------------------------------------------------------------- temps constant


async def test_every_key_is_compared_in_constant_time_and_always_all_of_them(
    env, upstream, monkeypatch
):
    closed(env)
    keys = [env.client(f"c{i}", ["/a"]) for i in range(4)]
    seen: list[tuple[bytes, bytes]] = []
    real = hmac.compare_digest

    def spy(a, b):
        seen.append((a, b))
        return real(a, b)

    monkeypatch.setattr("apigw.auth_inbound.hmac.compare_digest", spy)
    upstream.get("https://up.test/a").respond(json={})
    async with running(env) as gw:
        for presented in (keys[0], keys[3], WRONG, "x", "y" * 300):
            seen.clear()
            await call(gw, "/a", presented)
            assert len(seen) == 4, presented  # une comparaison par consommateur, jamais moins
            # Des empreintes de même longueur : ni la longueur ni le contenu de la clé n'influent.
            assert {len(a) for a, _ in seen} == {len(b) for _, b in seen} == {32}
            assert presented.encode() not in {a for pair in seen for a in pair}


async def test_an_unusable_consumer_is_not_compared_and_the_others_still_are(
    env, upstream, monkeypatch
):
    closed(env)
    env.client("gone", ["/a"], key=False)
    good = env.client("good", ["/a"])
    seen: list[int] = []
    real = hmac.compare_digest
    monkeypatch.setattr(
        "apigw.auth_inbound.hmac.compare_digest", lambda a, b: seen.append(1) or real(a, b)
    )
    upstream.get("https://up.test/a").respond(json={})
    async with running(env) as gw:
        assert (await call(gw, "/a", good)).status_code == 200
    assert len(seen) == 1


async def test_nothing_is_compared_when_no_key_is_presented(env, monkeypatch):
    closed(env)
    env.client("c", ["/a"])
    seen: list[int] = []
    monkeypatch.setattr("apigw.auth_inbound.hmac.compare_digest", lambda a, b: seen.append(1))
    async with running(env) as gw:
        assert (await call(gw)).status_code == 401
    assert seen == []


# ------------------------------------------------------------------------------------- logs


async def test_the_consumer_is_logged_on_success_and_on_403_but_never_the_key(
    env, upstream, caplog
):
    closed(env, "a")
    closed(env, "b")
    key = env.client("rundeck", ["/a"])
    upstream.route(host="up.test").respond(json={})
    caplog.set_level(logging.INFO)
    async with running(env) as gw:
        await call(gw, "/a", key)
        await call(gw, "/b", key)
        await call(gw, "/a", WRONG)
        await call(gw, "/a")
    ok, forbidden, wrong, missing = accesses(caplog)
    assert (ok.status, ok.consumer) == (200, "rundeck")
    assert (forbidden.status, forbidden.consumer, forbidden.denied) == (
        403,
        "rundeck",
        "route_not_allowed",
    )
    assert (wrong.status, wrong.denied) == (401, "invalid_key")
    assert (missing.status, missing.denied) == (401, "missing_key")
    assert not hasattr(wrong, "consumer") and not hasattr(missing, "consumer")
    text = logged(caplog)
    assert key not in text
    assert WRONG not in text


async def test_a_public_route_logs_no_consumer(env, upstream, caplog):
    env.route("open")
    key = env.client("rundeck", ["/open"])
    upstream.get("https://up.test/open").respond(json={})
    caplog.set_level(logging.INFO)
    async with running(env) as gw:
        await call(gw, "/open", key)
    assert not hasattr(accesses(caplog)[0], "consumer")


async def test_keys_never_reach_the_logs_even_in_debug(env, upstream, caplog):
    closed(env, debug=True)
    key = env.client("rundeck", ["/a"])
    admin = env.admin_key()
    upstream.get("https://up.test/a").respond(json={})
    caplog.set_level(logging.DEBUG)
    async with running(env, log_level="DEBUG") as gw:
        await call(gw, "/a", key)
        await gw.client.get("/_admin/routes/details", headers={"X-Admin-Key": admin})
        await call(gw, "/a", key[:-1] + "!")
    text = logged(caplog)
    assert key not in text
    assert admin not in text


async def test_a_consumer_refused_at_load_is_not_usable(env):
    closed(env)
    key = env.client("rundeck", ["/a"])
    env.raw("clients/rundeck.json", "{")  # le fichier devient invalide : la dernière version reste
    async with running(env) as gw:
        # Au démarrage il n'y a pas de version précédente : le consommateur n'existe pas.
        assert (await call(gw, "/a", key)).status_code == 401


async def test_a_consumer_keeps_working_when_its_file_becomes_invalid(env, upstream):
    closed(env)
    key = env.client("rundeck", ["/a"])
    upstream.get("https://up.test/a").respond(json={})
    async with running(env) as gw:
        assert (await call(gw, "/a", key)).status_code == 200
        env.raw("clients/rundeck.json", '{"name": "rundeck"}')
        await gw.gateway.reload()
        assert (await call(gw, "/a", key)).status_code == 200  # dernière version valide
        env.client("rundeck", ["/zzz"])
        await gw.gateway.reload()
        assert (await call(gw, "/a", key)).status_code == 403  # la nouvelle liste s'applique
