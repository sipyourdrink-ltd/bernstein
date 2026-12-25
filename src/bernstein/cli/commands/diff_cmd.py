"""diff command - show the git diff of what an agent changed for a task.

Includes side-by-side comparison mode for comparing two agents' work on
the same (or related) tasks: ``bernstein diff --compare agent1 agent2``.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click

from bernstein.cli.helpers import console
from bernstein.core.git.agent_worktree import agent_git

if TYPE_CHECKING:
    from collections.abc import Sequence

_NO_CHANGES = "(no changes)"

# ---------------------------------------------------------------------------
# Diff resolution helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FileDiffStat:
    """Additions and deletions for a single file."""

    path: str
    additions: int
    deletions: int
    is_binary: bool = False


@dataclass(frozen=True)
class ResolvedDiff:
    """Result of resolving a diff for an agent/task.

    Attributes:
        diff_text: The raw unified diff string.
        source_label: Human-readable Rich markup describing where the diff came from.
        agent: The agent session dict (if found).
        session_id: The agent session ID (if found).
        stat_text: The ``--stat`` summary (if available).
        file_stats: List of per-file addition/deletion stats.
    """

    diff_text: str
    source_label: str
    agent: dict[str, Any] | None = None
    session_id: str | None = None
    stat_text: str = ""
    file_stats: list[FileDiffStat] = field(default_factory=list)


def _get_numstat(args: list[str], cwd: Path) -> list[FileDiffStat]:
    """Run git diff --numstat and parse results."""
    out = _run_git([*args, "--numstat"], cwd)
    stats: list[FileDiffStat] = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 3:
            try:
                add = int(parts[0]) if parts[0] != "-" else 0
                dele = int(parts[1]) if parts[1] != "-" else 0
                stats.append(
                    FileDiffStat(
                        path=parts[2],
                        additions=add,
                        deletions=dele,
                        is_binary="-" in (parts[0], parts[1]),
                    )
                )
            except ValueError:
                continue
    return stats


def _load_agents(workdir: Path) -> list[dict[str, Any]]:
    """Load agent sessions from .sdd/runtime/agents.json."""
    agents_file = workdir / ".sdd" / "runtime" / "agents.json"
    if not agents_file.exists():
        return []
    try:
        data = json.loads(agents_file.read_text())
        return data.get("agents", []) if isinstance(data, dict) else []
    except (OSError, ValueError):
        return []


def _find_agent_for_task(task_id: str, agents: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Find the agent session whose task_ids list contains task_id (prefix match)."""
    for agent in agents:
        for tid in agent.get("task_ids", []):
            if tid == task_id or tid.startswith(task_id) or task_id.startswith(tid[:8]):
                return agent
    return None


def _find_agent_by_session(session_id: str, agents: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Find an agent session by its session ID (exact or prefix match)."""
    for agent in agents:
        aid = agent.get("id", "")
        if aid == session_id or aid.startswith(session_id) or session_id.startswith(aid[:8]):
            return agent
    return None


def _git_text(output: bytes) -> str:
    return output.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n").strip()


def _display_patch(diff_text: str) -> str:
    """Apply the usual terminal text conversions to a losslessly decoded patch."""
    return _git_text(diff_text.encode("utf-8", errors="surrogateescape"))


def _run_git(args: list[str], cwd: Path, *, patch: bool = False) -> str:
    """Run a git command and return stdout, or empty string on error."""
    try:
        git_args, git_env = agent_git(args, cwd)
        result = subprocess.run(
            ["git", *git_args],
            cwd=cwd,
            capture_output=True,
            timeout=30,
            **git_env,
        )
        if patch:
            # Keep every byte until the caller chooses raw or formatted output.
            return result.stdout.decode("utf-8", errors="surrogateescape")
        return _git_text(result.stdout)
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return ""


def _branch_exists(branch: str, workdir: Path) -> bool:
    """Return True if a local or remote branch exists."""
    out = _run_git(["branch", "--list", branch], workdir)
    return bool(out.strip())


def _get_diff_from_worktree(worktree: Path, base: str = "main", options: Sequence[str] = ()) -> str:
    """Get uncommitted + committed diff from a live worktree vs base branch."""
    # Committed changes since branch point
    diff = _run_git(["diff", *options, f"{base}...HEAD", "--"], worktree, patch=True)
    if diff:
        return diff
    # Fallback: staged only
    diff = _run_git(["diff", *options, "--cached", "--"], worktree, patch=True)
    return diff


def _get_diff_from_branch(branch: str, workdir: Path, base: str = "main", options: Sequence[str] = ()) -> str:
    """Diff a local branch vs base, run from the main workdir."""
    return _run_git(["diff", *options, f"{base}...{branch}", "--"], workdir, patch=True)


def _find_merge_commit(session_id: str, workdir: Path) -> str | None:
    """Find the merge commit that merged agent/{session_id} into main."""
    log = _run_git(
        ["log", "main", "--merges", "--oneline", f"--grep=agent/{session_id}"],
        workdir,
    )
    if log:
        return log.split()[0]
    # Also try matching just the session_id suffix
    log = _run_git(
        ["log", "main", "--merges", "--oneline", f"--grep={session_id}"],
        workdir,
    )
    if log:
        return log.split()[0]
    return None


def _get_diff_from_merge_commit(commit: str, workdir: Path, options: Sequence[str] = ()) -> str:
    """Show the diff introduced by a merge commit."""
    return _run_git(["diff", *options, f"{commit}^..{commit}", "--"], workdir, patch=True)


def _search_commits_by_task_id(task_id: str, workdir: Path, options: Sequence[str] = ()) -> str:
    """Last-resort: find any commit whose message references the task_id."""
    log = _run_git(
        ["log", "--all", "--oneline", f"--grep={task_id}"],
        workdir,
    )
    if not log:
        return ""
    first_hash = log.splitlines()[0].split()[0]
    return _run_git(["show", *options, first_hash, "--", "--format="], workdir, patch=True)


def _get_stat_from_worktree(worktree: Path, base: str = "main") -> str:
    """Get --stat from a live worktree."""
    return _run_git(["diff", f"{base}...HEAD", "--stat"], worktree)


def _get_stat_from_branch(branch: str, workdir: Path, base: str = "main") -> str:
    """Get --stat from a branch."""
    return _run_git(["diff", f"{base}...{branch}", "--stat"], workdir)


# ---------------------------------------------------------------------------
# Unified diff resolver
# ---------------------------------------------------------------------------


def _try_worktree_diff(
    session_id: str,
    root: Path,
    base: str,
    options: Sequence[str] = (),
) -> tuple[str, str, str, list[FileDiffStat]]:
    """Try to get diff from a live worktree. Returns (diff, label, stat, file_stats)."""
    worktree_path = root / ".sdd" / "worktrees" / session_id
    has_worktree = worktree_path.exists() and (worktree_path / ".git").exists()
    if not has_worktree:
        return "", "", "", []
    diff_text = _get_diff_from_worktree(worktree_path, base, options)
    if not diff_text:
        return "", "", "", []
    label = f"[dim]source:[/dim] worktree [cyan]{session_id}[/cyan] vs [yellow]{base}[/yellow]"
    stat = _get_stat_from_worktree(worktree_path, base)
    stats = _get_numstat(["diff", f"{base}...HEAD"], worktree_path)
    return diff_text, label, stat, stats


def _try_branch_diff(
    session_id: str,
    root: Path,
    base: str,
    options: Sequence[str] = (),
) -> tuple[str, str, str, list[FileDiffStat]]:
    """Try to get diff from a local branch. Returns (diff, label, stat, file_stats)."""
    branch = f"agent/{session_id}"
    if not _branch_exists(branch, root):
        return "", "", "", []
    diff_text = _get_diff_from_branch(branch, root, base, options)
    if not diff_text:
        return "", "", "", []
    label = f"[dim]source:[/dim] branch [cyan]{branch}[/cyan] vs [yellow]{base}[/yellow]"
    stat = _get_stat_from_branch(branch, root, base)
    stats = _get_numstat(["diff", f"{base}...{branch}"], root)
    return diff_text, label, stat, stats


def _try_merge_commit_diff(
    session_id: str,
    root: Path,
    options: Sequence[str] = (),
) -> tuple[str, str, str, list[FileDiffStat]]:
    """Try to get diff from a merge commit. Returns (diff, label, stat, file_stats)."""
    merge_commit = _find_merge_commit(session_id, root)
    if not merge_commit:
        return "", "", "", []
    diff_text = _get_diff_from_merge_commit(merge_commit, root, options)
    if not diff_text:
        return "", "", "", []
    label = f"[dim]source:[/dim] merge commit [cyan]{merge_commit}[/cyan] ([dim]agent/{session_id}[/dim])"
    stats = _get_numstat(["diff", f"{merge_commit}^..{merge_commit}"], root)
    return diff_text, label, "", stats


def resolve_diff(
    identifier: str,
    root: Path,
    agents: list[dict[str, Any]],
    base: str = "main",
    options: Sequence[str] = (),
) -> ResolvedDiff:
    """Resolve a diff for a task ID or agent session ID.

    Tries multiple strategies: live worktree, local branch, merge commit,
    commit search. The *identifier* can be a task ID or session ID.

    Args:
        identifier: Task ID or agent session ID (prefix match OK).
        root: Project root directory.
        agents: List of agent session dicts from agents.json.
        base: Base branch to diff against.
        options: Further options for the git command that prints the diff.

    Returns:
        ResolvedDiff with the diff text and metadata.
    """
    agent = _find_agent_for_task(identifier, agents) or _find_agent_by_session(identifier, agents)
    session_id = None if agent is None else agent.get("id")

    diff_text = ""
    source_label = ""
    stat_text = ""
    file_stats: list[FileDiffStat] = []

    if session_id:
        for try_fn in (
            lambda: _try_worktree_diff(session_id, root, base, options),
            lambda: _try_branch_diff(session_id, root, base, options),
            lambda: _try_merge_commit_diff(session_id, root, options),
        ):
            diff_text, source_label, stat_text, file_stats = try_fn()
            if diff_text:
                break

    # Last resort: search commits
    if not diff_text:
        diff_text = _search_commits_by_task_id(identifier, root, options)
        if diff_text:
            source_label = f"[dim]source:[/dim] commit search for [cyan]{identifier}[/cyan]"

    return ResolvedDiff(
        diff_text=diff_text,
        source_label=source_label,
        agent=agent,
        session_id=session_id,
        stat_text=stat_text,
        file_stats=file_stats,
    )


# ---------------------------------------------------------------------------
# Folded and word-level renderers
# ---------------------------------------------------------------------------


def render_folded(diff_text: str, max_folded_lines: int) -> str:
    """Render *diff_text* with every hunk collapsed to a summary plus N lines.

    Files stay expanded so the per-file ``+A/-R`` header and each hunk header
    remain visible; hunk bodies are truncated to *max_folded_lines*.

    Args:
        diff_text: Raw unified diff.
        max_folded_lines: Lines to keep per hunk before the fold marker.

    Returns:
        The folded rendering, or an empty string when nothing parsed.
    """
    from bernstein.tui.diff_folding import parse_diff, render_folding_diff, toggle_file_fold

    files = parse_diff(diff_text)
    if not files:
        return ""
    for file_diff in files:
        toggle_file_fold(file_diff)  # default state is folded; expand the file shell
    return render_folding_diff(files, max_folded_lines=max_folded_lines)


def _pair_changed_lines(lines: list[str]) -> list[tuple[str | None, str | None]]:
    """Pair removed lines with their replacements inside one hunk.

    A run of ``-`` lines followed by a run of ``+`` lines is zipped
    positionally; leftovers on either side pair with ``None``.
    """
    pairs: list[tuple[str | None, str | None]] = []
    removed: list[str] = []
    added: list[str] = []

    def _flush() -> None:
        for i in range(max(len(removed), len(added))):
            pairs.append(
                (
                    removed[i] if i < len(removed) else None,
                    added[i] if i < len(added) else None,
                )
            )
        removed.clear()
        added.clear()

    for line in lines:
        if line.startswith("-") and not line.startswith("---"):
            if added:
                _flush()
            removed.append(line[1:])
        elif line.startswith("+") and not line.startswith("+++"):
            added.append(line[1:])
        else:
            _flush()
    _flush()
    return pairs


def render_word_level(diff_text: str) -> None:
    """Print *diff_text* with word-level highlighting on replaced lines.

    Paired ``-``/``+`` lines are rendered by
    :func:`bernstein.tui.diff_render.render_word_diff` so only the tokens that
    actually changed are highlighted; pure additions and deletions fall back to
    whole-line colouring.
    """
    from bernstein.tui.diff_render import render_word_diff

    for file_diff in parse_diff_hunks(diff_text):
        console.print(f"[bold]{file_diff[0]}[/bold]")
        for pair in _pair_changed_lines(file_diff[1]):
            old_line, new_line = pair
            if old_line is not None and new_line is not None:
                render_word_diff(console, old_line, new_line)
            elif old_line is not None:
                console.print(f"  [red]-[/red] [red]{old_line}[/red]")
            elif new_line is not None:
                console.print(f"  [green]+[/green] [green]{new_line}[/green]")
        console.print()


def parse_diff_hunks(diff_text: str) -> list[tuple[str, list[str]]]:
    """Return ``(filename, lines)`` pairs for each file in *diff_text*."""
    return list(_parse_diff_files(diff_text).items())


# ---------------------------------------------------------------------------
# Side-by-side comparison renderer
# ---------------------------------------------------------------------------


def _parse_diff_files(diff_text: str) -> dict[str, list[str]]:
    """Parse a unified diff into a dict of {filepath: [lines]}."""
    files: dict[str, list[str]] = {}
    current_file: str | None = None
    for line in diff_text.splitlines():
        if line.startswith("diff --git"):
            # Extract b/path
            parts = line.split(" b/", 1)
            current_file = parts[1] if len(parts) > 1 else line
            files[current_file] = []
        elif current_file is not None:
            files[current_file].append(line)
    return files


def _render_compare(left: ResolvedDiff, right: ResolvedDiff, left_name: str, right_name: str) -> None:
    """Render side-by-side comparison of two diffs using Rich columns."""
    from rich.columns import Columns
    from rich.panel import Panel
    from rich.syntax import Syntax
    from rich.table import Table
    from rich.text import Text

    # -- Header with agent info --
    header = Table.grid(expand=True)
    header.add_column(ratio=1)
    header.add_column(ratio=1)

    def _agent_label(rd: ResolvedDiff, name: str) -> Text:
        t = Text()
        t.append(name, style="bold cyan")
        if rd.agent:
            role = rd.agent.get("role", "")
            model = rd.agent.get("model", "")
            if role or model:
                t.append(f"  role={role} model={model}", style="dim")
        return t

    header.add_row(_agent_label(left, left_name), _agent_label(right, right_name))
    console.print(header)
    console.print()

    # -- Stat summary comparison --
    if left.stat_text or right.stat_text:
        stat_table = Table.grid(expand=True)
        stat_table.add_column(ratio=1)
        stat_table.add_column(ratio=1)
        stat_table.add_row(
            Text(left.stat_text or _NO_CHANGES, style="dim"),
            Text(right.stat_text or _NO_CHANGES, style="dim"),
        )
        console.print(stat_table)
        console.print()

    # -- File-level comparison --
    left_files = _parse_diff_files(_display_patch(left.diff_text))
    right_files = _parse_diff_files(_display_patch(right.diff_text))
    all_files = sorted(set(left_files) | set(right_files))

    if not all_files:
        console.print("[yellow]Neither agent produced any changes.[/yellow]")
        return

    # Summary table: which files each agent touched
    summary = Table(title="Files Changed", expand=True, show_lines=True)
    summary.add_column("File", style="white")
    summary.add_column(left_name, justify="center", width=12)
    summary.add_column(right_name, justify="center", width=12)
    summary.add_column("Status", width=14)

    for f in all_files:
        in_left = f in left_files
        in_right = f in right_files
        left_mark = "[green]+[/green]" if in_left else "[dim]-[/dim]"
        right_mark = "[green]+[/green]" if in_right else "[dim]-[/dim]"
        if in_left and in_right:
            status = "[yellow]both[/yellow]"
        elif in_left:
            status = f"[cyan]{left_name} only[/cyan]"
        else:
            status = f"[magenta]{right_name} only[/magenta]"
        summary.add_row(f, left_mark, right_mark, status)

    console.print(summary)
    console.print()

    # Per-file side-by-side diffs
    for f in all_files:
        left_content = "\n".join(left_files.get(f, [_NO_CHANGES]))
        right_content = "\n".join(right_files.get(f, [_NO_CHANGES]))

        left_panel = Panel(
            Syntax(left_content, "diff", theme="monokai", line_numbers=False),
            title=f"[cyan]{left_name}[/cyan]",
            border_style="cyan",
            expand=True,
        )
        right_panel = Panel(
            Syntax(right_content, "diff", theme="monokai", line_numbers=False),
            title=f"[magenta]{right_name}[/magenta]",
            border_style="magenta",
            expand=True,
        )

        console.print(f"[bold]--- {f} ---[/bold]")
        console.print(Columns([left_panel, right_panel], expand=True, equal=True))
        console.print()


def _format_change_text(stat: FileDiffStat) -> Any:
    """Format addition/deletion counts as a Rich Text object."""
    from rich.text import Text

    changes = Text()
    if stat.is_binary:
        changes.append("binary", style="dim")
        return changes
    if stat.additions > 0:
        changes.append(f"+{stat.additions}", style="green")
    if stat.deletions > 0:
        if stat.additions > 0:
            changes.append(" ")
        changes.append(f"-{stat.deletions}", style="red")
    return changes


_SENSITIVE_KEYWORDS = ("secret", "auth", "encrypt", "key", "config")


def _assess_file_risk(stat: FileDiffStat) -> Any:
    """Assess risk level for a file diff."""
    from rich.text import Text

    path_lower = stat.path.lower()
    total_changes = stat.additions + stat.deletions

    if any(k in path_lower for k in _SENSITIVE_KEYWORDS):
        return Text("HIGH", style="red")
    if total_changes > 500:
        return Text("LARGE", style="magenta")
    if "test" in path_lower and stat.deletions > stat.additions:
        return Text("MODERATE", style="yellow")
    return Text("low", style="dim")


def _render_enhanced_summary(resolved: ResolvedDiff) -> None:
    """Render a file-level summary with risk indicators."""
    from rich.panel import Panel
    from rich.table import Table

    if not resolved.file_stats:
        return

    table = Table(title="File Summary", expand=True, show_lines=False)
    table.add_column("File", style="cyan")
    table.add_column("Changes", justify="right", width=12)
    table.add_column("Risk", justify="center", width=10)

    total_adds = 0
    total_dels = 0

    for stat in resolved.file_stats:
        total_adds += stat.additions
        total_dels += stat.deletions

        changes = _format_change_text(stat)
        risk = _assess_file_risk(stat)
        table.add_row(stat.path, changes, risk)

    summary_text = (
        f"Total: [green]+{total_adds}[/green] [red]-{total_dels}[/red] across {len(resolved.file_stats)} files"
    )
    console.print(Panel(table, subtitle=summary_text))
    console.print()


# ---------------------------------------------------------------------------
# CLI command
# ---------------------------------------------------------------------------


def _render_stat_only(resolved: ResolvedDiff, root: Path, base: str) -> None:
    """Render stat-only output for a resolved diff."""
    if resolved.stat_text:
        console.print(resolved.stat_text)
        return
    if not resolved.session_id:
        console.print("[dim](stat not available for this source)[/dim]")
        return
    worktree_path = root / ".sdd" / "worktrees" / resolved.session_id
    if worktree_path.exists():
        stat = _run_git(["diff", f"{base}...HEAD", "--stat"], worktree_path)
    else:
        branch = f"agent/{resolved.session_id}"
        stat = _run_git(["diff", f"{base}...{branch}", "--stat"], root)
    console.print(stat or "[dim](no stat available)[/dim]")


@click.command("diff")
@click.argument("task_id", required=False, default=None)
@click.option("--base", default="main", show_default=True, help="Base branch to diff against.")
@click.option(
    "--workdir",
    default=".",
    show_default=True,
    type=click.Path(),
    help="Project root (parent of .sdd/).",
)
@click.option("--stat", "stat_only", is_flag=True, default=False, help="Show diff --stat summary only.")
@click.option("--raw", is_flag=True, default=False, help="Write the unformatted Git patch to stdout.")
@click.option("--fold", is_flag=True, default=False, help="Collapse each hunk to a summary plus a few lines.")
@click.option(
    "--fold-lines",
    default=3,
    show_default=True,
    help="Lines kept per hunk when --fold is set.",
)
@click.option(
    "--word-diff",
    "word_diff",
    is_flag=True,
    default=False,
    help="Highlight only the words that changed on replaced lines.",
)
@click.option(
    "--compare",
    nargs=2,
    type=str,
    default=None,
    metavar="AGENT1 AGENT2",
    help="Compare two agents side-by-side (task IDs or session IDs).",
)
def diff_cmd(
    task_id: str | None,
    base: str,
    workdir: str,
    stat_only: bool,
    raw: bool,
    fold: bool,
    fold_lines: int,
    word_diff: bool,
    compare: tuple[str, str] | None,
) -> None:
    """Show the git diff of what an agent changed for a task.

    Looks up the agent session that handled TASK_ID, then retrieves the diff
    from the live worktree (if still active) or from the merged branch/commit.

    \b
    Examples:
      bernstein diff 90307ac2                         # single task diff
      bernstein diff 90307ac2 --stat                  # summary only
      bernstein diff 90307ac2 --fold                  # collapse long hunks
      bernstein diff 90307ac2 --word-diff             # highlight changed words
      bernstein diff --compare backend-abc qa-def     # side-by-side
      bernstein diff --compare task1 task2 --stat     # stat comparison
    """
    root = Path(workdir).resolve()
    agents = _load_agents(root)

    # ------------------------------------------------------------------
    # Compare mode: side-by-side diff of two agents
    # ------------------------------------------------------------------
    if compare is not None:
        left_id, right_id = compare
        left = resolve_diff(left_id, root, agents, base)
        right = resolve_diff(right_id, root, agents, base)

        if not left.diff_text and not right.diff_text:
            console.print(
                f"[yellow]No diffs found for either [bold]{left_id}[/bold] or [bold]{right_id}[/bold].[/yellow]"
            )
            raise SystemExit(1)

        if stat_only:
            from rich.table import Table

            t = Table(title="Stat Comparison", expand=True)
            t.add_column(left_id, style="cyan")
            t.add_column(right_id, style="magenta")
            t.add_row(
                left.stat_text or _NO_CHANGES,
                right.stat_text or _NO_CHANGES,
            )
            console.print(t)
            return

        _render_compare(left, right, left_id, right_id)
        return

    # ------------------------------------------------------------------
    # Single-task mode (original behavior)
    # ------------------------------------------------------------------
    if task_id is None:
        console.print("[red]Error:[/red] TASK_ID is required when not using --compare.")
        raise SystemExit(1)

    resolved = resolve_diff(task_id, root, agents, base)

    if not resolved.diff_text:
        agent_hint = f" (agent: [cyan]{resolved.session_id}[/cyan])" if resolved.session_id else ""
        console.print(f"[yellow]No diff found for task:[/yellow] [bold]{task_id}[/bold]{agent_hint}")
        console.print("[dim]The task may not have made any changes yet, or the branch/worktree was cleaned up.[/dim]")
        raise SystemExit(1)

    if raw and not stat_only:
        click.echo(resolved.diff_text.encode("utf-8", errors="surrogateescape"), nl=False)
        return

    # Header
    if resolved.agent:
        task_ids_str = ", ".join(resolved.agent.get("task_ids", []))
        role = resolved.agent.get("role", "")
        model = resolved.agent.get("model", "")
        console.print(f"[bold]Task:[/bold] [cyan]{task_ids_str}[/cyan]  [dim]role={role}, model={model}[/dim]")
    if resolved.source_label:
        console.print(resolved.source_label)
    console.print()

    if stat_only:
        _render_stat_only(resolved, root, base)
        return

    _render_enhanced_summary(resolved)
    diff_text = _display_patch(resolved.diff_text)
    if word_diff:
        render_word_level(diff_text)
        return

    if fold:
        folded = render_folded(diff_text, fold_lines)
        if folded:
            console.print(folded)
            return
        console.print("[dim]Diff could not be parsed for folding; showing full diff.[/dim]")

    # Syntax-highlighted diff
    from rich.syntax import Syntax

    syntax = Syntax(diff_text, "diff", theme="monokai", line_numbers=False)
    console.print(syntax)
