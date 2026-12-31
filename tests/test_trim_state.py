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
        patcher.start()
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

    def test_clean_unchanged_attempts_normal_git_remove(self):
        mutate = self.conduct(lambda: None)
        mutate.assert_called_once_with(str(self.repo), "worktree", "remove", str(self.tree))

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
        mutate.assert_called_once_with(str(self.repo), "worktree", "remove", "--force", str(self.tree))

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
