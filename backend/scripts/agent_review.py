"""The review gate of pull requests: the commit status ``agent-review``.

The ``pr-reviewer`` agent records its verdict, and no other agent may (``agent_hooks/guard.py``)::

    python backend/scripts/agent_review.py record 123 pass --commit <reviewed commit> < summary.md

``.github/workflows/agent-review.yml`` runs ``carry`` after a push. A verdict stays valid while the
pull request makes the same changes, for example after an update from ``main``. Standard library
only: it also runs on the system Python.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys

CONTEXT = "agent-review"
STATES = {"pass": "success", "fail": "failure"}
BASE = "origin/main"


def run(*command: str, stdin: bytes | None = None) -> bytes:
    result = subprocess.run(command, input=stdin, capture_output=True, check=False)  # noqa: S603
    if result.returncode != 0:
        raise SystemExit(f"{' '.join(command[:3])}: {result.stderr.decode(errors='replace')}")
    return result.stdout


def same_changes(before: str, after: str) -> bool:
    """Whether ``after`` is ``before`` plus updates from ``main``, and nothing else.

    True when merging the ``main`` that ``after`` builds on into ``before`` gives the same files.
    """
    base = run("git", "merge-base", BASE, after).decode().strip()
    merge = subprocess.run(  # noqa: S603
        ["git", "merge-tree", "--write-tree", before, base],  # noqa: S607
        capture_output=True,
        check=False,
    )
    if merge.returncode > 1:
        raise SystemExit(f"git merge-tree: {merge.stderr.decode(errors='replace')}")
    tree = run("git", "rev-parse", f"{after}^{{tree}}").decode().strip()
    return merge.returncode == 0 and merge.stdout.decode().strip() == tree


def fetch(*commits: str) -> None:
    run("git", "fetch", "--quiet", "origin", "+refs/heads/main:refs/remotes/origin/main", *commits)


def post_status(commit: str, state: str) -> None:
    body = {
        "context": CONTEXT,
        "state": state,
        "description": "A separate agent reviewed these changes",
    }
    path = f"repos/{{owner}}/{{repo}}/statuses/{commit}"
    run("gh", "api", path, "--input", "-", stdin=json.dumps(body).encode())


def verdict_on(commit: str) -> str | None:
    """The state that was recorded for a commit. GitHub lists the latest status first."""
    path = f"repos/{{owner}}/{{repo}}/commits/{commit}/statuses?per_page=100"
    for status in json.loads(run("gh", "api", path)):
        if status["context"] == CONTEXT:
            state: str = status["state"]
            return state
    return None


def record(number: int, verdict: str, commit: str, summary: str) -> str:
    if not summary.strip():
        raise SystemExit("Pass the summary of the review on stdin.")
    head = json.loads(run("gh", "pr", "view", str(number), "--json", "headRefOid"))["headRefOid"]
    fetch(head)
    if not same_changes(commit, head):
        raise SystemExit(f"The pull request changed: review {head} before you record a verdict.")
    comment = f"**Agent review: {verdict}** ({commit[:7]})\n\n{summary.strip()}\n"
    run("gh", "pr", "comment", str(number), "--body-file", "-", stdin=comment.encode())
    post_status(head, STATES[verdict])
    return f"Recorded {verdict} for {head[:7]}."


def carry(before: str, after: str) -> str:
    if verdict_on(after) is not None:
        return f"{after[:7]} already has a verdict."
    state = verdict_on(before)
    if state is None:
        return f"{before[:7]} was not reviewed."
    fetch(before, after)
    if not same_changes(before, after):
        return f"The changes differ from {before[:7]}: a new review is needed."
    post_status(after, state)
    return f"Kept the verdict of {before[:7]}: {state}."


def commit_id(text: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}", text):
        raise argparse.ArgumentTypeError("use the full commit id")
    return text


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    recording = commands.add_parser("record", help="record the verdict of a review")
    recording.add_argument("number", type=int)
    recording.add_argument("verdict", choices=STATES)
    recording.add_argument("--commit", type=commit_id, required=True)
    carrying = commands.add_parser("carry", help="keep a verdict after a push")
    carrying.add_argument("before", type=commit_id)
    carrying.add_argument("after", type=commit_id)
    args = parser.parse_args(argv)
    if args.command == "record":
        summary = sys.stdin.buffer.read().decode("utf-8")
        print(record(args.number, args.verdict, args.commit, summary))
    else:
        print(carry(args.before, args.after))


if __name__ == "__main__":
    main()
