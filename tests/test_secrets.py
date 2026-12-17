import logging

import pytest

from apigw.logs import masker
from apigw.secrets import (
    EnvSecrets,
    FileSecrets,
    SecretNotFound,
    SecretResolver,
    references,
)


def resolver(env, environ=None):
    return SecretResolver([FileSecrets(env.secrets), EnvSecrets(environ or {})])


def test_secret_from_a_file_ignores_the_trailing_newline(env):
    env.secret("TOKEN", "abc123\n")
    assert resolver(env).get("TOKEN") == "abc123"


def test_secret_from_the_environment(env):
    assert resolver(env, {"APIGW_SECRET_TOKEN": "from-env"}).get("TOKEN") == "from-env"


def test_file_wins_over_the_environment(env):
    env.secret("TOKEN", "from-file")
    assert resolver(env, {"APIGW_SECRET_TOKEN": "from-env"}).get("TOKEN") == "from-file"


def test_missing_secret_names_the_places_searched_but_no_value(env):
    with pytest.raises(SecretNotFound) as raised:
        resolver(env).get("NOPE")
    assert raised.value.name == "NOPE"
    assert str(env.secrets / "NOPE") in raised.value.searched[0]
    assert raised.value.searched[1] == "variable APIGW_SECRET_NOPE"


def test_a_modified_secret_file_is_picked_up_without_restart(env):
    path = env.secret("TOKEN", "v1")
    secrets = resolver(env)
    assert secrets.get("TOKEN") == "v1"
    path.write_text("a-much-longer-v2")
    assert secrets.get("TOKEN") == "a-much-longer-v2"
    path.unlink()
    with pytest.raises(SecretNotFound):
        secrets.get("TOKEN")


def test_an_empty_file_counts_as_missing_and_falls_back(env, caplog):
    env.secret("TOKEN", "\n")
    secrets = resolver(env, {"APIGW_SECRET_TOKEN": "from-env"})
    assert secrets.get("TOKEN") == "from-env"
    assert any(
        r.getMessage() == "secret inutilisable" and r.reason == "fichier vide"
        for r in caplog.records
    )


def test_an_unusable_file_is_reported_once_not_on_every_call(env, caplog):
    env.secret("TOKEN", "x")
    (env.secrets / "TOKEN").write_bytes(b"\xff\xfe")
    secrets = resolver(env)
    for _ in range(3):
        assert not secrets.has("TOKEN")
    assert len([r for r in caplog.records if r.getMessage() == "secret inutilisable"]) == 1


def test_unreadable_file_is_reported_with_a_hint(env, caplog, monkeypatch):
    env.secret("TOKEN", "abcdef")
    real_open = type(env.secrets).open

    def deny(self, *args, **kwargs):
        if self.name == "TOKEN":
            raise PermissionError(13, "Permission denied")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(type(env.secrets), "open", deny)
    assert not resolver(env).has("TOKEN")
    assert any("permission refusée" in getattr(r, "reason", "") for r in caplog.records)


@pytest.mark.parametrize("name", ["../etc/passwd", "a/b", "..", "", "x" * 65, "a b", "é"])
def test_secret_names_cannot_escape_the_directory(env, name):
    (env.root / "outside").write_text("leaked")
    assert FileSecrets(env.secrets).get(name) is None
    assert EnvSecrets({"APIGW_SECRET_" + name: "x"}).get(name) is None


def test_resolve_replaces_every_reference_in_nested_structures(env):
    env.secret("USER", "alice")
    env.secret("PASS", "p@ss word")
    secrets = resolver(env)
    value = {
        "username": "${secret:USER}",
        "nested": ["Basic ${secret:USER}:${secret:PASS}", 3, None, True],
        "${secret:USER}": "les clés ne sont jamais traitées",
    }
    assert secrets.resolve(value) == {
        "username": "alice",
        "nested": ["Basic alice:p@ss word", 3, None, True],
        "${secret:USER}": "les clés ne sont jamais traitées",
    }


def test_resolve_for_urls_encodes_the_value(env):
    env.secret("KEY", "a/b+c=d")
    assert resolver(env).resolve("https://x.test/?k=${secret:KEY}", encode=True) == (
        "https://x.test/?k=a%2Fb%2Bc%3Dd"
    )


def test_every_resolved_value_is_registered_for_log_masking(env):
    env.secret("KEY", "super-secret-value")
    resolver(env).get("KEY")
    assert masker.mask("fuite : super-secret-value") == "fuite : ***"


def test_resolved_url_encoded_form_is_masked_too(env):
    env.secret("KEY", "a/b+c=d-long")
    resolver(env).resolve("${secret:KEY}", encode=True)
    assert "a%2Fb%2Bc%3Dd-long" not in masker.mask("GET /?k=a%2Fb%2Bc%3Dd-long")


def test_references_lists_names_only():
    assert references(
        {"a": "x ${secret:ONE} y", "b": ["${secret:TWO}", "${secret:ONE}"], "c": 1}
    ) == {
        "ONE",
        "TWO",
    }


def test_a_custom_provider_can_be_plugged_in(env):
    class FakeVault:
        def get(self, name):
            return {"DB_PASSWORD": "from-vault"}.get(name)

        def describe(self, name):
            return f"vault secret/{name}"

    secrets = SecretResolver([FileSecrets(env.secrets), EnvSecrets({}), FakeVault()])
    assert secrets.get("DB_PASSWORD") == "from-vault"
    with pytest.raises(SecretNotFound) as raised:
        secrets.get("OTHER")
    assert "vault secret/OTHER" in raised.value.searched


def test_logging_module_is_untouched_by_secret_lookup(env, caplog):
    caplog.set_level(logging.DEBUG)
    env.secret("KEY", "super-secret-value")
    resolver(env).get("KEY")
    assert "super-secret-value" not in caplog.text
