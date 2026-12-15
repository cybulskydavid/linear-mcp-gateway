"""That every package of the gateway is under the import contracts.

The contracts themselves are in the repository's `pyproject.toml`, and `lint-imports` checks them,
as a pre-commit hook. A package they do not name is not checked at all, which is what this catches.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import proxy

PACKAGE = Path(proxy.__file__).parent
PYPROJECT = Path(__file__).resolve().parents[3] / "pyproject.toml"
# Alembic runs the migrations. A separate forbidden contract controls imports of them.
UNLAYERED = "migrations"


def _layered() -> set[str]:
    """The packages a layers contract names, by their name under `proxy.`."""
    contracts = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["tool"]["importlinter"]
    named = set()
    for contract in contracts["contracts"]:
        if contract["type"] == "layers":
            for layer in contract["layers"]:
                named |= {module.strip().removeprefix("proxy.") for module in layer.split("|")}
    return named


def test_every_package_is_in_a_layer() -> None:
    """Lists the gateway's packages and the packages the layers name. Checks a new package is not
    left out of the layers, and that no layer names a package that is gone."""
    packages = {path.name for path in PACKAGE.iterdir() if (path / "__init__.py").exists()}
    assert UNLAYERED in packages
    assert packages - {UNLAYERED} == _layered()
