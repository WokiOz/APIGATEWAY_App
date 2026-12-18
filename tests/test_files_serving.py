"""Routes `local_file` de bout en bout : ce que le client reçoit d'un fichier déposé."""

import asyncio
import email.utils
import hashlib
import logging
import os
import re
import sys
import time

import pytest
from helpers import logged, running
from starlette.requests import Request

from apigw.errors import GatewayError

pytestmark = pytest.mark.anyio

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="limites système et processus : Linux"
)

SENTINEL = "DONNEE-SENSIBLE-4242"
TEAMS = [
    {"name": "T_Plateforme", "id": 1},
    {"name": "T_Infra", "id": 2},
    {"name": "Autre", "id": 3},
]
NAMES = "sort_by([?starts_with(name, 'T_')], &name)[].{name: name, value: lower(name)}"
SORTED = [
    {"name": "T_Infra", "value": "t_infra"},
    {"name": "T_Plateforme", "value": "t_plateforme"},
]
TOUS = {"name": "Tous", "value": ""}


class Clock:
    def __init__(self):
        self.now = time.time()

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def tokyo(monkeypatch):
    """Un fuseau décalé de 9 h : une date lue « locale » au lieu de GMT serait fausse."""
    monkeypatch.setenv("TZ", "JST-9")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def access_logs(caplog):
    return [r for r in caplog.records if r.getMessage() == "request"]


def when(response) -> float:
    return email.utils.parsedate_to_datetime(response.headers["last-modified"]).timestamp()


def spy_on_reshape(gateway) -> list[int]:
    """Compte les transformations réellement faites (le cache ne doit pas les refaire)."""
    calls: list[int] = []
    original = gateway._reshape

    async def spy(*args, **kwargs):
        calls.append(1)
        return await original(*args, **kwargs)

    gateway._reshape = spy
    return calls


# --------------------------------------------------------------------------------- servir


async def test_a_dropped_file_is_served_exactly_as_the_producer_wrote_it(env):
    raw = '{\n  "z": 1,\n  "a": [1,  2],\n  "é": "ü"\n}\n'.encode()
    path = env.drop("export.json", raw)
    env.file_route("export", "export.json")
    async with running(env) as gw:
        response = await gw.client.get("/export")
    assert response.status_code == 200
    assert response.content == raw
    assert response.headers["content-type"] == "application/json"
    assert re.fullmatch(r'"[0-9a-f]{32}"', response.headers["etag"])
    assert response.headers["cache-control"] == "no-cache"
    assert when(response) == int(path.stat().st_mtime)
    assert response.headers["x-request-id"]
    assert "x-gateway-cache" not in response.headers


async def test_head_is_served_like_get(env):
    env.drop("export.json", b'{"a": 1}')
    env.file_route("export", "export.json")
    async with running(env) as gw:
        got = await gw.client.get("/export")
        head = await gw.client.head("/export")
    assert head.status_code == 200
    assert head.headers["etag"] == got.headers["etag"]
    assert head.content == b""


async def test_path_parameters_choose_the_file(env):
    env.drop("rundeck/alpha/export.json", [{"job": "a"}])
    env.drop("rundeck/beta/export.json", [{"job": "b"}])
    env.file_route("export", "rundeck/{project}/export.json", path="/rundeck/{project}/export")
    async with running(env) as gw:
        alpha = await gw.client.get("/rundeck/alpha/export")
        beta = await gw.client.get("/rundeck/beta/export")
        other = await gw.client.get("/rundeck/gamma/export")
    assert alpha.json() == [{"job": "a"}] and beta.json() == [{"job": "b"}]
    assert alpha.headers["etag"] != beta.headers["etag"]
    assert other.status_code == 404
    assert other.json()["error"] == "file_not_found"
    assert other.json()["request_id"] == other.headers["x-request-id"]


async def test_a_parameter_can_be_part_of_a_file_name(env):
    env.drop("exports/prod-latest.json", [1])
    env.file_route("latest", "exports/{env}-latest.json", path="/latest/{env}")
    async with running(env) as gw:
        assert (await gw.client.get("/latest/prod")).json() == [1]
        assert (await gw.client.get("/latest/dev")).status_code == 404


async def test_a_404_does_not_tell_where_the_files_are(env):
    env.file_route("export", "rundeck/export.json")
    async with running(env) as gw:
        response = await gw.client.get("/export")
    assert response.status_code == 404
    assert response.json()["message"] == "Fichier introuvable."
    assert str(env.root) not in response.text and "rundeck" not in response.text


async def test_the_same_file_can_be_exposed_raw_and_reshaped(env):
    env.drop("teams.json", TEAMS)
    env.file_route("raw", "teams.json")
    env.file_route("clean", "teams.json", transform=NAMES)
    async with running(env) as gw:
        raw = await gw.client.get("/raw")
        clean = await gw.client.get("/clean")
    assert raw.json() == TEAMS and clean.json() == SORTED
    assert raw.headers["etag"] != clean.headers["etag"]


async def test_every_atomic_drop_is_visible_to_the_very_next_request(env):
    env.file_route("export", "export.json")
    env.drop("export.json", {"version": 0})
    async with running(env) as gw:
        for version in range(1, 25):
            env.drop("export.json", {"version": version})
            response = await gw.client.get("/export")
            assert response.json() == {"version": version}


async def test_a_route_and_its_file_can_be_added_while_the_gateway_runs(env):
    async with running(env) as gw:
        assert (await gw.client.get("/later")).status_code == 401  # inconnue : fermée
        env.drop("later.json", {"ok": True})
        env.file_route("later", "later.json")
        await gw.gateway.reload()
        response = await gw.client.get("/later")
    assert response.status_code == 200 and response.json() == {"ok": True}


# ------------------------------------------------------------- ce qui n'est jamais exposé


async def test_files_without_a_route_are_never_served(env):
    env.drop("secret.json", {"secret": SENTINEL})
    env.drop("exports/a.json", {"a": 1})
    env.file_route("export", "exports/{name}.json", path="/exports/{name}")
    async with running(env) as gw:
        responses = [
            await gw.client.get(url) for url in ("/secret", "/secret.json", "/files/secret.json")
        ]
        declared = await gw.client.get("/exports/a")
    # Aucune route ne les déclare : pour un client sans clé, c'est comme si rien n'existait.
    assert [r.status_code for r in responses] == [401, 401, 401]
    assert all(SENTINEL not in r.text for r in responses)
    assert declared.json() == {"a": 1}


@pytest.mark.parametrize(
    ("url", "status", "error"),
    [
        ("/rundeck/%2e%2e/export", 400, "bad_parameter"),
        ("/rundeck/%2E%2E/export", 400, "bad_parameter"),
        ("/rundeck/./export", 401, "unauthorized"),  # plus aucune route (et fermée)
        ("/rundeck/a%00b/export", 400, "bad_parameter"),
        ("/rundeck/a%5Cb/export", 400, "bad_parameter"),
        ("/rundeck/a%2Fb/export", 401, "unauthorized"),  # un / de plus : plus aucune route
        ("/rundeck/.git/export", 404, "file_not_found"),
        ("/rundeck/.../export", 404, "file_not_found"),
        ("/rundeck/x.tmp/export", 404, "file_not_found"),  # même si le fichier existe
        ("/rundeck/%20/export", 400, "bad_parameter"),
    ],
)
async def test_path_tricks_never_reach_the_disk_outside_the_declared_files(env, url, status, error):
    env.drop("secret.json", {"secret": SENTINEL})
    env.drop("rundeck/.git/export.json", {"secret": SENTINEL})
    env.drop("rundeck/x.tmp/export.json", {"secret": SENTINEL})
    env.file_route("export", "rundeck/{project}/export.json", path="/rundeck/{project}/export")
    async with running(env) as gw:
        response = await gw.client.get(url)
    assert (response.status_code, response.json()["error"]) == (status, error)
    assert SENTINEL not in response.text


async def test_a_whole_segment_parameter_cannot_name_a_temporary_file(env):
    env.drop("exports/a.tmp", {"secret": SENTINEL})
    env.file_route("export", "exports/{name}", path="/exports/{name}")
    async with running(env) as gw:
        response = await gw.client.get("/exports/a.tmp")
    assert response.status_code == 404 and SENTINEL not in response.text


async def test_a_symlink_leaving_the_folder_is_not_followed(env, tmp_path):
    outside = tmp_path / "outside.json"
    outside.write_text('{"secret": "' + SENTINEL + '"}')
    (env.files / "link.json").symlink_to(outside)
    env.file_route("link", "link.json")
    async with running(env) as gw:
        response = await gw.client.get("/link")
    assert response.status_code == 404 and SENTINEL not in response.text


async def test_a_closed_route_answers_401_before_the_file_is_looked_at(env):
    env.drop("export.json", {"secret": SENTINEL})
    env.file_route("export", "export.json", public=False)
    async with running(env) as gw:

        async def forbidden(*_args, **_kwargs):
            raise AssertionError("le fichier ne devait pas être consulté")

        gw.gateway.files.get = forbidden
        response = await gw.client.get("/export")
    assert response.status_code == 401 and SENTINEL not in response.text


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_only_get_is_allowed_on_a_dropped_file(env, method):
    env.drop("export.json", [1])
    env.file_route("export", "export.json")
    async with running(env) as gw:
        response = await gw.client.request(method, "/export", content=b"{}")
    assert response.status_code == 405
    assert response.headers["allow"] == "GET"
    assert response.json()["error"] == "method_not_allowed"


# ------------------------------------------------------------------- ne pas retélécharger


async def test_a_client_that_has_the_current_version_gets_a_304(env, caplog):
    env.drop("export.json", {"a": 1})
    env.file_route("export", "export.json")
    async with running(env) as gw:
        first = await gw.client.get("/export")
        with caplog.at_level(logging.INFO):
            second = await gw.client.get(
                "/export", headers={"If-None-Match": first.headers["etag"]}
            )
    assert second.status_code == 304 and second.content == b""
    for name in ("etag", "last-modified", "cache-control", "x-request-id"):
        assert name in second.headers
    assert second.headers["etag"] == first.headers["etag"]
    (line,) = access_logs(caplog)
    assert (line.status, line.not_modified, line.file) == (304, True, "export.json")


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("{etag}", 304),
        ("W/{etag}", 304),
        ('"autre", {etag}', 304),
        ('"autre" , W/{etag}', 304),
        ("*", 304),
        ('"autre"', 200),
        ('"autre", "encore"', 200),
        ("", 200),
        ("garbage", 200),
        ("{etag}x", 200),
    ],
)
async def test_if_none_match(env, header, expected):
    env.drop("export.json", {"a": 1})
    env.file_route("export", "export.json")
    async with running(env) as gw:
        etag = (await gw.client.get("/export")).headers["etag"]
        response = await gw.client.get(
            "/export", headers={"If-None-Match": header.replace("{etag}", etag)}
        )
    assert response.status_code == expected


async def test_if_modified_since(env):
    env.drop("export.json", {"a": 1})
    env.file_route("export", "export.json")
    async with running(env) as gw:
        first = await gw.client.get("/export")
        stamp = when(first)

        async def ask(value):
            return (
                await gw.client.get("/export", headers={"If-Modified-Since": value})
            ).status_code

        assert await ask(email.utils.formatdate(stamp, usegmt=True)) == 304
        assert await ask(email.utils.formatdate(stamp + 3600, usegmt=True)) == 304
        assert await ask(email.utils.formatdate(stamp - 3600, usegmt=True)) == 200
        assert await ask("pas une date") == 200
        assert await ask("") == 200


async def test_if_modified_since_in_the_old_asctime_form_means_gmt(env, tokyo):
    env.drop("export.json", {"a": 1})
    env.file_route("export", "export.json")
    async with running(env) as gw:
        first = await gw.client.get("/export")
        stamp = when(first)

        async def ask(moment):
            value = time.asctime(time.gmtime(moment))  # « Sun Nov  6 08:49:37 1994 »
            return (
                await gw.client.get("/export", headers={"If-Modified-Since": value})
            ).status_code

        same, older = await ask(stamp), await ask(stamp - 3600)
    assert (same, older) == (304, 200)


async def test_if_none_match_wins_over_if_modified_since(env):
    env.drop("export.json", {"a": 1})
    env.file_route("export", "export.json")
    async with running(env) as gw:
        first = await gw.client.get("/export")
        recent = email.utils.formatdate(when(first) + 3600, usegmt=True)
        old = email.utils.formatdate(when(first) - 3600, usegmt=True)
        stale_tag = await gw.client.get(
            "/export", headers={"If-None-Match": '"autre"', "If-Modified-Since": recent}
        )
        fresh_tag = await gw.client.get(
            "/export", headers={"If-None-Match": first.headers["etag"], "If-Modified-Since": old}
        )
    assert stale_tag.status_code == 200
    assert fresh_tag.status_code == 304


async def test_a_changed_file_is_sent_again_with_a_new_etag(env):
    env.drop("export.json", {"a": 1})
    env.file_route("export", "export.json")
    async with running(env) as gw:
        first = await gw.client.get("/export")
        env.drop("export.json", {"a": 2})
        second = await gw.client.get("/export", headers={"If-None-Match": first.headers["etag"]})
        third = await gw.client.get("/export", headers={"If-None-Match": second.headers["etag"]})
    assert second.status_code == 200 and second.json() == {"a": 2}
    assert second.headers["etag"] != first.headers["etag"]
    assert third.status_code == 304


async def test_touching_a_file_does_not_make_clients_download_it_again(env):
    path = env.drop("export.json", {"a": 1})
    env.file_route("export", "export.json")
    async with running(env) as gw:
        first = await gw.client.get("/export")
        os.utime(path, (1_600_000_000, 1_600_000_000))
        again = await gw.client.get("/export", headers={"If-None-Match": first.headers["etag"]})
    assert again.status_code == 304


async def test_the_etag_follows_the_transformation_but_not_the_description(env):
    env.drop("teams.json", TEAMS)
    env.file_route("teams", "teams.json", transform=NAMES)
    async with running(env) as gw:
        before = (await gw.client.get("/teams")).headers["etag"]
        env.file_route("teams", "teams.json", transform=NAMES, description="la liste des équipes")
        await gw.gateway.reload()
        described = (await gw.client.get("/teams")).headers["etag"]
        env.file_route("teams", "teams.json", transform="[].name")
        await gw.gateway.reload()
        changed = await gw.client.get("/teams", headers={"If-None-Match": before})
    assert described == before
    assert changed.status_code == 200 and changed.headers["etag"] != before
    assert changed.json() == ["T_Plateforme", "T_Infra", "Autre"]


SHAPES = [
    ({"transform": NAMES}, {"transform": "[].name"}),
    (
        {"transform": NAMES, "inject_data": {"prepend": [TOUS]}},
        {"transform": NAMES, "inject_data": {"prepend": [{"name": "Autre", "value": "x"}]}},
    ),
    ({"inject_data": {"append": [TOUS]}}, {"inject_data": {"prepend": [TOUS]}}),
]


@pytest.mark.parametrize(("before", "after"), SHAPES)
async def test_every_part_of_the_transformation_renews_the_etag_and_the_kept_output(
    env, before, after
):
    env.drop("teams.json", TEAMS)
    env.file_route("t", "teams.json", cache_ttl=3600, **before)
    async with running(env) as gw:
        old = await gw.client.get("/t")
        env.file_route("t", "teams.json", cache_ttl=3600, **after)
        await gw.gateway.reload()
        new = await gw.client.get("/t")
    assert new.headers["etag"] != old.headers["etag"]
    assert new.content != old.content and new.headers["x-gateway-cache"] == "miss"


@linux_only
async def test_a_python_transformation_edit_renews_the_etag_and_the_kept_output(env):
    env.drop("teams.json", TEAMS)
    env.file_route("t", "teams.json", cache_ttl=3600, transform_python="result = len(data)")
    async with running(env, allow_python_transform=True) as gw:
        old = await gw.client.get("/t")
        env.file_route("t", "teams.json", cache_ttl=3600, transform_python="result = 2 * len(data)")
        await gw.gateway.reload()
        new = await gw.client.get("/t")
    assert (old.json(), new.json()) == (3, 6)
    assert new.headers["etag"] != old.headers["etag"]
    assert new.headers["x-gateway-cache"] == "miss"


async def test_what_does_not_shape_the_answer_leaves_the_etag_alone(env):
    env.drop("teams.json", TEAMS)
    env.file_route("teams", "teams.json", transform=NAMES)
    async with running(env) as gw:
        before = (await gw.client.get("/teams")).headers["etag"]
        env.file_route("teams", "teams.json", transform=NAMES, cache_ttl=60, description="autre")
        await gw.gateway.reload()
        after = (await gw.client.get("/teams")).headers["etag"]
    assert after == before


async def test_the_date_never_says_the_future(env):
    path = env.drop("export.json", {"a": 1})
    future = time.time() + 365 * 86400
    os.utime(path, (future, future))
    env.file_route("export", "export.json")
    async with running(env) as gw:
        response = await gw.client.get("/export")
    assert when(response) <= time.time()


async def test_the_date_is_ignored_for_a_reshaped_file_but_the_etag_is_not(env):
    env.drop("teams.json", TEAMS)
    env.file_route("clean", "teams.json", transform=NAMES)
    async with running(env) as gw:
        first = await gw.client.get("/clean")
        by_date = await gw.client.get(
            "/clean", headers={"If-Modified-Since": first.headers["last-modified"]}
        )
        by_tag = await gw.client.get("/clean", headers={"If-None-Match": first.headers["etag"]})
    assert by_date.status_code == 200 and by_date.json() == SORTED
    assert by_tag.status_code == 304


# ------------------------------------------------------------------------ transformation


async def test_a_file_is_reshaped_like_an_upstream_response(env, upstream):
    env.drop("teams.json", TEAMS)
    env.file_route("from-file", "teams.json", transform=NAMES, inject_data={"prepend": [TOUS]})
    env.route(
        "from-api", transform=NAMES, inject_data={"prepend": [TOUS]}, upstream="https://up.test/t"
    )
    upstream.get("https://up.test/t").respond(json=TEAMS)
    async with running(env) as gw:
        calls = spy_on_reshape(gw.gateway)
        file = await gw.client.get("/from-file")
        api = await gw.client.get("/from-api")
    assert file.json() == [TOUS, *SORTED]
    assert file.content == api.content
    assert len(calls) == 2  # le même code fait les deux


async def test_inject_data_alone_works_on_a_file(env):
    env.drop("teams.json", [{"name": "a", "value": "1"}])
    env.file_route("plain", "teams.json", inject_data={"prepend": [TOUS]})
    async with running(env) as gw:
        response = await gw.client.get("/plain")
    assert response.json() == [TOUS, {"name": "a", "value": "1"}]


async def test_a_failing_transformation_is_a_502_and_never_the_raw_file(env, caplog):
    env.drop("secret.json", {"secret": SENTINEL})
    env.file_route("bad", "secret.json", transform="sort_by(@, &name)")
    with caplog.at_level(logging.INFO):
        async with running(env) as gw:
            response = await gw.client.get("/bad")
    assert response.status_code == 502
    assert response.json()["error"] == "transform_failed"
    assert SENTINEL not in response.text and SENTINEL not in logged(caplog)
    (line,) = access_logs(caplog)
    assert line.transform == "failed" and line.file == "secret.json"


@linux_only
async def test_a_python_transformation_applies_to_a_dropped_file(env):
    env.drop("teams.json", TEAMS)
    env.file_route(
        "py",
        "teams.json",
        transform_python="result = sorted(t['name'] for t in data if t['name'].startswith('T_'))",
    )
    async with running(env, allow_python_transform=True) as gw:
        response = await gw.client.get("/py")
    assert response.json() == ["T_Infra", "T_Plateforme"]


# ------------------------------------------------------------------------------- le cache


async def test_a_reshaped_file_is_computed_once_per_version(env, caplog):
    env.drop("teams.json", TEAMS)
    env.file_route("clean", "teams.json", transform=NAMES, cache_ttl=60)
    with caplog.at_level(logging.INFO):
        async with running(env) as gw:
            calls = spy_on_reshape(gw.gateway)
            responses = [await gw.client.get("/clean") for _ in range(3)]
    assert [r.headers["x-gateway-cache"] for r in responses] == ["miss", "hit", "hit"]
    assert all(r.json() == SORTED for r in responses) and len(calls) == 1
    assert len({r.headers["etag"] for r in responses}) == 1
    assert [line.cache for line in access_logs(caplog)] == ["miss", "hit", "hit"]


async def test_simultaneous_requests_share_one_computation(env):
    env.drop("teams.json", TEAMS)
    env.file_route("clean", "teams.json", transform=NAMES, cache_ttl=60)
    async with running(env) as gw:
        calls = spy_on_reshape(gw.gateway)
        responses = await asyncio.gather(*(gw.client.get("/clean") for _ in range(30)))
    states = [r.headers["x-gateway-cache"] for r in responses]
    assert states.count("miss") == 1 and set(states) <= {"miss", "shared", "hit"}
    assert all(r.json() == SORTED for r in responses) and len(calls) == 1


async def test_a_request_never_shares_a_result_computed_for_an_older_version(env):
    env.drop("teams.json", [{"name": "T_Ancienne", "id": 1}])
    env.file_route("clean", "teams.json", transform=NAMES, cache_ttl=3600)
    async with running(env) as gw:
        gate, entered = asyncio.Event(), asyncio.Event()
        original = gw.gateway._reshape

        async def slow(route, response, request_id, fields):
            if not entered.is_set():  # le premier calcul (version 1) attend
                entered.set()
                await gate.wait()
            return await original(route, response, request_id, fields)

        gw.gateway._reshape = slow
        first = asyncio.ensure_future(gw.client.get("/clean"))
        await entered.wait()
        env.drop("teams.json", [{"name": "T_Nouvelle", "id": 2}])
        # La version 2 ne doit pas attendre, ni reprendre, le calcul encore en cours pour la 1.
        second = await asyncio.wait_for(gw.client.get("/clean"), 5)
        gate.set()
        old = await first
    assert second.json() == [{"name": "T_Nouvelle", "value": "t_nouvelle"}]
    assert old.json() == [{"name": "T_Ancienne", "value": "t_ancienne"}]


async def test_a_new_file_version_is_never_answered_from_the_old_output(env):
    env.drop("teams.json", TEAMS)
    env.file_route("clean", "teams.json", transform=NAMES, cache_ttl=3600)
    async with running(env) as gw:
        old = await gw.client.get("/clean")
        env.drop("teams.json", [{"name": "T_Nouvelle", "id": 9}])
        new = await gw.client.get("/clean")
        again = await gw.client.get("/clean")
    assert old.json() == SORTED
    assert new.json() == [{"name": "T_Nouvelle", "value": "t_nouvelle"}]
    assert (new.headers["x-gateway-cache"], again.headers["x-gateway-cache"]) == ("miss", "hit")


async def test_editing_the_route_never_answers_from_the_old_output(env):
    env.drop("teams.json", TEAMS)
    env.file_route("clean", "teams.json", transform=NAMES, cache_ttl=3600)
    async with running(env) as gw:
        await gw.client.get("/clean")
        env.file_route("clean", "teams.json", transform="[].name", cache_ttl=3600)
        await gw.gateway.reload()
        response = await gw.client.get("/clean")
    assert response.headers["x-gateway-cache"] == "miss"
    assert response.json() == ["T_Plateforme", "T_Infra", "Autre"]


async def test_the_cached_output_expires_after_its_ttl(env):
    env.drop("teams.json", TEAMS)
    env.file_route("clean", "teams.json", transform=NAMES, cache_ttl=30)
    clock = Clock()
    async with running(env) as gw:
        gw.gateway.files._clock = clock
        states = []
        for step in (0, 10, 19, 1, 0):  # à 0, 10, 29, puis 30 s : exactement le TTL
            clock.advance(step)
            states.append((await gw.client.get("/clean")).headers["x-gateway-cache"])
        clock.advance(5)
        states.append((await gw.client.get("/clean")).headers["x-gateway-cache"])
    assert states == ["miss", "hit", "hit", "miss", "hit", "hit"]


async def test_purging_the_cache_forgets_the_reshaped_files_too(env):
    env.drop("teams.json", TEAMS)
    env.file_route("one", "teams.json", transform=NAMES, cache_ttl=3600)
    env.file_route("two", "teams.json", transform="[].name", cache_ttl=3600)
    async with running(env) as gw:
        for url in ("/one", "/two"):
            await gw.client.get(url)
        assert await gw.gateway.purge_cache("one") == 1
        states = [(await gw.client.get(url)).headers["x-gateway-cache"] for url in ("/one", "/two")]
        assert await gw.gateway.purge_cache() == 2
        again = [(await gw.client.get(url)).headers["x-gateway-cache"] for url in ("/one", "/two")]
    assert states == ["miss", "hit"] and again == ["miss", "miss"]


async def test_a_reshaped_file_without_cache_ttl_is_not_kept(env):
    env.drop("teams.json", TEAMS)
    env.file_route("clean", "teams.json", transform=NAMES)
    async with running(env) as gw:
        calls = spy_on_reshape(gw.gateway)
        responses = [await gw.client.get("/clean") for _ in range(3)]
        total = gw.gateway.files._total
    assert all("x-gateway-cache" not in r.headers for r in responses) and len(calls) == 3
    assert total == (env.files / "teams.json").stat().st_size  # le fichier, rien d'autre


async def test_a_failed_transformation_is_never_cached(env):
    env.drop("data.json", {"secret": SENTINEL})
    env.file_route("bad", "data.json", transform="sort_by(@, &name)", cache_ttl=3600)
    async with running(env) as gw:
        calls = spy_on_reshape(gw.gateway)
        first = await gw.client.get("/bad")
        second = await gw.client.get("/bad")
    assert (first.status_code, second.status_code) == (502, 502) and len(calls) == 2
    assert "x-gateway-cache" not in first.headers


async def test_a_raw_file_needs_no_cache_to_be_fast(env):
    env.drop("export.json", {"a": 1})
    env.file_route("export", "export.json")
    async with running(env) as gw:
        calls = spy_on_reshape(gw.gateway)
        for _ in range(3):
            await gw.client.get("/export")
    assert calls == [] and gw.gateway.files._total == len(b'{"a": 1}')


# ---------------------------------------------------------- fichier à moitié écrit ou invalide


async def test_a_half_written_file_keeps_the_last_good_version_in_service(env, caplog):
    env.file_route("export", "export.json")
    env.drop("export.json", {"jobs": [1, 2, 3]})
    with caplog.at_level(logging.INFO):
        async with running(env) as gw:
            good = await gw.client.get("/export")
            env.drop("export.json", b'{"jobs": [1, 2', atomic=False)  # écriture en cours
            during = await gw.client.get("/export")
            env.drop("export.json", b'{"jobs": [1, 2, 3, 4]}', atomic=False)  # terminée
            after = await gw.client.get("/export")
    assert good.json() == during.json() == {"jobs": [1, 2, 3]}
    assert during.headers["etag"] == good.headers["etag"]
    assert after.json() == {"jobs": [1, 2, 3, 4]}
    lines = access_logs(caplog)
    assert [getattr(line, "file_stale", None) for line in lines] == [None, "JSON invalide", None]


async def test_a_file_that_was_never_valid_is_a_502_that_reveals_nothing(env, caplog):
    env.drop("export.json", '{"token": "' + SENTINEL + '", "oups"')
    env.file_route("export", "export.json")
    with caplog.at_level(logging.INFO):
        async with running(env) as gw:
            response = await gw.client.get("/export")
    assert response.status_code == 502
    body = response.json()
    assert body["error"] == "file_invalid"
    assert "JSON invalide" in body["message"] and "request_id" in body
    for leak in (SENTINEL, str(env.root), "ligne", "colonne", "export.json"):
        assert leak not in response.text
    assert SENTINEL not in logged(caplog)
    assert [line.error for line in access_logs(caplog)] == ["file_invalid"]


async def test_an_empty_drop_is_refused_not_served_as_an_empty_answer(env):
    env.drop("export.json", b"")
    env.file_route("export", "export.json")
    async with running(env) as gw:
        response = await gw.client.get("/export")
    assert response.status_code == 502 and "fichier vide" in response.json()["message"]


async def test_a_file_over_the_size_limit_is_a_502(env):
    env.drop("big.json", b'"' + b"x" * (1024 * 1024 + 10) + b'"')
    env.file_route("big", "big.json")
    async with running(env, max_file_mb=1) as gw:
        response = await gw.client.get("/big")
    assert response.status_code == 502 and "trop volumineux" in response.json()["message"]


async def test_a_deleted_file_becomes_a_404_then_comes_back(env):
    path = env.drop("export.json", {"a": 1})
    env.file_route("export", "export.json")
    async with running(env) as gw:
        assert (await gw.client.get("/export")).status_code == 200
        path.unlink()
        assert (await gw.client.get("/export")).status_code == 404
        env.drop("export.json", {"a": 2})
        assert (await gw.client.get("/export")).json() == {"a": 2}


# --------------------------------------------------------------------------------- schéma

TEAM_SCHEMA = {
    "type": "array",
    "items": {
        "type": "object",
        "required": ["name", "id"],
        "properties": {"name": {"type": "string"}, "id": {"type": "integer"}},
    },
}


async def test_a_file_that_follows_its_schema_is_served(env):
    env.schema("teams.schema.json", TEAM_SCHEMA)
    env.drop("teams.json", TEAMS)
    env.file_route("teams", "teams.json", schema="schemas/teams.schema.json")
    async with running(env) as gw:
        response = await gw.client.get("/teams")
    assert response.status_code == 200 and response.json() == TEAMS


async def test_a_file_that_breaks_its_schema_is_refused_without_quoting_it(env, caplog):
    env.schema("teams.schema.json", TEAM_SCHEMA)
    env.drop("teams.json", [{"name": SENTINEL, "id": "pas un entier"}])
    env.file_route("teams", "teams.json", schema="schemas/teams.schema.json")
    with caplog.at_level(logging.INFO):
        async with running(env) as gw:
            response = await gw.client.get("/teams")
    assert response.status_code == 502
    assert "non conforme à son schéma" in response.json()["message"]
    assert SENTINEL not in response.text and SENTINEL not in logged(caplog)
    assert "/0/id" in logged(caplog)  # on dit où, jamais quoi


async def test_an_update_that_breaks_the_schema_keeps_the_previous_version(env):
    env.schema("teams.schema.json", TEAM_SCHEMA)
    env.drop("teams.json", TEAMS)
    env.file_route("teams", "teams.json", schema="schemas/teams.schema.json")
    async with running(env) as gw:
        await gw.client.get("/teams")
        env.drop("teams.json", [{"name": "x"}])
        response = await gw.client.get("/teams")
    assert response.status_code == 200 and response.json() == TEAMS


async def test_editing_a_schema_judges_the_files_again(env):
    env.schema("teams.schema.json", TEAM_SCHEMA)
    env.drop("teams.json", TEAMS)
    env.file_route("teams", "teams.json", schema="schemas/teams.schema.json")
    async with running(env) as gw:
        assert (await gw.client.get("/teams")).status_code == 200
        env.schema("teams.schema.json", {**TEAM_SCHEMA, "minItems": 10})
        await gw.gateway.reload()
        strict = await gw.client.get("/teams")
        env.schema("teams.schema.json", TEAM_SCHEMA)
        await gw.gateway.reload()
        relaxed = await gw.client.get("/teams")
    assert strict.status_code == 502 and relaxed.status_code == 200


async def test_a_schema_that_disappears_takes_its_route_out_of_service(env):
    schema = env.schema("teams.schema.json", TEAM_SCHEMA)
    env.drop("teams.json", TEAMS)
    env.file_route("teams", "teams.json", schema="schemas/teams.schema.json")
    async with running(env) as gw:
        assert (await gw.client.get("/teams")).status_code == 200
        schema.unlink()
        await gw.gateway.reload()
        gone = await gw.client.get("/teams")
        health = (await gw.client.get("/health")).json()
    assert gone.status_code == 401  # plus de route : fermée comme tout ce qui est inconnu
    assert health["status"] == "degraded" and health["routes"]["errors"] == 1


async def test_a_route_whose_schema_has_just_vanished_asks_the_client_to_retry(env):
    env.schema("teams.schema.json", TEAM_SCHEMA)
    env.drop("teams.json", TEAMS)
    env.file_route("teams", "teams.json", schema="schemas/teams.schema.json")
    async with running(env) as gw:
        route = next(iter(gw.gateway.config.snapshot.routes))
        request = Request({"type": "http", "method": "GET", "path": "/teams", "headers": []})
        with pytest.raises(GatewayError) as caught:
            await gw.gateway._serve_file(request, route, {}, {}, {}, "rid")
    assert (caught.value.status, caught.value.code) == (503, "config_unavailable")
    assert caught.value.headers == {"Retry-After": "1"}


# ------------------------------------------------------------------------ santé et journaux


async def test_health_reports_the_file_routes(env):
    env.file_route("export", "export.json")
    async with running(env) as gw:
        health = (await gw.client.get("/health")).json()
    assert health["status"] == "ok" and health["files"] == {"routes": 1, "ready": True, "errors": 0}


async def test_health_degrades_when_the_files_folder_is_missing(env):
    env.file_route("export", "export.json")
    async with running(env, files_dir=env.root / "absent") as gw:
        health = (await gw.client.get("/health")).json()
    assert health["status"] == "degraded" and health["files"] == {
        "routes": 1,
        "ready": False,
        "errors": 0,
    }


async def test_a_missing_folder_is_harmless_without_file_routes(env):
    env.route("api")
    async with running(env, files_dir=env.root / "absent") as gw:
        health = (await gw.client.get("/health")).json()
    assert health["status"] == "ok" and health["files"] == {
        "routes": 0,
        "ready": False,
        "errors": 0,
    }


async def test_a_reshaped_file_route_does_not_need_the_disk_cache(env):
    blocker = env.root / "blocker"
    blocker.write_text("un fichier, pas un dossier")
    env.drop("teams.json", TEAMS)
    env.file_route("clean", "teams.json", transform=NAMES, cache_ttl=60)
    async with running(env, cache_dir=blocker / "cache") as gw:
        response = await gw.client.get("/clean")
        health = (await gw.client.get("/health")).json()
    assert response.status_code == 200 and response.headers["x-gateway-cache"] == "miss"
    assert health["status"] == "ok" and health["cache"] == {"routes": 0, "ready": False}


async def test_the_request_log_says_which_file_and_which_version_but_not_what(env, caplog):
    raw = b'{"token": "' + SENTINEL.encode() + b'"}'
    env.drop("rundeck/demo/export.json", raw)
    env.file_route("export", "rundeck/{project}/export.json", path="/rundeck/{project}/export")
    with caplog.at_level(logging.INFO):
        async with running(env) as gw:
            await gw.client.get("/rundeck/demo/export")
    (line,) = access_logs(caplog)
    assert line.route == "export" and line.status == 200
    assert line.file == "rundeck/demo/export.json"
    assert line.file_version == hashlib.sha256(raw).hexdigest()[:12]
    text = logged(caplog)
    assert SENTINEL not in text and str(env.files) not in text
