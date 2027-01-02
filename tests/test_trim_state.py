"""Real local state, mocked destructive commands, never a real deletion."""

from __future__ import annotations

import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from weedeat.console import CommandConsole
from weedeat.scan import run_survey


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


class TrimStateTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.repo = base / "repo"
        self.repo.mkdir()
        self.tree = base / "tree"
        git(self.repo, "init", "-b", "main")
        git(self.repo, "config", "user.email", "test@example.invalid")
        git(self.repo, "config", "user.name", "Test")
        (self.repo / "tracked.txt").write_text("original")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "root")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(self.repo, "worktree", "add", "-b", "topic", str(self.tree))
        patcher = patch("weedeat.scan.gh_pr_heads", side_effect=lambda state, limit: (
            {"topic"} if state == "merged" else set(), True
        ))
        self.pr_heads = patcher.start()
        self.addCleanup(patcher.stop)
        self.output = io.StringIO()

    def conduct(self, action, level=1):
        initial = run_survey(str(self.repo), no_fetch=True)
        commands = iter((f"trim {level}", "y", "quit"))
        def answer(prompt):
            value = next(commands)
            if value == "y":
                action()
            return value
        with patch("weedeat.prune._run", return_value=(False, "mocked; no deletion")) as mutate:
            CommandConsole(str(self.repo), initial, answer, self.output).run()
        return mutate

    def assert_kept(self, mutate):
        mutate.assert_not_called()
        self.assertIn("kept: worktree topic", self.output.getvalue())
        self.assertIn("kept: branch topic", self.output.getvalue())
        self.assertTrue(self.tree.exists())

    def assert_remove_attempt(self, mutate, *, force=False):
        mutate.assert_called_once()
        root, verb, action, *arguments = mutate.call_args.args
        self.assertEqual(Path(root), self.repo)
        self.assertEqual((verb, action), ("worktree", "remove"))
        self.assertEqual(arguments[:-1], ["--force"] if force else [])
        self.assertEqual(Path(arguments[-1]), self.tree)
        self.assertTrue(self.tree.exists())  # mutation is mocked

    def test_clean_unchanged_attempts_normal_git_remove(self):
        self.assert_remove_attempt(self.conduct(lambda: None))

    def test_new_tracked_edit_after_confirmation(self):
        self.assert_kept(self.conduct(lambda: (self.tree / "tracked.txt").write_text("new edit")))

    def test_new_untracked_file_after_confirmation(self):
        self.assert_kept(self.conduct(lambda: (self.tree / "unsaved.txt").write_text("new file")))

    def test_same_dirty_path_changed_after_confirmation(self):
        file = self.tree / "tracked.txt"
        file.write_text("dirty version A")
        self.assert_kept(self.conduct(lambda: file.write_text("dirty version B"), 3))

    def test_same_untracked_file_changed_after_confirmation(self):
        file = self.tree / "unsaved.txt"
        file.write_text("dirty version A")
        self.assert_kept(self.conduct(lambda: file.write_text("dirty version B"), 3))

    def test_staged_change_after_confirmation(self):
        file = self.tree / "tracked.txt"
        file.write_text("staged A")
        git(self.tree, "add", "tracked.txt")
        def change():
            file.write_text("staged B")
            git(self.tree, "add", "tracked.txt")
        self.assert_kept(self.conduct(change, 3))

    def test_unchanged_dirty_force_is_still_explicit(self):
        (self.tree / "tracked.txt").write_text("dirty")
        mutate = self.conduct(lambda: None, 3)
        self.assert_remove_attempt(mutate, force=True)

    def test_dirty_handle_metadata_change_during_read_is_kept(self):
        from types import SimpleNamespace
        (self.tree / "tracked.txt").write_text("dirty")
        original = os.fstat
        target = (self.tree / "tracked.txt").lstat()
        injected = []

        def conduct_changed_handle():
            calls = 0

            def changed(fd):
                nonlocal calls
                info = original(fd)
                if (info.st_dev, info.st_ino) != (target.st_dev, target.st_ino):
                    return info
                calls += 1
                if calls == 2:
                    injected.append(True)
                    # Same identity and bytes; changed metadata on the handle.
                    fields = {k: getattr(info, k) for k in dir(info) if k.startswith("st_")}
                    fields["st_ctime_ns"] += 1
                    return SimpleNamespace(**fields)
                return info

            patcher = patch("weedeat.trim_state.os.fstat", side_effect=changed)
            self.addCleanup(patcher.stop)
            patcher.start()

        self.assert_kept(self.conduct(conduct_changed_handle, 3))
        self.assertEqual(injected, [True])

    def test_dirty_replaced_inode_is_kept(self):
        file = self.tree / "tracked.txt"
        file.write_text("dirty")
        def replace():
            original = self.tree.parent / "original"
            file.rename(original)
            file.write_bytes(original.read_bytes())
            os.utime(file, ns=(original.stat().st_atime_ns, original.stat().st_mtime_ns))
        self.assert_kept(self.conduct(replace, 3))

    def test_lock_after_confirmation(self):
        self.assert_kept(self.conduct(lambda: git(self.repo, "worktree", "lock", str(self.tree))))

    def test_moved_after_confirmation(self):
        renamed = self.tree.parent / "moved"
        mutate = self.conduct(lambda: git(self.repo, "worktree", "move", str(self.tree), str(renamed)))
        mutate.assert_not_called()
        self.assertTrue(renamed.exists())
        self.assertIn("kept: branch topic", self.output.getvalue())

    def test_ref_and_head_changed_after_confirmation(self):
        self.assert_kept(self.conduct(
            lambda: git(self.tree, "commit", "--allow-empty", "-m", "new commit"), 4
        ))

    def test_unreadable_dirty_state_after_confirmation(self):
        (self.tree / "tracked.txt").write_text("dirty")
        original = os.open
        def unavailable(path, *args, **kwargs):
            if Path(path) == self.tree / "tracked.txt":
                raise PermissionError("synthetic read failure")
            return original(path, *args, **kwargs)
        patcher = patch("weedeat.trim_state.os.open", side_effect=unavailable)
        self.addCleanup(patcher.stop)
        self.assert_kept(self.conduct(patcher.start, 3))

    def test_fresh_preview_excludes_new_dirt_before_prompt(self):
        initial = run_survey(str(self.repo), no_fetch=True)
        (self.tree / "tracked.txt").write_text("edited after old list")
        commands = iter(("trim 1", "quit"))
        with patch("weedeat.prune._run") as mutate:
            CommandConsole(str(self.repo), initial, lambda _: next(commands), self.output).run()
        mutate.assert_not_called()
        self.assertIn("Nothing is eligible", self.output.getvalue())

    def test_symlink_dirty_path_cannot_be_authorized_for_force(self):
        target = self.repo / "tracked.txt"
        try:
            (self.tree / "link").symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are unavailable")
        initial = run_survey(str(self.repo), no_fetch=True)
        commands = iter(("trim 3", "quit"))
        with patch("weedeat.prune._run") as mutate:
            CommandConsole(str(self.repo), initial, lambda _: next(commands), self.output).run()
        mutate.assert_not_called()
        self.assertIn("state could not be verified", self.output.getvalue())
        self.assertEqual(target.read_text(), "original")

    def test_new_ignored_file_after_confirmation_is_kept_even_for_safe(self):
        (self.repo / ".git" / "info" / "exclude").write_text("ignored.txt\n")
        self.assert_kept(self.conduct(lambda: (self.tree / "ignored.txt").write_text("private scratch")))

    def test_ignored_file_before_preview_is_not_read_or_removed(self):
        (self.repo / ".git" / "info" / "exclude").write_text("ignored-dir/\n")
        (self.tree / "ignored-dir").mkdir()
        (self.tree / "ignored-dir" / "local.txt").write_text("private scratch")
        initial = run_survey(str(self.repo), no_fetch=True)
        commands = iter(("trim 4", "quit"))
        with patch("weedeat.prune._run") as mutate, patch(
            "weedeat.trim_state._ordinary_file",
            side_effect=AssertionError("ignored contents must not be fingerprinted")
        ):
            CommandConsole(str(self.repo), initial, lambda _: next(commands), self.output).run()
        mutate.assert_not_called()
        self.assertIn("kept: worktree topic", self.output.getvalue())

    def test_partial_remote_lookup_keeps_preview(self):
        initial = run_survey(str(self.repo), no_fetch=True)
        self.pr_heads.side_effect = lambda state, limit: (
            ({"topic"}, True) if state == "merged" else (set(), False)
        )
        commands = iter(("trim 1", "quit"))
        with patch("weedeat.prune._run") as mutate:
            CommandConsole(str(self.repo), initial, lambda _: next(commands), self.output).run()
        mutate.assert_not_called()
        self.assertIn("cannot verify merged and open PR state", self.output.getvalue())

    def test_remote_lookup_failure_after_preview_keeps_tree_and_branch(self):
        def fail_open():
            self.pr_heads.side_effect = lambda state, limit: (
                ({"topic"}, True) if state == "merged" else (set(), False)
            )
        # Use execute_trim directly because the console refreshes after the
        # guarded operation even if the remote service is unavailable.
        from weedeat.trim import plan_trim, execute_trim
        plan = plan_trim(str(self.repo), 1)
        fail_open()
        with patch("weedeat.prune._run") as mutate:
            outcomes = execute_trim(str(self.repo), plan)
        mutate.assert_not_called()
        self.assertEqual([outcome[2] for outcome in outcomes], [False, False])

    def test_branch_batch_rechecks_local_state_with_constant_pr_queries(self):
        from weedeat.trim import plan_trim, execute_trim
        names = {f"batch-{i:02}" for i in range(30)}
        for name in sorted(names):
            git(self.repo, "branch", name)
        self.pr_heads.side_effect = lambda state, limit: (
            names if state == "merged" else set(), True
        )
        plan = plan_trim(str(self.repo), 1)
        self.assertEqual(len(plan.branches), 30)
        self.assertFalse(plan.worktrees)
        self.pr_heads.reset_mock()
        real_run = subprocess.run
        with patch("subprocess.run", wraps=real_run) as run, patch(
            "weedeat.prune._run", return_value=(True, "mocked branch removal")
        ) as mutate:
            outcomes = execute_trim(str(self.repo), plan)
        self.assertEqual(mutate.call_count, 30)
        self.assertTrue(all(outcome[2] for outcome in outcomes))
        self.assertEqual(self.pr_heads.call_count, 4)
        # One full phase survey (one ancestry query per ref), plus three
        # immediate local Git checks (tip, ancestry and worktree list) per branch.
        self.assertLess(run.call_count, 180)
        print(f"30 confirmed branches: {run.call_count} Git processes, {self.pr_heads.call_count} PR queries")

    def test_later_branch_ref_or_policy_changes_during_batch_are_kept(self):
        from weedeat.trim import plan_trim, execute_trim
        from weedeat.tags import set_tag
        names = {"alpha", "beta", "gamma"}
        for name in sorted(names):
            git(self.repo, "branch", name)
        self.pr_heads.side_effect = lambda state, limit: (
            names if state == "merged" else set(), True
        )
        plan = plan_trim(str(self.repo), 1)
        def mutate(root, *args):
            self.assertEqual(args, ("branch", "-D", "alpha"))
            set_tag(root, "branch", "beta", 0)
            return True, "mocked; policy changed"
        with patch("weedeat.prune._run", side_effect=mutate) as remove:
            outcomes = execute_trim(str(self.repo), plan)
        remove.assert_called_once()
        self.assertEqual([outcome[2] for outcome in outcomes], [True, False, False])
