"""Claude Code PreToolUse hook: refuse tool calls that break a rule of CLAUDE.md.

Reading a shell command is best effort. The git hooks and CI check the result again.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import checkout_of, main_checkout

#: Set by the user, before starting a session, to work in the main checkout on purpose.
ALLOW_MAIN = "WI_ALLOW_MAIN_CHECKOUT"

GENERATED = {
    "frontend/src/api/generated/": "run `pnpm gen:api` in frontend/",
    "frontend/src/api/openapi.json": (
        "run `python -m uv run python scripts/export_openapi.py` in backend/"
    ),
    "frontend/pnpm-lock.yaml": "change package.json and run `pnpm install` in frontend/",
    "backend/uv.lock": "change pyproject.toml and run `python -m uv lock` in backend/",
}

#: Git commands that move the main checkout or change its files.
CHANGES_CHECKOUT = frozenset(
    {"am", "checkout", "cherry-pick", "clean", "commit", "merge", "pull", "rebase", "reset"}
    | {"restore", "revert", "stash", "switch"}
)
#: Short options of `git commit` that take a value: what follows in the same word is that value.
COMMIT_VALUE_OPTIONS = "mFCctSu"
GIT_VALUE_OPTIONS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})

HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1([^\n]*)\n.*?\n\s*\2(?=\n|\)|$)", re.DOTALL)
HERE_STRING = re.compile(r"@(['\"])\n.*?\n\1@", re.DOTALL)
DRIVE = re.compile(r"^/([a-zA-Z])(?=/|$)")


@dataclass(frozen=True)
class GitCall:
    folder: Path
    command: str
    args: list[str]
    config: list[str]


def _path(text: str, base: Path) -> Path:
    """An absolute path; Git Bash writes ``/d/Repos`` for ``D:/Repos``."""
    if os.name == "nt":
        text = DRIVE.sub(r"\1:", text)
    return Path(os.path.normpath(base / Path(text).expanduser()))


def _segments(command: str) -> Iterator[list[str]]:
    """The words of each simple command. Text passed in (heredocs) is not a command."""
    command = HERE_STRING.sub("''", HEREDOC.sub(r"\3", command))
    lexer = shlex.shlex(command.replace("\n", " ; "), posix=True, punctuation_chars=";&|()")
    lexer.whitespace_split = True
    lexer.commenters = ""
    words: list[str] = []
    for token in lexer:
        if set(token) <= set(";&|()"):
            yield words
            words = []
        else:
            words.append(token)
    yield words


def git_calls(command: str, cwd: Path) -> Iterator[GitCall]:
    folder = cwd
    for segment in _segments(command):
        words = list(segment)
        while words and re.match(r"^\w+=", words[0]):
            words.pop(0)
        if not words:
            continue
        program, *words = words
        if program in {"cd", "Set-Location"} and words:
            folder = _path(words[-1], folder)
        if program not in {"git", "git.exe"}:
            continue
        target, config = folder, []
        while words and words[0].startswith("-"):
            option = words.pop(0)
            if option in GIT_VALUE_OPTIONS and words:
                value = words.pop(0)
                if option == "-C":
                    target = _path(value, target)
                elif option == "-c":
                    config.append(value)
        if words:
            yield GitCall(target, words[0], words[1:], config)


def _skips_hooks(call: GitCall) -> bool:
    if any(re.match(r"(?i)core\.hookspath=(?!\.githooks$)", c) for c in call.config):
        return True
    if call.command not in {"commit", "push", "merge", "am", "rebase"}:
        return False
    if "--no-verify" in call.args:
        return True
    if call.command != "commit":
        return False
    for arg in call.args:
        if re.match(r"^-[a-zA-Z]", arg):
            flags = re.split(f"[{COMMIT_VALUE_OPTIONS}]", arg[1:])[0]
            if "n" in flags:
                return True
    return False


def _main_is_off_limits() -> bool:
    # A cloud session works in its own clone, which has no worktrees.
    return not os.environ.get(ALLOW_MAIN) and os.environ.get("CLAUDE_CODE_REMOTE") != "true"


def check_file(path: Path) -> str | None:
    """Why this file may not be edited by hand, or None."""
    checkout = checkout_of(path.parent)
    if checkout is None or main_checkout(checkout) != main_checkout():
        return None
    relative = path.relative_to(checkout).as_posix()
    for generated, how in GENERATED.items():
        if relative == generated or (generated.endswith("/") and relative.startswith(generated)):
            return f"{relative} is generated, do not edit it. Instead {how}."
    if checkout == main_checkout() and _main_is_off_limits():
        worktrees = checkout.as_posix() + "/.worktrees"
        return (
            f"{checkout.as_posix()} is the main checkout: do not edit files there. Work in a "
            f"worktree: `git worktree add {worktrees}/<task-id> -b <task-id>-<slug> origin/main`, "
            "and edit the file under that path."
        )
    return None


def check_command(command: str, cwd: Path, *, subagent: bool) -> str | None:
    """Why this shell command may not run, or None."""
    try:
        calls = list(git_calls(command, cwd))
    except ValueError:  # quoting that shlex cannot read
        return None
    for call in calls:
        if _skips_hooks(call):
            return (
                "Do not skip the git hooks. Fix what they report; if a hook itself is wrong, fix "
                "it in backend/scripts/agent_hooks/ or tell the user."
            )
        if (
            subagent
            and call.command in CHANGES_CHECKOUT
            and checkout_of(call.folder) == main_checkout()
            and _main_is_off_limits()
        ):
            return (
                f"`git {call.command}` would change the main checkout {call.folder.as_posix()}. "
                "Use your own worktree: `git -C <absolute worktree path> ...`."
            )
    return None


def decide(event: dict[str, Any]) -> str | None:
    tool, data = event.get("tool_name"), event.get("tool_input") or {}
    cwd = Path(event.get("cwd") or os.getcwd())
    if tool in {"Edit", "Write", "NotebookEdit"}:
        file = data.get("file_path") or data.get("notebook_path")
        return check_file(_path(file, cwd)) if file else None
    if tool in {"Bash", "PowerShell"}:
        command = str(data.get("command") or "")
        if tool == "PowerShell":
            command = command.replace("\r\n", "\n").replace("\\", "/")
        # The orchestrator looks after the main checkout; the agents it starts do not.
        return check_command(command, cwd, subagent=bool(event.get("agent_id")))
    return None


def main() -> None:
    reason = decide(json.loads(sys.stdin.buffer.read()))
    if reason:
        output = {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
        print(json.dumps({"hookSpecificOutput": output}))


if __name__ == "__main__":
    main()
