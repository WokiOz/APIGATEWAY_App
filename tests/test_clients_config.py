"""``config/clients/*.json`` : un fichier = un consommateur, sa clé (un secret) et ses chemins."""

import json
import logging

import pytest
from helpers import logged, running

from apigw.__main__ import check
from apigw.config import ConfigManager
from apigw.loaders import ConfigError, parse_client

KEY = "${secret:CLIENT_RUNDECK_KEY}"


def doc(**fields):
    base = {"name": "rundeck", "key": KEY, "routes": ["/github/*", "/rundeck/*"]}
    return {k: v for k, v in {**base, **fields}.items() if v is not None}


def parse(raw) -> object:
    text = raw if isinstance(raw, str) else json.dumps(raw)
    return parse_client(text.encode(), "clients/rundeck.json")


def refused(raw) -> str:
    with pytest.raises(ConfigError) as caught:
        parse(raw)
    return str(caught.value)


# ----------------------------------------------------------------------------- un fichier valide


def test_the_example_of_the_spec_is_valid():
    client = parse(doc())
    assert client.name == "rundeck"
    assert client.key_secret == "CLIENT_RUNDECK_KEY"
    assert client.secrets == {"CLIENT_RUNDECK_KEY"}
    assert client.routes == ("/github/*", "/rundeck/*")
    assert client.description == ""
    assert client.file == "clients/rundeck.json"


def test_a_description_and_a_schema_annotation_are_accepted():
    client = parse(doc(description="Jobs Rundeck", **{"$schema": "../schemas/client.json"}))
    assert client.description == "Jobs Rundeck"


def test_the_client_knows_which_paths_it_may_call():
    client = parse(doc(routes=["/github/*", "/rundeck/projects/prod/*", "/status"]))
    assert client.allows("/github/orgs/acme/repos")
    assert client.allows("/rundeck/projects/prod/jobs")
    assert client.allows("/status")
    assert not client.allows("/rundeck/projects/dev/jobs")
    assert not client.allows("/status/x")
    assert not client.allows("/other")


@pytest.mark.parametrize("name", ["a", "Rundeck-1", "ci_bot", "x" * 64, "9lives"])
def test_valid_names(name):
    assert parse(doc(name=name)).name == name


@pytest.mark.parametrize(
    "name",
    ["", "_admin", "-x", "a b", "a/b", "a.b", "é", "x" * 65, "a\n", "../x"],
)
def test_invalid_names(name):
    assert "/name" in refused(doc(name=name))


# ---------------------------------------------------------------------------------- la clé


@pytest.mark.parametrize(
    "key",
    [
        "0123456789abcdef0123456789abcdef",  # la clé en clair
        "Bearer ${secret:X}",
        "${secret:X} ",
        "x${secret:X}",
        "${secret:}",
        "${secret:a-b}",
        "${secret:" + "A" * 65 + "}",
        "$secret:X",
        "",
    ],
)
def test_the_key_can_only_be_a_secret_reference(key):
    message = refused(doc(key=key))
    assert "/key" in message
    assert "${secret:NOM}" in message
    if key:  # le message ne cite jamais la valeur
        assert key not in message


def test_a_literal_key_is_never_echoed_in_the_error():
    literal = "sk-live-9f8a7b6c5d4e3f2a1b0c"
    message = refused(doc(key=literal))
    assert literal not in message


def test_the_key_is_required():
    assert "champ requis manquant : key" in refused(doc(key=None))


# --------------------------------------------------------------------------------- les chemins


@pytest.mark.parametrize(
    "routes",
    [
        ["/github/*"],
        ["/github/*", "/rundeck/*"],
        ["/*"],
        ["/github/orgs/acme/repos"],
        ["/github/*/repos"],
        ["/a.b_c~d/*", "/users/octo@cat/*", "/x:y,z=w/*", "/a+b/*"],
        ["/*/export"],
        ["/**"],
        ["/" + "a" * 199],
        [f"/p{i}/*" for i in range(100)],
    ],
)
def test_valid_route_patterns(routes):
    assert list(parse(doc(routes=routes)).routes) == routes


@pytest.mark.parametrize(
    "routes",
    [
        [],
        "/github/*",
        None,
        [""],
        ["github/*"],  # doit commencer par /
        ["/"],
        ["/github/"],  # pas de / final
        ["/github//x"],
        ["//x"],
        ["/github/./x"],
        ["/github/../x"],
        ["/.."],
        ["/github/x y"],
        ["/github/x?a=1"],
        ["/github/x#frag"],
        ["/github/%2e%2e/x"],
        ["/github/{org}/repos"],  # ce n'est pas un modèle de route : * suffit
        ["/githüb/*"],
        ["/github/*\n"],
        ["/github/\\x"],
        ["/" + "a" * 200],
        ["/github/*", "/github/*"],  # doublon
        [f"/p{i}/*" for i in range(101)],
        [1],
        [["/github/*"]],
    ],
)
def test_invalid_route_patterns(routes):
    message = refused(doc(routes=routes))
    assert "routes" in message


def test_the_routes_are_required():
    assert "champ requis manquant : routes" in refused(doc(routes=None))


def test_too_many_wildcards_in_a_pattern_are_refused():
    assert parse(doc(routes=["/" + "*/" * 7 + "*"]))  # 8 étoiles : la limite
    assert "au plus 8 *" in refused(doc(routes=["/" + "*/" * 8 + "*"]))


def test_dot_segments_next_to_a_wildcard_are_still_refused():
    assert "ni '.' ni '..'" in refused(doc(routes=["/a/*/../b"]))


# ------------------------------------------------------------------------------ champs inconnus


@pytest.mark.parametrize("field", ["public", "methods", "token", "keys", "secret", "admin"])
def test_unknown_fields_are_refused(field):
    message = refused(doc(**{field: True}))
    assert f"champ inconnu ou non supporté : {field}" in message


def test_the_root_must_be_an_object():
    assert "un objet JSON est attendu" in refused("[]")
    assert "JSON invalide" in refused("{")


# ---------------------------------------------------------------- chargement et rechargement


def load(env, **options):
    manager = ConfigManager(env.config, **options)
    return manager, manager.reload()


def test_clients_are_loaded_from_the_clients_folder(env):
    env.route("a")
    env.client("rundeck", ["/github/*"])
    env.client("ci", ["/a"], description="CI")
    env.raw("clients/team/deep.json", json.dumps(doc(name="deep", key="${secret:DEEP}")))
    _, snapshot = load(env)
    assert sorted(snapshot.clients) == ["ci", "deep", "rundeck"]
    assert snapshot.clients["ci"].description == "CI"
    assert snapshot.errors == ()


def test_the_clients_folder_is_optional(env):
    env.route("a")
    _, snapshot = load(env)
    assert snapshot.clients == {}
    assert snapshot.errors == ()


def test_hidden_files_and_other_extensions_are_ignored(env):
    env.route("a")
    env.client("ci")
    env.raw("clients/.hidden.json", "{")
    env.raw("clients/notes.txt", "not json")
    env.raw("clients/.git/x.json", "{")
    _, snapshot = load(env)
    assert list(snapshot.clients) == ["ci"]
    assert snapshot.errors == ()


def test_an_invalid_client_is_refused_without_touching_the_others(env, caplog):
    env.route("a")
    env.client("good")
    env.raw("clients/bad.json", json.dumps(doc(name="bad", key="not-a-reference-0123456789")))
    caplog.set_level(logging.INFO)
    _, snapshot = load(env)
    assert list(snapshot.clients) == ["good"]
    assert [e.file for e in snapshot.errors] == ["clients/bad.json"]
    assert "/key" in snapshot.errors[0].message
    text = logged(caplog)
    assert "consommateur refusé" in text
    assert "not-a-reference-0123456789" not in text


def test_the_last_valid_version_stays_in_service(env):
    env.route("a")
    env.client("rundeck", ["/github/*"])
    manager, snapshot = load(env)
    assert snapshot.clients["rundeck"].routes == ("/github/*",)
    env.raw("clients/rundeck.json", "{")
    snapshot = manager.reload()
    assert snapshot.clients["rundeck"].routes == ("/github/*",)  # inchangé
    (error,) = snapshot.errors
    assert error.file == "clients/rundeck.json"
    assert error.kept_previous


def test_modifying_adding_and_removing_a_client_is_picked_up(env):
    env.route("a")
    env.client("rundeck", ["/github/*"])
    manager, _ = load(env)
    env.client("rundeck", ["/github/*", "/rundeck/*"])
    env.client("ci", ["/a"])
    snapshot = manager.reload()
    assert snapshot.clients["rundeck"].routes == ("/github/*", "/rundeck/*")
    assert sorted(snapshot.clients) == ["ci", "rundeck"]
    (env.config / "clients" / "ci.json").unlink()
    snapshot = manager.reload()
    assert list(snapshot.clients) == ["rundeck"]


def test_two_clients_cannot_share_a_name(env):
    env.route("a")
    env.client("rundeck", ["/a"])
    env.raw("clients/zz-copy.json", json.dumps(doc(name="rundeck", key="${secret:OTHER}")))
    _, snapshot = load(env)
    assert snapshot.clients["rundeck"].file == "clients/rundeck.json"  # le premier fichier gagne
    (error,) = snapshot.errors
    assert error.file == "clients/zz-copy.json"
    assert "'rundeck' existe déjà (clients/rundeck.json)" in error.message


def test_two_clients_cannot_share_a_key(env):
    env.route("a")
    env.client("first", ["/a"], secret="SHARED_KEY")
    env.client("second", ["/a"], secret="SHARED_KEY")
    _, snapshot = load(env)
    assert list(snapshot.clients) == ["first"]
    (error,) = snapshot.errors
    assert error.file == "clients/second.json"
    assert "${secret:SHARED_KEY}" in error.message
    assert "'first'" in error.message


def test_a_refused_duplicate_comes_back_when_the_conflict_is_removed(env):
    env.route("a")
    env.client("first", ["/a"], secret="SHARED_KEY")
    env.client("second", ["/a"], secret="SHARED_KEY")
    manager, _ = load(env)
    env.client("second", ["/a"], secret="OTHER_KEY")
    snapshot = manager.reload()
    assert sorted(snapshot.clients) == ["first", "second"]
    assert snapshot.errors == ()


def test_the_configuration_log_counts_and_names_the_clients(env, caplog):
    env.route("a")
    env.client("ci")
    caplog.set_level(logging.INFO)
    manager, _ = load(env)
    loaded = next(r for r in caplog.records if r.getMessage() == "configuration chargée")
    assert loaded.clients == 1 and loaded.added == ["a", "client:ci"]
    env.client("ci", ["/a"])
    (env.config / "clients" / "ci.json").unlink()
    caplog.clear()
    manager.reload()
    assert next(r for r in caplog.records if r.getMessage() == "configuration chargée").removed == [
        "client:ci"
    ]


def test_a_client_named_like_a_route_or_a_provider_does_not_conflict(env):
    env.route("rundeck")
    env.auth("rundeck", type="bearer", token="${secret:T}")
    env.client("rundeck", ["/rundeck"])
    _, snapshot = load(env)
    assert snapshot.errors == ()
    assert list(snapshot.clients) == ["rundeck"]


# ------------------------------------------------------------------------ la commande `check`


def test_check_counts_the_clients(env, capsys):
    env.route("a")
    env.client("ci")
    assert check(env.config) == 0
    assert capsys.readouterr().out.strip() == (
        "1 route(s), 0 fournisseur(s) d'authentification, 1 consommateur(s) et "
        "0 schéma(s) valides, 0 erreur(s)"
    )


def test_check_fails_on_an_invalid_client_and_never_prints_the_key(env, capsys):
    env.route("a")
    env.raw("clients/bad.json", json.dumps(doc(key="literal-key-0123456789abcdef")))
    assert check(env.config) == 1
    captured = capsys.readouterr()
    assert "ERREUR clients/bad.json" in captured.err
    assert "literal-key-0123456789abcdef" not in captured.err + captured.out


def test_check_does_not_need_the_secrets(env, capsys):
    env.route("a")
    env.client("ci", key=False)  # le secret n'existe pas : la CI du dépôt de config n'en a pas
    assert check(env.config) == 0


# ------------------------------------------------------------ /health et rechargement à chaud


@pytest.mark.anyio
async def test_health_counts_the_clients_and_their_errors(env):
    env.route("a")
    env.client("good")
    env.raw("clients/bad.json", "{")
    async with running(env) as gw:
        body = (await gw.client.get("/health")).json()
    assert body["clients"] == {"loaded": 1, "errors": 1, "degraded": 0}
    assert body["routes"]["errors"] == 0  # l'erreur du client n'est pas comptée comme une route
    assert body["status"] == "degraded"


@pytest.mark.anyio
async def test_a_client_added_while_running_is_usable_without_restart(env):
    env.route("a", public=False)
    async with running(env) as gw:
        assert (await gw.client.get("/a")).status_code == 401
        key = env.client("rundeck", ["/a"])
        await gw.gateway.reload()
        assert (await gw.client.get("/a", headers={"X-API-Key": key})).status_code in {200, 502}
        (env.config / "clients" / "rundeck.json").unlink()
        await gw.gateway.reload()
        assert (await gw.client.get("/a", headers={"X-API-Key": key})).status_code == 401
