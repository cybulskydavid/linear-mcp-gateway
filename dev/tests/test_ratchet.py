"""The check that refuses a change which loosens the checks instead of fixing the code."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from ratchet import (
    added_lines,
    contracts_loosening,
    findings,
    mypy_loosening,
    ruff_loosening,
    suppression_problems,
)

REVISION = "components/enterprise-mcp-proxy/src/proxy/migrations/versions/0001_initial.py"


def test_a_rule_ignored_for_one_more_file_is_refused() -> None:
    """Compares per-file ignores that gain a rule with ones that lose one. Checks only the gain is
    reported."""
    base = {"lint": {"per-file-ignores": {"a.py": ["BLE001", "PLR0913"]}}}
    gained = {"lint": {"per-file-ignores": {"a.py": ["BLE001", "PLR0913", "ARG001"]}}}
    lost = {"lint": {"per-file-ignores": {"a.py": ["BLE001"]}}}

    assert ruff_loosening("pyproject.toml", base, gained) == [
        "pyproject.toml: Ruff ignores ARG001 in a.py"
    ]
    assert ruff_loosening("pyproject.toml", base, lost) == []


def test_rules_dropped_ignored_or_excluded_everywhere_are_refused() -> None:
    """Drops a selected family, ignores a rule, and excludes a path, each in its `extend-` form or
    not. Checks each is reported."""
    base = {"extend-exclude": ["data"], "lint": {"select": ["E", "PL"], "ignore": ["B008"]}}
    head = {
        "extend-exclude": ["data", "vendor"],
        "lint": {"select": ["E"], "ignore": ["B008"], "extend-ignore": ["E501"]},
    }

    assert ruff_loosening("x", base, head) == [
        "x: Ruff no longer selects PL",
        "x: Ruff ignores E501",
        "x: Ruff excludes vendor",
    ]


def test_a_raised_limit_is_refused_and_a_lowered_one_is_not() -> None:
    """Raises one complexity limit and lowers another. Checks only the raise is reported."""
    base = {"lint": {"mccabe": {"max-complexity": 10}, "pylint": {"max-args": 5}}}
    head = {"lint": {"mccabe": {"max-complexity": 15}, "pylint": {"max-args": 4}}}

    assert ruff_loosening("x", base, head) == ["x: Ruff's mccabe.max-complexity is now 15"]


def test_a_new_mypy_override_or_setting_is_refused_and_a_removed_one_is_not() -> None:
    """Adds an error code to one override, removes another override, and turns off `strict`.
    Checks the addition and the setting are reported, and the removal is not."""
    base = {
        "strict": True,
        "files": ["src"],
        "overrides": [
            {"module": "proxy.a", "disable_error_code": ["arg-type"]},
            {"module": ["proxy.b"], "disable_error_code": ["no-any-return"]},
        ],
    }
    head = {
        "strict": False,
        "files": ["src", "dev"],
        "overrides": [{"module": "proxy.a", "disable_error_code": ["arg-type", "attr-defined"]}],
    }

    assert mypy_loosening(base, head) == [
        "mypy: proxy.a has disable_error_code = 'attr-defined'",
        "mypy: strict changed in [tool.mypy]",
    ]


def test_fewer_files_type_checked_is_refused() -> None:
    """Drops a path from the files mypy checks. Checks it is reported."""
    assert mypy_loosening({"files": ["src", "dev"]}, {"files": ["src"]}) == [
        "mypy no longer checks dev"
    ]


def test_a_weaker_import_contract_is_refused_and_a_redrawn_one_is_not() -> None:
    """Removes one contract, lets another ignore an import and follow no indirect ones, and moves
    the layers of a third. Checks the first two are reported, and the redrawn layers are not."""
    base = {
        "contracts": [
            {"name": "gone", "type": "forbidden"},
            {"name": "weaker", "type": "forbidden", "allow_indirect_imports": False},
            {"name": "redrawn", "type": "layers", "layers": ["proxy.a", "proxy.b"]},
        ]
    }
    head = {
        "contracts": [
            {
                "name": "weaker",
                "type": "forbidden",
                "ignore_imports": ["proxy.a -> proxy.b"],
                "allow_indirect_imports": True,
            },
            {"name": "redrawn", "type": "layers", "layers": ["proxy.slices", "proxy.shared"]},
        ]
    }

    assert contracts_loosening(base, head) == [
        "import contract 'gone' is gone",
        "import contract 'weaker' ignores proxy.a -> proxy.b",
        "import contract 'weaker' now allows indirect imports",
    ]


def test_added_lines_are_read_by_their_number_in_the_new_file() -> None:
    """Reads a diff of two files, one of whose added lines looks like a file header. Checks each
    added line is counted, and the header-like one is not taken for a file."""
    diff = "\n".join(
        [
            "diff --git a/a.py b/a.py",
            "--- a/a.py",
            "+++ b/a.py",
            "@@ -3,0 +4,2 @@ def f():",
            "+    one = 1",
            "+++ looks like a header",
            "@@ -9 +11 @@",
            "-    old",
            "+    new",
            "diff --git a/b.py b/b.py",
            "new file mode 100644",
            "--- /dev/null",
            "+++ b/b.py",
            "@@ -0,0 +1 @@",
            "+x = 1",
        ]
    )

    assert added_lines(diff) == {"a.py": {4, 5, 11}, "b.py": {1}}


@pytest.mark.parametrize(
    ("comment", "problem"),
    [
        ("# noqa", "does not name the codes it silences"),
        ("# noqa: ARG002", "gives no reason"),
        ("# type: ignore", "does not name the codes it silences"),
        ("# type: ignore[arg-type]", "gives no reason"),
        ("# noqa: C901 - it is long", "silences C901 inline"),
        ("# noqa: PLR0913 - many arguments", "silences PLR0913 inline"),
        ("# ruff: noqa: E501", "configures Ruff or mypy in a comment"),
        ("# mypy: ignore-errors", "configures Ruff or mypy in a comment"),
    ],
)
def test_a_suppression_without_codes_or_reason_is_refused(comment: str, problem: str) -> None:
    """Adds a line with the suppression. Checks the line is reported with its problem."""
    found = suppression_problems("a.py", f"x = f()  {comment}\n", {1})

    assert len(found) == 1
    assert found[0].startswith("a.py:1: ")
    assert problem in found[0]


def test_a_suppression_with_codes_and_a_reason_is_accepted() -> None:
    """Adds suppressions that name their codes and say why, one where the code is in a string,
    and a bare one on a line the change did not add. Checks none is reported."""
    source = "\n".join(
        [
            "a = f()  # noqa: B018 - raises for a bad port",
            "b = g()  # type: ignore[attr-defined]  # set by the test client",
            'c = "# noqa"',
            "d = h()  # noqa",
        ]
    )

    assert suppression_problems("a.py", source, {1, 2, 3}) == []


def _git(root: Path, *args: str) -> str:
    identity = ["-c", "user.name=ratchet", "-c", "user.email=ratchet@example.invalid"]
    return subprocess.run(
        ["git", *identity, *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout


def _write(root: Path, path: str, text: str) -> None:
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text(text, encoding="utf-8")


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git, which CI has")
def test_a_branch_is_compared_with_where_it_left_its_base(tmp_path: Path) -> None:
    """Commits a project with a released revision, branches off, then loosens Ruff, adds a bare
    suppression in a new file and changes the revision. Checks each is found, and that a branch
    which only adds code finds nothing."""
    _git(tmp_path, "init", "--quiet", "--initial-branch=main")
    _write(tmp_path, "pyproject.toml", '[tool.ruff.lint]\nselect = ["E", "PL"]\n')
    _write(tmp_path, REVISION, 'revision = "0001"\n')
    _git(tmp_path, "add", "--all")
    _git(tmp_path, "commit", "--quiet", "--message", "released")
    _git(tmp_path, "switch", "--quiet", "--create", "change")
    _write(tmp_path, "clean.py", "def f() -> int:\n    return 1\n")

    assert findings(tmp_path, "main", "main") == []

    _write(tmp_path, "pyproject.toml", '[tool.ruff.lint]\nselect = ["E"]\n')
    _write(tmp_path, "loose.py", "x = f()  # noqa\n")
    _write(tmp_path, REVISION, 'revision = "0001"\nchanged = True\n')

    found = findings(tmp_path, "main", "main")

    assert found == [
        "pyproject.toml: Ruff no longer selects PL",
        "loose.py:1: `# noqa` does not name the codes it silences",
        f"{REVISION} is on main, so a database may already be at it: add a revision instead",
    ]
