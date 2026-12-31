"""Plan and execute explicitly confirmed numeric trim operations."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass

from weedeat.prune import prune_branch, prune_worktree
from weedeat.scan import run_survey
from weedeat.trim_state import branch_head, worktree_state


Outcome = tuple[str, str, bool, str]


@dataclass
class TrimPlan:
    threshold: int
    worktrees: list[tuple[dict, tuple]]
    branches: list[tuple[dict, bytes]]
    kept: list[Outcome]


def trim_candidates(result: dict, threshold: int) -> tuple[list[dict], list[dict]]:
    if threshold not in range(1, 5):
        raise ValueError("trim level must be between 1 and 4")

    def selected(row: dict) -> bool:
        return (
            not row.get("system_protected")
            and 1 <= row.get("level", 0) <= threshold
        )

    return (
        [row for row in result["worktrees"] if selected(row)],
        [row for row in result["branches"] if selected(row)],
    )


def plan_trim(root: str, threshold: int) -> TrimPlan:
    """Refresh before displaying a preview, recording only those candidates."""
    if threshold not in range(1, 5):
        raise ValueError("trim level must be between 1 and 4")
    worktrees, branches = trim_candidates(run_survey(root, no_fetch=True), threshold)
    plan = TrimPlan(threshold, [], [], [])
    blocked = set()
    for entry in worktrees:
        try:
            state = worktree_state(root, entry)
            plan.worktrees.append((deepcopy(entry), state))
        except (OSError, ValueError) as error:
            label = entry.get("branch") or entry["path"]
            reason = f": {error}" if isinstance(error, ValueError) else ""
            plan.kept.append(("worktree", label, False, "state could not be verified" + reason))
            if entry.get("branch"):
                blocked.add(entry["branch"])
    for entry in branches:
        branch = entry["branch"]
        try:
            if branch in blocked:
                raise ValueError("worktree could not be verified")
            plan.branches.append((deepcopy(entry), branch_head(root, branch)))
        except (OSError, ValueError):
            plan.kept.append(("branch", branch, False, "state could not be verified"))
    return plan


def _find(root: str, kind: str, key: str, value: str) -> dict:
    current = run_survey(root, no_fetch=True)
    matches = [row for row in current[kind] if row[key] == value]
    if len(matches) != 1:
        raise ValueError("confirmed candidate no longer exists")
    return matches[0]


def execute_trim(root: str, plan: TrimPlan) -> list[Outcome]:
    """Recheck each confirmed candidate; never add newly eligible entries."""
    outcomes: list[Outcome] = []
    worktree_success: dict[str, bool] = {}
    threshold = plan.threshold
    for confirmed, expected_state in plan.worktrees:
        label = confirmed.get("branch") or confirmed["path"]
        try:
            entry = _find(root, "worktrees", "path", confirmed["path"])
            if entry != confirmed or worktree_state(root, entry) != expected_state:
                raise ValueError("confirmation is stale")
        except (OSError, ValueError) as error:
            reason = f" ({error})" if isinstance(error, ValueError) else ""
            success, message = False, "worktree state changed or cannot be verified" + reason + "; preview again"
        else:
            success, message = prune_worktree(root, entry, threshold)
        outcomes.append(("worktree", label, success, message))
        if confirmed.get("branch"):
            worktree_success[confirmed["branch"]] = success

    for confirmed, expected_head in plan.branches:
        branch = confirmed["branch"]
        if branch in worktree_success and not worktree_success[branch]:
            outcomes.append((
                "branch", branch, False,
                "branch kept because its worktree was not removed",
            ))
            continue
        try:
            entry = _find(root, "branches", "branch", branch)
            if entry["checked_out"] or entry.get("system_protected") or (
                not 1 <= entry.get("level", 0) <= threshold
            ):
                raise ValueError("classification changed")
            if confirmed["checked_out"] and not worktree_success.get(branch):
                raise ValueError("confirmed worktree not removed")
            # Removing a dirty worktree can legitimately lower its branch level;
            # unrelated ref, PR, override and unpushed state must not change.
            if confirmed["checked_out"]:
                keys = ("tag", "merged", "open_pr", "unpushed")
                if any(entry.get(key) != confirmed.get(key) for key in keys):
                    raise ValueError("classification changed")
            elif entry != confirmed:
                raise ValueError("classification changed")
            if branch_head(root, branch) != expected_head:
                raise ValueError("branch tip changed")
        except (OSError, ValueError):
            outcomes.append(("branch", branch, False,
                "branch state or classification changed or cannot be verified; preview again"))
            continue
        success, message = prune_branch(root, entry, threshold)
        outcomes.append(("branch", branch, success, message))
    return outcomes
