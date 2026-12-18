"""Les motifs de chemin des consommateurs : ``*`` remplace n'importe quelle suite de caractères."""

import time

import pytest

from apigw.routes import glob_match, glob_parts


def matches(pattern: str, path: str) -> bool:
    return glob_match(glob_parts(pattern), path)


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        # sans étoile : le chemin exact, rien d'autre
        ("/github/rate", "/github/rate", True),
        ("/github/rate", "/github/rates", False),
        ("/github/rate", "/github/rat", False),
        ("/github/rate", "/github/rate/", False),
        ("/github/rate", "/GITHUB/rate", False),  # la casse compte
        # une étoile finale : tout un préfixe, à n'importe quelle profondeur
        ("/github/*", "/github/orgs/acme/repos", True),
        ("/github/*", "/github/x", True),
        ("/github/*", "/github/", True),
        ("/github/*", "/github", False),  # sans le / : ce n'est pas sous /github/
        ("/github/*", "/githubx/y", False),
        ("/github/*", "/other/github/x", False),
        ("/*", "/", True),
        ("/*", "/anything/at/all", True),
        # une étoile au milieu ou au début
        ("/github/*/repos", "/github/orgs/acme/repos", True),
        ("/github/*/repos", "/github/acme/repos", True),
        ("/github/*/repos", "/github/acme/repos/extra", False),
        ("/github/*/repos", "/github//repos", True),  # * peut être vide
        ("/*/export", "/rundeck/prod/export", True),
        ("/*/export", "/export", False),
        ("*", "", True),
        ("*", "/x", True),
        # le motif /rundeck/projects/prod/* ne donne pas accès aux autres projets
        ("/rundeck/projects/prod/*", "/rundeck/projects/prod/jobs", True),
        ("/rundeck/projects/prod/*", "/rundeck/projects/dev/jobs", False),
        ("/rundeck/projects/prod/*", "/rundeck/projects/production/jobs", False),
        # plusieurs étoiles : les morceaux du milieu doivent venir dans l'ordre
        ("/a/*/b/*/c", "/a/1/b/2/c", True),
        ("/a/*/b/*/c", "/a/b/b/c", False),  # le premier /b/ ne laisse pas de place au second
        ("/a/*/b/*/c", "/a/1/b/2/b/3/c", True),
        ("/a/*/b/*/c", "/a/1/c/2/b", False),
        ("/a/**/c", "/a/c", False),  # deux étoiles de suite : /a/ et /c restent exigés
        ("/a/**/c", "/a//c", True),
        ("/a/**/c", "/a/x/y/c", True),
        # début et fin ne se chevauchent jamais : le chemin doit les contenir tous les deux
        ("ab*ba", "aba", False),
        ("ab*ba", "abba", True),
        ("ab*ba", "ababa", True),
        ("a*a", "a", False),
        ("a*a", "aa", True),
        ("*a*", "a", True),
        ("*a*", "b", False),
        # un morceau du milieu tient avant la fin du motif ; les morceaux ne se recouvrent pas
        ("*ab*b", "ab", False),
        ("*ab*b", "abb", True),
        ("*aa*aa*", "aaa", False),
        ("*aa*aa*", "aaaa", True),
        # un saut de ligne dans le chemin est un caractère comme un autre
        ("/github/*", "/github/a\nb", True),
        ("/github/*/x", "/github/a\nb/x", True),
    ],
)
def test_matching(pattern, path, expected):
    assert matches(pattern, path) is expected


def test_the_middle_parts_are_found_leftmost_so_later_parts_keep_room():
    # « /a/b » apparaît deux fois : prendre la seconde occurrence pour le premier morceau ferait
    # échouer le morceau suivant à tort.
    assert matches("/*/a/*/z", "/x/a/y/a/z")
    assert matches("*ab*abc", "ababc")
    assert matches("*aa*aa", "aaaa")  # le plus court : aa + (rien) + aa
    assert not matches("*aa*aa", "aaa")  # les deux « aa » ne se chevauchent pas


def test_the_pattern_is_split_on_every_star_only():
    assert glob_parts("/a/*/b/*") == ("/a/", "/b/", "")
    assert glob_parts("/exact") == ("/exact",)
    assert glob_parts("*") == ("", "")
    assert glob_parts("**") == ("", "", "")


def test_regex_characters_in_a_pattern_are_plain_characters():
    assert matches("/a.b/*", "/a.b/x")
    assert not matches("/a.b/*", "/aXb/x")
    assert matches("/a+b/*", "/a+b/x")
    assert not matches("/a+b/*", "/aab/x")
    assert matches("/(a)/*", "/(a)/x")


def test_matching_stays_fast_on_hostile_patterns_and_paths():
    # Un motif à étoiles multiples sur un long chemin : pas d'explosion (aucune regex en jeu).
    pattern = "/" + "*a" * 8 + "*b"
    path = "/" + "a" * 16_000
    started = time.perf_counter()
    assert matches(pattern, path) is False
    assert time.perf_counter() - started < 1
