"""Cache disque : ce qui est gardé, ce qui ne l'est jamais, et ce qu'il advient en cas de souci."""

import asyncio
import json
import logging
import os
import time

import httpx
import pytest
from helpers import logged, running

from apigw.cache import DiskCache, SingleFlight, make_key
from apigw.proxy import UpstreamResponse

pytestmark = pytest.mark.anyio

MB = 1024 * 1024
T0 = 1_800_000_000.0


class Clock:
    """Horloge du cache : on la fait avancer sans attendre."""

    def __init__(self, gateway=None, start=T0):
        self.now = start
        if gateway is not None:
            gateway.cache.clock = self

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def cache_files(env):
    return sorted(env.cache.glob("*/*.cache"))


def served_from(response):
    return response.headers.get("x-gateway-cache")


# ----------------------------------------------------------------------- hit, miss, expiration


async def test_the_second_request_comes_from_the_cache(env, upstream):
    env.route("repos", cache_ttl=60)
    call = upstream.get("https://up.test/repos").respond(
        json=[{"name": "a"}], headers={"X-Upstream-Secret": "no", "ETag": "x"}
    )
    async with running(env) as gw:
        first = await gw.client.get("/repos")
        second = await gw.client.get("/repos")
    assert (served_from(first), served_from(second)) == ("miss", "hit")
    assert second.status_code == 200
    assert second.json() == first.json() == [{"name": "a"}]
    assert second.headers["content-type"] == first.headers["content-type"]
    assert "x-upstream-secret" not in second.headers
    assert call.call_count == 1


async def test_a_route_without_cache_ttl_never_caches(env, upstream):
    env.route("repos")
    call = upstream.get("https://up.test/repos").respond(json=[])
    async with running(env) as gw:
        first = await gw.client.get("/repos")
        second = await gw.client.get("/repos")
    assert call.call_count == 2
    assert "x-gateway-cache" not in first.headers
    assert "x-gateway-cache" not in second.headers
    assert not cache_files(env)


async def test_an_entry_expires_after_its_ttl(env, upstream):
    env.route("repos", cache_ttl=60)
    call = upstream.get("https://up.test/repos").respond(json=[])
    async with running(env) as gw:
        clock = Clock(gw.gateway)
        await gw.client.get("/repos")
        clock.advance(59)
        still = await gw.client.get("/repos")
        clock.advance(1)  # 60 s exactement : une entrée vit strictement moins que son TTL
        expired = await gw.client.get("/repos")
        again = await gw.client.get("/repos")
    assert [served_from(r) for r in (still, expired, again)] == ["hit", "miss", "hit"]
    assert call.call_count == 2


async def test_the_log_tells_whether_the_cache_was_used_and_how_old_it_is(env, upstream, caplog):
    caplog.set_level(logging.INFO)
    env.route("repos", cache_ttl=60)
    upstream.get("https://up.test/repos").respond(json=[])
    async with running(env) as gw:
        clock = Clock(gw.gateway)
        await gw.client.get("/repos")
        clock.advance(25)
        await gw.client.get("/repos")
    first, second = [r for r in caplog.records if r.getMessage() == "request"]
    assert first.cache == "miss"
    assert not hasattr(first, "cache_age_s")
    assert (second.cache, second.cache_age_s) == ("hit", 25)


# ------------------------------------------------------------------------ ce qui fait la clé


async def test_the_key_separates_parameters_query_and_accept_header(env, upstream):
    env.route(
        "item",
        path="/item/{id}",
        upstream="https://up.test/item/{id}",
        forward_query=["page"],
        cache_ttl=60,
    )
    call = upstream.get(host="up.test").mock(
        side_effect=lambda request: httpx.Response(200, json={"url": str(request.url)})
    )
    async with running(env) as gw:
        await gw.client.get("/item/1")
        same = await gw.client.get("/item/1")
        other_id = await gw.client.get("/item/2")
        other_query = await gw.client.get("/item/1?page=2")
        other_accept = await gw.client.get("/item/1", headers={"Accept": "text/plain"})
    assert served_from(same) == "hit"
    assert [served_from(r) for r in (other_id, other_query, other_accept)] == ["miss"] * 3
    assert call.call_count == 4
    assert other_id.json()["url"].endswith("/item/2")
    assert other_query.json()["url"].endswith("/item/1?page=2")


async def test_the_key_separates_routes_that_share_an_upstream(env, upstream):
    env.route("a", cache_ttl=60, upstream="https://up.test/same")
    env.route("b", cache_ttl=60, upstream="https://up.test/same")
    call = upstream.get("https://up.test/same").respond(json={})
    async with running(env) as gw:
        a = await gw.client.get("/a")
        b = await gw.client.get("/b")
        a_again = await gw.client.get("/a")
    assert [served_from(r) for r in (a, b, a_again)] == ["miss", "miss", "hit"]
    assert call.call_count == 2


async def test_the_body_of_a_post_is_part_of_the_key(env, upstream):
    env.route("search", methods=["POST"], cache_ttl=60)
    call = upstream.post("https://up.test/search").mock(
        side_effect=lambda request: httpx.Response(200, content=request.content)
    )
    async with running(env) as gw:
        one = await gw.client.post("/search", content=b'{"q": 1}')
        one_again = await gw.client.post("/search", content=b'{"q": 1}')
        two = await gw.client.post("/search", content=b'{"q": 2}')
    assert [served_from(r) for r in (one, one_again, two)] == ["miss", "hit", "miss"]
    assert (one.content, two.content) == (b'{"q": 1}', b'{"q": 2}')
    assert call.call_count == 2


async def test_the_key_depends_on_the_headers_set_by_the_route(env, upstream):
    env.route("v", cache_ttl=60, headers={"X-Api-Version": "1"})
    seen = []

    def answer(request):
        seen.append(request.headers["x-api-version"])
        return httpx.Response(200, json={})

    upstream.get("https://up.test/v").mock(side_effect=answer)
    async with running(env) as gw:
        await gw.client.get("/v")
        env.route("v", cache_ttl=60, headers={"X-Api-Version": "2"})
        await gw.gateway.reload()
        after = await gw.client.get("/v")
    assert served_from(after) == "miss"
    assert seen == ["1", "2"]


# ------------------------------------------------------------- ce qui n'est jamais gardé


async def test_errors_are_not_cached_by_default(env, upstream):
    env.route("r", cache_ttl=60)
    call = upstream.get("https://up.test/r").respond(404, json={"message": "Not Found"})
    async with running(env) as gw:
        first = await gw.client.get("/r")
        second = await gw.client.get("/r")
    assert (first.status_code, second.status_code) == (404, 404)
    assert (served_from(first), served_from(second)) == ("miss", "miss")
    assert call.call_count == 2
    assert not cache_files(env)


async def test_errors_are_cached_when_the_route_asks_for_it(env, upstream):
    env.route("r", cache_ttl=60, cache_errors=True)
    call = upstream.get("https://up.test/r").respond(404, json={"message": "Not Found"})
    async with running(env) as gw:
        first = await gw.client.get("/r")
        second = await gw.client.get("/r")
    assert (second.status_code, second.json()) == (404, {"message": "Not Found"})
    assert (served_from(first), served_from(second)) == ("miss", "hit")
    assert call.call_count == 1


async def test_a_401_from_upstream_is_never_cached_even_with_cache_errors(env, upstream):
    env.route("r", cache_ttl=60, cache_errors=True)
    call = upstream.get("https://up.test/r").respond(401, json={})
    async with running(env) as gw:
        first = await gw.client.get("/r")
        second = await gw.client.get("/r")
    assert (first.status_code, second.status_code) == (502, 502)
    assert call.call_count == 2
    assert not cache_files(env)


async def test_redirects_are_never_cached(env, upstream):
    env.route("r", cache_ttl=60, cache_errors=True)
    call = upstream.get("https://up.test/r").respond(302, headers={"Location": "https://x.test/"})
    async with running(env) as gw:
        await gw.client.get("/r")
        await gw.client.get("/r")
    assert call.call_count == 2
    assert not cache_files(env)


async def test_a_response_too_big_for_the_cache_is_served_but_not_kept(env, upstream):
    env.route("big", cache_ttl=60)
    big = {"blob": "x" * (MB // 3)}  # plus du quart du budget minimal (1 Mo)
    call = upstream.get("https://up.test/big").respond(json=big)
    async with running(env, cache_max_mb=1) as gw:
        first = await gw.client.get("/big")
        second = await gw.client.get("/big")
    assert first.json() == big
    assert (served_from(first), served_from(second)) == ("miss", "miss")
    assert call.call_count == 2
    assert not cache_files(env)


# --------------------------------------------------------------------------------- anti-ruée


async def test_simultaneous_identical_requests_make_a_single_upstream_call(env, upstream):
    env.route("slow", cache_ttl=60)

    async def slow(request):
        await asyncio.sleep(0.05)
        return httpx.Response(200, json={"n": 1})

    call = upstream.get("https://up.test/slow").mock(side_effect=slow)
    async with running(env) as gw:
        responses = await asyncio.gather(*(gw.client.get("/slow") for _ in range(20)))
    assert call.call_count == 1
    assert {r.status_code for r in responses} == {200}
    assert sorted(served_from(r) for r in responses) == ["miss"] + ["shared"] * 19


async def test_simultaneous_requests_share_an_error_too_and_it_is_not_kept(env, upstream):
    env.route("down", cache_ttl=60, retries=0)

    async def failing(request):
        await asyncio.sleep(0.05)
        return httpx.Response(500, json={"message": "boom"})

    call = upstream.get("https://up.test/down").mock(side_effect=failing)
    async with running(env) as gw:
        together = await asyncio.gather(*(gw.client.get("/down") for _ in range(10)))
        later = await gw.client.get("/down")
    assert {r.status_code for r in together} == {500}
    assert call.call_count == 2  # une fois pour le groupe, une fois pour la requête suivante
    assert later.status_code == 500
    assert not cache_files(env)


async def test_different_requests_are_not_serialised_behind_each_other(env, upstream):
    env.route("item", path="/item/{id}", upstream="https://up.test/item/{id}", cache_ttl=60)
    call = upstream.get(host="up.test").respond(json={})
    async with running(env) as gw:
        responses = await asyncio.gather(*(gw.client.get(f"/item/{i}") for i in range(5)))
    assert {served_from(r) for r in responses} == {"miss"}
    assert call.call_count == 5


async def test_the_flight_survives_the_departure_of_the_client_that_started_it():
    flights = SingleFlight()
    release = asyncio.Event()
    calls = []

    async def work():
        calls.append(1)
        await release.wait()
        return "result"

    first = asyncio.ensure_future(flights.run("k", work))
    await asyncio.sleep(0)
    second = asyncio.ensure_future(flights.run("k", work))
    await asyncio.sleep(0)
    first.cancel()  # le client qui a lancé l'appel s'en va
    await asyncio.sleep(0)
    release.set()
    assert await second == ("result", False)
    assert len(calls) == 1


# -------------------------------------------------------------- jeton d'authentification amont


def aria_setup(env, upstream):
    """Fournisseur à jeton : un faux IdP (tok-1, tok-2…) et une API qui compte ses appels."""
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
    env.route("x", auth="idp", cache_ttl=60)
    logins = []

    def login(request):
        logins.append(request)
        return httpx.Response(200, json={"access_token": f"tok-{len(logins)}", "expires_in": 3600})

    upstream.post("https://idp.test/login").mock(side_effect=login)
    api = upstream.get("https://up.test/x").respond(json={"ok": True})
    return logins, api


async def test_a_cache_hit_needs_neither_the_identity_provider_nor_the_api(env, upstream):
    logins, api = aria_setup(env, upstream)
    async with running(env) as gw:
        first = await gw.client.get("/x")
        second = await gw.client.get("/x")
    assert (served_from(first), served_from(second)) == ("miss", "hit")
    assert (len(logins), api.call_count) == (1, 1)


async def test_renewing_the_token_does_not_empty_the_cache(env, upstream):
    logins, api = aria_setup(env, upstream)
    async with running(env) as gw:
        await gw.client.get("/x")
        gw.gateway.auth.clock.mono = lambda: 10_000.0  # le jeton a expiré
        gw.gateway.auth.clock.wall = lambda: T0 + 10_000.0
        again = await gw.client.get("/x")
    assert served_from(again) == "hit"  # le jeton n'entre pas dans la clé
    assert (len(logins), api.call_count) == (1, 1)


async def test_changing_the_provider_configuration_changes_the_key(env, upstream):
    logins, api = aria_setup(env, upstream)
    async with running(env) as gw:
        await gw.client.get("/x")
        env.auth(
            "idp",
            type="token_exchange",
            token_request={
                "method": "POST",
                "url": "https://idp.test/login",
                "body": {"password": "${secret:IDP_PASS}", "scope": "other"},
            },
            token_path="access_token",
            expires_in_path="expires_in",
        )
        await gw.gateway.reload()
        after = await gw.client.get("/x")
    assert served_from(after) == "miss"
    assert api.call_count == 2


async def test_the_cache_files_hold_no_token_and_no_secret(env, upstream):
    env.secret("API_KEY", "key-s3cr3t-value")
    logins, api = aria_setup(env, upstream)
    env.route("x", auth="idp", cache_ttl=60, headers={"X-Key": "${secret:API_KEY}"})
    async with running(env) as gw:
        await gw.client.get("/x")
        await gw.client.get("/x")
    stored = b"".join(path.read_bytes() for path in env.cache.rglob("*") if path.is_file())
    assert stored, "le cache devrait contenir au moins une entrée"
    for forbidden in (b"tok-1", b"key-s3cr3t-value", b"idp-pass-9z", b"Bearer"):
        assert forbidden not in stored


# ------------------------------------------------------------------------------- vidage


async def test_purging_empties_everything_or_one_route(env, upstream):
    for name in ("a", "b"):
        env.route(name, cache_ttl=60)
        upstream.get(f"https://up.test/{name}").respond(json={})
    async with running(env) as gw:
        for name in ("a", "b", "b"):
            await gw.client.get(f"/{name}")
        removed_a = await gw.gateway.purge_cache("a")
        a_after, b_after = await gw.client.get("/a"), await gw.client.get("/b")
        removed_all = await gw.gateway.purge_cache()
        nothing = await gw.gateway.purge_cache()
    assert (served_from(a_after), served_from(b_after)) == ("miss", "hit")
    assert (removed_a, removed_all, nothing) == (1, 2, 0)
    assert not cache_files(env)


async def test_a_modified_route_loses_its_cache_and_the_others_keep_theirs(env, upstream):
    for name in ("a", "b"):
        env.route(name, cache_ttl=60)
        upstream.get(f"https://up.test/{name}").respond(json={})
    async with running(env) as gw:
        await gw.client.get("/a")
        await gw.client.get("/b")
        env.route("a", cache_ttl=60, timeout=10)
        env.route("b", cache_ttl=60)  # réécrite à l'identique : rien ne change
        await gw.gateway.reload()
        assert [p.parent.name.split("-")[0] for p in cache_files(env)] == ["b"]
        a, b = await gw.client.get("/a"), await gw.client.get("/b")
    assert (served_from(a), served_from(b)) == ("miss", "hit")


async def test_a_deleted_route_loses_its_cache(env, upstream):
    env.route("a", cache_ttl=60)
    upstream.get("https://up.test/a").respond(json={})
    async with running(env) as gw:
        await gw.client.get("/a")
        assert cache_files(env)
        (env.config / "routes" / "a.json").unlink()
        await gw.gateway.reload()
    assert not cache_files(env)


# --------------------------------------------------------------------- entretien du cache


def stored(body: bytes, status: int = 200) -> UpstreamResponse:
    return UpstreamResponse(status, httpx.Headers({"content-type": "application/json"}), body)


def test_the_sweeper_removes_expired_entries_and_empty_directories(tmp_path):
    clock = Clock()
    cache = DiskCache(tmp_path / "c", 10 * MB, clock)
    assert cache.prepare()
    cache.put("r1", "k1", stored(b"[1]"), ttl=10)
    cache.put("r1", "k2", stored(b"[2]"), ttl=100)
    cache.put("r2", "k3", stored(b"[3]"), ttl=10)
    clock.advance(50)
    result = cache.sweep()
    assert (result.expired, result.evicted, result.kept) == (2, 0, 1)
    assert [p.name for p in (tmp_path / "c").rglob("*.cache")] == ["k2.cache"]
    assert len(list((tmp_path / "c").iterdir())) == 1  # le dossier de r2 a disparu
    clock.advance(100)
    assert cache.sweep().expired == 1
    assert not list((tmp_path / "c").iterdir())


def test_when_the_budget_is_exceeded_the_entries_closest_to_expiry_go_first(tmp_path):
    clock = Clock()
    cache = DiskCache(tmp_path / "c", 10 * MB, clock)
    cache.prepare()
    ttls = (50, 400, 200, 300, 100, 500, 600, 700, 800, 900)
    for ttl in ttls:  # dix entrées de même taille
        cache.put("r", f"ttl{ttl}", stored(b"x" * 200), ttl=ttl)
    total = sum(p.stat().st_size for p in (tmp_path / "c").rglob("*.cache"))
    cache.max_bytes = int(total * 0.95)  # 5 % de trop
    assert cache.over_budget
    result = cache.sweep()
    survivors = {p.stem for p in (tmp_path / "c").rglob("*.cache")}
    # On libère jusqu'à 90 % du budget, pas seulement jusqu'au budget : sinon l'écriture suivante
    # relancerait aussitôt un nettoyage.
    assert (result.expired, result.evicted, result.kept) == (0, 2, 8)
    assert survivors == {f"ttl{ttl}" for ttl in ttls} - {"ttl50", "ttl100"}
    assert result.size <= cache.max_bytes * 0.9
    assert not cache.over_budget


def test_the_sweeper_removes_abandoned_temporary_files_only(tmp_path):
    clock = Clock(start=time.time())  # les fichiers portent la vraie date : même horloge
    cache = DiskCache(tmp_path / "c", 10 * MB, clock)
    cache.prepare()
    cache.put("r", "k", stored(b"[]"), ttl=10**6)
    directory = next((tmp_path / "c").iterdir())
    leftover = directory / ".k.aaaa0000.tmp"
    leftover.write_bytes(b"x")
    cache.sweep()
    assert leftover.exists()  # écrit à l'instant : peut-être en cours d'écriture
    clock.advance(601)
    cache.sweep()
    assert not leftover.exists()
    assert (directory / "k.cache").exists()


def test_the_sweeper_never_touches_what_is_not_a_cache_directory(tmp_path):
    root = tmp_path / "shared"
    root.mkdir()
    (root / "precious.txt").write_text("data")
    (root / "docs").mkdir()
    (root / "docs" / "old.cache").write_text("not ours")
    cache = DiskCache(root, 1, Clock())  # budget ridicule : tout serait évincé
    cache.prepare()
    cache.sweep()
    cache.purge()
    assert (root / "precious.txt").read_text() == "data"
    assert (root / "docs" / "old.cache").read_text() == "not ours"


async def test_the_gateway_sweeps_at_startup_and_logs_what_it_removed(env, upstream, caplog):
    caplog.set_level(logging.INFO)
    prior = DiskCache(env.cache, 10 * MB, Clock(start=time.time() - 1000))
    prior.prepare()
    prior.put("old", "k", stored(b"[]"), ttl=10)  # expirée depuis longtemps
    async with running(env) as gw:
        assert gw.gateway.cache.ready
        for _ in range(
            200
        ):  # le nettoyage tourne dans sa propre tâche : on attend son compte rendu
            if any(r.getMessage() == "cache nettoyé" for r in caplog.records):
                break
            await asyncio.sleep(0.01)
    assert not cache_files(env)
    (swept,) = [r for r in caplog.records if r.getMessage() == "cache nettoyé"]
    assert swept.expired == 1


# ----------------------------------------------------------------------- entrées abîmées


def rewrite_keeping_expiry(path, data: bytes) -> None:
    """Réécrit une entrée sans toucher à sa date d'expiration (qui est sa date de modification)."""
    before = path.stat()
    path.write_bytes(data)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))


async def test_a_corrupted_entry_is_a_miss_and_is_replaced(env, upstream):
    env.route("r", cache_ttl=60)
    call = upstream.get("https://up.test/r").respond(json={"fresh": True})
    async with running(env) as gw:
        await gw.client.get("/r")
        (entry,) = cache_files(env)
        intact = entry.read_bytes()
        rewrite_keeping_expiry(
            entry, intact[:-3]
        )  # tronquée : la taille annoncée ne correspond plus
        after_truncation = await gw.client.get("/r")
        rewrite_keeping_expiry(entry, b"\x00garbage")
        after_garbage = await gw.client.get("/r")
        rewrite_keeping_expiry(entry, intact.replace(b'"v": 1', b'"v": 99'))  # format inconnu
        after_other_format = await gw.client.get("/r")
        final = await gw.client.get("/r")
    assert [served_from(r) for r in (after_truncation, after_garbage, after_other_format)] == [
        "miss"
    ] * 3
    assert served_from(final) == "hit"
    assert final.json() == {"fresh": True}
    assert call.call_count == 4


async def test_an_intact_entry_with_a_future_expiry_is_served_as_is(env, upstream):
    """Garde-fou du test précédent : sans corruption, la même réécriture reste un « hit »."""
    env.route("r", cache_ttl=60)
    upstream.get("https://up.test/r").respond(json={"fresh": True})
    async with running(env) as gw:
        await gw.client.get("/r")
        (entry,) = cache_files(env)
        rewrite_keeping_expiry(entry, entry.read_bytes())
        again = await gw.client.get("/r")
    assert served_from(again) == "hit"


async def test_no_temporary_file_is_left_behind(env, upstream):
    env.route("item", path="/item/{id}", upstream="https://up.test/item/{id}", cache_ttl=60)
    upstream.get(host="up.test").respond(json={})
    async with running(env) as gw:
        await asyncio.gather(*(gw.client.get(f"/item/{i % 7}") for i in range(40)))
    assert len(cache_files(env)) == 7
    assert not list(env.cache.rglob("*.tmp"))


# ------------------------------------------------------------------- dossier inutilisable


async def test_an_unusable_cache_directory_disables_the_cache_but_not_the_gateway(
    env, upstream, caplog
):
    blocker = env.root / "blocker"
    blocker.write_text("un fichier, pas un dossier")
    env.route("r", cache_ttl=60)
    call = upstream.get("https://up.test/r").respond(json={"ok": True})
    async with running(env, cache_dir=blocker / "cache") as gw:
        first = await gw.client.get("/r")
        second = await gw.client.get("/r")
        health = await gw.client.get("/health")
    assert (first.status_code, second.status_code) == (200, 200)
    assert "x-gateway-cache" not in second.headers
    assert call.call_count == 2
    assert health.status_code == 200
    assert health.json()["status"] == "degraded"
    assert health.json()["cache"] == {"routes": 1, "ready": False}
    assert "cache désactivé" in logged(caplog)


async def test_the_health_check_reports_the_cache(env, upstream):
    env.route("a", cache_ttl=60)
    env.route("b")
    async with running(env) as gw:
        health = await gw.client.get("/health")
    assert health.json()["status"] == "ok"
    assert health.json()["cache"] == {"routes": 1, "ready": True}


async def test_a_route_directory_that_cannot_be_used_does_not_break_the_request(env, upstream):
    env.route("r", cache_ttl=60)
    call = upstream.get("https://up.test/r").respond(json={"ok": True})
    async with running(env) as gw:
        # Un fichier à la place du dossier de la route : lecture comme écriture échouent.
        gw.gateway.cache._route_dir("r").write_text("en travers du chemin")
        first = await gw.client.get("/r")
        second = await gw.client.get("/r")
        await gw.gateway.purge_cache("r")
        await gw.gateway.purge_cache()
        await asyncio.to_thread(gw.gateway.cache.sweep)
    assert [r.status_code for r in (first, second)] == [200, 200]
    assert first.json() == {"ok": True}
    assert call.call_count == 2
    assert not list(env.cache.rglob("*.tmp"))


def test_the_key_is_unambiguous():
    assert make_key("ab", "c") != make_key("a", "bc")
    assert make_key("a", b"b") == make_key("a", "b")
    assert json.loads(json.dumps(make_key("x"))) == make_key("x")
