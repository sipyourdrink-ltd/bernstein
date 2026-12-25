"""Approval gates: configurable review step between janitor verification and merge.

Three modes:
  auto    - merge immediately after janitor passes (default, headless-friendly).
  review  - write a pending approval file, block until the user writes a decision
             file via ``bernstein approve <task_id>`` or ``bernstein reject <task_id>``.
  pr      - push the agent branch and create a GitHub PR; skip local merge.

Because the orchestrator runs as a background subprocess (stdout redirected to
log file), interactive terminal prompts are not viable. Instead, ``review`` mode
uses a file-based handshake:

  .sdd/runtime/pending_approvals/<task_id>.json   ← written by orchestrator
  .sdd/runtime/approvals/<task_id>.approved       ← written by ``bernstein approve``
  .sdd/runtime/approvals/<task_id>.rejected       ← written by ``bernstein reject``

The pending file carries a fresh request nonce. A decision file is honoured
only when it is an authentic decision record for this task and this request
(:mod:`bernstein.core.security.approval_decision`); anything else in a
decision slot rejects the work with ``decision_source="unverified-file"``.
Every file-based resolution is recorded as an ``approval_resolved`` audit
event naming the decision path and principal.
"""

from __future__ import annotations

import json
import logging
import time
import traceback
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from typing import TYPE_CHECKING, Any

from bernstein.core.defaults import APPROVAL
from bernstein.core.git.agent_worktree import agent_git
from bernstein.core.identity.grants import GrantLedger, install_grant_signer
from bernstein.core.security.approval_decision import DecisionCheck, inspect_decisions, new_request_nonce
from bernstein.core.security.audit import load_or_create_audit_key

if TYPE_CHECKING:
    from pathlib import Path

    from bernstein.core.models import Task

logger = logging.getLogger(__name__)

#: Name of this gate on its audit events.
_GATE_NAME = "post-completion-review"

_DEFAULT_POLL_INTERVAL_S = APPROVAL.poll_interval_s
_DEFAULT_MAX_WAIT_S = APPROVAL.max_wait_s


class ApprovalMode(StrEnum):
    """How the orchestrator handles work after janitor verification."""

    AUTO = "auto"
    REVIEW = "review"
    PR = "pr"


@dataclass
class ApprovalResult:
    """Decision returned by :class:`ApprovalGate.evaluate`.

    Attributes:
        approved: True if the work should be merged directly.
        rejected: True if the work was rejected (no merge, no PR).
        pr_url: Non-empty when a PR was created; implies approved=False, rejected=False.
        resolution: How the decision was reached -- ``"decided"`` when a person
            (or a decision file) resolved the gate, ``"timed_out"`` when the wait
            expired without one. A reader of the trail can tell an expiry from a
            real decision even when ``approved``/``rejected`` look identical.
    """

    approved: bool
    rejected: bool = False
    pr_url: str = ""
    resolution: str = "decided"


# ---------------------------------------------------------------------------
# File-based polling helper (production default; injectable for testing)
# ---------------------------------------------------------------------------


def _poll_decision_record(
    task_id: str,
    approved_path: Path,
    rejected_path: Path,
    *,
    expected_nonce: str,
    poll_interval_s: float = _DEFAULT_POLL_INTERVAL_S,
    max_wait_s: float = _DEFAULT_MAX_WAIT_S,
) -> DecisionCheck | None:
    """Poll the decision slots; return the first decision found, or ``None`` on expiry.

    The returned check is either a verified record answering this request or
    an unverified slot (which the caller resolves as a rejection).
    """
    deadline = time.monotonic() + max_wait_s
    while time.monotonic() < deadline:
        check = inspect_decisions(approved_path, rejected_path, task_id=task_id, expected_nonce=expected_nonce)
        if check is not None:
            if check.verified:
                logger.info("Approval gate: task %s %s via %s decision record", task_id, check.outcome, check.source)
            else:
                logger.warning(
                    "Approval gate: task %s decision file %s is not an authentic decision record (%s) - rejecting",
                    task_id,
                    check.path.name,
                    check.failure,
                )
            return check
        time.sleep(poll_interval_s)

    logger.warning(
        "Approval gate: task %s timed out after %.0fs with no decision - failing closed",
        task_id,
        max_wait_s,
    )
    return None


def _default_poll_decision(
    task_id: str,
    approvals_dir: Path,
    *,
    expected_nonce: str,
    poll_interval_s: float = _DEFAULT_POLL_INTERVAL_S,
    max_wait_s: float = _DEFAULT_MAX_WAIT_S,
) -> str:
    """Poll for a decision record and return the raw outcome.

    Reads ``<approvals_dir>/<task_id>.approved`` or
    ``<approvals_dir>/<task_id>.rejected`` until one appears or the wait
    expires. Only an authentic decision record bound to *expected_nonce*
    yields its outcome; any other file in a decision slot yields
    ``"rejected"``.

    This helper reports what happened, not what to do about it: a wait that
    expires with no decision file returns ``"timed_out"``, and the caller
    (:meth:`ApprovalGate._review`) decides whether an expiry fails closed
    (the default) or is treated as an opt-in approval. It never returns
    ``"approved"`` on its own for a review nobody performed.

    Args:
        task_id: Task ID to poll for.
        approvals_dir: Directory where decision files are written.
        expected_nonce: Nonce of the open review request.
        poll_interval_s: Seconds between file-existence checks.
        max_wait_s: Maximum seconds to wait for a decision file.

    Returns:
        ``"approved"``, ``"rejected"``, or ``"timed_out"``.
    """
    from bernstein.core.orchestration.approval_gate import approval_path_in

    # The same single implementation every other approvals sink resolves to,
    # in the variant that takes the directory rather than a project root.
    check = _poll_decision_record(
        task_id,
        approval_path_in(approvals_dir, task_id, ".approved"),
        approval_path_in(approvals_dir, task_id, ".rejected"),
        expected_nonce=expected_nonce,
        poll_interval_s=poll_interval_s,
        max_wait_s=max_wait_s,
    )
    return "timed_out" if check is None else check.outcome


# ---------------------------------------------------------------------------
# ApprovalGate
# ---------------------------------------------------------------------------

_PollDecisionFn = Callable[..., str]
_PushBranchFn = Callable[..., Any]
_CreatePrFn = Callable[..., Any]


def _has_no_diff(worktree_path: Path, base_branch: str) -> bool:
    """Return True if the worktree has no diff vs the base branch."""
    import subprocess

    try:
        git_args, git_env = agent_git(["diff", "--quiet", f"{base_branch}...HEAD"], worktree_path)
        result = subprocess.run(
            ["git", *git_args],
            cwd=str(worktree_path),
            capture_output=True,
            timeout=10,
            **git_env,
        )
        return result.returncode == 0
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return False


def _push_with_retry(push_fn: _PushBranchFn, worktree_path: Path, pr_branch: str, task_id: str) -> bool:
    """Push to remote with one retry on failure. Returns True on success."""
    push_result = push_fn(worktree_path, pr_branch)
    if getattr(push_result, "ok", True):
        return True

    stderr = getattr(push_result, "stderr", "")
    logger.warning("Approval gate: push failed for task %s, retrying: %s", task_id, stderr)
    import time as _time

    _time.sleep(2)
    push_result = push_fn(worktree_path, pr_branch)
    if not getattr(push_result, "ok", True):
        logger.error("Approval gate: push failed on retry for task %s", task_id)
        return False
    return True


def _try_enable_auto_merge(workdir: Path, pr_url: str) -> None:
    """Attempt to enable auto-merge on a PR, logging the outcome."""
    from bernstein.core.git_ops import enable_pr_auto_merge

    auto_result = enable_pr_auto_merge(workdir, pr_url)
    if auto_result.ok:
        logger.info("Approval gate: auto-merge enabled for PR %s", pr_url)
    else:
        logger.warning(
            "Approval gate: failed to enable auto-merge for PR %s: %s",
            pr_url,
            auto_result.stderr,
        )


class ApprovalGate:
    """Gate that decides whether a verified task's work should be merged.

    Args:
        mode: Approval mode (auto / review / pr).
        workdir: Repository root (used to locate .sdd/ state dirs).
        auto_merge: When True and a PR is created, enable auto-merge via ``gh pr merge --auto``.
        pr_labels: GitHub labels to apply to created PRs.
        _poll_decision: Injectable polling function for testing.  Signature:
            ``(task_id: str, approvals_dir: Path) -> str``. When omitted the
            gate polls the decision slots itself and verifies the records.
        _push_branch_fn: Injectable push function for testing.
        _create_pr_fn: Injectable PR-creation function for testing.
        _poll_interval_s: Poll interval for the built-in file poller (tests).
    """

    def __init__(
        self,
        mode: ApprovalMode | str,
        workdir: Path,
        auto_merge: bool = True,
        pr_labels: list[str] | None = None,
        _poll_decision: _PollDecisionFn | None = None,
        _push_branch_fn: _PushBranchFn | None = None,
        _create_pr_fn: _CreatePrFn | None = None,
        _poll_interval_s: float | None = None,
    ) -> None:
        self._mode = mode if isinstance(mode, ApprovalMode) else ApprovalMode(mode)
        self._workdir = workdir
        self._auto_merge = auto_merge
        self._pr_labels: list[str] = pr_labels if pr_labels is not None else ["bernstein", "auto-generated"]

        # ``None`` means the built-in file poller, which verifies decision
        # records against the open request; an injected poller (tests) only
        # reports an outcome string.
        self._poll_decision: _PollDecisionFn | None = _poll_decision
        self._poll_interval_s = _poll_interval_s if _poll_interval_s is not None else _DEFAULT_POLL_INTERVAL_S
        self._push_branch_fn = _push_branch_fn
        self._create_pr_fn = _create_pr_fn

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def mode(self) -> ApprovalMode:
        """The mode used when a call does not override it."""
        return self._mode

    def evaluate(
        self,
        task: Task,
        *,
        session_id: str,
        diff: str = "",
        test_summary: str = "",
        prompt: str = "",
        override_mode: ApprovalMode | None = None,
        timeout_s: float | None = None,
        approve_on_timeout: bool = False,
        bypass_enabled: bool = False,
    ) -> ApprovalResult:
        """Evaluate the approval gate for a verified task.

        For ``auto``: immediately returns an approved result.
        For ``review``: writes a pending-approval file and blocks until the user
            signals a decision via a file.
        For ``pr``: immediately returns a non-approved, non-rejected result
            (caller should call :meth:`create_pr` separately).

        FAIL-CLOSED: any unexpected exception raised while resolving the
        decision (including inside ``_review``) is caught here, logged at
        ERROR with the full traceback and the inputs under evaluation, and
        turned into a REJECTED result. Callers must never see an exception
        escape this method and must never treat "gate raised" as "gate
        approved" -- see house lesson on ApprovalGate fail-open drift.

        Args:
            task: The completed task to review.
            session_id: Agent session ID (used for logging).
            diff: Optional unified diff string to include in the pending file.
            test_summary: Optional one-line test-results summary.
            prompt: Optional line that tells the person why they are asked.
            override_mode: Optional mode to override the global configuration.
            timeout_s: Optional overriding timeout for review mode.
            approve_on_timeout: Named opt-out of the fail-closed default. When
                True, a review that expires with no decision resolves to
                approved instead of rejected; the returned result still records
                ``resolution="timed_out"`` so the trail shows the approval was
                never actually granted by a person.
            bypass_enabled: When True, bypass approval and return approved=True.

        Returns:
            :class:`ApprovalResult` describing the decision.
        """
        try:
            if bypass_enabled:
                logger.info(
                    "Approval gate decision: task=%s session=%s decision=approved reason=bypass_enabled",
                    task.id,
                    session_id,
                )
                return ApprovalResult(approved=True)

            mode = override_mode if override_mode is not None else self._mode
            if mode == ApprovalMode.AUTO:
                logger.info(
                    "Approval gate decision: task=%s session=%s decision=approved reason=mode_auto",
                    task.id,
                    session_id,
                )
                return ApprovalResult(approved=True)

            if mode == ApprovalMode.PR:
                logger.info(
                    "Approval gate decision: task=%s session=%s decision=pending_pr reason=mode_pr",
                    task.id,
                    session_id,
                )
                return ApprovalResult(approved=False, rejected=False)

            # REVIEW mode
            result = self._review(
                task,
                session_id=session_id,
                diff=diff,
                test_summary=test_summary,
                prompt=prompt,
                timeout_s=timeout_s,
                approve_on_timeout=approve_on_timeout,
            )
            logger.info(
                "Approval gate decision: task=%s session=%s decision=%s reason=review_mode_%s",
                task.id,
                session_id,
                "rejected" if result.rejected else "approved",
                "timeout" if result.resolution == "timed_out" else "poll",
            )
            return result
        except Exception:
            logger.error(
                "Approval gate evaluate() raised -- FAIL-CLOSED to rejected (not auto-merge). "
                "task=%s session=%s override_mode=%s timeout_s=%s bypass_enabled=%s diff_len=%d "
                "test_summary=%r\n%s",
                task.id,
                session_id,
                override_mode,
                timeout_s,
                bypass_enabled,
                len(diff),
                test_summary,
                traceback.format_exc(),
            )
            return ApprovalResult(approved=False, rejected=True)

    def create_pr(
        self,
        task: Task,
        *,
        worktree_path: Path,
        session_id: str = "",
        base_branch: str = "main",
        labels: list[str] | None = None,
        _role: str = "",
        model: str = "",
        cost_usd: float = 0.0,
        test_summary: str = "",
        commit: str = "",
        also: list[Task] | None = None,
        other_task_ids: list[str] | None = None,
    ) -> str:
        """Push the agent branch and open a GitHub PR.

        Pushes the current HEAD of the worktree to ``bernstein/task-{task.id}``
        on the remote (using a refspec so the local branch name is irrelevant),
        then creates a PR with a structured body including task metadata, cost,
        test results, and the agent role/model.

        NOTE ON PARAMETER NAMES: ``session_id``/``model``/``cost_usd`` are the
        public keyword names accepted for logging/metadata parity with other
        gate call sites; ``_role`` is underscore-prefixed by convention because
        it is "part of the interface" but not required for PR construction
        itself. Do NOT rename the public names without updating every caller --
        a prior signature drift where this method briefly accepted
        ``_session_id``/``_model``/``_cost_usd`` broke pre-existing callers and
        tests that pass ``session_id``/``model``/``cost_usd`` with
        ``TypeError: create_pr() got an unexpected keyword argument
        'session_id'``. This method fail-closes internally (below) so that even
        a *future* drift cannot escape as a bypass.

        Args:
            task: The task whose work should become a PR.
            worktree_path: Path to the agent's git worktree.
            session_id: Agent session ID (part of interface).
            base_branch: Target branch for the PR.
            labels: GitHub labels to attach (defaults to ["bernstein", "auto-generated"]).
            _role: Agent role (part of interface).
            model: Model name (part of interface).
            cost_usd: Cost in USD (part of interface).
            test_summary: One-line test result summary (e.g. ``"12 passed, 0 failed"``).
            commit: The commit to publish. Without one, the worktree's HEAD.
            also: Further tasks whose work is on the same branch. With any,
                the body lists every task the pull request is for.
            other_task_ids: Tasks of the same agent that the pull request is
                not for. The body names them, as the branch may hold commits
                for them.

        Returns:
            PR URL on success, empty string on failure (failure -- including
            an internal exception -- must NEVER be treated by the caller as
            "approved"; it means no PR exists and merge must stay skipped).
        """
        try:
            return self._create_pr_inner(
                task,
                worktree_path=worktree_path,
                session_id=session_id,
                base_branch=base_branch,
                labels=labels,
                role=_role,
                model=model,
                cost_usd=cost_usd,
                test_summary=test_summary,
                commit=commit,
                also=also,
                other_task_ids=other_task_ids,
            )
        except Exception:
            logger.error(
                "Approval gate create_pr() raised -- FAIL-CLOSED, returning no PR (caller must NOT "
                "treat this as approved/auto-merge). task=%s session=%s role=%s model=%s cost_usd=%s "
                "base_branch=%s worktree_path=%s\n%s",
                task.id,
                session_id,
                _role,
                model,
                cost_usd,
                base_branch,
                worktree_path,
                traceback.format_exc(),
            )
            return ""

    def _create_pr_inner(
        self,
        task: Task,
        *,
        worktree_path: Path,
        session_id: str,
        base_branch: str,
        labels: list[str] | None,
        role: str,
        model: str,
        cost_usd: float,
        test_summary: str,
        commit: str = "",
        also: list[Task] | None = None,
        other_task_ids: list[str] | None = None,
    ) -> str:
        """Do the actual push+PR-creation work. Exceptions propagate to create_pr()."""
        _ = session_id  # Part of interface (logging/metadata parity)
        _ = role  # Part of interface
        _ = model  # Part of interface
        _ = cost_usd  # Part of interface
        from bernstein.core.git_ops import PullRequestResult, create_github_pr, push_head_as

        effective_labels = labels if labels is not None else self._pr_labels
        pr_branch = f"bernstein/task-{task.id}"

        # Use push_head_as so the local branch name (agent/{session_id}) does
        # not matter - we publish the worktree HEAD as bernstein/task-{id}.
        push_fn: _PushBranchFn = self._push_branch_fn or partial(push_head_as, commit=commit or "HEAD")
        create_fn = self._create_pr_fn or create_github_pr

        if _has_no_diff(worktree_path, base_branch):
            logger.info(
                "Approval gate decision: task=%s decision=no_pr reason=no_diff_vs_%s",
                task.id,
                base_branch,
            )
            return ""

        if not _push_with_retry(push_fn, worktree_path, pr_branch, task.id):
            logger.info(
                "Approval gate decision: task=%s decision=no_pr reason=push_failed",
                task.id,
            )
            return ""

        diff_stats = self._get_diff_stats(worktree_path, base_branch)

        pr_result: PullRequestResult = create_fn(
            cwd=self._workdir,
            title=task.title,
            body=self._pr_body(
                task,
                test_summary=test_summary,
                diff_stats=diff_stats,
                also=also,
                other_task_ids=other_task_ids,
            ),
            head=pr_branch,
            base=base_branch,
            labels=effective_labels,
        )
        if not pr_result.success:
            logger.warning(
                "Approval gate decision: task=%s decision=no_pr reason=pr_create_failed error=%s",
                task.id,
                pr_result.error,
            )
            return ""

        logger.info(
            "Approval gate decision: task=%s decision=pr_created pr_url=%s",
            task.id,
            pr_result.pr_url,
        )
        if self._auto_merge and pr_result.pr_url:
            _try_enable_auto_merge(self._workdir, pr_result.pr_url)
        return pr_result.pr_url

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _review(
        self,
        task: Task,
        *,
        session_id: str,
        diff: str,
        test_summary: str,
        prompt: str = "",
        timeout_s: float | None = None,
        approve_on_timeout: bool = False,
    ) -> ApprovalResult:
        """Write pending file, block on poll, return decision.

        A poll that expires with no decision fails closed: the task is
        rejected and the result records ``resolution="timed_out"`` so an
        expiry is never mistaken for a review someone performed. Passing
        ``approve_on_timeout=True`` is the one way to make an expiry resolve
        to approved, and it still leaves ``resolution="timed_out"`` on the
        record.

        The chain-anchored grant ledger records what actually happened: a
        refusal when the task is rejected (explicit rejection or fail-closed
        timeout), and an approval attributed to the timeout policy when
        ``approve_on_timeout`` lets an expired review proceed. Either way the
        outcome is an auditable event rather than just an in-process callback.
        """
        from bernstein.core.orchestration.approval_gate import (
            approval_path_in,
            emit_approval_audit,
            resolution_details,
            settle_prior_decisions,
        )

        pending_dir = self._workdir / ".sdd" / "runtime" / "pending_approvals"
        approvals_dir = self._workdir / ".sdd" / "runtime" / "approvals"
        pending_dir.mkdir(parents=True, exist_ok=True)
        approvals_dir.mkdir(parents=True, exist_ok=True)
        approved_path = approval_path_in(approvals_dir, task.id, ".approved")
        rejected_path = approval_path_in(approvals_dir, task.id, ".rejected")

        # Slots still holding a decision from an earlier request (for example
        # the pre-spawn approval of this task) are superseded; anything else
        # fails this review closed.
        prior_unverified = settle_prior_decisions(approved_path, rejected_path, task_id=task.id, gate=_GATE_NAME)

        nonce = new_request_nonce()
        pending_file = approval_path_in(pending_dir, task.id, ".json")
        payload: dict[str, str] = {
            "task_id": task.id,
            "task_title": task.title,
            "session_id": session_id,
            "diff": diff,
            "test_summary": test_summary,
            "nonce": nonce,
        }
        if prompt:
            payload["prompt"] = prompt
        pending_file.write_text(json.dumps(payload, indent=2))
        logger.info(
            "Approval gate: task %s pending review - run `bernstein approve %s` or `bernstein reject %s`",
            task.id,
            task.id,
            task.id,
        )

        max_wait_s = timeout_s if timeout_s is not None else _DEFAULT_MAX_WAIT_S
        check: DecisionCheck | None = None
        file_based = self._poll_decision is None
        if prior_unverified is not None:
            check = prior_unverified
            decision: str = check.outcome
        elif self._poll_decision is None:
            check = _poll_decision_record(
                task.id,
                approved_path,
                rejected_path,
                expected_nonce=nonce,
                poll_interval_s=self._poll_interval_s,
                max_wait_s=max_wait_s,
            )
            decision = "timed_out" if check is None else check.outcome
        else:
            kwargs: dict[str, Any] = {}
            if timeout_s is not None:
                kwargs["max_wait_s"] = timeout_s
            decision = self._poll_decision(task.id, approvals_dir, **kwargs)
        if file_based:
            # The request is over: an answer given from now on would change nothing.
            # Windows cannot remove a file that someone is reading.
            with suppress(OSError):
                pending_file.unlink()

        if check is not None:
            emit_approval_audit(
                None,
                event_type="approval_resolved",
                task_id=task.id,
                details={**resolution_details(check, gate=_GATE_NAME, request_nonce=nonce), "session_id": session_id},
            )
            if not check.verified:
                self._record_approval_refusal(
                    task_id=task.id,
                    session_id=session_id,
                    reason="unverified_decision_file",
                    detail=f"Decision file {check.path.name} is not an authentic decision record ({check.failure})",
                )
                return ApprovalResult(approved=False, rejected=True)
        elif file_based and decision == "timed_out":
            emit_approval_audit(
                None,
                event_type="approval_resolved",
                task_id=task.id,
                details={
                    "outcome": "timeout",
                    "decision_source": "timeout-default",
                    "applied_outcome": "approved" if approve_on_timeout else "rejected",
                    "gate": _GATE_NAME,
                    "request_nonce": nonce,
                    "session_id": session_id,
                },
            )

        if decision == "timed_out":
            detail = f"Approval gate timed out after {timeout_s or _DEFAULT_MAX_WAIT_S:.0f}s with no decision"
            if approve_on_timeout:
                # The ledger must say what actually happened: the task proceeds,
                # so record an approval attributed to the timeout policy (not a
                # refusal, and not a grant by a person).
                self._record_timeout_policy_approval(
                    task_id=task.id,
                    session_id=session_id,
                    detail=detail,
                )
                logger.warning(
                    "Approval gate: task %s expired with no decision - resolving to approved "
                    "(approve_on_timeout opt-in); recorded as timed_out, not a granted approval",
                    task.id,
                )
                return ApprovalResult(approved=True, resolution="timed_out")
            # Record a chain-anchored refusal for the missing approval
            self._record_approval_refusal(
                task_id=task.id,
                session_id=session_id,
                reason="approval_timeout",
                detail=detail,
            )
            logger.warning(
                "Approval gate: task %s expired with no decision - failing closed to rejected",
                task.id,
            )
            return ApprovalResult(approved=False, rejected=True, resolution="timed_out")
        if decision == "rejected":
            # Record explicit rejection as chain-anchored refusal
            self._record_approval_refusal(
                task_id=task.id,
                session_id=session_id,
                reason="explicit_rejection",
                detail="Approval explicitly rejected via decision file",
            )
            return ApprovalResult(approved=False, rejected=True)
        return ApprovalResult(approved=True)

    def _approval_ledger(self) -> GrantLedger:
        """Open the grant ledger with the install-anchored signer."""
        return GrantLedger(
            root=self._workdir / ".sdd" / "audit",
            key=load_or_create_audit_key(),
            signer=install_grant_signer(issuer="approval-gate"),
        )

    def _record_timeout_policy_approval(
        self,
        *,
        task_id: str,
        session_id: str,
        detail: str,
    ) -> None:
        """Record that ``approve_on_timeout`` approved a task nobody decided on.

        The record is a ``grant_issued`` entry whose signed reason names the
        timeout policy, so the chain shows the task proceeded and that no person
        granted it. Best-effort, like :meth:`_record_approval_refusal`.
        """
        try:
            self._approval_ledger().issue_grant(
                run_id=f"approval-{task_id}",
                task_id=task_id,
                secret_name=f"approval:{session_id}",
                audience="approval-gate",
                grant_id=task_id,
                reason=f"approved_by_timeout_policy: {detail}",
            )
            logger.info(
                "Approval gate: recorded chain-anchored timeout-policy approval for task %s",
                task_id,
            )
        except Exception as exc:
            logger.error(
                "Approval gate: failed to record timeout-policy approval for task %s: %s",
                task_id,
                exc,
            )

    def _record_approval_refusal(
        self,
        *,
        task_id: str,
        session_id: str,
        reason: str,
        detail: str,
    ) -> None:
        """Record an approval refusal as a chain-anchored event.

        This ensures that refusals (whether from timeout or explicit rejection)
        are recorded in the tamper-evident audit chain, making them independently
        verifiable rather than just an in-process callback.

        Args:
            task_id: The task that was refused
            session_id: The agent session that produced the work
            reason: Short reason code (e.g., "approval_timeout", "explicit_rejection")
            detail: Human-readable detail about the refusal
        """
        try:
            # Use a deterministic run_id based on the task for the grant ledger
            run_id = f"approval-{task_id}"

            # Get or create the grant ledger with install-anchored signer
            ledger = self._approval_ledger()

            # Record the refusal - we use the grant_refused kind since it's
            # the appropriate chain-anchored refusal record
            ledger.record_refusal(
                run_id=run_id,
                task_id=task_id,
                secret_name=f"approval:{session_id}",
                reason=f"{reason}: {detail}",
                grant_id=task_id,
                audience="approval-gate",
            )
            logger.info(
                "Approval gate: recorded chain-anchored refusal for task %s (reason: %s)",
                task_id,
                reason,
            )
        except Exception as exc:
            # Log but don't fail - the refusal recording is best-effort
            # The approval decision itself is already made
            logger.error(
                "Approval gate: failed to record chain-anchored refusal for task %s: %s",
                task_id,
                exc,
            )

    def _get_diff_stats(self, worktree_path: Path, base_branch: str) -> dict[str, Any]:
        """Get diff statistics for the PR body.

        Returns:
            Dict with 'files', 'insertions', 'deletions', 'file_list' keys.
        """
        stats: dict[str, Any] = {"files": 0, "insertions": 0, "deletions": 0, "file_list": []}

        try:
            stats["file_list"] = self._get_diff_file_list(worktree_path, base_branch)
            self._fill_shortstat(stats, worktree_path, base_branch)
        except Exception as exc:
            logger.debug("Failed to get diff stats: %s", exc)

        return stats

    @staticmethod
    def _get_diff_file_list(worktree_path: Path, base_branch: str) -> list[str]:
        """Extract the list of changed filenames from git diff --stat."""
        import subprocess

        git_args, git_env = agent_git(["diff", "--stat", f"{base_branch}...HEAD"], worktree_path)
        result = subprocess.run(
            ["git", *git_args],
            cwd=str(worktree_path),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            **git_env,
        )
        files: list[str] = []
        if result.returncode == 0 and result.stdout.strip():
            lines = result.stdout.strip().split("\n")
            for line in lines[:-1]:
                if "|" in line:
                    filename = line.split("|")[0].strip()
                    if filename:
                        files.append(filename)
        return files

    @staticmethod
    def _fill_shortstat(stats: dict[str, Any], worktree_path: Path, base_branch: str) -> None:
        """Parse git diff --shortstat and fill numeric stats."""
        import re
        import subprocess

        git_args, git_env = agent_git(["diff", "--shortstat", f"{base_branch}...HEAD"], worktree_path)
        result = subprocess.run(
            ["git", *git_args],
            cwd=str(worktree_path),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            **git_env,
        )
        if result.returncode != 0 or not result.stdout.strip():
            return
        text = result.stdout.strip()
        if m := re.search(r"(\d+) files? changed", text):
            stats["files"] = int(m.group(1))
        if m := re.search(r"(\d+) insertions?", text):
            stats["insertions"] = int(m.group(1))
        if m := re.search(r"(\d+) deletions?", text):
            stats["deletions"] = int(m.group(1))

    def _pr_body(
        self,
        task: Task,
        *,
        test_summary: str = "",
        diff_stats: dict[str, Any] | None = None,
        also: list[Task] | None = None,
        other_task_ids: list[str] | None = None,
    ) -> str:
        """Build a clean PR body with Summary and Changes sections."""
        lines = ["## Summary", ""]

        # Add task description as the summary
        if task.description:
            lines.append(task.description)
        else:
            lines.append(task.title)
        lines.append("")

        if also:
            lines.extend(("## Tasks", ""))
            lines.extend(f"- `{t.id}`: {t.title}" for t in (task, *also))
            lines.append("")

        if other_task_ids:
            named = ", ".join(f"`{task_id}`" for task_id in other_task_ids)
            lines.append(f"The same agent also had {named}. This branch may hold unfinished commits for that work.")
            lines.append("")

        # Changes section with file stats
        if diff_stats and diff_stats.get("files", 0) > 0:
            lines.extend(
                (
                    "## Changes",
                    "",
                    f"**{diff_stats['files']}** files changed, "
                    f"**+{diff_stats['insertions']}** insertions, "
                    f"**-{diff_stats['deletions']}** deletions",
                    "",
                )
            )

            # List changed files (limit to 15)
            file_list = diff_stats.get("file_list", [])
            if file_list:
                lines.extend(("<details>", "<summary>Files changed</summary>", ""))
                for f in file_list[:15]:
                    lines.append(f"- `{f}`")
                if len(file_list) > 15:
                    lines.append(f"- ... and {len(file_list) - 15} more")
                lines.extend(("", "</details>", ""))

        # Test results if available
        if test_summary:
            lines.extend(("## Tests", "", test_summary, ""))

        lines.extend(("---", f"*Generated by Bernstein - task `{task.id}`*"))
        return "\n".join(lines)
