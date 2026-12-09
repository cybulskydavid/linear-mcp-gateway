"""Run CI's pre-commit hooks and test suite locally.

    uv run --frozen python dev/check.py              # tests on this machine
    uv run --frozen python dev/check.py --container  # tests in a Linux container

Either way the tests need Docker, for the database of `compose.tests.yaml`; one that this command
starts, it also stops. `--container` is for a machine that cannot run the tests itself, such as a
Windows one whose application control blocks a compiled dependency. Other arguments go to pytest.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ["docker", "compose", "-f", str(ROOT / "dev" / "compose.tests.yaml")]
IMAGE = "ghcr.io/astral-sh/uv:python3.12-bookworm-slim"
NETWORK = "linear-gateway-tests_default"
DATABASE_SERVICE = "postgres-test"
DATABASE_URL = f"postgresql://proxy:test@{DATABASE_SERVICE}:5432/postgres"
DATABASE_WAIT_SECONDS = 60
# The checkout is mounted read-only and copied, so the container leaves nothing in it. Local
# environments and secrets are not copied.
IN_CONTAINER = (
    "mkdir /work && cd /src && "
    "tar --exclude=.venv --exclude=.env --exclude=__pycache__ -cf - . | tar -xf - -C /work && "
    'cd /work && uv sync --locked -q && uv run --frozen pytest -p no:cacheprovider "$@"'
)


def _run(command: list[str]) -> int:
    return subprocess.run(command, cwd=ROOT, check=False).returncode


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, check=True, capture_output=True, text=True
    ).stdout.strip()


def _not_what_is_pushed() -> str | None:
    """Why the working tree is not the code a push sends, when pre-commit runs this before one.

    pre-commit names only the first branch a push sends, and none when the remote has none of its
    history; then the working tree is checked as it is.
    """
    pushed = os.environ.get("PRE_COMMIT_TO_REF")
    if not pushed:
        return None
    if _git("rev-parse", "HEAD") != _git("rev-parse", pushed):
        return "the push sends a commit that is not checked out"
    if _git("status", "--porcelain"):
        return "the working tree has changes that are not committed"
    return None


def _database_is_running() -> bool | None:
    """Whether the test database runs, or None when Docker cannot be reached."""
    try:
        listed = subprocess.run(
            [*COMPOSE, "ps", "--quiet", "--status", "running", DATABASE_SERVICE],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:
        return None
    if listed.returncode:
        return None
    return bool(listed.stdout.strip())


def _wait_for_running_database() -> bool:
    """Wait for a running container, including one created before the healthcheck was added."""
    readiness = ["pg_isready", "-h", "127.0.0.1", "-U", "proxy", "-d", "postgres", "-t", "2"]
    probe = [*COMPOSE, "exec", "-T", DATABASE_SERVICE, *readiness]
    deadline = time.monotonic() + DATABASE_WAIT_SECONDS
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            result = subprocess.run(
                probe, cwd=ROOT, check=False, capture_output=True, timeout=remaining
            )
        except subprocess.TimeoutExpired:
            break
        if result.returncode == 0:
            return True
        time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
    print(f"Test PostgreSQL did not become ready in {DATABASE_WAIT_SECONDS}s.", file=sys.stderr)
    return False


def _tests(*, in_container: bool, pytest_args: list[str]) -> int:
    if not in_container:
        return _run(["uv", "run", "--frozen", "pytest", *pytest_args])
    docker = ["docker", "run", "--rm", "--network", NETWORK, "--volume", f"{ROOT}:/src:ro"]
    database = ["--env", f"MCP_TEST_DATABASE_URL={DATABASE_URL}"]
    return _run([*docker, *database, IMAGE, "sh", "-c", IN_CONTAINER, "sh", *pytest_args])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--container", action="store_true", help="run the tests in Linux")
    args, pytest_args = parser.parse_known_args(argv)

    if problem := _not_what_is_pushed():
        print(f"Not checked: {problem}. Check out and commit what you push.", file=sys.stderr)
        return 1
    status = _run(["uv", "run", "--frozen", "pre-commit", "run", "--all-files"])
    if status:
        return status

    running = _database_is_running()
    if running is None:
        print("Docker cannot be reached: start it, then run this again.", file=sys.stderr)
        return 1
    starts_database = not running
    try:
        if starts_database:
            status = _run(
                [*COMPOSE, "up", "--detach", "--wait", "--wait-timeout", str(DATABASE_WAIT_SECONDS)]
            )
            if status:
                return status
        elif not _wait_for_running_database():
            return 1
        return _tests(in_container=args.container, pytest_args=pytest_args)
    finally:
        if starts_database:
            _run([*COMPOSE, "down"])


if __name__ == "__main__":
    sys.exit(main())
