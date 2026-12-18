"""La documentation dit vrai : liens, ancres, exemples de configuration.

Chaque exemple JSON d'un guide qui désigne un fichier de configuration (« Créez `routes/x.json` : »)
est chargé par la gateway, avec le dossier `config/` du dépôt autour de lui : un exemple que la
gateway refuserait fait échouer ces tests, comme un lien ou une ancre qui ne mène nulle part.
"""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

import pytest

from apigw.config import ConfigManager
from apigw.routes import NEVER_FORWARD_HEADERS

ROOT = Path(__file__).resolve().parent.parent
GITHUB_BLOB = "https://github.com/WokiOz/APIGATEWAY_App/blob/main/"
CONFIG_KINDS = ("routes", "auth", "clients", "schemas")
CONFIG_PATH = re.compile(r"`((?:routes|auth|clients|schemas)/[A-Za-z0-9._/-]+\.json)`")


def markdown_files() -> list[Path]:
    files = [ROOT / "README.md", ROOT / "config" / "README.md"]
    files += sorted((ROOT / "docs").glob("*.md"))
    files += sorted((ROOT / "deployment").rglob("*.md"))
    return files


def name(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


FILES = markdown_files()
IDS = [name(path) for path in FILES]


# ------------------------------------------------------------------------------ lecture du Markdown


@dataclass(frozen=True)
class Fence:
    language: str
    body: str
    paragraph: str  # le paragraphe qui précède le bloc : « Créez `routes/x.json` : »


@dataclass(frozen=True)
class Document:
    headings: list[str]
    fences: list[Fence]
    prose: str  # le texte sans les blocs de code
    closed: bool  # tous les blocs de code sont refermés


FENCE_LINE = re.compile(r"^\s*(`{3,})(\w*)\s*$")


def parse(path: Path) -> Document:
    headings: list[str] = []
    fences: list[Fence] = []
    prose: list[str] = []
    paragraph: list[str] = []
    last_paragraph = ""
    open_fence: tuple[str, str, list[str], str] | None = None  # marque, langue, lignes, paragraphe
    for line in path.read_text(encoding="utf-8").splitlines():
        match = FENCE_LINE.match(line)
        if open_fence:
            marker, language, body, before = open_fence
            if match and match.group(1) == marker and not match.group(2):
                fences.append(Fence(language, "\n".join(body), before))
                open_fence = None
            else:
                body.append(line)
            continue
        if match:
            last_paragraph = "\n".join(paragraph) or last_paragraph
            paragraph = []
            open_fence = (match.group(1), match.group(2), [], last_paragraph)
            continue
        if not line.strip():
            if paragraph:
                last_paragraph = "\n".join(paragraph)
            paragraph = []
        else:
            paragraph.append(line)
            last_paragraph = ""  # un texte qui suit le bloc précédent n'est plus « avant » un bloc
        prose.append(line)
        heading = re.match(r"^(#{1,6})\s+(.+?)\s*$", line)
        if heading:
            headings.append(heading.group(2))
    return Document(headings, fences, "\n".join(prose), open_fence is None)


def slug(heading: str) -> str:
    """L'ancre que GitHub donne à un titre : minuscules, sans ponctuation, espaces en tirets."""
    text = re.sub(r"`([^`]*)`", r"\1", heading)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"[^\w\- ]", "", text.strip().lower())
    return text.replace(" ", "-")


def anchors(path: Path) -> set[str]:
    seen: dict[str, int] = {}
    found: set[str] = set()
    for heading in parse(path).headings:
        base = slug(heading)
        count = seen.get(base, 0)
        found.add(base if count == 0 else f"{base}-{count}")
        seen[base] = count + 1
    return found


def links(path: Path) -> list[str]:
    prose = re.sub(r"`[^`\n]*`", "``", parse(path).prose)
    return re.findall(r"\[[^\]]*\]\(([^)\s]+)\)", prose)


# ------------------------------------------------------------------------------ liens et ancres


def test_the_slug_matches_the_anchors_github_gives() -> None:
    assert slug("Authentification vers l'amont") == "authentification-vers-lamont"
    assert slug("Sécurité des appels entrants") == "sécurité-des-appels-entrants"
    assert slug("Écrire une route") == "écrire-une-route"
    assert slug("Les motifs de `routes`") == "les-motifs-de-routes"
    assert slug("Auth en 2 étapes (`token_exchange`)") == "auth-en-2-étapes-token_exchange"
    assert slug("Où le jeton est posé (`inject`)") == "où-le-jeton-est-posé-inject"
    assert slug("Ne pas retélécharger (`ETag`, `304`)") == "ne-pas-retélécharger-etag-304"


def test_a_repeated_heading_gets_a_numbered_anchor() -> None:
    found = anchors(ROOT / "README.md")

    assert {"dépannage", "dépannage-1"} <= found


@pytest.mark.parametrize("path", FILES, ids=IDS)
def test_every_code_block_is_closed(path: Path) -> None:
    assert parse(path).closed, f"un bloc de code n'est pas refermé dans {name(path)}"


@pytest.mark.parametrize("path", FILES, ids=IDS)
def test_every_relative_link_and_anchor_exists(path: Path) -> None:
    for target in links(path):
        if re.match(r"^(https?:|mailto:)", target):
            continue
        file_part, _, anchor = target.partition("#")
        destination = (path.parent / file_part).resolve() if file_part else path
        assert destination.exists(), f"{name(path)} : lien mort vers {target}"
        if anchor and destination.suffix == ".md":
            assert anchor in anchors(destination), f"{name(path)} : ancre morte {target}"


@pytest.mark.parametrize("path", FILES, ids=IDS)
def test_links_to_this_repository_on_github_point_to_existing_files(path: Path) -> None:
    """Le README du dépôt de routes vit ailleurs : il cite ce dépôt par adresse absolue."""
    for target in links(path):
        if not target.startswith(GITHUB_BLOB):
            continue
        file_part, _, anchor = target.removeprefix(GITHUB_BLOB).partition("#")
        destination = ROOT / file_part
        assert destination.is_file(), f"{name(path)} : {target} n'existe pas dans ce dépôt"
        if anchor and destination.suffix == ".md":
            assert anchor in anchors(destination), f"{name(path)} : ancre morte {target}"


def test_every_guide_is_listed_in_the_readme() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    guides = [
        *sorted((ROOT / "docs").glob("*.md")),
        ROOT / "deployment" / "README.md",
        ROOT / "deployment" / "routes-repo" / "README.md",
        ROOT / "config" / "README.md",
    ]

    for guide in guides:
        assert f"]({name(guide)})" in readme, f"{name(guide)} n'est pas dans l'index du README"


def test_there_are_the_five_guides_the_specification_asks_for() -> None:
    assert sorted(path.name for path in (ROOT / "docs").glob("*.md")) == [
        "ajouter-une-route.md",
        "deploiement.md",
        "fichiers-deposes.md",
        "fournisseurs-auth.md",
        "securite.md",
    ]


# ------------------------------------------------------------------------------ exemples JSON


def json_blocks() -> list[tuple[Path, Fence]]:
    return [
        (path, fence) for path in FILES for fence in parse(path).fences if fence.language == "json"
    ]


@pytest.mark.parametrize(
    ("path", "fence"),
    json_blocks(),
    ids=[f"{name(path)}:{fence.body[:30]!r}" for path, fence in json_blocks()],
)
def test_every_json_block_is_valid_json(path: Path, fence: Fence) -> None:
    """Un document JSON, ou plusieurs variantes d'un champ, une par ligne."""
    try:
        json.loads(fence.body)
    except ValueError:
        try:
            for line in fence.body.splitlines():
                json.loads(line)
        except ValueError as exc:
            pytest.fail(f"{name(path)} : bloc json invalide ({exc}) : {fence.body[:60]!r}")


def configuration_examples() -> dict[str, tuple[str, str]]:
    """Pour chaque bloc qui suit « `routes/x.json` » : fichier -> (document, contenu)."""
    examples: dict[str, tuple[str, str]] = {}
    for path, fence in json_blocks():
        found = CONFIG_PATH.findall(fence.paragraph)
        if not found:
            continue
        target = found[-1]
        if target in examples and json.loads(examples[target][1]) != json.loads(fence.body):
            pytest.fail(f"{target} est décrit deux fois, différemment ({name(path)})")
        examples[target] = (name(path), fence.body)
    return examples


def test_the_guides_show_configuration_files() -> None:
    examples = configuration_examples()

    assert {
        "routes/github/team-members.json",
        "clients/portail.json",
        "auth/github.json",
        "auth/rundeck.json",
        "auth/jenkins.json",
        "auth/legacy-api.json",
        "auth/aria.json",
        "auth/aria-api-token.json",
        "routes/rundeck-api/projects.json",
        "routes/aria/networks.json",
        "schemas/inventaire-serveurs.json",
        "routes/inventaire/serveurs.json",
        "routes/inventaire/serveurs-prod.json",
    } <= set(examples)


def test_every_configuration_example_is_accepted_by_the_gateway(tmp_path: Path) -> None:
    """Les exemples des guides, posés dans une copie de `config/`, sont tous chargés sans erreur."""
    config = tmp_path / "config"
    shutil.copytree(ROOT / "config", config, ignore=shutil.ignore_patterns("*.md"))
    examples = configuration_examples()
    for relative, (_, content) in examples.items():
        target = config / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content + "\n", encoding="utf-8")

    manager = ConfigManager(config, allow_python=False)
    snapshot = manager.reload()

    assert manager.available
    assert [(error.file, error.message) for error in snapshot.errors] == []
    loaded = {
        item.file
        for group in (snapshot.routes, snapshot.auth.values(), snapshot.clients.values())
        for item in group
    } | {schema.file for schema in snapshot.schemas.values()}
    assert set(examples) <= loaded, set(examples) - loaded


def test_the_example_of_the_add_a_route_guide_matches_its_announced_output(tmp_path: Path) -> None:
    """Le guide montre ce que `python -m apigw check .` affiche : on le vérifie pour de bon."""
    config = tmp_path / "config"
    shutil.copytree(ROOT / "config", config, ignore=shutil.ignore_patterns("*.md"))
    for relative in ("routes/github/team-members.json", "clients/portail.json"):
        content = configuration_examples()[relative][1]
        (config / relative).write_text(content + "\n", encoding="utf-8")

    snapshot = ConfigManager(config).reload()

    shown = (
        f"{len(snapshot.routes)} route(s), {len(snapshot.auth)} fournisseur(s) "
        f"d'authentification, {len(snapshot.clients)} consommateur(s) et "
        f"{len(snapshot.schemas)} schéma(s) valides, {len(snapshot.errors)} erreur(s)"
    )
    assert shown in (ROOT / "docs" / "ajouter-une-route.md").read_text(encoding="utf-8")


# ------------------------------------------------------------------------- ce que disent les guides


def text_of(*parts: str) -> str:
    return "\n".join(
        (ROOT.joinpath(*part.split("/"))).read_text(encoding="utf-8") for part in parts
    )


def test_the_security_page_lists_every_header_that_never_reaches_the_upstream() -> None:
    page = text_of("docs/securite.md").lower()
    sensitive = {"authorization", "proxy-authorization", "x-api-key", "x-admin-key", "cookie"}

    assert sensitive <= set(NEVER_FORWARD_HEADERS)
    for header in sorted(sensitive):
        assert header in page, f"docs/securite.md ne cite pas {header}"


def test_the_guides_use_the_names_of_the_workflows() -> None:
    """Les trois workflows se citent par leur nom : un renommage doit se voir dans les guides."""
    workflows = {
        "validate.yml": "Valider la configuration",
        "deploy-config.yml": "Déployer la configuration",
        "deploy-stack.yml": "Déployer la pile",
    }
    readme = text_of("deployment/routes-repo/README.md")

    for filename, title in workflows.items():
        header = (ROOT / "deployment/routes-repo/.github/workflows" / filename).read_text(
            encoding="utf-8"
        )
        assert header.startswith(f"name: {title}\n"), filename
        assert title in readme, f"{title} n'est pas dans le README du dépôt de routes"


def test_every_secret_reference_in_an_example_is_a_valid_secret_name() -> None:
    """Dans un bloc de code (qu'on copie) : un nom que la gateway lirait (lettres, chiffres, `_`).
    Le texte, lui, peut montrer une référence refusée pour expliquer pourquoi."""
    for path in FILES:
        for fence in parse(path).fences:
            for reference in re.findall(r"\$\{secret:([^}]*)\}", fence.body):
                if reference in {"NOM", "NOM_DU_SECRET"}:
                    continue
                assert re.fullmatch(r"[A-Za-z0-9_]{1,64}", reference), f"{name(path)} : {reference}"


# ------------------------------------------------------------------------------ rien de sensible


SECRET_LOOKING = [
    r"\bghp_[A-Za-z0-9]{20,}",
    r"\bgithub_pat_[A-Za-z0-9_]{20,}",
    r"\bgh[osu]_[A-Za-z0-9]{20,}",
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    r"\bAKIA[0-9A-Z]{16}\b",
    r"\bxox[baprs]-[A-Za-z0-9-]{10,}",
    r"\beyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}",
    r"\bBearer [A-Za-z0-9._~+/-]{24,}",
]


@pytest.mark.parametrize("path", FILES, ids=IDS)
def test_no_document_contains_a_value_that_looks_like_a_secret(path: Path) -> None:
    text = path.read_text(encoding="utf-8")

    for pattern in SECRET_LOOKING:
        assert not re.search(pattern, text), f"{name(path)} : {pattern}"


@pytest.mark.parametrize("path", FILES, ids=IDS)
def test_documents_contain_no_real_email_address(path: Path) -> None:
    """Les exemples utilisent `example.com` : jamais l'adresse de quelqu'un."""
    text = re.sub(r"https?://\S+", "", path.read_text(encoding="utf-8"))

    addresses = re.findall(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", text)

    assert [a for a in addresses if not a.endswith(("example.com", "example.org"))] == []
