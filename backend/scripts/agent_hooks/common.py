"""Shared by the agent hooks and the git hooks. They run on the system Python: no dependencies.

``REPO`` is the checkout they belong to: the main checkout or a worktree. See "Guardrails
for agents" in the README.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]


def checkout_of(path: Path) -> Path | None:
    """The git checkout that holds ``path``. In a worktree, ``.git`` is a file."""
    for folder in (path, *path.parents):
        if (folder / ".git").exists():
            return folder
    return None


def main_checkout(checkout: Path = REPO) -> Path:
    """The main checkout that a worktree belongs to (itself when it is the main checkout).

    A worktree's ``.git`` file points to ``<main>/.git/worktrees/<name>``.
    """
    dot_git = checkout / ".git"
    if not dot_git.is_file():
        return checkout
    git_dir = Path(dot_git.read_text(encoding="utf-8").removeprefix("gitdir:").strip())
    return (checkout / git_dir).resolve().parents[2]


def in_this_repo(checkout: Path) -> bool:
    return main_checkout(checkout) == main_checkout()


def venv_tool(checkout: Path, name: str) -> Path | None:
    """A tool from the checkout's own environment: another checkout's may be out of date."""
    venv = checkout / "backend" / ".venv"
    for candidate in (venv / "Scripts" / f"{name}.exe", venv / "bin" / name):
        if candidate.is_file():
            return candidate
    return None


def node_tool(checkout: Path, script: str) -> list[str] | None:
    path = checkout / "frontend" / "node_modules" / script
    return ["node", str(path)] if path.is_file() else None


PRETTIER = "prettier/bin/prettier.cjs"
OXLINT = "oxlint/bin/oxlint"


def run(
    command: list[str], cwd: Path, timeout: float | None = None
) -> subprocess.CompletedProcess[str]:
    """Run a command, with stdout and stderr together in ``stdout``."""
    return subprocess.run(  # noqa: S603 - fixed tools, no shell
        command,
        cwd=cwd,
        timeout=timeout,
        check=False,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env={**os.environ, "PYTHONUTF8": "1"},
    )
