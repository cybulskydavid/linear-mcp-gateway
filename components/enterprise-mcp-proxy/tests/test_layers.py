"""The direction the gateway's packages depend on each other in."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import proxy

PACKAGE = Path(proxy.__file__).parent
# What each package may import from the gateway's other packages. The boundaries and the modules
# at the top, such as `server` and `settings`, may use any of them.
ALLOWED = {
    "governance": {"identity", "adapters", "storage", "observability"},
    "identity": {"observability"},
    "background": {"governance", "adapters", "storage", "observability"},
    "adapters": {"observability"},
    "storage": set(),
    "observability": set(),
}
PACKAGES = {path.name for path in PACKAGE.iterdir() if (path / "__init__.py").exists()}


def _packages_imported(source: Path) -> set[str]:
    """The gateway's packages a module imports from, by the first name after `proxy.`."""
    imported = set()
    for node in ast.walk(ast.parse(source.read_text(), str(source))):
        if isinstance(node, ast.ImportFrom) and node.module:
            names = [node.module]
            if node.module == "proxy":
                names = [f"proxy.{alias.name}" for alias in node.names]
        elif isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        else:
            continue
        for name in names:
            parts = name.split(".")
            if parts[0] == "proxy" and len(parts) > 1 and parts[1] in PACKAGES:
                imported.add(parts[1])
    return imported


@pytest.mark.parametrize("package", sorted(ALLOWED))
def test_a_package_imports_only_what_lies_below_it(package: str) -> None:
    """Reads the imports of every module in the package. Checks none reaches a package it may not
    depend on: the core does not know the boundaries, and nothing below the core knows it."""
    for module in sorted((PACKAGE / package).rglob("*.py")):
        reached = _packages_imported(module) - {package} - ALLOWED[package]
        assert not reached, f"{module.relative_to(PACKAGE)} imports {sorted(reached)}"


def test_every_package_has_a_rule() -> None:
    """Checks a new package is not left out of the rules above, except the boundaries and the
    migrations."""
    assert PACKAGES - set(ALLOWED) == {"interfaces", "migrations"}
