"""Plan and execute explicitly confirmed numeric trim operations."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass

from weedeat import scan
from weedeat.prune import prune_branch, prune_worktree
from weedeat.trim_state import (
    branch_head, branch_unattached, policy_state, unpushed_matches, worktree_state,
)


Outcome = tuple[str, str, bool, str]


@dataclass
class TrimPlan:
    threshold: int
    worktrees: list[tuple[dict, tuple]]
    branches: list[tuple[dict, bytes]]
    kept: list[Outcome]
    policy: tuple = ()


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


def _phase_survey(root: str, policy: tuple) -> dict:
    """One global classification snapshot per phase, plus strict PR evidence."""
    if policy_state(root) != policy:
        raise ValueError("trim policy changed")
    current = scan.run_survey(root, no_fetch=True)
    # The legacy survey treats an unsuccessful open-PR lookup as an empty list.
    # Independently require BOTH queries and agreement before authorizing trim.
    # This is a constant number of queries per phase, never per candidate.
    merged, merged_ok = scan.gh_pr_heads("merged", 500)
    opened, open_ok = scan.gh_pr_heads("open", 300)
    if not (merged_ok and open_ok and current["gh_available"]):
        raise ValueError("cannot verify merged and open PR state")
    for row in current["branches"]:
        branch = row["branch"]
        if row["merged"] != (branch in merged) or row["open_pr"] != (branch in opened):
            raise ValueError("PR state changed during survey")
    for row in current["worktrees"]:
        if row["system_protected"]:
            continue
        branch = row["branch"]
        if row["merged"] != (branch in merged) or (
            row["reason"].startswith("branch has an open PR") != (branch in opened)
        ):
            raise ValueError("PR state changed during survey")
    if policy_state(root) != policy:
        raise ValueError("trim policy changed during survey")
    return current


def _branch_state(root: str, entry: dict) -> bytes:
    head = branch_head(root, entry["branch"])
    if not unpushed_matches(root, head, entry["unpushed"]):
        raise ValueError("branch unpushed state changed")
    return head


def plan_trim(root: str, threshold: int) -> TrimPlan:
    """Refresh before displaying a preview, recording only those candidates."""
    if threshold not in range(1, 5):
        raise ValueError("trim level must be between 1 and 4")
    policy = policy_state(root)
    worktrees, branches = trim_candidates(_phase_survey(root, policy), threshold)
    plan = TrimPlan(threshold, [], [], [], policy)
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
            plan.branches.append((deepcopy(entry), _branch_state(root, entry)))
        except (OSError, ValueError):
            plan.kept.append(("branch", branch, False, "state could not be verified"))
    if policy_state(root) != policy:
        raise ValueError("trim policy changed during preview")
    return plan


def _find(current: dict, kind: str, value: str) -> dict:
    if "error" in current:
        raise ValueError(current["error"])
    entry = current[kind].get(value)
    if entry is None:
        raise ValueError("confirmed candidate no longer exists")
    return entry


def _phase_or_empty(root: str, plan: TrimPlan) -> dict:
    try:
        survey = _phase_survey(root, plan.policy)
        current = {}
        for kind, key in (("worktrees", "path"), ("branches", "branch")):
            rows = {row[key]: row for row in survey[kind]}
            if len(rows) != len(survey[kind]):
                raise ValueError("duplicate candidate identity in survey")
            current[kind] = rows
        return current
    except (OSError, ValueError) as error:
        reason = str(error) if isinstance(error, ValueError) else "local or PR survey unavailable"
        return {"error": reason}


def execute_trim(root: str, plan: TrimPlan) -> list[Outcome]:
    """Recheck each confirmed candidate; never add newly eligible entries."""
    outcomes: list[Outcome] = []
    worktree_success: dict[str, bool] = {}
    threshold = plan.threshold
    current = _phase_or_empty(root, plan)
    for confirmed, expected_state in plan.worktrees:
        label = confirmed.get("branch") or confirmed["path"]
        try:
            entry = _find(current, "worktrees", confirmed["path"])
            if (entry != confirmed or worktree_state(root, entry) != expected_state
                or policy_state(root) != plan.policy):
                raise ValueError("confirmation is stale")
        except (OSError, ValueError) as error:
            reason = f" ({error})" if isinstance(error, ValueError) else ""
            success, message = False, "worktree state changed or cannot be verified" + reason + "; preview again"
        else:
            success, message = prune_worktree(root, entry, threshold)
        outcomes.append(("worktree", label, success, message))
        if confirmed.get("branch"):
            worktree_success[confirmed["branch"]] = success

    # Removing worktrees can change the branch classification. Refresh once,
    # then immediately check each confirmed branch's local state before deletion.
    if plan.worktrees and plan.branches:
        current = _phase_or_empty(root, plan)
    for confirmed, expected_head in plan.branches:
        branch = confirmed["branch"]
        if branch in worktree_success and not worktree_success[branch]:
            outcomes.append((
                "branch", branch, False,
                "branch kept because its worktree was not removed",
            ))
            continue
        try:
            entry = _find(current, "branches", branch)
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
            if (_branch_state(root, entry) != expected_head
                or not branch_unattached(root, branch)
                or policy_state(root) != plan.policy):
                raise ValueError("branch tip, checkout or policy changed")
        except (OSError, ValueError):
            outcomes.append(("branch", branch, False,
                "branch state or classification changed or cannot be verified; preview again"))
            continue
        success, message = prune_branch(root, entry, threshold)
        outcomes.append(("branch", branch, success, message))
    return outcomes
