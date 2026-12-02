"""Flatten a branch into the public release branch: ONE root commit, its tree.

The public repository shows no history: ``main`` is a single commit whose
content is exactly the development branch's (``next``) at release time.
Folding thousands of commits with an interactive rebase gets slower with
every release and can conflict; this does the same thing directly. A commit
is built from ``next``'s TREE with no parent (``git commit-tree``), so the
cost does not grow with history, nothing is replayed, and nothing can
conflict -- the published content is ``next``'s tree byte for byte.

What it does, in order:

1. resolves the source (default ``next``) and its tree; refuses when that
   tree is already what ``main`` holds (nothing to release) unless
   ``--allow-same``;
2. keeps the current ``main`` as ``refs/flatten-backup/main/<UTC stamp>``
   so a release is always recoverable locally
   (``git update-ref refs/heads/main <backup>``);
3. writes the root commit (author/committer from your git config, the
   message from ``--message``, default ``Release hyperdjango``);
4. moves ``main`` with a compare-and-swap (``git update-ref new old``): it
   refuses if ``main`` moved since step 2;
5. verifies ``main`` is one root commit whose tree equals the source's;
6. only with ``--push REMOTE``: ``git push --force-with-lease`` against the
   remote's CURRENT ``main`` (read with ``ls-remote``), so it never
   overwrites a ``main`` someone else pushed since.

It never touches the working tree or the index, so it runs from any branch
-- except with ``main`` itself checked out, which it refuses (moving the
checked-out branch would leave your working tree describing the old one).

Usage::

    uv run python scripts/flatten_release.py --dry-run
    uv run python scripts/flatten_release.py
    uv run python scripts/flatten_release.py --message "Release hyperdjango 2026-12"
    uv run python scripts/flatten_release.py --push origin

A client entitled to the full history is served by pushing ``next`` itself
(an ordinary push of the branch); this tool only builds the flattened one.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from hyperdjango.clock import utc_now

#: The flattened release's default commit message (what main has carried).
DEFAULT_MESSAGE = "Release hyperdjango"
#: Where each replaced main is kept, one ref per release.
BACKUP_NAMESPACE = "refs/flatten-backup"


class FlattenRefused(RuntimeError):
    """The release cannot be made as asked; the message says why."""


@dataclass(frozen=True, slots=True)
class FlattenPlan:
    """What a run will do (or did), for printing and for the tests."""

    source: str
    source_commit: str
    tree: str
    target: str
    old_target: str | None
    backup_ref: str | None
    message: str


@dataclass(frozen=True, slots=True)
class FlattenResult:
    plan: FlattenPlan
    new_target: str
    diffstat: str


def git(repo: Path, *args: str, stdin: str | None = None) -> str:
    """Run one git command in ``repo``; its stdout, stripped. A failure is
    a FlattenRefused naming the command and git's own error."""
    done = subprocess.run(
        ["git", "-C", str(repo), *args],
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        raise FlattenRefused(
            f"git {' '.join(args)} failed: {done.stderr.strip() or done.stdout.strip()}"
        )
    return done.stdout.strip()


def resolve(repo: Path, rev: str) -> str | None:
    """The commit ``rev`` names, or None when it does not exist."""
    done = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "rev-parse",
            "--verify",
            "--quiet",
            f"{rev}^{{commit}}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return done.stdout.strip() or None


def plan_release(
    repo: Path,
    *,
    source: str,
    target: str,
    message: str,
    allow_same: bool,
    now: datetime,
) -> FlattenPlan:
    """Check everything that can be checked before anything is written."""
    source_commit = resolve(repo, source)
    if source_commit is None:
        raise FlattenRefused(f"{source!r} is not a commit in {repo}")
    tree = git(repo, "rev-parse", f"{source_commit}^{{tree}}")
    old_target = resolve(repo, f"refs/heads/{target}")
    if old_target is not None:
        if not allow_same and git(repo, "rev-parse", f"{old_target}^{{tree}}") == tree:
            raise FlattenRefused(
                f"{target} already holds {source}'s tree ({tree[:12]}): nothing to "
                "release (pass --allow-same to write a new commit anyway)"
            )
        checked_out = subprocess.run(
            ["git", "-C", str(repo), "symbolic-ref", "--quiet", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        if checked_out == f"refs/heads/{target}":
            raise FlattenRefused(
                f"{target} is checked out here; switch to another branch first "
                "(moving the checked-out branch would leave the working tree "
                "describing the old one)"
            )
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    backup_ref = f"{BACKUP_NAMESPACE}/{target}/{stamp}" if old_target else None
    return FlattenPlan(
        source=source,
        source_commit=source_commit,
        tree=tree,
        target=target,
        old_target=old_target,
        backup_ref=backup_ref,
        message=message,
    )


def apply_release(repo: Path, plan: FlattenPlan) -> FlattenResult:
    """Back up, write the root commit, move the target by compare-and-swap,
    and verify the result."""
    if plan.backup_ref is not None and plan.old_target is not None:
        git(repo, "update-ref", plan.backup_ref, plan.old_target, "")
    new_target = git(repo, "commit-tree", plan.tree, stdin=plan.message + "\n")
    # Compare-and-swap: refused if the target moved since the plan was made
    # ("" as the old value means "must not exist yet").
    git(
        repo,
        "update-ref",
        f"refs/heads/{plan.target}",
        new_target,
        plan.old_target or "",
    )
    if git(repo, "rev-parse", f"{plan.target}^{{tree}}") != plan.tree:
        raise FlattenRefused(
            f"{plan.target}'s tree is not {plan.source}'s after the move"
        )
    if git(repo, "rev-list", "--count", plan.target) != "1":
        raise FlattenRefused(
            f"{plan.target} is not a single root commit after the move"
        )
    diffstat = (
        git(repo, "diff", "--shortstat", plan.old_target, new_target)
        if plan.old_target is not None
        else "first release"
    )
    return FlattenResult(
        plan=plan, new_target=new_target, diffstat=diffstat or "no changes"
    )


def remote_head(repo: Path, remote: str, target: str) -> str | None:
    """The remote's current ``target`` commit, or None when it has none."""
    out = git(repo, "ls-remote", remote, f"refs/heads/{target}")
    return out.split()[0] if out else None


def push_release(repo: Path, remote: str, target: str) -> str:
    """Force-push ``target`` to ``remote``, leased against the remote's
    current value so a ``main`` pushed by someone else since is never
    overwritten. Returns git's report."""
    expected = remote_head(repo, remote, target)
    lease = f"--force-with-lease=refs/heads/{target}:{expected or ''}"
    return git(repo, "push", lease, remote, f"refs/heads/{target}:refs/heads/{target}")


def describe(plan: FlattenPlan) -> str:
    lines = [
        f"source   {plan.source} = {plan.source_commit[:12]} (tree {plan.tree[:12]})",
        f"target   {plan.target} = {plan.old_target[:12] if plan.old_target else '(new)'}",
        f"backup   {plan.backup_ref or '(nothing to back up)'}",
        f"message  {plan.message.splitlines()[0]}",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Flatten a branch into a one-commit public release branch."
    )
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--from", dest="source", default="next")
    parser.add_argument("--to", dest="target", default="main")
    parser.add_argument("--message", default=DEFAULT_MESSAGE)
    parser.add_argument("--allow-same", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--push", metavar="REMOTE", default=None)
    args = parser.parse_args(argv)
    repo: Path = args.repo
    try:
        plan = plan_release(
            repo,
            source=args.source,
            target=args.target,
            message=args.message,
            allow_same=args.allow_same,
            now=utc_now(),
        )
        print(describe(plan))
        if args.dry_run:
            print("dry run: nothing written")
            return 0
        result = apply_release(repo, plan)
        print(f"released {plan.target} = {result.new_target[:12]} ({result.diffstat})")
        if plan.backup_ref:
            print(f"undo:    git update-ref refs/heads/{plan.target} {plan.backup_ref}")
        if args.push:
            print(
                push_release(repo, args.push, plan.target) or f"pushed to {args.push}"
            )
    except FlattenRefused as refused:
        print(f"refused: {refused}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
