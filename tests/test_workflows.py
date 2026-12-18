"""Les workflows GitHub, l'inventaire et le rôle Ansible : ce qui doit rester vrai entre eux.

Aucun de ces fichiers ne s'exécute ici (il faudrait GitHub et un serveur) : les linters de la CI
(yamllint, actionlint, shellcheck, ansible-lint) en vérifient la syntaxe, ces tests vérifient la
cohérence — chaque variable lue est définie, chaque garde-fou est en place, chaque variable de
dépôt est documentée. Un oubli se verrait sinon au premier déploiement, sur le serveur.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = ROOT / "deployment" / "routes-repo"
ANSIBLE = ROOT / "deployment" / "ansible"
ROLE = ANSIBLE / "roles" / "apigw"

CI = ROOT / ".github" / "workflows" / "ci.yml"
REUSABLE = ROOT / ".github" / "workflows" / "validate-config.yml"
TEMPLATE_WORKFLOWS = sorted((TEMPLATES / ".github" / "workflows").glob("*.yml"))
DEPLOY_WORKFLOWS = [
    path for path in TEMPLATE_WORKFLOWS if path.name in {"deploy-config.yml", "deploy-stack.yml"}
]
ALL_WORKFLOWS = [CI, REUSABLE, *TEMPLATE_WORKFLOWS]


def load(path: Path) -> dict[str, Any]:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(document, dict), path
    return document


def triggers(workflow: dict[str, Any]) -> dict[str, Any]:
    """YAML 1.1 lit la clé `on` comme le booléen True."""
    return workflow.get("on", workflow.get(True)) or {}


def steps(workflow: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    return [
        (job_name, step)
        for job_name, job in workflow["jobs"].items()
        for step in job.get("steps", [])
    ]


def shell_blocks(workflow: dict[str, Any]) -> list[str]:
    return [step["run"] for _, step in steps(workflow) if "run" in step]


def ids(paths: list[Path]) -> list[str]:
    return [path.name for path in paths]


def expressions(text: str) -> list[str]:
    return re.findall(r"\$\{\{(.*?)\}\}", text, flags=re.DOTALL)


def referenced(text: str, context: str) -> set[str]:
    """Les noms lus dans un contexte d'expression : `vars.NOM`, `secrets.NOM`, `inputs.NOM`."""
    return set(re.findall(rf"\b{context}\.([A-Za-z_][A-Za-z0-9_]*)", "\n".join(expressions(text))))


# ============================================================================== sûreté générale


@pytest.mark.parametrize("path", ALL_WORKFLOWS, ids=ids(ALL_WORKFLOWS))
def test_every_workflow_declares_minimal_permissions_at_the_top(path: Path) -> None:
    """Sans cette ligne, le jeton du workflow reçoit les droits par défaut du dépôt."""
    workflow = load(path)

    assert workflow.get("permissions") == {"contents": "read"}, path.name


@pytest.mark.parametrize("path", ALL_WORKFLOWS, ids=ids(ALL_WORKFLOWS))
def test_no_workflow_runs_untrusted_code_with_the_secrets(path: Path) -> None:
    """`pull_request_target` donne les secrets au code d'une pull request venue d'un fork."""
    text = path.read_text(encoding="utf-8")

    assert "pull_request_target" not in text
    assert "workflow_run" not in triggers(load(path))


@pytest.mark.parametrize(
    "path", [REUSABLE, *TEMPLATE_WORKFLOWS], ids=ids([REUSABLE, *TEMPLATE_WORKFLOWS])
)
def test_no_expression_is_pasted_into_a_shell_script(path: Path) -> None:
    """`run: echo ${{ inputs.x }}` laisse l'auteur de la valeur écrire des commandes : tout passe
    par `env:` et le script lit des variables."""
    for script in shell_blocks(load(path)):
        assert "${{" not in script, script


@pytest.mark.parametrize(
    "path", [REUSABLE, *TEMPLATE_WORKFLOWS], ids=ids([REUSABLE, *TEMPLATE_WORKFLOWS])
)
def test_every_third_party_action_is_pinned_to_a_version(path: Path) -> None:
    for job_name, job in load(path)["jobs"].items():
        used = [job["uses"]] if "uses" in job else []
        used += [step["uses"] for step in job.get("steps", []) if "uses" in step]
        for reference in used:
            assert "@" in reference or reference.startswith("./"), f"{job_name} : {reference}"


@pytest.mark.parametrize("path", ALL_WORKFLOWS, ids=ids(ALL_WORKFLOWS))
def test_checkouts_do_not_leave_the_token_in_the_git_configuration(path: Path) -> None:
    for job_name, step in steps(load(path)):
        if str(step.get("uses", "")).startswith("actions/checkout"):
            assert step.get("with", {}).get("persist-credentials") is False, (
                f"{job_name} : {step.get('name') or step['uses']}"
            )


def test_the_server_is_never_trusted_on_its_word() -> None:
    """Sans empreinte connue, la connexion échoue : jamais d'acceptation automatique."""
    files = [
        *TEMPLATE_WORKFLOWS,
        *(TEMPLATES / "deploy").glob("*"),
        *ANSIBLE.rglob("*.yml"),
        *ROLE.rglob("*"),
    ]
    for path in files:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        assert "StrictHostKeyChecking=no" not in text, path
        assert "accept-new" not in text, path
        assert "UserKnownHostsFile=/dev/null" not in text, path
        assert "host_key_checking = False" not in text, path
        assert "ANSIBLE_HOST_KEY_CHECKING" not in text, path


def test_the_deletion_guard_does_not_rely_on_rsync_max_delete() -> None:
    """`--max-delete` supprime jusqu'à la limite puis s'arrête : une suppression partielle. Le
    script compte à blanc avant d'envoyer quoi que ce soit."""
    script = (TEMPLATES / "deploy" / "sync-config.sh").read_text(encoding="utf-8")
    code = "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))

    assert "--max-delete" not in code
    assert "MAX_DELETE" in code
    assert "--delay-updates" in code


# ===================================================================== déploiement : les gardes


@pytest.mark.parametrize("path", DEPLOY_WORKFLOWS, ids=ids(DEPLOY_WORKFLOWS))
def test_deployments_never_overlap(path: Path) -> None:
    """Configuration et pile partagent le groupe : deux rsync ou un rsync pendant un `up -d` sur
    le même serveur se marcheraient dessus. Rien n'est annulé en cours de route."""
    workflow = load(path)

    assert workflow["concurrency"] == {"group": "apigw-deploy", "cancel-in-progress": False}


@pytest.mark.parametrize("path", DEPLOY_WORKFLOWS, ids=ids(DEPLOY_WORKFLOWS))
def test_deployments_only_run_from_main_even_when_started_by_hand(path: Path) -> None:
    """« Run workflow » permet de choisir une branche : sans ce garde-fou, une branche de test
    pourrait déployer."""
    workflow = load(path)

    deploy = workflow["jobs"]["deploy"]
    assert deploy["if"] == "github.ref == 'refs/heads/main'"


def test_the_configuration_is_deployed_only_after_its_validation_succeeds() -> None:
    workflow = load(TEMPLATES / ".github" / "workflows" / "deploy-config.yml")

    assert workflow["jobs"]["deploy"]["needs"] == "validate"
    assert workflow["jobs"]["validate"]["uses"].endswith("/validate-config.yml@main")


def test_the_configuration_is_deployed_when_configuration_changes_on_main() -> None:
    workflow = load(TEMPLATES / ".github" / "workflows" / "deploy-config.yml")

    push = triggers(workflow)["push"]
    assert push["branches"] == ["main"]
    assert sorted(push["paths"]) == ["auth/**", "clients/**", "routes/**", "schemas/**"]
    assert "workflow_dispatch" in triggers(workflow)


def test_the_stack_is_only_deployed_by_hand() -> None:
    """Un push ne doit jamais redémarrer le conteneur : la pile se déploie à la demande."""
    workflow = load(TEMPLATES / ".github" / "workflows" / "deploy-stack.yml")

    assert set(triggers(workflow)) == {"workflow_dispatch"}
    assert triggers(workflow)["workflow_dispatch"]["inputs"]["dry_run"]["default"] is False


def test_validation_runs_on_pull_requests_without_any_secret_but_the_optional_token() -> None:
    workflow = load(TEMPLATES / ".github" / "workflows" / "validate.yml")

    assert "pull_request" in triggers(workflow)
    secrets = referenced(
        (TEMPLATES / ".github" / "workflows" / "validate.yml").read_text(), "secrets"
    )
    assert secrets == {"APIGW_GATEWAY_TOKEN"}


def test_the_stack_workflow_always_wipes_the_secrets_it_wrote() -> None:
    workflow = load(TEMPLATES / ".github" / "workflows" / "deploy-stack.yml")

    last = workflow["jobs"]["deploy"]["steps"][-1]
    assert last["if"] == "always()"
    for written in ("apigw-secrets", "registry-password", "DEPLOY_SSH_KEY_FILE"):
        assert written in last["run"]


def test_only_the_gateway_secrets_are_handed_to_ansible() -> None:
    """`toJSON(secrets)` contient tous les secrets du dépôt : write-secrets.py ne garde que
    ceux qui portent le préfixe APIGW_SECRET_, et le reste ne sort jamais du processus."""
    workflow = load(TEMPLATES / ".github" / "workflows" / "deploy-stack.yml")

    step = next(step for _, step in steps(workflow) if step.get("name") == "Préparer les secrets")
    assert "toJSON(secrets)" in step["env"]["SECRETS_JSON"]
    assert "write-secrets.py" in step["run"]
    script = (TEMPLATES / "deploy" / "write-secrets.py").read_text(encoding="utf-8")
    assert 'PREFIX = "APIGW_SECRET_"' in script


def test_secrets_reach_a_step_only_through_its_environment() -> None:
    """Un secret dans `run:` finirait dans les journaux de la machine ; dans `with:`, on ne
    l'accepte que pour le jeton de lecture du dépôt de la gateway."""
    for path in [REUSABLE, *TEMPLATE_WORKFLOWS]:
        for job_name, step in steps(load(path)):
            for key, value in (step.get("with") or {}).items():
                if "secrets." in str(value):
                    assert key == "token", f"{path.name} : {job_name} : with.{key}"
                    assert "APIGW_GATEWAY_TOKEN" in str(value) or "gateway_token" in str(value)


# ==================================================================== le workflow réutilisable


def reusable_inputs() -> dict[str, Any]:
    return triggers(load(REUSABLE))["workflow_call"]["inputs"]


def test_the_reusable_workflow_validates_with_the_python_of_the_image() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    image_version = re.search(r"^FROM python:(\d+\.\d+)", dockerfile, flags=re.MULTILINE)
    assert image_version
    setup = next(
        step
        for _, step in steps(load(REUSABLE))
        if str(step.get("uses", "")).startswith("actions/setup-python")
    )

    assert setup["with"]["python-version"] == image_version.group(1)


def test_the_reusable_workflow_runs_the_check_command_with_the_production_switches() -> None:
    workflow = load(REUSABLE)

    step = next(step for _, step in steps(workflow) if "apigw check" in step.get("run", ""))
    assert step["env"]["ALLOW_PYTHON_TRANSFORM"] == "${{ inputs.allow_python_transform }}"
    assert "${CONFIG_PATH}" in step["run"]
    assert reusable_inputs()["allow_python_transform"]["default"] is False  # comme la production


@pytest.mark.parametrize("path", [CI, *TEMPLATE_WORKFLOWS], ids=ids([CI, *TEMPLATE_WORKFLOWS]))
def test_callers_pass_only_inputs_and_secrets_the_reusable_workflow_declares(path: Path) -> None:
    declared_inputs = reusable_inputs()
    declared_secrets = triggers(load(REUSABLE))["workflow_call"]["secrets"]
    calls = [
        job for job in load(path)["jobs"].values() if "validate-config.yml" in job.get("uses", "")
    ]
    if path == CI:
        assert calls, "la CI essaie le workflow réutilisable"

    for call in calls:
        assert set(call.get("with", {})) <= set(declared_inputs), path.name
        assert set(call.get("secrets", {})) <= set(declared_secrets), path.name
        required = {name for name, spec in declared_inputs.items() if spec.get("required")}
        assert required <= set(call.get("with", {})), path.name


def test_the_ci_tries_the_reusable_workflow_and_the_deployment_files() -> None:
    ci = load(CI)

    assert ci["jobs"]["config-workflow"]["uses"] == "./.github/workflows/validate-config.yml"
    assert set(ci["jobs"]["image"]["needs"]) >= {"test", "deployment", "config-workflow"}
    script = "\n".join(shell_blocks(ci))
    for tool in ("yamllint", "actionlint", "shellcheck", "ansible-lint", "ansible-playbook"):
        assert tool in script, tool
    assert "deployment/routes-repo/.github/workflows/*.yml" in script
    assert "deployment/routes-repo/deploy/*.sh" in script


# ===================================================================== les variables du dépôt


def documented(readme: Path) -> str:
    assert readme.is_file(), f"{readme.relative_to(ROOT)} manque"
    return readme.read_text(encoding="utf-8")


def template_reads(context: str) -> set[str]:
    names: set[str] = set()
    for path in TEMPLATE_WORKFLOWS:
        names |= referenced(path.read_text(encoding="utf-8"), context)
    return names


def test_the_templates_read_only_variables_and_secrets_with_the_gateway_prefix() -> None:
    for context in ("vars", "secrets"):
        for name in template_reads(context):
            assert name.startswith("APIGW_"), f"{context}.{name}"


@pytest.mark.parametrize("context", ["vars", "secrets"])
def test_every_variable_and_secret_the_templates_read_is_documented(context: str) -> None:
    readme = documented(TEMPLATES / "README.md")

    for name in sorted(template_reads(context)):
        assert f"`{name}`" in readme, f"{context}.{name} n'est pas documenté dans le README"


def test_the_readme_documents_no_variable_the_templates_do_not_read() -> None:
    """Une variable documentée mais ignorée par les workflows fait croire à un réglage inopérant."""
    readme = documented(TEMPLATES / "README.md")
    read = template_reads("vars") | template_reads("secrets")
    dynamic = {"APIGW_SECRET_"}  # préfixe : un secret par route qui en a besoin

    mentioned = set(re.findall(r"`(APIGW_[A-Z0-9_]+)`", readme))

    for name in sorted(mentioned - read):
        assert name in dynamic or name.startswith("APIGW_SECRET_"), (
            f"{name} est documenté mais aucun workflow ne le lit"
        )


def test_inputs_of_the_deploy_scripts_are_set_by_the_workflows() -> None:
    """Chaque variable que prepare-ssh.sh attend est donnée par l'étape qui l'appelle."""
    script = (TEMPLATES / "deploy" / "prepare-ssh.sh").read_text(encoding="utf-8")
    expected = set(
        re.findall(r"\$\{(DEPLOY_HOST|DEPLOY_USER|SSH_KEY|KNOWN_HOSTS|SSH_PORT):-", script)
    )
    assert expected == {"DEPLOY_HOST", "DEPLOY_USER", "SSH_KEY", "KNOWN_HOSTS", "SSH_PORT"}

    for name in ("deploy-config.yml", "deploy-stack.yml"):
        workflow = load(TEMPLATES / ".github" / "workflows" / name)
        job = workflow["jobs"]["deploy"]
        prepare = next(step for step in job["steps"] if step.get("name") == "Préparer SSH")
        given = set(job["env"]) | set(prepare["env"])
        assert expected <= given, f"{name} : {expected - given}"


def test_the_ansible_inventory_reads_only_what_the_workflow_and_prepare_ssh_provide() -> None:
    inventory = (TEMPLATES / "deploy" / "inventory.yml").read_text(encoding="utf-8")
    read = set(re.findall(r"lookup\('env', '([A-Z_]+)'\)", inventory))
    prepare = (TEMPLATES / "deploy" / "prepare-ssh.sh").read_text(encoding="utf-8")
    printed = set(re.findall(r'^echo "([A-Z_]+)=', prepare, flags=re.MULTILINE))
    workflow = load(TEMPLATES / ".github" / "workflows" / "deploy-stack.yml")
    given = set(workflow["jobs"]["deploy"]["env"]) | printed

    assert read == {
        "DEPLOY_HOST",
        "DEPLOY_USER",
        "SSH_PORT",
        "DEPLOY_SSH_KEY_FILE",
        "DEPLOY_KNOWN_HOSTS_FILE",
    }
    assert read <= given, read - given


def test_the_workflow_scripts_exist_and_the_paths_agree() -> None:
    for path in TEMPLATE_WORKFLOWS:
        for script in shell_blocks(load(path)):
            for name in re.findall(r"deploy/([A-Za-z0-9._-]+\.(?:sh|py|yml))", script):
                assert (TEMPLATES / "deploy" / name).is_file(), f"{path.name} : deploy/{name}"
    deploy_stack = (TEMPLATES / ".github/workflows/deploy-stack.yml").read_text(encoding="utf-8")
    assert "gateway/deployment/ansible/deploy.yml" in deploy_stack
    assert (ANSIBLE / "deploy.yml").is_file()


# ==================================================================== le rôle Ansible et ses variab


# Lu par deploy.yml (le play), donc hors des valeurs par défaut du rôle, que le play ne voit pas.
PLAYBOOK_SETTINGS = {"apigw_become"}


def role_defaults() -> dict[str, Any]:
    return load(ROLE / "defaults" / "main.yml")


def walk_keys(node: Any) -> set[str]:
    if isinstance(node, dict):
        found = set(map(str, node))
        for value in node.values():
            found |= walk_keys(value)
        return found
    if isinstance(node, list):
        return set().union(*(walk_keys(item) for item in node)) if node else set()
    return set()


def role_task_files() -> list[Path]:
    return [
        ROLE / "tasks" / "main.yml",
        ROLE / "templates" / "env.j2",
        ANSIBLE / "deploy.yml",
    ]


def variables_used(text: str) -> set[str]:
    return set(re.findall(r"\bapigw_[a-z0-9_]+\b", text))


def test_every_role_variable_that_is_read_is_defined_somewhere() -> None:
    """Défaut du rôle, résultat d'une tâche (`register`, `set_fact`) ou variable locale (`vars`)."""
    defined = set(role_defaults())
    for path in (ROLE / "tasks" / "main.yml",):
        tasks = yaml.safe_load(path.read_text(encoding="utf-8"))
        for task in tasks:
            defined |= {str(name) for name in (task.get("vars") or {})}
            defined |= {str(name) for name in (task.get("ansible.builtin.set_fact") or {})}
            if "register" in task:
                defined.add(task["register"])
    defined |= PLAYBOOK_SETTINGS

    used: set[str] = set()
    for path in role_task_files():
        used |= variables_used(path.read_text(encoding="utf-8"))

    assert used - defined == set()


def test_every_default_of_the_role_is_used() -> None:
    """Un réglage jamais lu est une promesse non tenue."""
    text = "\n".join(path.read_text(encoding="utf-8") for path in role_task_files())
    text += (ROLE / "defaults" / "main.yml").read_text(encoding="utf-8")

    for name in role_defaults():
        reads = [line for line in text.splitlines() if re.search(rf"\b{name}\b", line)]
        reads = [line for line in reads if not line.startswith(f"{name}:")]
        assert reads, f"{name} n'est lu nulle part"


@pytest.mark.parametrize(
    "path",
    [
        TEMPLATES / "deploy" / "vars.yml",
        ANSIBLE / "vars.example.yml",
        TEMPLATES / ".github" / "workflows" / "deploy-stack.yml",
    ],
    ids=["vars.yml", "vars.example.yml", "deploy-stack.yml"],
)
def test_only_role_settings_are_given_to_the_playbook(path: Path) -> None:
    """Un réglage mal orthographié serait ignoré en silence : Ansible accepte toute variable."""
    names = set(re.findall(r"\b(apigw_[a-z0-9_]+)\b", path.read_text(encoding="utf-8")))
    known = set(role_defaults()) | PLAYBOOK_SETTINGS

    assert names <= known, names - known


def test_the_stack_workflow_overrides_only_settings_that_exist_in_the_role() -> None:
    script = "\n".join(shell_blocks(load(TEMPLATES / ".github" / "workflows" / "deploy-stack.yml")))
    passed = set(re.findall(r'-e "?(apigw_[a-z_]+)=', script))

    assert passed == {
        "apigw_dir",
        "apigw_port",
        "apigw_image_tag",
        "apigw_allow_python_transform",
        "apigw_secrets_src",
        "apigw_registry_password_file",
    }
    assert passed <= set(role_defaults())


def test_no_secret_value_is_ever_a_playbook_variable() -> None:
    """Ansible interpréterait `{{ … }}`, convertirait `true` ou `null`, et afficherait une partie
    du fichier de variables dans un message d'erreur : les secrets sont des fichiers."""
    defaults = role_defaults()

    assert "apigw_secrets" not in defaults
    assert "apigw_registry_password" not in defaults
    assert defaults["apigw_secrets_src"] == ""
    assert defaults["apigw_registry_password_file"] == ""


def secret_tasks() -> list[dict[str, Any]]:
    tasks = load_tasks()
    return [
        task
        for task in tasks
        if re.search(r"secret|password|login|registre", str(task.get("name", "")), re.IGNORECASE)
        and ("ansible.builtin.copy" in task or "ansible.builtin.command" in task)
    ]


def load_tasks() -> list[dict[str, Any]]:
    tasks = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text(encoding="utf-8"))
    assert isinstance(tasks, list)
    return tasks


def test_tasks_that_handle_secret_values_hide_their_output() -> None:
    tasks = secret_tasks()
    assert len(tasks) >= 2, "la copie des secrets et la connexion au registre"

    for task in tasks:
        assert task.get("no_log") is True, task["name"]


def test_the_secret_files_are_copied_byte_for_byte_and_closed_to_other_users() -> None:
    copy = next(
        task
        for task in load_tasks()
        if "secrets" in str(task.get("name", "")).lower() and "ansible.builtin.copy" in task
    )

    arguments = copy["ansible.builtin.copy"]
    assert arguments["src"] == "{{ item.path }}"  # le contenu n'est jamais lu par Ansible
    assert arguments["mode"] == "0400"
    assert arguments["owner"] == "{{ apigw_uid }}"  # l'utilisateur du conteneur, lui seul lit
    assert arguments["group"] == "{{ apigw_gid }}"
    assert copy.get("diff") is False


def test_the_environment_file_never_contains_a_secret() -> None:
    template = (ROLE / "templates" / "env.j2").read_text(encoding="utf-8")

    assert "secret" in template.lower()  # le commentaire qui dit où ils sont
    assert "password" not in template.lower() and "token" not in template.lower()
    assert "apigw_secrets" not in template


def test_the_role_asks_for_nothing_the_gateway_does_not_read() -> None:
    """Le `.env` ne contient que des réglages que le docker-compose.yml transmet."""
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    template = (ROLE / "templates" / "env.j2").read_text(encoding="utf-8")

    for name in re.findall(r"^([A-Z][A-Z0-9_]+)=", template, flags=re.MULTILINE):
        assert name in compose, name
