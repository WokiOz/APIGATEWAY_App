import logging

import pytest

from apigw.__main__ import main
from apigw.config import ConfigManager

VALID = '{"path": "/ok", "upstream": "https://up.test/ok", "public": true}'


def load(env):
    return ConfigManager(env.config).reload()


def test_valid_route_is_loaded_with_defaults(env):
    env.route("github/repos", path="/gh/{org}", upstream="https://up.test/{org}", public=None)
    snapshot = load(env)
    route = next(iter(snapshot.routes))
    assert snapshot.errors == ()
    assert route.id == "github/repos"
    assert route.methods == ("GET",)
    assert route.timeout == 30
    assert route.public is False  # fermé par défaut
    assert route.verify_ssl is True


def test_invalid_file_is_refused_without_breaking_the_others(env, caplog):
    env.route("good")
    env.raw("routes/bad.json", "{ not json")
    snapshot = load(env)
    assert [r.id for r in snapshot.routes] == ["good"]
    assert len(snapshot.errors) == 1
    assert snapshot.errors[0].file == "routes/bad.json"
    assert "JSON invalide" in snapshot.errors[0].message
    assert any(
        r.getMessage() == "route refusée" and r.file == "routes/bad.json" for r in caplog.records
    )


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"cache_ttll": 60}, "champ inconnu ou non supporté : cache_ttll"),
        ({"methods": ["FETCH"]}, "valeur non autorisée"),
        ({"timeout": "vite"}, "type incorrect (attendu : number)"),
        ({"timeout": 0}, "/timeout"),
        ({"timeout": 9999}, "valeur trop grande (maximum : 300)"),
        ({"methods": []}, "liste trop courte (au moins 1 élément(s))"),
        ({"methods": ["GET", "GET"]}, "la liste contient des doublons"),
        ({"path": "github"}, "chemin commençant par /"),
        ({"path": "/a/"}, "chemin commençant par /"),
        ({"upstream": "ftp://x"}, "URL de l'API amont"),
        ({"headers": {"X": "a\nb"}}, "saut de ligne"),
    ],
)
def test_schema_errors_are_clear_and_never_quote_values(env, fields, expected):
    env.route("x", **fields)
    message = load(env).errors[0].message
    assert expected in message
    assert "vite" not in message and "ftp" not in message


def test_missing_required_field(env):
    env.raw("routes/x.json", '{"path": "/x"}')
    assert "`upstream` (API amont) ou `local_file` (fichier déposé)" in load(env).errors[0].message


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"path": "/health"}, "réservé"),
        ({"path": "/_admin/routes"}, "réservé"),
        ({"path": "/a/../b"}, "'..'"),
        ({"path": "/a/{x}/{x}"}, "répété"),
        ({"upstream": "https://up.test/{unknown}"}, "{unknown}"),
        ({"path": "/a/{h}", "upstream": "https://{h}.test/x"}, "hôte"),
        ({"upstream": "https://user:pw@up.test/x"}, "identifiants"),
        ({"forward_headers": ["Authorization"]}, "jamais transmis"),
        ({"forward_headers": ["x-api-key"]}, "jamais transmis"),
        ({"headers": {"Host": "evil.test"}}, "ne peut pas être défini"),
    ],
)
def test_semantic_checks(env, fields, expected):
    env.route("x", **fields)
    snapshot = load(env)
    assert len(snapshot.routes) == 0
    assert expected in snapshot.errors[0].message


def test_second_route_with_same_path_and_method_is_refused(env):
    env.route("a", path="/same")
    env.route("b", path="/same")
    snapshot = load(env)
    assert [r.id for r in snapshot.routes] == ["a"]
    assert snapshot.errors[0].file == "routes/b.json"
    assert "conflit" in snapshot.errors[0].message


def test_same_path_with_different_methods_is_allowed(env):
    env.route("read", path="/same", methods=["GET"])
    env.route("write", path="/same", methods=["POST"])
    table = load(env).routes
    assert table.match("GET", "/same").route.id == "read"
    assert table.match("POST", "/same").route.id == "write"
    assert table.match("DELETE", "/same").allowed == {"GET", "POST"}


def test_literal_segment_beats_parameter(env):
    env.route("a-param", path="/a/{x}", upstream="https://up.test/{x}")
    env.route("b-literal", path="/a/special")
    table = load(env).routes
    assert table.match("GET", "/a/special").route.id == "b-literal"
    assert table.match("GET", "/a/other").route.id == "a-param"
    assert table.match("GET", "/a/x/y").route is None


def test_hot_reload_add_update_remove(env):
    manager = ConfigManager(env.config)
    assert len(manager.reload().routes) == 0

    path = env.route("x", upstream="https://up.test/v1")
    assert next(iter(manager.reload().routes)).upstream == "https://up.test/v1"

    env.route("x", upstream="https://up.test/v2")
    assert next(iter(manager.reload().routes)).upstream == "https://up.test/v2"

    path.unlink()
    assert len(manager.reload().routes) == 0


def test_invalid_edit_keeps_the_previous_valid_version(env):
    manager = ConfigManager(env.config)
    env.route("x", upstream="https://up.test/v1")
    manager.reload()

    env.raw("routes/x.json", "{ broken")
    snapshot = manager.reload()
    assert next(iter(snapshot.routes)).upstream == "https://up.test/v1"
    assert snapshot.errors[0].kept_previous is True

    env.route("x", upstream="https://up.test/v3")
    snapshot = manager.reload()
    assert snapshot.errors == ()
    assert next(iter(snapshot.routes)).upstream == "https://up.test/v3"


def test_reverting_to_the_valid_content_clears_the_error(env):
    manager = ConfigManager(env.config)
    env.raw("routes/x.json", VALID)
    manager.reload()
    env.raw("routes/x.json", "{ broken")
    assert manager.reload().errors
    env.raw("routes/x.json", VALID)
    assert manager.reload().errors == ()


def test_hidden_and_temporary_files_are_ignored(env):
    env.raw("routes/.hidden.json", VALID)
    env.raw("routes/sub/.also-hidden.json", VALID)
    env.raw("routes/.git/config.json", VALID)
    env.raw("routes/pending.json.tmp", VALID)
    env.raw("routes/notes.txt", "pas du json")
    snapshot = load(env)
    assert len(snapshot.routes) == 0 and snapshot.errors == ()


def test_an_unchanged_invalid_file_is_not_reported_again(env, caplog):
    manager = ConfigManager(env.config)
    env.raw("routes/bad.json", "{")
    manager.reload()
    caplog.clear()
    manager.reload()
    assert not [r for r in caplog.records if r.getMessage() == "route refusée"]


def test_disabled_tls_verification_is_warned(env, caplog):
    env.route("x", verify_ssl=False)
    load(env)
    assert any("verify_ssl désactivé" in r.getMessage() for r in caplog.records)


def test_missing_routes_directory(tmp_path):
    manager = ConfigManager(tmp_path / "nope")
    manager.reload()
    assert manager.available is False


def test_check_command(env, capsys):
    env.route("good")
    assert main(["check", str(env.config)]) == 0
    env.raw("routes/bad.json", "{")
    assert main(["check", str(env.config)]) == 1
    assert "routes/bad.json" in capsys.readouterr().err
    assert main(["check", str(env.root / "absent")]) == 2
    assert logging.getLogger().isEnabledFor(logging.CRITICAL)  # check() ne coupe pas les logs
