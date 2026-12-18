"""Les scripts du modèle de dépôt de routes (deployment/routes-repo/deploy).

Ils touchent au serveur et aux secrets : on les essaie pour de vrai (rsync local, faux ssh, faux
/health), pas seulement en les lisant. Chaque garde-fou a son test.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parent.parent / "deployment" / "routes-repo" / "deploy"

requires_rsync = pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync absent")
requires_curl = pytest.mark.skipif(shutil.which("curl") is None, reason="curl absent")
requires_keygen = pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="ssh-keygen absent")
posix_only = pytest.mark.skipif(os.name != "posix", reason="scripts shell")


def run(
    command: list[str], *, cwd: Path, env: dict[str, str] | None = None, umask: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Lance une commande avec un environnement minimal (aucune variable de la machine)."""
    full_env = {"PATH": os.environ["PATH"], "HOME": str(cwd), "LC_ALL": "C.UTF-8", **(env or {})}
    if umask is not None:
        command = ["bash", "-c", 'umask "$0"; exec "$@"', umask, *command]
    return subprocess.run(
        command, cwd=cwd, env=full_env, capture_output=True, text=True, timeout=60, check=False
    )


def write(path: Path, text: str = "{}") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def tree(root: Path) -> dict[str, str]:
    """Tous les fichiers sous `root` (chemin relatif -> contenu), cachés compris."""
    return {
        str(path.relative_to(root)): path.read_text(encoding="utf-8")
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


# =============================================================================== sync-config.sh


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Un dépôt de routes minimal : le script copié dans deploy/, comme chez l'utilisateur."""
    root = tmp_path / "repo"
    (root / "deploy").mkdir(parents=True)
    shutil.copy(DEPLOY / "sync-config.sh", root / "deploy")
    write(root / "routes/github/orgs.json", '{"path": "/github/orgs"}')
    write(root / "routes/rundeck/deep/jobs.json", '{"path": "/rundeck/jobs"}')
    write(root / "routes/top.json", '{"path": "/top"}')
    write(root / "auth/github.json", '{"type": "bearer"}')
    write(root / "clients/rundeck.json", '{"name": "rundeck"}')
    write(root / "schemas/export.json", '{"type": "object"}')
    return root


@pytest.fixture
def server(tmp_path: Path) -> Path:
    """Le config/ d'un serveur préparé par Ansible : il existe, avec routes/ vide."""
    config = tmp_path / "server" / "config"
    (config / "routes").mkdir(parents=True)
    return config


def sync(
    repo: Path,
    destination: Path | str,
    *args: str,
    env: dict[str, str] | None = None,
    umask: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return run(
        ["bash", str(repo / "deploy/sync-config.sh"), *args, str(destination)],
        cwd=repo,
        env=env,
        umask=umask,
    )


@posix_only
@requires_rsync
class TestSyncConfig:
    def test_copies_the_four_kinds_and_nothing_else(self, repo: Path, server: Path) -> None:
        # Autour des fichiers de configuration : ce qui n'est pas de la configuration.
        write(repo / "routes/README.md", "notes")
        write(repo / "routes/.hidden.json")
        write(repo / "routes/.hiddendir/z.json")
        write(repo / "routes/.gitkeep", "")
        write(repo / "docs/not-config.json")
        write(repo / ".github/w.json")
        write(repo / "package.json")
        write(repo / "deploy/inventory.json")
        write(repo / "ROUTES.JSON")

        done = sync(repo, server)

        assert done.returncode == 0, done.stderr
        assert sorted(tree(server)) == [
            "auth/github.json",
            "clients/rundeck.json",
            "routes/github/orgs.json",
            "routes/rundeck/deep/jobs.json",
            "routes/top.json",
            "schemas/export.json",
        ]
        assert "Synchronisation terminée" in done.stdout

    def test_permissions_are_readable_by_the_container_whatever_the_umask(
        self, repo: Path, server: Path
    ) -> None:
        """L'utilisateur du conteneur (uid 10001) n'est ni le propriétaire ni dans son groupe."""
        done = sync(repo, server, umask="077")

        assert done.returncode == 0, done.stderr
        for path in server.rglob("*"):
            mode = path.stat().st_mode & 0o777
            assert mode == (0o755 if path.is_dir() else 0o644), f"{path} : {mode:o}"

    def test_a_second_run_changes_nothing_even_when_file_dates_change(
        self, repo: Path, server: Path
    ) -> None:
        """Après chaque checkout, tous les fichiers du dépôt ont une date neuve."""
        assert sync(repo, server).returncode == 0
        deployed = server / "routes/github/orgs.json"
        before = (deployed.stat().st_ino, deployed.stat().st_mtime_ns)
        for path in repo.rglob("*.json"):
            os.utime(path, (time.time() + 100, time.time() + 100))

        done = sync(repo, server)

        assert done.returncode == 0
        assert "déjà à jour" in done.stdout
        assert (deployed.stat().st_ino, deployed.stat().st_mtime_ns) == before

    def test_a_modified_file_is_replaced_and_nothing_else_is_touched(
        self, repo: Path, server: Path
    ) -> None:
        assert sync(repo, server).returncode == 0
        untouched = server / "routes/top.json"
        before = untouched.stat().st_ino
        write(repo / "routes/github/orgs.json", '{"path": "/github/orgs", "public": true}')

        done = sync(repo, server)

        assert done.returncode == 0
        assert '"public": true' in (server / "routes/github/orgs.json").read_text()
        assert untouched.stat().st_ino == before
        assert "routes/github/orgs.json" in done.stdout
        assert "routes/top.json" not in done.stdout

    def test_a_file_removed_from_the_repository_is_removed_from_the_server(
        self, repo: Path, server: Path
    ) -> None:
        assert sync(repo, server).returncode == 0
        (repo / "routes/top.json").unlink()

        done = sync(repo, server)

        assert done.returncode == 0
        assert not (server / "routes/top.json").exists()
        assert "routes/github/orgs.json" not in done.stdout

    def test_removing_the_last_consumer_revokes_it_on_the_server(
        self, repo: Path, server: Path
    ) -> None:
        """Git ne garde pas un dossier vide : clients/ disparaît du dépôt avec son dernier fichier.
        Le serveur doit pourtant le vider, sinon le consommateur retiré garderait son accès."""
        assert sync(repo, server).returncode == 0
        assert (server / "clients/rundeck.json").exists()
        shutil.rmtree(repo / "clients")
        shutil.rmtree(repo / "auth")

        done = sync(repo, server)

        assert done.returncode == 0, done.stderr
        assert not (server / "clients/rundeck.json").exists()
        assert not (server / "auth/github.json").exists()

    def test_mass_deletion_is_refused_and_the_server_is_left_untouched(
        self, repo: Path, server: Path
    ) -> None:
        for number in range(5):
            write(repo / f"routes/many/r{number}.json")
        assert sync(repo, server).returncode == 0
        shutil.rmtree(repo / "routes/many")
        before = tree(server)

        done = sync(repo, server, env={"MAX_DELETE": "4"})

        assert done.returncode == 1
        assert "5 fichier(s) à supprimer" in done.stderr
        assert "rien n'a été envoyé" in done.stderr
        assert tree(server) == before  # ni suppression partielle, ni envoi

        allowed = sync(repo, server, env={"MAX_DELETE": "5"})

        assert allowed.returncode == 0
        assert not (server / "routes/many").exists()

    def test_the_deletion_limit_is_20_files_by_default(self, repo: Path, server: Path) -> None:
        for number in range(21):
            write(repo / f"routes/many/r{number}.json")
        assert sync(repo, server).returncode == 0
        shutil.rmtree(repo / "routes/many")

        done = sync(repo, server)

        assert done.returncode == 1
        assert "21 fichier(s) à supprimer" in done.stderr
        assert "maximum (20)" in done.stderr

    def test_directories_are_not_counted_as_deleted_files(self, repo: Path, server: Path) -> None:
        for name in ("a", "b"):
            write(repo / f"routes/gone/{name}/x.json")
        assert sync(repo, server).returncode == 0
        shutil.rmtree(repo / "routes/gone")

        done = sync(repo, server, env={"MAX_DELETE": "2"})  # 2 fichiers, 3 dossiers

        assert done.returncode == 0, done.stderr
        assert "À supprimer : 2 fichier(s)" in done.stdout

    def test_a_repository_without_any_route_is_refused(self, repo: Path, server: Path) -> None:
        assert sync(repo, server).returncode == 0
        shutil.rmtree(repo / "routes")
        write(repo / "routes/.gitkeep", "")
        write(repo / "routes/.hidden.json")
        before = tree(server)

        done = sync(repo, server)

        assert done.returncode == 1
        assert "aucune route" in done.stderr
        assert tree(server) == before

    def test_a_repository_without_a_routes_directory_is_refused(
        self, repo: Path, server: Path
    ) -> None:
        shutil.rmtree(repo / "routes")

        done = sync(repo, server)

        assert done.returncode == 1
        assert "aucune route" in done.stderr

    def test_a_symbolic_link_is_refused(self, repo: Path, server: Path) -> None:
        os.symlink("top.json", repo / "routes/link.json")

        done = sync(repo, server)

        assert done.returncode == 1
        assert "routes/link.json" in done.stderr
        assert "liens symboliques" in done.stderr
        assert tree(server) == {}

    def test_the_destination_must_be_a_config_directory(self, repo: Path, server: Path) -> None:
        done = sync(repo, server.parent)

        assert done.returncode == 2
        assert "doit être le dossier config/" in done.stderr
        assert tree(server.parent) == {}

    def test_max_delete_must_be_a_number(self, repo: Path, server: Path) -> None:
        for bad in ("abc", "-1", "1.5", " 2"):
            done = sync(repo, server, env={"MAX_DELETE": bad})
            assert done.returncode == 2, bad
            assert "MAX_DELETE doit être un nombre entier" in done.stderr

    def test_usage_without_a_destination(self, repo: Path) -> None:
        done = run(["bash", str(repo / "deploy/sync-config.sh")], cwd=repo)

        assert done.returncode == 2
        assert "Usage" in done.stderr

    def test_an_unprepared_server_is_not_created_by_rsync(self, repo: Path, tmp_path: Path) -> None:
        missing = tmp_path / "srv" / "config"
        missing.parent.mkdir()

        done = sync(repo, missing)

        assert done.returncode == 1
        assert "n'existe pas sur le serveur" in done.stderr
        assert "Ansible" in done.stderr
        assert not missing.exists()

    def test_a_missing_parent_directory_is_reported_the_same_way(
        self, repo: Path, tmp_path: Path
    ) -> None:
        done = sync(repo, tmp_path / "nowhere" / "config")

        assert done.returncode == 1
        assert "n'existe pas sur le serveur" in done.stderr

    def test_dry_run_shows_the_plan_and_changes_nothing(self, repo: Path, server: Path) -> None:
        done = sync(repo, server, "--dry-run")

        assert done.returncode == 0
        assert "routes/github/orgs.json" in done.stdout
        assert "essai à blanc" in done.stdout
        assert tree(server) == {}

    def test_dry_run_still_applies_the_deletion_guard(self, repo: Path, server: Path) -> None:
        for number in range(3):
            write(repo / f"routes/many/r{number}.json")
        assert sync(repo, server).returncode == 0
        shutil.rmtree(repo / "routes/many")

        done = sync(repo, server, "--dry-run", env={"MAX_DELETE": "2"})

        assert done.returncode == 1
        assert "3 fichier(s) à supprimer" in done.stderr

    def test_what_the_server_holds_besides_the_configuration_is_never_touched(
        self, repo: Path, server: Path
    ) -> None:
        write(server / "README-serveur.txt", "à moi")
        write(server / "other/keep.json", "{}")
        write(server / ".git/HEAD", "ref")
        write(server / "routes/notes.txt", "à moi aussi")
        write(server / "routes/.hidden.json", "{}")
        write(server / "clients/.gitkeep", "")
        before = tree(server)

        done = sync(repo, server)
        (repo / "routes/top.json").unlink()
        shutil.rmtree(repo / "clients")
        shutil.rmtree(repo / "auth")
        again = sync(repo, server)

        assert done.returncode == 0 and again.returncode == 0, again.stderr
        for kept in before:
            assert (server / kept).read_text() == before[kept], kept

    def test_the_remote_form_goes_through_the_ssh_command_of_rsync_rsh(
        self, repo: Path, server: Path, tmp_path: Path
    ) -> None:
        log = tmp_path / "ssh.log"
        ssh = tmp_path / "fake-ssh"
        # Ignore les options, l'hôte et l'utilisateur, puis exécute la commande en local.
        ssh.write_text(
            "#!/usr/bin/env bash\n"
            'echo "$*" >> "$FAKE_SSH_LOG"\n'
            "while [ $# -gt 0 ]; do\n"
            '  case "$1" in -i|-p|-o|-l) shift 2 ;; -*) shift ;; *) break ;; esac\n'
            "done\n"
            "shift\n"
            'exec "$@"\n'
        )
        ssh.chmod(0o755)

        done = sync(
            repo,
            f"deploy@gateway.example.com:{server}",
            env={"RSYNC_RSH": f"{ssh} -i /clef -p 2222", "FAKE_SSH_LOG": str(log)},
        )

        assert done.returncode == 0, done.stderr
        assert "-l deploy gateway.example.com rsync --server" in log.read_text()
        assert "--delay-updates" in log.read_text()
        assert (server / "routes/github/orgs.json").exists()


# ========================================================================== check-health.sh


@pytest.fixture
def health() -> Iterator[tuple[int, dict[str, object]]]:
    """Un faux /health : (port, état modifiable {code, body})."""
    state: dict[str, object] = {
        "code": 200,
        "body": '{"status": "ok", "routes": {"loaded": 3, "errors": 0, "degraded": 0}}',
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            data = str(state["body"]).encode()
            self.send_response(int(str(state["code"])))
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: object) -> None:
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_address[1], state
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture
def ssh_shell(tmp_path: Path) -> Path:
    """Un faux ssh : ignore options et hôte, exécute la commande distante dans un shell local.
    FAKE_SSH_FAIL=255 simule une connexion impossible."""
    path = tmp_path / "fake-ssh-shell"
    path.write_text(
        "#!/usr/bin/env bash\n"
        'if [ -n "${FAKE_SSH_FAIL:-}" ]; then\n'
        '  echo "ssh: connect to host x port 22: Connection refused" >&2; exit "$FAKE_SSH_FAIL"\n'
        "fi\n"
        "while [ $# -gt 0 ]; do\n"
        '  case "$1" in -i|-p|-o|-l) shift 2 ;; -*) shift ;; *) break ;; esac\n'
        "done\n"
        "shift\n"
        'exec bash -c "$*"\n'
    )
    path.chmod(0o755)
    return path


def check_health(
    tmp_path: Path, ssh: Path, port: int | str, **env: str
) -> subprocess.CompletedProcess[str]:
    settings = {
        "RSYNC_RSH": f"{ssh} -i /clef",
        "HEALTH_SETTLE": "0",
        "HEALTH_WAIT": "1",
        "HEALTH_INTERVAL": "1",
        **env,
    }
    return run(
        ["bash", str(DEPLOY / "check-health.sh"), "deploy@serveur", str(port)],
        cwd=tmp_path,
        env=settings,
    )


@posix_only
@requires_curl
class TestCheckHealth:
    def test_ok_succeeds_and_shows_the_counters(
        self, tmp_path: Path, ssh_shell: Path, health: tuple[int, dict[str, object]]
    ) -> None:
        port, _ = health

        done = check_health(tmp_path, ssh_shell, port)

        assert done.returncode == 0, done.stderr
        assert "répond « ok »" in done.stdout
        assert '"loaded": 3' in done.stdout

    def test_degraded_fails_and_explains_where_to_look(
        self, tmp_path: Path, ssh_shell: Path, health: tuple[int, dict[str, object]]
    ) -> None:
        port, state = health
        state["body"] = '{"status": "degraded", "routes": {"loaded": 3, "degraded": 2}}'

        done = check_health(tmp_path, ssh_shell, port)

        assert done.returncode == 1
        assert '"degraded": 2' in done.stderr
        assert "un secret ou une clé manque" in done.stderr
        assert "/_admin/routes" in done.stderr

    def test_an_error_status_shows_the_body_even_with_a_503(
        self, tmp_path: Path, ssh_shell: Path, health: tuple[int, dict[str, object]]
    ) -> None:
        port, state = health
        state.update(code=503, body='{"status": "error", "routes": {"loaded": 0}}')

        done = check_health(tmp_path, ssh_shell, port)

        assert done.returncode == 1
        assert '"status": "error"' in done.stderr

    def test_waits_for_the_gateway_to_become_ok(
        self, tmp_path: Path, ssh_shell: Path, health: tuple[int, dict[str, object]]
    ) -> None:
        """La gateway recharge après la copie : « degraded » un instant n'est pas un échec."""
        port, state = health
        state["body"] = '{"status": "degraded"}'
        threading.Timer(0.7, lambda: state.update(body='{"status": "ok"}')).start()

        done = check_health(tmp_path, ssh_shell, port, HEALTH_WAIT="10")

        assert done.returncode == 0, done.stderr

    def test_a_body_that_is_not_json_is_not_ok(
        self, tmp_path: Path, ssh_shell: Path, health: tuple[int, dict[str, object]]
    ) -> None:
        port, state = health
        state["body"] = "<html>proxy</html>"

        done = check_health(tmp_path, ssh_shell, port)

        assert done.returncode == 1
        assert "<html>proxy</html>" in done.stderr

    def test_a_json_that_is_not_an_object_is_not_ok(
        self, tmp_path: Path, ssh_shell: Path, health: tuple[int, dict[str, object]]
    ) -> None:
        port, state = health
        state["body"] = '["status", "ok"]'

        assert check_health(tmp_path, ssh_shell, port).returncode == 1

    def test_nothing_listening_is_reported_as_such(self, tmp_path: Path, ssh_shell: Path) -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            free_port = probe.getsockname()[1]

        done = check_health(tmp_path, ssh_shell, free_port)

        assert done.returncode == 1
        assert f"ne répond pas sur 127.0.0.1:{free_port}" in done.stderr

    def test_a_failed_ssh_connection_stops_at_once(self, tmp_path: Path, ssh_shell: Path) -> None:
        started = time.monotonic()

        done = check_health(tmp_path, ssh_shell, 18007, FAKE_SSH_FAIL="255", HEALTH_WAIT="30")

        assert done.returncode == 1
        assert "connexion SSH impossible" in done.stderr
        assert time.monotonic() - started < 5

    def test_arguments_are_checked(self, tmp_path: Path, ssh_shell: Path) -> None:
        no_arguments = run(["bash", str(DEPLOY / "check-health.sh")], cwd=tmp_path)
        bad_wait = check_health(tmp_path, ssh_shell, 18007, HEALTH_WAIT="x")
        bad_port = check_health(tmp_path, ssh_shell, "18a07")

        assert no_arguments.returncode == 2 and "Usage" in no_arguments.stderr
        assert bad_wait.returncode == 2
        assert bad_port.returncode == 2


# ============================================================================ prepare-ssh.sh

SSH_ENV = {
    "DEPLOY_HOST": "gateway.example.com",
    "DEPLOY_USER": "deploy",
    "KNOWN_HOSTS": "gateway.example.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLE",
}


def generate_key(directory: Path, *, passphrase: str = "") -> str:
    directory.mkdir(parents=True, exist_ok=True)
    key = directory / "id"
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", passphrase, "-C", "test", "-f", str(key)],
        check=True,
        capture_output=True,
    )
    return key.read_text()


def prepare(home: Path, **env: str) -> subprocess.CompletedProcess[str]:
    home.mkdir(parents=True, exist_ok=True)
    return run(
        ["bash", str(DEPLOY / "prepare-ssh.sh")],
        cwd=home,
        env={**SSH_ENV, "HOME": str(home), **env},
    )


@posix_only
@requires_keygen
class TestPrepareSsh:
    def test_writes_the_key_and_the_known_hosts_and_prints_the_variables(
        self, tmp_path: Path
    ) -> None:
        key = generate_key(tmp_path / "keys")
        home = tmp_path / "home"

        done = prepare(home, SSH_KEY=key)

        assert done.returncode == 0, done.stderr
        variables = dict(line.split("=", 1) for line in done.stdout.splitlines())
        assert variables["DEPLOY_TARGET"] == "deploy@gateway.example.com"
        assert variables["DEPLOY_SSH_KEY_FILE"] == str(home / ".ssh/apigw_deploy")
        assert variables["DEPLOY_KNOWN_HOSTS_FILE"] == str(home / ".ssh/apigw_known_hosts")
        rsh = variables["RSYNC_RSH"]
        assert rsh.startswith("ssh -i ")
        assert "-p 22" in rsh
        assert "StrictHostKeyChecking=yes" in rsh  # jamais « sur parole »
        assert "BatchMode=yes" in rsh and "IdentitiesOnly=yes" in rsh
        assert (home / ".ssh/apigw_deploy").read_text() == key
        assert (home / ".ssh/apigw_known_hosts").read_text() == SSH_ENV["KNOWN_HOSTS"] + "\n"

    @pytest.mark.parametrize("ending", ["", "\n", "\n\n\n", "\r\n"])
    def test_the_key_file_always_ends_with_exactly_one_newline(
        self, tmp_path: Path, ending: str
    ) -> None:
        """Un secret GitHub collé à la main finit par rien, une ou plusieurs fins de ligne."""
        key = generate_key(tmp_path / "keys").rstrip("\n") + ending
        home = tmp_path / "home"

        done = prepare(home, SSH_KEY=key)

        assert done.returncode == 0, done.stderr
        written = (home / ".ssh/apigw_deploy").read_text()
        assert written.endswith("-----END OPENSSH PRIVATE KEY-----\n")
        assert not written.endswith("\n\n")

    def test_the_private_key_is_private_and_never_printed(self, tmp_path: Path) -> None:
        key = generate_key(tmp_path / "keys")
        home = tmp_path / "home"

        done = prepare(home, SSH_KEY=key)

        assert done.returncode == 0
        assert (home / ".ssh").stat().st_mode & 0o777 == 0o700
        assert (home / ".ssh/apigw_deploy").stat().st_mode & 0o777 == 0o600
        body = key.splitlines()[1]
        assert body not in done.stdout and body not in done.stderr
        assert "PRIVATE KEY" not in done.stdout + done.stderr

    def test_windows_line_endings_are_repaired(self, tmp_path: Path) -> None:
        key = generate_key(tmp_path / "keys").replace("\n", "\r\n")
        home = tmp_path / "home"

        done = prepare(home, SSH_KEY=key)

        assert done.returncode == 0, done.stderr
        assert "\r" not in (home / ".ssh/apigw_deploy").read_text()

    def test_a_custom_ssh_port_is_used(self, tmp_path: Path) -> None:
        done = prepare(tmp_path / "home", SSH_KEY=generate_key(tmp_path / "k"), SSH_PORT="2222")

        assert done.returncode == 0
        assert "-p 2222" in done.stdout

    def test_an_empty_ssh_port_means_22(self, tmp_path: Path) -> None:
        """Une variable de dépôt non définie arrive vide dans le workflow."""
        done = prepare(tmp_path / "home", SSH_KEY=generate_key(tmp_path / "k"), SSH_PORT="")

        assert done.returncode == 0
        assert "-p 22" in done.stdout

    def test_a_key_protected_by_a_passphrase_is_refused_instead_of_hanging(
        self, tmp_path: Path
    ) -> None:
        key = generate_key(tmp_path / "keys", passphrase="phrase secrète")

        done = prepare(tmp_path / "home", SSH_KEY=key)

        assert done.returncode == 1
        assert "phrase secrète" in done.stderr

    def test_a_key_that_is_not_a_key_is_refused_and_not_echoed(self, tmp_path: Path) -> None:
        done = prepare(tmp_path / "home", SSH_KEY="ceci n'est pas une clé SECRETXYZ")

        assert done.returncode == 1
        assert "illisible" in done.stderr
        assert "SECRETXYZ" not in done.stdout + done.stderr

    @pytest.mark.parametrize(
        ("missing", "message"),
        [
            ("DEPLOY_HOST", "APIGW_DEPLOY_HOST manquante"),
            ("DEPLOY_USER", "APIGW_DEPLOY_USER manquante"),
            ("SSH_KEY", "APIGW_DEPLOY_SSH_KEY manquant"),
            ("KNOWN_HOSTS", "APIGW_DEPLOY_KNOWN_HOSTS manquante"),
        ],
    )
    def test_a_missing_setting_is_named(self, tmp_path: Path, missing: str, message: str) -> None:
        env = {"SSH_KEY": generate_key(tmp_path / "k")}
        env.update({name: value for name, value in SSH_ENV.items() if name != missing})
        env.pop(missing, None)
        home = tmp_path / "home"
        home.mkdir()

        done = run(
            ["bash", str(DEPLOY / "prepare-ssh.sh")], cwd=home, env={"HOME": str(home), **env}
        )

        assert done.returncode == 1
        assert message in done.stderr

    @pytest.mark.parametrize(
        "host", ["h;x", "h $(id)", "-oProxyCommand=x", "a b", 'h"x', "h.example.com.", "-h", "h\nx"]
    )
    def test_a_host_that_could_end_up_in_a_command_is_refused(
        self, tmp_path: Path, host: str
    ) -> None:
        done = prepare(tmp_path / "home", SSH_KEY=generate_key(tmp_path / "k"), DEPLOY_HOST=host)

        assert done.returncode == 1
        assert "APIGW_DEPLOY_HOST" in done.stderr
        assert not (tmp_path / "home/.ssh/apigw_deploy").exists()

    @pytest.mark.parametrize("user", ["u;x", "-u", "a b", "u$(id)", ""])
    def test_a_user_that_could_end_up_in_a_command_is_refused(
        self, tmp_path: Path, user: str
    ) -> None:
        done = prepare(tmp_path / "home", SSH_KEY=generate_key(tmp_path / "k"), DEPLOY_USER=user)

        assert done.returncode == 1

    @pytest.mark.parametrize("port", ["0", "70000", "22a", "-1", "2 2"])
    def test_an_invalid_port_is_refused(self, tmp_path: Path, port: str) -> None:
        done = prepare(tmp_path / "home", SSH_KEY=generate_key(tmp_path / "k"), SSH_PORT=port)

        assert done.returncode == 1
        assert "APIGW_DEPLOY_SSH_PORT" in done.stderr


# ========================================================================= write-secrets.py


def write_secrets(folder: Path, secrets: dict[str, str] | str) -> subprocess.CompletedProcess[str]:
    payload = secrets if isinstance(secrets, str) else json.dumps(secrets)
    return run(
        [sys.executable, "-I", str(DEPLOY / "write-secrets.py"), str(folder)],
        cwd=folder.parent,
        env={"SECRETS_JSON": payload},
    )


# Des valeurs qu'une variable Ansible déformerait : gabarits Jinja, booléens, null, nombres.
AWKWARD_VALUES = [
    "a{{ 7*7 }}b{% if x %}c{# d #}",
    "true",
    "null",
    "~",
    "0123",
    "1e3",
    "[1, 2]",
    "{a: 1}",
    'it\'s "quoted" \\back\\slash $HOME `date` $(id) #hash',
    "café-€-日本語-😀",
    "ligne1\nligne2\n",
    "a\r\nb\r\n",
    "  espaces autour  ",
    "x" * 60_000,
]


@posix_only
class TestWriteSecrets:
    def test_keeps_only_the_gateway_secrets_and_strips_the_prefix(self, tmp_path: Path) -> None:
        folder = tmp_path / "secrets"

        done = write_secrets(
            folder,
            {
                "github_token": "ghs_runner",
                "APIGW_DEPLOY_SSH_KEY": "ssh-private",
                "APIGW_REGISTRY_PASSWORD": "registry",
                "APIGW_SECRET_GITHUB_TOKEN": "ghp_abc",
                "APIGW_SECRET_ARIA_PASSWORD": "p4ss",
            },
        )

        assert done.returncode == 0, done.stderr
        assert sorted(path.name for path in folder.iterdir()) == ["ARIA_PASSWORD", "GITHUB_TOKEN"]
        assert (folder / "GITHUB_TOKEN").read_text() == "ghp_abc"

    @pytest.mark.parametrize("value", AWKWARD_VALUES)
    def test_values_are_written_byte_for_byte(self, tmp_path: Path, value: str) -> None:
        folder = tmp_path / "secrets"

        done = write_secrets(folder, {"APIGW_SECRET_TOKEN": value})

        assert done.returncode == 0, done.stderr
        assert (folder / "TOKEN").read_bytes() == value.encode("utf-8")

    def test_files_are_private(self, tmp_path: Path) -> None:
        folder = tmp_path / "secrets"

        write_secrets(folder, {"APIGW_SECRET_A": "1", "APIGW_SECRET_B": "2"})

        assert folder.stat().st_mode & 0o777 == 0o700
        assert {(path.stat().st_mode & 0o777) for path in folder.iterdir()} == {0o600}

    def test_only_names_are_ever_printed(self, tmp_path: Path) -> None:
        folder = tmp_path / "secrets"
        secrets = {
            "APIGW_SECRET_GITHUB_TOKEN": "ghp_VALEUR_SECRETE_1",
            "APIGW_SECRET_ARIA_PASSWORD": "VALEUR_SECRETE_2",
            "APIGW_SECRET_VIDE": "",
            "APIGW_DEPLOY_SSH_KEY": "VALEUR_SECRETE_3",
        }

        done = write_secrets(folder, secrets)

        assert done.returncode == 0
        shown = done.stdout + done.stderr
        assert "VALEUR_SECRETE" not in shown and "ghp_" not in shown
        assert "ARIA_PASSWORD, GITHUB_TOKEN" in done.stdout
        assert "Secrets vides, ignorés : VIDE" in done.stderr
        assert not (folder / "VIDE").exists()

    def test_no_secret_at_all_is_fine(self, tmp_path: Path) -> None:
        folder = tmp_path / "secrets"

        done = write_secrets(folder, {"github_token": "x"})

        assert done.returncode == 0
        assert "(0) : aucun" in done.stdout
        assert folder.is_dir() and list(folder.iterdir()) == []

    @pytest.mark.parametrize("name", ["APIGW_SECRET_BAD-NAME", "APIGW_SECRET_", "APIGW_SECRET_A.B"])
    def test_a_name_the_gateway_would_not_read_is_refused(self, tmp_path: Path, name: str) -> None:
        folder = tmp_path / "secrets"

        done = write_secrets(folder, {name: "VALEUR_SECRETE", "APIGW_SECRET_OK": "x"})

        assert done.returncode == 1
        assert name in done.stderr
        assert "VALEUR_SECRETE" not in done.stderr
        assert not folder.exists()  # rien d'écrit à moitié

    def test_a_name_longer_than_64_characters_is_refused(self, tmp_path: Path) -> None:
        done = write_secrets(tmp_path / "secrets", {"APIGW_SECRET_" + "A" * 65: "x"})

        assert done.returncode == 1

    @pytest.mark.parametrize("payload", ["pas du json ghp_VALEUR", '["ghp_VALEUR"]', "", "null"])
    def test_a_broken_payload_fails_without_echoing_it(self, tmp_path: Path, payload: str) -> None:
        done = write_secrets(tmp_path / "secrets", payload)

        assert done.returncode == 1
        assert "ghp_VALEUR" not in done.stdout + done.stderr
        assert "contenu non affiché" in done.stderr

    def test_an_existing_folder_with_files_is_refused(self, tmp_path: Path) -> None:
        folder = tmp_path / "secrets"
        write(folder / "OLD", "ancien")

        done = write_secrets(folder, {"APIGW_SECRET_NEW": "x"})

        assert done.returncode == 1
        assert (folder / "OLD").read_text() == "ancien"  # rien d'effacé ni de mélangé
        assert not (folder / "NEW").exists()

    def test_an_existing_empty_folder_is_accepted(self, tmp_path: Path) -> None:
        folder = tmp_path / "secrets"
        folder.mkdir()

        assert write_secrets(folder, {"APIGW_SECRET_NEW": "x"}).returncode == 0

    def test_a_value_that_is_not_valid_unicode_fails_without_echoing_it(
        self, tmp_path: Path
    ) -> None:
        # « \ud800 » : un demi-caractère que JSON accepte et qu'UTF-8 ne sait pas écrire.
        done = write_secrets(tmp_path / "secrets", '{"APIGW_SECRET_BROKEN": "x\\ud800y"}')

        assert done.returncode == 1
        assert "BROKEN" in done.stderr
        assert "non encodables" in done.stderr

    def test_usage(self, tmp_path: Path) -> None:
        done = run([sys.executable, "-I", str(DEPLOY / "write-secrets.py")], cwd=tmp_path)

        assert done.returncode == 2
        assert "Usage" in done.stderr


def test_every_script_is_executable_and_starts_with_a_shebang() -> None:
    """Un `chmod +x` perdu dans un copier-coller se voit tout de suite : un test le garde."""
    scripts = sorted(DEPLOY.glob("*.sh")) + sorted(DEPLOY.glob("*.py"))

    assert [path.name for path in scripts] == [
        "check-health.sh",
        "prepare-ssh.sh",
        "sync-config.sh",
        "write-secrets.py",
    ]
    for script in scripts:
        first = script.read_text(encoding="utf-8").splitlines()[0]
        assert first.startswith("#!/usr/bin/env "), script.name
        if os.name == "posix":
            assert os.access(script, os.X_OK), f"{script.name} n'est pas exécutable"
