"""Security properties of the deployment and CI configuration.

These files are easy to weaken by accident: each test pins one security rule
from CLAUDE.md or docs/development.md.
"""

import json
import re
from ipaddress import ip_address, ip_network
from pathlib import Path
from typing import Any

import pytest
import yaml

from swairm_server.bundles import UPLOAD_SECONDS

ROOT = Path(__file__).resolve().parent.parent
COMPOSE: dict[str, Any] = yaml.safe_load((ROOT / "compose.yml").read_text(encoding="utf-8"))
SERVICES: dict[str, dict[str, Any]] = COMPOSE["services"]
DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")
CADDYFILE = (ROOT / "proxy" / "Caddyfile").read_text(encoding="utf-8")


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


def test_only_the_migrate_service_gets_the_owner_credentials() -> None:
    holders = {
        name
        for name, service in SERVICES.items()
        if "POSTGRES_PASSWORD" in yaml.safe_dump(service.get("environment", {}))
    }

    assert holders == {"db", "migrate"}
    assert SERVICES["server"]["environment"]["SWAIRM_DATABASE_URL"].startswith(
        "postgresql+psycopg://swairm_server:${SWAIRM_SERVER_DB_PASSWORD:?"
    )


def test_server_starts_after_a_successful_migration() -> None:
    assert SERVICES["migrate"]["command"] == ["swairm-db", "setup"]
    assert SERVICES["migrate"]["restart"] == "no"
    assert SERVICES["migrate"]["read_only"] is True
    assert SERVICES["server"]["depends_on"] == {
        "migrate": {"condition": "service_completed_successfully"}
    }


def test_only_the_proxy_is_published() -> None:
    assert {name for name, service in SERVICES.items() if "ports" in service} == {"proxy"}
    # IPv4 only: Docker hides the address of IPv6 clients, who would share their limits.
    # This machine only by default.
    assert SERVICES["proxy"]["ports"] == [
        "${SWAIRM_BIND:-127.0.0.1}:80:8080",
        "${SWAIRM_BIND:-127.0.0.1}:443:8443",
    ]
    assert not any("network_mode" in service for service in SERVICES.values())


def test_the_proxy_reaches_the_server_and_not_the_database() -> None:
    assert set(SERVICES["proxy"]["networks"]) == {"edge"}
    assert set(SERVICES["server"]["networks"]) == {"backend", "edge"}
    assert SERVICES["db"]["networks"] == SERVICES["migrate"]["networks"] == ["backend"]


def test_the_proxy_holds_no_secret_but_its_certificates() -> None:
    proxy = SERVICES["proxy"]

    assert set(proxy["environment"]) == {"SWAIRM_DOMAIN"}
    assert "secrets" not in proxy
    assert proxy["volumes"] == ["proxy-data:/data"]
    assert proxy["read_only"] is SERVICES["server"]["read_only"] is True


def test_the_proxy_cannot_be_controlled_and_sends_clients_to_https() -> None:
    assert re.search(r"^\tadmin off$", CADDYFILE, flags=re.MULTILINE)
    assert "auto_https" not in CADDYFILE
    assert "trusted_proxies" not in CADDYFILE


@pytest.mark.parametrize("image", ["server", "proxy"])
def test_images_run_as_non_root_with_pinned_bases(image: str) -> None:
    dockerfile = (ROOT / image / "Dockerfile").read_text(encoding="utf-8")
    users = re.findall(r"^USER\s+(\S+)", dockerfile, flags=re.MULTILINE)
    stages = set(re.findall(r"^FROM\s+\S+\s+AS\s+(\S+)", dockerfile, flags=re.MULTILINE))
    sources = re.findall(r"^(?:FROM|COPY --from=)\s*(\S+)", dockerfile, flags=re.MULTILINE)
    images = [source for source in sources if source not in stages]

    assert users and users[-1].split(":")[0] not in ("root", "0")
    assert images and all(DIGEST.search(image) for image in images)


def _uvicorn_option(name: str) -> int:
    dockerfile = (ROOT / "server" / "Dockerfile").read_text(encoding="utf-8")
    command = re.findall(r"^CMD\s+(\[.*\])$", dockerfile, flags=re.MULTILINE)[-1]
    arguments = json.loads(command)
    return int(arguments[arguments.index(name) + 1])


def test_connections_are_bounded_by_uvicorn_and_the_proxy() -> None:
    proxy = CADDYFILE
    upstream = re.search(r"^\s*max_conns_per_host (\d+)$", proxy, flags=re.MULTILINE)
    header = re.search(r"^\s*read_header (\d+)s$", proxy, flags=re.MULTILINE)
    body = re.search(r"^\s*read_body (\d+)m$", proxy, flags=re.MULTILINE)

    assert upstream and header and body
    # Requests alone, at the proxy's limit, leave room for the health check.
    assert 0 < int(upstream[1]) < _uvicorn_option("--limit-concurrency") <= 1024
    assert int(header[1]) <= 30
    assert int(body[1]) * 60 > UPLOAD_SECONDS
    assert _uvicorn_option("--timeout-keep-alive") <= 30
    assert _uvicorn_option("--h11-max-incomplete-event-size") <= 65536
    # The option above only holds with this parser.
    dockerfile = (ROOT / "server" / "Dockerfile").read_text(encoding="utf-8")
    assert '"--http", "h11"' in dockerfile
    assert _uvicorn_option("--ws-max-size") == 65536


def test_env_example_holds_no_secret() -> None:
    lines = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    values = dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))

    assert values["SWAIRM_DOMAIN"] == ""
    assert values["SWAIRM_BIND"] == "127.0.0.1"
    assert values["POSTGRES_PASSWORD"] == ""
    assert values["SWAIRM_SERVER_DB_PASSWORD"] == ""


def test_ci_token_is_read_only_and_actions_are_pinned() -> None:
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    workflow = yaml.safe_load(text)
    actions = re.findall(r"uses:\s*(\S+)", text)

    assert workflow["permissions"] == {"contents": "read"}
    assert all("permissions" not in job for job in workflow["jobs"].values())
    assert actions and all(re.search(r"@[0-9a-f]{40}$", action) for action in actions)
    assert "persist-credentials: false" in text


TEST_COMPOSE: dict[str, Any] = yaml.safe_load(
    (ROOT / "compose.test.yml").read_text(encoding="utf-8")
)
TEST_SERVICES: dict[str, dict[str, Any]] = TEST_COMPOSE["services"]


@pytest.mark.parametrize("name", sorted(TEST_SERVICES))
def test_test_stack_services_are_locked_down(name: str) -> None:
    service = TEST_SERVICES[name]

    assert service.get("cap_drop") == ["ALL"]
    assert "cap_add" not in service
    assert "no-new-privileges:true" in service.get("security_opt", [])
    assert not service.get("privileged", False)
    assert "network_mode" not in service
    assert "ports" not in service
    assert service["networks"] == ["test"]


def test_test_stack_network_has_no_internet_access() -> None:
    assert TEST_COMPOSE["networks"]["test"]["internal"] is True


def test_test_stack_mounts_only_sources_read_only() -> None:
    """No .env, .git or .claude reaches the container, and nothing is writable."""
    allowed = {
        "./pyproject.toml",
        "./alembic.ini",
        "./server",
        "./shared",
        "./daemon",
        "./migrations",
        "./tests",
    }
    assert "volumes" not in TEST_SERVICES["db"]
    for volume in TEST_SERVICES["test"]["volumes"]:
        source, _, mode = volume.split(":")
        assert source in allowed
        assert mode == "ro"
    assert TEST_SERVICES["test"]["read_only"] is True


def test_test_stack_requires_its_database_and_a_test_database_name() -> None:
    environment = TEST_SERVICES["test"]["environment"]

    assert environment["SWAIRM_REQUIRE_DB"] == "1"
    assert environment["SWAIRM_TEST_DATABASE_URL"].endswith("_test")
    assert DIGEST.search(TEST_SERVICES["db"]["image"])


def test_test_runner_image_runs_as_non_root_with_pinned_bases() -> None:
    dockerfile = (ROOT / "tests" / "Dockerfile").read_text(encoding="utf-8")
    users = re.findall(r"^USER\s+(\S+)", dockerfile, flags=re.MULTILINE)
    images = re.findall(r"^(?:FROM|COPY --from=)\s*(\S+)", dockerfile, flags=re.MULTILINE)

    assert users and users[-1].split(":")[0] not in ("root", "0")
    assert images and all(DIGEST.search(image) for image in images)


def test_registration_is_closed_unless_the_operator_opens_it() -> None:
    server = SERVICES["server"]["environment"]

    assert server["SWAIRM_REGISTRATION"] == "${SWAIRM_REGISTRATION:-closed}"


def test_the_server_believes_the_proxy_only_about_client_addresses() -> None:
    proxy, server = (
        SERVICES[name]["networks"]["edge"]["ipv4_address"] for name in ("proxy", "server")
    )
    subnet = COMPOSE["networks"]["edge"]["ipam"]["config"][0]["subnet"]

    assert SERVICES["server"]["environment"]["FORWARDED_ALLOW_IPS"] == proxy != server
    default = "${SWAIRM_EDGE_PREFIX:-10.213.77}"
    network = ip_network(subnet.replace(default, "10.213.77"))
    assert network.is_private
    assert {ip_address(part.replace(default, "10.213.77")) for part in (proxy, server)} < set(
        network.hosts()
    )
