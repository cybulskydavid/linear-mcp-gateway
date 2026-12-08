"""Claude Code hooks for this repository: they hold an agent's change to the gates CI runs.

    before-edit  refuses an edit to an Alembic revision that is already on the default branch
    after-edit   formats a Python file just written, and reports what Ruff still finds in it
    on-stop      runs the pre-commit hooks on what changed, before Claude says it is done

Claude Code passes the event as JSON on standard input. Exit 2 hands standard error back to
Claude: before an edit it refuses the edit, after one it reports, and on stop it sends Claude back
to work. Any other failure of this script is shown and blocks nothing.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
# A revision on this branch may already have run against somebody's database.
RELEASED = "origin/main"
REVISIONS = "components/enterprise-mcp-proxy/src/proxy/migrations/versions/"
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


def _changed() -> list[str]:
    """Every file that differs from the last commit, staged or not, new ones included."""
    listed = _run("git", "status", "--porcelain", "-z", "--untracked-files=all").stdout
    paths: list[str] = []
    entries = iter(listed.split("\0"))
    for entry in entries:
        if len(entry) < 4:  # noqa: PLR2004 - two status letters, a space, a path
            continue
        status, path = entry[:2], entry[3:]
        if "R" in status or "C" in status:
            next(entries, None)  # a rename or copy lists where it came from next
        if (ROOT / path).is_file():
            paths.append(path)
    return paths


def before_edit(event: Event) -> int:
    path = _edited(event)
    if path is None or not path.startswith(REVISIONS) or not path.endswith(".py"):
        return 0
    if _run("git", "cat-file", "-e", f"{RELEASED}:{path}").returncode != 0:
        return 0
    return _block(
        f"{path} is on {RELEASED}, so a database may already be at this revision. Do not change "
        "it: add a new revision instead, as the new-migration skill describes."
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
    changed = _changed()
    if not changed:
        return 0
    result = _run("uv", "run", "--frozen", "pre-commit", "run", "--files", *changed)
    if result.returncode == 0:
        return 0
    if event.get("stop_hook_active"):
        # Claude was sent back once already; tell the person rather than go round again.
        message = "The pre-commit hooks still fail on the changed files."
        print(json.dumps({"systemMessage": message}))
        return 0
    return _block(
        "The pre-commit hooks fail on the files you changed. Fix what they report before you "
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
