"""The check that refuses a change which loosens the checks instead of fixing the code."""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from ratchet import (
    Unreadable,
    added_lines,
    approved,
    contracts_loosening,
    findings,
    main,
    module_moves,
    moved_contracts,
    moved_mypy,
    moved_ruff,
    mypy_loosening,
    nested_problems,
    renamed,
    ruff_loosening,
    suppression_problems,
    tools_findings,
)

ROOT_RUFF = '[tool.ruff]\nline-length = {}\n[tool.ruff.lint]\nselect = ["E", "PL"]\n'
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


def test_any_other_ruff_setting_that_checks_less_is_refused() -> None:
    """Raises `line-length`, changes the target version, turns preview off and unsets a doc length,
    while lowering a line limit and changing how fixes are offered. Checks only the first four are
    reported."""
    base = {
        "line-length": 100,
        "target-version": "py311",
        "fix": False,
        "lint": {"preview": True, "pycodestyle": {"max-doc-length": 100, "max-line-length": 120}},
    }
    head = {
        "line-length": 1000,
        "target-version": "py39",
        "fix": True,
        "lint": {"preview": False, "pycodestyle": {"max-line-length": 110}},
    }

    assert ruff_loosening("x", base, head) == [
        "x: Ruff's line-length is now 1000",
        "x: Ruff's lint.preview is now False",
        "x: Ruff's target-version is now 'py39'",
        "x: Ruff's pycodestyle.max-doc-length is no longer set",
    ]


def test_a_new_ban_passes_and_a_lifted_one_is_refused() -> None:
    """Bans one more API, then lifts the first ban. Checks only the lifted ban is reported."""
    ban = {"msg": "type it instead"}

    def banning(*apis: str) -> dict[str, object]:
        return {"lint": {"flake8-tidy-imports": {"banned-api": dict.fromkeys(apis, ban)}}}

    one = banning("typing.no_type_check")
    two = banning("typing.no_type_check", "typing_extensions.no_type_check")

    assert ruff_loosening("x", {}, one) == []
    assert ruff_loosening("x", one, two) == []
    assert ruff_loosening("x", two, banning("typing_extensions.no_type_check")) == [
        "x: Ruff no longer bans typing.no_type_check"
    ]


def test_a_nested_configuration_may_only_extend_the_root_and_add_to_it() -> None:
    """Checks a configuration that extends the root and adds rules, exclusions and per-file
    ignores passes, and that an empty one, one extending another file, and one that selects or
    sets a line length of its own are each reported."""
    allowed = {
        "extend": "../../pyproject.toml",
        "src": ["src"],
        "extend-exclude": ["data"],
        "lint": {"extend-select": ["RUF"], "per-file-ignores": {"tests/*": ["PLR2004"]}},
    }
    elsewhere = {"extend": "../shared.toml"}
    own = {"extend": "../pyproject.toml", "line-length": 200, "lint": {"select": ["F"]}}

    assert nested_problems("c/d/pyproject.toml", allowed) == []
    assert nested_problems("c/ruff.toml", {}) == [
        "c/ruff.toml: a Ruff configuration below the root must extend the root one"
    ]
    assert nested_problems("c/ruff.toml", elsewhere) == [
        "c/ruff.toml: a Ruff configuration below the root must extend the root one"
    ]
    assert nested_problems("c/ruff.toml", own) == [
        "c/ruff.toml: Ruff's line-length may be set only in the root configuration",
        "c/ruff.toml: Ruff's lint.select may be set only in the root configuration",
    ]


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


def test_mypy_set_up_where_there_was_none_is_reported() -> None:
    """Starts checking with strict settings, an override and an exclusion."""
    head = {
        "strict": True,
        "files": ["src"],
        "plugins": ["pydantic.mypy"],
        "exclude": ["src/legacy"],
        "overrides": [{"module": "proxy.a", "disable_error_code": ["arg-type"]}],
    }

    assert mypy_loosening(moved_mypy({}, {}), head) == [
        "mypy: proxy.a has disable_error_code = 'arg-type'",
        "mypy: exclude changed in [tool.mypy]",
        "mypy: plugins changed in [tool.mypy]",
        "mypy: strict changed in [tool.mypy]",
    ]


def test_weaker_import_contracts_are_refused() -> None:
    """Removes a contract, narrows a forbidden contract and lets a lower layer import a higher."""
    base = {
        "contracts": [
            {"name": "gone", "type": "forbidden"},
            {
                "name": "weaker",
                "type": "forbidden",
                "source_modules": ["proxy.a", "proxy.b"],
                "forbidden_modules": ["proxy.c", "proxy.d"],
                "allow_indirect_imports": False,
            },
            {"name": "redrawn", "type": "layers", "layers": ["proxy.a", "proxy.b | proxy.c"]},
            {
                "name": "protected",
                "type": "protected",
                "protected_modules": ["proxy.db"],
                "allowed_importers": ["proxy.store"],
            },
        ]
    }
    head = {
        "contracts": [
            {
                "name": "weaker",
                "type": "forbidden",
                "source_modules": ["proxy.a"],
                "forbidden_modules": ["proxy.c"],
                "ignore_imports": ["proxy.a -> proxy.c"],
                "allow_indirect_imports": True,
            },
            {"name": "redrawn", "type": "layers", "layers": ["proxy.a", "proxy.b : proxy.c"]},
            {
                "name": "protected",
                "type": "protected",
                "protected_modules": ["proxy.db"],
                "allowed_importers": ["proxy.store", "proxy.web"],
            },
        ]
    }

    assert contracts_loosening(base, head) == [
        "import contract 'gone' is gone",
        "import contract 'weaker' ignores proxy.a -> proxy.c",
        "import contract 'weaker' now allows indirect imports",
        "import contract 'weaker': forbidden_modules no longer has proxy.d",
        "import contract 'weaker': source_modules no longer has proxy.b",
        "import contract 'redrawn' no longer refuses proxy.b -> proxy.c",
        "import contract 'redrawn' no longer refuses proxy.c -> proxy.b",
        "import contract 'protected': allowed_importers now has proxy.web",
    ]


def test_import_contracts_that_check_more_are_accepted() -> None:
    """Adds a layer, a peer, a forbidden module and a container, and makes a contract exhaustive."""
    base = {
        "contracts": [
            {"name": "layers", "type": "layers", "layers": ["proxy.web", "proxy.store"]},
            {"name": "within", "type": "layers", "layers": ["api", "db"], "containers": ["a"]},
            {
                "name": "forbidden",
                "type": "forbidden",
                "source_modules": ["proxy.core"],
                "forbidden_modules": ["proxy.web"],
            },
        ]
    }
    head = {
        "contracts": [
            {
                "name": "layers",
                "type": "layers",
                "layers": ["proxy.web", "proxy.core | proxy.jobs", "proxy.store", "proxy.shared"],
            },
            {
                "name": "within",
                "type": "layers",
                "layers": ["api", "db"],
                "containers": ["a", "b"],
                "exhaustive": True,
            },
            {
                "name": "forbidden",
                "type": "forbidden",
                "source_modules": ["proxy.core", "proxy.shared"],
                "forbidden_modules": ["proxy.web", "proxy.jobs"],
            },
            {"name": "new", "type": "independence", "modules": ["proxy.x", "proxy.y"]},
        ]
    }

    assert contracts_loosening(base, head) == []


def test_a_change_to_what_every_contract_sees_is_refused() -> None:
    """Stops reading imports made for type checking and changes the root package."""
    base = {"root_package": "proxy", "contracts": []}
    head = {"root_packages": ["proxy"], "exclude_type_checking_imports": True, "contracts": []}

    assert contracts_loosening(base, head) == [
        "import-linter: exclude_type_checking_imports changed in [tool.importlinter]",
        "import-linter: root_package changed in [tool.importlinter]",
        "import-linter: root_packages changed in [tool.importlinter]",
    ]


def test_a_layer_renamed_inside_a_container_is_reported_even_when_it_moved() -> None:
    """Renames a layer inside a container, which the move map does not follow."""
    base = {
        "contracts": [{"name": "c", "type": "layers", "layers": ["api", "db"], "containers": ["a"]}]
    }
    head = {
        "contracts": [
            {"name": "c", "type": "layers", "layers": ["api", "store"], "containers": ["a"]}
        ]
    }

    assert contracts_loosening(moved_contracts(base, {"a.db": "a.store"}), head) == [
        "import contract 'c' no longer refuses a.db -> a.api",
    ]


def test_a_layer_or_container_taken_away_is_refused() -> None:
    """Drops the lowest layer of one contract and a container of another."""
    base = {
        "contracts": [
            {"name": "layers", "type": "layers", "layers": ["proxy.web", "proxy.store"]},
            {"name": "within", "type": "layers", "layers": ["api", "db"], "containers": ["a", "b"]},
        ]
    }
    head = {
        "contracts": [
            {"name": "layers", "type": "layers", "layers": ["proxy.web"]},
            {"name": "within", "type": "layers", "layers": ["api", "db"], "containers": ["a"]},
        ]
    }

    assert contracts_loosening(base, head) == [
        "import contract 'layers' no longer refuses proxy.store -> proxy.web",
        "import contract 'within' no longer refuses b.db -> b.api",
    ]


def test_import_contracts_follow_package_moves_and_ignore_unordered_changes() -> None:
    """Renames a package and reorders peers and module lists, keeping layer order."""
    base = {
        "contracts": [
            {"name": "layers", "type": "layers", "layers": ["proxy.a", "proxy.b | proxy.old"]},
            {
                "name": "forbidden",
                "type": "forbidden",
                "source_modules": ["proxy.a", "proxy.b"],
                "forbidden_modules": ["proxy.old"],
            },
        ]
    }
    head = {
        "contracts": [
            {
                "name": "forbidden",
                "type": "forbidden",
                "source_modules": ["proxy.b", "proxy.a"],
                "forbidden_modules": ["proxy.new"],
            },
            {"name": "layers", "type": "layers", "layers": ["proxy.a", "proxy.new|proxy.b"]},
        ]
    }

    assert contracts_loosening(moved_contracts(base, {"proxy.old": "proxy.new"}), head) == []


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


@pytest.mark.parametrize(
    "comment",
    [
        "# fmt: off",
        "# fmt: skip",
        "#fmt:off",
        "# yapf: disable",
        "# isort: skip_file",
        "# isort: off",
        "# ruff: isort: skip_file",
    ],
)
def test_a_comment_that_turns_the_formatter_off_is_refused(comment: str) -> None:
    """Adds a comment that keeps the formatter or the import order off some lines. Checks it is
    reported."""
    source = f"a = [1,2]  {comment}\n"

    assert suppression_problems("a.py", source, {1}) == [
        "a.py:1: turns the formatter or the import order off in a comment"
    ]


def _lock(**versions: str) -> dict[str, object]:
    return {"package": [{"name": name, "version": v} for name, v in versions.items()]}


def test_a_checking_tool_taken_back_or_unlocked_is_refused_and_a_newer_one_is_not() -> None:
    """Upgrades Ruff and an unrelated package, takes mypy back a version and stops locking
    import-linter. Checks only the last two are reported."""
    base = _lock(ruff="0.16.7", mypy="2.4.1", **{"import-linter": "2.17", "httpx": "0.28.1"})
    head = _lock(ruff="0.17.0", mypy="2.3.9", httpx="0.27.0")

    assert tools_findings(base, head) == [
        "uv.lock no longer locks import-linter",
        "uv.lock takes mypy back from 2.4.1 to 2.3.9",
    ]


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


def test_renames_and_the_modules_they_move_are_read() -> None:
    """Reads a name-status listing with a rename, a change and an addition, then turns the renames
    into module names under mypy's roots. Checks only renames count, a package's `__init__` names
    the package, and a file outside the roots is no module."""
    listing = "\n".join(
        [
            "R100\tsrc/proxy/storage/__init__.py\tsrc/proxy/persistence/__init__.py",
            "R087\tsrc/proxy/storage/store.py\tsrc/proxy/persistence/store.py",
            "R100\tdocs/a.md\tdocs/b.md",
            "M\tsrc/proxy/models.py",
            "A\tsrc/proxy/shared/errors.py",
        ]
    )
    moves = renamed(listing)

    assert moves == {
        "src/proxy/storage/__init__.py": "src/proxy/persistence/__init__.py",
        "src/proxy/storage/store.py": "src/proxy/persistence/store.py",
        "docs/a.md": "docs/b.md",
    }
    assert module_moves(moves, ["src"]) == {
        "proxy.storage": "proxy.persistence",
        "proxy.storage.store": "proxy.persistence.store",
    }


def test_an_exemption_that_moves_with_its_file_is_not_new() -> None:
    """Moves a package, then reads the base's per-file ignores, mypy overrides and ignored imports
    as if they had followed it. Checks the moved exemptions are not reported, and one added for
    another file still is."""
    moves = {"src/proxy/storage/store.py": "src/proxy/persistence/store.py"}
    modules = {"proxy.storage": "proxy.persistence"}
    base_ruff = {"lint": {"per-file-ignores": {"src/proxy/storage/store.py": ["PLW2901"]}}}
    head_ruff = {
        "lint": {
            "per-file-ignores": {
                "src/proxy/persistence/store.py": ["PLW2901"],
                "src/proxy/models.py": ["PLR2004"],
            }
        }
    }
    base_mypy = {"overrides": [{"module": ["proxy.storage.*"], "disable_error_code": ["arg-type"]}]}
    head_mypy = {
        "overrides": [{"module": "proxy.persistence.*", "disable_error_code": ["arg-type"]}]
    }
    base_contracts = {
        "contracts": [{"name": "c", "ignore_imports": ["proxy.settings -> proxy.storage.store"]}]
    }
    head_contracts = {
        "contracts": [{"name": "c", "ignore_imports": ["proxy.settings->proxy.persistence.store"]}]
    }

    assert ruff_loosening("x", moved_ruff(base_ruff, "", moves), head_ruff) == [
        "x: Ruff ignores PLR2004 in src/proxy/models.py"
    ]
    assert mypy_loosening(moved_mypy(base_mypy, modules), head_mypy) == []
    assert contracts_loosening(moved_contracts(base_contracts, modules), head_contracts) == []


def test_patterns_of_a_nested_configuration_follow_moves_below_it() -> None:
    """Moves a file under a nested Ruff configuration, whose patterns are relative to it. Checks
    the pattern follows the file, and a pattern for a file that did not move is kept."""
    moves = {"components/a/src/old.py": "components/a/src/new.py"}
    config = {"per-file-ignores": {"src/old.py": ["E501"], "src/kept.py": ["E501"]}}

    assert moved_ruff(config, "components/a/", moves) == {
        "per-file-ignores": {"src/new.py": ["E501"], "src/kept.py": ["E501"]}
    }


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
    """Compares divergent branches. A stricter rule added to main is outside the change."""
    _git(tmp_path, "init", "--quiet", "--initial-branch=main")
    _write(tmp_path, "pyproject.toml", '[tool.ruff.lint]\nselect = ["E", "PL"]\n')
    _write(tmp_path, REVISION, 'revision = "0001"\n')
    _git(tmp_path, "add", "--all")
    _git(tmp_path, "commit", "--quiet", "--message", "released")
    _git(tmp_path, "branch", "change")
    _write(tmp_path, "pyproject.toml", '[tool.ruff.lint]\nselect = ["E", "PL", "RUF"]\n')
    _git(tmp_path, "add", "pyproject.toml")
    _git(tmp_path, "commit", "--quiet", "--message", "lint changes on main")
    _git(tmp_path, "switch", "--quiet", "change")
    _write(tmp_path, "clean.py", "def f() -> int:\n    return 1\n")
    _git(tmp_path, "add", "clean.py")
    _git(tmp_path, "commit", "--quiet", "--message", "clean branch change")

    assert findings(tmp_path, "main") == []

    _write(tmp_path, "pyproject.toml", '[tool.ruff.lint]\nselect = ["E"]\n')
    _write(tmp_path, "loose.py", "x = f()  # noqa\n")
    _write(tmp_path, REVISION, 'revision = "0001"\nchanged = True\n')

    found = findings(tmp_path, "main")

    assert found == [
        "pyproject.toml: Ruff no longer selects PL",
        "loose.py:1: `# noqa` does not name the codes it silences",
        f"{REVISION} is on the branch this change is for, so a database may already be at it: "
        "add a revision instead",
    ]


OLD_COMMIT = "a" * 40
NEW_COMMIT = "b" * 40
WRITERS = {"maintainer"}


def _comment(body: str, login: str = "maintainer") -> dict[str, object]:
    return {"body": body, "user": {"login": login}}


@pytest.mark.parametrize(
    "comments",
    [
        [_comment(f"/approve-loosening {OLD_COMMIT}")],
        [
            _comment(f"/approve-loosening {NEW_COMMIT}"),
            _comment(f"/approve-loosening {OLD_COMMIT}"),
        ],
    ],
)
def test_an_approval_holds_for_its_own_commit_in_any_order(
    comments: list[dict[str, object]],
) -> None:
    """Approves one commit, alone or among approvals of others in either order. Checks it counts
    for that commit, and not for another."""
    assert approved(comments, OLD_COMMIT, WRITERS)
    assert approved([*reversed(comments)], OLD_COMMIT, WRITERS)
    assert not approved([c for c in comments if OLD_COMMIT in str(c["body"])], NEW_COMMIT, WRITERS)


@pytest.mark.parametrize(
    ("body", "login", "head"),
    [
        (f"/approve-loosening {OLD_COMMIT}", "contributor", OLD_COMMIT),
        (f"/approve-loosening {OLD_COMMIT[:12]}", "maintainer", OLD_COMMIT),
        (f"> /approve-loosening {OLD_COMMIT}", "maintainer", OLD_COMMIT),
        (f"To approve:\n```\n/approve-loosening {OLD_COMMIT}\n```", "maintainer", OLD_COMMIT),
        (f"/approve-loosening {OLD_COMMIT}\nand more", "maintainer", OLD_COMMIT),
        ("/approve-loosening ", "maintainer", ""),
    ],
)
def test_an_approval_needs_a_writer_and_a_comment_that_is_only_the_command(
    body: str, login: str, head: str
) -> None:
    """Refuses an approval by someone who cannot write, of a shortened commit, quoted, shown in a
    code block or followed by more text, or with no commit under review."""
    assert not approved([_comment(body, login)], head, WRITERS)


def test_approval_accepts_findings_only_for_the_commit_and_still_needs_a_successful_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Reads saved comment pages and permissions. Checks a finding fails without an approval of the
    commit under review or by a reader, passes with a writer's, and that unreadable input still
    fails."""
    unreadable_exit_code = 2
    pages = tmp_path / "approvals.json"
    pages.write_text(json.dumps([[_comment(f"/approve-loosening {OLD_COMMIT}")]]), encoding="utf-8")
    writer, reader = tmp_path / "writer.json", tmp_path / "reader.json"
    writer.write_text(json.dumps({"maintainer": "admin"}), encoding="utf-8")
    reader.write_text(json.dumps({"maintainer": "read"}), encoding="utf-8")
    monkeypatch.setattr(
        "ratchet.findings",
        Mock(side_effect=[["finding"]] * 4 + [Unreadable("missing base")]),
    )

    def run(head: str, permissions: Path) -> int:
        saved = ["--approvals", str(pages), "--permissions", str(permissions)]
        return main(["--base", "main", "--head", head, *saved])

    assert run(NEW_COMMIT, writer) == 1
    assert run(OLD_COMMIT, reader) == 1
    assert run(OLD_COMMIT, writer) == 0
    assert run(OLD_COMMIT, tmp_path / "none.json") == unreadable_exit_code
    assert run(OLD_COMMIT, writer) == unreadable_exit_code


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git, which CI has")
def test_a_file_moved_with_git_keeps_its_exemption(tmp_path: Path) -> None:
    """Commits a file with a per-file ignore, branches off, moves the file with `git mv` and the
    ignore with it. Checks nothing is found."""
    _git(tmp_path, "init", "--quiet", "--initial-branch=main")
    ignores = '[tool.ruff.lint.per-file-ignores]\n"{}" = ["PLR2004"]\n'
    _write(tmp_path, "pyproject.toml", ignores.format("src/old.py"))
    _write(tmp_path, "src/old.py", "def f(x: int) -> bool:\n    return x == 7\n")
    _git(tmp_path, "add", "--all")
    _git(tmp_path, "commit", "--quiet", "--message", "before")
    _git(tmp_path, "switch", "--quiet", "--create", "move")
    _git(tmp_path, "mv", "src/old.py", "src/new.py")
    _write(tmp_path, "pyproject.toml", ignores.format("src/new.py"))

    assert findings(tmp_path, "main") == []


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git, which CI has")
def test_a_new_nested_configuration_that_selects_less_is_found(tmp_path: Path) -> None:
    """Adds a component configuration that extends the root but replaces its rules, and raises the
    root's line length. Checks each is reported once, and the raise not again for the component."""
    _git(tmp_path, "init", "--quiet", "--initial-branch=main")
    _write(tmp_path, "pyproject.toml", ROOT_RUFF.format(100))
    _git(tmp_path, "add", "--all")
    _git(tmp_path, "commit", "--quiet", "--message", "root")
    _git(tmp_path, "switch", "--quiet", "--create", "change")
    _write(tmp_path, "pyproject.toml", ROOT_RUFF.format(1000))
    _write(
        tmp_path,
        "c/pyproject.toml",
        '[tool.ruff]\nextend = "../pyproject.toml"\n[tool.ruff.lint]\nselect = ["E"]\n',
    )

    assert findings(tmp_path, "main") == [
        "c/pyproject.toml: Ruff's lint.select may be set only in the root configuration",
        "pyproject.toml: Ruff's line-length is now 1000",
    ]


NEEDS_GIT_AND_RUFF = pytest.mark.skipif(
    shutil.which("git") is None or importlib.util.find_spec("ruff") is None,
    reason="needs git and Ruff, which CI has",
)
LONG_LINE = 'x = "a line well over twenty characters"\n'


def _ruff_finds_long_lines(root: Path) -> bool:
    """Whether the real Ruff, run on the project, still reports the long line."""
    checked = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--no-cache", "--quiet", "--select", "E501", "."],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
    )
    return "E501" in checked.stdout


@NEEDS_GIT_AND_RUFF
@pytest.mark.parametrize(
    ("path", "text", "still_checked"),
    [
        ("sub/ruff.toml", "", False),
        ("pyproject.toml", '[tool.ruff]\nextend = "shared.toml"\nline-length = 20\n', False),
        ("sub/ruff.toml", 'extend = "../shared.toml"\n', False),
        (
            "sub/pyproject.toml",
            '[tool.ruff]\nextend = "../pyproject.toml"\nline-length = 200\n',
            False,
        ),
        (
            "sub/pyproject.toml",
            '[tool.ruff]\nextend = "../pyproject.toml"\nsrc = ["."]\n'
            '[tool.ruff.lint]\nextend-select = ["RUF"]\n',
            True,
        ),
    ],
)
def test_a_nested_configuration_is_reported_whenever_real_ruff_checks_less(
    tmp_path: Path, path: str, text: str, still_checked: bool
) -> None:
    """Adds a configuration below a root that limits lines to 20 characters, and runs the real
    Ruff. Checks the ratchet reports every configuration under which Ruff stops reporting the long
    line, and passes the one under which it still does."""
    _git(tmp_path, "init", "--quiet", "--initial-branch=main")
    _write(tmp_path, "pyproject.toml", "[tool.ruff]\nline-length = 20\n")
    _write(
        tmp_path, "shared.toml", "line-length = 200\n[lint.pycodestyle]\nmax-line-length = 1000\n"
    )
    _write(tmp_path, "sub/a.py", LONG_LINE)
    _git(tmp_path, "add", "--all")
    _git(tmp_path, "commit", "--quiet", "--message", "root")
    _git(tmp_path, "switch", "--quiet", "--create", "change")
    assert _ruff_finds_long_lines(tmp_path)

    _write(tmp_path, path, text)

    assert _ruff_finds_long_lines(tmp_path) is still_checked
    assert bool(findings(tmp_path, "main")) is not still_checked


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git, which CI has")
def test_a_change_to_what_ci_runs_is_found_and_a_new_version_is_not(tmp_path: Path) -> None:
    """Bumps a hook's and an action's version and adds a comment, then gives mypy an exclusion and
    edits a workflow. Checks only the second pair is reported."""
    hooks = "repos:\n  - repo: local\n    rev: {}\n    hooks:\n      - id: mypy\n"
    workflow = "on: pull_request\njobs:\n  a:\n    steps:\n      - uses: actions/checkout@{}\n"
    _git(tmp_path, "init", "--quiet", "--initial-branch=main")
    _write(tmp_path, ".pre-commit-config.yaml", hooks.format("v1"))
    _write(tmp_path, ".github/workflows/ci.yml", workflow.format("v6"))
    _git(tmp_path, "add", "--all")
    _git(tmp_path, "commit", "--quiet", "--message", "hooks")
    _git(tmp_path, "switch", "--quiet", "--create", "change")
    _write(tmp_path, ".pre-commit-config.yaml", "# the hooks\n" + hooks.format("v2"))
    _write(tmp_path, ".github/workflows/ci.yml", workflow.format("v7"))

    assert findings(tmp_path, "main") == []

    _write(tmp_path, ".pre-commit-config.yaml", hooks.format("v2") + "        exclude: src/\n")
    _write(tmp_path, ".github/workflows/ci.yml", "on: workflow_dispatch\n")

    assert findings(tmp_path, "main") == [
        ".github/workflows/ci.yml changes which checks CI runs, or how",
        ".pre-commit-config.yaml changes which checks CI runs, or how",
    ]


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git, which CI has")
def test_a_revision_added_where_the_change_is_not_going_is_not_its_concern(tmp_path: Path) -> None:
    """Adds a revision to main after a branch left it, as a fix released there would. Checks the
    branch, which does not have it, is not reported for it, and is for editing one it had."""
    later = REVISION.replace("0001_initial", "0002_fix")
    _git(tmp_path, "init", "--quiet", "--initial-branch=main")
    _write(tmp_path, REVISION, 'revision = "0001"\n')
    _git(tmp_path, "add", "--all")
    _git(tmp_path, "commit", "--quiet", "--message", "first")
    _git(tmp_path, "branch", "feature")
    _write(tmp_path, later, 'revision = "0002"\n')
    _git(tmp_path, "add", "--all")
    _git(tmp_path, "commit", "--quiet", "--message", "fix on main")
    _git(tmp_path, "switch", "--quiet", "feature")

    assert findings(tmp_path, "main") == []

    _write(tmp_path, REVISION, 'revision = "0001"\nchanged = True\n')

    assert findings(tmp_path, "main") == [
        f"{REVISION} is on the branch this change is for, so a database may already be at it: "
        "add a revision instead"
    ]
