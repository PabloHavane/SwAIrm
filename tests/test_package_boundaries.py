"""The daemon and shared packages must not import packages above them (ADR 0002).

uv does not enforce this, so Ruff's banned imports and this test both check it.
"""

import ast
import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN = {
    "daemon/src/swairm_daemon": {"swairm_server"},
    "shared/src/swairm_shared": {"swairm_server", "swairm_daemon"},
}


def imported_top_level_modules(source: str) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            modules.add(node.module.split(".")[0])
    return modules


@pytest.mark.parametrize(("package_dir", "forbidden"), FORBIDDEN.items())
def test_package_does_not_import_forbidden_packages(package_dir: str, forbidden: set[str]) -> None:
    files = sorted((ROOT / package_dir).rglob("*.py"))
    assert files, f"no Python file found in {package_dir}"
    for path in files:
        found = imported_top_level_modules(path.read_text(encoding="utf-8")) & forbidden
        assert not found, f"{path.relative_to(ROOT)} imports {sorted(found)}"


def test_checker_detects_forbidden_imports() -> None:
    source = "import swairm_server.app\nfrom swairm_daemon import x\nfrom . import y\n"

    assert imported_top_level_modules(source) == {"swairm_server", "swairm_daemon"}


PACKAGES = {
    "server": "swairm_server",
    "daemon": "swairm_daemon",
    "shared": "swairm_shared",
}


@pytest.mark.parametrize("package", PACKAGES)
def test_workspace_imports_are_declared_dependencies(package: str) -> None:
    """In development the whole workspace is installed; an image installs only what is declared."""
    with (ROOT / package / "pyproject.toml").open("rb") as file:
        declared = tomllib.load(file)["project"]["dependencies"]
    names = {re.split(r"[ <>=!~\[;]", dependency, maxsplit=1)[0] for dependency in declared}
    own = PACKAGES[package]
    for path in sorted((ROOT / package / "src" / own).rglob("*.py")):
        for module in imported_top_level_modules(path.read_text(encoding="utf-8")):
            if module in PACKAGES.values() and module != own:
                assert module.replace("_", "-") in names, f"{path.relative_to(ROOT)}: {module}"
