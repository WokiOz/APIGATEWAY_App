import shutil
import ssl
from pathlib import Path

from apigw.proxy import build_ssl_context

DATA = Path(__file__).parent / "data"


def test_enterprise_ca_files_are_added_to_the_bundle(tmp_path, caplog):
    before = ssl.create_default_context().cert_store_stats()["x509_ca"]
    shutil.copy(DATA / "test-ca.pem", tmp_path / "corp.crt")
    (tmp_path / "broken.pem").write_text("pas un certificat")
    (tmp_path / "notes.txt").write_text("ignoré")
    context = build_ssl_context(tmp_path)
    assert context.cert_store_stats()["x509_ca"] == before + 1
    assert any(
        r.getMessage() == "certificat ignoré" and r.file == "broken.pem" for r in caplog.records
    )


def test_missing_certs_directory_is_fine(tmp_path):
    assert build_ssl_context(tmp_path / "absent") is not None
