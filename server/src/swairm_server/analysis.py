"""What a deliverable changes, judged by the server alone (ADR 0006, docs/security.md).

``analyse`` applies the sensitive-action rules to a list of changed files. It is a pure
function: the forge module reads the changes from Git (``repository``). A rule can only add
scrutiny. Anything this module does not understand is rule S7: a human decides.
"""

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import Any, Final

# Lowercase patterns, separated by spaces. One without a slash matches the file's name in
# any directory; one that ends with a slash matches everything under a directory of that
# name; any other matches the whole path. ``*`` also matches slashes.
_PATTERNS: Final[dict[str, str]] = {
    "S1": """
        .github/ .gitlab/ .forgejo/ .gitea/ .woodpecker/ .circleci/ .buildkite/
        .gitlab-ci*.yml .gitlab-ci*.yaml .woodpecker*.yml .woodpecker*.yaml .travis.yml
        .drone.yml .cirrus.yml appveyor.yml .appveyor.yml azure-pipelines*.yml
        azure-pipelines*.yaml bitbucket-pipelines.yml jenkinsfile* renovate.json* .renovaterc*
    """,
    "S2": """
        pyproject.toml uv.lock poetry.lock pdm.lock pipfile pipfile.lock requirements*.txt
        requirements*.in constraints*.txt requirements/ setup.py setup.cfg pylock*.toml
        package.json package-lock.json npm-shrinkwrap.json yarn.lock pnpm-lock.yaml
        pnpm-workspace.yaml bun.lock bun.lockb deno.json* deno.lock .npmrc .yarnrc* go.mod go.sum
        go.work* vendor/ cargo.toml cargo.lock gemfile* *.gemspec composer.json composer.lock
        pom.xml build.gradle* settings.gradle* gradle.lockfile *.versions.toml *.csproj *.fsproj
        packages.lock.json packages.config nuget.config mix.exs mix.lock pubspec.* package.swift
        package.resolved flake.nix flake.lock environment.y*ml .python-version .tool-versions
        .nvmrc
    """,
    "S3": """
        claude*.md agents*.md gemini*.md .claude/ .mcp.json mcp.json .cursor/ .cursorrules
        .cursorignore .windsurf/ .windsurfrules .clinerules* .clinerules/ .roo/ .aider* .codex/
        .gemini/ .agents/ .continue/ .junie/ copilot-instructions.md *.prompt.md *.prompt prompts/
        skill.md
    """,
    "S4": """
        license* licence* copying* notice* copyright* patents* authors* contributors* cla.md dco*
        licenses/ legal/
    """,
    "S8": """
        tests/ test/ __tests__/ spec/ conftest.py test_*.py *_test.* *.test.* *.spec.* pytest.ini
        tox.ini noxfile.py mypy.ini .mypy.ini ruff.toml .ruff.toml .flake8 .pylintrc .coveragerc
        eslint.config.* .eslintrc* .eslintignore .prettierrc* .prettierignore biome.json*
        tsconfig*.json jest.config.* vitest.config.* playwright.config.* .golangci.* .rubocop.yml
        .editorconfig .pre-commit-config.yaml .pre-commit-hooks.yaml .husky/ .githooks/
        lefthook.yml .gitattributes .gitmodules .gitignore codeowners makefile gnumakefile *.mk
        justfile .justfile taskfile.y*ml rakefile scripts/ ci/ tools/ codecov.yml .codecov.yml
        sonar-project.properties
    """,
    "S9": """
        dockerfile* *.dockerfile containerfile* .dockerignore compose*.y*ml docker-compose*.y*ml
        docker-bake.* install*.sh install*.ps1 setup*.sh bootstrap*.sh deploy*.sh deploy/ helm/
        k8s/ kubernetes/ *.tf *.tfvars *.service ansible/ chart.yaml procfile fly.toml vercel.json
        netlify.toml alembic.ini migrations/
    """,
}
RULES: Final = {rule: tuple(patterns.split()) for rule, patterns in _PATTERNS.items()}
LICENSE_HEADER: Final = re.compile(
    r"SPDX-License-Identifier|copyright\s+(\(c\)|\u00a9|\d{4})", re.IGNORECASE
)
# Git file modes: a plain file. Others are executables, symlinks and submodules.
PLAIN: Final = "100644"
ABSENT: Final = "000000"
# Provisional technical limit: beyond it, a deliverable is not analysed (S7).
MAX_FILES: Final = 3000
# Paths shown to the human for each rule.
MAX_SHOWN: Final = 20

# Credentials with a recognizable form. Approving one would publish it: refused outright.
SECRETS: Final[dict[str, re.Pattern[str]]] = {
    "private key": re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"),
    "GitHub token": re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{60,})"),
    "GitLab token": re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}"),
    "AWS access key": re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    "Anthropic key": re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}"),
    "OpenAI key": re.compile(r"\bsk-(?:proj-|svcacct-)[A-Za-z0-9_-]{20,}"),
    "Google key": re.compile(r"\bAIza[A-Za-z0-9_-]{35}"),
    "Slack token": re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    "Stripe key": re.compile(r"\b[rs]k_live_[A-Za-z0-9]{20,}"),
    "PyPI token": re.compile(r"\bpypi-[A-Za-z0-9_-]{50,}"),
    "npm token": re.compile(r"\bnpm_[A-Za-z0-9]{36}\b"),
    "SwAIrm daemon token": re.compile(r"\bswd_[A-Za-z0-9_-]{43}"),
}


@dataclass(frozen=True)
class Change:
    """One file a deliverable changes. A rename is a deletion and an addition."""

    path: str
    old_mode: str = PLAIN
    new_mode: str = PLAIN
    added: int = 0
    deleted: int = 0
    # Git cannot show it as text.
    binary: bool = False


@dataclass(frozen=True)
class Analysis:
    rules: tuple[str, ...] = ()
    large: bool = False
    files: int = 0
    added: int = 0
    deleted: int = 0
    deleted_files: int = 0
    # The paths behind each rule, for the human; a few of each.
    matches: dict[str, list[str]] = field(default_factory=dict)

    @property
    def sensitive(self) -> bool:
        return bool(self.rules) or self.large

    def shown(self) -> dict[str, Any]:
        """For ``approval.analysis``: the server's words, but the paths are an agent's."""
        return {
            "analysed": "S7" not in self.rules,
            "files": self.files,
            "added_lines": self.added,
            "deleted_lines": self.deleted,
            "deleted_files": self.deleted_files,
            "large_diff": self.large,
            "matches": self.matches,
        }


NOT_ANALYSED: Final = Analysis(rules=("S7",))


def normalized(path: str) -> str:
    """The form compared with patterns, so that a lookalike of a guarded path matches it:
    compatibility characters folded, invisible ones removed, case ignored."""
    text = unicodedata.normalize("NFKC", path).casefold()
    text = "".join(c for c in text if unicodedata.category(c) not in ("Cf", "Mn", "Cc"))
    return "/".join(part.rstrip(" .") or part for part in text.split("/"))


def matches(path: str, pattern: str) -> bool:
    """Whether a normalized path matches a pattern."""
    if pattern.endswith("/"):
        return f"/{pattern}" in f"/{path}/"
    if "/" in pattern:
        return fnmatchcase(path, pattern)
    return fnmatchcase(path.rsplit("/", 1)[-1], pattern)


def _unreadable(path: str) -> bool:
    """Not a path a human can check."""
    return any(unicodedata.category(c) in ("Cc", "Cf", "Cs") for c in path)


def _shown(path: str) -> str:
    """The path as text a human can read and the database can store."""
    return path.encode("unicode_escape").decode() if _unreadable(path) else path


_TOKEN: Final = re.compile(r"[\w.@+/-]+")


def named_by_ci(configuration: str) -> frozenset[str]:
    """What the text of the CI configuration names that may be a file. A name that starts
    with ``./`` may be a directory (a local action): it also covers what is under it."""
    found: set[str] = set()
    for token in _TOKEN.findall(configuration):
        name = normalized(token.removeprefix("./").rstrip("/"))
        found.add(name)
        if token.startswith("./"):
            found.add(name + "/")
    return frozenset(found - {"", "/"})


def _run_by_ci(path: str, ci_names: frozenset[str]) -> bool:
    """Whether CI names this file, from the root or from any directory above it."""
    parts = path.split("/")
    return any("/".join(parts[start:]) in ci_names for start in range(len(parts))) or any(
        "/".join(parts[:end]) + "/" in ci_names for end in range(1, len(parts))
    )


def analyse(
    changes: Sequence[Change],
    changed_text: str,
    *,
    project_patterns: Iterable[str] = (),
    ci_names: frozenset[str] = frozenset(),
    history: Sequence[Change] = (),
    max_lines: int,
    max_deleted_files: int,
) -> Analysis:
    """The rules a deliverable matches: ``changes`` from its base to its last commit,
    ``changed_text`` the lines added and removed. ``history`` holds what each commit
    changes: a file changed, then restored, still reaches the forge. ``ci_names`` comes from
    ``named_by_ci``."""
    if len(changes) > MAX_FILES or len(history) > MAX_FILES:
        return NOT_ANALYSED
    found: dict[str, list[str]] = {}

    def match(rule: str, path: str) -> None:
        shown = found.setdefault(rule, [])
        if len(shown) < MAX_SHOWN and _shown(path) not in shown:
            shown.append(_shown(path))

    own = tuple(unicodedata.normalize("NFKC", p).casefold() for p in project_patterns)
    for change in (*changes, *history):
        path = normalized(change.path)
        for rule, patterns in RULES.items():
            if any(matches(path, pattern) for pattern in patterns):
                match(rule, change.path)
        if any(matches(path, pattern) for pattern in own):
            match("S6", change.path)
        if _run_by_ci(path, ci_names):
            match("S8", change.path)
        if change.binary or {change.old_mode, change.new_mode} - {ABSENT, PLAIN}:
            match("S5", change.path)
        if _unreadable(change.path):
            match("S7", change.path)
    if LICENSE_HEADER.search(changed_text):
        match("S4", "(license header)")
    gone = sum(1 for change in changes if change.new_mode == ABSENT)
    added = sum(change.added for change in changes)
    deleted = sum(change.deleted for change in changes)
    return Analysis(
        rules=tuple(sorted(found)),
        large=added + deleted > max_lines or gone > max_deleted_files,
        files=len(changes),
        added=added,
        deleted=deleted,
        deleted_files=gone,
        matches=found,
    )


def secrets_in(text: str) -> list[str]:
    """The kinds of credentials found, never their value."""
    return [kind for kind, pattern in SECRETS.items() if pattern.search(text)]
