"""Routes `local_file` et schémas de fichiers : ce que la configuration accepte et refuse, et
comment elle se recharge. Aucun message d'erreur ne cite une valeur du fichier."""

import json
import logging

import pytest

from apigw.__main__ import check
from apigw.config import ConfigManager
from apigw.settings import Settings, SettingsError

SENTINEL = "VALEUR-SENSIBLE-4242"
SCHEMA = {"type": "array", "items": {"type": "object", "required": ["name"]}}


def load(env, **options):
    return ConfigManager(env.config, **options).reload()


def only_route(snapshot):
    (route,) = list(snapshot.routes)
    return route


def refusal(env, **fields) -> str:
    """Le message de refus d'une route `local_file` (la route d'essai porte le nom `x`)."""
    env.file_route("x", fields.pop("local_file", "x.json"), **fields)
    snapshot = load(env)
    assert len(snapshot.routes) == 0, "la route aurait dû être refusée"
    return snapshot.errors[0].message


# --------------------------------------------------------------------- la route elle-même


def test_a_local_file_route_is_loaded_without_any_upstream(env):
    env.file_route(
        "rundeck/export", "rundeck/{project}/export.json", path="/rundeck/{project}/export"
    )
    snapshot = load(env)
    route = only_route(snapshot)
    assert snapshot.errors == ()
    assert route.id == "rundeck/export"
    assert route.local_file == "rundeck/{project}/export.json"
    assert route.upstream is None
    assert route.methods == ("GET",)
    assert route.secrets == frozenset()
    assert route.transform is None and route.schema is None and route.cache_ttl is None


def test_a_file_route_is_closed_by_default_like_any_other(env):
    env.file_route("x", "x.json", public=None)
    assert only_route(load(env)).public is False


@pytest.mark.parametrize("fields", [{}, {"upstream": None, "local_file": None}])
def test_a_route_needs_an_upstream_or_a_local_file(env, fields):
    env.raw("routes/x.json", json.dumps({"path": "/x"}))
    assert "`upstream` (API amont) ou `local_file` (fichier déposé)" in load(env).errors[0].message


def test_a_route_cannot_have_both_an_upstream_and_a_local_file(env):
    env.raw(
        "routes/x.json",
        json.dumps({"path": "/x", "upstream": "https://up.test/x", "local_file": "x.json"}),
    )
    assert "l'un ou l'autre" in load(env).errors[0].message


UPSTREAM_ONLY = [
    ("upstream_method", "POST"),
    ("upstream_body", {"a": 1}),
    ("headers", {"X-A": "b"}),
    ("forward_headers", ["accept"]),
    ("forward_query", ["q"]),
    ("auth", "github"),
    ("timeout", 5),
    ("verify_ssl", False),
    ("debug", True),
    ("cache_errors", True),
    ("retries", 1),
    ("pagination", {"method": "link_header"}),
]


@pytest.mark.parametrize(("name", "value"), UPSTREAM_ONLY, ids=[n for n, _ in UPSTREAM_ONLY])
def test_what_only_makes_sense_for_an_api_is_refused_not_ignored(env, name, value):
    assert f"`{name}` : sans objet avec `local_file`" in refusal(env, **{name: value})


@pytest.mark.parametrize("methods", [["POST"], ["GET", "POST"], ["PUT", "DELETE"]])
def test_a_file_route_only_serves_get(env, methods):
    assert "ne sert que GET" in refusal(env, methods=methods)


def test_explicit_get_is_fine(env):
    env.file_route("x", "x.json", methods=["GET"])
    assert load(env).errors == ()


# ------------------------------------------------------------------------- le chemin du fichier

BAD_TEMPLATES = [
    ("../secret.json", "segment vide, '.' ou '..' interdit"),
    ("a/../b.json", "segment vide, '.' ou '..' interdit"),
    ("a/./b.json", "segment vide, '.' ou '..' interdit"),
    (".hidden.json", "caché"),
    ("dir/.secret.json", "caché"),
    ("x/.git/config.json", "caché"),
    ("export.json.tmp", "*.tmp"),
    ("dir/export.tmp", "*.tmp"),
    ("dir/EXPORT.TMP", "*.tmp"),  # le service refuse aussi la casse majuscule
    ("x/{unknown}/e.json", "utilise {unknown}, absent de `path`"),
    ("x/{a/e.json", "accolade mal placée"),
    ("x/a}/e.json", "accolade mal placée"),
    ("x/{a-b}/e.json", "accolade mal placée"),
    ("/etc/passwd", "sans / au début"),
    ("a//b.json", "sans / au début"),
    ("a/b/", "sans / au début"),
    ("a\\b.json", "sans / au début"),
    ("x/${secret:T}.json", "sans / au début"),
    ("x/é.json", "sans / au début"),
    ("x y.json", "sans / au début"),
    ("a" * 301, "trop long"),
]


@pytest.mark.parametrize(
    ("template", "message"), BAD_TEMPLATES, ids=[t[:25] for t, _ in BAD_TEMPLATES]
)
def test_the_file_path_can_never_leave_the_files_folder(env, template, message):
    assert message in refusal(env, local_file=template)


@pytest.mark.parametrize(
    "template",
    [
        "export.json",
        "a/b/c.json",
        "rundeck/{project}/export.json",
        "{project}.json",
        "export-{project}-{env}.json",
        "a_b-c~d.json",
    ],
)
def test_ordinary_file_paths_are_accepted(env, template):
    env.file_route("x", template, path="/x/{project}/{env}")
    assert load(env).errors == ()


def test_a_route_with_a_parameter_needs_it_in_the_path(env):
    assert "utilise {project}, absent de `path`" in refusal(env, local_file="{project}.json")


# --------------------------------------------------------------------- transformation et cache


def test_transform_and_inject_data_are_accepted_on_a_file_route(env):
    env.file_route("x", "x.json", transform="[*].name", inject_data={"prepend": ["Tous"]})
    route = only_route(load(env))
    assert route.transform is not None
    assert route.transform.expression == "[*].name"


def test_an_invalid_expression_is_refused_on_a_file_route_too(env):
    assert "expression JMESPath invalide" in refusal(env, transform="a b")


def test_python_is_refused_on_a_file_route_unless_the_gateway_allows_it(env):
    env.file_route("x", "x.json", transform_python="result = data")
    assert "ALLOW_PYTHON_TRANSFORM=true" in load(env).errors[0].message
    assert load(env, allow_python=True).errors == ()


@pytest.mark.parametrize("fields", [{"transform": "@"}, {"inject_data": {"append": [1]}}])
def test_cache_ttl_is_accepted_when_there_is_something_to_compute(env, fields):
    env.file_route("x", "x.json", cache_ttl=60, **fields)
    assert only_route(load(env)).cache_ttl == 60


def test_cache_ttl_is_refused_when_the_response_is_the_file_itself(env):
    message = refusal(env, cache_ttl=60)
    assert "`cache_ttl`" in message and "déjà gardé en mémoire" in message


# ------------------------------------------------------------------- la référence à un schéma


def test_a_schema_reference_needs_the_schema_to_exist(env):
    env.file_route("x", "x.json", schema="schemas/export.schema.json")
    snapshot = load(env)
    assert len(snapshot.routes) == 0
    assert snapshot.errors[0].file == "routes/x.json"
    assert "schéma inconnu ou refusé : 'schemas/export.schema.json'" in snapshot.errors[0].message


def test_a_schema_reference_is_resolved_when_the_schema_exists(env):
    env.schema("export.schema.json", SCHEMA)
    env.file_route("x", "x.json", schema="schemas/export.schema.json")
    snapshot = load(env)
    assert snapshot.errors == ()
    assert only_route(snapshot).schema == "schemas/export.schema.json"
    assert list(snapshot.schemas) == ["schemas/export.schema.json"]


BAD_SCHEMA_REFS = [
    "export.schema.json",
    "other/export.json",
    "schemas/export.txt",
    "/schemas/export.json",
    "schemas//export.json",
    "schemas/é.json",
    "schemas/x.json ",
]


@pytest.mark.parametrize("ref", BAD_SCHEMA_REFS)
def test_a_schema_reference_must_point_into_the_schemas_folder(env, ref):
    assert "JSON Schema (dans config/schemas/)" in refusal(env, schema=ref)


@pytest.mark.parametrize(
    "ref", ["schemas/../routes/x.json", "schemas/.hidden.json", "schemas/./x.json"]
)
def test_a_schema_reference_cannot_climb_or_hide(env, ref):
    assert "`schema` : chemin invalide" in refusal(env, schema=ref)


def test_a_schema_makes_no_sense_on_an_upstream_route(env):
    env.route("x", schema="schemas/export.schema.json")
    assert "`schema` : ne sert qu'avec `local_file`" in load(env).errors[0].message


# ------------------------------------------------------------------- les schémas eux-mêmes


def test_a_json_schema_file_is_a_third_kind_of_config_file(env):
    env.schema("rundeck/export.schema.json", SCHEMA)
    snapshot = load(env)
    schema = snapshot.schemas["schemas/rundeck/export.schema.json"]
    assert snapshot.errors == ()
    assert schema.file == "schemas/rundeck/export.schema.json"
    assert len(schema.digest) == 64
    assert schema.validator.is_valid([{"name": "a"}])
    assert not schema.validator.is_valid([{}])


def test_no_schemas_folder_is_fine(env):
    env.route("a")
    assert load(env).schemas == {}


SCHEMA_REFUSED = [
    ("{", "JSON invalide"),
    ("[]", "un objet JSON est attendu"),
    ('{"type": 12}', "JSON Schema invalide en /type"),
    ('{"properties": {"a": {"minimum": "x"}}}', "JSON Schema invalide en /properties/a/minimum"),
    ('{"$ref": "https://example.test/other.json"}', "références externes interdites"),
    ('{"properties": {"a": {"$ref": "other.json"}}}', "références externes interdites"),
    ('{"$defs": {"x": {"$dynamicRef": "http://x/y"}}}', "références externes interdites"),
]


@pytest.mark.parametrize(
    ("text", "message"), SCHEMA_REFUSED, ids=[t[0][:30] for t in SCHEMA_REFUSED]
)
def test_an_unusable_json_schema_is_refused_with_a_clear_message(env, text, message):
    env.raw("schemas/bad.json", text)
    snapshot = load(env)
    assert snapshot.schemas == {}
    assert snapshot.errors[0].file == "schemas/bad.json"
    assert message in snapshot.errors[0].message


def test_local_references_inside_a_schema_work(env):
    env.schema(
        "refs.json",
        {"$defs": {"n": {"type": "string"}}, "properties": {"a": {"$ref": "#/$defs/n"}}},
    )
    schema = load(env).schemas["schemas/refs.json"]
    assert schema.validator.is_valid({"a": "x"}) and not schema.validator.is_valid({"a": 1})


def test_the_draft_announced_by_the_schema_is_used(env):
    # Brouillon 07 : `items` sous forme de liste (tuple), qui n'existe plus en 2020-12.
    env.schema(
        "old.json",
        {"$schema": "http://json-schema.org/draft-07/schema#", "items": [{"type": "string"}]},
    )
    schema = load(env).schemas["schemas/old.json"]
    assert schema.validator.is_valid(["a"]) and not schema.validator.is_valid([1])


def test_a_schema_error_never_quotes_the_file_values(env):
    env.schema("bad.json", {"properties": {"a": {"minimum": SENTINEL}}, "title": SENTINEL})
    messages = [e.message for e in load(env).errors]
    assert messages and all(SENTINEL not in m for m in messages)


def test_a_schema_that_is_not_a_json_file_is_ignored(env):
    env.raw("schemas/notes.txt", "pas du JSON")
    env.raw("schemas/.hidden.json", "{")
    snapshot = load(env)
    assert snapshot.schemas == {} and snapshot.errors == ()


# --------------------------------------------------------------------------- rechargement


def test_a_route_appears_once_its_schema_is_added(env):
    env.file_route("x", "x.json", schema="schemas/export.schema.json")
    manager = ConfigManager(env.config)
    assert len(manager.reload().routes) == 0
    env.schema("export.schema.json", SCHEMA)
    snapshot = manager.reload()
    assert len(snapshot.routes) == 1 and snapshot.errors == ()


def test_a_modified_schema_replaces_the_previous_one(env):
    env.schema("export.schema.json", SCHEMA)
    manager = ConfigManager(env.config)
    before = manager.reload().schemas["schemas/export.schema.json"]
    env.schema("export.schema.json", {"type": "object"})
    after = manager.reload().schemas["schemas/export.schema.json"]
    assert after.digest != before.digest
    assert after.validator.is_valid({}) and not before.validator.is_valid({})


def test_a_broken_edit_keeps_the_last_valid_schema(env):
    env.schema("export.schema.json", SCHEMA)
    env.file_route("x", "x.json", schema="schemas/export.schema.json")
    manager = ConfigManager(env.config)
    good = manager.reload().schemas["schemas/export.schema.json"]
    env.raw("schemas/export.schema.json", '{"type": 12}')
    snapshot = manager.reload()
    assert snapshot.schemas["schemas/export.schema.json"].digest == good.digest
    assert len(snapshot.routes) == 1  # la route continue de servir avec l'ancien schéma
    (error,) = snapshot.errors
    assert error.file == "schemas/export.schema.json" and error.kept_previous


def test_removing_a_schema_takes_its_routes_out(env):
    env.schema("export.schema.json", SCHEMA)
    env.file_route("x", "x.json", schema="schemas/export.schema.json")
    manager = ConfigManager(env.config)
    assert len(manager.reload().routes) == 1
    (env.config / "schemas/export.schema.json").unlink()
    snapshot = manager.reload()
    assert len(snapshot.routes) == 0
    assert "schéma inconnu ou refusé" in snapshot.errors[0].message


def test_two_routes_can_share_one_schema(env):
    env.schema("export.schema.json", SCHEMA)
    env.file_route("a", "a.json", schema="schemas/export.schema.json")
    env.file_route("b", "b.json", schema="schemas/export.schema.json")
    assert len(load(env).routes) == 2


def test_a_file_route_conflicts_with_another_route_on_the_same_path(env):
    env.route("a", path="/same")
    env.file_route("b", "b.json", path="/same")
    snapshot = load(env)
    assert len(snapshot.routes) == 1
    assert "même chemin et même méthode" in snapshot.errors[0].message


# ---------------------------------------------------------------------------- la commande check


def test_check_counts_the_schemas(env, capsys):
    env.schema("export.schema.json", SCHEMA)
    env.file_route("x", "x.json", schema="schemas/export.schema.json")
    assert check(env.config) == 0
    assert capsys.readouterr().out.strip() == (
        "1 route(s), 0 fournisseur(s) d'authentification, 0 consommateur(s) et "
        "1 schéma(s) valides, 0 erreur(s)"
    )


def test_check_fails_on_a_broken_schema_or_a_dangling_reference(env, capsys):
    env.raw("schemas/bad.json", '{"type": 12}')
    env.file_route("x", "x.json", schema="schemas/missing.json")
    assert check(env.config) == 1
    captured = capsys.readouterr()
    assert "ERREUR schemas/bad.json : JSON Schema invalide" in captured.err
    assert "ERREUR routes/x.json : schéma inconnu ou refusé" in captured.err
    assert (
        "0 route(s), 0 fournisseur(s) d'authentification, 0 consommateur(s) et "
        "0 schéma(s) valides, 2 erreur(s)" in captured.out
    )


# ------------------------------------------------------------------------------ les réglages


def test_file_settings_have_sane_defaults():
    settings = Settings.from_env({})
    assert str(settings.files_dir) == "files"
    assert settings.max_file_mb == 10
    assert settings.files_memory_mb == 256


def test_file_settings_come_from_the_environment():
    settings = Settings.from_env(
        {"FILES_DIR": "/data/files", "MAX_FILE_SIZE_MB": "25", "FILES_MEMORY_MB": "64"}
    )
    assert str(settings.files_dir) == "/data/files"
    assert (settings.max_file_mb, settings.files_memory_mb) == (25, 64)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("MAX_FILE_SIZE_MB", "0"),
        ("MAX_FILE_SIZE_MB", "1001"),
        ("MAX_FILE_SIZE_MB", "beaucoup"),
        ("FILES_MEMORY_MB", "8"),
        ("FILES_MEMORY_MB", "-1"),
        ("FILES_MEMORY_MB", "1,5"),
        ("FILES_MEMORY_MB", "1000001"),
    ],
)
def test_invalid_file_settings_name_the_variable(name, value):
    with pytest.raises(SettingsError, match=name):
        Settings.from_env({name: value})


@pytest.mark.parametrize(
    ("name", "value", "attribute"),
    [
        ("MAX_FILE_SIZE_MB", "1", "max_file_mb"),
        ("MAX_FILE_SIZE_MB", "1000", "max_file_mb"),
        ("FILES_MEMORY_MB", "16", "files_memory_mb"),
        ("FILES_MEMORY_MB", "1000000", "files_memory_mb"),
    ],
)
def test_file_settings_accept_their_exact_limits(name, value, attribute):
    assert getattr(Settings.from_env({name: value}), attribute) == int(value)


def test_a_blank_files_dir_means_the_default_and_spaces_around_it_are_ignored():
    assert str(Settings.from_env({"FILES_DIR": "   "}).files_dir) == "files"
    assert str(Settings.from_env({"FILES_DIR": " /data/f "}).files_dir) == "/data/f"


def test_the_reload_log_names_the_schemas_added_updated_and_removed(env, caplog):
    manager = ConfigManager(env.config)
    schema = env.schema("sub/teams.schema.json", {"type": "array"})
    with caplog.at_level(logging.INFO):
        manager.reload()
        env.schema("sub/teams.schema.json", {"type": "object"})
        manager.reload()
        schema.unlink()
        manager.reload()
    lines = [r for r in caplog.records if r.getMessage() == "configuration chargée"]
    assert [(r.schemas, r.added, r.updated, r.removed) for r in lines] == [
        (1, ["schema:sub/teams.schema.json"], [], []),
        (1, [], ["schema:sub/teams.schema.json"], []),
        (0, [], [], ["schema:sub/teams.schema.json"]),
    ]


def test_a_refused_schema_is_logged_as_a_schema_not_as_a_route(env, caplog):
    env.raw("schemas/bad.json", json.dumps({"type": "pas-un-type"}))
    with caplog.at_level(logging.ERROR):
        load(env)
    (record,) = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert record.getMessage() == "schéma de fichier refusé"
    assert record.file == "schemas/bad.json" and record.previous_kept is False


def test_a_route_refused_for_its_schema_is_logged_as_a_route(env, caplog):
    env.file_route("x", "x.json", schema="schemas/missing.json")
    with caplog.at_level(logging.ERROR):
        load(env)
    (record,) = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert record.getMessage() == "route refusée" and record.file == "routes/x.json"
    assert "schéma inconnu ou refusé" in record.error
