"""Security properties of the deployment and CI configuration.

These files are easy to weaken by accident: each test pins one security rule
from CLAUDE.md or docs/development.md.
"""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
COMPOSE: dict[str, Any] = yaml.safe_load((ROOT / "compose.yml").read_text(encoding="utf-8"))
SERVICES: dict[str, dict[str, Any]] = COMPOSE["services"]
DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")


@pytest.mark.parametrize("name", sorted(SERVICES))
def test_service_drops_all_capabilities(name: str) -> None:
    service = SERVICES[name]

    assert service.get("cap_drop") == ["ALL"]
    assert "cap_add" not in service
    assert "no-new-privileges:true" in service.get("security_opt", [])
    assert not service.get("privileged", False)


def test_database_runs_as_non_root_and_is_not_published() -> None:
    db = SERVICES["db"]

    assert db["user"] not in ("root", "0")
    assert "ports" not in db
    assert DIGEST.search(db["image"])


def test_database_password_is_required() -> None:
    password = SERVICES["db"]["environment"]["POSTGRES_PASSWORD"]

    assert password.startswith("${POSTGRES_PASSWORD:?")


def test_server_listens_on_localhost_only_with_read_only_filesystem() -> None:
    server = SERVICES["server"]

    assert all(str(port).startswith("127.0.0.1:") for port in server["ports"])
    assert server["read_only"] is True


def test_server_image_runs_as_non_root_with_pinned_bases() -> None:
    dockerfile = (ROOT / "server" / "Dockerfile").read_text(encoding="utf-8")
    users = re.findall(r"^USER\s+(\S+)", dockerfile, flags=re.MULTILINE)
    stages = set(re.findall(r"^FROM\s+\S+\s+AS\s+(\S+)", dockerfile, flags=re.MULTILINE))
    sources = re.findall(r"^(?:FROM|COPY --from=)\s*(\S+)", dockerfile, flags=re.MULTILINE)
    images = [source for source in sources if source not in stages]

    assert users and users[-1].split(":")[0] not in ("root", "0")
    assert images and all(DIGEST.search(image) for image in images)


def test_env_example_holds_no_secret() -> None:
    lines = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    values = dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))

    assert values["POSTGRES_PASSWORD"] == ""


def test_ci_token_is_read_only_and_actions_are_pinned() -> None:
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    workflow = yaml.safe_load(text)
    actions = re.findall(r"uses:\s*(\S+)", text)

    assert workflow["permissions"] == {"contents": "read"}
    assert all("permissions" not in job for job in workflow["jobs"].values())
    assert actions and all(re.search(r"@[0-9a-f]{40}$", action) for action in actions)
    assert "persist-credentials: false" in text
