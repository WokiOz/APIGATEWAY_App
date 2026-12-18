"""``pattern`` d'un JSON Schema : ``$`` est la fin du texte (pas « avant un saut de ligne final »).

En Python, ``re.search("^[a-z]+$", "a\\n")`` réussit. Sans correctif, un nom ou un chemin
terminé par un saut de ligne passerait tous les schémas de configuration.
"""

import json

import pytest

from apigw.loaders import ConfigError, parse_auth, parse_client, parse_route
from apigw.schema import _end_of_text, compile_schema, data_errors


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        ("^[a-z]+$", "^[a-z]+\\Z"),
        ("^a$", "^a\\Z"),
        ("$", "\\Z"),
        ("^a\\$", "^a\\$"),  # $ littéral (échappé) : rien à faire
        ("^a\\\\$", "^a\\\\\\Z"),  # \\ (une barre oblique inverse) puis la vraie ancre
        ("^a\\\\\\$", "^a\\\\\\$"),  # \\ puis \$ : littéral
        ("^[a-z]+", "^[a-z]+"),  # pas d'ancre finale
        ("[$]", "[$]"),
        ("a$|b", "a$|b"),  # une ancre au milieu n'est pas touchée : nos schémas n'en ont pas
        ("", ""),
    ],
)
def test_only_a_final_anchor_is_made_strict(pattern, expected):
    assert _end_of_text(pattern) == expected


def route(**fields) -> bytes:
    doc = {"path": "/a", "upstream": "https://up.test/a", **fields}
    return json.dumps(doc).encode()


@pytest.mark.parametrize(
    "fields",
    [
        {"path": "/a\n"},
        {"path": "/a/{id}\n"},
        {"path": "/a", "upstream": "https://up.test/a\n"},
        {"path": "/a", "local_file": "x.json\n", "upstream": None},
        {"path": "/a", "schema": "schemas/x.json\n", "local_file": "x.json", "upstream": None},
    ],
)
def test_a_route_field_ending_with_a_newline_is_refused(fields):
    doc = {k: v for k, v in {"path": "/a", "upstream": "https://up.test/a", **fields}.items() if v}
    with pytest.raises(ConfigError):
        parse_route(json.dumps(doc).encode(), "routes/x.json")


def test_a_clean_route_is_still_accepted():
    assert parse_route(route(), "routes/x.json").path == "/a"


def test_an_auth_name_ending_with_a_newline_is_refused():
    doc = {"name": "x\n", "type": "bearer", "token": "${secret:T}"}
    with pytest.raises(ConfigError):
        parse_auth(json.dumps(doc).encode(), "auth/x.json")


@pytest.mark.parametrize(
    "fields",
    [
        {"name": "x\n"},
        {"key": "${secret:T}\n"},
        {"routes": ["/a/*\n"]},
    ],
)
def test_a_client_field_ending_with_a_newline_is_refused(fields):
    doc = {"name": "x", "key": "${secret:T}", "routes": ["/a/*"], **fields}
    with pytest.raises(ConfigError):
        parse_client(json.dumps(doc).encode(), "clients/x.json")


# --------------------------------------------------------------- schémas des fichiers déposés


def test_a_dropped_file_schema_pattern_is_strict_too():
    validator = compile_schema({"type": "string", "pattern": "^[a-z]+$"})
    assert data_errors(validator, "abc") is None
    assert data_errors(validator, "abc\n") is not None
    assert "format attendu" in data_errors(validator, "abc\n")


def test_patterns_without_an_anchor_are_unchanged():
    validator = compile_schema({"type": "string", "pattern": "abc"})
    assert data_errors(validator, "xxabcxx") is None
    assert data_errors(validator, "abc\n") is None
    assert data_errors(validator, "ab") is not None


def test_a_pattern_keyword_is_only_applied_to_strings():
    validator = compile_schema({"pattern": "^[a-z]+$"})
    assert data_errors(validator, 12) is None
    assert data_errors(validator, {"a": 1}) is None
    assert data_errors(validator, None) is None


def test_strictness_applies_to_every_draft():
    for draft in (
        "http://json-schema.org/draft-07/schema#",
        "http://json-schema.org/draft-06/schema#",
        "http://json-schema.org/draft-04/schema#",
        "https://json-schema.org/draft/2019-09/schema",
    ):
        validator = compile_schema({"$schema": draft, "type": "string", "pattern": "^x$"})
        assert data_errors(validator, "x") is None, draft
        assert data_errors(validator, "x\n") is not None, draft
