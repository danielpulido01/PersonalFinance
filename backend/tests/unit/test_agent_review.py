"""The review gate of pull requests: ``scripts/agent_review.py``. GitHub is faked, git is real."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import agent_review

LINES = [f"line {n}" for n in range(40)]


class Repo:
    """A clone with ``origin/main`` and a branch, and the statuses and comments sent to GitHub."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.statuses: dict[str, str] = {}
        self.comments: list[str] = []
        self.head = ""
        self.git("init", "-q", "-b", "main")
        self.write("a.txt", LINES)
        self.commit()
        self.publish_main()

    def git(self, *args: str) -> str:
        identity = ("-c", "user.name=Synthetic", "-c", "user.email=synthetic@example.com")
        command = ["git", *identity, "-c", "core.autocrlf=false", *args]
        result = subprocess.run(  # noqa: S603
            command, cwd=self.folder, check=True, capture_output=True, text=True
        )
        return result.stdout.strip()

    def write(self, name: str, lines: list[str]) -> None:
        (self.folder / name).write_bytes(("\n".join(lines) + "\n").encode())

    def commit(self) -> str:
        self.git("add", ".")
        self.git("commit", "-q", "-m", "x")
        self.head = self.git("rev-parse", "HEAD")
        return self.head

    def publish_main(self) -> None:
        self.git("update-ref", "refs/remotes/origin/main", "main")

    def change_main(self, name: str, lines: list[str]) -> None:
        self.git("switch", "-q", "main")
        self.write(name, lines)
        self.commit()
        self.publish_main()
        self.git("switch", "-q", "branch")

    def update_branch(self) -> str:
        self.git("merge", "-q", "--no-edit", "main")
        self.head = self.git("rev-parse", "HEAD")
        return self.head


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repo:
    repo = Repo(tmp_path)
    real_run = agent_review.run

    def run(*command: str, stdin: bytes | None = None) -> bytes:
        if command[:2] == ("git", "fetch"):
            return b""
        if command[0] == "git":
            return real_run(*command, stdin=stdin)
        if command[:3] == ("gh", "pr", "view"):
            return json.dumps({"headRefOid": repo.head}).encode()
        if command[:3] == ("gh", "pr", "comment"):
            assert stdin is not None
            repo.comments.append(stdin.decode())
            return b""
        path = command[2]
        if stdin is not None:
            repo.statuses[path.rsplit("/", 1)[1]] = json.loads(stdin)["state"]
            return b"{}"
        state = repo.statuses.get(path.split("/commits/")[1].split("/")[0])
        other = [{"context": "other", "state": "success"}]
        found = [{"context": agent_review.CONTEXT, "state": state}] if state else []
        return json.dumps(other + found).encode()

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(agent_review, "run", run)
    repo.git("switch", "-q", "-c", "branch")
    repo.write("a.txt", [*LINES[:30], "changed", *LINES[31:]])
    repo.commit()
    return repo


@pytest.mark.parametrize(("verdict", "state"), [("pass", "success"), ("fail", "failure")])
def test_a_verdict_is_a_status_and_a_comment(repo: Repo, verdict: str, state: str) -> None:
    agent_review.record(7, verdict, repo.head, "Ran one test.")
    assert repo.statuses == {repo.head: state}
    assert verdict in repo.comments[0] and "Ran one test." in repo.comments[0]


def test_a_verdict_needs_a_summary(repo: Repo) -> None:
    with pytest.raises(SystemExit):
        agent_review.record(7, "pass", repo.head, " \n")
    assert repo.statuses == {}


def test_a_verdict_is_refused_when_the_changes_are_no_longer_the_same(repo: Repo) -> None:
    reviewed = repo.head
    repo.write("b.txt", ["new"])
    repo.commit()
    with pytest.raises(SystemExit, match="changed"):
        agent_review.record(7, "pass", reviewed, "Fine.")
    assert repo.statuses == {} and repo.comments == []


def test_a_verdict_goes_to_the_new_head_after_an_update_from_main(repo: Repo) -> None:
    reviewed = repo.head
    repo.change_main("other.txt", ["other"])
    head = repo.update_branch()
    agent_review.record(7, "pass", reviewed, "Fine.")
    assert repo.statuses == {head: "success"}


@pytest.mark.parametrize("state", ["success", "failure"])
def test_an_update_from_main_keeps_the_verdict(repo: Repo, state: str) -> None:
    before = repo.head
    repo.statuses[before] = state
    repo.change_main("a.txt", ["first", "second", *LINES])
    after = repo.update_branch()
    agent_review.carry(before, after)
    assert repo.statuses[after] == state


@pytest.mark.parametrize("content", [b"\x00\x01new", b"    indented\n"])
def test_a_new_change_needs_a_new_review(repo: Repo, content: bytes) -> None:
    (repo.folder / "c.bin").write_bytes(b"\x00\x01old" if content[0] == 0 else b"indented\n")
    before = repo.commit()
    repo.statuses[before] = "success"
    (repo.folder / "c.bin").write_bytes(content)
    after = repo.commit()
    agent_review.carry(before, after)
    assert after not in repo.statuses


def test_the_same_edit_in_another_place_needs_a_new_review(repo: Repo) -> None:
    body = ["    rows = load()", "    total = add(rows)", "    return total", "", ""]
    negated = [line.replace("add(", "-add(") for line in body]
    repo.change_main("b.py", ["def deposits():", *body, "def withdrawals():", *body])
    repo.update_branch()
    repo.write("b.py", ["def deposits():", *body, "def withdrawals():", *negated])
    before = repo.commit()
    repo.statuses[before] = "success"
    repo.write("b.py", ["def deposits():", *negated, "def withdrawals():", *body])
    after = repo.commit()
    agent_review.carry(before, after)
    assert after not in repo.statuses


def test_a_conflict_with_main_needs_a_new_review(repo: Repo) -> None:
    before = repo.head
    repo.statuses[before] = "success"
    repo.change_main("a.txt", [*LINES[:30], "main", *LINES[31:]])
    repo.git("merge", "-q", "--no-edit", "-X", "ours", "main")
    agent_review.carry(before, repo.git("rev-parse", "HEAD"))
    assert list(repo.statuses) == [before]


def test_a_rebase_keeps_the_verdict(repo: Repo) -> None:
    before = repo.head
    repo.statuses[before] = "success"
    repo.change_main("other.txt", ["other"])
    repo.git("rebase", "-q", "main")
    after = repo.git("rev-parse", "HEAD")
    agent_review.carry(before, after)
    assert repo.statuses[after] == "success"


def test_a_newer_verdict_is_not_replaced(repo: Repo) -> None:
    before = repo.head
    repo.change_main("other.txt", ["other"])
    after = repo.update_branch()
    repo.statuses |= {before: "success", after: "failure"}
    agent_review.carry(before, after)
    assert repo.statuses[after] == "failure"


def test_nothing_is_kept_without_a_review(repo: Repo) -> None:
    before = repo.head
    repo.change_main("other.txt", ["other"])
    after = repo.update_branch()
    agent_review.carry(before, after)
    assert repo.statuses == {}


def test_commit_ids_are_complete() -> None:
    with pytest.raises(SystemExit):
        agent_review.main(["carry", "abc123", "--upload-pack=x"])
