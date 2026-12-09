"""Database ownership and readiness when running the local checks."""

import subprocess
from unittest.mock import Mock, call

import check
import pytest

START_FAILURE = 17


def test_failed_database_start_is_cleaned_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stops the database it started when starting it fails, and runs no tests."""
    run = Mock(side_effect=[0, START_FAILURE, 0])
    tests = Mock()
    monkeypatch.setattr(check, "_run", run)
    monkeypatch.setattr(check, "_database_is_running", lambda: False)
    monkeypatch.setattr(check, "_tests", tests)

    assert check.main([]) == START_FAILURE

    assert run.call_args_list[-2:] == [
        call(
            [
                *check.COMPOSE,
                "up",
                "--detach",
                "--wait",
                "--wait-timeout",
                str(check.DATABASE_WAIT_SECONDS),
            ]
        ),
        call([*check.COMPOSE, "down"]),
    ]
    tests.assert_not_called()


def test_an_unready_database_started_by_the_user_is_left_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gives up on a database the user started that does not get ready, and leaves it running."""
    run = Mock(return_value=0)
    tests = Mock()
    wait = Mock(return_value=False)
    monkeypatch.setattr(check, "_run", run)
    monkeypatch.setattr(check, "_database_is_running", lambda: True)
    monkeypatch.setattr(check, "_wait_for_running_database", wait)
    monkeypatch.setattr(check, "_tests", tests)

    assert check.main([]) == 1

    wait.assert_called_once_with()
    run.assert_called_once_with(["uv", "run", "--frozen", "pre-commit", "run", "--all-files"])
    tests.assert_not_called()


def test_docker_that_cannot_be_reached_is_named_without_a_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Stops with a message, starting and stopping nothing, when Docker does not answer."""
    run = Mock(return_value=0)
    tests = Mock()
    monkeypatch.setattr(check, "_run", run)
    monkeypatch.setattr(check, "_database_is_running", lambda: None)
    monkeypatch.setattr(check, "_tests", tests)

    assert check.main([]) == 1

    assert "Docker cannot be reached" in capsys.readouterr().err
    run.assert_called_once_with(["uv", "run", "--frozen", "pre-commit", "run", "--all-files"])
    tests.assert_not_called()


def test_a_failing_docker_command_means_docker_cannot_be_reached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reads a failed `docker compose ps` as Docker not answering, not as a crash."""
    failed = Mock(return_value=Mock(returncode=1, stdout=""))
    monkeypatch.setattr(subprocess, "run", failed)

    assert check._database_is_running() is None


@pytest.mark.parametrize(
    ("pushed", "status", "problem"),
    [
        ("other", "", "a commit that is not checked out"),
        ("head", " M dev/check.py", "changes that are not committed"),
    ],
)
def test_a_push_of_code_other_than_the_working_tree_is_not_checked(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    pushed: str,
    status: str,
    problem: str,
) -> None:
    """Refuses a push that sends another commit or leaves changes behind, and runs nothing."""
    answers = {
        ("rev-parse", "HEAD"): "head",
        ("rev-parse", pushed): pushed,
        ("status", "--porcelain"): status,
    }
    run = Mock(return_value=0)
    monkeypatch.setenv("PRE_COMMIT_TO_REF", pushed)
    monkeypatch.setattr(check, "_git", lambda *args: answers[args])
    monkeypatch.setattr(check, "_run", run)

    assert check.main([]) == 1

    assert problem in capsys.readouterr().err
    run.assert_not_called()


def test_a_push_of_the_clean_checked_out_commit_is_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Lets the check run before a push that sends exactly what is checked out."""
    answers = {
        ("rev-parse", "HEAD"): "head",
        ("rev-parse", "head"): "head",
        ("status", "--porcelain"): "",
    }
    monkeypatch.setenv("PRE_COMMIT_TO_REF", "head")
    monkeypatch.setattr(check, "_git", lambda *args: answers[args])

    assert check._not_what_is_pushed() is None


def test_outside_a_push_the_working_tree_is_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Checks the working tree as it is when run by hand, without asking git."""
    git = Mock()
    monkeypatch.delenv("PRE_COMMIT_TO_REF", raising=False)
    monkeypatch.setattr(check, "_git", git)

    assert check._not_what_is_pushed() is None
    git.assert_not_called()
