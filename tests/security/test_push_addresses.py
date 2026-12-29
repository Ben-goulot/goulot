"""The repository is public: no push may carry a commit with a personal address (author or committer)."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from goulot.settings import REPO_ROOT

HOOK = REPO_ROOT / ".githooks" / "pre-push"
MASKED = "1+someone@users.noreply.github.com"
ZERO = "0" * 40


def git(repo: Path, *args: str, **env: str) -> str:
    isolated = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, **env}
    return subprocess.run(["git", "-C", str(repo), *args], check=True, env=isolated, capture_output=True,  # noqa: S603, S607
                          text=True).stdout.strip()


def commit(repo: Path, author: str, committer: str) -> str:
    git(repo, "commit", "-q", "--allow-empty", "-m", "x", GIT_AUTHOR_NAME="a", GIT_AUTHOR_EMAIL=author,
        GIT_COMMITTER_NAME="c", GIT_COMMITTER_EMAIL=committer)
    return git(repo, "rev-parse", "HEAD")


def push(repo: Path, sha: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([str(HOOK), "origin", "url"], cwd=repo, capture_output=True, text=True, check=False,  # noqa: S603
                          input=f"refs/heads/x {sha} refs/heads/main {ZERO}\n")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q")
    commit(tmp_path, MASKED, "noreply@github.com")
    return tmp_path


def test_masked_addresses_and_deletions_pass(repo: Path) -> None:
    assert push(repo, commit(repo, MASKED, MASKED)).returncode == 0
    assert push(repo, ZERO).returncode == 0  # a branch deleted on GitHub sends no commit


def test_an_unreadable_history_stops_the_push(repo: Path) -> None:
    assert push(repo, "1" * 40).returncode != 0


@pytest.mark.parametrize(("author", "committer"), [
    ("me@example.com", MASKED), (MASKED, "me@example.com"), (MASKED, "me@users.noreply.github.com.example.com"),
])
def test_a_personal_address_anywhere_in_the_history_stops_the_push(repo: Path, author: str, committer: str) -> None:
    commit(repo, author, committer)
    refused = push(repo, commit(repo, MASKED, MASKED))  # below a clean commit, as a rebase or a merge leaves it
    assert refused.returncode != 0
    assert "Envoi refusé" in refused.stderr and "me@" not in refused.stderr  # the address itself is not repeated
