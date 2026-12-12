"""Claude Code hooks for this repository: they hold an agent's change to the gates CI runs.

    before-edit  refuses an edit to an Alembic revision already on `main` or a `feat/X.Y.Z` branch
    after-edit   formats a Python file just written, and reports what Ruff still finds in it
    on-stop      runs the pre-commit hooks on what changed, before Claude says it is done

Claude Code passes the event as JSON on standard input. Exit 2 hands standard error back to
Claude: before an edit it refuses the edit, after one it reports, and on stop it sends Claude back
to work. Any other failure of this script is shown and blocks nothing.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
# A revision on one of these branches may already have run against somebody's database: `main`,
# and each branch that gathers the work for a release, such as `feat/1.0.0`, until it is merged.
MAIN = "origin/main"
RELEASE_BRANCHES = "refs/remotes/origin/feat/"
RELEASE_NAME = re.compile(r"origin/feat/\d+\.\d+\.\d+")
REVISIONS = "components/enterprise-mcp-proxy/src/proxy/migrations/versions/"
# These files can change which checks apply to otherwise untouched sources.
CHECK_CONFIGS = {
    ".importlinter",
    ".mypy.ini",
    ".pre-commit-config.yaml",
    ".python-version",
    ".ruff.toml",
    "mypy.ini",
    "pyproject.toml",
    "ruff.toml",
    "setup.cfg",
    "uv.lock",
    "uv.toml",
}
# Enough of a report for Claude to act on, without filling its context.
MAX_REPORT = 6000
BLOCK = 2

Event = dict[str, Any]


def _run(*command: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _block(report: str) -> int:
    print(report[:MAX_REPORT], file=sys.stderr)
    return BLOCK


def _edited(event: Event) -> str | None:
    """The edited file, relative to the repository; nothing for a file outside it."""
    path = event.get("tool_input", {}).get("file_path")
    if not path:
        return None
    try:
        return Path(path).resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return None


def _integration() -> list[str]:
    """`origin/main` and the release branches the checkout knows of."""
    listed = _run("git", "for-each-ref", "--format=%(refname:short)", RELEASE_BRANCHES)
    releases = listed.stdout.split() if listed.returncode == 0 else []
    return [MAIN, *sorted(ref for ref in releases if RELEASE_NAME.fullmatch(ref))]


def _change_base() -> str | None:
    """Find the branch point so checks include changes that are already committed locally: with
    the upstream branch if there is one, or else the nearest of the integration branches."""
    upstream = _run("git", "merge-base", "HEAD", "@{upstream}")
    if upstream.returncode == 0:
        return upstream.stdout.strip()
    nearest: tuple[int, str] | None = None
    for ref in _integration():
        base = _run("git", "merge-base", "HEAD", ref)
        if base.returncode != 0:
            continue
        point = base.stdout.strip()
        ahead = _run("git", "rev-list", "--count", f"{point}..HEAD")
        if ahead.returncode == 0 and (nearest is None or int(ahead.stdout) < nearest[0]):
            nearest = (int(ahead.stdout), point)
    return nearest[1] if nearest else None


def _paths(result: subprocess.CompletedProcess[str]) -> list[str]:
    return result.stdout.split("\0")[:-1] if result.returncode == 0 else []


def _checks() -> list[list[str]]:
    """Select pre-commit inputs for local commits, the working tree, and new files."""
    untracked = _run("git", "ls-files", "--others", "--exclude-standard", "-z", "--")
    extra = _paths(untracked)
    base = _change_base()
    diff = _run("git", "diff", "--name-only", "--no-renames", "-z", base or "HEAD", "--")
    paths = sorted(set(_paths(diff) + extra))
    if (
        base is None
        or diff.returncode
        or untracked.returncode
        or any(Path(path).name in CHECK_CONFIGS or not (ROOT / path).is_file() for path in paths)
    ):
        # pre-commit --all-files lists only tracked files.
        return [["--all-files"], ["--files", *extra]] if extra else [["--all-files"]]
    return [["--files", *paths]] if paths else []


def before_edit(event: Event) -> int:
    path = _edited(event)
    if path is None or not path.startswith(REVISIONS) or not path.endswith(".py"):
        return 0
    on = [
        ref
        for ref in _integration()
        if _run("git", "cat-file", "-e", f"{ref}:{path}").returncode == 0
    ]
    if not on:
        return 0
    return _block(
        f"{path} is on {on[0]}, so a database may already be at this revision. Do not change it: "
        "add a new revision instead, as the writing-migrations skill describes."
    )


def after_edit(event: Event) -> int:
    path = _edited(event)
    if path is None or not path.endswith(".py") or not (ROOT / path).is_file():
        return 0
    _run("uv", "run", "--frozen", "ruff", "format", "--quiet", path)
    found = _run("uv", "run", "--frozen", "ruff", "check", "--output-format", "concise", path)
    if found.returncode == 0:
        return 0
    return _block(
        f"Formatted {path}. Ruff still finds this in it; fix it rather than exempting it:\n"
        + found.stdout
    )


def on_stop(event: Event) -> int:
    for arguments in _checks():
        result = _run("uv", "run", "--frozen", "pre-commit", "run", *arguments)
        if result.returncode:
            break
    else:
        return 0
    if event.get("stop_hook_active"):
        # Claude was sent back once already; tell the person rather than go round again.
        message = "The pre-commit hooks still fail."
        print(json.dumps({"systemMessage": message}))
        return 0
    return _block(
        "The pre-commit hooks failed. Fix what they report before you "
        "finish, or say plainly that it is not fixed and why:\n" + result.stdout + result.stderr
    )


HANDLERS: dict[str, Callable[[Event], int]] = {
    "before-edit": before_edit,
    "after-edit": after_edit,
    "on-stop": on_stop,
}


def main() -> int:
    event: Event = json.load(sys.stdin)
    return HANDLERS[sys.argv[1]](event)


if __name__ == "__main__":
    sys.exit(main())
