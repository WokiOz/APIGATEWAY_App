import shutil

import pytest
from helpers import running

from apigw import __version__

pytestmark = pytest.mark.anyio


async def test_health_ok(env):
    env.route("a")
    async with running(env) as gw:
        response = await gw.client.get("/health")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "version": __version__,
        "routes": {"loaded": 1, "errors": 0, "degraded": 0},
        "auth": {"loaded": 0, "errors": 0, "failing": 0},
        "clients": {"loaded": 0, "errors": 0, "degraded": 0},
        "cache": {"routes": 0, "ready": True},
        "files": {"routes": 0, "ready": True, "errors": 0},
    }


async def test_health_degraded_when_a_file_is_refused_but_still_200(env):
    env.route("a")
    env.raw("routes/b.json", "{")
    async with running(env) as gw:
        response = await gw.client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "degraded"
    assert response.json()["routes"] == {"loaded": 1, "errors": 1, "degraded": 0}


async def test_health_is_503_without_a_routes_directory(env):
    shutil.rmtree(env.config / "routes")
    async with running(env) as gw:
        response = await gw.client.get("/health")
    assert response.status_code == 503
    assert response.json()["status"] == "error"


async def test_health_exposes_no_route_names_or_errors(env):
    env.route("very-private-name")
    env.raw("routes/broken.json", "{")
    async with running(env) as gw:
        text = (await gw.client.get("/health")).text
    assert "very-private-name" not in text and "broken" not in text


async def test_health_counts_the_clients_whose_key_is_unusable(env):
    env.route("a")
    env.client("good")
    env.client("gone", key=False)  # son secret n'existe pas
    env.client("weak")
    env.secret("CLIENT_WEAK_KEY", "too-short")
    async with running(env) as gw:
        body = (await gw.client.get("/health")).json()
    assert body["clients"] == {"loaded": 3, "errors": 0, "degraded": 2}
    assert body["status"] == "degraded"


async def test_health_stays_ok_without_an_admin_key(env):
    env.route("a")
    env.client("good")
    async with running(env) as gw:
        body = (await gw.client.get("/health")).json()
    assert (
        body["status"] == "ok"
    )  # l'administration est facultative : la fermer n'est pas un défaut


async def test_health_degrades_while_a_dropped_file_is_refused(env):
    env.file_route("export", "x.json", schema="schemas/s.json")
    env.schema("s.json", {"type": "object", "required": ["items"]})
    env.drop("x.json", {"items": []})
    async with running(env) as gw:
        await gw.client.get("/export")
        ok = (await gw.client.get("/health")).json()
        env.drop("x.json", {"nope": 1})
        await gw.client.get("/export")  # la version précédente reste servie
        refused = (await gw.client.get("/health")).json()
        env.drop("x.json", {"items": [1]})
        await gw.client.get("/export")
        fixed = (await gw.client.get("/health")).json()
    assert (ok["status"], ok["files"]["errors"]) == ("ok", 0)
    assert (refused["status"], refused["files"]["errors"]) == ("degraded", 1)
    assert (fixed["status"], fixed["files"]["errors"]) == ("ok", 0)
    assert "x.json" not in str(refused)  # les compteurs seulement : ni nom ni cause


async def test_health_reports_failing_auth_providers_without_degrading(env, upstream):
    env.route("a", auth="aria")
    env.secret("IDP_USER", "svc-user-0123456789")
    env.secret("IDP_PASS", "svc-pass-0123456789")
    env.auth(
        "aria",
        type="token_exchange",
        token_request={
            "url": "https://idp.test/login",
            "body": {"username": "${secret:IDP_USER}", "password": "${secret:IDP_PASS}"},
        },
        token_path="access_token",
    )
    idp = upstream.post("https://idp.test/login").respond(500)
    upstream.get("https://up.test/a").respond(json={})
    async with running(env) as gw:
        assert (await gw.client.get("/a")).status_code >= 500
        failing = (await gw.client.get("/health")).json()
        idp.respond(json={"access_token": "tok-0123456789", "expires_in": 3600})
        gw.gateway.auth.get("aria")._pause_until = 0  # on ne patiente pas avant de réessayer
        assert (await gw.client.get("/a")).status_code == 200
        recovered = (await gw.client.get("/health")).json()
    assert failing["auth"] == {"loaded": 1, "errors": 0, "failing": 1}
    assert failing["status"] == "ok"  # l'amont peut aller mieux : on ne le sait qu'à la requête
    assert recovered["auth"] == {"loaded": 1, "errors": 0, "failing": 0}
