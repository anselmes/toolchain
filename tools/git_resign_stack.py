# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>
"""Re-sign every commit of a stack of branches with your own key, then push it.

Commits made in a Claude Code cloud session are signed with the session's key, so on
GitHub they read "Unverified" (committer is you) or "Partially verified" (author is
you). This rewrites the stack in one pass so that you are the committer — and,
with --reset-author, the author — and every commit carries your signature.

The file contents of every branch are checked to be unchanged before anything is
pushed, and each branch is pushed on its own, bottom-up, with a lease on the commit
it replaces. One ref per push keeps within "max N refs per push" rulesets and gives
each push event its own commit list, which push-triggered linters need.

Usage:
  git resign-stack                         # branches from `gh stack view --json`
  git resign-stack --pattern 'feature/x*'  # remote branches matching a glob
  git resign-stack a b c --signoff --yes   # explicit branches, add sign-offs, push

Requires git 2.38+ (rebase --update-refs) and a working signing setup
(user.signingkey, gpg.format, and for SSH keys gpg.ssh.allowedSignersFile).
"""

import argparse
import fnmatch
import json
import logging
import shutil
import subprocess  # nosec B404
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

LOG = logging.getLogger("toolchain.git-resign-stack")


class ResignError(Exception):
    """A precondition or check failed; the message says what and how to recover."""


@dataclass(frozen=True)
class Branch:
    name: str
    old_tip: str
    tree: str
    existed: bool = (
        True  # whether a local branch of this name existed before the rewrite
    )


def _run(argv: list[str], **kwargs: Any) -> "subprocess.CompletedProcess[str]":
    """Run a fixed git or gh argument list without a shell; the caller reads the status."""
    return subprocess.run(argv, check=False, **kwargs)  # nosec B603


def git(*args: str, check: bool = True) -> str:
    argv = ["git", *args]  # fixed git argument list, no shell
    result = _run(argv, capture_output=True, text=True)
    if check and result.returncode != 0:
        raise ResignError(f"git {' '.join(args)} failed:\n{result.stderr.strip()}")
    return result.stdout.strip()


def succeeds(*args: str) -> bool:
    result = _run(["git", *args], capture_output=True)
    return result.returncode == 0


def require_git_version() -> None:
    version = git("version").split()[2]
    parts = tuple(int(p) for p in version.split(".")[:2] if p.isdigit())
    if parts < (2, 38):
        raise ResignError(f"git {version} is too old: rebase --update-refs needs 2.38+")


def require_clean_worktree() -> None:
    if git("status", "--porcelain", "--untracked-files=no"):
        raise ResignError(
            "the worktree has uncommitted changes; commit or stash them first"
        )
    if succeeds("rev-parse", "-q", "--verify", "REBASE_HEAD"):
        raise ResignError("a rebase is in progress; finish or abort it first")


def require_signing_key() -> None:
    fmt = git("config", "--get", "gpg.format", check=False) or "openpgp"
    key = git("config", "--get", "user.signingkey", check=False)
    if fmt not in ("openpgp", "ssh", "x509"):
        raise ResignError(f"unsupported gpg.format {fmt!r}")
    if not key:
        raise ResignError("user.signingkey is not set; there is nothing to sign with")


def default_base(remote: str) -> str:
    head = git(
        "symbolic-ref", "-q", "--short", f"refs/remotes/{remote}/HEAD", check=False
    )
    return head or f"{remote}/main"


def stack_branches_from_gh() -> list[str]:
    if not shutil.which("gh"):
        raise ResignError(
            "no branches given, and gh is not installed to read the stack"
        )
    argv = ["gh", "stack", "view", "--json"]
    result = _run(argv, capture_output=True, text=True)
    if result.returncode != 0:
        raise ResignError(
            f"gh stack view failed; pass branches or --pattern:\n{result.stderr.strip()}"
        )
    try:
        stack = json.loads(result.stdout)
        names = [
            b["name"]
            for b in stack["branches"]
            if not b.get("isMerged") and not b.get("isQueued")
        ]
        if not all(isinstance(name, str) and name for name in names):
            raise TypeError("a branch name is not a non-empty string")
        return names
    except (json.JSONDecodeError, KeyError, TypeError, AttributeError) as error:
        raise ResignError(
            f"could not read the stack from `gh stack view --json` ({error!r}); pass branches or --pattern"
        ) from error


def remote_branches_matching(remote: str, pattern: str) -> list[str]:
    prefix = f"refs/remotes/{remote}/"
    refs = git("for-each-ref", "--format=%(refname)", prefix).splitlines()
    return [
        r.removeprefix(prefix)
        for r in refs
        if r != f"{prefix}HEAD" and fnmatch.fnmatch(r.removeprefix(prefix), pattern)
    ]


def order_as_stack(remote: str, names: list[str]) -> list[str]:
    """Orders branches bottom-up and checks that each one sits on the one below it."""
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        raise ResignError(f"branch(es) listed more than once: {', '.join(duplicates)}")

    def depth(name: str) -> int:
        return int(git("rev-list", "--count", f"{remote}/{name}"))

    ordered = sorted(names, key=depth)
    for lower, upper in zip(ordered, ordered[1:], strict=False):
        if not succeeds(
            "merge-base", "--is-ancestor", f"{remote}/{lower}", f"{remote}/{upper}"
        ):
            raise ResignError(
                f"{upper} does not contain {lower}: the branches are not one linear stack"
            )
    return ordered


def snapshot(remote: str, names: list[str]) -> list[Branch]:
    return [
        Branch(
            n,
            git("rev-parse", f"{remote}/{n}"),
            git("rev-parse", f"{remote}/{n}^{{tree}}"),
            succeeds("rev-parse", "-q", "--verify", f"refs/heads/{n}"),
        )
        for n in names
    ]


def require_branches_at_remote_tips(branches: list[Branch]) -> None:
    """Refuse to run while a local stack branch is not level with its remote tip.

    The rewrite resets every branch to its remote tip and restore() puts it back there, so a
    branch that is ahead (unpushed commits) would lose them, and one that is behind would be
    moved forward even by --dry-run or a failed run. A branch that does not exist locally is fine:
    the rewrite creates it and restore() removes it again.
    """
    differing: list[str] = []
    for b in branches:
        ref = f"refs/heads/{b.name}"
        if (
            succeeds("rev-parse", "-q", "--verify", ref)
            and git("rev-parse", ref) != b.old_tip
        ):
            differing.append(b.name)
    if differing:
        raise ResignError(
            f"local branch(es) {', '.join(differing)} are not at their remote tip; push the "
            "commits they are ahead by, or fast-forward them (git branch -f), then run again"
        )


def require_no_other_branches_in_range(branches: list[Branch], base: str) -> None:
    """Refuse to run while another local branch points at a commit the rebase will rewrite.

    ``rebase --update-refs`` moves every local ref that points into the rebased range, not just
    the stack branches, and neither restore() nor a successful run would put such a ref back.
    """
    top = branches[-1].old_tip
    rewritten = set(git("rev-list", f"{git('merge-base', base, top)}..{top}").split())
    stack = {b.name for b in branches}
    others = sorted(
        name
        for line in git(
            "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads"
        ).splitlines()
        for name, sha in [line.rsplit(" ", 1)]
        if name not in stack and sha in rewritten
    )
    if others:
        raise ResignError(
            f"local branch(es) {', '.join(others)} point into the commits being rewritten and "
            "rebase --update-refs would move them; delete them, or move them off the stack, "
            "then run again"
        )


def require_branches_not_in_other_worktrees(branches: list[Branch]) -> None:
    """Refuse to run while a stack branch is checked out in another worktree.

    ``git branch -f`` will not move a branch that another worktree has checked out, so the
    rewrite would fail after this worktree was already detached, and restore() would fail the
    same way.
    """
    here = Path(git("rev-parse", "--show-toplevel")).resolve()
    stack = {f"refs/heads/{b.name}" for b in branches}
    busy: list[str] = []
    path: Path | None = None
    for line in git("worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            path = Path(line.removeprefix("worktree ")).resolve()
        elif line.startswith("branch ") and path != here:
            ref = line.removeprefix("branch ")
            if ref in stack:
                busy.append(f"{ref.removeprefix('refs/heads/')} (in {path})")
    if busy:
        raise ResignError(
            f"stack branch(es) checked out in another worktree: {', '.join(busy)}; "
            "check out something else there (or remove that worktree), then run again"
        )


def restore(branches: list[Branch], original_ref: str) -> None:
    """Put every branch back on its original tip and return to where we started."""
    abort = ["git", "rebase", "--abort"]
    _run(abort, capture_output=True)
    git("checkout", "-q", "--detach", branches[0].old_tip)
    for b in branches:
        if b.existed:
            git("branch", "-q", "-f", b.name, b.old_tip)
        elif succeeds("rev-parse", "-q", "--verify", f"refs/heads/{b.name}"):
            # the rewrite created it; a restore leaves nothing of the run behind
            git("branch", "-q", "-D", b.name)
    if not succeeds("checkout", "-q", original_ref):
        raise ResignError(
            f"the branches are restored but checking out {original_ref} failed; "
            "you are on a detached HEAD"
        )


def safe_restore(branches: list[Branch], original_ref: str) -> bool:
    """Restore; return False, naming the original tips, when even that fails."""
    try:
        restore(branches, original_ref)
    except (ResignError, OSError, KeyboardInterrupt) as error:
        # Ctrl-C or a failed git spawn mid-restore leaves the branches half restored, which is
        # exactly when the original tips are needed.
        LOG.error("RESTORE FAILED: %s", error or type(error).__name__)
        for b in branches:
            LOG.error("  original tip of %s: %s", b.name, b.old_tip)
        return False
    return True


def rewrite(
    branches: list[Branch],
    base: str,
    name: str,
    email: str,
    signoff: bool,
    reset_author: bool,
) -> None:
    top = branches[-1]
    git("checkout", "-q", "--detach", top.old_tip)
    for b in branches:
        git("branch", "-q", "-f", b.name, b.old_tip)
    git("checkout", "-q", top.name)

    args = [
        "-c",
        f"user.name={name}",
        "-c",
        f"user.email={email}",
        "-c",
        "commit.gpgsign=true",
        "rebase",
        "--force-rebase",
        "--update-refs",
    ]
    if signoff:
        args.append("--signoff")
    if reset_author:
        args += [
            "--exec",
            "git commit --amend --no-edit --no-verify --reset-author --allow-empty -q",
        ]
    args.append(git("merge-base", base, top.old_tip))
    git(*args)


def verify(
    branches: list[Branch],
    base: str,
    name: str,
    email: str,
    reset_author: bool,
    local_verify: bool,
) -> None:
    problems: list[str] = []
    for b in branches:
        if git("rev-parse", f"{b.name}^{{tree}}") != b.tree:
            problems.append(f"file contents changed on {b.name}")
        if git("rev-parse", b.name) == b.old_tip:
            problems.append(f"{b.name} was not rewritten")

    top = branches[-1].name
    for lower, upper in zip(branches, branches[1:], strict=False):
        if not succeeds("merge-base", "--is-ancestor", lower.name, upper.name):
            problems.append(f"{upper.name} no longer contains {lower.name}")
    for line in git(
        "log",
        "--format=%H%x00%an <%ae>%x00%cn <%ce>%x00%G?",
        f"{git('merge-base', base, top)}..{top}",
    ).splitlines():
        # NUL cannot occur in a name or email, unlike "|"
        sha, author, committer, status = line.split("\x00")
        if committer != f"{name} <{email}>":
            problems.append(f"{sha[:12]} committer is {committer}")
        if reset_author and author != f"{name} <{email}>":
            problems.append(f"{sha[:12]} author is {author}")
        if "gpgsig" not in git("cat-file", "commit", sha).split("\n\n", 1)[0]:
            problems.append(f"{sha[:12]} is not signed")
        elif local_verify and status != "G":
            problems.append(
                f"{sha[:12]} signature status {status} (want G; see gpg.ssh.allowedSignersFile)"
            )

    if problems:
        raise ResignError("verification failed:\n  " + "\n  ".join(problems))


def push(branches: list[Branch], remote: str) -> None:
    """Push bottom-up; a failure, an OS error or Ctrl-C names the branches pushed and the ones left to push."""
    for done, b in enumerate(branches):
        LOG.info("pushing %s", b.name)
        argv = [
            "git",
            "push",
            "--quiet",
            f"--force-with-lease={b.name}:{b.old_tip}",
            remote,
            b.name,
        ]
        try:
            result = _run(argv)
            problem = f"push of {b.name} was rejected" if result.returncode else ""
        except KeyboardInterrupt:
            problem = (
                f"interrupted while pushing {b.name}, which may or may not have reached "
                f"{remote} (check with `git ls-remote {remote} {b.name}`)"
            )
        except OSError as error:
            problem = f"could not start the push of {b.name} ({error})"
        if problem:
            pushed = ", ".join(p.name for p in branches[:done]) or "none"
            left = ", ".join(f"{p.name} (old tip {p.old_tip})" for p in branches[done:])
            # A re-run cannot resume: the local branches are already rewritten, so the old remote
            # tips no longer sit under them. Finish by hand with a lease on each old tip.
            raise ResignError(
                f"{problem}. Already pushed: {pushed}. To push: {left}. "
                f"Fix the cause, then run `git push --force-with-lease=<branch>:<old tip> "
                f"{remote} <branch>` for each, bottom-up."
            )


def confirm(prompt: str) -> bool:
    """Ask a yes/no question; EOF or Ctrl-C counts as no so the caller can restore."""
    try:
        return input(prompt).strip().lower() == "y"
    except (EOFError, KeyboardInterrupt):
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="git resign-stack", description=__doc__.split("\n\n", maxsplit=1)[0]
    )
    parser.add_argument(
        "branches",
        nargs="*",
        help="branches of the stack, in any order (default: gh stack)",
    )
    parser.add_argument(
        "--pattern", help="take every remote branch matching this glob instead"
    )
    parser.add_argument("--remote", default="origin")
    parser.add_argument(
        "--base", help="the trunk the stack sits on (default: <remote>/HEAD)"
    )
    parser.add_argument(
        "--signoff",
        action="store_true",
        help="add a Signed-off-by trailer where missing",
    )
    parser.add_argument(
        "--reset-author",
        action="store_true",
        help="make you the author as well as the committer",
    )
    parser.add_argument(
        "--no-local-verify",
        action="store_true",
        help="accept signatures git cannot check locally",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="rewrite and verify, then restore without pushing",
    )
    parser.add_argument("--yes", action="store_true", help="push without asking")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)

    try:
        require_git_version()
        require_clean_worktree()
        require_signing_key()
        name = git("config", "--get", "user.name")
        email = git("config", "--get", "user.email")
        git("fetch", "--quiet", args.remote)
        base = args.base or default_base(args.remote)

        names = args.branches or (
            remote_branches_matching(args.remote, args.pattern)
            if args.pattern
            else stack_branches_from_gh()
        )
        if not names:
            raise ResignError("no branches matched")
        branches = snapshot(args.remote, order_as_stack(args.remote, names))
        require_branches_at_remote_tips(branches)
        require_no_other_branches_in_range(branches, base)
        require_branches_not_in_other_worktrees(branches)
        LOG.info(
            "%d branches on %s, top %s; signing as %s <%s>",
            len(branches),
            base,
            branches[-1].name,
            name,
            email,
        )
    except ResignError as error:
        LOG.error("%s", error)
        return 1

    original = git("symbolic-ref", "-q", "--short", "HEAD", check=False) or git(
        "rev-parse", "HEAD"
    )
    try:
        rewrite(branches, base, name, email, args.signoff, args.reset_author)
        verify(branches, base, name, email, args.reset_author, not args.no_local_verify)
        # Inside the guard: an interrupt or a failure here must not strand rewritten branches.
        count = git(
            "rev-list",
            "--count",
            f"{git('merge-base', base, branches[-1].name)}..{branches[-1].name}",
        )
    except (
        BaseException
    ) as error:  # Ctrl-C and unexpected errors must not strand a rebase
        restored = safe_restore(branches, original)
        if not isinstance(error, ResignError):
            raise
        LOG.error(
            "%s\n%s",
            error,
            (
                "local branches restored; nothing was pushed"
                if restored
                else "nothing was pushed, but the local branches were NOT restored"
            ),
        )
        return 1

    LOG.info("verified: %s commits re-signed, every branch's files unchanged", count)
    if args.dry_run:
        if not safe_restore(branches, original):
            return 1
        LOG.info("dry run: local branches restored")
        return 0
    if not args.yes and not confirm(
        f"push {len(branches)} branches to {args.remote}, one at a time? [y/N] "
    ):
        if not safe_restore(branches, original):
            return 1
        LOG.info("not pushed: local branches restored")
        return 0
    try:
        push(branches, args.remote)
    except ResignError as error:
        LOG.error("%s", error)
        return 1
    LOG.info("done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
