import pytest

from apigw.config import ConfigManager


def load(env):
    return ConfigManager(env.config).reload()


def test_references_are_accepted_and_recorded_without_values(env):
    env.route(
        "x",
        upstream="https://up.test/x?key=${secret:API_KEY}",
        headers={"Authorization": "Bearer ${secret:GH_TOKEN}", "X-Api-Key": "${secret:API_KEY}"},
        upstream_body={"user": "${secret:USER}", "password": "${secret:PASS}"},
    )
    snapshot = load(env)
    assert snapshot.errors == ()
    route = next(iter(snapshot.routes))
    assert route.secrets == {"API_KEY", "GH_TOKEN", "USER", "PASS"}
    # La définition affichée par l'administration garde la référence, jamais la valeur.
    assert route.definition["headers"]["Authorization"] == "Bearer ${secret:GH_TOKEN}"


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        (
            {"headers": {"Authorization": "Bearer ghp_abcdef"}},
            "'Authorization' ressemble à un secret",
        ),
        ({"headers": {"X-API-Key": "abc123"}}, "'X-API-Key' ressemble à un secret"),
        ({"headers": {"X-Rundeck-Auth-Token": "abc"}}, "ressemble à un secret"),
        ({"headers": {"Cookie": "session=abc"}}, "ressemble à un secret"),
        ({"upstream": "https://up.test/x?api_key=abc"}, "'api_key' ressemble à un secret"),
        ({"upstream": "https://up.test/x?access_token=abc"}, "ressemble à un secret"),
        ({"upstream_body": {"password": "hunter2"}}, "upstream_body.password ressemble"),
        ({"upstream_body": {"auth": {"clientSecret": "abc"}}}, "upstream_body.auth.clientSecret"),
        ({"upstream_body": [{"api_key": "abc"}]}, "upstream_body[0].api_key"),
    ],
)
def test_secrets_written_in_clear_are_refused(env, fields, expected):
    env.route("x", **fields)
    snapshot = load(env)
    assert len(snapshot.routes) == 0
    message = snapshot.errors[0].message
    assert expected in message
    assert "${secret:NOM}" in message  # dit comment corriger
    for value in ("ghp_abcdef", "abc123", "hunter2", "session=abc"):
        assert value not in message


@pytest.mark.parametrize(
    "fields",
    [
        {"headers": {"Accept": "application/json", "X-GitHub-Api-Version": "2022-11-28"}},
        {"headers": {"X-Author": "alice", "X-Org": "acme"}},
        {"upstream": "https://up.test/x?per_page=100&sort=name"},
        {"upstream_body": {"token_type": "bearer", "keyword": "x", "name": "n"}},
        {"upstream_body": {"key": "primary"}},  # `key` seul n'est pas suspect dans un corps
    ],
)
def test_ordinary_values_are_not_mistaken_for_secrets(env, fields):
    env.route("x", **fields)
    assert load(env).errors == ()


@pytest.mark.parametrize(
    "value",
    ["${secret:bad-name}", "${secret:}", "${secret:A", "${secret:A}${secret:b c}"],
)
def test_malformed_references_are_refused_rather_than_sent_as_text(env, value):
    env.route("x", headers={"X-Thing": value})
    assert "référence de secret invalide" in load(env).errors[0].message


def test_secret_in_the_host_is_refused(env):
    env.route("x", upstream="https://${secret:HOST}/x")
    assert "ni paramètre ni secret" in load(env).errors[0].message


def test_headers_a_route_may_define_include_x_api_key_but_not_protocol_headers(env):
    env.route("ok", path="/ok", headers={"X-API-Key": "${secret:K}", "Cookie": "${secret:C}"})
    env.route("ko", path="/ko", headers={"Content-Length": "5"})
    snapshot = load(env)
    assert [r.id for r in snapshot.routes] == ["ok"]
    assert "ne peut pas être défini" in snapshot.errors[0].message


def test_missing_secrets_are_logged_once_per_route_and_the_route_stays_loaded(env, caplog):
    from apigw.secrets import EnvSecrets, FileSecrets, SecretResolver

    resolver = SecretResolver([FileSecrets(env.secrets), EnvSecrets({})])
    env.route("x", headers={"Authorization": "Bearer ${secret:GH_TOKEN}"})
    manager = ConfigManager(env.config, resolver)
    snapshot = manager.reload()
    assert [r.id for r in snapshot.routes] == ["x"]
    assert manager.missing_secrets(next(iter(snapshot.routes))) == ["GH_TOKEN"]
    records = [r for r in caplog.records if r.getMessage() == "secret introuvable pour une route"]
    assert len(records) == 1 and records[0].secret == "GH_TOKEN" and records[0].route == "x"

    caplog.clear()
    manager.reload()
    assert not [
        r for r in caplog.records if "secret introuvable" in r.getMessage()
    ]  # pas de répétition

    env.secret("GH_TOKEN", "now-available")
    manager.reload()
    assert manager.missing_secrets(next(iter(manager.snapshot.routes))) == []
