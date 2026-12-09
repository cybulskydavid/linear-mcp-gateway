"""Regression tests for the repository's import contracts."""

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROXY = ROOT / "components/enterprise-mcp-proxy/src/proxy"


def test_governance_cannot_import_migrations(tmp_path: Path) -> None:
    """Run import-linter against the real contracts with a forbidden import in a scratch copy."""
    shutil.copyfile(ROOT / "pyproject.toml", tmp_path / "pyproject.toml")
    package = tmp_path / "proxy"
    shutil.copytree(PROXY, package, ignore=shutil.ignore_patterns("__pycache__"))
    (package / "governance" / "migration_probe.py").write_text(
        "from proxy import migrations\n", encoding="utf-8"
    )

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
    assert "Gateway layers do not import Alembic migrations BROKEN" in report
    assert "proxy.governance.migration_probe -> proxy.migrations" in report
