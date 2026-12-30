"""The git hooks in .githooks/: ``git_checks.py pre-commit | commit-msg <file> | pre-push``.

Turn them on once per clone, for all its worktrees: ``git config core.hooksPath .githooks``.
"""

from __future__ import annotations

import re
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import OXLINT, PRETTIER, REPO, node_tool, run, venv_tool

NOREPLY = "@users.noreply.github.com"
AI_ATTRIBUTION = re.compile(
    r"^\s*(co-authored-by:.*(claude|anthropic)|\W*generated with .*claude)", re.IGNORECASE
)
NO_COMMIT = re.compile(r"^0+$")
SYNC_BACKEND = "The backend tools are missing: run `python -m uv sync` in backend/."
SYNC_FRONTEND = "The frontend tools are missing: run `pnpm install --frozen-lockfile` in frontend/."


def git(*args: str) -> str:
    result = run(["git", *args], REPO)
    if result.returncode != 0:
        raise SystemExit(result.stdout)
    return result.stdout


def failure(command: list[str], folder: Path, fix: str) -> list[str]:
    result = run(command, folder)
    return [] if result.returncode == 0 else [f"{result.stdout.strip()}\n-> {fix}"]


def check_message(text: str) -> list[str]:
    lines = [line.strip() for line in text.splitlines() if AI_ATTRIBUTION.match(line)]
    return [f"Remove this line from the commit message: {line}" for line in lines]


def check_identity(author: str, committer: str) -> list[str]:
    """The repository is public, so commits carry the GitHub noreply address."""
    problems = []
    for role, ident in (("author", author), ("committer", committer)):
        if f"{NOREPLY}>" not in ident:
            problems.append(
                f"The {role} address is not a GitHub noreply address. Commit with "
                f"`git -c user.email=<id>+<login>{NOREPLY} commit ...`."
            )
    return problems


def check_backend(files: list[str]) -> list[str]:
    """Ruff and the module boundaries. ``--force-exclude`` skips the files that CI skips too."""
    python = [f.removeprefix("backend/") for f in files if re.match(r"backend/.*\.py$", f)]
    contracts = any(re.match(r"backend/(app/.*\.py|pyproject\.toml)$", f) for f in files)
    folder, problems = REPO / "backend", []
    if python:
        ruff = venv_tool(REPO, "ruff")
        if ruff is None:
            return [SYNC_BACKEND]
        lint = [str(ruff), "check", "--force-exclude", "--output-format=concise", *python]
        problems += failure(lint, folder, "fix these")
        style = [str(ruff), "format", "--check", "--force-exclude", *python]
        problems += failure(style, folder, "run `python -m uv run ruff format .` in backend/")
    if contracts:
        lint_imports = venv_tool(REPO, "lint-imports")
        if lint_imports is None:
            return [SYNC_BACKEND]
        problems += failure(
            [str(lint_imports)],
            folder,
            "move the code to a layer that may import it (see [tool.importlinter] in "
            "backend/pyproject.toml); do not add an ignored import",
        )
    return problems


def check_frontend(files: list[str]) -> list[str]:
    names = [f.removeprefix("frontend/") for f in files if f.startswith("frontend/")]
    if not names:
        return []
    prettier, oxlint = node_tool(REPO, PRETTIER), node_tool(REPO, OXLINT)
    if prettier is None or oxlint is None:
        return [SYNC_FRONTEND]
    folder = REPO / "frontend"
    style = [*prettier, "--check", "--ignore-unknown", "--log-level=warn", *names]
    problems = failure(style, folder, "run `pnpm format` in frontend/")
    code = [n for n in names if re.search(r"\.(ts|tsx|js)$", n)]
    if code:
        problems += failure([*oxlint, "--deny-warnings", *code], folder, "fix these")
    return problems


def check_secrets() -> list[str]:
    gitleaks = shutil.which("gitleaks")
    if gitleaks is None:
        print("gitleaks is not installed, so secrets are only checked in CI.", file=sys.stderr)
        return []
    command = [gitleaks, "git", "--staged", "--redact", "--verbose", "--no-banner"]
    return failure(
        [*command, "--config", ".gitleaks.toml", "."],
        REPO,
        "remove the secret. For a false positive, rewrite the line or end it with a "
        "`gitleaks:allow` comment and the reason, before it is pushed",
    )


def pre_commit() -> list[str]:
    branch = run(["git", "symbolic-ref", "--short", "-q", "HEAD"], REPO).stdout.strip()
    if branch == "main":
        return ["Do not commit on main: use a branch in your own worktree."]
    files = git("diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z").split("\0")
    files = [f for f in files if f]
    return [
        *check_identity(git("var", "GIT_AUTHOR_IDENT"), git("var", "GIT_COMMITTER_IDENT")),
        *check_backend(files),
        *check_frontend(files),
        *check_secrets(),
    ]


def pre_push(refs: str) -> list[str]:
    """``refs``: one line per pushed ref, "<local ref> <local sha> <remote ref> <remote sha>"."""
    changed: set[str] = set()
    for line in refs.splitlines():
        _, local, remote_ref, _ = line.split()
        if remote_ref == "refs/heads/main":
            return ["Do not push to main: open a pull request."]
        if not NO_COMMIT.match(local):
            changed |= set(git("diff", "--name-only", f"origin/main...{local}").splitlines())
    if not any(re.match(r"backend/(app/.*\.py|pyproject\.toml|uv\.lock)$", f) for f in changed):
        return []
    mypy = venv_tool(REPO, "mypy")
    if mypy is None:
        return [SYNC_BACKEND]
    return failure([str(mypy), "app"], REPO / "backend", "fix the types")


def main(argv: list[str]) -> int:
    hook = argv[0]
    if hook == "pre-commit":
        problems = pre_commit()
    elif hook == "commit-msg":
        problems = check_message(Path(argv[1]).read_text(encoding="utf-8"))
    else:
        problems = pre_push(sys.stdin.read())
    if problems:
        text = f"{hook} stopped by .githooks:\n\n" + "\n\n".join(problems) + "\n"
        sys.stderr.buffer.write(text.encode())
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
