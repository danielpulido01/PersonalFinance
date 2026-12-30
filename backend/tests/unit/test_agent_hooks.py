"""The guardrails for agents: ``scripts/agent_hooks`` (Claude Code hooks and git hooks)."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[3]
HOOKS = REPO / "backend" / "scripts" / "agent_hooks"
sys.path.insert(0, str(HOOKS))

import check_file  # noqa: E402
import common  # noqa: E402
import git_checks  # noqa: E402
import guard  # noqa: E402


@pytest.fixture
def main(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A main checkout with one worktree in ``.worktrees/wi-1``, as git lays them out."""
    main = tmp_path / "repo"
    worktree = main / ".worktrees" / "wi-1"
    git_dir = main / ".git" / "worktrees" / "wi-1"
    for folder in (git_dir, worktree / "backend" / "app", main / "backend" / "app"):
        folder.mkdir(parents=True)
    (worktree / ".git").write_text(f"gitdir: {git_dir.as_posix()}\n", encoding="utf-8")
    monkeypatch.setattr(guard, "main_checkout", lambda c=worktree: common.main_checkout(c))
    monkeypatch.delenv(guard.ALLOW_MAIN, raising=False)
    monkeypatch.delenv("CLAUDE_CODE_REMOTE", raising=False)
    return main


def _edit(path: Path) -> str | None:
    return guard.decide(
        {"tool_name": "Edit", "tool_input": {"file_path": str(path)}, "cwd": str(path.parent)}
    )


def _shell(command: str, cwd: Path, *, tool: str = "Bash", agent: str | None = "a1") -> str | None:
    event: dict[str, Any] = {
        "tool_name": tool,
        "tool_input": {"command": command},
        "cwd": str(cwd),
    }
    return guard.decide(event | ({"agent_id": agent} if agent else {}))


def test_edits_belong_in_a_worktree(main: Path, tmp_path: Path) -> None:
    reason = _edit(main / "backend" / "app" / "new.py")
    assert reason is not None and "git worktree add" in reason
    assert _edit(main / ".worktrees" / "wi-1" / "backend" / "app" / "new.py") is None
    assert _edit(tmp_path / "elsewhere" / "notes.md") is None


@pytest.mark.parametrize(
    ("name", "value"), [(guard.ALLOW_MAIN, "1"), ("CLAUDE_CODE_REMOTE", "true")]
)
def test_main_checkout_can_be_allowed(
    main: Path, monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    assert _edit(main / "backend" / "app" / "new.py") is None
    assert _shell("git pull", main) is None


@pytest.mark.parametrize("file", ["frontend/src/api/generated/x/y.ts", "backend/uv.lock"])
def test_generated_files_are_not_edited(main: Path, file: str) -> None:
    reason = _edit(main / ".worktrees" / "wi-1" / file)
    assert reason is not None and "generated" in reason


@pytest.mark.parametrize("path", guard.GENERATED)
def test_the_generated_paths_exist(path: str) -> None:
    assert (REPO / path).exists()


@pytest.mark.parametrize(
    "command",
    [
        "git commit --no-verify -m x",
        "git commit -nm x",
        "git add . && git -C sub commit -an",
        "FOO=1 git push --no-verify",
        "if true; then git commit --no-verify -m x; fi",
        "# it's done\ngit commit --no-verify -m x",
        'git commit -m "Fix rates\n\n#141" --no-verify',
        'git commit -m "Fix\n#141" && git push --no-verify',
        "git -c core.hooksPath=/dev/null commit -m x",
        "cat <<'EOF' > note\ntext\nEOF\ngit commit -n",
    ],
)
def test_hooks_cannot_be_skipped(main: Path, command: str) -> None:
    worktree = main / ".worktrees" / "wi-1"
    for agent in ("a1", None):
        reason = _shell(command, worktree, agent=agent)
        assert reason is not None and "skip the git hooks" in reason


@pytest.mark.parametrize(
    "command",
    [
        "git commit -m 'do not use --no-verify'",
        "git commit -mnew",
        "git push -n",
        "git log -n 3",
        "grep -rn -- --no-verify docs",
        "git -c core.hooksPath=.githooks commit -m x",
        "git commit -F - <<'EOF'\ngit commit --no-verify\nEOF",
        "echo \"it's",
    ],
)
def test_other_commands_run(main: Path, command: str) -> None:
    assert _shell(command, main / ".worktrees" / "wi-1") is None


def test_subagents_do_not_change_the_main_checkout(main: Path) -> None:
    worktree = main / ".worktrees" / "wi-1"
    assert _shell("git switch other", main)
    assert _shell('git commit -m "Fix rates\n\n#141"', main)
    assert _shell(f'git -C "{main.as_posix()}" reset --hard', worktree)
    assert _shell(f"cd {main.as_posix()} && git stash", worktree)
    assert _shell("cd ../.. ; git checkout main", worktree)
    windows = str(main).replace("/", "\\")
    assert _shell(f'git -C "{windows}" pull', worktree, tool="PowerShell")

    assert _shell("git switch other", main, agent=None) is None
    assert _shell("git fetch origin && git status", main) is None
    assert _shell("git worktree add .worktrees/wi-2 origin/main", main) is None
    assert _shell(f"git -C {worktree.as_posix()} commit -m x", main) is None


@pytest.mark.skipif(sys.platform != "win32", reason="Git Bash paths")
def test_git_bash_paths() -> None:
    assert guard._path("/d/Repos/x", Path("C:/a")) == Path("D:/Repos/x")


@pytest.mark.parametrize(
    "command",
    [
        "python backend/scripts/agent_review.py record 1 pass --commit x < s.md",
        "cd backend && python -m uv run python scripts/agent_review.py record 1 pass",
        "gh api repos/o/r/statuses/abc -f state=success",
        "GH_TOKEN=x gh api repos/o/r/statuses/abc -f state=success",
        "if true; then gh api repos/o/r/statuses/abc -f state=success; fi",
        "gh api repos/o/r/statuses/abc -f state=success\n# it's done",
        "gh api repos/o/r/statuses/abc -f state=success # it's done",
        "cd backend/scripts && python -m agent_review record 1 pass",
    ],
)
def test_only_the_reviewer_records_a_verdict(command: str) -> None:
    event = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(REPO)}
    for author in ({}, {"agent_id": "a1", "agent_type": "general-purpose"}):
        reason = guard.decide(event | author)
        assert reason is not None and "pr-reviewer" in reason
    assert guard.decide(event | {"agent_id": "a2", "agent_type": "pr-reviewer"}) is None


def test_reading_about_the_verdict_is_allowed() -> None:
    for command in (
        "cat backend/scripts/agent_review.py",
        "gh api repos/o/r/commits/x/status",
        "git commit -m 'Explain agent_review.py record in the README'",
        "echo it's fine",
    ):
        event = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(REPO)}
        assert guard.decide(event) is None


def test_the_reviewer_has_the_name_the_guard_expects() -> None:
    agent = (REPO / ".claude" / "agents" / "pr-reviewer.md").read_text(encoding="utf-8")
    assert f"\nname: {guard.REVIEWER}\n" in agent


def test_guard_answers_in_the_format_of_claude_code() -> None:
    event = {"tool_name": "Bash", "tool_input": {"command": "git commit -n"}, "cwd": str(REPO)}
    result = subprocess.run(  # noqa: S603
        [sys.executable, str(HOOKS / "guard.py")],
        input=json.dumps(event).encode(),
        capture_output=True,
        check=True,
    )
    output = json.loads(result.stdout)["hookSpecificOutput"]
    assert output["hookEventName"] == "PreToolUse"
    assert output["permissionDecision"] == "deny"


def _fake_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str) -> Path:
    """A backend whose Ruff is the real one, with a file that holds ``code``."""
    (tmp_path / ".git").mkdir()
    file = tmp_path / "backend" / "app" / "x.py"
    file.parent.mkdir(parents=True)
    file.write_text(code, encoding="utf-8")
    config = (REPO / "backend" / "pyproject.toml").read_text(encoding="utf-8")
    (tmp_path / "backend" / "pyproject.toml").write_text(config, encoding="utf-8")
    ruff = Path(sys.executable).with_name("ruff.exe" if sys.platform == "win32" else "ruff")
    monkeypatch.setattr(check_file, "in_this_repo", lambda _: True)
    monkeypatch.setattr(check_file, "venv_tool", lambda *_: ruff)
    return file


def test_an_edited_file_is_formatted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    file = _fake_checkout(tmp_path, monkeypatch, "import os\n\nx = {  'a':1 }\n")
    problems, note = check_file.check(file)
    assert problems == "", "the unused import waits for the commit"
    assert "reformatted" in note
    assert file.read_text(encoding="utf-8") == 'import os\n\nx = {"a": 1}\n'
    assert check_file.check(file) == ("", "")


def test_lint_errors_go_back_to_the_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    file = _fake_checkout(tmp_path, monkeypatch, 'print("x")\n')
    problems, _ = check_file.check(file)
    assert "T201" in problems


def test_missing_tools_are_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    file = _fake_checkout(tmp_path, monkeypatch, "x = 1\n")
    monkeypatch.setattr(check_file, "venv_tool", lambda *_: None)
    problems, note = check_file.check(file)
    assert problems == "" and "uv sync" in note


def test_commit_message_has_no_ai_attribution() -> None:
    trailer = "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
    assert git_checks.check_message(f"Fix it\n\n{trailer}\n")
    assert git_checks.check_message("Fix it\n\n🤖 Generated with [Claude Code](https://x)\n")
    assert not git_checks.check_message("Add the Claude Code hooks\n\nCo-authored-by: A <a@b.c>\n")


def test_commit_address_is_noreply() -> None:
    noreply = "Synthetic <1+synthetic@users.noreply.github.com> 1 +0000"
    private = "Synthetic <synthetic@example.com> 1 +0000"
    assert not git_checks.check_identity(noreply, noreply)
    problems = git_checks.check_identity(noreply, private)
    assert len(problems) == 1 and "committer" in problems[0]
    assert "synthetic@example.com" not in problems[0]


def test_main_is_not_pushed() -> None:
    sha = "1" * 40
    assert git_checks.pre_push(f"refs/heads/x {sha} refs/heads/main {sha}\n")
    assert not git_checks.pre_push(f"(delete) {'0' * 40} refs/heads/x {sha}\n")


def test_hooks_are_wired() -> None:
    settings = json.loads((REPO / ".claude" / "settings.json").read_text(encoding="utf-8"))
    commands = " ".join(
        hook["command"]
        for groups in settings["hooks"].values()
        for group in groups
        for hook in group["hooks"]
    )
    scripts = set(re.findall(r"backend/scripts/agent_hooks/\w+\.py", commands))
    assert scripts == {f"backend/scripts/agent_hooks/{n}.py" for n in ("guard", "check_file")}
    for name in ("pre-commit", "commit-msg", "pre-push"):
        text = (REPO / ".githooks" / name).read_text(encoding="utf-8")
        assert f"backend/scripts/agent_hooks/git_checks.py {name}" in text
