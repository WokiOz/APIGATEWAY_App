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
        "auth": {"loaded": 0, "errors": 0},
        "cache": {"routes": 0, "ready": True},
        "files": {"routes": 0, "ready": True},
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
