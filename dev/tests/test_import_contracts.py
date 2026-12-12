"""Regression tests for the repository's import contracts."""

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROXY = ROOT / "components/enterprise-mcp-proxy/src/proxy"


def _lint_with(tmp_path: Path, module: str, source: str) -> str:
    """Run import-linter against the real contracts on a scratch copy with one module added, and
    return its report, which must say a contract is broken."""
    shutil.copyfile(ROOT / "pyproject.toml", tmp_path / "pyproject.toml")
    package = tmp_path / "proxy"
    shutil.copytree(PROXY, package, ignore=shutil.ignore_patterns("__pycache__"))
    (package / module).write_text(source, encoding="utf-8")

    check = subprocess.run(
        [
            sys.executable,
            "-c",
            "from importlinter.cli import lint_imports_command; lint_imports_command()",
            "--no-cache",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )

    report = check.stdout + check.stderr
    assert check.returncode == 1, report
    return report


def test_core_cannot_import_migrations(tmp_path: Path) -> None:
    """Run import-linter against the real contracts with a forbidden import in a scratch copy."""
    report = _lint_with(tmp_path, "core/migration_probe.py", "from proxy import migrations\n")

    assert "Gateway layers do not import Alembic migrations BROKEN" in report
    assert "proxy.core.migration_probe -> proxy.migrations" in report


def test_shared_cannot_import_migrations(tmp_path: Path) -> None:
    """Adds a module to `shared` that imports the migrations to a scratch copy, and lints it.

    Checks the migrations' contract is broken by that import.
    """
    report = _lint_with(tmp_path, "shared/migration_probe.py", "from proxy import migrations\n")

    assert "Gateway layers do not import Alembic migrations BROKEN" in report
    assert "proxy.shared.migration_probe -> proxy.migrations" in report


def test_the_core_cannot_import_an_integration(tmp_path: Path) -> None:
    """Adds a core module that imports Linear's errors to a scratch copy, and lints it.

    Checks the core's contract is broken by that import.
    """
    report = _lint_with(
        tmp_path, "core/integration_probe.py", "from proxy.integrations.linear import errors\n"
    )

    assert "The core imports neither operations nor integrations BROKEN" in report
    assert "proxy.core.integration_probe -> proxy.integrations.linear.errors" in report


def test_the_core_cannot_import_an_operation(tmp_path: Path) -> None:
    """Adds a core module that imports a kind of operation to a scratch copy, and lints it.

    Checks the core's contract is broken by that import.
    """
    report = _lint_with(
        tmp_path,
        "core/operation_probe.py",
        "from proxy.operations.create_linear_issue import kind\n",
    )

    assert "The core imports neither operations nor integrations BROKEN" in report
    assert "proxy.core.operation_probe -> proxy.operations.create_linear_issue.kind" in report


def test_one_operation_cannot_import_another(tmp_path: Path) -> None:
    """Adds a module to the search that imports the creation's models to a scratch copy, and lints
    it.

    Checks the operations' contract is broken by that import.
    """
    report = _lint_with(
        tmp_path,
        "operations/search_linear_issues/creation_probe.py",
        "from proxy.operations.create_linear_issue import models\n",
    )

    assert "Operations do not import one another BROKEN" in report
    # The report wraps a long import over two lines.
    assert (
        "proxy.operations.search_linear_issues.creation_probe -> "
        "proxy.operations.create_linear_issue.models"
    ) in " ".join(report.split())
