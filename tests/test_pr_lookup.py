from __future__ import annotations

import contextlib
import io
import json
import runpy
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from weedeat.cli import main
from weedeat.trim import trim_candidates

REPORT_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "survey_worktrees.py"


class PrLookupSurveyTest(unittest.TestCase):
    """Exercise both read-only frontends without touching a real worktree."""

    def survey(self, failure: str | None, *, report=False):
        root = Path.cwd() / "fictional-survey-repo"
        checkout = root / "merged-tree"
        worktree = [
            f"worktree {root.as_posix()}\nHEAD abc\nbranch refs/heads/main",
            f"worktree {checkout.as_posix()}\nHEAD abc\nbranch refs/heads/merged-tree",
        ]
        branches = ["main", "merged-tree", "merged-branch", "open-branch", "stale"]
        queries = []

        def command(args, **_kwargs):
            if args[0] == "gh":
                state = args[args.index("--state") + 1]
                queries.append(state)
                if failure == "missing" or (failure == "missing-open" and state == "open"):
                    raise FileNotFoundError("gh executable not found")
                if failure == "permission":
                    raise PermissionError("gh executable cannot run")
                if failure == state:
                    return subprocess.CompletedProcess(args, 1, "", "lookup failed")
                heads = ["merged-tree", "merged-branch"] if state == "merged" else ["open-branch"]
                return subprocess.CompletedProcess(args, 0, "\n".join(heads), "")
            if args == ["git", "rev-parse", "--show-toplevel"]:
                stdout = root.as_posix()
            elif args[:3] == ["git", "worktree", "list"]:
                stdout = "\n\n".join(worktree)
            elif args[:2] == ["git", "for-each-ref"]:
                stdout = "\n".join(branches)
            elif args[:3] == ["git", "rev-list", "--count"]:
                stdout = "0"
            else:
                self.fail(f"Unexpected command: {args!r}")
            return subprocess.CompletedProcess(args, 0, stdout, "")

        output = io.StringIO()
        with patch("weedeat.scan.subprocess.run", side_effect=command), patch(
            "weedeat.scan.real_dirt", return_value=[]
        ), contextlib.redirect_stdout(output):
            if report:
                with patch("sys.argv", [str(REPORT_SCRIPT), "--no-fetch"]):
                    with self.assertRaises(SystemExit) as exit_info:
                        runpy.run_path(str(REPORT_SCRIPT), run_name="__main__")
                    self.assertEqual(exit_info.exception.code, 0)
            else:
                self.assertEqual(main(["scan", "--no-fetch"]), 0)

        return (output.getvalue() if report else json.loads(output.getvalue())), queries

    def assert_unknown(self, result):
        self.assertFalse(result["gh_available"])
        for row in result["branches"] + result["worktrees"]:
            if row["branch"] == "main":
                self.assertEqual(row["level"], 0)
                continue
            self.assertEqual(row["automatic_level"], 4, row)
            self.assertEqual(row["level"], 4, row)
            self.assertFalse(row["merged"])
            if "open_pr" in row:
                self.assertFalse(row["open_pr"])
            self.assertIn("not checked", row["reason"])
        self.assertEqual(trim_candidates(result, 3), ([], []))

    def test_missing_gh_yields_unknown_not_exception(self):
        result, queries = self.survey("missing")
        self.assertEqual(queries, ["merged"])
        self.assert_unknown(result)

    def test_unlaunchable_gh_yields_unknown(self):
        result, queries = self.survey("permission")
        self.assertEqual(queries, ["merged"])
        self.assert_unknown(result)

    def test_gh_vanishes_after_merged_lookup_yields_unknown(self):
        result, queries = self.survey("missing-open")
        self.assertEqual(queries, ["merged", "open"])
        self.assert_unknown(result)

    def test_failed_merged_lookup_yields_unknown(self):
        result, queries = self.survey("merged")
        self.assertEqual(queries, ["merged"])
        self.assert_unknown(result)

    def test_failed_open_lookup_discards_partial_merged_evidence(self):
        result, queries = self.survey("open")
        self.assertEqual(queries, ["merged", "open"])
        self.assert_unknown(result)

    def test_success_preserves_ordinary_levels(self):
        result, queries = self.survey(None)
        self.assertEqual(queries, ["merged", "open"])
        self.assertTrue(result["gh_available"])
        levels = {row["branch"]: row["level"] for row in result["branches"]}
        self.assertEqual(levels, {
            "main": 0, "merged-tree": 1, "merged-branch": 1,
            "open-branch": 4, "stale": 2,
        })

    def test_markdown_report_does_not_assert_pr_absence_when_unknown(self):
        report, _ = self.survey("open", report=True)
        self.assertIn("PR status could not be checked", report)
        self.assertNotIn("with no merged PR and no open PR", report)
        self.assertNotIn("merged, not checked out, nothing unpushed - deletable", report)


if __name__ == "__main__":
    unittest.main()
