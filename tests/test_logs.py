import io
import json
import logging

import pytest
from helpers import running

from apigw.logs import JsonFormatter, masker, setup_logging


@pytest.fixture
def captured():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("apigw.test")
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    yield logger, stream
    logger.removeHandler(handler)


def lines(stream):
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def test_one_json_line_per_log_with_extra_fields(captured):
    logger, stream = captured
    logger.info("bonjour", extra={"route": "x", "status": 200})
    (line,) = lines(stream)
    assert line["msg"] == "bonjour"
    assert line["level"] == "INFO"
    assert line["logger"] == "apigw.test"
    assert line["route"] == "x" and line["status"] == 200
    assert line["ts"].endswith("Z")


def test_registered_secrets_are_masked_everywhere(captured):
    logger, stream = captured
    masker.add("s3cr3t-value")
    logger.info("appel avec s3cr3t-value", extra={"headers": {"k": ["s3cr3t-value"]}, "n": 1})
    try:
        raise RuntimeError("échec avec s3cr3t-value")
    except RuntimeError:
        logger.exception("plantage")
    output = stream.getvalue()
    assert "s3cr3t-value" not in output
    assert output.count("***") >= 3


def test_objects_are_converted_before_masking(captured):
    logger, stream = captured
    masker.add("s3cr3t-value")
    logger.info("x", extra={"err": ValueError("s3cr3t-value")})
    assert "s3cr3t-value" not in stream.getvalue()


def test_longest_secret_is_masked_first_and_short_values_are_ignored():
    masker.add("abc")  # trop court : ignoré
    masker.add("token")
    masker.add("token-long-version")
    assert masker.mask("abc token-long-version token") == "abc *** ***"


def test_setup_logging_silences_http_libraries():
    root = logging.getLogger()
    saved = (root.handlers[:], root.level)
    try:
        setup_logging("DEBUG")
        assert root.level == logging.DEBUG
        assert logging.getLogger("httpx").level == logging.WARNING
        assert logging.getLogger("httpcore").level == logging.WARNING
    finally:
        root.handlers[:], root.level = saved[0], saved[1]


@pytest.mark.anyio
async def test_access_log_line(env, upstream, caplog):
    caplog.set_level(logging.INFO)
    env.route("open")
    upstream.get("https://up.test/open").respond(json={})
    async with running(env) as gw:
        await gw.client.get("/open?token=ne-pas-logger")
    (record,) = [r for r in caplog.records if r.getMessage() == "request"]
    assert record.route == "open"
    assert record.method == "GET"
    assert record.path == "/open"  # jamais la query string
    assert record.status == 200
    assert record.upstream_status == 200
    assert record.duration_ms >= 0
    assert record.request_id


def test_a_secret_in_use_survives_the_eviction_of_older_values():
    masker.clear()
    masker.add("long-lived-secret-value")
    for number in range(masker.MAX_VALUES - 1):  # le registre est plein
        masker.add(f"short-lived-token-{number}")
    masker.add("long-lived-secret-value")  # relu : c'est maintenant la valeur la plus récente
    for number in range(10):  # de nouvelles valeurs poussent les plus anciennes dehors
        masker.add(f"newer-token-{number}")
    assert masker.mask("x long-lived-secret-value y") == "x *** y"
    assert (
        masker.mask("short-lived-token-0") == "short-lived-token-0"
    )  # la plus ancienne est partie
    assert masker.mask("newer-token-9") == "***"
