from __future__ import annotations

import unittest
from unittest.mock import patch

from weedeat.trim import execute_trim, plan_trim, trim_candidates


def result() -> dict:
    return {
        "worktrees": [
            {"branch": "main", "path": "repo", "level": 0,
             "system_protected": True},
            {"branch": "safe", "path": "safe-tree", "level": 1,
             "system_protected": False},
            {"branch": "stale", "path": "stale-tree", "level": 2,
             "system_protected": False},
            {"branch": "hold", "path": "hold-tree", "level": 4,
             "system_protected": False},
        ],
        "branches": [
            {"branch": "main", "level": 0, "checked_out": True,
             "system_protected": True},
            {"branch": "safe", "level": 1, "checked_out": True,
             "system_protected": False},
            {"branch": "stale", "level": 2, "checked_out": True,
             "system_protected": False},
            {"branch": "orphan", "level": 2, "checked_out": False,
             "system_protected": False},
            {"branch": "hold", "level": 4, "checked_out": True,
             "system_protected": False},
        ],
    }


class TrimTest(unittest.TestCase):
    def test_threshold_selects_levels_one_through_n_and_never_zero(self) -> None:
        trees, branches = trim_candidates(result(), 2)
        self.assertEqual([row["branch"] for row in trees], ["safe", "stale"])
        self.assertEqual(
            [row["branch"] for row in branches], ["safe", "stale", "orphan"]
        )

    def test_threshold_must_be_between_one_and_four(self) -> None:
        for threshold in (0, 5):
            with self.subTest(threshold=threshold), self.assertRaises(ValueError):
                trim_candidates(result(), threshold)

    def mock(self, target, **kwargs):
        patcher = patch(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def setUp(self) -> None:
        self.survey = self.mock("weedeat.trim._phase_survey")
        self.state = self.mock("weedeat.trim.worktree_state", return_value=("state",))
        self.head = self.mock("weedeat.trim._branch_state", return_value=b"head")
        self.mock("weedeat.trim.policy_state", return_value=("policy",))
        self.mock("weedeat.trim.branch_unattached", return_value=True)
        self.remove_tree = self.mock("weedeat.trim.prune_worktree", return_value=(True, "tree removed"))
        self.remove_branch = self.mock("weedeat.trim.prune_branch", return_value=(True, "branch removed"))

    def plan(self, threshold=1):
        self.survey.return_value = result()
        return plan_trim("repo", threshold)

    def test_worktrees_are_removed_before_associated_branches(self) -> None:
        plan = self.plan()
        refreshed = result()
        for branch in refreshed["branches"]:
            branch["checked_out"] = False
        self.survey.side_effect = [result(), refreshed]
        calls = []
        self.remove_tree.side_effect = lambda root, row, threshold: (
            calls.append(("worktree", row["branch"])) or (True, "tree removed")
        )
        self.remove_branch.side_effect = lambda root, row, threshold: (
            calls.append(("branch", row["branch"])) or (True, "branch removed")
        )
        execute_trim("repo", plan)
        self.assertEqual(calls, [("worktree", "safe"), ("branch", "safe")])

    def test_failed_worktree_removal_protects_its_branch(self) -> None:
        plan = self.plan()
        self.remove_tree.return_value = (False, "tree failed")
        outcomes = execute_trim("repo", plan)
        self.remove_branch.assert_not_called()
        self.assertIn("branch kept because its worktree was not removed", outcomes[-1][3])

    def test_branch_is_kept_if_refresh_moves_it_outside_threshold(self) -> None:
        plan = self.plan()
        refreshed = result()
        safe = next(row for row in refreshed["branches"] if row["branch"] == "safe")
        safe["checked_out"] = False
        safe["level"] = 4
        self.survey.side_effect = [result(), refreshed]
        outcomes = execute_trim("repo", plan)
        self.remove_branch.assert_not_called()
        self.assertIn("classification changed", outcomes[-1][3])

    def test_changed_tree_keeps_branch_even_if_still_eligible(self) -> None:
        plan = self.plan()
        self.state.return_value = ("changed",)
        outcomes = execute_trim("repo", plan)
        self.remove_tree.assert_not_called()
        self.remove_branch.assert_not_called()
        self.assertEqual([outcome[2] for outcome in outcomes], [False, False])

    def test_unknown_preview_state_excludes_tree_and_branch(self) -> None:
        self.state.side_effect = OSError("unreadable")
        plan = self.plan()
        self.assertFalse(plan.worktrees)
        self.assertFalse(plan.branches)
        self.assertEqual(len(plan.kept), 2)

    def test_branch_ref_moved_after_confirmation(self) -> None:
        plan = self.plan()
        refreshed = result()
        refreshed["branches"][1]["checked_out"] = False
        self.survey.side_effect = [result(), refreshed]
        self.head.return_value = b"new head"
        outcomes = execute_trim("repo", plan)
        self.remove_branch.assert_not_called()
        self.assertFalse(outcomes[-1][2])

    def test_new_candidate_is_not_part_of_confirmed_plan(self) -> None:
        plan = self.plan()
        refreshed = result()
        refreshed["worktrees"][2]["level"] = 1
        refreshed["branches"][1]["checked_out"] = False
        refreshed["branches"][2]["level"] = 1
        self.survey.return_value = refreshed
        outcomes = execute_trim("repo", plan)
        self.assertEqual([outcome[1] for outcome in outcomes], ["safe", "safe"])


if __name__ == "__main__":
    unittest.main()
