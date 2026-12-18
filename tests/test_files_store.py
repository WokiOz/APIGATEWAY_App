"""Le magasin de fichiers déposés : lecture sûre, version valide gardée, mémoire bornée."""

import asyncio
import hashlib
import json
import logging
import os
import threading
import types

import pytest
from helpers import logged

from apigw import files as files_module
from apigw.files import FileInvalid, FileNotFound, FileStore, check_name
from apigw.schema import FileSchema, compile_schema

pytestmark = pytest.mark.anyio

SENTINEL = "DONNEE-SENSIBLE-4242"
MB = 1024 * 1024


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(env, clock):
    return FileStore(env.files, max_bytes=MB, memory_bytes=10 * MB, recheck_s=60, clock=clock)


def make_schema(doc) -> FileSchema:
    digest = hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest()
    return FileSchema("schemas/x.json", digest, compile_schema(doc))


NAMES = make_schema(
    {
        "type": "array",
        "items": {
            "type": "object",
            "required": ["name"],
            "properties": {"name": {"type": "string"}},
        },
    }
)


def count_reads(store, monkeypatch) -> list[str]:
    """Les relectures de fichier faites par le magasin (un nom par lecture)."""
    reads: list[str] = []
    original = store._inspect

    def spy(rel, *args):
        reads.append(rel)
        return original(rel, *args)

    monkeypatch.setattr(store, "_inspect", spy)
    return reads


class OsProxy:
    """Remplace `os` dans le seul module `apigw.files`, avec quelques fonctions truquées."""

    def __init__(self, **overrides):
        self._overrides = overrides

    def __getattr__(self, name):
        return self._overrides.get(name) or getattr(os, name)


async def read(store, rel="a.json", schema=None):
    return (await store.get(rel, schema)).file


# --------------------------------------------------------------------------------- lecture


async def test_a_valid_file_is_served_with_its_digest_and_date(env, store):
    path = env.drop("a.json", b'{"a": 1}')
    served = await store.get("a.json")
    assert served.file.rel == "a.json"
    assert served.file.body == b'{"a": 1}'
    assert served.file.digest == hashlib.sha256(b'{"a": 1}').hexdigest()
    assert served.file.mtime == pytest.approx(path.stat().st_mtime)
    assert served.stale is None


async def test_the_bytes_are_served_as_the_producer_wrote_them(env, store):
    raw = '{\n  "z": 1,\n  "a": [1,  2],\n  "é": "ü"\n}\n'.encode()
    env.drop("a.json", raw)
    assert (await read(store)).body == raw


async def test_a_utf8_byte_order_mark_is_dropped(env, store):
    env.drop("a.json", b"\xef\xbb\xbf" + b'{"a": 1}')
    file = await read(store)
    assert file.body == b'{"a": 1}'
    assert file.digest == hashlib.sha256(b'{"a": 1}').hexdigest()


async def test_nested_folders_are_fine(env, store):
    env.drop("rundeck/demo/export.json", b"[1]")
    assert (await read(store, "rundeck/demo/export.json")).body == b"[1]"


async def test_a_missing_file_is_a_404(env, store):
    with pytest.raises(FileNotFound) as caught:
        await store.get("nope.json")
    assert (caught.value.status, caught.value.code) == (404, "file_not_found")


async def test_a_path_through_a_file_is_a_404(env, store):
    env.drop("a.json", b"[1]")
    with pytest.raises(FileNotFound):
        await store.get("a.json/b.json")


async def test_a_directory_is_not_a_file(env, store):
    (env.files / "d.json").mkdir()
    with pytest.raises(FileNotFound):
        await store.get("d.json")


async def test_a_named_pipe_does_not_hang_the_gateway(env, store):
    os.mkfifo(env.files / "pipe.json")
    with pytest.raises(FileNotFound):
        await asyncio.wait_for(store.get("pipe.json"), 5)


async def test_ready_tells_whether_the_folder_exists(env, store, clock):
    assert store.ready is True
    missing = FileStore(
        env.files / "nope", max_bytes=MB, memory_bytes=MB, recheck_s=60, clock=clock
    )
    assert missing.ready is False


# ---------------------------------------------------------------------- ce qui n'est jamais servi

NEVER_ON_DISK = ["", "/etc/passwd", "../x.json", "a/../../x.json", "a//b.json", "a/./b.json"]
NEVER_ON_DISK += ["a\\b.json", "a\0b.json", "a/", "/", ".", ".."]


@pytest.mark.parametrize("rel", NEVER_ON_DISK, ids=[repr(r) for r in NEVER_ON_DISK])
async def test_suspicious_names_are_refused_before_touching_the_disk(env, store, monkeypatch, rel):
    def forbidden(_rel):
        raise AssertionError("le disque ne devait pas être consulté")

    monkeypatch.setattr(store, "_probe", forbidden)
    with pytest.raises(FileNotFound):
        await store.get(rel)
    with pytest.raises(FileNotFound):
        check_name(rel)


HIDDEN = [
    ".hidden.json",
    "dir/.x.json",
    ".git/config",
    "export.json.tmp",
    "EXPORT.TMP",
    "d.tmp/a.json",
]


@pytest.mark.parametrize("rel", HIDDEN)
async def test_hidden_and_tmp_files_are_never_served_even_when_they_exist(env, store, rel):
    env.drop(rel, b'{"a": 1}')
    assert (env.files / rel).is_file()
    with pytest.raises(FileNotFound):
        await store.get(rel)


async def test_a_symlink_leaving_the_folder_is_refused_and_reported_once(
    env, store, tmp_path, caplog
):
    outside = tmp_path / "outside.json"
    outside.write_text('{"secret": "' + SENTINEL + '"}')
    (env.files / "link.json").symlink_to(outside)
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            with pytest.raises(FileNotFound):
                await store.get("link.json")
    warnings = [r for r in caplog.records if "hors de FILES_DIR" in r.getMessage()]
    assert len(warnings) == 1 and warnings[0].file == "link.json"
    assert SENTINEL not in logged(caplog)


async def test_a_folder_symlink_leaving_the_folder_is_refused(env, store, tmp_path):
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "x.json").write_text("{}")
    (env.files / "d").symlink_to(tmp_path / "other")
    with pytest.raises(FileNotFound):
        await store.get("d/x.json")


async def test_a_symlink_staying_inside_the_folder_is_followed(env, store):
    env.drop("real.json", b"[1]")
    (env.files / "alias.json").symlink_to(env.files / "real.json")
    assert (await read(store, "alias.json")).body == b"[1]"


async def test_the_files_folder_itself_may_be_a_symlink(env, tmp_path, clock):
    real = tmp_path / "releases" / "42"
    real.mkdir(parents=True)
    (real / "a.json").write_text("[1]")
    link = tmp_path / "current"
    link.symlink_to(real)
    store = FileStore(link, max_bytes=MB, memory_bytes=MB, recheck_s=60, clock=clock)
    assert (await read(store)).body == b"[1]"


# --------------------------------------------------------------------------------- la taille


async def test_a_file_over_the_limit_is_refused_and_says_which_setting(env, store, caplog):
    env.drop("big.json", b'"' + b"x" * MB + b'"')  # un octet de trop... et deux guillemets
    with caplog.at_level(logging.ERROR), pytest.raises(FileInvalid) as caught:
        await store.get("big.json")
    assert caught.value.reason == "trop volumineux"
    assert (caught.value.status, caught.value.code) == (502, "file_invalid")
    assert "maximum 1 Mo (MAX_FILE_SIZE_MB)" in logged(caplog)


async def test_a_file_exactly_at_the_limit_is_accepted_and_one_byte_more_is_not(env, store):
    env.drop("edge.json", b'"' + b"x" * (MB - 2) + b'"')
    assert len((await read(store, "edge.json")).body) == MB
    env.drop("over.json", b'"' + b"x" * (MB - 1) + b'"')
    with pytest.raises(FileInvalid, match="trop volumineux"):
        await store.get("over.json")


async def test_a_file_that_grows_while_being_read_is_refused(env, store, monkeypatch):
    env.drop("a.json", json.dumps("x" * 5000))

    def lying_fstat(fd):
        real = os.fstat(fd)
        return types.SimpleNamespace(
            st_mode=real.st_mode,
            st_dev=real.st_dev,
            st_ino=real.st_ino,
            st_mtime_ns=real.st_mtime_ns,
            st_mtime=real.st_mtime,
            st_size=10,  # « petit » au moment du stat, grand à la lecture
        )

    monkeypatch.setattr(files_module, "os", OsProxy(fstat=lying_fstat))
    store._max_bytes = 1000
    with pytest.raises(FileInvalid, match="trop volumineux"):
        await store.get("a.json")


# ---------------------------------------------------------------------- un contenu inutilisable

BROKEN = [
    (b"", "fichier vide"),
    (b"  \n\t ", "fichier vide"),
    (b"\xef\xbb\xbf", "fichier vide"),
    (b'{"a": 1', "JSON invalide"),  # écriture interrompue
    (b'{"a": }', "JSON invalide"),
    (b"{'a': 1}", "JSON invalide"),
    (b'{"a": 1} {"b": 2}', "JSON invalide"),
    (b'{"a": NaN}', "JSON invalide"),
    (b"[Infinity]", "JSON invalide"),
    (b"1" * 5000, "JSON invalide"),  # nombre démesuré
    (b"[" * 100_000, "JSON invalide"),  # trop imbriqué
    (b'"\xff"', "pas de l'UTF-8"),
    (b"\xff\xfe[\x00]\x00", "pas de l'UTF-8"),  # UTF-16
]


@pytest.mark.parametrize(
    ("content", "reason"), BROKEN, ids=[r + str(i) for i, (_, r) in enumerate(BROKEN)]
)
async def test_unusable_content_is_a_502_with_a_plain_reason(env, store, content, reason):
    env.drop("a.json", content)
    with pytest.raises(FileInvalid) as caught:
        await store.get("a.json")
    assert caught.value.reason == reason
    assert (caught.value.status, caught.value.code) == (502, "file_invalid")


async def test_the_error_says_where_but_never_what(env, store, caplog):
    env.drop("a.json", '{"secret": "' + SENTINEL + '", "broken"')
    with caplog.at_level(logging.ERROR), pytest.raises(FileInvalid) as caught:
        await store.get("a.json")
    text = logged(caplog)
    assert SENTINEL not in text and SENTINEL not in caught.value.message
    assert "ligne 1, colonne" in text
    assert "Transmettez le request_id" in caught.value.message


async def test_valid_json_of_any_shape_is_accepted(env, store):
    for index, content in enumerate([b"[]", b"{}", b"null", b"42", b'"texte"', b"true"]):
        env.drop(f"v{index}.json", content)
        assert (await read(store, f"v{index}.json")).body == content


# ------------------------------------------------------------------- les droits et les accidents


async def test_an_unreadable_file_is_a_clear_502_not_a_crash(env, store, monkeypatch, caplog):
    env.drop("a.json", b"[1]")

    def denied(*_args, **_kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(files_module, "os", OsProxy(open=denied))
    with caplog.at_level(logging.ERROR), pytest.raises(FileInvalid) as caught:
        await store.get("a.json")
    assert caught.value.reason == "illisible (droits ?)"
    assert "10001" in logged(caplog)  # l'utilisateur du conteneur : de quoi corriger les droits


async def test_an_unreadable_folder_is_reported_too(env, store, monkeypatch, caplog):
    def denied(*_args, **_kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(files_module, "os", OsProxy(stat=denied))
    with caplog.at_level(logging.ERROR), pytest.raises(FileInvalid, match="illisible"):
        await store.get("a.json")
    assert [r.file for r in caplog.records if r.levelno == logging.ERROR] == ["a.json"]


async def test_a_file_that_vanishes_between_the_check_and_the_read_is_a_404(
    env, store, monkeypatch
):
    env.drop("a.json", b"[1]")

    def gone(*_args, **_kwargs):
        raise FileNotFoundError(2, "No such file")

    monkeypatch.setattr(files_module, "os", OsProxy(open=gone))
    with pytest.raises(FileNotFound):
        await store.get("a.json")


async def test_disk_access_happens_off_the_event_loop(env, store, monkeypatch):
    env.drop("a.json", b"[1]")
    threads: set[int] = set()
    for name in ("_probe", "_inspect"):
        original = getattr(store, name)

        def spy(*args, _original=original):
            threads.add(threading.get_ident())
            return _original(*args)

        monkeypatch.setattr(store, name, spy)
    await store.get("a.json")
    assert threads and threading.get_ident() not in threads


# -------------------------------------------------------------- détecter qu'un fichier a changé


async def test_an_unchanged_file_is_read_only_once(env, store, monkeypatch):
    reads = count_reads(store, monkeypatch)
    env.drop("a.json", b"[1]")
    for _ in range(5):
        await store.get("a.json")
    assert reads == ["a.json"]


async def test_an_atomic_replacement_is_seen_at_once(env, store):
    env.drop("a.json", b'{"v": 1}')
    assert (await read(store)).body == b'{"v": 1}'
    env.drop("a.json", b'{"v": 2}')
    assert (await read(store)).body == b'{"v": 2}'


async def test_an_in_place_rewrite_with_another_size_is_seen_at_once(env, store):
    env.drop("a.json", b'{"v": 1}', atomic=False)
    await store.get("a.json")
    env.drop("a.json", b'{"v": 22}', atomic=False)
    assert (await read(store)).body == b'{"v": 22}'


async def test_an_atomic_replacement_is_seen_even_with_the_same_size_and_date(env, store):
    old = env.drop("a.json", b'{"v": 1}').stat()
    await store.get("a.json")
    new = env.drop("a.json", b'{"v": 2}')
    os.utime(new, ns=(old.st_atime_ns, old.st_mtime_ns))
    assert (await read(store)).body == b'{"v": 2}'  # l'identité du fichier (inode) a changé


async def test_a_rewrite_that_changes_neither_size_nor_date_waits_for_the_recheck(
    env, store, clock
):
    path = env.drop("a.json", b'{"v": 1}', atomic=False)
    before = path.stat()
    await store.get("a.json")
    path.write_bytes(b'{"v": 2}')
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert (await read(store)).body == b'{"v": 1}'  # un stat ne peut pas le voir
    clock.advance(59)
    assert (await read(store)).body == b'{"v": 1}'
    clock.advance(2)
    assert (await read(store)).body == b'{"v": 2}'  # le contenu est comparé de temps en temps


async def test_the_recheck_reads_again_only_once_per_period(env, store, clock, monkeypatch):
    reads = count_reads(store, monkeypatch)
    env.drop("a.json", b"[1]")
    await store.get("a.json")
    clock.advance(61)
    await store.get("a.json")
    await store.get("a.json")
    assert reads == ["a.json", "a.json"]


async def test_touching_a_file_does_not_change_its_version(env, store, caplog):
    path = env.drop("a.json", b"[1]")
    first = await store.get("a.json")
    os.utime(path, (1_600_000_000, 1_600_000_000))
    with caplog.at_level(logging.INFO):
        again = await store.get("a.json")
    assert again.file is first.file  # même version : rien n'a été rechargé
    assert not [r for r in caplog.records if "chargé" in r.getMessage()]


async def test_a_deleted_file_is_forgotten_and_comes_back_when_dropped_again(env, store):
    path = env.drop("a.json", b"[1]")
    await store.get("a.json")
    path.unlink()
    with pytest.raises(FileNotFound):
        await store.get("a.json")
    assert store.status() == [] and store._total == 0
    env.drop("a.json", b"[2]")
    assert (await read(store)).body == b"[2]"


# ------------------------------------------------------- la dernière version valide reste servie


async def test_a_broken_update_keeps_the_last_valid_version_and_logs_once(env, store, caplog):
    env.drop("a.json", b'{"v": 1}')
    await store.get("a.json")
    env.drop("a.json", b'{"v": ')
    with caplog.at_level(logging.INFO):
        for _ in range(3):
            served = await store.get("a.json")
            assert served.file.body == b'{"v": 1}'
            assert served.stale == "JSON invalide"
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert (errors[0].file, errors[0].reason, errors[0].previous_kept) == (
        "a.json",
        "JSON invalide",
        True,
    )


async def test_another_broken_version_is_reported_again(env, store, caplog):
    env.drop("a.json", b'{"v": 1}')
    await store.get("a.json")
    with caplog.at_level(logging.ERROR):
        env.drop("a.json", b'{"v": ')
        await store.get("a.json")
        env.drop("a.json", b'{"v": }')
        await store.get("a.json")
    assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 2


async def test_a_fixed_file_replaces_the_kept_version(env, store, caplog):
    env.drop("a.json", b'{"v": 1}')
    await store.get("a.json")
    env.drop("a.json", b"oops")
    await store.get("a.json")
    env.drop("a.json", b'{"v": 2}')
    with caplog.at_level(logging.INFO):
        served = await store.get("a.json")
    assert served.file.body == b'{"v": 2}' and served.stale is None
    assert [r.version for r in caplog.records if r.getMessage() == "fichier déposé chargé"] == [
        hashlib.sha256(b'{"v": 2}').hexdigest()[:12]
    ]


async def test_going_back_to_the_valid_content_clears_the_problem(env, store, caplog):
    env.drop("a.json", b'{"v": 1}')
    first = await store.get("a.json")
    env.drop("a.json", b"oops")
    assert (await store.get("a.json")).stale
    env.drop("a.json", b'{"v": 1}')
    with caplog.at_level(logging.INFO):
        served = await store.get("a.json")
    assert served.stale is None and served.file is first.file
    assert any("de nouveau valide" in r.getMessage() for r in caplog.records)


async def test_a_file_that_was_never_valid_is_an_error_and_is_not_reread_each_time(
    env, store, clock, monkeypatch
):
    reads = count_reads(store, monkeypatch)
    env.drop("a.json", b"oops")
    for _ in range(3):
        with pytest.raises(FileInvalid, match="JSON invalide"):
            await store.get("a.json")
    assert reads == ["a.json"]
    clock.advance(61)  # un défaut de droits corrigé, par exemple : on réessaie
    with pytest.raises(FileInvalid):
        await store.get("a.json")
    assert reads == ["a.json", "a.json"]
    env.drop("a.json", b"[1]")
    assert (await read(store)).body == b"[1]"


async def test_growing_past_the_limit_keeps_the_previous_version(env, store):
    env.drop("a.json", b"[1]")
    await store.get("a.json")
    env.drop("a.json", b'"' + b"x" * MB + b'"')
    served = await store.get("a.json")
    assert served.file.body == b"[1]" and served.stale == "trop volumineux"


# --------------------------------------------------------------------- le schéma de la route


async def test_a_conforming_file_is_served(env, store):
    env.drop("a.json", [{"name": "x"}, {"name": "y", "extra": 1}])
    assert (await read(store, schema=NAMES)).body.startswith(b'[{"name"')


async def test_a_nonconforming_first_file_is_refused_without_quoting_it(env, store, caplog):
    env.drop("a.json", [{"name": SENTINEL}, {"nom": SENTINEL}])
    with caplog.at_level(logging.ERROR), pytest.raises(FileInvalid) as caught:
        await store.get("a.json", NAMES)
    assert caught.value.reason == "non conforme à son schéma"
    assert SENTINEL not in caught.value.message
    text = logged(caplog)
    assert "/1 : champ requis manquant : name" in text and SENTINEL not in text


async def test_a_nonconforming_update_keeps_the_previous_version(env, store):
    env.drop("a.json", [{"name": "x"}])
    await store.get("a.json", NAMES)
    env.drop("a.json", [{"name": 12}])
    served = await store.get("a.json", NAMES)
    assert json.loads(served.file.body) == [{"name": "x"}]
    assert served.stale == "non conforme à son schéma"


async def test_the_same_file_is_judged_separately_by_each_schema(env, store, monkeypatch):
    env.drop("a.json", [{"name": "x"}])
    strict = make_schema({"type": "array", "minItems": 5})
    assert (await read(store, schema=NAMES)).body
    with pytest.raises(FileInvalid, match="non conforme"):
        await store.get("a.json", strict)
    assert (await read(store)).body  # sans schéma : bon
    assert [s.file for s in store.status()] == ["a.json"] * 3


async def test_two_schema_objects_with_the_same_content_share_one_entry(env, store, monkeypatch):
    reads = count_reads(store, monkeypatch)
    env.drop("a.json", [{"name": "x"}])
    await store.get("a.json", make_schema({"type": "array"}))
    await store.get("a.json", make_schema({"type": "array"}))
    assert reads == ["a.json"]


async def test_a_very_nested_document_cannot_crash_the_validation(env, store):
    env.drop("a.json", b"[" * 400 + b"]" * 400)
    deep = make_schema(
        {"$defs": {"n": {"type": "array", "items": {"$ref": "#/$defs/n"}}}, "$ref": "#/$defs/n"}
    )
    try:
        await store.get("a.json", deep)
    except FileInvalid as exc:
        assert exc.reason in {"non conforme à son schéma", "JSON invalide"}


# ----------------------------------------------------------------------------- la mémoire


async def test_the_least_recently_used_files_leave_memory_first(env, clock):
    store = FileStore(env.files, max_bytes=MB, memory_bytes=1000, recheck_s=60, clock=clock)
    for name in "abc":
        env.drop(f"{name}.json", json.dumps("x" * 400))  # 402 octets chacun
    await store.get("a.json")
    await store.get("b.json")
    await store.get("a.json")  # a redevient le plus récent
    await store.get("c.json")  # 1206 > 1000 : b, le moins récent, sort
    assert [s.file for s in store.status()] == ["a.json", "c.json"]
    assert store._total == 804
    assert (await read(store, "b.json")).body  # il se recharge sans bruit


async def test_an_evicted_file_no_longer_has_a_previous_version_to_fall_back_on(env, clock):
    store = FileStore(env.files, max_bytes=MB, memory_bytes=500, recheck_s=60, clock=clock)
    env.drop("a.json", json.dumps("x" * 400))
    env.drop("b.json", json.dumps("y" * 400))
    await store.get("a.json")
    await store.get("b.json")  # a sort de la mémoire
    env.drop("a.json", b"oops")
    with pytest.raises(FileInvalid):
        await store.get("a.json")


async def test_memory_accounting_follows_every_change(env, store):
    env.drop("a.json", b"[1, 2]")
    await store.get("a.json")
    assert store._total == 6
    env.drop("a.json", b"[1, 2, 3, 4]")
    await store.get("a.json")
    assert store._total == 12
    (env.files / "a.json").unlink()
    with pytest.raises(FileNotFound):
        await store.get("a.json")
    assert store._total == 0


# --------------------------------------------------------------- réponses transformées gardées


async def test_a_transformed_response_lives_with_its_file_version(env, store, clock):
    env.drop("a.json", b"[1]")
    served = await store.get("a.json")
    assert store.cached_output(served, "r", "shape") is None
    store.cache_output(served, "r", "shape", b"[10]", ttl=30)
    assert store.cached_output(served, "r", "shape") == b"[10]"
    assert store.cached_output(served, "r", "autre-forme") is None
    assert store.cached_output(served, "autre-route", "shape") is None
    assert store._total == 3 + 4
    clock.advance(31)
    assert store.cached_output(served, "r", "shape") is None
    assert store._total == 3


async def test_a_transformed_response_expires_exactly_at_its_ttl(env, store, clock):
    env.drop("a.json", b"[1]")
    served = await store.get("a.json")
    start = clock.now
    store.cache_output(served, "r", "shape", b"[10]", ttl=30)
    clock.now = start + 29.99
    assert store.cached_output(served, "r", "shape") == b"[10]"
    clock.now = start + 30
    assert store.cached_output(served, "r", "shape") is None


async def test_a_new_file_version_drops_the_responses_made_from_the_old_one(env, store):
    env.drop("a.json", b"[1]")
    old = await store.get("a.json")
    store.cache_output(old, "r", "shape", b"[10]", ttl=30)
    env.drop("a.json", b"[2]")
    new = await store.get("a.json")
    assert store.cached_output(new, "r", "shape") is None
    assert store.cached_output(old, "r", "shape") is None  # l'ancienne version ne lit rien
    store.cache_output(old, "r", "shape", b"[10]", ttl=30)  # et n'écrit rien non plus
    assert store.cached_output(new, "r", "shape") is None
    assert store._total == 3


async def test_a_response_cannot_be_attached_to_an_evicted_file(env, clock):
    store = FileStore(env.files, max_bytes=MB, memory_bytes=500, recheck_s=60, clock=clock)
    env.drop("a.json", json.dumps("x" * 400))
    env.drop("b.json", json.dumps("y" * 400))
    served = await store.get("a.json")
    await store.get("b.json")  # a sort
    store.cache_output(served, "r", "shape", b"[1]", ttl=30)
    assert store.cached_output(served, "r", "shape") is None
    assert store._total == 402


async def test_an_oversized_response_does_not_push_every_file_out(env, clock):
    store = FileStore(env.files, max_bytes=MB, memory_bytes=1000, recheck_s=60, clock=clock)
    env.drop("a.json", b"[1]")
    served = await store.get("a.json")
    store.cache_output(served, "r", "shape", b"x" * 251, ttl=30)  # plus du quart du budget
    assert store.cached_output(served, "r", "shape") is None
    store.cache_output(served, "r", "shape", b"x" * 250, ttl=30)
    assert store.cached_output(served, "r", "shape") == b"x" * 250


async def test_replacing_a_response_and_dropping_the_expired_ones_keep_the_count_exact(
    env, store, clock
):
    env.drop("a.json", b"[1]")
    served = await store.get("a.json")
    store.cache_output(served, "r1", "s", b"x" * 10, ttl=10)
    store.cache_output(served, "r2", "s", b"y" * 20, ttl=100)
    assert store._total == 3 + 30
    store.cache_output(served, "r2", "s", b"z" * 5, ttl=100)  # remplace
    assert store._total == 3 + 15
    clock.advance(11)
    store.cache_output(served, "r3", "s", b"w" * 2, ttl=100)  # r1 est expirée : elle s'en va
    assert store._total == 3 + 5 + 2
    assert store.cached_output(served, "r1", "s") is None


async def test_purging_a_route_forgets_only_its_responses(env, store):
    env.drop("a.json", b"[1]")
    served = await store.get("a.json")
    store.cache_output(served, "r1", "s", b"x" * 10, ttl=30)
    store.cache_output(served, "r2", "s", b"y" * 10, ttl=30)
    assert store.purge("r1") == 1
    assert store.cached_output(served, "r1", "s") is None
    assert store.cached_output(served, "r2", "s") == b"y" * 10
    assert store.purge() == 1
    assert store._total == 3
    assert store.purge() == 0
    assert (await read(store)).body == b"[1]"  # les fichiers, eux, restent


# ------------------------------------------------------------------------ plusieurs à la fois


async def test_many_simultaneous_requests_read_the_file_once(env, store, monkeypatch):
    reads = count_reads(store, monkeypatch)
    env.drop("a.json", b"[1]")
    served = await asyncio.gather(*(store.get("a.json") for _ in range(25)))
    assert reads == ["a.json"]
    assert len({id(s.file) for s in served}) == 1


async def test_a_slow_file_does_not_block_the_others_from_being_served(env, store, monkeypatch):
    env.drop("a.json", b"[1]")
    env.drop("b.json", b"[2]")
    await store.get("a.json")  # a est déjà en mémoire
    gate = threading.Event()
    original = store._inspect

    def slow(rel, *args):
        if rel == "b.json":
            gate.wait(5)
        return original(rel, *args)

    monkeypatch.setattr(store, "_inspect", slow)
    pending = asyncio.ensure_future(store.get("b.json"))
    await asyncio.sleep(0.05)
    assert (await asyncio.wait_for(store.get("a.json"), 2)).file.body == b"[1]"
    gate.set()
    assert (await pending).file.body == b"[2]"


async def test_status_lists_what_was_read_and_what_is_wrong(env, store):
    env.drop("b.json", b"[1, 2]")
    env.drop("a.json", b"[1]")
    await store.get("b.json")
    await store.get("a.json")
    env.drop("a.json", b"oops")
    await store.get("a.json")
    first, second = store.status()
    assert (first.file, first.size, first.error) == (
        "a.json",
        3,
        "JSON invalide : Expecting value (ligne 1, colonne 1)",
    )
    assert first.version == hashlib.sha256(b"[1]").hexdigest()[:12]
    assert (second.file, second.size, second.error) == ("b.json", 6, None)
    assert second.mtime == pytest.approx((env.files / "b.json").stat().st_mtime)


# ------------------------------------------------------------ limites exactes et précisions


async def test_the_content_is_compared_again_exactly_when_the_period_is_over(
    env, store, clock, monkeypatch
):
    reads = count_reads(store, monkeypatch)
    env.drop("a.json", b"[1]")
    clock.now = 1000.0
    await store.get("a.json")
    clock.now = 1059.5
    await store.get("a.json")
    assert reads == ["a.json"]
    clock.now = 1060.0  # recheck_s (60) écoulées, ni plus ni moins
    await store.get("a.json")
    assert reads == ["a.json", "a.json"]


async def test_the_logs_say_whether_it_is_a_first_load_and_whether_a_version_was_kept(
    env, store, caplog
):
    env.drop("a.json", b"oops")
    env.drop("b.json", b"[1]")
    with caplog.at_level(logging.INFO):
        with pytest.raises(FileInvalid):
            await store.get("a.json")
        await store.get("b.json")
        env.drop("b.json", b"[2]")
        await store.get("b.json")
        env.drop("b.json", b"oops")
        await store.get("b.json")
    refused = [r for r in caplog.records if r.getMessage() == "fichier déposé refusé"]
    assert [(r.file, r.previous_kept) for r in refused] == [("a.json", False), ("b.json", True)]
    loaded = [r for r in caplog.records if r.getMessage() == "fichier déposé chargé"]
    assert [(r.file, r.first_load) for r in loaded] == [("b.json", True), ("b.json", False)]


async def test_a_file_that_does_not_change_is_never_mentioned_in_the_logs(
    env, store, clock, caplog
):
    path = env.drop("a.json", b"[1]")
    await store.get("a.json")
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        os.utime(path, (1_600_000_000, 1_600_000_000))
        await store.get("a.json")
        clock.advance(61)  # le contenu est relu : c'est le même
        await store.get("a.json")
    assert [r for r in caplog.records if r.name == "apigw.files"] == []


@pytest.mark.parametrize(
    ("content", "detail"),
    [
        (b"", "le fichier est vide"),
        (b'"\xff"', "UTF-8 invalide à l'octet 1"),
        (b"[" * 100_000, "JSON trop imbriqué"),
        (b'{"a": NaN}', "NaN, Infinity ou nombre démesuré"),
        (b"1" * 5000, "NaN, Infinity ou nombre démesuré"),
        (b'{"a": 1', "ligne 1, colonne"),
    ],
)
async def test_the_detail_kept_for_the_logs_is_precise_and_holds_no_value(
    env, store, content, detail
):
    env.drop("a.json", content)
    with pytest.raises(FileInvalid):
        await store.get("a.json")
    (status,) = store.status()
    assert detail in status.error


async def test_a_validation_that_overflows_the_stack_is_a_refusal_not_a_crash(
    env, store, monkeypatch
):
    env.drop("a.json", b"[1]")

    def overflow(*_args, **_kwargs):
        raise RecursionError

    monkeypatch.setattr(files_module, "data_errors", overflow)
    with pytest.raises(FileInvalid) as caught:
        await store.get("a.json", NAMES)
    assert caught.value.reason == "non conforme à son schéma"
    assert store.status()[0].error == "validation impossible : trop imbriqué"


async def test_memory_is_only_freed_when_the_budget_is_exceeded(env, clock):
    store = FileStore(env.files, max_bytes=MB, memory_bytes=804, recheck_s=60, clock=clock)
    for name in "ab":
        env.drop(f"{name}.json", json.dumps("x" * 400))  # 402 octets : 804 = exactement le budget
    await store.get("a.json")
    await store.get("b.json")
    assert [s.file for s in store.status()] == ["a.json", "b.json"] and store._total == 804
    env.drop("c.json", b"[1]")  # 3 octets de plus : le budget est dépassé
    await store.get("c.json")
    assert [s.file for s in store.status()] == ["b.json", "c.json"]


async def test_an_expired_response_is_dropped_the_moment_another_is_stored(env, store, clock):
    env.drop("a.json", b"[1]")
    served = await store.get("a.json")
    start = clock.now
    store.cache_output(served, "r1", "s", b"x" * 10, ttl=10)
    clock.now = start + 10  # r1 expire exactement maintenant
    store.cache_output(served, "r2", "s", b"y" * 2, ttl=10)
    assert store._total == 3 + 2


async def test_serving_a_cached_response_counts_as_using_the_file(env, clock):
    store = FileStore(env.files, max_bytes=MB, memory_bytes=800, recheck_s=60, clock=clock)
    for name in "abc":
        env.drop(f"{name}.json", json.dumps("x" * 300))  # 302 octets
    served = await store.get("a.json")
    store.cache_output(served, "r", "s", b"[1]", ttl=60)
    await store.get("b.json")
    assert store.cached_output(served, "r", "s") == b"[1]"  # a redevient le plus récent
    await store.get("c.json")  # 909 > 800 : b sort, pas a
    assert [s.file for s in store.status()] == ["a.json", "c.json"]


async def test_a_file_that_vanishes_after_being_loaded_is_forgotten_on_the_read_too(
    env, store, monkeypatch
):
    env.drop("a.json", b"[1]")
    await store.get("a.json")
    env.drop("a.json", b"[2]")  # une autre version : la prochaine demande relit le fichier

    def gone(*_args, **_kwargs):
        raise FileNotFoundError(2, "No such file")

    monkeypatch.setattr(files_module, "os", OsProxy(open=gone))
    with pytest.raises(FileNotFound):
        await store.get("a.json")
    assert store.status() == [] and store._total == 0


async def test_a_refused_version_is_reported_once_even_when_the_content_is_checked_again(
    env, store, clock, caplog
):
    env.drop("a.json", b'{"v": 1}')
    await store.get("a.json")
    env.drop("a.json", b"oops")
    with caplog.at_level(logging.ERROR):
        for _ in range(3):
            clock.advance(61)  # le contenu est comparé de nouveau : c'est toujours le même refus
            assert (await store.get("a.json")).stale == "JSON invalide"
    assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 1


async def test_a_response_cannot_be_read_back_through_an_older_version_of_the_file(env, store):
    env.drop("a.json", b"[1]")
    old = await store.get("a.json")
    env.drop("a.json", b"[22]")
    new = await store.get("a.json")
    store.cache_output(new, "r", "shape", b"[220]", ttl=30)
    assert store.cached_output(new, "r", "shape") == b"[220]"
    assert store.cached_output(old, "r", "shape") is None  # une demande de l'ancienne version
