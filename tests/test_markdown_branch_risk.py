from __future__ import annotations

import contextlib
import io
import runpy
import unittest
from pathlib import Path
from unittest.mock import patch

from weedeat.scan import apply_tag, classify_branch

REPORT_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "survey_worktrees.py"


class MarkdownBranchRiskTest(unittest.TestCase):
    def report(self, cases):
        root = str(Path.cwd() / "fictional-survey-repo")
        rows = []
        for case in cases:
            branch, merged, opened, unpushed, protected, tag = case
            row = classify_branch(
                branch, merged={branch} if merged else set(),
                open_heads={branch} if opened else set(), have_gh=True,
                unpushed=unpushed, protected={branch} if protected else set(),
                worktree=None,
            )
            if tag is not None:
                row = apply_tag(row, {"branches": {branch: tag}}, root)
            rows.append(row)
        result = {"worktrees": [], "orphan_dirs": [], "branches": rows,
                  "gh_available": True, "configured": True}
        out = io.StringIO()
        with patch("weedeat.scan.run_survey", return_value=result), patch(
            "weedeat.scan.repo_root", return_value=root
        ), patch("weedeat.scan.git", return_value="\n".join(r["branch"] for r in rows)), patch(
            "sys.argv", [str(REPORT_SCRIPT), "--no-fetch"]
        ), contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit) as exit_info:
                runpy.run_path(str(REPORT_SCRIPT), run_name="__main__")
            self.assertEqual(exit_info.exception.code, 0)
        return out.getvalue(), rows

    def test_reused_open_pr_not_deletable(self):
        out, rows = self.report([("reused", True, True, 0, False, None)])
        self.assertEqual(rows[0]["level"], 4)
        self.assertIn("0 merged, not checked out, nothing unpushed - deletable", out)

    def test_only_evidence_safe_and_effective_safe_are_counted(self):
        out, rows = self.report([
            ("safe", True, False, 0, False, None),
            ("protected", True, False, 0, True, 1),
            ("manual-hold", True, False, 0, False, 4),
            ("manual-safe-open", True, True, 0, False, 1),
            ("manual-safe-unpushed", True, False, 1, False, 1),
            ("stale", False, False, 0, False, None),
        ])
        self.assertEqual([r["level"] for r in rows], [1, 0, 4, 1, 1, 2])
        self.assertIn("1 merged, not checked out, nothing unpushed - deletable", out)
        self.assertIn("`stale`", out)
