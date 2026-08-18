from __future__ import annotations

import subprocess

import pytest

from oss_dashboard.github.auth import (
    TokenError,
    TokenScopes,
    resolve_token,
    scope_failure_message,
)


def completed(returncode: int = 0, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(
        args=["gh"], returncode=returncode, stdout=stdout, stderr=stderr
    )


def test_the_environment_wins_over_gh() -> None:
    def never(*args, **kwargs):  # pragma: no cover - must not be called
        raise AssertionError("gh should not have been asked")

    assert resolve_token(env={"GH_TOKEN": "from-env"}, runner=never) == "from-env"


def test_gh_token_is_the_second_choice() -> None:
    assert (
        resolve_token(env={"GITHUB_TOKEN": "second"}, runner=lambda *a, **k: None)
        == "second"
    )


def test_gh_supplies_the_token_when_the_environment_does_not() -> None:
    calls: list[dict] = []

    def runner(args, **kwargs):
        calls.append({"args": args, **kwargs})
        return completed(stdout="gho_secret\n")

    assert resolve_token(env={}, cwd="/somewhere", runner=runner) == "gho_secret"
    assert calls[0]["args"] == ["gh", "auth", "token", "--hostname", "github.com"]
    # `gh` picks the account from the directory, so it is always passed one.
    assert calls[0]["cwd"] == "/somewhere"


def test_not_being_logged_in_says_so() -> None:
    def runner(*args, **kwargs):
        return completed(returncode=1, stderr="no oauth token found for github.com")

    with pytest.raises(TokenError, match="gh auth login"):
        resolve_token(env={}, runner=runner)


def test_a_failure_message_never_repeats_what_gh_printed_to_stdout() -> None:
    """A failing `gh` can still have written a token to stdout, and this message
    reaches the UI and the log."""

    def runner(*args, **kwargs):
        return completed(returncode=1, stdout="gho_secret\n", stderr="")

    with pytest.raises(TokenError) as raised:
        resolve_token(env={}, runner=runner)
    assert "gho_secret" not in str(raised.value)
    assert "exit code 1" in str(raised.value)


def test_a_failure_message_keeps_stderr() -> None:
    def runner(*args, **kwargs):
        return completed(returncode=1, stderr="you are rate limited")

    with pytest.raises(TokenError, match="rate limited"):
        resolve_token(env={}, runner=runner)


def test_an_empty_token_is_no_token() -> None:
    with pytest.raises(TokenError):
        resolve_token(env={}, runner=lambda *a, **k: completed(stdout="  \n"))


def test_a_missing_gh_is_reported() -> None:
    def runner(*args, **kwargs):
        raise FileNotFoundError("gh")

    with pytest.raises(TokenError, match="not installed"):
        resolve_token(env={}, runner=runner)


def test_scopes_decide_sufficiency() -> None:
    assert TokenScopes("me", ("repo", "notifications"), fine_grained=False).sufficient
    assert not TokenScopes("me", ("repo",), fine_grained=False).sufficient
    assert not TokenScopes("me", (), fine_grained=True).sufficient


def test_the_failure_message_distinguishes_the_two_cases() -> None:
    fine_grained = scope_failure_message(TokenScopes("me", (), fine_grained=True))
    classic = scope_failure_message(
        TokenScopes("me", ("repo",), fine_grained=False)
    )
    assert "fine-grained" in fine_grained
    assert "notifications" in classic and "fine-grained" not in classic
