"""Claude Code PostToolUse hook: format and lint the file that was just edited.

Fast checks only, on one file. The rest runs on commit, on push and in CI.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import OXLINT, PRETTIER, checkout_of, in_this_repo, node_tool, run, venv_tool

TIMEOUT_SECONDS = 20
LINTED_BY_OXLINT = {".ts", ".tsx", ".js"}


def commands(checkout: Path, file: Path) -> tuple[Path, list[list[str]], list[list[str]]] | None:
    """The folder to run in, the formatters and the linters for a file; None for other files."""
    relative = file.relative_to(checkout)
    if relative.parts[0] == "backend" and file.suffix == ".py":
        ruff = venv_tool(checkout, "ruff")
        if ruff is None:
            raise LookupError("run `python -m uv sync` in backend/")
        # An import is often added one edit before its first use, so F401 waits for the commit.
        lint = [str(ruff), "check", "--output-format=concise", "--extend-ignore=F401", str(file)]
        return checkout / "backend", [[str(ruff), "format", "--quiet", str(file)]], [lint]
    if relative.parts[0] == "frontend":
        prettier, oxlint = node_tool(checkout, PRETTIER), node_tool(checkout, OXLINT)
        if prettier is None or oxlint is None:
            raise LookupError("run `pnpm install --frozen-lockfile` in frontend/")
        write = [*prettier, "--write", "--ignore-unknown", "--log-level=warn", str(file)]
        lint = [*oxlint, "--deny-warnings", "--format=unix", str(file)]
        linters = [lint] if file.suffix in LINTED_BY_OXLINT else []
        return checkout / "frontend", [write], linters
    return None


def check(file: Path) -> tuple[str, str]:
    """(problems the agent has to fix, notes)."""
    checkout = checkout_of(file.parent)
    if checkout is None or not file.is_file() or not in_this_repo(checkout):
        return "", ""
    try:
        found = commands(checkout, file)
    except LookupError as exc:
        return "", f"{file.name} was not checked: {exc}."
    if found is None:
        return "", ""
    folder, formatters, linters = found
    before = file.read_bytes()
    problems = []
    try:
        for command in [*formatters, *linters]:
            result = run(command, folder, TIMEOUT_SECONDS)
            if result.returncode != 0:
                problems.append(result.stdout.strip())
    except subprocess.TimeoutExpired:
        return "\n".join(problems), f"{file.name} was not fully checked: the tools were too slow."
    changed = file.read_bytes() != before
    note = f"{file.name} was reformatted: read it again before the next edit." if changed else ""
    return "\n".join(problems), note


def main() -> int:
    event = json.loads(sys.stdin.buffer.read())
    name = (event.get("tool_input") or {}).get("file_path")
    if not name:
        return 0
    file = Path(os.path.normpath(Path(event.get("cwd") or os.getcwd()) / name))
    problems, note = check(file)
    if problems:
        sys.stderr.buffer.write(f"Fix these in {file.name}:\n{problems}\n{note}\n".encode())
        return 2
    if note:
        output = {"hookEventName": "PostToolUse", "additionalContext": note}
        print(json.dumps({"hookSpecificOutput": output}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
