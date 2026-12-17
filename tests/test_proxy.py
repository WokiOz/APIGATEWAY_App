import json

import httpx
import pytest
from helpers import running

pytestmark = pytest.mark.anyio


async def test_simple_proxy(env, upstream):
    env.route("repos", path="/gh/orgs/{org}/repos", upstream="https://up.test/orgs/{org}/repos")
    call = upstream.get("https://up.test/orgs/acme/repos").respond(json=[{"name": "a"}])
    async with running(env) as gw:
        response = await gw.client.get("/gh/orgs/acme/repos")
    assert response.status_code == 200
    assert response.json() == [{"name": "a"}]
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers["x-request-id"]
    assert call.call_count == 1


@pytest.mark.parametrize("bad", ["%2e%2e", "%2E%2E", "a%20b", "a%25b", "x%00y", "a%0Ab", "a%3Bb"])
async def test_dangerous_path_parameters_are_refused(env, upstream, bad):
    env.route("repos", path="/gh/orgs/{org}/repos", upstream="https://up.test/orgs/{org}/repos")
    call = upstream.route(host="up.test").respond(json={})
    async with running(env) as gw:
        response = await gw.client.get(f"/gh/orgs/{bad}/repos")
    assert response.status_code == 400
    assert response.json()["error"] == "bad_parameter"
    assert call.call_count == 0


async def test_encoded_slash_never_reaches_the_upstream(env, upstream):
    env.route("repos", path="/gh/orgs/{org}/repos", upstream="https://up.test/orgs/{org}/repos")
    call = upstream.route(host="up.test").respond(json={})
    async with running(env) as gw:
        response = await gw.client.get("/gh/orgs/a%2Fb/repos")
    assert response.status_code == 401  # aucune route ne correspond
    assert call.call_count == 0


async def test_parameters_are_url_encoded_in_the_upstream_url(env, upstream):
    env.route("repos", path="/gh/{name}", upstream="https://up.test/orgs/{name}/repos?x={name}")
    call = upstream.route(host="up.test").respond(json={})
    async with running(env) as gw:
        await gw.client.get("/gh/my.repo-1_x@2")
    url = call.calls.last.request.url
    assert url.raw_path == b"/orgs/my.repo-1_x%402/repos?x=my.repo-1_x%402"


async def test_only_whitelisted_client_headers_are_forwarded(env, upstream):
    env.route("h")
    call = upstream.get("https://up.test/h").respond(json={})
    sent_by_client = {
        "Authorization": "Bearer client-token",
        "X-API-Key": "client-key",
        "Cookie": "session=1",
        "X-Custom": "1",
        "X-Forwarded-For": "1.2.3.4",
        "Accept": "application/json",
        "Accept-Language": "fr",
        "User-Agent": "test-agent",
    }
    async with running(env) as gw:
        await gw.client.get("/h", headers=sent_by_client)
    sent = call.calls.last.request.headers
    for name in ("authorization", "x-api-key", "cookie", "x-custom", "x-forwarded-for"):
        assert name not in sent
    assert sent["accept"] == "application/json"
    assert sent["accept-language"] == "fr"
    assert sent["user-agent"] == "test-agent"


async def test_forward_headers_extends_the_whitelist(env, upstream):
    env.route("h", forward_headers=["X-Trace-Id"])
    call = upstream.get("https://up.test/h").respond(json={})
    async with running(env) as gw:
        await gw.client.get("/h", headers={"X-Trace-Id": "abc", "X-Other": "no"})
    sent = call.calls.last.request.headers
    assert sent["x-trace-id"] == "abc"
    assert "x-other" not in sent


async def test_route_headers_are_added_and_win_over_the_client(env, upstream):
    env.route(
        "h", headers={"Accept": "application/vnd.github+json", "X-Org": "{org}"}, path="/h/{org}"
    )
    call = upstream.get("https://up.test/h").respond(json={})
    async with running(env) as gw:
        await gw.client.get("/h/acme", headers={"Accept": "text/html"})
    sent = call.calls.last.request.headers
    assert sent["accept"] == "application/vnd.github+json"
    assert sent["x-org"] == "acme"


async def test_default_user_agent_when_the_client_sends_none(env, upstream):
    env.route("h")
    call = upstream.get("https://up.test/h").respond(json={})
    async with running(env) as gw:
        await gw.client.get("/h", headers={"User-Agent": ""})
    assert call.calls.last.request.headers["user-agent"].startswith("apigw/")


async def test_only_listed_query_parameters_are_forwarded(env, upstream):
    env.route("q", upstream="https://up.test/q?fixed=1", forward_query=["state"])
    call = upstream.route(host="up.test").respond(json={})
    async with running(env) as gw:
        await gw.client.get("/q?state=open&evil=1&state=closed")
    params = call.calls.last.request.url.params.multi_items()
    assert params == [("fixed", "1"), ("state", "open"), ("state", "closed")]


async def test_get_exposed_as_post_upstream_with_static_body(env, upstream):
    env.route(
        "m",
        path="/m/{org}",
        upstream="https://up.test/search",
        upstream_method="POST",
        upstream_body={"org": "{org}", "n": 3, "nested": ["{org}-x"]},
    )
    call = upstream.post("https://up.test/search").respond(json={"ok": True})
    async with running(env) as gw:
        response = await gw.client.get("/m/acme")
    assert response.json() == {"ok": True}
    request = call.calls.last.request
    assert json.loads(request.content) == {"org": "acme", "n": 3, "nested": ["acme-x"]}
    assert request.headers["content-type"] == "application/json"


async def test_client_body_is_relayed_on_post(env, upstream):
    env.route("p", methods=["POST"])
    call = upstream.post("https://up.test/p").respond(201, json={"id": 1})
    async with running(env) as gw:
        response = await gw.client.post("/p", json={"a": 1})
    assert response.status_code == 201
    assert json.loads(call.calls.last.request.content) == {"a": 1}


async def test_oversized_client_body_is_refused(env, upstream):
    env.route("p", methods=["POST"])
    call = upstream.post("https://up.test/p").respond(json={})
    async with running(env, max_body_mb=1) as gw:
        response = await gw.client.post("/p", content=b"x" * (1024 * 1024 + 1))
    assert response.status_code == 413
    assert call.call_count == 0


async def test_upstream_status_and_body_are_relayed(env, upstream):
    env.route("e")
    upstream.get("https://up.test/e").respond(404, json={"message": "Not Found"})
    async with running(env) as gw:
        response = await gw.client.get("/e")
    assert response.status_code == 404
    assert response.json() == {"message": "Not Found"}


async def test_upstream_response_headers_are_not_leaked(env, upstream):
    env.route("e")
    upstream.get("https://up.test/e").respond(
        json={}, headers={"X-Internal": "secret-host", "Set-Cookie": "s=1", "Server": "nginx"}
    )
    async with running(env) as gw:
        response = await gw.client.get("/e")
    for name in ("x-internal", "set-cookie", "server"):
        assert name not in response.headers


@pytest.mark.parametrize(
    ("failure", "status", "code"),
    [
        (httpx.ReadTimeout("lent"), 504, "upstream_timeout"),
        (httpx.ConnectError("refusé"), 502, "upstream_unreachable"),
        (httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED]"), 502, "upstream_tls_error"),
    ],
)
async def test_upstream_failures_are_explicit(env, upstream, failure, status, code):
    env.route("e")
    upstream.get("https://up.test/e").mock(side_effect=failure)
    async with running(env) as gw:
        response = await gw.client.get("/e")
    assert response.status_code == status
    assert response.json()["error"] == code


async def test_upstream_401_is_a_gateway_error_not_a_client_error(env, upstream):
    env.route("e")
    upstream.get("https://up.test/e").respond(401, json={"message": "Bad credentials"})
    async with running(env) as gw:
        response = await gw.client.get("/e")
    assert response.status_code == 502
    assert response.json()["error"] == "upstream_unauthorized"


async def test_redirects_are_not_followed(env, upstream):
    env.route("e")
    redirect = upstream.get("https://up.test/e").respond(
        301, headers={"Location": "https://x.test"}
    )
    async with running(env) as gw:
        response = await gw.client.get("/e")
    assert response.status_code == 502
    assert response.json()["error"] == "upstream_redirect"
    assert redirect.call_count == 1


async def test_oversized_upstream_response_is_refused(env, upstream):
    env.route("e")
    upstream.get("https://up.test/e").respond(content=b"x" * (1024 * 1024 + 1))
    async with running(env, max_upstream_mb=1) as gw:
        response = await gw.client.get("/e")
    assert response.status_code == 502
    assert response.json()["error"] == "upstream_too_large"


async def test_cookies_are_never_kept_between_calls(env, upstream):
    env.route("c")
    call = upstream.get("https://up.test/c").respond(json={}, headers={"Set-Cookie": "s=1; Path=/"})
    async with running(env) as gw:
        await gw.client.get("/c")
        await gw.client.get("/c")
    assert "cookie" not in call.calls.last.request.headers


async def test_timeout_is_configurable_per_route(env, upstream):
    env.route("fast", timeout=7)
    env.route("default")
    call = upstream.route(host="up.test").respond(json={})
    async with running(env) as gw:
        await gw.client.get("/fast")
        assert call.calls.last.request.extensions["timeout"]["read"] == 7.0
        await gw.client.get("/default")
        assert call.calls.last.request.extensions["timeout"]["read"] == 30.0


async def test_verify_ssl_false_uses_the_unverified_client(env):
    env.route("v", verify_ssl=False)
    env.route("n")
    async with running(env) as gw:
        routes = {r.id: r for r in gw.gateway.config.snapshot.routes}
        http = gw.gateway.http
        assert http.for_route(routes["v"]) is http._unverified
        assert http.for_route(routes["n"]) is http._verified
