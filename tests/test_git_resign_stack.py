# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>

import logging
import os
import subprocess  # nosec B404 # drives a throwaway git repository in tests
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import git_resign_stack as resign


def git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    return subprocess.run(  # nosec B603 B607
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class RepoCase(unittest.TestCase):
    def setUp(self) -> None:
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.remote, self.work = self.root / "remote.git", self.root / "work"
        git(self.root, "init", "-q", "--bare", "-b", "main", str(self.remote))
        git(self.root, "clone", "-q", str(self.remote), str(self.work))
        self.commit("base")
        git(self.work, "push", "-q", "origin", "HEAD:main")
        cwd = os.getcwd()
        os.chdir(self.work)
        self.addCleanup(os.chdir, cwd)

    def commit(self, name: str) -> None:
        (self.work / name).write_text(name)
        git(self.work, "add", name)
        git(self.work, "commit", "-q", "-m", name)

    def push_branch(self, name: str) -> None:
        git(self.work, "checkout", "-q", "-b", name)
        self.commit(name)
        git(self.work, "push", "-q", "origin", name)


class OrderAsStackTests(RepoCase):
    def test_orders_bottom_up_whatever_the_input_order(self) -> None:
        self.push_branch("a")
        self.push_branch("b")
        git(self.work, "fetch", "-q")
        self.assertEqual(resign.order_as_stack("origin", ["b", "a"]), ["a", "b"])

    def test_rejects_branches_that_are_not_one_stack(self) -> None:
        self.push_branch("a")
        git(self.work, "checkout", "-q", "main")
        self.push_branch("b")
        git(self.work, "fetch", "-q")
        with self.assertRaises(resign.ResignError):
            resign.order_as_stack("origin", ["a", "b"])


class GuardTests(RepoCase):
    def test_a_dirty_worktree_is_refused(self) -> None:
        (self.work / "base").write_text("changed")
        with self.assertRaises(resign.ResignError):
            resign.require_clean_worktree()

    def test_a_clean_worktree_passes(self) -> None:
        resign.require_clean_worktree()

    def test_signing_needs_a_key_and_a_known_format(self) -> None:
        with mock.patch.object(resign, "git", return_value=""):
            with self.assertRaises(resign.ResignError):
                resign.require_signing_key()

        def fake(*args: str, **_: bool) -> str:
            return "rot13" if "gpg.format" in args else "KEY"

        with mock.patch.object(resign, "git", fake):
            with self.assertRaises(resign.ResignError):
                resign.require_signing_key()

    def test_a_configured_key_passes(self) -> None:
        def fake(*args: str, **_: bool) -> str:
            return "ssh" if "gpg.format" in args else "KEY"

        with mock.patch.object(resign, "git", fake):
            resign.require_signing_key()


class ConfirmTests(unittest.TestCase):
    def test_yes_no_eof_and_interrupt(self) -> None:
        for answer, expected in (("y\n", True), ("n\n", False), ("", False)):
            with self.subTest(answer=answer):
                with mock.patch("builtins.input", return_value=answer):
                    self.assertEqual(resign.confirm("?"), expected)
        for error in (EOFError, KeyboardInterrupt):
            with self.subTest(error=error):
                with mock.patch("builtins.input", side_effect=error):
                    self.assertFalse(resign.confirm("?"))


class StackFromGhTests(unittest.TestCase):
    def read(self, stdout: str) -> list[str]:
        result = mock.Mock(returncode=0, stdout=stdout, stderr="")
        with (
            mock.patch.object(resign.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(resign, "_run", return_value=result),
        ):
            return resign.stack_branches_from_gh()

    def test_merged_and_queued_branches_are_skipped(self) -> None:
        text = (
            '{"branches": [{"name": "a", "isMerged": true}, {"name": "b"},'
            ' {"name": "c", "isQueued": true}]}'
        )
        self.assertEqual(self.read(text), ["b"])

    def test_malformed_output_is_a_resign_error(self) -> None:
        texts = (
            "not json",
            "{}",
            '{"branches": [1]}',
            "[]",
            '{"branches": [{"name": 1}]}',
            '{"branches": [{"name": ""}]}',
            '{"branches": [{"name": null}]}',
        )
        for text in texts:
            with self.subTest(text=text), self.assertRaises(resign.ResignError):
                self.read(text)


class RemoteTipTests(unittest.TestCase):
    branches = [resign.Branch("a", "old-a", "t1"), resign.Branch("b", "old-b", "t2")]

    def check(self, local: dict[str, str]) -> None:
        def fake_succeeds(*args: str) -> bool:
            return args[-1].removeprefix("refs/heads/") in local

        def fake_git(*args: str, **_: object) -> str:
            return local[args[-1].removeprefix("refs/heads/")]

        with (
            mock.patch.object(resign, "succeeds", fake_succeeds),
            mock.patch.object(resign, "git", fake_git),
        ):
            resign.require_branches_at_remote_tips(self.branches)

    def test_absent_and_level_branches_pass(self) -> None:
        self.check({})
        self.check({"a": "old-a", "b": "old-b"})

    def test_ahead_and_behind_branches_are_refused(self) -> None:
        for tip in ("ahead", "behind"):
            with self.subTest(tip=tip), self.assertRaises(resign.ResignError) as ctx:
                self.check({"a": "old-a", "b": tip})
            self.assertIn("b", str(ctx.exception))
            self.assertNotIn("a,", str(ctx.exception))


class DuplicateBranchTests(unittest.TestCase):
    def test_a_branch_listed_twice_is_refused(self) -> None:
        with self.assertRaises(resign.ResignError) as ctx:
            resign.order_as_stack("origin", ["feature", "other", "feature"])
        self.assertIn("feature", str(ctx.exception))
        self.assertNotIn("other", str(ctx.exception))


class PushTests(unittest.TestCase):
    def test_a_rejected_push_names_what_is_pushed_and_what_is_left(self) -> None:
        branches = [
            resign.Branch("a", "old-a", "t1"),
            resign.Branch("b", "old-b", "t2"),
            resign.Branch("c", "old-c", "t3"),
        ]
        results = [mock.Mock(returncode=0), mock.Mock(returncode=1)]
        with mock.patch.object(resign, "_run", side_effect=results):
            with self.assertRaises(resign.ResignError) as ctx:
                resign.push(branches, "origin")
        message = str(ctx.exception)
        self.assertIn("Already pushed: a", message)
        self.assertIn("b (old tip old-b), c (old tip old-c)", message)


class InterruptedPushTests(unittest.TestCase):
    branches = [resign.Branch("a", "old-a", "t1"), resign.Branch("b", "old-b", "t2")]

    def test_ctrl_c_while_pushing_gives_the_recovery_instructions(self) -> None:
        results = [mock.Mock(returncode=0), KeyboardInterrupt()]
        with mock.patch.object(resign, "_run", side_effect=results):
            with self.assertRaises(resign.ResignError) as ctx:
                resign.push(self.branches, "origin")
        message = str(ctx.exception)
        self.assertIn("interrupted while pushing b", message)
        self.assertIn("Already pushed: a", message)
        self.assertIn("b (old tip old-b)", message)
        self.assertIn("--force-with-lease", message)

    def test_an_os_error_starting_a_push_gives_the_recovery_instructions(self) -> None:
        results = [mock.Mock(returncode=0), OSError("resource busy")]
        with mock.patch.object(resign, "_run", side_effect=results):
            with self.assertRaises(resign.ResignError) as ctx:
                resign.push(self.branches, "origin")
        message = str(ctx.exception)
        self.assertIn("could not start the push of b (resource busy)", message)
        self.assertIn("Already pushed: a", message)
        self.assertIn("b (old tip old-b)", message)
        self.assertIn("--force-with-lease", message)


class OtherBranchesTests(RepoCase):
    def test_a_branch_inside_the_rewritten_range_is_refused(self) -> None:
        self.push_branch("a")
        self.push_branch("b")
        git(
            self.work, "branch", "extra", "a"
        )  # points at a commit that will be rewritten
        git(self.work, "fetch", "-q")
        branches = resign.snapshot("origin", ["a", "b"])
        with self.assertRaises(resign.ResignError) as ctx:
            resign.require_no_other_branches_in_range(branches, "origin/main")
        self.assertIn("extra", str(ctx.exception))
        self.assertNotIn("main", str(ctx.exception))

    def test_stack_branches_and_branches_outside_the_range_pass(self) -> None:
        self.push_branch("a")
        git(self.work, "branch", "elsewhere", "origin/main")  # the base, not rewritten
        git(self.work, "fetch", "-q")
        branches = resign.snapshot("origin", ["a"])
        resign.require_no_other_branches_in_range(branches, "origin/main")


class WorktreeTests(RepoCase):
    def test_a_stack_branch_checked_out_elsewhere_is_refused(self) -> None:
        self.push_branch("a")
        self.push_branch("b")
        other = self.work.parent / "other-worktree"
        git(self.work, "worktree", "add", "-q", str(other), "a")
        git(self.work, "fetch", "-q")
        branches = resign.snapshot("origin", ["a", "b"])
        with self.assertRaises(resign.ResignError) as ctx:
            resign.require_branches_not_in_other_worktrees(branches)
        self.assertIn("a (in ", str(ctx.exception))
        self.assertNotIn("b (in ", str(ctx.exception))

    def test_the_current_worktree_and_unrelated_branches_pass(self) -> None:
        self.push_branch("a")
        git(self.work, "checkout", "-q", "a")
        other = self.work.parent / "other-worktree"
        git(self.work, "worktree", "add", "-q", str(other), "-b", "unrelated")
        git(self.work, "fetch", "-q")
        resign.require_branches_not_in_other_worktrees(resign.snapshot("origin", ["a"]))


class DelimiterTests(unittest.TestCase):
    def test_verify_parses_names_containing_a_pipe(self) -> None:
        name, email = "A|B", "a|b@example.com"
        who = f"{name} <{email}>"
        calls: list[tuple[str, ...]] = []

        def fake_git(*args: str, **_: object) -> str:
            calls.append(args)
            if args[0] == "log":
                return f"{'a' * 40}\x00{who}\x00{who}\x00G"
            if args[0] == "cat-file":
                return "tree x\ngpgsig y\n\nmsg"
            return "t1" if args[0] == "rev-parse" and "^{tree}" in args[1] else "new"

        branches = [resign.Branch("a", "old", "t1")]
        with (
            mock.patch.object(resign, "git", fake_git),
            mock.patch.object(resign, "succeeds", return_value=True),
        ):
            resign.verify(branches, "main", name, email, True, True)
        log = next(c for c in calls if c[0] == "log")
        self.assertIn("%x00", log[1])
        self.assertNotIn("|", log[1])


class RewriteGuardTests(unittest.TestCase):
    """Anything that fails after the rewrite, even counting commits, must restore the branches."""

    branches = [resign.Branch("a", "old-a", "t1")]

    def run_main(self, count: object) -> tuple[object, mock.Mock]:
        def fake_git(*args: str, **_: object) -> str:
            if args[0] == "rev-list":
                if isinstance(count, BaseException):
                    raise count
                return "3"
            return "x"

        restore = mock.Mock(return_value=True)
        with (
            mock.patch.object(resign, "require_git_version"),
            mock.patch.object(resign, "require_clean_worktree"),
            mock.patch.object(resign, "require_signing_key"),
            mock.patch.object(resign, "git", fake_git),
            mock.patch.object(resign, "snapshot", return_value=self.branches),
            mock.patch.object(resign, "order_as_stack", return_value=["a"]),
            mock.patch.object(resign, "require_branches_at_remote_tips"),
            mock.patch.object(resign, "require_no_other_branches_in_range"),
            mock.patch.object(resign, "require_branches_not_in_other_worktrees"),
            mock.patch.object(resign, "rewrite"),
            mock.patch.object(resign, "verify"),
            mock.patch.object(resign, "safe_restore", restore),
            mock.patch.object(resign, "push"),
        ):
            try:
                result: object = resign.main(["a", "--base", "main", "--yes"])
            except KeyboardInterrupt as error:
                result = error
        return result, restore

    def test_a_failed_commit_count_restores_the_branches(self) -> None:
        result, restore = self.run_main(resign.ResignError("rev-list failed"))
        self.assertEqual(result, 1)
        restore.assert_called_once()

    def test_ctrl_c_while_counting_restores_and_propagates(self) -> None:
        result, restore = self.run_main(KeyboardInterrupt())
        self.assertIsInstance(result, KeyboardInterrupt)
        restore.assert_called_once()

    def test_a_successful_run_does_not_restore(self) -> None:
        result, restore = self.run_main(None)
        self.assertEqual(result, 0)
        restore.assert_not_called()


class RestoreTests(RepoCase):
    def test_branches_return_to_their_old_tips(self) -> None:
        self.push_branch("a")
        git(self.work, "fetch", "-q")
        branches = resign.snapshot("origin", ["a"])
        git(self.work, "checkout", "-q", "main")
        git(self.work, "branch", "-f", "a", "main")
        resign.restore(branches, "main")
        self.assertEqual(git(self.work, "rev-parse", "a"), branches[0].old_tip)
        self.assertEqual(git(self.work, "branch", "--show-current"), "main")

    def test_a_branch_that_did_not_exist_locally_is_removed_again(self) -> None:
        self.push_branch("a")
        git(self.work, "checkout", "-q", "main")
        git(self.work, "branch", "-q", "-D", "a")
        git(self.work, "fetch", "-q")
        branches = resign.snapshot("origin", ["a"])
        self.assertFalse(branches[0].existed)
        git(self.work, "branch", "-q", "-f", "a", "main")  # what the rewrite does
        resign.restore(branches, "main")
        self.assertEqual(git(self.work, "branch", "--list", "a"), "")
        self.assertEqual(git(self.work, "branch", "--show-current"), "main")

    def test_a_failed_return_to_the_original_ref_is_an_error(self) -> None:
        self.push_branch("a")
        git(self.work, "fetch", "-q")
        branches = resign.snapshot("origin", ["a"])
        with self.assertRaises(resign.ResignError):
            resign.restore(branches, "no-such-branch")
        # the branches themselves were still put back
        self.assertEqual(git(self.work, "rev-parse", "a"), branches[0].old_tip)

    def test_safe_restore_says_whether_it_worked(self) -> None:
        branch = resign.Branch("a", "0" * 40, "t")
        with mock.patch.object(resign, "restore"):
            self.assertTrue(resign.safe_restore([branch], "main"))
        logging.disable(logging.NOTSET)
        with mock.patch.object(resign, "restore", side_effect=resign.ResignError("x")):
            with self.assertLogs("toolchain.git-resign-stack", logging.ERROR):
                self.assertFalse(resign.safe_restore([branch], "main"))

    def test_a_failure_while_restoring_is_reported_not_raised(self) -> None:
        logging.disable(logging.NOTSET)
        branch = resign.Branch("a", "0" * 40, "t")
        with mock.patch.object(
            resign, "restore", side_effect=resign.ResignError("boom")
        ):
            with self.assertLogs("toolchain.git-resign-stack", logging.ERROR) as logs:
                resign.safe_restore([branch], "main")
        self.assertTrue(any("0" * 40 in line for line in logs.output))

    def test_an_interrupt_or_os_error_while_restoring_still_reports_the_tips(
        self,
    ) -> None:
        logging.disable(logging.NOTSET)
        branch = resign.Branch("a", "0" * 40, "t")
        for error in (KeyboardInterrupt(), OSError("no git")):
            with (
                self.subTest(error=type(error).__name__),
                mock.patch.object(resign, "restore", side_effect=error),
                self.assertLogs("toolchain.git-resign-stack", logging.ERROR) as logs,
            ):
                self.assertFalse(resign.safe_restore([branch], "main"))
            self.assertTrue(any("0" * 40 in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
