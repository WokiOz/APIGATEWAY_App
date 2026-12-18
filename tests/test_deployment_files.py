"""Les fichiers de déploiement disent la même chose que le code.

Une variable ajoutée à `Settings` sans l'être dans `.env.example`, le compose ou le README, ou une
valeur par défaut qui diverge d'un fichier à l'autre, fait échouer ces tests : la documentation ne
dérive pas en silence.
"""

import re
from pathlib import Path

import pytest

from apigw.settings import Settings

ROOT = Path(__file__).resolve().parent.parent
SETTINGS_SOURCE = (ROOT / "apigw" / "settings.py").read_text()

# L'image fixe ces variables (chemins du conteneur, adresse d'écoute) : le compose n'a pas à les
# transmettre, et `.env.example` ne les propose que pour un lancement natif.
IMAGE_FIXED = {"HOST", "CONFIG_DIR", "CERTS_DIR", "SECRETS_DIR", "FILES_DIR", "CACHE_DIR"}


def settings_variables() -> list[str]:
    """Les variables que `Settings.from_env` lit, relevées dans son code source."""
    found = re.findall(
        r'(?:_int|_bool)\(\s*env,\s*"([A-Z0-9_]+)"|env\.get\("([A-Z0-9_]+)"', SETTINGS_SOURCE
    )
    return sorted({name for pair in found for name in pair if name})


def env_example() -> dict[str, str]:
    """`NOM=valeur` de `.env.example`, actif ou en commentaire (sans le commentaire de fin)."""
    values: dict[str, str] = {}
    for line in (ROOT / ".env.example").read_text().splitlines():
        match = re.match(r"^#?\s*([A-Z][A-Z0-9_]*)=(\S*)", line)
        if match:
            values[match.group(1)] = match.group(2)
    return values


def compose_environment() -> dict[str, str | None]:
    """`NOM: ${NOM:-défaut}` de la section `environment:` du compose (défaut, ou None)."""
    values: dict[str, str | None] = {}
    for line in (ROOT / "docker-compose.yml").read_text().splitlines():
        match = re.match(r"^\s+([A-Z][A-Z0-9_]*): \$\{([A-Z][A-Z0-9_]*)(?::-([^}]*))?\}\s*$", line)
        if match:
            assert match.group(1) == match.group(2), (
                f"{match.group(1)} lit la variable {match.group(2)}"
            )
            values[match.group(1)] = match.group(3)
    return values


def test_the_settings_are_found_in_the_source():
    names = settings_variables()
    assert {"PORT", "LOG_LEVEL", "ALLOW_PYTHON_TRANSFORM", "PYTHON_TRANSFORM_MB"} <= set(names)
    assert len(names) == len(Settings.__dataclass_fields__)  # une variable par réglage


@pytest.mark.parametrize("name", settings_variables())
def test_every_setting_is_listed_in_env_example(name):
    assert name in env_example(), f"{name} manque dans .env.example"


@pytest.mark.parametrize("name", settings_variables())
def test_every_setting_is_listed_in_the_readme_table(name):
    readme = (ROOT / "README.md").read_text()
    assert re.search(rf"^\| `{name}` \|", readme, re.MULTILINE), f"{name} manque dans le README"


@pytest.mark.parametrize("name", [n for n in settings_variables() if n not in IMAGE_FIXED])
def test_the_compose_passes_every_tunable_setting_to_the_container(name):
    assert name in compose_environment(), f"{name} n'atteint pas le conteneur (docker-compose.yml)"


@pytest.mark.parametrize("name", sorted(compose_environment()))
def test_the_compose_defaults_are_the_defaults_of_the_code(name):
    default = compose_environment()[name]
    assert default is not None, f"{name} : le compose doit donner une valeur par défaut"
    assert Settings.from_env({name: default}) == Settings.from_env({}), (
        f"{name}: le défaut du compose ({default}) n'est pas celui du code"
    )


@pytest.mark.parametrize("name", [n for n in settings_variables() if n in env_example()])
def test_the_values_shown_in_env_example_are_the_defaults_of_the_code(name):
    value = env_example()[name]
    assert Settings.from_env({name: value}) == Settings.from_env({}), (
        f"{name}={value} dans .env.example n'est pas le défaut du code"
    )


def test_the_compose_variables_are_all_settings():
    assert set(compose_environment()) <= set(settings_variables())


def test_the_image_fixes_the_container_paths_the_compose_mounts():
    dockerfile = (ROOT / "Dockerfile").read_text()
    compose = (ROOT / "docker-compose.yml").read_text()
    for variable, mount in {
        "CONFIG_DIR": "/code/config",
        "CERTS_DIR": "/code/certs",
        "SECRETS_DIR": "/code/secrets",
        "FILES_DIR": "/code/files",
        "CACHE_DIR": "/code/cache",
    }.items():
        assert f"{variable}={mount}" in dockerfile
        assert f":{mount}" in compose
