import pytest
from helpers import running

pytestmark = pytest.mark.anyio


async def test_a_route_is_closed_unless_declared_public(env, upstream):
    env.route("private", public=None)
    call = upstream.route(host="up.test").respond(json={})
    async with running(env) as gw:
        response = await gw.client.get("/private")
    assert response.status_code == 401
    body = response.json()
    assert body["error"] == "unauthorized"
    assert body["request_id"] == response.headers["x-request-id"]
    assert call.call_count == 0


async def test_unknown_paths_also_answer_401_so_routes_cannot_be_enumerated(env, upstream):
    env.route("private", public=None)
    async with running(env) as gw:
        unknown = await gw.client.get("/does-not-exist")
        private = await gw.client.get("/private")
    assert unknown.status_code == private.status_code == 401
    assert unknown.json()["message"] == private.json()["message"]


async def test_public_route_is_open(env, upstream):
    env.route("open")
    upstream.get("https://up.test/open").respond(json={"ok": True})
    async with running(env) as gw:
        response = await gw.client.get("/open")
    assert response.status_code == 200


async def test_wrong_method_on_a_public_route_is_405(env, upstream):
    env.route("open", methods=["GET", "POST"])
    async with running(env) as gw:
        response = await gw.client.delete("/open")
    assert response.status_code == 405
    assert response.headers["allow"] == "GET, POST"


async def test_wrong_method_on_a_closed_route_is_401(env):
    env.route("private", public=None)
    async with running(env) as gw:
        response = await gw.client.delete("/private")
    assert response.status_code == 401


async def test_request_id_is_kept_when_valid_and_replaced_otherwise(env, upstream):
    env.route("open")
    upstream.get("https://up.test/open").respond(json={})
    async with running(env) as gw:
        good = await gw.client.get("/open", headers={"X-Request-Id": "trace-123"})
        bad = await gw.client.get("/open", headers={"X-Request-Id": "has spaces & <tags>"})
    assert good.headers["x-request-id"] == "trace-123"
    assert bad.headers["x-request-id"] != "has spaces & <tags>"
    assert len(bad.headers["x-request-id"]) == 16


async def test_head_is_served_like_get(env, upstream):
    env.route("open")
    upstream.get("https://up.test/open").respond(json={"a": 1})
    async with running(env) as gw:
        response = await gw.client.head("/open")
    assert response.status_code == 200
