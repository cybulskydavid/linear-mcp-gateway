"""The Claude Stop hook selects the files that need pre-commit checks."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

GATE = Path(__file__).resolve().parents[2] / ".claude/hooks/gate.py"


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ModuleType:
    """Loads the hook against an isolated checkout."""
    spec = importlib.util.spec_from_file_location("claude_gate", GATE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "ROOT", tmp_path)
    return module


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid", *args],
        cwd=root,
        check=True,
        capture_output=True,
    )


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git, which CI has")
def test_stop_includes_committed_staged_unstaged_and_new_files(
    gate: ModuleType, tmp_path: Path
) -> None:
    """Changes files in four Git states and checks each reaches pre-commit."""
    _git(tmp_path, "init", "--quiet", "--initial-branch=main")
    paths = ("committed.py", "staged.py", "unstaged path.py")
    for path in paths:
        (tmp_path / path).write_text("x = 0\n", encoding="utf-8")
    _git(tmp_path, "add", "--all")
    _git(tmp_path, "commit", "--quiet", "--message", "upstream")
    _git(tmp_path, "switch", "--quiet", "--create", "work")
    _git(tmp_path, "branch", "--set-upstream-to=main")
    (tmp_path / "committed.py").write_text("x = 1\n", encoding="utf-8")
    _git(tmp_path, "commit", "--quiet", "--all", "--message", "local change")
    (tmp_path / "staged.py").write_text("x = 1\n", encoding="utf-8")
    _git(tmp_path, "add", "staged.py")
    (tmp_path / "unstaged path.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "new.py").write_text("x = 1\n", encoding="utf-8")

    assert gate._checks() == [
        ["--files", "committed.py", "new.py", "staged.py", "unstaged path.py"]
    ]


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git, which CI has")
@pytest.mark.parametrize("remove", [False, True])
def test_stop_checks_all_files_after_config_change_or_removal(
    gate: ModuleType, tmp_path: Path, remove: bool
) -> None:
    """Changes check configuration or removes a source and checks all files are selected."""
    _git(tmp_path, "init", "--quiet", "--initial-branch=main")
    source = tmp_path / "source.py"
    source.write_text("x = 0\n", encoding="utf-8")
    _git(tmp_path, "add", "--all")
    _git(tmp_path, "commit", "--quiet", "--message", "upstream")
    _git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    if remove:
        source.unlink()
    else:
        (tmp_path / "pyproject.toml").write_text("[tool.mypy]\n", encoding="utf-8")
    (tmp_path / "new.py").write_text("x = 1\n", encoding="utf-8")

    extra = ["new.py"] if remove else ["new.py", "pyproject.toml"]
    assert gate._checks() == [["--all-files"], ["--files", *extra]]


@pytest.mark.parametrize(("on", "blocked"), [(set(), False), ({"origin/feat/1.0.0"}, True)])
def test_an_edit_to_a_revision_on_an_integration_branch_is_refused(
    gate: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    on: set[str],
    blocked: bool,
) -> None:
    """Edits a revision that no integration branch has, then one that the 1.0.0 branch has.
    Checks only the second is refused."""
    revision = f"{gate.REVISIONS}0001_initial.py"

    def has(*command: str) -> subprocess.CompletedProcess[str]:
        ref = command[-1].partition(":")[0]
        return subprocess.CompletedProcess(command, 0 if ref in on else 1, "", "")

    monkeypatch.setattr(gate, "_run", has)
    monkeypatch.setattr(gate, "_integration", lambda: ["origin/main", "origin/feat/1.0.0"])
    event = {"tool_input": {"file_path": str(tmp_path / revision)}}

    assert (gate.before_edit(event) == gate.BLOCK) is blocked


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git, which CI has")
def test_without_an_upstream_the_nearest_release_branch_is_the_branch_point(
    gate: ModuleType, tmp_path: Path
) -> None:
    """Has `main` at the first commit, a release branch two commits on, and a branch off it with no
    upstream. Checks the release branch, not `main`, is the branch point, and that a branch named
    like a feature, not a release, is not an integration branch."""
    _git(tmp_path, "init", "--quiet", "--initial-branch=work")
    for message in ("first", "second", "third"):
        _git(tmp_path, "commit", "--quiet", "--allow-empty", "--message", message)
        if message == "first":
            _git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(tmp_path, "update-ref", "refs/remotes/origin/feat/1.0.0", "HEAD")
    _git(tmp_path, "update-ref", "refs/remotes/origin/feat/search", "HEAD")
    _git(tmp_path, "commit", "--quiet", "--allow-empty", "--message", "change")
    release = subprocess.run(
        ["git", "rev-parse", "origin/feat/1.0.0"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    assert gate._integration() == ["origin/main", "origin/feat/1.0.0"]
    assert gate._change_base() == release
