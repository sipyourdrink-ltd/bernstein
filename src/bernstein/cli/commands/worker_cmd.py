"""Worker command: join a Bernstein cluster as a remote worker node.

Usage:
  bernstein worker --server http://central:8052 --token SECRET
  bernstein worker --server http://central:8052 --token SECRET --name gpu-node-1 --slots 8

The worker registers itself with the central task server, starts a
heartbeat loop, and polls for tasks to execute locally via the CLI
agent adapter.

Cluster mode enables bearer auth on the central server, so ``--token`` (or the
``BERNSTEIN_AUTH_TOKEN`` env var) is required: pass the value the central node
was started with (``BERNSTEIN_AUTH_TOKEN`` or ``BERNSTEIN_CLUSTER_AUTH_SECRET``).
When the central auto-generates one it is written to ``.sdd/runtime/auth.token``.

A central published through a Cloudflare tunnel behind an Access application
also needs ``CF_ACCESS_CLIENT_ID`` and ``CF_ACCESS_CLIENT_SECRET`` (an Access
service token) in the worker's environment; both headers ride on every request.
"""

from __future__ import annotations

import logging
import os
import re
import signal
import socket
import subprocess
import time
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING

import click
import httpx

from bernstein.cli.helpers import access_proxy_headers, adapter_cli_choice, console
from bernstein.core.capacity_wake import CapacityWake, WakeReason
from bernstein.core.git.agent_worktree import agent_git
from bernstein.core.poll_config import PollConfig, validate_poll_config

if TYPE_CHECKING:
    from bernstein.core.spawner import AgentSpawner

logger = logging.getLogger(__name__)

#: Shape of a commit id a claim may pin as ``base_sha`` (SHA-1 or SHA-256).
_CLAIM_SHA_RE = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})")

#: How long to wait for the thread that reaped an agent to store its exit code.
_EXIT_STATUS_GRACE_S = 5.0

#: Agent control files that are never work, whatever they hold.
_NEVER_WORK_FILES = frozenset({".claude/settings.local.json", ".claude/scheduled_tasks.json"})

#: Files written into a worktree before the agent runs (the injected skills come
#: on top). Projects track some of them, so they are not work only while their
#: content is still what the spawn left.
_AGENT_SETUP_FILES = _NEVER_WORK_FILES | {"CLAUDE.md", ".cursor/mcp.json"}

#: What aider writes while it runs. Its other ``.aider*`` files are configuration.
_AIDER_OUTPUT_RE = re.compile(r"\.aider\.(?:(?:chat\.history\.md|input\.history|llm\.history)$|tags\.cache\.v[^/]*/)")


def _is_runtime_file(path: str) -> bool:
    """Whether a changed *path* is runtime state rather than agent work."""
    from bernstein.core.git.git_pr import _is_forbidden_for_merge  # pyright: ignore[reportPrivateUsage]

    return path in _NEVER_WORK_FILES or bool(_AIDER_OUTPUT_RE.match(path)) or _is_forbidden_for_merge(path)


def _blob_ids(worktree: Path, paths: frozenset[str]) -> dict[str, str]:
    """Git blob id of the file each of *paths* names in *worktree*.

    A path that is, or lies under, a symlink is keyed by what it resolves to
    inside the worktree, which is the path Git reports when it changes.
    """
    from bernstein.core.git.git_basic import run_git

    root = worktree.resolve()
    files: list[str] = []
    for path in paths:
        target = (root / path).resolve()
        if target.is_file() and target.is_relative_to(root):
            files.append(target.relative_to(root).as_posix())
    if not files:
        return {}
    hashed = run_git(["hash-object", "--", *files], root, check=True)
    return dict(zip(files, hashed.stdout.split(), strict=True))


def _only_aider_ignores(old: str, new: str) -> bool:
    """Whether ``.gitignore`` *new* is *old* plus the lines aider adds on startup."""
    before, after = old.splitlines(), new.splitlines()
    added = {line.strip() for line in after[len(before) :]} - {""}
    return after[: len(before)] == before and ".aider*" in added and added <= {".aider*", ".env"}


def _detect_worker_adapter() -> str:
    """Detect the best available CLI agent on this worker node.

    Returns:
        Adapter name (e.g. "claude", "codex", "gemini").
    """
    with suppress(Exception):
        from bernstein.core.agent_discovery import discover_agents_cached

        disc = discover_agents_cached()
        for agent in disc.agents:
            if agent.logged_in:
                return agent.name
    return "claude"


def _adapter_model_profile(adapter_name: str) -> tuple[str | None, list[str]]:
    """Resolve ``(default_model, supported_models)`` for an adapter.

    Consults the local agent-discovery cache -- the same source
    :func:`_detect_worker_adapter` uses -- so the worker advertises and defaults
    to the models the adapter it actually runs supports, rather than a fixed
    Claude tier list (#2804). Returns ``(None, [])`` when the adapter is not
    locally discoverable, leaving the caller to keep its prior behaviour.
    """
    with suppress(Exception):
        from bernstein.core.agent_discovery import discover_agents_cached

        for agent in discover_agents_cached().agents:
            if agent.name == adapter_name:
                default = agent.default_model or None
                models = list(agent.available_models or [])
                if default and default not in models:
                    models = [default, *models]
                return default, models
    return None, []


class WorkerLoop:
    """Main loop for a worker node: register, heartbeat, claim + execute tasks.

    The worker is intentionally simple - a thin loop that:
    1. Registers with the central server via the heartbeat client
    2. Polls for available tasks matching its supported roles
    3. Spawns short-lived CLI agents to execute claimed tasks
    4. Reports completion/failure back to the server
    5. Sends heartbeats with updated capacity

    The worker exits cleanly on SIGINT/SIGTERM.
    """

    def __init__(
        self,
        server_url: str,
        name: str | None = None,
        max_agents: int = 6,
        roles: list[str] | None = None,
        labels: dict[str, str] | None = None,
        auth_token: str | None = None,
        adapter: str | None = None,
        poll_interval: int = 10,
        poll_config: PollConfig | None = None,
        workdir: Path | None = None,
        pool: str | None = None,
        pool_hash: str | None = None,
        model: str | None = None,
        withhold_agent_token: bool = False,
    ) -> None:
        self._server_url = server_url.rstrip("/")
        self._name = name or socket.gethostname()
        self._max_agents = max_agents
        self._roles = roles or ["backend", "qa", "security", "frontend"]
        self._labels = labels or {}
        self._auth_token = auth_token
        self._withhold_agent_token = withhold_agent_token
        self._pool = pool
        self._pool_hash = pool_hash
        self._enrolment_keyid: str | None = None
        self._adapter_name = adapter or _detect_worker_adapter()
        # Advertise the adapter as a node label so the cluster topology view
        # (``bernstein cluster nodes``) can show which agent backend each node
        # runs (#2874). An operator-supplied ``adapter`` label still wins.
        self._labels.setdefault("adapter", self._adapter_name)
        # An adapter passed explicitly to the worker is an operator pin and
        # must not be overridden by model-name inference at spawn time
        # (#2751); an auto-detected adapter is not a pin.
        self._adapter_pinned = adapter is not None
        self._model = model
        # Resolve, once, what this node's adapter can run so a task with no
        # explicit model gets an adapter-appropriate default (rather than a
        # Claude tier name the adapter would refuse) and the node advertises a
        # truthful capability list to server-side placement (#2804).
        self._spawn_default_model = self._resolve_spawn_default_model()
        self._supported_models = self._resolve_supported_models()
        # Prefer explicit PollConfig; fall back to legacy poll_interval (seconds).
        if poll_config is not None:
            self._poll_config = poll_config
        else:
            self._poll_config = validate_poll_config(
                {
                    "poll_interval_ms": poll_interval * 1_000,
                    "heartbeat_interval_ms": 15_000,
                }
            )
        self._workdir = workdir or Path.cwd()
        self._running = False
        self._active_tasks: dict[str, int] = {}  # task_id -> pid
        self._task_sessions: dict[str, str] = {}  # task_id -> session_id
        self._task_spawners: dict[str, AgentSpawner] = {}  # each knows its agent's token
        # task_id -> agent Popen. Holds the exit code when another thread reaps.
        self._task_procs: dict[str, subprocess.Popen[bytes]] = {}
        self._status_missing_since: dict[str, float] = {}
        # task_id -> (start commit, setup file blob ids); only filled when the
        # agent token is withheld.
        self._spawn_records: dict[str, tuple[str, dict[str, str]]] = {}
        self._empty_branches: set[str] = set()
        # Terminal outcomes reaped from finished agents, drained to the server
        # by _report_finished. (task_id, ok, detail, delivery). Worker-side
        # reporting is authoritative and does not depend on the in-agent
        # completion curl (#2808): without it a finished agent leaves its task
        # CLAIMED forever. ``delivery`` is an optional (branch, sha) tuple
        # for remote agent work that was pushed to the shared remote (#6538).
        self._pending_reports: list[tuple[str, bool, str, tuple[str, str] | None]] = []
        # Repository identity of the workspace (its root commit), resolved
        # lazily and cached: the claim response carries the central's identity
        # as ``repo_root_commit`` and a mismatch refuses the claim (#6538).
        self._repo_identity: str | None = None
        self._repo_identity_resolved = False
        # Latched on a repository mismatch: every later claim from this
        # central would mismatch the same way, so the claim loop stops
        # instead of bouncing tasks back to the pool every poll cycle.
        self._repo_mismatch_refusal: str | None = None
        self._wake = CapacityWake()

    def _headers(self) -> dict[str, str]:
        # A central behind Cloudflare Access needs the service-token headers on
        # every request; the edge answers 403 before the bearer is checked.
        headers: dict[str, str] = {"Content-Type": "application/json", **access_proxy_headers()}
        if self._auth_token:
            headers["Authorization"] = f"Bearer {self._auth_token}"
        return headers

    def _workspace_setup_error(self) -> str | None:
        """Return a setup error if the workspace cannot run agents, else None.

        A worker executes every claimed task by adding a git worktree under its
        workspace (``AgentSpawner`` -> ``WorktreeManager``). When the workspace
        is not a usable git checkout, ``git worktree add`` fails with ``fatal:
        not a git repository`` -- but only *after* the task has been claimed,
        stranding it in ``claimed`` with no live agent (#3018). This preflight
        surfaces the unusable workspace *before* the worker registers or accepts
        any claim, so the worker refuses to start with an actionable message
        instead of claiming work it cannot execute.

        A "usable" workspace is a git work tree with at least one commit: the
        worktree branch (``git worktree add <path> -b <branch>``) is created
        from ``HEAD``, so an empty repo with no commit cannot back a spawn
        either.
        """
        from bernstein.core.git.git_basic import is_git_repo, run_git

        workdir = self._workdir
        if not workdir.is_dir():
            return (
                f"Worker workspace {workdir} does not exist. Mount or check out the target "
                "repository at this path before starting the worker (the published cluster "
                "image expects the repo at /workspace)."
            )
        if not is_git_repo(workdir):
            return (
                f"Worker workspace {workdir} is not a git repository. Each task runs in a git "
                "worktree created under the workspace, so the workspace must be a git checkout "
                "of the target repo. Mount or clone the repo at this path (e.g. /workspace in "
                "the published cluster image) before starting the worker."
            )
        if not run_git(["rev-parse", "--verify", "HEAD"], workdir).ok:
            return (
                f"Worker workspace {workdir} is a git repository with no commits. "
                "'git worktree add' branches from HEAD, so the workspace repo needs at least "
                "one commit before the worker can spawn agents."
            )
        return None

    def _workspace_repo_identity(self) -> str | None:
        """Return this workspace's repository identity: its root commit.

        Two clones of the same repository share their root commit; two
        unrelated repositories never do, which makes it the identity the
        claim response carries as ``repo_root_commit`` (#6538). A repository
        with several roots (merged unrelated histories) yields the
        sorted-first so every clone computes the same value. The result is
        cached: a workspace's history root cannot change under a running
        worker.

        Returns:
            The root commit SHA, or ``None`` when no commit is resolvable.
        """
        if self._repo_identity_resolved:
            return self._repo_identity
        import subprocess

        from bernstein.core.git.git_basic import run_git

        identity: str | None = None
        try:
            shallow = run_git(["rev-parse", "--is-shallow-repository"], self._workdir)
            if shallow.ok and shallow.stdout.strip().lower() == "true":
                unshallow = run_git(["fetch", "--unshallow"], self._workdir, timeout=60)
                recheck = run_git(["rev-parse", "--is-shallow-repository"], self._workdir)
                if not unshallow.ok or (recheck.ok and recheck.stdout.strip().lower() == "true"):
                    logger.warning(
                        "Workspace is a shallow clone and could not be deepened; "
                        "refusing to treat shallow boundary as repository root: %s",
                        unshallow.stderr.strip(),
                    )
                    return None
            result = run_git(["rev-list", "--max-parents=0", "HEAD"], self._workdir)
        except (subprocess.TimeoutExpired, OSError) as exc:
            logger.warning("Could not compute workspace repository identity: %s", exc)
        else:
            if result.ok:
                roots = sorted(line.strip() for line in result.stdout.splitlines() if line.strip())
                identity = roots[0] if roots else None
        self._repo_identity = identity
        self._repo_identity_resolved = True
        return identity

    def _check_claim_repository(self, task: dict) -> str | None:
        """Refuse a claim addressed to a repository this workspace does not hold.

        The central stamps the run's repository identity (its root commit) on
        the claim response as ``repo_root_commit`` (#6538). A claim carrying a
        different identity means this node's workspace is a checkout of the
        wrong repository: an agent would run against the wrong code and its
        branch could never merge, so the claim is refused before any spawn.
        Claims with no identity (an older central) are not checked.

        Returns:
            An operator-facing refusal reason, or ``None`` when the claim may
            proceed. A mismatch also latches ``_repo_mismatch_refusal`` so the
            claim loop stops: the mismatch is a property of the workspace, not
            of one task, and every later claim would fail the same way.
        """
        expected = task.get("repo_root_commit")
        if not expected or not isinstance(expected, str):
            return None
        actual = self._workspace_repo_identity()
        if actual is None:
            return "cannot compute this workspace's repository identity (no resolvable root commit)"
        if actual == expected:
            return None
        refusal = (
            f"repository mismatch: the run is on repository {expected[:12]}... but this "
            f"worker's workspace is {actual[:12]}...; mount a checkout of the run's "
            "repository and restart the worker"
        )
        self._repo_mismatch_refusal = refusal
        return refusal

    def _sync_task_base(self, task: dict) -> str | None:
        """Fetch the run branch and fast-forward the workspace to its head.

        Every task runs in a worktree branched from the workspace HEAD, so a
        workspace left at its clone-time commit bases every task on stale
        code (#6538). Before a claimed task spawns, the worker fetches the
        run branch from its configured ``origin`` remote -- never a URL taken
        from the claim -- and fast-forwards the workspace checkout to the
        fetched head; the spawner's ``git worktree add`` then branches from
        exactly that commit.

        The claim may carry ``base_ref`` / ``base_sha`` (#6538): ``base_ref``
        names the run branch to fetch (default: the workspace's checked-out
        branch) and ``base_sha`` pins a commit that must be reachable from
        the fetched head, so a claim issued against history this remote does
        not have is refused rather than run on a guess.

        Returns:
            An operator-facing refusal reason, or ``None`` when the workspace
            now sits on the fetched run-branch head and the task may spawn.
            Refusing releases the claim so a correctly-configured node (or a
            later, healed cycle) can take the task instead of it running on a
            stale base.
        """
        import subprocess

        from bernstein.core.git.git_basic import run_git

        workdir = self._workdir
        try:
            current = run_git(["symbolic-ref", "--short", "HEAD"], workdir)
            current_branch = current.stdout.strip() if current.ok else None

            base_ref = task.get("base_ref")
            if base_ref is not None and not isinstance(base_ref, str):
                return "claim carries a malformed base_ref"
            if base_ref is None:
                base_ref = current_branch
            if not base_ref:
                return (
                    "cannot determine the run branch to fetch: the workspace HEAD is "
                    "detached and the claim carries no base_ref"
                )
            if base_ref.startswith("-") or not run_git(["check-ref-format", "--branch", base_ref], workdir).ok:
                return f"claim carries an invalid base_ref {base_ref!r}"
            if current_branch != base_ref:
                return (
                    f"claim base ref {base_ref!r} does not match the workspace branch "
                    f"{current_branch or '(detached)'}; check out the run branch before starting the worker"
                )

            fetch = run_git(["fetch", "origin", base_ref], workdir, timeout=60)
            if not fetch.ok:
                return f"could not fetch run branch {base_ref!r} from origin: {fetch.stderr.strip()}"
            head = run_git(["rev-parse", "FETCH_HEAD"], workdir)
            if not head.ok:
                return f"could not resolve the fetched head of {base_ref!r}: {head.stderr.strip()}"
            fetched_sha = head.stdout.strip()

            base_sha = task.get("base_sha")
            if base_sha is not None:
                if not isinstance(base_sha, str) or not _CLAIM_SHA_RE.fullmatch(base_sha):
                    return "claim carries a malformed base_sha"
                ancestor = run_git(["merge-base", "--is-ancestor", base_sha, fetched_sha], workdir)
                if not ancestor.ok:
                    return (
                        f"claimed base {base_sha[:12]}... is not reachable from the fetched "
                        f"{base_ref!r} head {fetched_sha[:12]}...; refusing to branch from an unverified base"
                    )

            ff = run_git(["merge", "--ff-only", fetched_sha], workdir, timeout=60)
            if not ff.ok:
                detail = ff.stderr.strip() or ff.stdout.strip()
                return f"could not fast-forward the workspace to the fetched {base_ref!r} head: {detail}"
            after = run_git(["rev-parse", "HEAD"], workdir)
            if not after.ok:
                return f"could not verify workspace HEAD after syncing {base_ref!r}: {after.stderr.strip()}"
            local_sha = after.stdout.strip()
            if local_sha != fetched_sha:
                return (
                    f"workspace HEAD {local_sha[:12]}... is ahead of fetched {base_ref!r} "
                    f"head {fetched_sha[:12]}...; refusing to branch from unaccepted local commits"
                )
        except (subprocess.TimeoutExpired, OSError) as exc:
            return f"base sync failed: {exc}"
        logger.info("Workspace synced to %s head %s", base_ref, fetched_sha[:12])
        return None

    @staticmethod
    def _is_claude_adapter(adapter_name: str) -> bool:
        """Whether an adapter serves the Claude tier-name cascade (sonnet/opus/haiku)."""
        with suppress(Exception):
            from bernstein.core.bandit_router import BanditRouter

            return bool(BanditRouter.router_applicable(adapter_name))
        return adapter_name == "claude"

    def _resolve_spawn_default_model(self) -> str | None:
        """Default model to hand the spawner for tasks that carry none.

        An explicit ``--model`` always wins. Claude-family adapters run the
        tier-named cascade the planner emits, so no default is forced (leaving
        the existing routing untouched). Non-Claude adapters get their own
        discovered default, so an unpinned Claude tier name coerces to a model
        the adapter can actually run instead of raising ``ModelNotConfiguredError``
        (#2804).
        """
        if self._model:
            return self._model
        if self._is_claude_adapter(self._adapter_name):
            return None
        default, _models = _adapter_model_profile(self._adapter_name)
        return default

    def _resolve_supported_models(self) -> list[str]:
        """Model set this node advertises to server-side placement.

        Claude-family adapters keep advertising the tier names planner-emitted
        tasks reference. Other adapters advertise the concrete models the local
        discovery cache reports for them, so a qwen node stops falsely claiming
        the Claude tiers it would refuse -- the placement filter in
        ``best_node_for_task`` trusts this list (#2804).
        """
        if self._is_claude_adapter(self._adapter_name):
            return ["sonnet", "opus", "haiku"]
        _default, models = _adapter_model_profile(self._adapter_name)
        return models

    def _resolve_pool_hash(self) -> str | None:
        """Resolve the pool hash to enrol against, if a pool was requested.

        Prefers an explicit ``--pool-hash``; otherwise projects the local audit
        chain to find the active hash for ``--pool`` name. Returns ``None`` when
        no pool was requested (the worker behaves exactly as before).
        """
        if self._pool_hash:
            return self._pool_hash
        if not self._pool:
            return None
        with suppress(Exception):
            from bernstein.core.sandbox.pool_registry import project_pool_registry
            from bernstein.core.security.audit_chain import AuditChainStore

            audit_dir = self._workdir / ".sdd" / "audit"
            if audit_dir.is_dir():
                events = [e for e in AuditChainStore(audit_dir).query() if str(e.event_type).startswith("pool.")]
                return project_pool_registry(events).get(self._pool)
        return None

    def _enrol(self, client: httpx.Client) -> None:
        """Sign an enrolment receipt binding the install identity to the pool.

        Additive: only runs when ``--pool`` (or ``--pool-hash``) was given. The
        receipt is signed with the worker's Ed25519 install identity, written to
        the content-addressed enrolment store, and offered to the server over
        the same outbound-only channel the worker already uses -- no inbound
        socket is ever opened (#2547).
        """
        pool_hash = self._resolve_pool_hash()
        if not pool_hash:
            if self._pool:
                console.print(f"[yellow]Pool {self._pool!r} not resolvable locally; skipping enrolment.[/yellow]")
            return
        import time as _time

        from bernstein.core.identity.http_signing import default_keystore
        from bernstein.core.sandbox.pool_enrolment import build_enrolment_receipt

        try:
            keystore = default_keystore()
            receipt = build_enrolment_receipt(
                keystore=keystore,
                pool_hash=pool_hash,
                worker_name=self._name,
                created=int(_time.time()),
            )
        except Exception as exc:  # keystore/permission failure must not crash the worker
            logger.warning("pool enrolment signing skipped: %s", exc)
            return

        self._enrolment_keyid = receipt.keyid
        self._write_enrolment(receipt)
        pool_label = self._pool or pool_hash[:16]
        console.print(f"[green]Enrolled[/green] into pool [bold]{pool_label}[/bold] as key {receipt.keyid[:12]}...")

        with suppress(httpx.HTTPError):
            client.post(
                f"{self._server_url}/cluster/pools/enroll",
                json=receipt.to_dict(),
                headers=self._headers(),
                timeout=10.0,
            )

    def _write_enrolment(self, receipt: object) -> None:
        """Persist a signed enrolment receipt to the content-addressed store."""
        with suppress(Exception):
            enrol_dir = self._workdir / ".sdd" / "sandbox" / "enrolments"
            enrol_dir.mkdir(parents=True, exist_ok=True)
            keyid = getattr(receipt, "keyid", "worker")
            safe = "".join(c for c in keyid if c.isalnum() or c in ("-", "_")) or "worker"
            (enrol_dir / f"{safe}.json").write_text(receipt.to_canonical_json(), encoding="utf-8")  # type: ignore[attr-defined]

    @property
    def available_slots(self) -> int:
        # Reap completed tasks; capacity wake fires if any slot freed.
        self._reap_finished()
        return max(0, self._max_agents - len(self._active_tasks))

    def _reap_finished(self) -> bool:
        """Remove tasks whose agent process has exited.

        Each reaped task is queued as a terminal outcome (success/failure from
        the agent exit code) for _report_finished to post to the server, so a
        finished agent transitions its task instead of leaving it CLAIMED
        (#2808). Success/failure is derived from the exit code: a clean exit
        (0) completes the task; a non-zero exit or signal kill fails it.

        On a clean exit the agent's work is pushed to the shared remote so
        the central can fetch and merge it (#6538). Push failure downgrades
        the outcome to a failure: work that never leaves the node is not
        a completion.

        Returns:
            ``True`` if at least one task was reaped (a slot became available).
        """
        from bernstein.core.platform_compat import process_alive

        finished: list[tuple[str, bool, str]] = []
        for task_id, pid in list(self._active_tasks.items()):
            exit_code: int | None = None
            try:
                reaped_pid, status = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                pass  # reaped elsewhere in this process
            else:
                if reaped_pid == pid:
                    exit_code = os.waitstatus_to_exitcode(status)
                elif process_alive(pid):
                    continue
            if exit_code is None:
                # Read the stored code only: Popen.poll() answers 0 for a child
                # it can no longer wait for.
                proc = self._task_procs.get(task_id)
                exit_code = None if proc is None else proc.returncode
                if exit_code is None and proc is not None:
                    since = self._status_missing_since.setdefault(task_id, time.monotonic())
                    if time.monotonic() - since < _EXIT_STATUS_GRACE_S:
                        continue  # the reaping thread may not have stored it yet
            if exit_code is None:
                finished.append((task_id, False, "agent exit status unavailable"))
            else:
                finished.append((task_id, exit_code == 0, f"agent exited with code {exit_code}"))
        for task_id, ok, detail in finished:
            del self._active_tasks[task_id]
            self._task_procs.pop(task_id, None)
            self._status_missing_since.pop(task_id, None)
            delivery: tuple[str, str] | None = None
            if ok:
                delivery = self._push_agent_work(task_id)
                if delivery is None:
                    ok = False
                    cause = "agent branch not pushed"
                    if task_id in self._empty_branches:
                        cause = "agent branch holds no work since spawn"
                    detail = f"{detail}; delivery failed: {cause}"
            session_id = self._task_sessions.pop(task_id, "")
            if spawner := self._task_spawners.pop(task_id, None):
                spawner.revoke_agent_token(session_id)
            self._spawn_records.pop(task_id, None)
            self._empty_branches.discard(task_id)
            self._pending_reports.append((task_id, ok, detail, delivery))
        if finished:
            self._wake.signal_capacity()
        return bool(finished)

    def _reap_before_exit(self) -> None:
        """Reap once more, waiting only for exit statuses another thread is storing."""
        self._reap_finished()
        step = 0.05
        deadline = time.monotonic() + _EXIT_STATUS_GRACE_S + step
        while self._status_missing_since and time.monotonic() < deadline:
            time.sleep(step)
            self._reap_finished()

    def _push_agent_work(self, task_id: str) -> tuple[str, str] | None:
        """Push the agent's branch to the shared remote after a clean exit.

        Returns ``(branch_name, head_sha)`` on success, ``None`` on failure.
        The central fetches this branch on ``/complete`` and merges it through
        the standard gate pipeline (#6538).
        """
        session_id = self._task_sessions.get(task_id)
        if not session_id:
            logger.warning("No session_id for task %s; cannot push agent work", task_id)
            return None

        branch = f"agent/{session_id}"
        worktree_path = self._workdir / ".sdd" / "worktrees" / session_id

        try:
            # Auto-commit uncommitted work in the worktree before pushing.
            if worktree_path.is_dir():
                git_args, git_env = agent_git(["add", "-A"], worktree_path)
                subprocess.run(
                    ["git", *git_args],
                    cwd=worktree_path,
                    capture_output=True,
                    timeout=30,
                    **git_env,
                )
                git_args, git_env = agent_git(
                    ["commit", "--allow-empty-message", "-m", f"worker auto-commit for {task_id}", "--no-verify"],
                    worktree_path,
                )
                subprocess.run(
                    ["git", *git_args],
                    cwd=worktree_path,
                    capture_output=True,
                    timeout=30,
                    **git_env,
                )

            # Get the HEAD SHA of the agent branch.
            sha_result = subprocess.run(
                ["git", "rev-parse", branch],
                cwd=self._workdir,
                capture_output=True,
                text=True,
                timeout=10,
            )
            if sha_result.returncode != 0:
                logger.warning("Cannot resolve %s: %s", branch, sha_result.stderr.strip())
                return None
            sha = sha_result.stdout.strip()

            # Without the token the worker is the one reporter, so a clean exit
            # alone must not complete the task.
            if self._withhold_agent_token and not self._holds_agent_work(task_id, sha):
                logger.warning("No work on %s for task %s; not delivering", branch, task_id)
                self._empty_branches.add(task_id)
                return None

            # Push the agent branch to origin.
            push_result = subprocess.run(
                ["git", "push", "origin", f"{branch}:{branch}", "--force"],
                cwd=self._workdir,
                capture_output=True,
                text=True,
                timeout=60,
            )
            if push_result.returncode != 0:
                logger.warning("Push failed for %s: %s", branch, push_result.stderr.strip())
                return None

            logger.info("Pushed %s (%s) for task %s", branch, sha[:12], task_id)
            return (branch, sha)

        except (subprocess.TimeoutExpired, OSError) as exc:
            logger.warning("Failed to push agent work for task %s: %s", task_id, exc)
            return None

    def _holds_agent_work(self, task_id: str, sha: str) -> bool:
        """Whether *sha* holds work of the agent's own.

        It is compared with the commit its branch started from, the workspace
        HEAD and the remote default branch, and must differ from each: commits
        merged from one of them, or a start commit that moved, are not its work.
        """
        from bernstein.core.git.git_basic import run_git

        start, setup = self._spawn_records.get(task_id, ("", dict[str, str]()))
        if not start:
            return False
        bases = [start, "HEAD"]
        if run_git(["rev-parse", "--verify", "--quiet", "origin/HEAD^{commit}"], self._workdir).ok:
            bases.append("origin/HEAD")
        return all(self._differs_from(base, sha, setup) for base in bases)

    def _differs_from(self, base: str, sha: str, setup: dict[str, str]) -> bool:
        """Whether *sha* changed something besides bookkeeping since it left *base*."""
        from bernstein.core.git.git_basic import run_git

        workdir = self._workdir
        fork = run_git(["merge-base", base, sha], workdir)
        if not fork.ok:
            return False
        old_sha = fork.stdout.strip()
        diff = run_git(["diff", "--name-only", "--no-renames", "-z", old_sha, sha], workdir)
        if not diff.ok:
            return False
        for path in filter(None, diff.stdout.split("\0")):
            if _is_runtime_file(path):
                continue
            if path in setup and run_git(["rev-parse", f"{sha}:{path}"], workdir).stdout.strip() == setup[path]:
                continue
            if path == ".gitignore" and self._adapter_name == "aider":
                old = run_git(["show", f"{old_sha}:{path}"], workdir).stdout
                if _only_aider_ignores(old, run_git(["show", f"{sha}:{path}"], workdir).stdout):
                    continue
            return True
        return False

    def _record_spawn(self, task_id: str, session_id: str, skills: list[dict[str, str]], head: str) -> None:
        """Remember what the agent started from, to judge its work at exit.

        The start commit is the first entry of the new branch's reflog: the
        checkout may move between reading *head* and ``git worktree add``, and
        the agent may already have committed. Never raises, because the agent
        is running; with no record the task is not delivered.
        """
        from bernstein.core.git.git_basic import run_git

        try:
            reflog = run_git(["reflog", "show", "--format=%H", f"refs/heads/agent/{session_id}"], self._workdir)
            entries = reflog.stdout.split() if reflog.ok else []
            injected = {f".claude/skills/{s['template_name']}" for s in skills if s.get("status") == "injected"}
            worktree = self._workdir / ".sdd" / "worktrees" / session_id
            setup = _blob_ids(worktree, _AGENT_SETUP_FILES | injected)
            self._spawn_records[task_id] = (entries[-1] if entries else head, setup)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            logger.warning("Cannot record the start state of task %s: %s", task_id, exc)

    def _capacity_payload(self) -> dict:
        from dataclasses import asdict

        from bernstein.core.models import NodeCapacity
        from bernstein.core.protocols.cluster.cluster import local_worker_capacity

        capacity = NodeCapacity(
            max_agents=self._max_agents,
            available_slots=self.available_slots,
            active_agents=len(self._active_tasks),
            supported_models=self._supported_models,
        )
        return asdict(local_worker_capacity(self._workdir, capacity))

    def _register(self, client: httpx.Client) -> str | None:
        """Register with the central server. Returns node ID or None."""
        payload = {
            "name": self._name,
            "url": "",
            "capacity": self._capacity_payload(),
            "labels": self._labels,
            "cell_ids": [],
        }
        try:
            resp = client.post(
                f"{self._server_url}/cluster/nodes",
                json=payload,
                headers=self._headers(),
                timeout=10.0,
            )
            if resp.status_code == 201:
                node_id = resp.json().get("id")
                logger.info("Registered as node %s with %s", node_id, self._server_url)
                return node_id
            if resp.status_code in (401, 403):
                # An auth rejection is a credential/config error, not a
                # transient fault: re-sending the same header every 5s never
                # succeeds and hides the real cause (#2805 / #2802). Abort.
                self._fail_fast_auth(resp.status_code)
                return None
            logger.warning("Registration failed: %d %s", resp.status_code, resp.text[:200])
        except httpx.HTTPError as exc:
            logger.warning("Registration error: %s", exc)
        return None

    def _fail_fast_auth(self, status_code: int) -> None:
        """Stop the worker on an unrecoverable registration auth rejection.

        Prints an actionable message naming the credential the central server
        requires and where to obtain it, then aborts the run loop instead of
        retrying a request that cannot succeed.
        """
        console.print(
            f"[red]Registration rejected ({status_code}):[/red] the central server "
            "requires a bearer token this worker did not present (or presented an "
            "unaccepted one)."
        )
        console.print(
            "  Pass it with [bold]--token[/bold] or the [bold]BERNSTEIN_AUTH_TOKEN[/bold] env var. "
            "When the central node auto-generates a token it writes it to "
            "[bold].sdd/runtime/auth.token[/bold]; copy that value to this worker.\n"
            "  In cluster mode the same token must equal BERNSTEIN_CLUSTER_AUTH_SECRET if one is set."
        )
        self._running = False
        self._wake.signal_abort()

    def _heartbeat(self, client: httpx.Client, node_id: str) -> bool:
        """Send heartbeat with updated capacity. Returns True on success."""
        payload = {
            "capacity": self._capacity_payload(),
        }
        try:
            resp = client.post(
                f"{self._server_url}/cluster/nodes/{node_id}/heartbeat",
                json=payload,
                headers=self._headers(),
                timeout=10.0,
            )
            if resp.status_code == 200:
                return True
            if resp.status_code in (404, 410):
                logger.warning("Node %s evicted; will re-register", node_id)
                return False
        except httpx.HTTPError as exc:
            logger.warning("Heartbeat error: %s", exc)
        return True  # Don't re-register on transient errors

    def _claim_task(self, client: httpx.Client, role: str, node_id: str | None = None) -> dict | None:
        """Try to claim the next task for a given role. Returns task dict or None.

        The worker's node id is recorded as the claim owner so the server can
        release this node's in-flight tasks when it leaves the cluster (#2801).
        """
        params = {"claimed_by_session": node_id} if node_id else None
        with suppress(httpx.HTTPError):
            resp = client.get(
                f"{self._server_url}/tasks/next/{role}",
                params=params,
                headers=self._headers(),
                timeout=10.0,
            )
            if resp.status_code == 200:
                return resp.json()
        return None

    def _complete_task(
        self,
        client: httpx.Client,
        task_id: str,
        summary: str,
        delivery: tuple[str, str] | None = None,
    ) -> None:
        """Report task completion to the central server.

        When *delivery* is ``(branch, sha)``, the body includes
        ``agent_branch`` and ``agent_sha`` so the central can fetch and
        merge the remote agent's work (#6538).
        """
        body: dict[str, str] = {"result_summary": summary}
        if delivery is not None:
            body["agent_branch"] = delivery[0]
            body["agent_sha"] = delivery[1]
        try:
            client.post(
                f"{self._server_url}/tasks/{task_id}/complete",
                json=body,
                headers=self._headers(),
                timeout=10.0,
            )
        except httpx.HTTPError as exc:
            logger.warning("Failed to report completion for %s: %s", task_id, exc)

    def _fail_task(self, client: httpx.Client, task_id: str, reason: str) -> None:
        """Report task failure to the central server."""
        try:
            client.post(
                f"{self._server_url}/tasks/{task_id}/fail",
                json={"reason": reason},
                headers=self._headers(),
                timeout=10.0,
            )
        except httpx.HTTPError as exc:
            logger.warning("Failed to report failure for %s: %s", task_id, exc)

    def _release_task(self, client: httpx.Client, task_id: str, reason: str) -> None:
        """Release a claimed task back to the open pool after a failed spawn.

        A task the worker claimed but could not start (agent spawn failed) must
        return to ``open`` so another node can take it, instead of staying
        ``claimed`` with no live agent (#3018). Distinct from :meth:`_fail_task`,
        which marks the task terminally failed rather than re-queuing it.
        """
        try:
            client.post(
                f"{self._server_url}/tasks/{task_id}/release",
                json={"reason": reason},
                headers=self._headers(),
                timeout=10.0,
            )
        except httpx.HTTPError as exc:
            logger.warning("Failed to release task %s back to pool: %s", task_id, exc)

    def _report_finished(self, client: httpx.Client) -> None:
        """Post queued terminal outcomes for reaped agents to the server.

        This is what drives a remotely executed task to a terminal state: the
        in-agent completion curl may never fire (crash, kill, wrong URL), so
        the worker reports completion/failure itself (#2808). A task already
        terminal server-side simply no-ops the redundant report.
        """
        if not self._pending_reports:
            return
        pending, self._pending_reports = self._pending_reports, []
        for task_id, ok, detail, delivery in pending:
            if ok:
                self._complete_task(client, task_id, detail, delivery)
            else:
                self._fail_task(client, task_id, detail)

    def _spawn_agent(self, task: dict) -> int | None:
        """Spawn a CLI agent process to work on a task. Returns PID or None."""
        from bernstein import get_templates_dir
        from bernstein.adapters.registry import get_adapter
        from bernstein.core.models import Task
        from bernstein.core.spawner import AgentSpawner

        task_id = task.get("id", "unknown")
        title = task.get("title", "")

        logger.info("Spawning agent for task %s: %s", task_id, title[:60])

        try:
            adapter = get_adapter(self._adapter_name)
            spawner = AgentSpawner(
                adapter=adapter,
                templates_dir=get_templates_dir(self._workdir) / "roles",
                workdir=self._workdir,
                adapter_pinned=self._adapter_pinned,
                # Adapter-appropriate default so a task carrying no explicit
                # model coerces to a model the adapter can run instead of a
                # Claude tier name it would refuse (#2804).
                default_model=self._spawn_default_model,
                server_token="" if self._withhold_agent_token else self._auth_token or "",
            )
            # Adapters launch agents with an allowlist-filtered environment
            # (build_filtered_env): the agent gets the server URL, a hook secret
            # and, as BERNSTEIN_AGENT_TOKEN, the token chosen above.
            os.environ["BERNSTEIN_SERVER_URL"] = self._server_url
            if self._withhold_agent_token:
                # An agent holding this credential can call /complete itself,
                # skipping the worker's push. The worker keeps self._auth_token.
                os.environ.pop("BERNSTEIN_AUTH_TOKEN", None)
                os.environ.pop("BERNSTEIN_CLUSTER_AUTH_SECRET", None)
            elif self._auth_token:
                os.environ["BERNSTEIN_AUTH_TOKEN"] = self._auth_token
            # Reconstruct the full Task from the claimed dict so per-step
            # model / cli / effort / scope / metadata are honoured rather than
            # discarded (#2804). from_dict coerces enum fields and tolerates
            # missing optionals.
            head = ""
            if self._withhold_agent_token:
                from bernstein.core.git.git_basic import run_git

                head = run_git(["rev-parse", "HEAD"], self._workdir).stdout.strip()
            session = spawner.spawn_for_tasks([Task.from_dict(task)])
            if session and session.pid:
                self._task_sessions[task_id] = session.id
                self._task_spawners[task_id] = spawner
                proc = getattr(spawner, "_procs", {}).get(session.id)
                if isinstance(proc, subprocess.Popen):
                    self._task_procs[task_id] = proc
                if self._withhold_agent_token:
                    self._record_spawn(task_id, session.id, session.injected_skills, head)
                return session.pid
        except Exception as exc:
            logger.warning("Failed to spawn agent for task %s: %s", task_id, exc)
        return None

    def _register_with_retry(self, client: httpx.Client) -> str | None:
        """Try to register, retrying until success or abort signal."""
        node_id = None
        while self._running and node_id is None:
            node_id = self._register(client)
            if node_id is not None:
                break
            if not self._running:
                # Fail-fast path (e.g. auth rejection) already aborted the
                # loop; do not print a misleading retry notice.
                return None
            console.print("[yellow]Registration failed, retrying in 5s...[/yellow]")
            if self._wake.wait(timeout_s=5.0) == WakeReason.ABORT:
                return None
        return node_id

    def _do_heartbeat(
        self, client: httpx.Client, node_id: str, heartbeat_s: float, last_heartbeat: float
    ) -> tuple[str | None, float]:
        """Send heartbeat if due, re-registering on eviction.

        Returns:
            (node_id or None on abort, updated last_heartbeat timestamp).
        """
        now = time.monotonic()
        if now - last_heartbeat < heartbeat_s:
            return node_id, last_heartbeat

        ok = self._heartbeat(client, node_id)
        if ok:
            return node_id, time.monotonic()

        # Re-register after eviction
        new_id = self._register(client)
        if new_id is None:
            if self._wake.wait(timeout_s=5.0) == WakeReason.ABORT:
                return None, last_heartbeat
            return None, last_heartbeat
        return new_id, time.monotonic()

    def _claim_available_tasks(self, client: httpx.Client, node_id: str | None = None) -> None:
        """Claim tasks for each role while slots remain.

        A claimed task spawns only after the repository-identity check and
        the run-branch base sync both pass (#6538); a refusal releases the
        claim back to the pool instead of running the task on the wrong
        repository or a stale base.
        """
        for role in self._roles:
            if self._repo_mismatch_refusal is not None:
                # Latched by _check_claim_repository: every claim from this
                # central addresses a repository this workspace does not
                # hold, so stop claiming instead of bouncing tasks (#6538).
                return
            if self.available_slots <= 0:
                return
            task = self._claim_task(client, role, node_id)
            if task is None:
                continue
            task_id = task.get("id", "unknown")
            # Never run a task whose repository or base cannot be verified:
            # release the claim so a correctly-configured node takes it
            # instead of the task completing on work that cannot merge
            # (#6538).
            refusal = self._check_claim_repository(task)
            if refusal is None:
                refusal = self._sync_task_base(task)
            if refusal is not None:
                self._release_task(client, task_id, refusal)
                style = "red" if self._repo_mismatch_refusal is not None else "yellow"
                console.print(f"  [{style}]Refused[/{style}] {task_id}: {refusal}")
                continue
            pid = self._spawn_agent(task)
            if pid is not None:
                self._active_tasks[task_id] = pid
                console.print(f"  [green]Claimed[/green] {task_id}: {task.get('title', '')[:50]} (pid={pid})")
            else:
                # Spawn failed: release the claim so another node can run the
                # task, instead of leaving it stranded in 'claimed' with no live
                # agent (#3018).
                self._release_task(client, task_id, "agent spawn failed on worker; released back to pool")
                console.print(f"  [yellow]Spawn failed[/yellow] for {task_id}; released back to pool")

    def _unregister(self, client: httpx.Client, node_id: str | None) -> None:
        """Graceful shutdown: unregister from the server."""
        if node_id is None:
            return
        with suppress(httpx.HTTPError):
            client.delete(
                f"{self._server_url}/cluster/nodes/{node_id}",
                headers=self._headers(),
                timeout=5.0,
            )
            console.print(f"[dim]Unregistered node {node_id}[/dim]")

    def run(self) -> None:
        """Main worker loop. Blocks until SIGINT/SIGTERM."""
        # Preflight the workspace before registering or accepting any claim. A
        # worker whose workspace is not a usable git checkout cannot spawn a
        # single agent, so it must refuse to start rather than register, claim
        # tasks, and strand them in 'claimed' (#3018).
        setup_error = self._workspace_setup_error()
        if setup_error is not None:
            console.print(f"[red]Worker cannot start:[/red] {setup_error}")
            raise SystemExit(1)

        self._running = True

        def _handle_signal(signum: int, _frame: object) -> None:
            console.print(f"\n[yellow]Received signal {signum}, shutting down worker...[/yellow]")
            self._running = False
            self._wake.signal_abort()

        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)

        poll_s = self._poll_config.poll_interval_ms / 1_000.0
        heartbeat_s = (self._poll_config.heartbeat_interval_ms or 15_000) / 1_000.0

        console.print(f"[bold cyan]Bernstein Worker[/bold cyan]: {self._name}")
        console.print(f"  Server: {self._server_url}")
        console.print(f"  Max agents: {self._max_agents}")
        console.print(f"  Roles: {', '.join(self._roles)}")
        console.print(f"  Adapter: {self._adapter_name}")
        console.print(f"  Poll interval: {poll_s:.1f}s | Heartbeat: {heartbeat_s:.1f}s")
        console.print()

        with httpx.Client() as client:
            node_id = self._register_with_retry(client)
            if node_id is None or not self._running:
                return

            console.print(f"[green]Registered[/green] as node [bold]{node_id}[/bold]")
            self._enrol(client)
            last_heartbeat = time.monotonic()

            while self._running:
                node_id, last_heartbeat = self._do_heartbeat(client, node_id, heartbeat_s, last_heartbeat)  # type: ignore[arg-type]

                # Reap finished agents into the pending-report queue on every
                # cycle regardless of node_id, so an agent that exits while
                # re-registration is retrying still gets drained below instead
                # of being stranded until node_id recovers.
                self._reap_finished()

                # A None node_id here means the heartbeat failed and the
                # re-registration attempt that follows it also failed: there is
                # no live node to claim tasks under. Still fall through to the
                # same poll-interval wait the success path takes below, rather
                # than looping straight back into another _do_heartbeat call.
                # Retrying re-registration with no wait between attempts busy
                # loops for as long as the server stays unreachable (#3309).
                if node_id is not None and self.available_slots > 0:
                    self._claim_available_tasks(client, node_id)

                # Drive reaped agents to a terminal state on the server. This
                # does not require a live node_id.
                self._report_finished(client)

                if self._wake.wait(timeout_s=poll_s) == WakeReason.ABORT:
                    break

            # Flush any outcomes reaped in the final cycle before leaving.
            self._reap_before_exit()
            self._report_finished(client)
            self._unregister(client, node_id)

        console.print("[bold]Worker stopped.[/bold]")


@click.command("worker")
@click.option(
    "--server",
    required=True,
    envvar="BERNSTEIN_SERVER_URL",
    help="URL of the central Bernstein task server (e.g. http://central:8052).",
)
@click.option(
    "--name",
    default=None,
    help="Worker node name (default: hostname).",
)
@click.option(
    "--slots",
    default=6,
    show_default=True,
    help="Maximum concurrent agents on this worker.",
)
@click.option(
    "--roles",
    default="backend,qa,security,frontend",
    show_default=True,
    help="Comma-separated roles this worker accepts.",
)
@click.option(
    "--label",
    "labels",
    multiple=True,
    help="Node labels as key=value (can repeat: --label gpu=true --label region=us-east).",
)
@click.option(
    "--token",
    default=None,
    envvar="BERNSTEIN_AUTH_TOKEN",
    help="Bearer token for cluster auth.",
)
@click.option(
    "--withhold-agent-token",
    is_flag=True,
    default=False,
    envvar="BERNSTEIN_WORKER_WITHHOLD_AGENT_TOKEN",
    help=(
        "Keep the worker's bearer token out of the agent environment, and fail a task whose agent "
        "exits 0 without work on its branch. Agents still get a task-scoped token."
    ),
)
@click.option(
    "--adapter",
    default=None,
    # Derived from the live adapter registry (same source as the seed ``cli:``
    # allowlist and ``run --cli``) so a worker resolves any selectable adapter
    # instead of a stale hardcoded subset (issue #2807).
    type=adapter_cli_choice(),
    help="CLI agent adapter (default: auto-detect).",
)
@click.option(
    "--model",
    default=None,
    help="Default model for tasks that carry no explicit model (default: the adapter's own default).",
)
@click.option(
    "--poll-interval",
    default=10,
    show_default=True,
    help="Seconds between task polling cycles (ignored if --poll-interval-ms is set).",
)
@click.option(
    "--poll-interval-ms",
    default=None,
    type=int,
    help="Milliseconds between task polling cycles (overrides --poll-interval).",
)
@click.option(
    "--heartbeat-interval-ms",
    default=15_000,
    show_default=True,
    help="Milliseconds between heartbeats to the central server.",
)
@click.option(
    "--pool",
    default=None,
    help="Named sandbox pool to enrol into (signs an Ed25519 enrolment receipt).",
)
@click.option(
    "--pool-hash",
    default=None,
    help="Explicit pool hash to enrol against (overrides --pool name resolution).",
)
def worker(
    server: str,
    name: str | None,
    slots: int,
    roles: str,
    labels: tuple[str, ...],
    token: str | None,
    withhold_agent_token: bool,
    adapter: str | None,
    model: str | None,
    poll_interval: int,
    poll_interval_ms: int | None,
    heartbeat_interval_ms: int,
    pool: str | None,
    pool_hash: str | None,
) -> None:
    """Join a Bernstein cluster as a worker node.

    \b
    The worker connects to a central Bernstein server, registers itself,
    and starts pulling tasks to execute locally. Use this to distribute
    work across multiple machines.

    \b
    Cluster mode requires a bearer token: pass --token (or set
    BERNSTEIN_AUTH_TOKEN) to the value the central node was started with.

    \b
    Examples:
      bernstein worker --server http://central:8052 --token SECRET
      bernstein worker --server http://central:8052 --token SECRET --name gpu-box --slots 8
      bernstein worker --server http://central:8052 --token SECRET --label gpu=true
      bernstein worker --server http://central:8052 --token SECRET --poll-interval-ms 2000
      BERNSTEIN_SERVER_URL=http://central:8052 BERNSTEIN_AUTH_TOKEN=SECRET bernstein worker
    """
    from bernstein.core.poll_config import PollConfigValidationError, validate_poll_config

    # Parse labels
    label_dict: dict[str, str] = {}
    for lbl in labels:
        if "=" in lbl:
            k, v = lbl.split("=", 1)
            label_dict[k.strip()] = v.strip()
        else:
            console.print(f"[red]Invalid label format:[/red] {lbl!r} (expected key=value)")
            raise SystemExit(1)

    role_list = [r.strip() for r in roles.split(",") if r.strip()]

    # Build PollConfig, resolving ms vs seconds precedence.
    effective_poll_ms = poll_interval_ms if poll_interval_ms is not None else poll_interval * 1_000
    try:
        cfg = validate_poll_config(
            {
                "poll_interval_ms": effective_poll_ms,
                "heartbeat_interval_ms": heartbeat_interval_ms,
            }
        )
    except PollConfigValidationError as exc:
        console.print(f"[red]Invalid poll configuration:[/red] {exc}")
        raise SystemExit(1) from exc

    loop = WorkerLoop(
        server_url=server,
        name=name,
        max_agents=slots,
        roles=role_list,
        labels=label_dict,
        auth_token=token,
        withhold_agent_token=withhold_agent_token,
        adapter=adapter if adapter != "auto" else None,
        model=model,
        poll_interval=poll_interval,
        poll_config=cfg,
        pool=pool,
        pool_hash=pool_hash,
    )
    loop.run()
