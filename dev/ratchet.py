"""Refuse a change that loosens the checks instead of fixing the code.

    python dev/ratchet.py --base origin/<branch the change is for> [--root <checkout>]

It compares the working tree with where it left `--base`, and fails when the change:

- exempts more from Ruff: a rule no longer selected, a rule ignored everywhere or in one more file,
  a path excluded, a complexity limit raised, or a configuration below the root that does not
  extend the root one;
- exempts more from mypy: a new override, fewer files checked, or a change to established settings;
- removes an import contract or makes it refuse less, or changes import-linter's own settings;
- adds a file whose settings take precedence over `pyproject.toml`, such as `mypy.ini`;
- adds a `# noqa` or `# type: ignore` that does not name its codes and give a reason, silences a
  complexity rule inline, configures Ruff or mypy in a comment, or turns the formatter off;
- changes or removes an Alembic revision the branch it is for already has, where a database may
  already be;
- changes the pre-commit hooks or the workflows CI runs, other than the version of a hook or an
  action, or takes a checking tool back to an older version in `uv.lock`.

An exemption that moves with its file, in a per-file ignore, a mypy override or an ignored import,
is the same exemption. A move counts when git sees the file renamed, so move files with `git mv`.

A loosening that is right is a maintainer's recorded decision, for one commit: CI lets it through
when someone GitHub says can write to the repository has commented `/approve-loosening <commit>` on
the pull request, and nothing else, naming the commit under review in full. With one maintainer
that is the author's own decision, on the record, not a second review. A later push is a new
commit, which needs a comment of its own.

CI runs the copy of this script on the branch the change is for, against a checkout of the change
given as `--root`, so a change cannot rewrite the check that judges it. The workflow that runs it
comes from the change, so review is what keeps that workflow running it. The script only reads the
checkout, and uses only the standard library, so it runs without installing the project.
"""

from __future__ import annotations

import argparse
import io
import json
import posixpath
import re
import subprocess
import sys
import tokenize
import tomllib
from collections.abc import Iterable, Mapping
from pathlib import Path, PurePosixPath
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
REVISIONS = "components/enterprise-mcp-proxy/src/proxy/migrations/versions/"
PYTHON = ("*.py", "*.pyi")
# Each of these, beside `pyproject.toml`, takes precedence over it for a tool it configures.
PRECEDING = ("mypy.ini", ".mypy.ini", "setup.cfg", ".importlinter", "ruff.toml", ".ruff.toml")
RUFF_FILES = ("ruff.toml", ".ruff.toml")
# The Ruff settings that hold limits, such as the most branches a function may have.
LIMITS = ("mccabe", "pycodestyle", "pylint")
# Ruff settings compared on their own below, and ones that change only how Ruff fixes or reports.
# Any other setting, such as `line-length` or `target-version`, is compared as a whole.
RUFF_APART = {
    *(f"{prefix}{key}" for prefix in ("", "extend-") for key in ("select", "ignore", "exclude")),
    "per-file-ignores",
    "extend-per-file-ignores",
    "extend",
    "lint",
    *LIMITS,
    "fix",
    "fixable",
    "extend-fixable",
    "unfixable",
    "extend-unfixable",
    "unsafe-fixes",
    "extend-safe-fixes",
    "extend-unsafe-fixes",
    "show-fixes",
    "output-format",
    "cache-dir",
    "format",
    # Where the project's own modules are, for sorting imports; it turns no rule off.
    "src",
}
COMPLEXITY = re.compile(r"C90\d|PLR09\d\d|PLR1702")
NOQA = re.compile(
    r"#\s*noqa\b(?::\s*(?P<codes>[A-Z]+\d+(?:\s*,\s*[A-Z]+\d+)*))?(?P<rest>.*)", re.IGNORECASE
)
TYPE_IGNORE = re.compile(r"#\s*type:\s*ignore\b(?:\[(?P<codes>[^\]]*)\])?(?P<rest>.*)")
CONFIGURING_COMMENT = re.compile(r"#\s*(?:ruff|flake8)\s*:\s*noqa|#\s*mypy\s*:", re.IGNORECASE)
# Comments that keep the formatter or the import order off some lines; Ruff obeys both.
FORMATTER_OFF = re.compile(
    r"#\s*fmt\s*:\s*(?:off|skip)\b"
    r"|#\s*yapf\s*:\s*disable\b"
    r"|#\s*(?:ruff\s*:\s*)?isort\s*:\s*(?:off|skip_file|skip)\b",
    re.IGNORECASE,
)
# Files that decide which checks CI runs: the pre-commit hooks it runs and its workflows. Any change
# to them is for a person to look at, except a new version of a hook or of an action, which
# Dependabot proposes every week.
PRE_COMMIT = ".pre-commit-config.yaml"
WORKFLOWS = ".github/workflows/"
ACTION_VERSION = re.compile(r"^(-\s*)?uses:\s*([^@\s]+)@\S+")
# The tools that do the checking. A newer one is Dependabot's routine; an older one, or none, may
# check less.
CHECK_TOOLS = ("import-linter", "mypy", "pre-commit", "pre-commit-hooks", "ruff")
REASON = re.compile(r"[A-Za-z]{2,}")
HUNK = re.compile(r"@@ -\S+ \+(?P<start>\d+)")
APPROVE = "/approve-loosening"
# Who may approve: the permissions GitHub gives someone who can write to the repository.
WRITERS = {"admin", "write"}
COMMIT = re.compile(r"[0-9a-f]{40}")
CONTRACT_MODULES = (
    "allowed_importers",
    "ancestors",
    "containers",
    "forbidden_modules",
    "modules",
    "packages_with_private_modules",
    "protected_modules",
    "skip_descendants",
    "source_modules",
)

Table = dict[str, Any]


class Unreadable(Exception):
    """Git or a configuration file could not be read, so nothing was compared."""


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "core.quotePath=false", *args],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode:
        raise Unreadable(f"git {args[0]} failed: {result.stderr.strip()}")
    return result.stdout


def _parsed(text: str, where: str) -> Table:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise Unreadable(f"{where} is not valid TOML: {exc}") from exc


def _toml_at(root: Path, commit: str, path: str) -> Table:
    """A TOML file as it was at a commit; nothing if it did not exist there."""
    listed = _git(root, "ls-tree", "--name-only", commit, "--", path)
    if not listed.strip():
        return {}
    return _parsed(_git(root, "show", f"{commit}:{path}"), f"{path} at {commit}")


def _toml_here(root: Path, path: str) -> Table:
    file = root / path
    return _parsed(file.read_text(encoding="utf-8"), path) if file.is_file() else {}


def _tool(document: Table, name: str) -> Table:
    tool: Table = document.get("tool", {}).get(name, {})
    return tool


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value]


# Ruff


def _listed(config: Table, key: str) -> set[str]:
    """What a Ruff setting lists, at the top level or under `lint`, its `extend-` form included."""
    found: set[str] = set()
    for table in (config, config.get("lint", {})):
        for name in (key, f"extend-{key}"):
            found.update(table.get(name, []))
    return found


def _per_file(config: Table) -> set[tuple[str, str]]:
    """Each file pattern with each rule it is exempt from."""
    pairs: set[tuple[str, str]] = set()
    for table in (config, config.get("lint", {})):
        for name in ("per-file-ignores", "extend-per-file-ignores"):
            for pattern, codes in table.get(name, {}).items():
                pairs.update((pattern, code) for code in codes)
    return pairs


def _settings(config: Table) -> Table:
    """Each limit and each other setting that bears on what Ruff checks, by where it is set."""
    lint = config.get("lint", {})
    found: Table = {}
    for section in LIMITS:
        for key, value in {**config.get(section, {}), **lint.get(section, {})}.items():
            found[f"{section}.{key}"] = value
    for prefix, table in (("", config), ("lint.", lint)):
        found.update(
            {f"{prefix}{key}": value for key, value in table.items() if key not in RUFF_APART}
        )
    # A banned API is compared on its own below: a new ban checks more.
    tidy = found.pop("lint.flake8-tidy-imports", None)
    if isinstance(tidy, dict):
        rest = {key: value for key, value in tidy.items() if key != "banned-api"}
        found.update({f"lint.flake8-tidy-imports.{key}": value for key, value in rest.items()})
    return found


def _banned(config: Table) -> set[str]:
    tidy = config.get("lint", {}).get("flake8-tidy-imports", {})
    return set(tidy.get("banned-api", {}))


def _raised(before: Any, after: Any) -> bool:
    """Whether a setting allows more now: a lower number is stricter, any other change is not."""
    numbers = (int, float)
    if all(isinstance(each, numbers) and not isinstance(each, bool) for each in (before, after)):
        return bool(after > before)
    return bool(after != before)


def ruff_loosening(where: str, base: Table, head: Table) -> list[str]:
    """How a Ruff configuration exempts more than it did."""
    found = [
        f"{where}: Ruff no longer selects {code}"
        for code in sorted(_listed(base, "select") - _listed(head, "select"))
    ]
    found += [
        f"{where}: Ruff ignores {code}"
        for code in sorted(_listed(head, "ignore") - _listed(base, "ignore"))
    ]
    found += [
        f"{where}: Ruff ignores {code} in {pattern}"
        for pattern, code in sorted(_per_file(head) - _per_file(base))
    ]
    found += [
        f"{where}: Ruff excludes {path}"
        for path in sorted(_listed(head, "exclude") - _listed(base, "exclude"))
    ]
    before, after = _settings(base), _settings(head)
    found += [
        f"{where}: Ruff's {name} is now {value!r}"
        for name, value in sorted(after.items())
        if name not in before or _raised(before[name], value)
    ]
    found += [
        f"{where}: Ruff's {name} is no longer set" for name in sorted(before.keys() - after.keys())
    ]
    found += [
        f"{where}: Ruff no longer bans {api}" for api in sorted(_banned(base) - _banned(head))
    ]
    return found


# A configuration below the root replaces the root's settings for its directory, in ways that are
# hard to read off the file: an empty `ruff.toml` alone turns most rules off. So one may only extend
# the root and add to it, and only the root's settings decide what is checked.
NESTED_SETTINGS = {"extend", "src", "extend-exclude", "lint"}
NESTED_LINT = {"extend-select", "per-file-ignores", "extend-per-file-ignores"}
# Rule settings Ruff still reads above `lint`, where they would compete with the ones under it.
TOP_LEVEL_RULES = {
    *(f"{prefix}{key}" for prefix in ("", "extend-") for key in ("select", "ignore")),
    "per-file-ignores",
    "extend-per-file-ignores",
}


def nested_problems(path: str, config: Table) -> list[str]:
    """What a configuration below the root sets that only the root may: anything but extending
    the root, its own source roots, and more exclusions, rules and per-file ignores."""
    directory = PurePosixPath(path).parent
    target = str(config.get("extend", ""))
    resolved = posixpath.normpath(str(directory / target)) if target else ""
    found = []
    if resolved != "pyproject.toml":
        found.append(f"{path}: a Ruff configuration below the root must extend the root one")
    found += [
        f"{path}: Ruff's {key} may be set only in the root configuration"
        for key in sorted(config.keys() - NESTED_SETTINGS)
    ]
    found += [
        f"{path}: Ruff's lint.{key} may be set only in the root configuration"
        for key in sorted(config.get("lint", {}).keys() - NESTED_LINT)
    ]
    return found


def _ruff_config(document: Table, path: str) -> Table:
    if PurePosixPath(path).name in RUFF_FILES:
        return document
    return _tool(document, "ruff")


def _is_ruff_config(path: str) -> bool:
    """Whether Ruff reads the file; one at the root other than `pyproject.toml` is in PRECEDING."""
    name = PurePosixPath(path).name
    return name == "pyproject.toml" or (name in RUFF_FILES and "/" in path)


def _is_ruff_config_here(root: Path, path: str) -> bool:
    """Whether Ruff reads the file as it is now: a `ruff.toml` even when empty, a `pyproject.toml`
    only with a `[tool.ruff]` table."""
    if PurePosixPath(path).name in RUFF_FILES:
        return (root / path).is_file()
    return "ruff" in _toml_here(root, path).get("tool", {})


def _ruff_findings(root: Path, since: str, moves: Mapping[str, str]) -> list[str]:
    here = _git(root, "ls-files", "--cached", "--others", "--exclude-standard").splitlines()
    before = _git(root, "ls-tree", "-r", "--name-only", since).splitlines()
    found: list[str] = []
    for path in sorted({*here, *before}):
        if not _is_ruff_config(path):
            continue
        new = _ruff_config(_toml_here(root, path), path)
        if path == "pyproject.toml":
            found += [
                f"{path}: set Ruff's {key} under [tool.ruff.lint]"
                for key in sorted(new.keys() & TOP_LEVEL_RULES)
            ]
            # What the root inherits is not compared here, so it may inherit nothing.
            if "extend" in new:
                found.append(f"{path}: the root Ruff configuration may not extend another one")
        elif _is_ruff_config_here(root, path):
            found += nested_problems(path, new)
        directory = "" if "/" not in path else f"{PurePosixPath(path).parent}/"
        old = moved_ruff(_ruff_config(_toml_at(root, since, path), path), directory, moves)
        found += ruff_loosening(path, old, new)
    return found


# mypy and import-linter


def _overrides(mypy: Table) -> set[tuple[str, str, str]]:
    """Each module an override names, with each setting it gives that module."""
    items: set[tuple[str, str, str]] = set()
    for override in mypy.get("overrides", []):
        settings = {key: value for key, value in override.items() if key != "module"}
        for module in _as_list(override.get("module", [])):
            for key, value in settings.items():
                items.update((module, key, repr(each)) for each in _as_list(value))
    return items


def mypy_loosening(base: Table, head: Table) -> list[str]:
    """How `[tool.mypy]` checks less than it did."""
    found = [
        f"mypy: {module} has {key} = {value}"
        for module, key, value in sorted(_overrides(head) - _overrides(base))
    ]
    found += [
        f"mypy no longer checks {path}"
        for path in sorted(
            set(_as_list(base.get("files", []))) - set(_as_list(head.get("files", [])))
        )
    ]
    settled = {key: value for key, value in base.items() if key not in {"overrides", "files"}}
    current = {key: value for key, value in head.items() if key not in {"overrides", "files"}}
    found += [
        f"mypy: {key} changed in [tool.mypy]"
        for key in sorted(settled.keys() | current.keys())
        if settled.get(key) != current.get(key)
    ]
    return found


# What a contract checks. Removing a module from the first keys checks less, and so does adding one
# to the second; a layers contract is compared by the imports it refuses.
CHECKED_MODULES = (
    "ancestors",
    "forbidden_modules",
    "modules",
    "packages_with_private_modules",
    "protected_modules",
    "source_modules",
)
EXEMPTED_MODULES = ("allowed_importers", "exhaustive_ignores", "skip_descendants")
COMPARED_APART = {
    *CHECKED_MODULES,
    *EXEMPTED_MODULES,
    "allow_indirect_imports",
    "broken_contract_guidance",
    "containers",
    "exhaustive",
    "ignore_imports",
    "layers",
    "name",
}


def _layers(contract: Table) -> list[tuple[list[str], bool]]:
    """Each layer, top first, as its modules and whether they are independent of each other."""
    layers = []
    for layer in _as_list(contract.get("layers", [])):
        peers = [
            peer.strip().removeprefix("(").removesuffix(")") for peer in re.split("[|:]", layer)
        ]
        layers.append((peers, ":" not in layer))
    return layers


def _refused_imports(contract: Table) -> set[tuple[str, str]]:
    """Each import a layers contract refuses, as `(importer, imported)`."""
    layers = _layers(contract)
    relative: set[tuple[str, str]] = set()
    for index, (higher, _) in enumerate(layers):
        for lower, _ in layers[index + 1 :]:
            relative.update((low, high) for low in lower for high in higher)
    for peers, independent in layers:
        if independent:
            relative.update((one, other) for one in peers for other in peers if one != other)
    containers = _as_list(contract.get("containers", []))
    if not containers:
        return relative
    return {
        (f"{container}.{importer}", f"{container}.{imported}")
        for container in containers
        for importer, imported in relative
    }


def _narrowed(name: object, base: Table, head: Table) -> list[str]:
    """How a contract that still exists checks less than it did."""
    found = [
        f"import contract {name!r}: {key} no longer has {module}"
        for key in CHECKED_MODULES
        for module in sorted(set(_as_list(base.get(key, []))) - set(_as_list(head.get(key, []))))
    ]
    found += [
        f"import contract {name!r}: {key} now has {module}"
        for key in EXEMPTED_MODULES
        for module in sorted(set(_as_list(head.get(key, []))) - set(_as_list(base.get(key, []))))
    ]
    found += [
        f"import contract {name!r} no longer refuses {importer} -> {imported}"
        for importer, imported in sorted(_refused_imports(base) - _refused_imports(head))
    ]
    if base.get("exhaustive") and not head.get("exhaustive"):
        found.append(f"import contract {name!r} is no longer exhaustive")
    other = (base.keys() | head.keys()) - COMPARED_APART
    found += [
        f"import contract {name!r}: {key} changed"
        for key in sorted(other)
        if base.get(key) != head.get(key)
    ]
    return found


def contracts_loosening(base: Table, head: Table) -> list[str]:
    """How the import contracts check less than they did; a new or tighter contract passes."""
    now = {contract.get("name"): contract for contract in head.get("contracts", [])}
    # Settings beside the contracts, such as `root_package` or `exclude_type_checking_imports`,
    # decide which imports every contract sees, so any change to them is for a person to judge.
    found = [
        f"import-linter: {key} changed in [tool.importlinter]"
        for key in sorted((base.keys() | head.keys()) - {"contracts"})
        if base.get(key) != head.get(key)
    ]
    for contract in base.get("contracts", []):
        name = contract.get("name")
        current = now.get(name)
        if current is None:
            found.append(f"import contract {name!r} is gone")
            continue
        ignored = _rules(current) - _rules(contract)
        found += [f"import contract {name!r} ignores {each}" for each in sorted(ignored)]
        if current.get("allow_indirect_imports") and not contract.get("allow_indirect_imports"):
            found.append(f"import contract {name!r} now allows indirect imports")
        found += _narrowed(name, contract, current)
    return found


def _rule(text: str) -> str:
    """An ignored import as `importer -> imported`, however it was spaced."""
    importer, arrow, imported = text.partition("->")
    return f"{importer.strip()} -> {imported.strip()}" if arrow else text.strip()


def _rules(contract: Table) -> set[str]:
    return {_rule(each) for each in contract.get("ignore_imports", [])}


# Files that moved. An exemption that moves with its file is the same exemption, so the base's
# configuration is read as if it had followed every file git sees renamed: `git mv`, or both sides
# staged, and the content similar enough for git to pair them.

PER_FILE = ("per-file-ignores", "extend-per-file-ignores")


def renamed(name_status: str) -> dict[str, str]:
    """Where each file the change moved went, from `git diff --name-status -M`."""
    moves: dict[str, str] = {}
    for line in name_status.splitlines():
        match line.split("\t"):
            case [status, old, new] if status.startswith("R"):
                moves[old] = new
    return moves


def _module(path: str, roots: Iterable[str]) -> str | None:
    """The module a Python file is, under the first of mypy's roots that holds it."""
    file = PurePosixPath(path)
    if file.suffix not in {".py", ".pyi"}:
        return None
    for root in roots:
        if file.is_relative_to(root):
            parts = file.relative_to(root).with_suffix("").parts
            parts = parts[:-1] if parts[-1] == "__init__" else parts
            return ".".join(parts) or None
    return None


def module_moves(moves: Mapping[str, str], roots: Iterable[str]) -> dict[str, str]:
    """The moves of Python files under mypy's roots, as module names."""
    roots = list(roots)
    modules: dict[str, str] = {}
    for old, new in moves.items():
        before, after = _module(old, roots), _module(new, roots)
        if before and after:
            modules[before] = after
    return modules


def _moved_module(name: str, modules: Mapping[str, str]) -> str:
    """A module name, or a pattern ending in `.*`, after the moves; a package's move carries the
    modules inside it, unless one of them moved elsewhere."""
    stem, star = (name.removesuffix(".*"), ".*") if name.endswith(".*") else (name, "")
    for old in sorted(modules, key=len, reverse=True):
        if stem == old or stem.startswith(f"{old}."):
            return modules[old] + stem.removeprefix(old) + star
    return name


def _followed(ignores: Mapping[str, Any], directory: str, moves: Mapping[str, str]) -> Table:
    followed: Table = {}
    for pattern, codes in ignores.items():
        target = moves.get(f"{directory}{pattern}")
        moved = target is not None and target.startswith(directory)
        followed[target.removeprefix(directory) if target and moved else pattern] = codes
    return followed


def moved_ruff(config: Table, directory: str, moves: Mapping[str, str]) -> Table:
    """A Ruff configuration whose per-file ignores name the files where they are now. `directory`
    is the configuration's own, which its patterns are relative to, with a trailing `/`."""
    moved = {
        **config,
        **{name: _followed(config[name], directory, moves) for name in PER_FILE if name in config},
    }
    lint = config.get("lint", {})
    if lint:
        moved["lint"] = {
            **lint,
            **{name: _followed(lint[name], directory, moves) for name in PER_FILE if name in lint},
        }
    return moved


def moved_mypy(mypy: Table, modules: Mapping[str, str]) -> Table:
    """A mypy configuration whose overrides name the modules where they are now."""
    if "overrides" not in mypy:
        return mypy
    overrides = [
        {
            **override,
            "module": [
                _moved_module(each, modules) for each in _as_list(override.get("module", []))
            ],
        }
        for override in mypy["overrides"]
    ]
    return {**mypy, "overrides": overrides}


def _moved_layer(layer: str, modules: Mapping[str, str]) -> str:
    """Keep the layer separator and optional module markers intact during a package move."""
    separator = ":" if ":" in layer else "|"
    peers = []
    for peer in layer.split(separator):
        name = peer.strip()
        if name.startswith("(") and name.endswith(")"):
            peers.append(f"({_moved_module(name[1:-1], modules)})")
        else:
            peers.append(_moved_module(name, modules))
    return separator.join(sorted(peers))


def moved_contracts(importlinter: Table, modules: Mapping[str, str]) -> Table:
    """Import contracts that refer to renamed packages by their current names."""
    contracts = []
    for contract in importlinter.get("contracts", []):
        rules = [_rule(each).partition(" -> ") for each in contract.get("ignore_imports", [])]
        ignored = [
            f"{_moved_module(importer, modules)} -> {_moved_module(imported, modules)}"
            if arrow
            else importer
            for importer, arrow, imported in rules
        ]
        moved = {
            **contract,
            "ignore_imports": ignored,
            **{
                key: [_moved_module(each, modules) for each in _as_list(contract[key])]
                for key in CONTRACT_MODULES
                if key in contract
            },
        }
        # With containers, layer names are relative to each container and are not followed: a layer
        # renamed inside a container reads as a rule lost, so that move takes the label. No contract
        # here uses containers.
        if "layers" in contract and not contract.get("containers"):
            moved["layers"] = [
                _moved_layer(layer, modules) for layer in _as_list(contract["layers"])
            ]
        contracts.append(moved)
    return {**importlinter, "contracts": contracts}


# Suppressions written in the code


def added_lines(diff: str) -> dict[str, set[int]]:
    """The lines each file gained, by their number in the new file, from `git diff -U0`."""
    added: dict[str, set[int]] = {}
    path: str | None = None
    in_header = False
    line = 0
    for text in diff.splitlines():
        if text.startswith("diff --git "):
            in_header, path = True, None
        elif in_header and text.startswith("+++ "):
            path = text.removeprefix("+++ b/") if text.startswith("+++ b/") else None
        elif hunk := HUNK.match(text):
            in_header, line = False, int(hunk["start"])
        elif not in_header and text.startswith("+") and path is not None:
            added.setdefault(path, set()).add(line)
            line += 1
    return added


def _comment_problems(comment: str) -> list[str]:
    if CONFIGURING_COMMENT.search(comment):
        return ["configures Ruff or mypy in a comment; configure them in pyproject.toml"]
    if FORMATTER_OFF.search(comment):
        return ["turns the formatter or the import order off in a comment"]
    problems: list[str] = []
    for pattern, name in ((NOQA, "noqa"), (TYPE_IGNORE, "type: ignore")):
        match = pattern.search(comment)
        if match is None:
            continue
        codes = [code for code in re.split(r"[,\s]+", match["codes"] or "") if code]
        if not codes:
            problems.append(f"`# {name}` does not name the codes it silences")
        elif not REASON.search(match["rest"]):
            problems.append(f"`# {name}` gives no reason")
        problems += [
            f"silences {code} inline; split the function instead"
            for code in codes
            if COMPLEXITY.fullmatch(code.upper())
        ]
    return problems


def suppression_problems(path: str, source: str, lines: set[int]) -> list[str]:
    """What is wrong with the suppressions in the comments on the given lines of a file."""
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (tokenize.TokenError, SyntaxError):
        return [f"{path}: cannot be read as Python, so its suppressions were not checked"]
    return [
        f"{path}:{token.start[0]}: {problem}"
        for token in tokens
        if token.type == tokenize.COMMENT and token.start[0] in lines
        for problem in _comment_problems(token.string)
    ]


def _suppression_findings(root: Path, since: str) -> list[str]:
    diff = _git(root, "diff", "--unified=0", "--no-color", "--no-ext-diff", "-M", since, "--")
    added = {
        path: lines for path, lines in added_lines(diff).items() if path.endswith((".py", ".pyi"))
    }
    new_files = _git(root, "ls-files", "--others", "--exclude-standard", "--", *PYTHON)
    found: list[str] = []
    for path in sorted({*added, *new_files.splitlines()}):
        file = root / path
        if not file.is_file():
            continue
        source = file.read_text(encoding="utf-8", errors="replace")
        lines = added.get(path) or set(range(1, len(source.splitlines()) + 1))
        found += suppression_problems(path, source, lines)
    return found


# Released revisions


def _released_findings(root: Path, since: str) -> list[str]:
    """Revisions the change edits or removes that were already there where it left the branch it
    is for (the merge base). In a stacked change that includes ones added on the branch below it."""
    changed = _git(
        root, "diff", "--name-only", "--no-renames", "--diff-filter=DMT", since, "--", REVISIONS
    )
    return [
        f"{path} is on the branch this change is for, so a database may already be at it: add a "
        "revision instead"
        for path in changed.splitlines()
    ]


# What CI runs


def _is_check_runner(path: str) -> bool:
    return path == PRE_COMMIT or (path.startswith(WORKFLOWS) and path.endswith((".yml", ".yaml")))


def _meaningful(text: str) -> list[str]:
    """The lines that say something, without the versions of hooks and actions: not blank, not a
    comment, not a hook's `rev:`, and an action named without the version after its `@`."""
    stripped = (line.strip() for line in text.splitlines())
    return [
        ACTION_VERSION.sub(r"\1uses: \2", line)
        for line in stripped
        if line and not line.startswith(("#", "rev:"))
    ]


def _version(text: str) -> tuple[int, ...] | None:
    parts = text.split(".")
    return tuple(int(part) for part in parts) if all(part.isdigit() for part in parts) else None


def _locked(lock: Table) -> dict[str, str]:
    """The version `uv.lock` pins for each of the checking tools."""
    return {
        str(package.get("name")): str(package.get("version"))
        for package in lock.get("package", [])
        if package.get("name") in CHECK_TOOLS
    }


def tools_findings(base: Table, head: Table) -> list[str]:
    """Checking tools that went back to an older version, or are no longer locked."""
    before, after = _locked(base), _locked(head)
    found = []
    for name, old in sorted(before.items()):
        new = after.get(name)
        if new is None:
            found.append(f"uv.lock no longer locks {name}")
            continue
        older, newer = _version(old), _version(new)
        if (newer < older) if older and newer else new != old:
            found.append(f"uv.lock takes {name} back from {old} to {new}")
    return found


def _runner_findings(root: Path, since: str) -> list[str]:
    here = _git(root, "ls-files", "--cached", "--others", "--exclude-standard").splitlines()
    before = _git(root, "ls-tree", "-r", "--name-only", since).splitlines()
    found = []
    for path in sorted(each for each in {*here, *before} if _is_check_runner(each)):
        existed = _git(root, "ls-tree", "--name-only", since, "--", path).strip()
        old = _git(root, "show", f"{since}:{path}") if existed else ""
        file = root / path
        new = file.read_text(encoding="utf-8") if file.is_file() else ""
        if _meaningful(old) != _meaningful(new):
            found.append(f"{path} changes which checks CI runs, or how")
    return found


def findings(root: Path, base: str) -> list[str]:
    """Every way the working tree loosens the checks it had where it left `base`."""
    since = _git(root, "merge-base", base, "HEAD").strip()
    old, new = _toml_at(root, since, "pyproject.toml"), _toml_here(root, "pyproject.toml")
    found = [
        f"{name} would take precedence over pyproject.toml; configure the tools there"
        for name in PRECEDING
        if (root / name).exists()
    ]
    moves = renamed(_git(root, "diff", "--name-status", "-M", since, "--"))
    modules = module_moves(moves, _as_list(_tool(new, "mypy").get("files", [])))
    found += _ruff_findings(root, since, moves)
    found += mypy_loosening(moved_mypy(_tool(old, "mypy"), modules), _tool(new, "mypy"))
    found += contracts_loosening(
        moved_contracts(_tool(old, "importlinter"), modules), _tool(new, "importlinter")
    )
    found += _suppression_findings(root, since)
    found += _runner_findings(root, since)
    found += tools_findings(_toml_at(root, since, "uv.lock"), _toml_here(root, "uv.lock"))
    found += _released_findings(root, since)
    return found


def approved(comments: Iterable[Mapping[str, Any]], head: str, writers: set[str]) -> bool:
    """Whether someone who can write to the repository approved this exact commit, with a comment
    that is `/approve-loosening <head>` and nothing else. An approval of any other commit, earlier
    or later, does not count, and neither does the command quoted inside another comment."""
    if not COMMIT.fullmatch(head):
        return False
    wanted = f"{APPROVE} {head}"
    return any(
        (comment.get("user") or {}).get("login") in writers
        and str(comment.get("body") or "").strip() == wanted
        for comment in comments
    )


def _read_json(path: Path, what: str) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Unreadable(f"cannot read the {what} in {path}: {exc}") from exc


def read_comments(path: Path) -> list[Mapping[str, Any]]:
    """The comments `gh api --paginate --slurp` saved: a list of pages, each a list of comments."""
    pages = _read_json(path, "approvals")
    if not isinstance(pages, list):
        raise Unreadable(f"the approvals in {path} are not a list")
    return [
        comment
        for page in pages
        for comment in (page if isinstance(page, list) else [page])
        if isinstance(comment, dict)
    ]


def read_writers(path: Path) -> set[str]:
    """Who can write to the repository, from a map of each login to the permission GitHub gives."""
    permissions = _read_json(path, "permissions")
    if not isinstance(permissions, dict):
        raise Unreadable(f"the permissions in {path} are not a map")
    return {login for login, permission in permissions.items() if permission in WRITERS}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--base", required=True, help="the branch the change is for")
    parser.add_argument(
        "--root", type=Path, default=ROOT, help="the checkout to compare, if not this script's own"
    )
    parser.add_argument("--head", default="", help="the full commit under review")
    parser.add_argument(
        "--approvals", type=Path, help="the pull request's comments, as `gh api` saved them"
    )
    parser.add_argument(
        "--permissions", type=Path, help="each commenter's permission on the repository"
    )
    args = parser.parse_args(argv)
    try:
        found = findings(args.root, args.base)
        comments = read_comments(args.approvals) if args.approvals and found else []
        writers = read_writers(args.permissions) if args.permissions and found else set()
    except Unreadable as exc:
        print(exc, file=sys.stderr)
        return 2
    for finding in found:
        print(finding)
    if not found:
        print("Nothing loosens the checks.")
        return 0
    if approved(comments, args.head, writers):
        print(f"Approved for {args.head}.")
        return 0
    commit = args.head if COMMIT.fullmatch(args.head) else "<full commit>"
    print(
        "\nFix the code rather than loosen the checks. If loosening is right, a person who can "
        f"write to the repository comments `{APPROVE} {commit}`, alone, on the pull request, then "
        "runs this check again. The approval holds for that commit only.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
