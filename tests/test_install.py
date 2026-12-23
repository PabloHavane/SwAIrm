"""``install.sh`` writes the instance's secrets once, privately (issue #114)."""

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
FAKE_DOCKER = """#!/bin/sh
echo "$*" >> docker.log
case "$*" in
  *" up "*) exec "$(dirname "$0")/up" ;;
  *"swairm-operator create"*) touch accounts ;;
  *"swairm-operator list"*) [ ! -e accounts ] || echo someone ;;
esac
"""


@pytest.fixture
def instance(tmp_path: Path) -> Path:
    for name in ("install.sh", ".env.example"):
        shutil.copy(ROOT / name, tmp_path / name)
    programs = tmp_path / "bin"
    programs.mkdir()
    for name, text in (("docker", FAKE_DOCKER), ("up", "#!/bin/sh\nexit 0\n")):
        (programs / name).write_text(text)
        (programs / name).chmod(0o755)
    return tmp_path


def _install(
    instance: Path, *arguments: str, answers: str = ""
) -> subprocess.CompletedProcess[str]:
    path = f"{instance / 'bin'}:{os.environ['PATH']}"
    return subprocess.run(  # noqa: S603
        [str(instance / "install.sh"), *arguments],
        input=answers,
        capture_output=True,
        text=True,
        env={"PATH": path},
        timeout=30,
        check=False,
    )


def _settings(instance: Path) -> dict[str, str]:
    lines = (instance / ".env").read_text().splitlines()
    return dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))


def test_it_writes_new_secrets_that_only_the_owner_reads(instance: Path) -> None:
    done = _install(instance, "--domain", "swairm.example.org", "--no-account")
    assert done.returncode == 0, done.stderr
    settings = _settings(instance)
    secrets = settings["POSTGRES_PASSWORD"], settings["SWAIRM_SERVER_DB_PASSWORD"]
    assert settings["SWAIRM_DOMAIN"] == "swairm.example.org"
    assert settings["SWAIRM_BIND"] == "0.0.0.0"  # noqa: S104 (reached through the proxy)
    assert len(set(secrets)) == 2 and all(len(secret) == 64 for secret in secrets)
    assert stat.S_IMODE((instance / ".env").stat().st_mode) == 0o600
    assert not any(secret in done.stdout + done.stderr for secret in secrets)
    assert not any(secret in (instance / "docker.log").read_text() for secret in secrets)
    # The other settings of the example are kept, and no temporary file stays.
    assert settings["SWAIRM_REGISTRATION"] == "closed"
    assert [path.name for path in instance.glob(".env*")].count(".env") == 1
    assert len(list(instance.glob(".env*"))) == 2


def test_it_asks_for_the_domain_and_the_first_account(instance: Path) -> None:
    done = _install(instance, answers="\nada@example.org\nAda Lovelace; id\n")
    assert done.returncode == 0, done.stderr
    settings = _settings(instance)
    assert settings["SWAIRM_DOMAIN"] == "localhost"
    # A trial stays on this machine.
    assert settings["SWAIRM_BIND"] == "127.0.0.1"
    log = (instance / "docker.log").read_text()
    assert "create --email ada@example.org --name Ada Lovelace; id" in log


def test_a_second_run_keeps_the_configuration(instance: Path) -> None:
    _install(instance, "--domain", "localhost", "--no-account")
    before = (instance / ".env").read_bytes()
    assert _install(instance, "--no-account").returncode == 0
    assert _install(instance, "--domain", "swairm.example.org").returncode == 1
    assert (instance / ".env").read_bytes() == before


@pytest.mark.parametrize(
    "domain",
    [
        "https://swairm.example.org",
        "swairm.example.org:8443",
        "swairm.example.org/x",
        "*.example.org",
        "swairm",
        "192.0.2.1",
        "a.example {",
        "a.example\nb.example",
        "a.example\n",
        "$HOME.example.org",
        "A.example.org",
        "-a.example.org",
    ],
)
def test_it_refuses_what_is_not_a_domain_name(instance: Path, domain: str) -> None:
    done = _install(instance, "--domain", domain, "--no-account")
    assert done.returncode == 1
    assert "not a domain name" in done.stderr
    assert not (instance / ".env").exists()


def test_a_run_after_a_failed_start_still_creates_the_account(instance: Path) -> None:
    (instance / "bin" / "up").write_text("#!/bin/sh\nexit 1\n")
    failed = _install(instance, "--domain", "localhost")
    assert failed.returncode == 1
    assert "did not start" in failed.stderr
    (instance / "bin" / "up").write_text("#!/bin/sh\nexit 0\n")
    assert _install(instance, answers="ada@example.org\nAda\n").returncode == 0
    assert "create --email ada@example.org" in (instance / "docker.log").read_text()
    # And never a second time.
    assert "Now your account" not in _install(instance).stdout


def test_the_help_works_from_another_directory(instance: Path) -> None:
    done = subprocess.run(  # noqa: S603
        [f"{instance.name}/install.sh", "--help"],
        cwd=instance.parent,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0
    assert "--domain" in done.stdout


def test_it_changes_nothing_without_docker(instance: Path) -> None:
    (instance / "bin" / "docker").write_text("#!/bin/sh\nexit 1\n")
    assert _install(instance, "--domain", "localhost").returncode == 1
    assert not (instance / ".env").exists()
