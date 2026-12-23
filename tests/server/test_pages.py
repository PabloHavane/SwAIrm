"""The web interface's files and their protection (issue #33)."""

import re
import sys
import unicodedata
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from swairm_server import pages
from swairm_server.analysis import MAX_SHOWN
from swairm_server.app import create_app
from swairm_server.dashboard import MAX_VIEWS, MAX_VIEWS_PER_OPERATOR, Views, same_origin
from swairm_server.db import values

WEB = Path(__file__).parents[2] / "web"
# Tab and line feed, then the format characters that fonts draw: Arabic, Syriac and Kaithi
# number signs, and Egyptian joiners.
SHOWN = {0x09, 0x0A, *range(0x600, 0x606), 0x6DD, 0x70F, 0x890, 0x891, 0x8E2, 0x110BD, 0x110CD}
SHOWN |= {*range(0x13430, 0x13440)}
SOURCES = sorted(path for path in WEB.rglob("*") if path.is_file())


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("SWAIRM_WEB_DIR", str(WEB))
    return TestClient(create_app())


def test_every_page_carries_the_content_security_policy(client: TestClient) -> None:
    for path in pages.read_files(WEB):
        response = client.get(path)
        assert response.status_code == 200
        policy = response.headers["Content-Security-Policy"].split("; ")
        assert "default-src 'none'" in policy
        assert "script-src 'self'" in policy
        assert "require-trusted-types-for 'script'" in policy
        assert "frame-ancestors 'none'" in policy
        assert "unsafe" not in response.headers["Content-Security-Policy"]
        assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert client.get("/").headers["Content-Type"] == "text/html; charset=utf-8"


def test_only_the_interfaces_own_files_are_served(client: TestClient, tmp_path: Path) -> None:
    for path in ("/index.html", "/js", "/js/", "/README.md", "/../pyproject.toml", "/%2e%2e/x"):
        assert client.get(path).status_code == 404
    (tmp_path / "secret.js").write_text("x")
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<p>")
    (web / "notes.txt").write_text("x")
    (web / "link.js").symlink_to(tmp_path / "secret.js")
    assert list(pages.read_files(web)) == ["/"]


def test_a_server_without_the_interface_still_serves_the_api(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SWAIRM_WEB_DIR", str(tmp_path / "missing"))
    client = TestClient(create_app())
    assert client.get("/").status_code == 404
    assert client.get("/health").status_code == 200


@pytest.mark.parametrize("source", [p for p in SOURCES if p.suffix == ".js"], ids=lambda p: p.name)
def test_no_script_can_turn_text_into_html(source: Path) -> None:
    """A second line behind the policy, for the browsers without Trusted Types."""
    text = source.read_text(encoding="utf-8")
    for sink in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "DOMParser",
        "createContextualFragment",
        "setHTML",
        "srcdoc",
        "eval(",
        "new Function",
        "localStorage",
        "sessionStorage",
    ):
        assert sink not in text, sink


def test_the_approvals_page_explains_every_rule_and_kind() -> None:
    text = (WEB / "js" / "approvals.js").read_text(encoding="utf-8")
    tables = {
        name: tuple(re.findall(r"^  (\w+): ", body, re.MULTILINE))
        for name, body in re.findall(
            r"^const (\w+) = \{\n(.*?)^\};", text, re.MULTILINE | re.DOTALL
        )
    }
    assert tables["RULES"] == values.SENSITIVE_RULES
    assert sorted(tables["KINDS"]) == sorted(tables["EFFECTS"]) == sorted(values.APPROVAL_KINDS)


def test_the_approvals_page_says_when_paths_may_be_missing() -> None:
    text = (WEB / "js" / "approvals.js").read_text(encoding="utf-8")
    assert f"const MAX_PATHS = {MAX_SHOWN};" in text


def test_characters_that_show_nothing_are_spelled_out() -> None:
    text = (WEB / "js" / "dom.js").read_text(encoding="utf-8")
    [source] = re.findall(r"^const HIDDEN = /(.+)/gu;$", text, re.MULTILINE)
    hidden = re.compile(re.sub(r"\\u\{(\w+)\}", lambda m: f"\\U{m[1]:0>8}", source))
    for code in range(sys.maxunicode + 1):
        # Cc: controls, Cf: format characters, Zl and Zp: line and paragraph separators.
        if unicodedata.category(chr(code)) in {"Cc", "Cf", "Zl", "Zp"} and code not in SHOWN:
            assert hidden.fullmatch(chr(code)), f"U+{code:04X}"
    for blank in "\u034f\u115f\u1160\u17b4\u17b5\u2800\u3164\ufe0f\uffa0\U000e0100":
        assert hidden.fullmatch(blank), f"U+{ord(blank):04X}"
    assert not hidden.search("Fix the form\tété 中文 🙂\n")


def test_the_page_holds_nothing_inline_and_nothing_from_elsewhere() -> None:
    html = (WEB / "index.html").read_text(encoding="utf-8")
    scripts = re.findall(r"<script[^>]*>", html, flags=re.IGNORECASE)
    assert scripts == ['<script type="module" src="/js/app.js">']
    assert not re.search(r"\son\w+=|\sstyle=|<style|javascript:", html, flags=re.IGNORECASE)
    for source in SOURCES:
        text = source.read_text(encoding="utf-8").replace("http://www.w3.org/2000/svg", "")
        assert "http://" not in text
        assert "https://" not in text


@pytest.mark.parametrize(
    ("origin", "host", "same"),
    [
        ("https://swairm.example.org", "swairm.example.org", True),
        ("https://SwAIrm.example.org", "swairm.example.org", True),
        ("http://localhost:8000", "localhost:8000", True),
        ("https://evil.example.org", "swairm.example.org", False),
        ("https://swairm.example.org.evil.org", "swairm.example.org", False),
        ("https://swairm.example.org@evil.org", "swairm.example.org", False),
        ("https://swairm.example.org:444", "swairm.example.org", False),
        ("http://localhost:3000", "localhost:8000", False),
        ("http://swairm.example.org", "swairm.example.org", False),
        ("null", "swairm.example.org", False),
        ("https://[", "swairm.example.org", False),
        (None, "swairm.example.org", False),
        ("https://swairm.example.org", None, False),
    ],
)
def test_the_live_view_answers_its_own_pages_only(
    origin: str | None, host: str | None, same: bool
) -> None:
    assert same_origin(origin, host) is same


def test_a_page_that_reconnects_calls_no_api_route() -> None:
    """It would count as activity, and keep an absent operator signed in."""
    source = (WEB / "js" / "live.js").read_text(encoding="utf-8")
    assert re.findall(r"import \{([^}]*)\} from", source) == [" id "]
    assert "fetch" not in source


def test_open_views_are_bounded() -> None:
    views, ada = Views(), uuid.uuid4()
    assert all(views.enter(ada) for _ in range(MAX_VIEWS_PER_OPERATOR))
    assert not views.enter(ada)
    views.leave(ada)
    assert views.enter(ada)
    assert sum(views.enter(uuid.uuid4()) for _ in range(MAX_VIEWS)) == (
        MAX_VIEWS - MAX_VIEWS_PER_OPERATOR
    )
