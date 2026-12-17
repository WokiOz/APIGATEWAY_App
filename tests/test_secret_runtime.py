import json
import logging

import pytest
from helpers import running

from apigw.logs import JsonFormatter
from apigw.secrets import EnvSecrets, FileSecrets

pytestmark = pytest.mark.anyio

SECRET = "tres-secret-9f8e7d6c"


def everything_logged(caplog) -> str:
    """Tout ce qui aurait été écrit sur la sortie standard, une fois formaté en JSON."""
    formatter = JsonFormatter()
    return "\n".join(formatter.format(record) for record in caplog.records)


async def test_secrets_are_resolved_in_headers_url_and_body(env, upstream):
    env.secret("GH_TOKEN", "ghp_abc")
    env.secret("API_KEY", "a/b+c")
    env.secret("PASS", 'p"ss\\word')
    env.route(
        "x",
        upstream="https://up.test/x?key=${secret:API_KEY}",
        upstream_method="POST",
        upstream_body={"user": "bot", "password": "${secret:PASS}"},
        headers={"Authorization": "Bearer ${secret:GH_TOKEN}"},
    )
    call = upstream.post(url__regex=r"https://up\.test/x.*").respond(json={})
    async with running(env) as gw:
        response = await gw.client.get("/x")
    assert response.status_code == 200
    request = call.calls.last.request
    assert request.headers["authorization"] == "Bearer ghp_abc"
    assert request.url.params["key"] == "a/b+c"  # encodé dans l'URL, décodé par l'amont
    assert b"a%2Fb%2Bc" in request.url.raw_path + request.url.query
    assert json.loads(request.content) == {
        "user": "bot",
        "password": 'p"ss\\word',
    }  # JSON bien échappé


async def test_a_rotated_secret_is_used_by_the_very_next_request(env, upstream):
    path = env.secret("GH_TOKEN", "old-token")
    env.route("x", headers={"Authorization": "Bearer ${secret:GH_TOKEN}"})
    call = upstream.get("https://up.test/x").respond(json={})
    async with running(env) as gw:
        await gw.client.get("/x")
        assert call.calls.last.request.headers["authorization"] == "Bearer old-token"
        path.write_text("brand-new-token-value")
        await gw.client.get("/x")
    assert call.calls.last.request.headers["authorization"] == "Bearer brand-new-token-value"


async def test_environment_variable_is_the_fallback(env, upstream, monkeypatch):
    monkeypatch.setenv("APIGW_SECRET_GH_TOKEN", "from-environment")
    env.route("x", headers={"Authorization": "Bearer ${secret:GH_TOKEN}"})
    call = upstream.get("https://up.test/x").respond(json={})
    async with running(env) as gw:
        await gw.client.get("/x")
    assert call.calls.last.request.headers["authorization"] == "Bearer from-environment"


async def test_missing_secret_gives_an_explicit_500_without_leaking_anything(env, upstream, caplog):
    env.route("x", headers={"Authorization": "Bearer ${secret:GH_TOKEN}"})
    call = upstream.route(host="up.test").respond(json={})
    async with running(env) as gw:
        response = await gw.client.get("/x")
    assert response.status_code == 500
    body = response.json()
    assert body["error"] == "misconfigured"
    assert body["request_id"] == response.headers["x-request-id"]
    assert "GH_TOKEN" not in response.text and "secrets" not in response.text
    assert call.call_count == 0  # rien n'est envoyé à l'amont
    error = next(
        r for r in caplog.records if r.getMessage() == "secret inutilisable pour cette requête"
    )
    assert (
        error.secret == "GH_TOKEN" and error.route == "x" and error.request_id == body["request_id"]
    )
    assert any("variable APIGW_SECRET_GH_TOKEN" in w for w in error.searched)


async def test_adding_the_missing_secret_repairs_the_route_without_reload(env, upstream):
    env.route("x", headers={"Authorization": "Bearer ${secret:GH_TOKEN}"})
    upstream.get("https://up.test/x").respond(json={"ok": True})
    async with running(env) as gw:
        assert (await gw.client.get("/x")).status_code == 500
        health = (await gw.client.get("/health")).json()
        assert health["status"] == "degraded" and health["routes"]["degraded"] == 1
        env.secret("GH_TOKEN", "arrived-later")
        assert (await gw.client.get("/x")).status_code == 200
        assert (await gw.client.get("/health")).json()["status"] == "ok"


async def test_path_parameters_can_never_read_a_secret(env, upstream):
    env.secret("ADMIN", SECRET)
    env.route("x", path="/x/{p}", upstream="https://up.test/{p}", headers={"X-P": "{p}"})
    call = upstream.route(host="up.test").respond(json={})
    async with running(env) as gw:
        response = await gw.client.get("/x/%24%7Bsecret%3AADMIN%7D")
    assert response.status_code == 400
    assert call.call_count == 0


async def test_a_secret_with_a_newline_cannot_be_injected_into_a_header(env, upstream, caplog):
    env.secret("TOKEN", f"abc{SECRET}\nX-Injected: yes")
    env.route("x", headers={"X-Token": "${secret:TOKEN}"})
    call = upstream.route(host="up.test").respond(json={})
    async with running(env) as gw:
        response = await gw.client.get("/x")
    assert response.status_code == 500 and response.json()["error"] == "misconfigured"
    assert call.call_count == 0
    assert SECRET not in response.text and SECRET not in everything_logged(caplog)


async def test_no_secret_value_ever_reaches_the_logs(env, upstream, caplog):
    caplog.set_level(logging.DEBUG)
    env.secret("TOKEN", SECRET)
    env.route(
        "x",
        upstream="https://up.test/x?api_key=${secret:TOKEN}",
        headers={"Authorization": "Bearer ${secret:TOKEN}"},
        upstream_method="POST",
        upstream_body={"password": "${secret:TOKEN}"},
        debug=True,
    )
    upstream.post(url__regex=r"https://up\.test/x.*").respond(
        400, json={"message": f"bad request, you sent {SECRET}"}
    )
    async with running(env) as gw:
        await gw.client.get("/x")
    logged = everything_logged(caplog)
    assert SECRET not in logged
    assert "***" in logged


async def test_debug_mode_logs_the_call_and_a_masked_curl(env, upstream, caplog):
    caplog.set_level(logging.INFO)
    env.secret("TOKEN", SECRET)
    env.route(
        "x",
        path="/x/{org}",
        upstream="https://up.test/orgs/{org}?api_key=${secret:TOKEN}&per_page=100",
        upstream_method="POST",
        upstream_body={"query": "list", "password": "${secret:TOKEN}"},
        headers={"Authorization": "Bearer ${secret:TOKEN}", "Accept": "application/json"},
        debug=True,
    )
    upstream.post(url__regex=r"https://up\.test/orgs/acme.*").respond(
        422, json={"message": "Validation failed"}
    )
    async with running(env) as gw:
        await gw.client.get("/x/acme")
    sent = next(r for r in caplog.records if r.getMessage() == "debug : appel amont")
    assert sent.method == "POST"
    assert sent.url == "https://up.test/orgs/acme?api_key=***&per_page=100"
    assert sent.headers["authorization"] == "***" and sent.headers["accept"] == "application/json"
    assert json.loads(sent.body) == {"query": "list", "password": "***"}
    assert sent.curl.startswith("curl -X POST 'https://up.test/orgs/acme?api_key=***&per_page=100'")
    assert "-H 'authorization: ***'" in sent.curl and "-H 'accept: application/json'" in sent.curl
    assert "--data-raw" in sent.curl and SECRET not in sent.curl
    received = next(r for r in caplog.records if r.getMessage() == "debug : réponse amont")
    assert received.response["status"] == 422
    assert "Validation failed" in received.response["preview"]  # message d'erreur : utile au debug


async def test_debug_output_is_off_by_default_and_never_in_the_response(env, upstream, caplog):
    caplog.set_level(logging.INFO)
    env.secret("TOKEN", SECRET)
    env.route("quiet", headers={"Authorization": "Bearer ${secret:TOKEN}"})
    env.route("loud", headers={"Authorization": "Bearer ${secret:TOKEN}"}, debug=True)
    upstream.route(host="up.test").respond(json={})
    async with running(env) as gw:
        await gw.client.get("/quiet")
        assert not [r for r in caplog.records if r.getMessage().startswith("debug")]
        response = await gw.client.get("/loud")
    assert "curl" not in response.text and SECRET not in response.text


async def test_a_custom_vault_provider_feeds_routes(env, upstream):
    class FakeVault:
        def get(self, name):
            return "vault-issued-token" if name == "GH_TOKEN" else None

        def describe(self, name):
            return f"vault kv/{name}"

    env.route("x", headers={"Authorization": "Bearer ${secret:GH_TOKEN}"})
    call = upstream.get("https://up.test/x").respond(json={})
    providers = [FileSecrets(env.secrets), EnvSecrets({}), FakeVault()]
    async with running(env, secret_providers=providers) as gw:
        await gw.client.get("/x")
    assert call.calls.last.request.headers["authorization"] == "Bearer vault-issued-token"
