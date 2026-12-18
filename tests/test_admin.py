"""Administration : ``/_admin/*``, sa clé distincte, la page HTML, le JSON détaillé, la purge."""

import base64
import hmac
import json
import logging

import pytest
from helpers import logged, running

pytestmark = pytest.mark.anyio

ADMIN = "admin-key-0123456789abcdef"
EXCHANGE = {
    "type": "token_exchange",
    "token_request": {
        "method": "POST",
        "url": "https://idp.test/login",
        "body": {"username": "${secret:IDP_USER}", "password": "${secret:IDP_PASS}"},
    },
    "token_path": "access_token",
    "expires_in_path": "expires_in",
}


def as_admin(key=ADMIN):
    return {"X-Admin-Key": key}


def basic(user, password):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


async def get(gw, path, headers=None, **kwargs):
    return await gw.client.get(path, headers=as_admin() if headers is None else headers, **kwargs)


def accesses(caplog):
    return [r for r in caplog.records if r.name == "apigw.gateway" and r.getMessage() == "request"]


# --------------------------------------------------------------------------- la clé d'admin


@pytest.mark.parametrize(
    "path", ["/_admin", "/_admin/routes", "/_admin/routes/details", "/_admin/cache/purge"]
)
async def test_the_administration_is_closed_without_an_admin_key_configured(env, caplog, path):
    env.route("a")
    caplog.set_level(logging.INFO)
    async with running(env) as gw:
        nothing = await gw.client.get(path)
        guessing = await gw.client.get(path, headers=as_admin("anything-0123456789abcdef"))
        empty = await gw.client.get(path, headers=as_admin(""))
    assert nothing.status_code == guessing.status_code == empty.status_code == 401
    assert [r.denied for r in accesses(caplog)] == ["admin_disabled"] * 3
    assert len([r for r in caplog.records if "clé d'administration absente" in r.getMessage()]) == 1


async def test_the_missing_admin_key_is_logged_once_with_where_it_is_searched(env, caplog):
    caplog.set_level(logging.INFO)
    env.route("a")
    async with running(env) as gw:
        await gw.gateway.reload()
        await gw.gateway.reload()
    (warning,) = [r for r in caplog.records if "clé d'administration absente" in r.getMessage()]
    assert warning.levelno == logging.WARNING
    assert warning.secret == "ADMIN_KEY"
    assert any("ADMIN_KEY" in place for place in warning.searched)


async def test_the_wrong_and_the_missing_key_get_the_same_answer(env):
    env.admin_key()
    async with running(env) as gw:
        missing = await gw.client.get("/_admin/routes")
        wrong = await gw.client.get("/_admin/routes", headers=as_admin("wrong-0123456789abcdefgh"))
    assert missing.status_code == wrong.status_code == 401
    assert missing.json()["error"] == "unauthorized"
    assert missing.json()["message"] == wrong.json()["message"]
    assert wrong.json()["request_id"] == wrong.headers["x-request-id"]
    assert missing.headers["www-authenticate"] == wrong.headers["www-authenticate"]
    assert missing.headers["www-authenticate"] == 'Basic realm="apigw admin", charset="UTF-8"'


async def test_the_key_is_accepted_in_the_header_or_as_the_basic_password(env):
    env.route("a")
    env.admin_key()
    async with running(env) as gw:
        header = await get(gw, "/_admin/routes/details")
        for user in ("admin", "", "someone-else"):
            response = await get(gw, "/_admin/routes/details", basic(user, ADMIN))
            assert response.status_code == 200, user
    assert header.status_code == 200


async def test_a_key_with_colons_works_through_basic_auth(env):
    key = "with:colons:inside:0123456789"  # le mot de passe est tout ce qui suit le premier « : »
    env.admin_key(key)
    async with running(env) as gw:
        response = await get(gw, "/_admin/routes/details", basic("admin", key))
    assert response.status_code == 200


async def test_the_basic_scheme_name_is_case_insensitive(env):
    env.admin_key()
    token = base64.b64encode(f"admin:{ADMIN}".encode()).decode()
    async with running(env) as gw:
        for scheme in ("basic", "BASIC", "Basic"):
            response = await get(gw, "/_admin/routes", {"Authorization": f"{scheme} {token}"})
            assert response.status_code == 200, scheme


async def test_an_absent_credential_and_a_wrong_one_are_told_apart_in_the_logs_only(env, caplog):
    env.admin_key()
    nothing = [
        {},
        {"X-Admin-Key": ""},
        {"X-Admin-Key": "   "},
        {"Authorization": "Basic"},
        {"Authorization": "Basic !!!"},
        {"Authorization": "Bearer " + ADMIN},
        basic("admin", ""),
        {"Authorization": "Basic " + base64.b64encode(ADMIN.encode()).decode()},
    ]
    caplog.set_level(logging.INFO)
    async with running(env) as gw:
        for headers in nothing:
            assert (await get(gw, "/_admin/routes", headers)).status_code == 401
    assert [r.denied for r in accesses(caplog)] == ["missing_key"] * len(nothing)


async def test_basic_credentials_must_be_strict_base64(env):
    env.admin_key()
    good = base64.b64encode(f"admin:{ADMIN}".encode()).decode()
    assert good.endswith("=")  # de quoi tester un remplissage retiré
    tokens = [good + "!", "!" + good, good[:10] + "*" + good[10:], good.rstrip("=")]
    async with running(env) as gw:
        assert (
            await get(gw, "/_admin/routes", {"Authorization": f"Basic {good}"})
        ).status_code == 200
        for token in tokens:
            response = await get(gw, "/_admin/routes", {"Authorization": f"Basic {token}"})
            assert response.status_code == 401, token


async def test_the_header_value_is_trimmed(env):
    env.admin_key()
    async with running(env) as gw:
        response = await get(gw, "/_admin/routes/details", as_admin(f"  {ADMIN}  "))
    assert response.status_code == 200


@pytest.mark.parametrize(
    "headers",
    [
        {"X-Admin-Key": ""},
        {"X-Admin-Key": "   "},
        {"X-Admin-Key": ADMIN[:-1]},
        {"X-Admin-Key": ADMIN + "x"},
        {"X-Admin-Key": ADMIN.upper()},
        {"Authorization": "Bearer " + ADMIN},  # seulement Basic
        {"Authorization": ADMIN},
        {"Authorization": "Basic"},
        {"Authorization": "Basic "},
        {"Authorization": "Basic !!!not-base64!!!"},
        {"Authorization": "Basic " + base64.b64encode(ADMIN.encode()).decode()},  # pas de « : »
        {"Authorization": "Basic " + base64.b64encode(b"admin:").decode()},  # mot de passe vide
        {"Authorization": "Basic " + base64.b64encode(f"admin:{ADMIN}x".encode()).decode()},
        basic("admin", ADMIN + "é"),  # la bonne clé suivie d'un caractère hors ASCII
        basic("admin", ADMIN + "€"),
        {"Authorization": "Basic " + base64.b64encode(b"admin:\xff\xfe").decode()},  # pas UTF-8
        {"Authorization": "Basic " + base64.b64encode(ADMIN.encode()).decode() + "A"},
        {"X-API-Key": ADMIN},  # l'en-tête des consommateurs n'ouvre pas l'administration
        {"Cookie": f"X-Admin-Key={ADMIN}"},
    ],
)
async def test_anything_else_is_refused(env, headers):
    env.admin_key()
    async with running(env) as gw:
        response = await get(gw, "/_admin/routes/details", headers)
    assert response.status_code == 401


async def test_two_admin_key_headers_are_refused(env):
    env.admin_key()
    async with running(env) as gw:
        response = await gw.client.get(
            "/_admin/routes", headers=[("X-Admin-Key", ADMIN), ("X-Admin-Key", ADMIN)]
        )
    assert response.status_code == 401


async def test_the_admin_header_wins_over_basic(env):
    env.admin_key()
    async with running(env) as gw:
        wrong_header = await get(
            gw, "/_admin/routes", {**as_admin("wrong-0123456789abcdefgh"), **basic("a", ADMIN)}
        )
    assert wrong_header.status_code == 401


async def test_a_consumer_key_never_opens_the_administration(env):
    env.route("a", public=None)
    env.admin_key()
    key = env.client("root", ["/*", "/_admin/*", "/_admin"])
    async with running(env) as gw:
        for headers in ({"X-API-Key": key}, {"X-Admin-Key": key}, basic("root", key)):
            response = await get(gw, "/_admin/routes/details", headers)
            assert response.status_code == 401, headers


async def test_the_admin_key_never_opens_a_route(env, upstream):
    env.route("a", public=None)
    env.admin_key()
    env.client("rundeck", ["/a"])
    upstream.get("https://up.test/a").respond(json={})
    async with running(env) as gw:
        for headers in ({"X-API-Key": ADMIN}, {"X-Admin-Key": ADMIN}, basic("u", ADMIN)):
            response = await gw.client.get("/a", headers=headers)
            assert response.status_code == 401, headers


async def test_changing_the_admin_secret_changes_the_key_at_once(env):
    env.admin_key()
    async with running(env) as gw:
        assert (await get(gw, "/_admin/routes/details")).status_code == 200
        env.admin_key("rotated-admin-0123456789abcdef")
        assert (await get(gw, "/_admin/routes/details")).status_code == 401
        rotated = as_admin("rotated-admin-0123456789abcdef")
        assert (await get(gw, "/_admin/routes/details", rotated)).status_code == 200


async def test_the_admin_key_can_come_from_the_environment(env, monkeypatch):
    monkeypatch.setenv("APIGW_SECRET_ADMIN_KEY", "env-admin-0123456789abcdef")
    async with running(env) as gw:
        ok = await get(gw, "/_admin/routes/details", as_admin("env-admin-0123456789abcdef"))
    assert ok.status_code == 200


@pytest.mark.parametrize(
    "value",
    ["short", "has a space 0123456789", "é" * 20, "x" * 300, "del-0123456789abcdef\x7f"],
)
async def test_an_unusable_admin_key_keeps_the_administration_closed(env, caplog, value):
    env.secret("ADMIN_KEY", value)
    caplog.set_level(logging.INFO)
    async with running(env) as gw:
        response = await get(gw, "/_admin/routes", as_admin(value.encode()))
    assert response.status_code == 401
    (error,) = [r for r in caplog.records if "clé d'administration inutilisable" in r.getMessage()]
    assert error.levelno == logging.ERROR and error.secret == "ADMIN_KEY"
    assert "16 à 256 caractères" in error.getMessage()
    assert accesses(caplog)[-1].denied == "admin_disabled"


async def test_a_password_never_matches_a_key_that_merely_looks_like_it(env):
    # « € » n'existe pas en latin-1 : un encodage qui le remplacerait par « ? » donnerait au mot de
    # passe « €€€… » la même empreinte qu'une clé faite de « ? ».
    env.admin_key("?" * 16)
    async with running(env) as gw:
        lookalike = await get(gw, "/_admin/routes", basic("u", "€" * 16))
        genuine = await get(gw, "/_admin/routes", basic("u", "?" * 16))
    assert lookalike.status_code == 401
    assert genuine.status_code == 200


async def test_the_admin_key_is_compared_in_constant_time(env, monkeypatch):
    env.admin_key()
    seen: list[tuple[bytes, bytes]] = []
    real = hmac.compare_digest

    def spy(a, b):
        seen.append((a, b))
        return real(a, b)

    monkeypatch.setattr("apigw.auth_inbound.hmac.compare_digest", spy)
    async with running(env) as gw:
        for presented in (ADMIN, "x", "y" * 400, "wrong-0123456789abcdefgh"):
            seen.clear()
            await get(gw, "/_admin/routes/details", as_admin(presented))
            assert len(seen) == 1
            assert {len(seen[0][0]), len(seen[0][1])} == {32}
            assert presented.encode() not in seen[0]
        seen.clear()
        await get(gw, "/_admin/routes/details", {})
        assert seen == []  # rien à comparer sans clé


async def test_why_a_call_was_refused_is_in_the_logs_only(env, caplog):
    env.admin_key()
    caplog.set_level(logging.INFO)
    async with running(env) as gw:
        await get(gw, "/_admin/routes", {})
        await get(gw, "/_admin/routes", as_admin("wrong-0123456789abcdefgh"))
        await get(gw, "/_admin/routes")
    denied = [getattr(r, "denied", None) for r in accesses(caplog)]
    assert denied == ["missing_key", "invalid_key", None]
    assert not hasattr(accesses(caplog)[0], "consumer")  # refusé : personne d'identifié
    assert accesses(caplog)[2].consumer == "_admin"


async def test_the_keys_never_reach_the_logs(env, caplog):
    env.route("a")
    env.admin_key()
    key = env.client("rundeck", ["/a"])
    caplog.set_level(logging.DEBUG)
    async with running(env, log_level="DEBUG") as gw:
        await get(gw, "/_admin/routes")
        await get(gw, "/_admin/routes/details")
        await get(gw, "/_admin/routes", basic("admin", ADMIN))
        await get(gw, "/_admin/routes", as_admin("wrong-0123456789abcdefgh"))
        await gw.client.get("/a", headers={"X-API-Key": key})
    text = logged(caplog)
    assert ADMIN not in text and key not in text
    assert "wrong-0123456789abcdefgh" not in text
    assert base64.b64encode(f"admin:{ADMIN}".encode()).decode() not in text


# --------------------------------------------------------------------- aiguillage et 404/405


async def test_unknown_admin_paths_are_401_without_the_key_and_404_with_it(env):
    env.admin_key()
    async with running(env) as gw:
        for path in ("/_admin/nothing", "/_admin/routes/", "/_admin/ROUTES", "/_admin/routes/x"):
            assert (await gw.client.get(path)).status_code == 401, path
            assert (await get(gw, path)).status_code == 404, path


async def test_a_wrong_method_is_405_with_allow_but_only_after_the_key(env):
    env.admin_key()
    async with running(env) as gw:
        denied = await gw.client.post("/_admin/routes")
        page = await gw.client.post("/_admin/routes", headers=as_admin())
        details = await gw.client.delete("/_admin/routes/details", headers=as_admin())
        purge = await gw.client.get("/_admin/cache/purge", headers=as_admin())
        index = await gw.client.put("/_admin", headers=as_admin())
    assert denied.status_code == 401
    assert [r.status_code for r in (page, details, purge, index)] == [405] * 4
    assert [r.headers["allow"] for r in (page, details, purge, index)] == [
        "GET",
        "GET",
        "POST",
        "GET",
    ]
    assert page.json()["error"] == "method_not_allowed"


async def test_head_works_on_the_pages(env):
    env.admin_key()
    async with running(env) as gw:
        response = await gw.client.head("/_admin/routes", headers=as_admin())
    assert response.status_code == 200
    assert response.content == b""


@pytest.mark.parametrize("path", ["/_admin", "/_admin/"])
async def test_the_administration_root_leads_to_the_page(env, path):
    env.admin_key()
    async with running(env) as gw:
        anonymous = await gw.client.get(path)
        response = await get(gw, path)
    assert anonymous.status_code == 401
    assert response.status_code == 307
    assert response.headers["location"] == "/_admin/routes"


async def test_a_path_that_only_looks_like_the_administration_is_an_ordinary_path(env):
    env.admin_key()
    async with running(env) as gw:
        lookalike = await get(gw, "/_adminx")
        other = await get(gw, "/x/_admin/routes")
    # Ni l'une ni l'autre n'est l'administration : sans clé de consommateur, c'est un 401 ordinaire.
    for response in (lookalike, other):
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == 'ApiKey realm="apigw"'


async def test_administration_paths_cannot_be_claimed_by_a_route(env):
    env.raw("routes/x.json", json.dumps({"path": "/_admin/routes", "upstream": "https://u.test/"}))
    env.admin_key()
    async with running(env) as gw:
        health = (await gw.client.get("/health")).json()
        page = await get(gw, "/_admin/routes")
    assert health["routes"]["errors"] == 1
    assert page.status_code == 200 and "text/html" in page.headers["content-type"]


async def test_the_encoded_slash_does_not_bypass_the_key(env):
    env.admin_key()
    async with running(env) as gw:
        response = await gw.client.get("/_admin%2Froutes/details")
    assert response.status_code == 401


# ------------------------------------------------------------------------------- la page HTML


async def test_the_page_lists_the_routes(env):
    env.admin_key()
    env.route("open", methods=["GET", "POST"], description="Ouverte à tous")
    env.route("private", path="/v1/private", public=None, upstream="https://api.example.com/p")
    env.route("with-param", path="/orgs/{org}/repos", public=None)
    env.file_route("export", "rundeck/export.json", path="/rundeck/export")
    async with running(env) as gw:
        response = await get(gw, "/_admin/routes")
    page = response.text
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    assert "4 routes" in page
    assert 'class="tag ok">ok<' in page
    # le chemin d'une route sans paramètre se suit ; celui d'une route à paramètre non
    assert '<a href="/open"><code>/open</code></a>' in page
    assert '<a href="/v1/private"><code>/v1/private</code></a>' in page
    assert "<code>/orgs/<em>{org}</em>/repos</code>" in page
    assert 'href="/orgs' not in page
    assert '<span class="m get">GET</span><span class="m post">POST</span>' in page
    assert "Ouverte à tous" in page
    assert "api.example.com" in page and "up.test" in page
    assert "fichier déposé" in page and "rundeck/export.json" in page
    assert page.count("publique") == 2 and page.count("clé requise") == 2


async def test_the_page_says_which_routes_are_open_and_which_need_a_key(env):
    env.admin_key()
    env.route("open")
    env.route("closed", public=None)
    async with running(env) as gw:
        page = (await get(gw, "/_admin/routes")).text
    rows = {
        path: next(r for r in page.split("<tr>") if f"<code>{path}</code>" in r)
        for path in ("/open", "/closed")
    }
    assert 'class="tag open">publique' in rows["/open"] and "clé requise" not in rows["/open"]
    assert 'class="tag closed">clé requise' in rows["/closed"] and "publique" not in rows["/closed"]


async def test_the_routes_are_sorted_by_path(env):
    env.admin_key()
    env.route("z-first", path="/a")
    env.route("a-last", path="/z")
    env.route("middle", path="/m")
    async with running(env) as gw:
        page = (await get(gw, "/_admin/routes")).text
    assert (
        page.index("<code>/a</code>")
        < page.index("<code>/m</code>")
        < page.index("<code>/z</code>")
    )


async def test_a_post_only_route_is_not_a_link(env):
    env.admin_key()
    env.route("send", methods=["POST"])
    async with running(env) as gw:
        page = (await get(gw, "/_admin/routes")).text
    assert "<code>/send</code>" in page
    assert 'href="/send"' not in page


async def test_the_page_escapes_everything_it_shows(env):
    env.admin_key()
    attack = '<script>alert(1)</script>"><img src=x onerror=alert(2)>'
    env.route("xss", description=attack)
    env.raw('routes/<b>x&y".json', "{")  # un nom de fichier hostile, dans un fichier refusé
    env.raw(
        "routes/bad.json", json.dumps({"path": "/b", "upstream": "https://u.test/", "x": attack})
    )
    async with running(env) as gw:
        page = (await get(gw, "/_admin/routes")).text
    assert "<script>alert" not in page and "<img src=x" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "&quot;&gt;&lt;img src=x onerror=alert(2)&gt;" in page
    assert "<b>x&y" not in page and "&lt;b&gt;x&amp;y&quot;.json" in page
    assert page.count("<script") == 0 and " onerror" not in page.replace("onerror=alert", "")


async def test_the_page_has_no_script_and_loads_nothing_from_elsewhere(env):
    env.admin_key()
    env.route("a")
    async with running(env) as gw:
        response = await get(gw, "/_admin/routes")
    page = response.text
    assert "<script" not in page and "<iframe" not in page and '<link rel="stylesheet"' not in page
    assert "src=" not in page and "@import" not in page and "url(" not in page
    assert "http://" not in page and "https://" not in page
    assert response.headers["content-security-policy"] == (
        "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'none'"
    )


@pytest.mark.parametrize("path", ["/_admin/routes", "/_admin/routes/details"])
async def test_admin_answers_are_not_cacheable_nor_sniffable_nor_framable(env, path):
    env.admin_key()
    async with running(env) as gw:
        response = await get(gw, path)
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"


async def test_the_page_shows_what_was_refused_and_what_stays_in_service(env):
    env.admin_key()
    env.route("good")
    env.raw("routes/broken.json", "{")
    env.client("ok", ["/good"])
    async with running(env) as gw:
        first = (await get(gw, "/_admin/routes")).text
        env.route("good", path="/good", unknown_field=1)  # devient invalide : l'ancienne reste
        await gw.gateway.reload()
        second = (await get(gw, "/_admin/routes")).text
    assert "Configuration refusée" in first
    assert "routes/broken.json" in first and "JSON invalide" in first
    assert "dernière version valide" not in first
    assert "routes/good.json" in second and "la dernière version valide reste en service" in second
    assert (
        "1 route · 1 consommateur ·" in second
    )  # au singulier : ni « routes » ni « consommateurs »


async def test_the_page_counts_routes_and_consumers_in_the_plural(env):
    env.admin_key()
    env.route("a")
    env.route("b")
    env.client("one", ["/a"])
    env.client("two", ["/b"])
    async with running(env) as gw:
        page = (await get(gw, "/_admin/routes")).text
    assert "2 routes · 2 consommateurs ·" in page


async def test_the_page_without_any_route_says_so(env):
    env.admin_key()
    async with running(env) as gw:
        page = (await get(gw, "/_admin/routes")).text
    assert "Aucune route chargée" in page
    assert "0 route · 0 consommateur" in page


async def test_the_page_shows_the_global_status(env):
    env.admin_key()
    env.route("a", headers={"X-Token": "${secret:MISSING_TOKEN}"})
    async with running(env) as gw:
        page = (await get(gw, "/_admin/routes")).text
    assert 'class="tag degraded">degraded<' in page


async def test_the_page_shows_no_secret_reference_nor_value(env):
    env.admin_key()
    env.secret("TOKEN", "super-secret-token-value-0123456789")
    env.route("a", headers={"X-Token": "${secret:TOKEN}"}, description="route a")
    async with running(env) as gw:
        await gw.client.get("/a")  # le secret est lu : il est connu du masque
        page = (await get(gw, "/_admin/routes")).text
    assert "super-secret-token-value" not in page
    assert "${secret" not in page and "X-Token" not in page


async def test_the_page_links_to_the_details_and_the_health_endpoints(env):
    env.admin_key()
    async with running(env) as gw:
        page = (await get(gw, "/_admin/routes")).text
    assert 'href="/_admin/routes/details"' in page and 'href="/health"' in page


async def test_the_page_is_stable_utf8_with_the_language_declared(env):
    env.admin_key()
    env.route("a", description="Écrit en français : é à ü — « ok »")
    async with running(env) as gw:
        response = await get(gw, "/_admin/routes")
    assert response.text.startswith('<!doctype html><html lang="fr"><head><meta charset="utf-8">')
    assert "Écrit en français : é à ü — « ok »" in response.text
    assert 'name="robots" content="noindex"' in response.text


# ----------------------------------------------------------------------------- le JSON détaillé


async def details(gw, **kwargs):
    response = await get(gw, "/_admin/routes/details", **kwargs)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    return response.json()


async def test_the_details_describe_every_route(env, upstream):
    env.admin_key()
    env.secret("TOKEN", "token-value-0123456789abcdef")
    env.route(
        "b",
        public=None,
        description="Route B",
        methods=["GET", "POST"],
        headers={"X-Token": "${secret:TOKEN}"},
        cache_ttl=60,
    )
    env.route("a", path="/orgs/{org}/a", headers={"X-Other": "${secret:ABSENT}"})
    async with running(env) as gw:
        body = await details(gw)
    assert [r["id"] for r in body["routes"]] == ["a", "b"]  # triées par identifiant
    a, b = body["routes"]
    assert (a["file"], a["path"], a["methods"], a["public"]) == (
        "routes/a.json",
        "/orgs/{org}/a",
        ["GET"],
        True,
    )
    assert (b["public"], b["methods"], b["description"], b["type"]) == (
        False,
        ["GET", "POST"],
        "Route B",
        "upstream",
    )
    assert b["definition"]["cache_ttl"] == 60
    assert b["definition"]["headers"] == {"X-Token": "${secret:TOKEN}"}  # tel qu'écrit
    assert b["secrets"] == {"TOKEN": "present"} and b["degraded"] is False
    assert a["secrets"] == {"ABSENT": "missing"} and a["degraded"] is True
    assert "auth" not in a and "files" not in a
    assert body["errors"] == [] and body["files"] == [] and body["clients"] == []
    assert body["generated_at"].endswith("Z") and body["config_loaded_at"].endswith("Z")


async def test_the_details_never_contain_a_secret_value(env):
    env.admin_key()
    env.secret("TOKEN", "super-secret-token-value-0123456789")
    env.secret("OTHER", "another-secret-value-abcdef0123456789")
    key = env.client("rundeck", ["/a"])
    env.route("a", headers={"X-Token": "${secret:TOKEN}", "X-Other": "${secret:OTHER}"})
    async with running(env) as gw:
        before = (await get(gw, "/_admin/routes/details")).text
        await gw.client.get("/a", headers={"X-API-Key": key})  # les secrets sont lus
        after = (await get(gw, "/_admin/routes/details")).text
    for text in (before, after):
        assert "super-secret-token-value" not in text
        assert "another-secret-value" not in text
        assert key not in text and ADMIN not in text
        assert "${secret:TOKEN}" in text  # la référence, elle, est montrée


async def test_a_known_secret_value_is_masked_even_where_it_should_not_be(env):
    """Dernière barrière : si une valeur secrète se retrouve dans la configuration (une erreur de
    l'auteur), le masque des logs la remplace aussi ici."""
    env.admin_key()
    env.secret("TOKEN", "super-secret-token-value-0123456789")
    env.route(
        "a",
        headers={"X-Token": "${secret:TOKEN}"},
        description="super-secret-token-value-0123456789",
    )
    async with running(env) as gw:
        await gw.client.get("/a")  # lit le secret : il devient connu du masque
        text = (await get(gw, "/_admin/routes/details")).text
        body = json.loads(text)
    assert "super-secret-token-value" not in text
    assert body["routes"][0]["description"] == "***"


async def test_the_page_masks_a_known_secret_value_too(env):
    env.admin_key()
    env.secret("TOKEN", "super-secret-token-value-0123456789")
    env.route(
        "a",
        headers={"X-Token": "${secret:TOKEN}"},
        description="super-secret-token-value-0123456789",
    )
    async with running(env) as gw:
        await gw.client.get("/a")  # lit le secret : il devient connu du masque
        page = (await get(gw, "/_admin/routes")).text
    assert "super-secret-token-value" not in page
    assert '<td class="muted">***</td>' in page


async def test_masking_a_secret_never_breaks_the_markup_of_the_page(env):
    env.admin_key()
    env.secret("ODD", "span")  # un secret qui est aussi un mot du balisage
    env.route("a", headers={"X-Odd": "${secret:ODD}"}, description="un span ici")
    async with running(env) as gw:
        await gw.client.get("/a")
        page = (await get(gw, "/_admin/routes")).text
    assert '<span class="m get">GET</span>' in page  # le balisage est intact
    assert "un *** ici" in page  # la donnée, elle, est masquée


async def test_the_details_show_the_state_of_each_auth_provider(env, upstream):
    env.admin_key()
    env.secret("IDP_USER", "svc-user-0123456789")
    env.secret("IDP_PASS", "svc-pass-0123456789")
    env.secret("STATIC", "static-token-0123456789")
    env.auth("aria", **EXCHANGE)
    env.auth("github", type="bearer", token="${secret:STATIC}")
    env.route("projects", auth="aria")
    env.route("repos", auth="github")
    idp = upstream.post("https://idp.test/login").respond(
        json={"access_token": "tok-secret-0123456789", "expires_in": 3600}
    )
    upstream.get("https://up.test/projects").respond(json={})
    upstream.get("https://up.test/repos").respond(json={})
    async with running(env) as gw:
        before = await details(gw)
        await gw.client.get("/projects")
        await gw.client.get("/repos")
        after = await details(gw)
        idp.respond(500)
        gw.gateway.auth.get("aria")._credential = None  # le jeton disparaît : on le redemande
        await gw.client.get("/projects")
        failed = await details(gw)
    aria_before = next(p for p in before["auth"] if p["name"] == "aria")
    aria_after = next(p for p in after["auth"] if p["name"] == "aria")
    aria_failed = next(p for p in failed["auth"] if p["name"] == "aria")
    assert aria_before["token_present"] is False and aria_before["last_error"] is None
    assert "expires_at" not in aria_before and aria_before["refreshes"] == 0
    assert aria_after["token_present"] is True and aria_after["refreshes"] == 1
    assert aria_after["expires_at"].endswith("Z") and aria_after["last_refresh"].endswith("Z")
    assert aria_failed["token_present"] is False and aria_failed["last_error"]
    assert aria_after["secrets"] == {"IDP_PASS": "present", "IDP_USER": "present"}
    assert aria_after["type"] == "token_exchange" and aria_after["file"] == "auth/aria.json"
    github = next(p for p in after["auth"] if p["name"] == "github")
    assert github["type"] == "bearer" and github["secrets"] == {"STATIC": "present"}
    # le jeton lui-même n'est nulle part
    assert "tok-secret-0123456789" not in json.dumps([before, after, failed])
    # et la même information est jointe à chaque route qui s'en sert
    route = next(r for r in after["routes"] if r["id"] == "projects")
    assert route["auth"]["name"] == "aria" and route["auth"]["token_present"] is True
    assert route["secrets"] == {"IDP_PASS": "present", "IDP_USER": "present"}


async def test_a_provider_that_has_just_been_removed_does_not_break_the_details(env, monkeypatch):
    # Entre le remplacement de la configuration et celui des fournisseurs, l'état de celui qu'on
    # vient de supprimer existe encore : il est ignoré, il ne fait pas échouer la page.
    env.admin_key()
    env.secret("STATIC", "static-token-0123456789")
    env.auth("github", type="bearer", token="${secret:STATIC}")
    env.route("repos", auth="github")
    async with running(env) as gw:
        real = gw.gateway.auth.status()
        monkeypatch.setattr(gw.gateway.auth, "status", lambda: [*real, {**real[0], "name": "gone"}])
        response = await get(gw, "/_admin/routes/details")
    assert response.status_code == 200
    assert [p["name"] for p in response.json()["auth"]] == ["github"]


async def test_a_missing_provider_secret_degrades_the_routes_that_use_it(env):
    env.admin_key()
    env.auth("github", type="bearer", token="${secret:NOT_THERE}")
    env.route("repos", auth="github")
    async with running(env) as gw:
        body = await details(gw)
    route = body["routes"][0]
    assert route["degraded"] is True and route["secrets"] == {"NOT_THERE": "missing"}
    assert body["auth"][0]["secrets"] == {"NOT_THERE": "missing"}


async def test_the_details_show_the_dropped_files_of_a_route(env):
    env.admin_key()
    env.file_route("export", "rundeck/export.json", path="/rundeck/export")
    env.file_route("by-project", "rundeck/{project}/export.json", path="/rundeck/{project}/e")
    env.drop("rundeck/export.json", {"a": 1})
    env.drop("rundeck/prod/export.json", [1, 2, 3])
    async with running(env) as gw:
        before = await details(gw)
        await gw.client.get("/rundeck/export")
        await gw.client.get("/rundeck/prod/e")
        after = await details(gw)
    export_before = next(r for r in before["routes"] if r["id"] == "export")
    assert export_before["type"] == "local_file"
    assert export_before["files"] == [{"file": "rundeck/export.json", "state": "not_loaded"}]
    by_project_before = next(r for r in before["routes"] if r["id"] == "by-project")
    assert by_project_before["files"] == []  # un modèle à paramètre : rien de lu pour l'instant
    assert before["files"] == []
    export = next(r for r in after["routes"] if r["id"] == "export")
    (info,) = export["files"]
    assert info["file"] == "rundeck/export.json" and info["state"] == "ok"
    assert info["size"] == len(json.dumps({"a": 1}))
    assert info["modified"].endswith("Z") and len(info["version"]) == 12
    by_project = next(r for r in after["routes"] if r["id"] == "by-project")
    assert [f["file"] for f in by_project["files"]] == ["rundeck/prod/export.json"]
    assert [f["file"] for f in after["files"]] == [
        "rundeck/export.json",
        "rundeck/prod/export.json",
    ]


async def test_a_route_only_lists_the_files_its_own_template_describes(env):
    env.admin_key()
    env.file_route("dotted", "a/export.json", path="/dotted")
    env.file_route("other", "a/exportXjson", path="/other")  # « . » n'est pas « n'importe quoi »
    env.file_route("deep", "b/{name}/x.json", path="/deep/{name}")
    env.file_route("deeper", "b/one/two/x.json", path="/deeper")  # lu aussi, mais pas par « deep »
    env.drop("a/export.json", [1])
    env.drop("a/exportXjson", [2, 3])
    env.drop("b/one/x.json", [4])
    env.drop("b/one/two/x.json", [5])  # un paramètre ne couvre qu'un segment
    async with running(env) as gw:
        for path in ("/dotted", "/other", "/deep/one", "/deeper"):
            await gw.client.get(path)
        body = await details(gw)
    files = {r["id"]: [f["file"] for f in r["files"]] for r in body["routes"]}
    assert files == {
        "deep": ["b/one/x.json"],
        "deeper": ["b/one/two/x.json"],
        "dotted": ["a/export.json"],
        "other": ["a/exportXjson"],
    }


async def test_a_refused_drop_is_reported_without_its_data(env):
    env.admin_key()
    env.schema("s.json", {"type": "object", "required": ["items"]})
    env.file_route("export", "x.json", schema="schemas/s.json")
    env.drop("x.json", {"items": []})
    async with running(env) as gw:
        await gw.client.get("/export")
        ok = (await details(gw))["routes"][0]["files"][0]
        env.drop("x.json", {"customer": "Jane Doe, secret-card-4242"})
        await gw.client.get("/export")  # la nouvelle version est refusée, l'ancienne reste servie
        stale = await details(gw)
        env.drop("y.json", "{")
    stale_info = stale["routes"][0]["files"][0]
    assert ok["state"] == "ok" and "error" not in ok
    assert stale_info["state"] == "stale"
    assert "champ requis manquant : items" in stale_info["error"]
    assert "Jane Doe" not in json.dumps(stale) and "secret-card-4242" not in json.dumps(stale)
    assert stale_info["size"] == len(json.dumps({"items": []}))  # la version qui reste servie


async def test_a_file_that_was_never_valid_is_refused_not_stale(env):
    env.admin_key()
    env.file_route("export", "x.json")
    env.drop("x.json", "{")
    async with running(env) as gw:
        await gw.client.get("/export")
        info = (await details(gw))["routes"][0]["files"][0]
    assert info["state"] == "refused" and info["error"]
    assert "size" not in info and "version" not in info


async def test_the_details_list_the_consumers_without_their_keys(env):
    env.admin_key()
    env.route("a")
    ok = env.client("rundeck", ["/a", "/b/*"], description="Jobs Rundeck")
    env.client("gone", ["/a"], key=False)
    env.client("weak", ["/a"])
    env.secret("CLIENT_WEAK_KEY", "too-short")
    env.client("twin", ["/a"], secret="TWIN_KEY")
    env.secret("TWIN_KEY", ok)
    async with running(env) as gw:
        body = await details(gw)
        text = json.dumps(body)
    clients = {c["name"]: c for c in body["clients"]}
    assert list(clients) == ["gone", "rundeck", "twin", "weak"]
    assert clients["rundeck"] == {
        "name": "rundeck",
        "file": "clients/rundeck.json",
        "description": "Jobs Rundeck",
        "routes": ["/a", "/b/*"],
        "key": {"secret": "CLIENT_RUNDECK_KEY", "state": "ok"},
    }
    assert clients["gone"]["key"] == {"secret": "CLIENT_GONE_KEY", "state": "missing"}
    assert clients["weak"]["key"]["state"] == "invalid"
    assert clients["twin"]["key"] == {
        "secret": "TWIN_KEY",
        "state": "duplicate",
        "same_as": "du consommateur 'rundeck'",
    }
    assert ok not in text and ADMIN not in text


async def test_the_details_list_the_refused_files(env):
    env.admin_key()
    env.route("good")
    env.raw("routes/broken.json", "{")
    env.raw("clients/bad.json", json.dumps({"name": "bad", "key": "literal-0123456789abcdef"}))
    async with running(env) as gw:
        body = await details(gw)
        env.route("good", unknown=1)
        await gw.gateway.reload()
        later = await details(gw)
    files = {e["file"]: e for e in body["errors"]}
    assert sorted(files) == ["clients/bad.json", "routes/broken.json"]
    assert files["routes/broken.json"] == {
        "file": "routes/broken.json",
        "message": files["routes/broken.json"]["message"],
        "previous_kept": False,
    }
    assert "literal-0123456789abcdef" not in json.dumps(body)
    assert {e["file"]: e["previous_kept"] for e in later["errors"]}["routes/good.json"] is True


async def test_the_details_are_valid_json_even_with_odd_names(env):
    env.admin_key()
    env.route("é-ü", path="/ok", description='\u2028 \x07 \ud83d\ude00 "quoted" \\ back')
    async with running(env) as gw:
        response = await get(gw, "/_admin/routes/details")
    assert response.json()["routes"][0]["id"] == "é-ü"


# ----------------------------------------------------------------------------- la purge


async def cached(env, upstream, *names):
    calls = {}
    for name in names:
        env.route(name, cache_ttl=300)
        calls[name] = upstream.get(f"https://up.test/{name}").respond(json={"n": name})
    return calls


async def test_purge_empties_the_whole_cache(env, upstream):
    env.admin_key()
    calls = await cached(env, upstream, "a", "b")
    async with running(env) as gw:
        for name in ("a", "b"):
            assert (await gw.client.get(f"/{name}")).headers["x-gateway-cache"] == "miss"
            assert (await gw.client.get(f"/{name}")).headers["x-gateway-cache"] == "hit"
        purged = await gw.client.post("/_admin/cache/purge", headers=as_admin())
        again = [await gw.client.get(f"/{name}") for name in ("a", "b")]
    assert purged.status_code == 200
    assert purged.json() == {"purged": 2, "route": None}
    assert purged.headers["cache-control"] == "no-store"
    assert purged.headers["content-type"] == "application/json"
    assert [r.headers["x-gateway-cache"] for r in again] == ["miss", "miss"]
    assert calls["a"].call_count == calls["b"].call_count == 2


async def test_purge_can_target_one_route(env, upstream):
    env.admin_key()
    calls = await cached(env, upstream, "a", "b")
    async with running(env) as gw:
        for name in ("a", "b"):
            await gw.client.get(f"/{name}")
        purged = await gw.client.post("/_admin/cache/purge?route=a", headers=as_admin())
        a = await gw.client.get("/a")
        b = await gw.client.get("/b")
    assert purged.json() == {"purged": 1, "route": "a"}
    assert (a.headers["x-gateway-cache"], b.headers["x-gateway-cache"]) == ("miss", "hit")
    assert (calls["a"].call_count, calls["b"].call_count) == (2, 1)


async def test_purge_by_route_works_for_nested_ids_and_counts_every_entry(env, upstream):
    env.admin_key()
    env.raw(
        "routes/github/repos.json",
        json.dumps(
            {
                "path": "/gh/{org}/repos",
                "upstream": "https://up.test/{org}",
                "cache_ttl": 60,
                "public": True,
            }
        ),
    )
    upstream.route(host="up.test").respond(json=[])
    async with running(env) as gw:
        for org in ("acme", "globex", "initech"):
            await gw.client.get(f"/gh/{org}/repos")
        purged = await gw.client.post("/_admin/cache/purge?route=github/repos", headers=as_admin())
    assert purged.json() == {"purged": 3, "route": "github/repos"}


@pytest.mark.parametrize(
    "route", ["unknown", "../a", "", "a b", "a%00", "a\n", "A", "*", "a/", "/a", "x" * 300, "a;b"]
)
async def test_purge_refuses_an_unknown_or_odd_route_and_purges_nothing(env, upstream, route):
    env.admin_key()
    calls = await cached(env, upstream, "a")
    async with running(env) as gw:
        await gw.client.get("/a")
        response = await gw.client.post(
            "/_admin/cache/purge", params={"route": route}, headers=as_admin()
        )
        still = await gw.client.get("/a")
    assert response.status_code == 404
    assert response.json()["error"] == "unknown_route"
    assert still.headers["x-gateway-cache"] == "hit" and calls["a"].call_count == 1


async def test_purge_needs_the_admin_key_and_the_post_method(env, upstream):
    env.admin_key()
    calls = await cached(env, upstream, "a")
    key = env.client("root", ["/*"])
    async with running(env) as gw:
        await gw.client.get("/a")
        for headers in ({}, {"X-API-Key": key}, as_admin("wrong-0123456789abcdefgh")):
            response = await gw.client.post("/_admin/cache/purge", headers=headers)
            assert response.status_code == 401, headers
        for method in ("get", "put", "delete", "patch"):
            response = await getattr(gw.client, method)("/_admin/cache/purge", headers=as_admin())
            assert response.status_code == 405, method
        assert (await gw.client.get("/a")).headers["x-gateway-cache"] == "hit"
    assert calls["a"].call_count == 1


async def test_purge_also_empties_the_transformed_answers_of_dropped_files(env):
    env.admin_key()
    env.file_route("export", "x.json", transform="[*].a", cache_ttl=300)
    env.drop("x.json", [{"a": 1}, {"a": 2}])
    async with running(env) as gw:
        first = await gw.client.get("/export")
        second = await gw.client.get("/export")
        purged = await gw.client.post("/_admin/cache/purge", headers=as_admin())
        third = await gw.client.get("/export")
    assert [r.headers["x-gateway-cache"] for r in (first, second, third)] == ["miss", "hit", "miss"]
    assert purged.json()["purged"] == 1


async def test_purge_with_nothing_cached_purges_nothing(env, upstream):
    env.admin_key()
    await cached(env, upstream, "a")
    async with running(env) as gw:
        everything = await gw.client.post("/_admin/cache/purge", headers=as_admin())
        one = await gw.client.post("/_admin/cache/purge?route=a", headers=as_admin())
    assert everything.json() == {"purged": 0, "route": None}
    assert one.json() == {"purged": 0, "route": "a"}


async def test_purge_is_logged_with_what_it_removed(env, upstream, caplog):
    env.admin_key()
    await cached(env, upstream, "a")
    caplog.set_level(logging.INFO)
    async with running(env) as gw:
        await gw.client.get("/a")
        await gw.client.post("/_admin/cache/purge?route=a", headers=as_admin())
        await gw.client.post("/_admin/cache/purge", headers=as_admin())
    logs = [r for r in caplog.records if r.getMessage() == "cache purgé"]
    assert [(r.purged, r.purged_route) for r in logs] == [(1, "a"), (0, "*")]


async def test_purge_works_when_the_disk_cache_is_unavailable(env, upstream):
    env.admin_key()
    env.cache.write_text("not a directory")  # CACHE_DIR est un fichier : le cache est désactivé
    env.file_route("export", "x.json", transform="[*].a", cache_ttl=300)
    env.drop("x.json", [{"a": 1}])
    async with running(env) as gw:
        await gw.client.get("/export")
        response = await gw.client.post("/_admin/cache/purge", headers=as_admin())
    assert response.status_code == 200
    assert response.json() == {"purged": 1, "route": None}
