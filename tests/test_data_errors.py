"""Les écarts d'un fichier déposé avec son schéma : où et quelle règle, jamais quelle valeur."""

import pytest

from apigw.schema import MAX_COUNTED, SchemaProblem, compile_schema, data_errors

SENTINEL = "DONNEE-SENSIBLE-4242"


def errors(schema, doc, **kwargs):
    return data_errors(compile_schema(schema), doc, **kwargs)


def integers(count):
    """`count` valeurs fausses dans une liste censée n'avoir que des entiers."""
    return errors({"items": {"type": "integer"}}, ["x"] * count)


MESSAGES = [
    ({"type": "integer"}, SENTINEL, "/ : type incorrect (attendu : integer)"),
    ({"type": ["integer", "null"]}, SENTINEL, "/ : type incorrect (attendu : integer, null)"),
    (
        {"type": "object", "required": ["a", "b"]},
        {"x": SENTINEL},
        "/ : champ requis manquant : a; / : champ requis manquant : b",
    ),
    (
        {"properties": {"a": {}}, "additionalProperties": False},
        {"a": 1, SENTINEL: SENTINEL},
        "/ : champ(s) non prévu(s) par le schéma",
    ),
    ({"enum": ["a", "b"]}, SENTINEL, "/ : valeur non autorisée (attendu : a, b)"),
    ({"const": "x"}, SENTINEL, "/ : valeur non autorisée (attendu : x)"),
    ({"pattern": "^[0-9]+$"}, SENTINEL, "/ : texte hors du format attendu"),
    ({"minimum": 5}, 1, "/ : valeur trop petite (minimum : 5)"),
    ({"maximum": 5}, 10, "/ : valeur trop grande (maximum : 5)"),
    ({"exclusiveMinimum": 5}, 5, "/ : valeur trop petite (doit dépasser 5)"),
    ({"exclusiveMaximum": 5}, 5, "/ : valeur trop grande (doit rester sous 5)"),
    ({"minLength": 50}, SENTINEL, "/ : texte trop court (au moins 50 caractères)"),
    ({"maxLength": 3}, SENTINEL, "/ : texte trop long (au plus 3 caractères)"),
    ({"minItems": 3}, [SENTINEL], "/ : liste trop courte (au moins 3 élément(s))"),
    ({"maxItems": 1}, [SENTINEL, SENTINEL], "/ : liste trop longue (au plus 1 élément(s))"),
    ({"uniqueItems": True}, [SENTINEL, SENTINEL], "/ : la liste contient des doublons"),
    ({"minProperties": 2}, {"a": SENTINEL}, "/ : objet trop court (au moins 2 champ(s))"),
    ({"maxProperties": 1}, {"a": 1, "b": SENTINEL}, "/ : objet trop long (au plus 1 champ(s))"),
    ({"multipleOf": 5}, 7, "/ : doit être un multiple de 5"),
    (
        {"oneOf": [{"type": "integer"}, {"maxLength": 3}]},
        SENTINEL,
        "/ : ne correspond pas aux variantes prévues",
    ),
    (
        {"description": "un entier ou null", "anyOf": [{"type": "integer"}, {"type": "null"}]},
        SENTINEL,
        "/ : un entier ou null",
    ),
    ({"not": {"type": "string"}}, SENTINEL, "/ : ne correspond pas aux variantes prévues"),
    ({"contains": {"type": "integer"}}, [SENTINEL], "/ : ne correspond pas aux variantes prévues"),
    (
        {"dependentRequired": {"a": ["b"]}},
        {"a": 1},
        "/ : non conforme au schéma (dependentRequired)",
    ),
    (
        {"properties": {"jobs": {"items": {"properties": {"id": {"type": "integer"}}}}}},
        {"jobs": [{"id": 1}, {"id": SENTINEL}]},
        "/jobs/1/id : type incorrect (attendu : integer)",
    ),
]


@pytest.mark.parametrize(("schema", "doc", "expected"), MESSAGES, ids=[m[2][:40] for m in MESSAGES])
def test_each_rule_is_explained_without_quoting_the_data(schema, doc, expected):
    message = errors(schema, doc)
    assert message == expected
    assert SENTINEL not in message


def test_a_conforming_document_has_no_errors():
    assert errors({"items": {"type": "integer"}}, [1, 2, 3]) is None
    assert errors({}, {"anything": [SENTINEL]}) is None


def test_the_property_names_of_the_data_never_appear_in_a_rule_message():
    message = errors({"propertyNames": {"maxLength": 2}}, {SENTINEL: 1})
    assert message == "/ : texte trop long (au plus 2 caractères)"


# ---------------------------------------------------------------------------- combien d'écarts


def test_five_deviations_are_all_listed_and_the_others_are_counted():
    five, six, eight = integers(5), integers(6), integers(8)
    assert five.count(" : type incorrect") == 5 and "autres" not in five
    assert six.count(" : type incorrect") == 5 and six.endswith(" (+1 autres)")
    assert eight.count(" : type incorrect") == 5 and eight.endswith(" (+3 autres)")
    assert [part.split(" : ")[0] for part in eight.split("; ")[:5]] == [
        "/0",
        "/1",
        "/2",
        "/3",
        "/4",
    ]


def test_the_number_listed_follows_the_limit_asked_for():
    assert integers(9).count("/") == 5
    message = errors({"items": {"type": "integer"}}, ["x"] * 9, limit=2)
    assert message.count(" : type incorrect") == 2 and message.endswith(" (+7 autres)")


def test_counting_stops_at_a_thousand_so_a_huge_file_stays_fast():
    assert MAX_COUNTED == 1000
    assert integers(999).endswith(" (+994 autres)")  # compté jusqu'au bout
    assert integers(1000).endswith(" (plus de 995 autres)")  # le plafond est atteint
    assert integers(1001).endswith(" (plus de 995 autres)")
    assert integers(20_000).endswith(" (plus de 995 autres)")


# ------------------------------------------------------------------------ messages tronqués


def test_a_path_longer_than_120_characters_is_cut_there():
    for length in (120, 121, 400):  # "/" + la clé : 121 caractères ou plus
        key = "k" * length
        where = errors({"properties": {key: {"type": "integer"}}}, {key: SENTINEL}).split(" : ")[0]
        assert where == ("/" + key)[:120] + "…"
        assert len(where) == 121


def test_a_path_of_exactly_120_characters_is_kept_whole():
    key = "k" * 119  # "/" + 119 = 120
    where = errors({"properties": {key: {"type": "integer"}}}, {key: SENTINEL}).split(" : ")[0]
    assert where == "/" + key and "…" not in where


def test_a_long_list_of_allowed_values_is_shortened_to_100_characters():
    allowed = [f"valeur-{i:03d}" for i in range(30)]
    message = errors({"enum": allowed}, SENTINEL)
    listed = message.removeprefix("/ : valeur non autorisée (attendu : ").removesuffix(")")
    assert listed == ", ".join(allowed)[:100] + "…"


def test_a_list_of_allowed_values_of_exactly_100_characters_is_kept_whole():
    allowed = ["a" * 48, "b" * 50]  # 48 + ", " + 50 = 100
    message = errors({"enum": allowed}, SENTINEL)
    assert message == f"/ : valeur non autorisée (attendu : {', '.join(allowed)})"


# ------------------------------------------------------------------- le schéma lui-même


REMOTE = "https://example.test/other.json"


@pytest.mark.parametrize("keyword", ["$ref", "$dynamicRef", "$recursiveRef"])
@pytest.mark.parametrize(
    "build",
    [
        lambda kw: {kw: REMOTE},
        lambda kw: {"properties": {"a": {kw: REMOTE}}},
        lambda kw: {"allOf": [{"type": "object"}, {kw: "other.json#/x"}]},
        lambda kw: {"$defs": {"x": {"items": [{kw: "file:///etc/passwd"}]}}},
    ],
    ids=["racine", "propriété", "dans une liste", "profond"],
)
def test_a_reference_that_leaves_the_document_is_refused(keyword, build):
    with pytest.raises(SchemaProblem, match="références externes interdites"):
        compile_schema(build(keyword))


def test_a_reference_inside_the_document_is_fine():
    schema = {"$defs": {"id": {"type": "integer"}}, "items": {"$ref": "#/$defs/id"}}
    assert errors(schema, [1, 2]) is None
    assert errors(schema, [1, "x"]) == "/1 : type incorrect (attendu : integer)"


def test_a_property_named_ref_is_not_a_reference():
    schema = {"properties": {"$ref": {"type": "string"}}}
    assert errors(schema, {"$ref": "texte"}) is None
    assert errors(schema, {"$ref": 1}) == "/$ref : type incorrect (attendu : string)"


@pytest.mark.parametrize("keyword", ["enum", "const", "default", "examples"])
def test_the_reference_check_is_cautious_even_a_literal_value_is_refused(keyword):
    value = [{"$ref": REMOTE}] if keyword in {"enum", "examples"} else {"$ref": REMOTE}
    with pytest.raises(SchemaProblem, match="références externes interdites"):
        compile_schema({keyword: value})


def test_the_draft_announced_by_the_schema_decides_how_it_is_read():
    # draft-07 : `items` accepte un tableau de schémas ; en 2020-12 c'est une erreur.
    old = {"$schema": "http://json-schema.org/draft-07/schema#", "items": [{"type": "integer"}]}
    assert errors(old, [1, "x"]) is None  # le second élément n'a pas de schéma
    with pytest.raises(SchemaProblem, match="JSON Schema invalide"):
        compile_schema({"items": [{"type": "integer"}]})
