"""Fournisseurs d'authentification : validation des fichiers et assemblage avec les routes."""

import json
from pathlib import Path

import pytest
from helpers import logged

from apigw import config as config_module
from apigw.config import ConfigManager
from apigw.loaders import BASIC, BEARER, Injection

BEARER_DOC = {"type": "bearer", "token": "${secret:TOK}"}
EXCHANGE_DOC = {
    "type": "token_exchange",
    "token_request": {
        "url": "https://idp.test/login",
        "body": {"username": "${secret:IDP_USER}", "password": "${secret:IDP_PASS}"},
    },
    "token_path": "access_token",
}


def load(env):
    return ConfigManager(env.config).reload()


def test_every_provider_type_loads_with_its_default_injection(env):
    env.auth("tok", **BEARER_DOC)
    env.auth("svc", type="basic", username="svc", password="${secret:PASS}")
    env.auth("key", type="api_key", key="${secret:K}", inject={"header": "X-API-Key"})
    env.auth("qs", type="api_key", key="${secret:K}", inject={"query_param": "key"})
    env.auth("idp", **EXCHANGE_DOC)
    snapshot = load(env)
    assert snapshot.errors == ()
    assert set(snapshot.auth) == {"tok", "svc", "key", "qs", "idp"}
    assert snapshot.auth["tok"].injection == BEARER
    assert snapshot.auth["svc"].injection == BASIC
    assert snapshot.auth["idp"].injection == BEARER
    assert snapshot.auth["key"].injection == Injection("header", "X-API-Key", "{token}")
    assert snapshot.auth["qs"].injection == Injection("query", "key", "{token}")
    assert snapshot.auth["idp"].secrets == {"IDP_USER", "IDP_PASS"}


def test_the_example_config_shipped_with_the_repository_is_valid():
    manager = ConfigManager(Path(__file__).parent.parent / "config")
    snapshot = manager.reload()
    assert snapshot.errors == ()
    assert {"github", "aria"} <= set(snapshot.auth)
    routes = {route.id: route for route in snapshot.routes}
    assert routes["aria/projects"].auth == "aria"
    assert routes["github/org-repos"].auth == "github"


def bad(**changes):
    """Un fournisseur token_exchange valide, modifié. Une valeur None retire le champ."""
    doc = json.loads(json.dumps(EXCHANGE_DOC))
    for key, value in changes.items():
        target, _, leaf = key.rpartition("__")
        holder = doc["token_request"] if target == "tr" else doc
        if value is None:
            holder.pop(leaf, None)
        else:
            holder[leaf] = value
    return doc


@pytest.mark.parametrize(
    ("doc", "expected", "must_not_appear"),
    [
        ({"type": "bearer"}, "champ requis manquant : token", None),
        ({"type": "bearer", "token": "ghp_literal_value"}, "${secret:NOM}", "ghp_literal_value"),
        (
            {**BEARER_DOC, "password": "${secret:P}"},
            "champ inconnu ou non supporté : password",
            None,
        ),
        ({"type": "oauth2"}, "valeur non autorisée", None),
        ({"type": "basic", "username": "svc", "password": "plain-pw"}, "${secret:NOM}", "plain-pw"),
        ({"type": "api_key", "key": "${secret:K}"}, "champ requis manquant : inject", None),
        (
            {
                "type": "api_key",
                "key": "${secret:K}",
                "inject": {"header": "A", "query_param": "b"},
            },
            "où placer le jeton",
            None,
        ),
        ({**BEARER_DOC, "inject": {}}, "où placer le jeton", None),
        (
            {**BEARER_DOC, "inject": {"header": "X", "format": "Bearer"}},
            "doit contenir {token}",
            None,
        ),
        ({**BEARER_DOC, "inject": {"header": "Host"}}, "ne peut pas être défini", None),
        ({**BEARER_DOC, "inject": {"header": "X Y"}}, "nom d'en-tête HTTP invalide", None),
        (bad(token_path=None), "champ requis manquant : token_path", None),
        (bad(token_path="a..b"), "notation pointée", None),
        (bad(default_ttl=5), "/default_ttl", None),
        (bad(tr__url=None), "champ requis manquant : url", None),
        (bad(tr__form={"a": "b"}), "exclusifs", None),
        (bad(tr__method="GET"), "n'a pas de corps", None),
        (bad(tr__method="DELETE"), "valeur non autorisée", None),
        (bad(tr__url="https://idp.test/{tenant}/login"), "{paramètre}", None),
        (bad(tr__url="https://${secret:IDP_HOST}/login"), "ni paramètre ni secret", None),
        (bad(tr__url="https://svc:pw-secret@idp.test/login"), "pas d'identifiants", "pw-secret"),
        (
            bad(tr__body={"username": "svc", "password": "hunter2-literal"}),
            "token_request.body.password ressemble à un secret",
            "hunter2-literal",
        ),
        (
            bad(tr__headers={"X-Api-Key": "abc-literal-123"}),
            "'X-Api-Key' ressemble à un secret",
            "abc-literal-123",
        ),
        (
            bad(tr__url="https://idp.test/login?client_secret=abc-literal-456"),
            "le paramètre 'client_secret' ressemble à un secret",
            "abc-literal-456",
        ),
        (bad(tr__body="${secret:A", tr__x=None), "référence de secret invalide", None),
        ({"name": "a b", **BEARER_DOC}, "nom du fournisseur", None),
    ],
)
def test_invalid_providers_are_refused_with_a_clear_message(env, doc, expected, must_not_appear):
    doc = {"name": "x", **doc} if "name" not in doc else doc
    env.raw("auth/x.json", json.dumps(doc))
    snapshot = load(env)
    assert snapshot.auth == {}
    assert len(snapshot.errors) == 1 and snapshot.errors[0].file == "auth/x.json"
    assert expected in snapshot.errors[0].message
    if must_not_appear:
        assert must_not_appear not in snapshot.errors[0].message


def test_an_invalid_provider_never_disturbs_routes_or_other_providers(env, caplog):
    env.route("ok")
    env.auth("good", **BEARER_DOC)
    env.raw("auth/broken.json", "{ nope")
    snapshot = load(env)
    assert [r.id for r in snapshot.routes] == ["ok"] and set(snapshot.auth) == {"good"}
    assert any(
        r.getMessage() == "fournisseur d'authentification refusé" and r.file == "auth/broken.json"
        for r in caplog.records
    )


def test_two_files_cannot_define_the_same_provider_name(env):
    env.raw("auth/a.json", json.dumps({"name": "dup", **BEARER_DOC}))
    env.raw("auth/b.json", json.dumps({"name": "dup", **BEARER_DOC}))
    snapshot = load(env)
    assert snapshot.auth["dup"].file == "auth/a.json"
    assert [(e.file, "existe déjà" in e.message) for e in snapshot.errors] == [
        ("auth/b.json", True)
    ]


def test_a_route_naming_an_unknown_provider_is_refused_until_it_exists(env):
    env.route("a", auth="ghost")
    env.route("b")
    manager = ConfigManager(env.config)
    snapshot = manager.reload()
    assert [r.id for r in snapshot.routes] == ["b"]
    assert "inconnu ou refusé : 'ghost'" in snapshot.errors[0].message
    env.auth("ghost", **BEARER_DOC)  # le fournisseur arrive : la route devient valide
    snapshot = manager.reload()
    assert [r.id for r in snapshot.routes] == ["a", "b"] and snapshot.errors == ()
    (env.config / "auth" / "ghost.json").unlink()  # il disparaît : la route est de nouveau refusée
    snapshot = manager.reload()
    assert [r.id for r in snapshot.routes] == ["b"] and len(snapshot.errors) == 1


def test_a_route_cannot_set_the_header_that_its_provider_injects(env):
    env.auth("tok", **BEARER_DOC)
    env.auth("qs", type="api_key", key="${secret:K}", inject={"query_param": "key"})
    env.route("clash", auth="tok", headers={"authorization": "Bearer ${secret:OTHER}"})
    env.route("fine", auth="qs", headers={"authorization": "Bearer ${secret:OTHER}"})
    env.route("plain", auth="tok", headers={"Accept": "application/json"})
    snapshot = load(env)
    assert sorted(r.id for r in snapshot.routes) == ["fine", "plain"]
    assert "'Authorization' est déjà posé par le fournisseur 'tok'" in snapshot.errors[0].message


def test_a_provider_turning_invalid_keeps_serving_its_last_valid_version(env):
    env.auth("tok", **BEARER_DOC)
    env.route("a", auth="tok")
    manager = ConfigManager(env.config)
    first = manager.reload().auth["tok"]
    env.raw("auth/tok.json", '{"name": "tok", "type": "bearer"}')
    snapshot = manager.reload()
    assert snapshot.auth["tok"] == first and [r.id for r in snapshot.routes] == ["a"]
    assert snapshot.errors[0].kept_previous is True


def test_editing_a_provider_file_changes_its_digest_even_for_cosmetic_changes(env):
    env.auth("tok", **BEARER_DOC)
    manager = ConfigManager(env.config)
    before = manager.reload().auth["tok"]
    env.raw("auth/tok.json", json.dumps({"name": "tok", **BEARER_DOC}, indent=2))
    after = manager.reload().auth["tok"]
    assert before.digest != after.digest and before != after


def test_missing_provider_secrets_are_reported_once_and_degrade_the_route(env, caplog):
    from apigw.secrets import EnvSecrets, SecretResolver

    env.auth("idp", **EXCHANGE_DOC)
    env.route("a", auth="idp")
    manager = ConfigManager(env.config, SecretResolver([EnvSecrets({})]))
    snapshot = manager.reload()
    manager.reload()
    assert manager.missing_secrets(next(iter(snapshot.routes))) == ["IDP_PASS", "IDP_USER"]
    messages = [r for r in caplog.records if "secret introuvable" in r.getMessage()]
    assert sorted(
        m.secret for m in messages if m.getMessage().endswith("fournisseur d'authentification")
    ) == [
        "IDP_PASS",
        "IDP_USER",
    ]
    assert len(messages) == 2  # une fois chacun, pas à chaque rechargement
    assert "hunter" not in logged(caplog)


def test_an_unexpected_error_in_one_file_cannot_block_the_others(env, monkeypatch, caplog):
    def explode(raw, rel, **options):
        raise RuntimeError("boom: valeur-sensible-123")

    env.route("ok")
    env.auth("tok", **BEARER_DOC)
    monkeypatch.setitem(config_module.PARSERS, "auth", explode)
    snapshot = load(env)
    assert [r.id for r in snapshot.routes] == ["ok"]
    assert snapshot.errors[0].message == "erreur interne en lisant ce fichier (voir les logs)"
    assert "valeur-sensible-123" not in logged(caplog)
    assert any(r.getMessage() == "erreur inattendue en lisant un fichier" for r in caplog.records)
