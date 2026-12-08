"""Run what CI runs before a change is pushed: the hooks, then the tests.

    uv run --frozen python dev/check.py              # tests on this machine
    uv run --frozen python dev/check.py --container  # tests in a Linux container

Either way the tests need Docker, for the database of `compose.tests.yaml`; one that this command
starts, it also stops. `--container` is for a machine that cannot run the tests itself, such as a
Windows one whose application control blocks a compiled dependency. Other arguments go to pytest.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ["docker", "compose", "-f", str(ROOT / "dev" / "compose.tests.yaml")]
IMAGE = "ghcr.io/astral-sh/uv:python3.12-bookworm-slim"
NETWORK = "linear-gateway-tests_default"
DATABASE_URL = "postgresql://proxy:test@postgres-test:5432/postgres"
# The checkout is mounted read-only and copied, so the container leaves nothing in it. Local
# environments and secrets are not copied.
IN_CONTAINER = (
    "mkdir /work && cd /src && "
    "tar --exclude=.venv --exclude=.env --exclude=__pycache__ -cf - . | tar -xf - -C /work && "
    'cd /work && uv sync --locked -q && uv run --frozen pytest -p no:cacheprovider "$@"'
)


def _run(command: list[str]) -> int:
    return subprocess.run(command, cwd=ROOT, check=False).returncode


def _database_is_running() -> bool:
    listed = subprocess.run(
        [*COMPOSE, "ps", "--quiet", "--status", "running"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return bool(listed.stdout.strip())


def _tests(*, in_container: bool, pytest_args: list[str]) -> int:
    if not in_container:
        return _run(["uv", "run", "--frozen", "pytest", *pytest_args])
    docker = ["docker", "run", "--rm", "--network", NETWORK, "--volume", f"{ROOT}:/src:ro"]
    database = ["--env", f"MCP_TEST_DATABASE_URL={DATABASE_URL}"]
    return _run([*docker, *database, IMAGE, "sh", "-c", IN_CONTAINER, "sh", *pytest_args])


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--container", action="store_true", help="run the tests in Linux")
    args, pytest_args = parser.parse_known_args()

    status = _run(["uv", "run", "--frozen", "pre-commit", "run", "--all-files"])
    if status:
        return status

    started = not _database_is_running()
    if started and (status := _run([*COMPOSE, "up", "--detach", "--wait"])):
        return status
    try:
        return _tests(in_container=args.container, pytest_args=pytest_args)
    finally:
        if started:
            _run([*COMPOSE, "down"])


if __name__ == "__main__":
    sys.exit(main())
