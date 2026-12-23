"""The documentation's links lead somewhere, and its index lists every page (issue #112)."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
DOCS = ROOT / "docs"
PAGES = [
    *sorted(DOCS.rglob("*.md")),
    *(ROOT / name for name in ("README.md", "CLAUDE.md", "CHANGELOG.md", "SECURITY.md")),
    ROOT / "migrations" / "README.md",
]
LINK = re.compile(r"\]\(([^)#\s]*)(?:#([^)\s]*))?\)")
MENTION = re.compile(r"(?<![\w/.-])docs/[\w/-]+\.md")
FENCE = re.compile(r"^```.*?^```", re.MULTILINE | re.DOTALL)
DEPLOYMENT = (
    "compose.yml",
    "compose.test.yml",
    ".env.example",
    "install.sh",
    "agent.sh",
    "operator/Dockerfile",
    "operator/compose.yml",
    "operator/.env.example",
    "operator/egress/squid.conf",
    "tests/containers/operator.sh",
    "server/Dockerfile",
    "proxy/Dockerfile",
    "proxy/Caddyfile",
    ".github/ISSUE_TEMPLATE/decision.yml",
)
SOURCES = ("server/src", "daemon/src", "shared/src", "web", "migrations")


def _anchors(page: Path) -> set[str]:
    """The anchors GitHub gives the headings of a page."""
    headings = re.findall(r"^#+ (.+)$", FENCE.sub("", page.read_text("utf-8")), re.MULTILINE)
    texts = (re.sub(r"\[([^]]*)\]\([^)]*\)", r"\1", heading) for heading in headings)
    return {re.sub(r"[^\w\- ]", "", text.strip().lower()).replace(" ", "-") for text in texts}


@pytest.mark.parametrize("page", PAGES, ids=lambda page: str(page.relative_to(ROOT)))
def test_links_lead_somewhere(page: Path) -> None:
    broken = []
    for target, anchor in LINK.findall(FENCE.sub("", page.read_text("utf-8"))):
        if re.match(r"[a-z]+:", target):
            continue
        found = page.parent / target if target else page
        if not found.exists() or (
            anchor and found.suffix == ".md" and anchor not in _anchors(found)
        ):
            broken.append(f"{target}#{anchor}")
    assert not broken


def test_the_index_lists_every_page() -> None:
    listed = {
        (DOCS / target).resolve() for target, _ in LINK.findall((DOCS / "README.md").read_text())
    }
    decisions = DOCS / "decisions"
    listed |= {
        (decisions / target).resolve()
        for target, _ in LINK.findall((decisions / "README.md").read_text())
    }
    assert {page.resolve() for page in DOCS.rglob("*.md")} - listed == {DOCS / "README.md"}


def test_the_code_names_pages_that_exist() -> None:
    files = [
        path
        for source in SOURCES
        for path in (ROOT / source).rglob("*")
        if path.suffix in {".py", ".js", ".html", ".css"}
    ]
    files += [ROOT / name for name in DEPLOYMENT]
    missing = {
        f"{path.relative_to(ROOT)}: {name}"
        for path in files
        for name in MENTION.findall(path.read_text("utf-8"))
        if not (ROOT / name).exists()
    }
    assert not missing
