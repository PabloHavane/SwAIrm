"""What the operator's containers may do (issue #45, docs/operators/containers.md).

These files are easy to weaken by accident. ``tests/containers/operator.sh`` checks the
same promises on real containers, in CI.
"""

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).parent.parent
OPERATOR = ROOT / "operator"
COMPOSE: dict[str, Any] = yaml.safe_load((OPERATOR / "compose.yml").read_text("utf-8"))
SERVICES: dict[str, dict[str, Any]] = COMPOSE["services"]
DOCKERFILE = (OPERATOR / "Dockerfile").read_text("utf-8")
SECRET_VOLUMES = {"daemon-config", "daemon-state"}


def _volumes(service: str) -> set[str]:
    return {volume.split(":")[0] for volume in SERVICES[service].get("volumes", [])}


@pytest.mark.parametrize("name", sorted(SERVICES))
def test_every_container_is_locked_down(name: str) -> None:
    service = SERVICES[name]
    assert service["cap_drop"] == ["ALL"]
    assert "cap_add" not in service and not service.get("privileged", False)
    assert service["security_opt"] == ["no-new-privileges:true"]
    assert service["read_only"] is True
    assert "ports" not in service
    assert not {"pid", "ipc", "userns_mode", "devices", "extra_hosts"} & set(service)
    # Named volumes only: nothing of the operator's machine is mounted.
    assert _volumes(name) <= set(COMPOSE["volumes"])


def test_the_agent_sees_neither_the_token_nor_the_policy() -> None:
    assert not _volumes("agent") & SECRET_VOLUMES
    assert not _volumes("egress")
    assert _volumes("daemon") >= SECRET_VOLUMES
    # Only the setup may change them.
    config = [volume for volume in SERVICES["daemon"]["volumes"] if "daemon-config" in volume]
    assert config == ["daemon-config:/home/swairm/.config/swairm:ro"]


def test_the_agent_goes_out_through_the_filter_only() -> None:
    assert SERVICES["agent"]["networks"] == ["agent"]
    assert SERVICES["daemon"]["networks"] == ["outside"]
    assert SERVICES["setup"]["network_mode"] == "none"
    network = COMPOSE["networks"]["agent"]
    assert network["internal"] is True
    # This machine's own services stay out of reach.
    assert network["driver_opts"] == {"com.docker.network.bridge.gateway_mode_ipv4": "isolated"}


def test_the_operator_starts_the_agent_and_a_stop_is_a_stop() -> None:
    assert SERVICES["agent"]["profiles"] == ["agent"]
    assert "restart" not in SERVICES["agent"]
    assert SERVICES["daemon"]["restart"] == "no"
    assert "SWAIRM_CONTAINED=1" in DOCKERFILE


def test_images_and_downloads_are_pinned() -> None:
    stages = set(re.findall(r"^FROM\s+\S+\s+AS\s+(\S+)", DOCKERFILE, flags=re.MULTILINE))
    stages |= {"scratch", "claude-${TARGETARCH}"}
    sources = re.findall(r"^(?:FROM |COPY --from=)(\S+)", DOCKERFILE, flags=re.MULTILINE)
    images = [source for source in sources if source not in stages]
    assert images and all(re.search(r"@sha256:[0-9a-f]{64}$", image) for image in images)
    downloads = re.findall(r"^ADD (.*)$", DOCKERFILE, flags=re.MULTILINE)
    assert len(downloads) == 2
    assert all(re.search(r"--checksum=sha256:[0-9a-f]{64} ", add) for add in downloads)


def test_claude_code_uses_the_operators_rules_only() -> None:
    settings = json.loads((OPERATOR / "agent" / "managed-settings.json").read_text("utf-8"))
    assert settings["allowManagedHooksOnly"] is True
    assert settings["allowManagedPermissionRulesOnly"] is True
    servers = json.loads((OPERATOR / "agent" / "managed-mcp.json").read_text("utf-8"))
    assert set(servers["mcpServers"]) == {"swairm"}


FAKE_DOCKER = """#!/bin/sh
echo "$*" >> "$LOG"
case "$*" in
  version*) echo "${ENGINE:-29.1.0}" ;;
  "ps "*) echo agent-container ;;
  *" ps "*) echo daemon-container ;;
  *" exec "*) exit "${DAEMON:-0}" ;;
esac
"""


def _agent_sh(tmp_path: Path, *arguments: str, **more: str) -> tuple[int, str, str]:
    (tmp_path / "docker").write_text(FAKE_DOCKER)
    (tmp_path / "docker").chmod(0o755)
    log = tmp_path / "log"
    log.write_text("")
    done = subprocess.run(  # noqa: S603
        [str(ROOT / "agent.sh"), *arguments],
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}", "LOG": str(log), **more},
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        check=False,
    )
    return done.returncode, done.stderr, log.read_text()


def test_the_emergency_stop_ends_both_even_if_the_daemon_does_not_answer(tmp_path: Path) -> None:
    code, _, log = _agent_sh(tmp_path, "stop")
    assert code == 0
    # The agent first: nothing the daemon does can delay it.
    assert 0 <= log.index("kill agent-container") < log.index("swairm-daemon stop")
    code, _, log = _agent_sh(tmp_path, "stop", DAEMON="1")
    assert code == 0
    assert "kill agent-container" in log and "kill daemon" in log


def test_an_engine_that_cannot_isolate_is_refused(tmp_path: Path) -> None:
    for engine in ("27.5.1", "unknown"):
        code, error, _ = _agent_sh(tmp_path, "work", ENGINE=engine)
        assert code == 1 and "28 or later" in error


def test_a_second_agent_has_its_own_containers(tmp_path: Path) -> None:
    _, _, log = _agent_sh(tmp_path, "pause", SWAIRM_AGENT="manager")
    assert "swairm-agent-manager" in log
    code, _, log = _agent_sh(tmp_path, "pause", SWAIRM_AGENT="../x")
    assert code != 0 and "exec" not in log


def _egress(tmp_path: Path, domains: str) -> tuple[int, list[str]]:
    script = (OPERATOR / "egress" / "start.sh").read_text("utf-8")
    copy = tmp_path / "start.sh"
    listed = tmp_path / "allowed"
    copy.write_text(script.replace("/tmp/allowed-domains", str(listed)))  # noqa: S108
    (tmp_path / "squid").write_text("#!/bin/sh\nexit 0\n")
    (tmp_path / "squid").chmod(0o755)
    environment = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "SWAIRM_ALLOWED_DOMAINS": domains,
    }
    done = subprocess.run(  # noqa: S603
        ["/bin/sh", str(copy)], env=environment, capture_output=True, check=False
    )
    return done.returncode, listed.read_text().split() if listed.exists() else []


def test_the_filter_adds_the_operators_domains(tmp_path: Path) -> None:
    code, allowed = _egress(tmp_path, "pypi.org .example.org")
    assert code == 0
    claude = {"api.anthropic.com", "claude.ai", "claude.com", "platform.claude.com"}
    assert set(allowed) == claude | {"pypi.org", ".example.org"}


@pytest.mark.parametrize("domains", ["*", ".", "https://pypi.org", "a.org/x", "a.org;b"])
def test_the_filter_does_not_start_on_a_wrong_list(tmp_path: Path, domains: str) -> None:
    assert _egress(tmp_path, domains)[0] != 0
