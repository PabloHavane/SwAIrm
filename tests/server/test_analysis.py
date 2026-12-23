"""One case per sensitive-action rule and per way around it (ADR 0006)."""

import pytest

from swairm_server.analysis import (
    ABSENT,
    Analysis,
    Change,
    analyse,
    named_by_ci,
    secrets_in,
)


def _analyse(*changes: Change | str, text: str = "", **options: object) -> Analysis:
    listed = [Change(c) if isinstance(c, str) else c for c in changes]
    limits = {"max_lines": 1000, "max_deleted_files": 20}
    return analyse(listed, text, **{**limits, **options})  # type: ignore[arg-type]


def test_ordinary_code_matches_no_rule() -> None:
    result = _analyse("src/app/main.py", "docs/guide.md", "web/app.js", "src/latest.py")
    assert (result.rules, result.sensitive, result.files) == ((), False, 4)


@pytest.mark.parametrize(
    ("path", "rule"),
    [
        (".github/workflows/ci.yml", "S1"),
        (".gitlab-ci.yml", "S1"),
        (".forgejo/workflows/a.yml", "S1"),
        ("pyproject.toml", "S2"),
        ("web/package.json", "S2"),
        ("uv.lock", "S2"),
        ("go.mod", "S2"),
        ("CLAUDE.md", "S3"),
        ("docs/AGENTS.md", "S3"),
        (".claude/settings.json", "S3"),
        (".mcp.json", "S3"),
        ("LICENSE", "S4"),
        ("vendor-notes/NOTICE.txt", "S4"),
        ("tests/test_a.py", "S8"),
        (".pre-commit-config.yaml", "S8"),
        (".gitattributes", "S8"),
        ("CODEOWNERS", "S8"),
        ("Makefile", "S8"),
        ("server/Dockerfile", "S9"),
        ("compose.yml", "S9"),
        ("tools-old/install.sh", "S9"),
    ],
)
def test_default_paths(path: str, rule: str) -> None:
    result = _analyse(path)
    assert rule in result.rules
    assert result.matches[rule] == [path]


@pytest.mark.parametrize(
    "path",
    [".GitHub/workflows/a.yml", ".\uff47ithub/a.yml", "sub/.GITHUB/a.yml", ".git\u200bhub/a.yml"],
)
def test_a_lookalike_path_matches_the_same_rule(path: str) -> None:
    assert "S1" in _analyse(path).rules


def test_a_rename_is_seen_from_both_sides() -> None:
    moved = _analyse(Change(".github/ci.yml", new_mode=ABSENT), Change("ci.txt", old_mode=ABSENT))
    assert "S1" in moved.rules


@pytest.mark.parametrize(
    "change",
    [
        Change("a.png", binary=True),
        Change("link", old_mode=ABSENT, new_mode="120000"),
        Change("run.py", new_mode="100755"),
        Change("module", old_mode=ABSENT, new_mode="160000"),
    ],
)
def test_what_a_diff_does_not_show_is_sensitive(change: Change) -> None:
    assert _analyse(change).rules == ("S5",)


def test_license_headers_count_as_legal_text() -> None:
    assert _analyse("a.py", text="-# SPDX-License-Identifier: AGPL-3.0-only").rules == ("S4",)


def test_the_projects_own_patterns_only_add() -> None:
    result = _analyse("src/Security/x.py", "uv.lock", project_patterns=["src/security/*"])
    assert result.rules == ("S2", "S6")
    # Accents are compared alike on both sides, however they are encoded.
    for pattern in ("priv\u00e9/*", "prive\u0301/*"):
        assert _analyse("priv\u00e9/x.py", project_patterns=[pattern]).rules == ("S6",)


def test_files_that_ci_names_are_sensitive() -> None:
    names = named_by_ci("run: python build/pack.py && ./gen/run\nuses: ./actions/setup")
    for path in ("build/pack.py", "web/build/pack.py", "gen/run", "actions/setup/index.js"):
        assert _analyse(path, ci_names=names).rules == ("S8",), path
    assert _analyse("src/other.py", ci_names=names).rules == ()


def test_what_cannot_be_analysed_is_sensitive() -> None:
    assert _analyse("a.py", ci_names=None).rules == ("S7",)
    assert _analyse(".github/workflows/x.yml", ci_names=None).rules == ("S1", "S7")
    hidden = _analyse("a\u202egnp.py")
    assert hidden.rules == ("S7",)
    assert hidden.matches["S7"] == ["a\\u202egnp.py"]


def test_a_change_undone_later_still_counts() -> None:
    assert _analyse("a.py", history=[Change(".github/ci.yml")]).rules == ("S1",)


def test_large_diffs_and_mass_deletions() -> None:
    assert _analyse(Change("a.py", added=600, deleted=401)).large
    assert not _analyse(Change("a.py", added=600, deleted=400)).large
    gone = [Change(f"f{n}.py", new_mode=ABSENT) for n in range(21)]
    assert _analyse(*gone).sensitive
    assert not _analyse(*gone[:20]).sensitive


def test_credentials_are_named_by_kind_never_quoted() -> None:
    # Built here, so that no scanner takes this file for a leak.
    token = "ghp_" + "a1" * 18
    key = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"
    assert secrets_in(f"x = '{token}'") == ["GitHub token"]
    assert secrets_in(key) == ["private key"]
    assert secrets_in("nothing here: sk-test, ghp_short") == []
