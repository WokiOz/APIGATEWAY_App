"""Authentification amont de bout en bout : jeton obtenu, gardé, renouvelé, jamais divulgué."""

import asyncio
import base64
import json
import logging
import time

import httpx
import pytest
from helpers import logged, running

from apigw.logs import masker

pytestmark = pytest.mark.anyio

USER, PASSWORD = "svc-aria", "p@ss-w0rd!"
EXCHANGE = {
    "type": "token_exchange",
    "token_request": {
        "method": "POST",
        "url": "https://idp.test/login",
        "headers": {"Content-Type": "application/json"},
        "body": {"username": "${secret:IDP_USER}", "password": "${secret:IDP_PASS}"},
    },
    "token_path": "access_token",
    "expires_in_path": "expires_in",
    "default_ttl": 1800,
}


class FakeTime:
    """Fait avancer le temps des fournisseurs sans attendre."""

    def __init__(self, gateway):
        self.now = 1000.0
        gateway.auth.clock.mono = lambda: self.now
        gateway.auth.clock.wall = lambda: 1_800_000_000.0 + self.now

    def advance(self, seconds):
        self.now += seconds


class IdP:
    """Faux service de jetons : tok-1, tok-2… dans l'ordre des appels."""

    def __init__(self, router, *, method="POST", expires_in=3600, delay=0.0):
        self.requests: list[httpx.Request] = []
        self.expires_in = expires_in
        self.delay = delay
        self.answer = (
            None  # fonction sans argument : renvoie une Response, ou une exception à lever
        )
        router.route(method=method, url="https://idp.test/login").mock(side_effect=self._handle)

    async def _handle(self, request):
        self.requests.append(request)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.answer is not None:
            answer = self.answer()
            if isinstance(answer, Exception):
                raise answer
            return answer
        body = {"access_token": f"tok-{len(self.requests)}"}
        if self.expires_in is not None:
            body["expires_in"] = self.expires_in
        return httpx.Response(200, json=body)

    @property
    def count(self):
        return len(self.requests)


class Api:
    """Faux API amont : n'accepte que les jetons que `accept` approuve."""

    def __init__(self, router, url="https://up.test/x"):
        self.requests: list[httpx.Request] = []
        self.accept = lambda token: token.startswith("tok-")
        self.delay = 0.0
        router.get(url).mock(side_effect=self._handle)

    async def _handle(self, request):
        self.requests.append(request)
        if self.delay:
            await asyncio.sleep(self.delay)
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        return httpx.Response(200 if self.accept(token) else 401, json={"ok": True})

    @property
    def count(self):
        return len(self.requests)


@pytest.fixture
def exchange(env, upstream):
    """Fournisseur `idp` en 2 étapes, route publique /x qui l'utilise, et leurs faux serveurs."""
    env.secret("IDP_USER", USER)
    env.secret("IDP_PASS", PASSWORD)
    env.auth("idp", **EXCHANGE)
    env.route("x", path="/x", upstream="https://up.test/x", auth="idp")
    return IdP(upstream), Api(upstream)


# ------------------------------------------------------------------------ jetons statiques


async def test_bearer_token_is_added_and_the_client_authorization_never_reaches_upstream(
    env, upstream
):
    env.secret("GH", "ghp_server_side")
    env.auth("gh", type="bearer", token="${secret:GH}")
    env.route("x", path="/x", upstream="https://up.test/x", auth="gh")
    call = upstream.get("https://up.test/x").respond(json={})
    async with running(env) as gw:
        response = await gw.client.get("/x", headers={"Authorization": "Bearer client-key"})
    assert response.status_code == 200
    assert call.calls.last.request.headers["authorization"] == "Bearer ghp_server_side"


async def test_a_rotated_secret_is_used_by_the_next_request_with_static_providers(env, upstream):
    path = env.secret("GH", "old-token")
    env.auth("gh", type="bearer", token="${secret:GH}")
    env.route("x", path="/x", upstream="https://up.test/x", auth="gh")
    call = upstream.get("https://up.test/x").respond(json={})
    async with running(env) as gw:
        await gw.client.get("/x")
        assert call.calls.last.request.headers["authorization"] == "Bearer old-token"
        path.write_text("brand-new-token")
        await gw.client.get("/x")
    assert call.calls.last.request.headers["authorization"] == "Bearer brand-new-token"


async def test_basic_authentication(env, upstream):
    env.secret("SVC_PASS", "pw: with:colons")
    env.auth("svc", type="basic", username="svc-user", password="${secret:SVC_PASS}")
    env.route("x", path="/x", upstream="https://up.test/x", auth="svc")
    call = upstream.get("https://up.test/x").respond(json={})
    async with running(env) as gw:
        await gw.client.get("/x")
    expected = base64.b64encode(b"svc-user:pw: with:colons").decode()
    assert call.calls.last.request.headers["authorization"] == f"Basic {expected}"


async def test_api_key_in_a_header(env, upstream):
    env.secret("K", "key-123")
    env.auth("key", type="api_key", key="${secret:K}", inject={"header": "X-Service-Key"})
    env.route("x", path="/x", upstream="https://up.test/x", auth="key")
    call = upstream.get("https://up.test/x").respond(json={})
    async with running(env) as gw:
        await gw.client.get("/x", headers={"X-Service-Key": "from-the-client"})
    request = call.calls.last.request
    assert request.headers.get_list("x-service-key") == ["key-123"]  # celle du client est écrasée


async def test_api_key_in_the_query_string_replaces_what_the_client_sends(env, upstream):
    env.secret("K", "a/b+c")
    env.auth("key", type="api_key", key="${secret:K}", inject={"query_param": "apikey"})
    env.route(
        "x", path="/x", upstream="https://up.test/x?q=1", auth="key", forward_query=["apikey"]
    )
    call = upstream.get(url__regex=r"https://up\.test/x.*").respond(json={})
    async with running(env) as gw:
        await gw.client.get("/x?apikey=evil&other=2")
    url = call.calls.last.request.url
    assert url.params.get_list("apikey") == ["a/b+c"]  # une seule valeur : la nôtre, bien encodée
    assert url.params["q"] == "1" and "other" not in url.params


async def test_a_static_provider_401_is_final_and_never_retried(env, upstream):
    env.secret("GH", "revoked")
    env.auth("gh", type="bearer", token="${secret:GH}")
    env.route("x", path="/x", upstream="https://up.test/x", auth="gh")
    call = upstream.get("https://up.test/x").respond(401)
    async with running(env) as gw:
        response = await gw.client.get("/x")
    assert response.status_code == 502 and response.json()["error"] == "upstream_unauthorized"
    assert call.call_count == 1


# --------------------------------------------------------------------- échange en 2 étapes


async def test_two_step_login_then_the_token_is_reused(env, exchange):
    idp, api = exchange
    async with running(env) as gw:
        first = await gw.client.get("/x")
        second = await gw.client.get("/x")
    assert first.status_code == second.status_code == 200
    assert idp.count == 1  # un seul appel de connexion
    assert [r.headers["authorization"] for r in api.requests] == ["Bearer tok-1"] * 2
    login = idp.requests[0]
    assert login.method == "POST" and login.headers["content-type"] == "application/json"
    assert json.loads(login.content) == {"username": USER, "password": PASSWORD}
    assert "authorization" not in login.headers


async def test_login_with_a_form_body_and_a_get_login_with_secrets_in_the_url(env, upstream):
    env.secret("IDP_PASS", "a&b=c d")
    form = {"grant_type": "client_credentials", "client_secret": "${secret:IDP_PASS}"}
    env.auth(
        "idp", **{**EXCHANGE, "token_request": {"url": "https://idp.test/login", "form": form}}
    )
    env.route("x", path="/x", upstream="https://up.test/x", auth="idp")
    idp, _ = IdP(upstream), Api(upstream)
    async with running(env) as gw:
        assert (await gw.client.get("/x")).status_code == 200
    login = idp.requests[0]
    assert login.headers["content-type"] == "application/x-www-form-urlencoded"
    assert dict(httpx.QueryParams(login.content.decode())) == {
        "grant_type": "client_credentials",
        "client_secret": "a&b=c d",
    }


async def test_a_get_login_puts_encoded_secrets_in_its_url(env, upstream):
    env.secret("IDP_USER", "me@corp/x")
    request = {"method": "GET", "url": "https://idp.test/login?user=${secret:IDP_USER}"}
    env.auth("idp", **{**EXCHANGE, "token_request": request})
    env.route("x", path="/x", upstream="https://up.test/x", auth="idp")
    idp, _ = IdP(upstream, method="GET"), Api(upstream)
    async with running(env) as gw:
        assert (await gw.client.get("/x")).status_code == 200
    assert idp.requests[0].url.params["user"] == "me@corp/x"
    assert b"me%40corp%2Fx" in idp.requests[0].url.query


async def test_token_is_renewed_60_seconds_before_it_expires(env, exchange):
    idp, api = exchange
    async with running(env) as gw:
        clock = FakeTime(gw.gateway)
        await gw.client.get("/x")
        clock.advance(3539)  # il reste 61 s : on garde le jeton
        await gw.client.get("/x")
        assert idp.count == 1
        clock.advance(2)  # il reste 59 s : on le renouvelle
        await gw.client.get("/x")
    assert idp.count == 2
    assert api.requests[-1].headers["authorization"] == "Bearer tok-2"


async def test_the_renewal_margin_is_at_most_half_of_a_short_lifetime(env, exchange):
    idp, _ = exchange
    idp.expires_in = 40  # marge = 20 s
    async with running(env) as gw:
        clock = FakeTime(gw.gateway)
        await gw.client.get("/x")
        clock.advance(19)
        await gw.client.get("/x")
        assert idp.count == 1
        clock.advance(2)
        await gw.client.get("/x")
    assert idp.count == 2


async def test_default_ttl_is_used_when_the_response_gives_no_lifetime(env, exchange, caplog):
    idp, _ = exchange
    idp.expires_in = None
    env.auth("idp", **{**EXCHANGE, "default_ttl": 100})
    async with running(env) as gw:
        clock = FakeTime(gw.gateway)
        await gw.client.get("/x")
        clock.advance(49)
        await gw.client.get("/x")
        assert idp.count == 1
        clock.advance(2)  # 100 - marge de 50
        await gw.client.get("/x")
    assert idp.count == 2
    assert any("default_ttl utilisé" in r.getMessage() for r in caplog.records)


async def test_nested_token_path_with_a_list_index_and_a_lifetime_given_as_text(env, upstream):
    env.secret("IDP_USER", USER)
    env.secret("IDP_PASS", PASSWORD)
    env.auth(
        "idp", **{**EXCHANGE, "token_path": "data.tokens.0.value", "expires_in_path": "meta.ttl"}
    )
    env.route("x", path="/x", upstream="https://up.test/x", auth="idp")
    upstream.post("https://idp.test/login").respond(
        json={"data": {"tokens": [{"value": "tok-deep"}]}, "meta": {"ttl": "120"}}
    )
    api = Api(upstream)
    async with running(env) as gw:
        clock = FakeTime(gw.gateway)
        await gw.client.get("/x")
        status = gw.gateway.auth.get("idp").status()
    assert api.requests[0].headers["authorization"] == "Bearer tok-deep"
    assert status["expires_at"] == "2027-01-15T08:18:40Z"  # 1_800_000_000 + 1000 + 120 s
    assert clock.now == 1000.0


async def test_fifty_simultaneous_requests_make_a_single_login(env, exchange):
    idp, api = exchange
    idp.delay = 0.05  # le temps que toutes les requêtes arrivent
    async with running(env) as gw:
        responses = await asyncio.gather(*(gw.client.get("/x") for _ in range(50)))
    assert {r.status_code for r in responses} == {200}
    assert idp.count == 1
    assert api.count == 50 and {r.headers["authorization"] for r in api.requests} == {
        "Bearer tok-1"
    }


# --------------------------------------------------------------- 401 : renouveler, une seule fois


async def test_a_401_renews_the_token_and_retries_exactly_once(env, exchange, caplog):
    idp, api = exchange
    caplog.set_level(logging.INFO)
    async with running(env) as gw:
        clock = FakeTime(gw.gateway)
        await gw.client.get("/x")
        clock.advance(30)
        api.accept = lambda token: token == "tok-2"  # tok-1 vient d'être révoqué côté API
        response = await gw.client.get("/x")
    assert response.status_code == 200
    assert idp.count == 2
    assert [r.headers["authorization"] for r in api.requests] == [
        "Bearer tok-1",
        "Bearer tok-1",
        "Bearer tok-2",
    ]
    access = [r for r in caplog.records if r.getMessage() == "request"]
    assert getattr(access[0], "auth_retry", False) is False and access[1].auth_retry is True
    assert access[1].auth == "idp" and access[1].upstream_status == 200


async def test_if_the_new_token_is_refused_too_the_client_gets_a_502_not_a_loop(env, exchange):
    idp, api = exchange
    async with running(env) as gw:
        clock = FakeTime(gw.gateway)
        await gw.client.get("/x")
        clock.advance(30)
        api.accept = lambda token: False
        response = await gw.client.get("/x")
    assert response.status_code == 502 and response.json()["error"] == "upstream_unauthorized"
    assert idp.count == 2 and api.count == 3  # 1 appel réussi, puis 401, renouvellement, 401


async def test_many_simultaneous_401s_cause_a_single_renewal(env, exchange):
    idp, api = exchange
    async with running(env) as gw:
        clock = FakeTime(gw.gateway)
        await gw.client.get("/x")
        clock.advance(30)
        api.accept = lambda token: token == "tok-2"
        api.delay = idp.delay = 0.05  # les 20 requêtes partent toutes avec tok-1, et reçoivent 401
        responses = await asyncio.gather(*(gw.client.get("/x") for _ in range(20)))
    assert {r.status_code for r in responses} == {200}
    assert idp.count == 2  # la connexion initiale + un seul renouvellement pour les 20
    assert sum(r.headers["authorization"] == "Bearer tok-1" for r in api.requests) == 21


async def test_a_brand_new_token_that_is_refused_is_not_renewed_in_vain(env, exchange):
    idp, api = exchange
    api.accept = lambda token: False  # le problème n'est pas l'expiration
    async with running(env) as gw:
        statuses = [(await gw.client.get("/x")).status_code for _ in range(4)]
    assert statuses == [502] * 4
    assert idp.count == 1 and api.count == 4  # pas de connexion supplémentaire, pas de 2e appel


# ------------------------------------------------------------ pannes du service de jetons


async def test_a_failing_token_service_is_not_hammered(env, exchange, caplog):
    idp, api = exchange
    idp.answer = lambda: httpx.Response(500, text="boom")
    async with running(env) as gw:
        clock = FakeTime(gw.gateway)
        first = await gw.client.get("/x")
        second = await gw.client.get("/x")
        assert (first.status_code, second.status_code) == (502, 502)
        assert first.json()["error"] == "auth_failed" and idp.count == 1  # pause de 5 s
        clock.advance(6)
        assert (await gw.client.get("/x")).status_code == 502 and idp.count == 2
        idp.answer = None  # le service revient
        clock.advance(6)
        assert (await gw.client.get("/x")).status_code == 200 and idp.count == 3
    assert api.count == 1  # l'API amont n'est jamais appelée sans jeton
    body = first.text
    assert "idp.test" not in body and "HTTP 500" not in body  # le client n'apprend rien
    assert any("HTTP 500" in getattr(r, "reason", "") for r in caplog.records)


async def test_fifty_requests_during_an_outage_still_make_a_single_call(env, exchange):
    idp, _ = exchange
    idp.delay = 0.05
    idp.answer = lambda: httpx.Response(503)
    async with running(env) as gw:
        responses = await asyncio.gather(*(gw.client.get("/x") for _ in range(50)))
    assert {r.status_code for r in responses} == {502} and idp.count == 1


async def test_refused_credentials_pause_for_a_minute_unless_the_secret_is_fixed(env, exchange):
    idp, _ = exchange
    idp.answer = lambda: httpx.Response(401, json={"error": "bad credentials"})
    async with running(env) as gw:
        clock = FakeTime(gw.gateway)
        assert (await gw.client.get("/x")).status_code == 502 and idp.count == 1
        clock.advance(30)
        assert (await gw.client.get("/x")).status_code == 502 and idp.count == 1  # pause 60 s
        env.secret("IDP_PASS", "corrected-password")  # corriger le secret lève la pause
        idp.answer = None
        assert (await gw.client.get("/x")).status_code == 200 and idp.count == 2
    assert json.loads(idp.requests[-1].content)["password"] == "corrected-password"


async def test_the_pause_ends_after_a_minute_for_refused_credentials(env, exchange):
    idp, _ = exchange
    idp.answer = lambda: httpx.Response(403)
    async with running(env) as gw:
        clock = FakeTime(gw.gateway)
        await gw.client.get("/x")
        clock.advance(59)
        await gw.client.get("/x")
        assert idp.count == 1
        clock.advance(2)
        await gw.client.get("/x")
    assert idp.count == 2


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (lambda: httpx.ReadTimeout("slow"), "n'a pas répondu à temps"),
        (lambda: httpx.ConnectError("down"), "injoignable"),
        (lambda: httpx.Response(200, text="<html>login</html>"), "illisible"),
        (
            lambda: httpx.Response(200, json={"other": "x"}),
            "introuvable à l'emplacement 'access_token'",
        ),
        (lambda: httpx.Response(200, json={"access_token": True}), "introuvable"),
        (lambda: httpx.Response(200, json={"access_token": "  "}), "vide, trop long ou mal formé"),
        (lambda: httpx.Response(200, json={"access_token": "a\nb"}), "mal formé"),
        (lambda: httpx.Response(200, json={"access_token": "x" * 20000}), "trop long"),
        (lambda: httpx.Response(302, headers={"Location": "https://evil.test"}), "HTTP 302"),
    ],
)
async def test_every_token_service_failure_is_a_clear_log_and_a_generic_502(
    env, exchange, caplog, answer, reason
):
    idp, api = exchange
    idp.answer = answer
    caplog.set_level(logging.INFO)
    async with running(env) as gw:
        response = await gw.client.get("/x")
    assert response.status_code == 502 and response.json()["error"] == "auth_failed"
    assert "Transmettez le request_id" in response.json()["message"]
    assert api.count == 0
    failure = next(r for r in caplog.records if r.getMessage() == "échec d'obtention du jeton")
    assert reason in failure.reason and failure.auth == "idp"
    access = next(r for r in caplog.records if r.getMessage() == "request")
    assert access.error == "auth_failed" and reason in access.auth_reason


async def test_a_missing_login_secret_is_an_explicit_500_and_nothing_is_called(env, exchange):
    idp, api = exchange
    (env.secrets / "IDP_PASS").unlink()
    async with running(env) as gw:
        response = await gw.client.get("/x")
        health = (await gw.client.get("/health")).json()
    assert response.status_code == 500 and response.json()["error"] == "misconfigured"
    assert "IDP_PASS" not in response.text and idp.count == 0 and api.count == 0
    assert health["status"] == "degraded" and health["routes"]["degraded"] == 1


# ------------------------------------------------- rechargement à chaud et secrets tournés


async def test_modifying_the_provider_file_makes_it_forget_its_token(env, exchange):
    idp, api = exchange
    async with running(env) as gw:
        await gw.client.get("/x")
        await gw.gateway.reload()  # rien n'a changé : le jeton reste
        await gw.client.get("/x")
        assert idp.count == 1
        env.auth("idp", **{**EXCHANGE, "description": "modifié"})
        await gw.gateway.reload()
        await gw.client.get("/x")
    assert idp.count == 2
    assert api.requests[-1].headers["authorization"] == "Bearer tok-2"


async def test_a_provider_edit_that_breaks_it_keeps_the_previous_one_and_its_token(env, exchange):
    idp, _ = exchange
    async with running(env) as gw:
        await gw.client.get("/x")
        env.raw("auth/idp.json", '{"name": "idp", "type": "token_exchange"}')
        await gw.gateway.reload()
        assert (await gw.client.get("/x")).status_code == 200
        health = (await gw.client.get("/health")).json()
    assert idp.count == 1
    assert health["status"] == "degraded" and health["auth"] == {
        "loaded": 1,
        "errors": 1,
        "failing": 0,
    }


async def test_deleting_the_provider_closes_the_routes_that_used_it(env, exchange):
    async with running(env) as gw:
        assert (await gw.client.get("/x")).status_code == 200
        (env.config / "auth" / "idp.json").unlink()
        await gw.gateway.reload()
        assert (await gw.client.get("/x")).status_code == 401  # la route n'existe plus
        errors = gw.gateway.config.snapshot.errors
    assert errors[0].file == "routes/x.json" and "inconnu ou refusé" in errors[0].message


async def test_a_rotated_login_secret_triggers_a_new_login(env, exchange):
    idp, _ = exchange
    async with running(env) as gw:
        await gw.client.get("/x")
        env.secret("IDP_PASS", "rotated-password")
        await gw.client.get("/x")
        await gw.client.get("/x")
    assert idp.count == 2
    assert json.loads(idp.requests[1].content)["password"] == "rotated-password"


async def test_a_secret_that_is_briefly_missing_does_not_break_a_valid_token(env, exchange):
    idp, _ = exchange
    async with running(env) as gw:
        await gw.client.get("/x")
        (env.secrets / "IDP_PASS").unlink()  # le fichier est en cours de remplacement
        assert (await gw.client.get("/x")).status_code == 200
    assert idp.count == 1


async def test_the_real_file_watcher_applies_a_provider_edit(env, exchange):
    idp, _ = exchange
    async with running(env, watch=True, reload_debounce_ms=100) as gw:
        await gw.client.get("/x")
        env.auth("idp", **{**EXCHANGE, "description": "modifié sur le disque"})
        deadline = time.monotonic() + 10
        while idp.count < 2:
            assert time.monotonic() < deadline, "le nouveau fichier n'a pas été pris en compte"
            await gw.client.get("/x")
            await asyncio.sleep(0.1)
    assert idp.count == 2


async def test_a_request_during_a_provider_swap_gets_a_retryable_503(env, exchange):
    async with running(env) as gw:
        gw.gateway.auth.update({})  # simule le court instant avant que le fournisseur arrive
        response = await gw.client.get("/x")
    assert response.status_code == 503 and response.headers["retry-after"] == "1"
    assert response.json()["error"] == "auth_unavailable"


# ------------------------------------------------------------- aucune fuite, nulle part


async def test_tokens_and_login_secrets_never_appear_in_logs_responses_or_status(
    env, exchange, caplog
):
    caplog.set_level(logging.INFO)
    env.route("x", path="/x", upstream="https://up.test/x", auth="idp", debug=True)
    env.auth("idp", **{**EXCHANGE, "debug": True})
    async with running(env) as gw:
        response = await gw.client.get("/x")
        await gw.client.get("/x")
        status = json.dumps(gw.gateway.auth.status())
        health = (await gw.client.get("/health")).text
    everything = logged(caplog) + response.text + str(response.headers) + status + health
    for secret in ("tok-1", USER, PASSWORD):
        assert secret not in everything
    assert "debug : demande de jeton" in everything and "debug : appel amont" in everything
    assert "authorization: ***" in everything.lower()  # le curl de debug masque l'en-tête


async def test_a_token_injected_in_the_url_is_masked_even_when_url_encoded(env, upstream, caplog):
    caplog.set_level(logging.INFO)
    env.secret("K", "a/b+c=d?e")
    env.auth("key", type="api_key", key="${secret:K}", inject={"query_param": "k"})
    env.route("x", path="/x", upstream="https://up.test/x", auth="key", debug=True)
    upstream.get(url__regex=r"https://up\.test/x.*").respond(json={})
    async with running(env) as gw:
        await gw.client.get("/x")
    text = logged(caplog)
    assert "debug : appel amont" in text
    assert "a/b+c=d?e" not in text and "a%2Fb%2Bc%3Dd%3Fe" not in text


async def test_an_exchanged_token_in_the_url_is_hidden_by_the_masker_alone(env, upstream, caplog):
    caplog.set_level(logging.INFO)
    env.secret("IDP_USER", USER)
    env.secret("IDP_PASS", PASSWORD)
    env.auth("idp", **{**EXCHANGE, "inject": {"query_param": "k"}})  # `k` : nom non sensible
    env.route("x", path="/x", upstream="https://up.test/x", auth="idp", debug=True)
    upstream.post("https://idp.test/login").respond(json={"access_token": "t0k/en+9=z"})
    call = upstream.get(url__regex=r"https://up\.test/x.*").respond(json={})
    async with running(env) as gw:
        assert (await gw.client.get("/x")).status_code == 200
    assert call.calls.last.request.url.params["k"] == "t0k/en+9=z"
    text = logged(caplog)
    assert "debug : appel amont" in text
    assert "t0k/en+9=z" not in text and "t0k%2Fen%2B9%3Dz" not in text


async def test_provider_status_describes_the_token_without_revealing_it(env, exchange):
    async with running(env) as gw:
        provider = gw.gateway.auth.get("idp")
        before = provider.status()
        FakeTime(gw.gateway)
        await gw.client.get("/x")
        after = provider.status()
        credential = await provider.credential()
    assert before["token_present"] is False and before["refreshes"] == 0
    assert (
        after["token_present"] is True and after["refreshes"] == 1 and after["last_error"] is None
    )
    assert after["expires_at"].endswith("Z") and after["last_refresh"].endswith("Z")
    assert "tok-1" not in json.dumps(after) and "tok-1" not in repr(credential)
    assert masker.mask("Bearer tok-1") == "Bearer ***"  # connu du masque dès qu'il est obtenu


async def test_the_access_log_names_the_provider(env, exchange, caplog):
    caplog.set_level(logging.INFO)
    async with running(env) as gw:
        await gw.client.get("/x")
    access = next(r for r in caplog.records if r.getMessage() == "request")
    assert access.auth == "idp" and access.route == "x" and access.status == 200
