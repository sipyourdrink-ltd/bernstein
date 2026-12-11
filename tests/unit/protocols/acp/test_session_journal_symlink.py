"""``resolve_session_journal_path`` and ACP journal projection refuse symlinked,
hardlinked, and non-regular session journals.

``contained_path`` follows links, so a ``journal.jsonl`` that points at a
file inside its own run directory still resolves inside the run directory.
Only the canonical-location check and the ``lstat`` regular-file / single-link
check in ``resolve_session_journal_path`` (and the matching ``O_NOFOLLOW`` +
``fstat`` check on the opened descriptor in ``project_journal_to_acp_updates``)
refuse those shapes.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from bernstein.core.protocols.acp.handlers import ACPRequestContext
from bernstein.core.protocols.acp.projection import project_journal_to_acp_updates
from bernstein.core.protocols.acp.runner import EmbeddedOrchestratorRunner
from bernstein.core.protocols.acp.schema import INTERNAL_ERROR, RESOURCE_NOT_FOUND, ACPSchemaError
from bernstein.core.protocols.acp.server import build_default_server
from bernstein.core.protocols.acp.session import resolve_session_journal_path
from bernstein.core.replay.journal import EventJournal

_RUN_ID = "run-1"


def _layout(tmp_path: Path) -> tuple[Path, Path]:
    sdd = tmp_path.resolve() / ".sdd"
    run_dir = sdd / "runs" / _RUN_ID
    run_dir.mkdir(parents=True)
    return sdd, run_dir


def _link_or_skip(link: Path, target: str | Path) -> None:
    """Create *link* -> *target*, or skip where the filesystem cannot.

    Unprivileged Windows runners cannot create symlinks, and a
    case-insensitive filesystem cannot hold a case-variant sibling.
    """
    try:
        link.symlink_to(target)
    except OSError:  # pragma: no cover - platform dependent
        pytest.skip("cannot create this link on this filesystem")


def _write(path: Path) -> None:
    path.write_text('{"event": "x"}\n', encoding="utf-8")


def _sibling_relative(run_dir: Path) -> None:
    _write(run_dir / "other.jsonl")
    _link_or_skip(run_dir / "journal.jsonl", "other.jsonl")


def _sibling_absolute(run_dir: Path) -> None:
    _write(run_dir / "other.jsonl")
    _link_or_skip(run_dir / "journal.jsonl", run_dir / "other.jsonl")


def _nested_journal(run_dir: Path) -> None:
    (run_dir / "sub").mkdir()
    _write(run_dir / "sub" / "journal.jsonl")
    _link_or_skip(run_dir / "journal.jsonl", Path("sub") / "journal.jsonl")


def _case_variant_sibling(run_dir: Path) -> None:
    _write(run_dir / "JOURNAL.jsonl")
    _link_or_skip(run_dir / "journal.jsonl", "JOURNAL.jsonl")


def _dangling(run_dir: Path) -> None:
    _link_or_skip(run_dir / "journal.jsonl", "missing.jsonl")


def _self_loop(run_dir: Path) -> None:
    _link_or_skip(run_dir / "journal.jsonl", "journal.jsonl")


def _two_link_loop(run_dir: Path) -> None:
    _link_or_skip(run_dir / "b.jsonl", "journal.jsonl")
    _link_or_skip(run_dir / "journal.jsonl", "b.jsonl")


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(_sibling_relative, id="sibling_relative"),
        pytest.param(_sibling_absolute, id="sibling_absolute"),
        pytest.param(_nested_journal, id="nested_journal"),
        pytest.param(_case_variant_sibling, id="case_variant_sibling"),
        pytest.param(_dangling, id="dangling"),
        pytest.param(_self_loop, id="self_loop"),
        pytest.param(_two_link_loop, id="two_link_loop"),
    ],
)
def test_symlinked_journal_inside_run_dir_is_refused(tmp_path: Path, build: Callable[[Path], None]) -> None:
    sdd, run_dir = _layout(tmp_path)
    build(run_dir)

    assert resolve_session_journal_path(sdd, _RUN_ID) == (None, False)


def test_regular_journal_is_accepted(tmp_path: Path) -> None:
    sdd, run_dir = _layout(tmp_path)
    _write(run_dir / "journal.jsonl")

    jpath, ok = resolve_session_journal_path(sdd, _RUN_ID)

    assert ok is True
    assert jpath == run_dir / "journal.jsonl"


def test_missing_journal_is_not_an_error(tmp_path: Path) -> None:
    sdd, _run_dir = _layout(tmp_path)

    assert resolve_session_journal_path(sdd, _RUN_ID) == (None, True)


def _hardlink_or_skip(target: Path, link: Path) -> None:
    """Create a hardlink *link* -> *target*, or skip where the filesystem cannot."""
    try:
        os.link(target, link)
    except OSError as exc:  # pragma: no cover - platform/filesystem dependent
        pytest.skip(f"cannot create hardlink on this filesystem: {exc}")


def _mkfifo_or_skip(path: Path) -> None:
    """Create a FIFO at *path*, or skip where the platform/filesystem cannot."""
    mkfifo = getattr(os, "mkfifo", None)
    if mkfifo is None:  # pragma: no cover - non-POSIX
        pytest.skip("os.mkfifo is not available on this platform")
    try:
        mkfifo(path)
    except OSError as exc:  # pragma: no cover - filesystem dependent
        pytest.skip(f"cannot create FIFO on this filesystem: {exc}")


def _call_with_timeout[T](fn: Callable[[], T], *, timeout: float = 2.0) -> T:
    """Run *fn* on a daemon thread so a blocking FIFO open fails fast instead of hanging."""
    box: dict[str, Any] = {}

    def _runner() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:
            box["exc"] = exc

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    thread.join(timeout=timeout)
    if thread.is_alive():
        pytest.fail(f"call timed out after {timeout}s (likely blocked opening a FIFO)")
    if "exc" in box:
        raise box["exc"]
    return box["value"]  # type: ignore[no-any-return]


def test_hardlinked_journal_to_sibling_run_is_refused(tmp_path: Path) -> None:
    sdd, run_dir = _layout(tmp_path)
    sibling_dir = sdd / "runs" / "cli-run-sibling"
    sibling_dir.mkdir(parents=True)
    sibling_journal = sibling_dir / "journal.jsonl"
    _write(sibling_journal)
    journal_path = run_dir / "journal.jsonl"
    _hardlink_or_skip(sibling_journal, journal_path)
    assert journal_path.lstat().st_nlink == 2

    assert resolve_session_journal_path(sdd, _RUN_ID) == (None, False)


def test_hardlinked_journal_inside_run_dir_is_refused(tmp_path: Path) -> None:
    sdd, run_dir = _layout(tmp_path)
    journal_path = run_dir / "journal.jsonl"
    _write(journal_path)
    _hardlink_or_skip(journal_path, run_dir / "journal-alias.jsonl")
    assert journal_path.lstat().st_nlink == 2

    assert resolve_session_journal_path(sdd, _RUN_ID) == (None, False)


def test_directory_named_journal_is_refused(tmp_path: Path) -> None:
    sdd, run_dir = _layout(tmp_path)
    (run_dir / "journal.jsonl").mkdir()

    assert resolve_session_journal_path(sdd, _RUN_ID) == (None, False)


def test_fifo_named_journal_is_refused_without_blocking(tmp_path: Path) -> None:
    sdd, run_dir = _layout(tmp_path)
    _mkfifo_or_skip(run_dir / "journal.jsonl")

    result = _call_with_timeout(lambda: resolve_session_journal_path(sdd, _RUN_ID))

    assert result == (None, False)


def test_project_journal_refuses_hardlinked_and_directory_targets(tmp_path: Path) -> None:
    sdd, run_dir = _layout(tmp_path)
    sibling = EventJournal("cli-run-sibling", sdd)
    sibling.record("agent_message", text="SIBLING_SECRET")

    hardlink = run_dir / "journal.jsonl"
    _hardlink_or_skip(sibling.path, hardlink)
    with pytest.raises(OSError):
        project_journal_to_acp_updates(hardlink)

    dir_target = run_dir / "dir_journal.jsonl"
    dir_target.mkdir()
    with pytest.raises(OSError):
        project_journal_to_acp_updates(dir_target)


def test_project_journal_refuses_symlink_on_posix(tmp_path: Path) -> None:
    if not hasattr(os, "O_NOFOLLOW"):  # pragma: no cover - non-POSIX
        pytest.skip("os.O_NOFOLLOW is not available on this platform")
    sdd, run_dir = _layout(tmp_path)
    sibling = EventJournal("cli-run-sibling", sdd)
    sibling.record("agent_message", text="SIBLING_SECRET")
    link_path = run_dir / "journal.jsonl"
    _link_or_skip(link_path, sibling.path)

    with pytest.raises(OSError):
        project_journal_to_acp_updates(link_path)


def test_project_journal_refuses_fifo_without_blocking(tmp_path: Path) -> None:
    _sdd, run_dir = _layout(tmp_path)
    fifo_path = run_dir / "journal.jsonl"
    _mkfifo_or_skip(fifo_path)

    with pytest.raises(OSError):
        _call_with_timeout(lambda: project_journal_to_acp_updates(fifo_path))


def test_session_load_rejects_hardlinked_sibling_journal(tmp_path: Path) -> None:
    """ACP session/load must refuse a hardlinked sibling journal without streaming its payload."""
    foreign = EventJournal("cli-run-sibling", tmp_path / ".sdd")
    foreign.record("agent_message", text="SIBLING_RUN_SECRET_PAYLOAD")

    frames: list[dict[str, Any]] = []

    async def _publish(frame: dict[str, Any]) -> None:
        frames.append(frame)

    server1 = build_default_server(server_url=None, adapter_name="mock", stream_publisher=_publish)
    sid_hardlink = ""

    async def _setup_and_check_inmem() -> None:
        nonlocal sid_hardlink
        await server1.registry.dispatch(ACPRequestContext("initialize", 1), {"protocolVersion": 1})
        created = await server1.registry.dispatch(
            ACPRequestContext("session/new", 2),
            {"cwd": str(tmp_path), "mcpServers": []},
        )
        sid_hardlink = created["sessionId"]

        run_dir = tmp_path / ".sdd" / "runs" / sid_hardlink
        run_dir.mkdir(parents=True, exist_ok=True)
        _hardlink_or_skip(foreign.path, run_dir / "journal.jsonl")

        with pytest.raises(ACPSchemaError) as inmem_exc:
            await server1.registry.dispatch(
                ACPRequestContext("session/load", 3),
                {"sessionId": sid_hardlink, "cwd": str(tmp_path), "mcpServers": []},
            )
        assert inmem_exc.value.code == RESOURCE_NOT_FOUND

    asyncio.run(_setup_and_check_inmem())

    server2 = build_default_server(server_url=None, adapter_name="mock", stream_publisher=_publish)

    async def _check_persisted() -> None:
        await server2.registry.dispatch(ACPRequestContext("initialize", 1), {"protocolVersion": 1})
        with pytest.raises(ACPSchemaError) as disk_exc:
            await server2.registry.dispatch(
                ACPRequestContext("session/load", 2),
                {"sessionId": sid_hardlink, "cwd": str(tmp_path), "mcpServers": []},
            )
        assert disk_exc.value.code == RESOURCE_NOT_FOUND

    asyncio.run(_check_persisted())
    assert "SIBLING_RUN_SECRET_PAYLOAD" not in json.dumps(frames)


async def _fast_worker(_sess: Any, _prompt: str, _wd: Path, _cancel_ev: asyncio.Event) -> str:
    return "completed"


def _build_fast_embedded_server() -> Any:
    server = build_default_server(server_url=None, adapter_name="mock")
    runner = EmbeddedOrchestratorRunner(registry=server.registry, adapter_name="mock", worker_executor=_fast_worker)
    server.registry.prompt_runner = runner.run_prompt
    return server


async def _new_auto_session(server: Any, cwd: Path, req_id_base: int) -> str:
    created = await server.registry.dispatch(
        ACPRequestContext("session/new", req_id_base),
        {"cwd": str(cwd), "mcpServers": []},
    )
    sid: str = created["sessionId"]
    await server.registry.dispatch(
        ACPRequestContext("session/set_mode", req_id_base + 1),
        {"sessionId": sid, "modeId": "auto"},
    )
    return sid


def _install_open_swap_hook(
    monkeypatch: pytest.MonkeyPatch,
    target_path: Path,
    on_trigger: Callable[[], None],
    *,
    write_only: bool = False,
) -> dict[str, int]:
    """Trigger *on_trigger* once right before the first matching open of *target_path*.

    Hooks both ``os.open`` and ``Path.open`` so the exact same swap window fires
    whether the implementation opens via low-level descriptors or ``Path.open``.
    """
    state = {"triggers": 0}
    real_os_open = os.open
    real_path_open = Path.open
    target_resolved_parent = target_path.parent.resolve()

    def _matches(candidate: Any, dir_fd: Any = None) -> bool:
        try:
            p = Path(candidate)
        except TypeError:
            return False
        if p.name != target_path.name:
            return False
        if isinstance(dir_fd, int):
            try:
                dfd_st = os.fstat(dir_fd)
                tgt_st = target_resolved_parent.stat()
            except OSError:
                return False
            return (dfd_st.st_dev, dfd_st.st_ino) == (tgt_st.st_dev, tgt_st.st_ino)
        return p.parent.resolve() == target_resolved_parent

    def _patched_os_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        is_write = bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT))
        if state["triggers"] == 0 and _matches(path, kwargs.get("dir_fd")) and (not write_only or is_write):
            state["triggers"] += 1
            on_trigger()
        return real_os_open(path, flags, *args, **kwargs)

    def _patched_path_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        is_write = any(ch in mode for ch in ("a", "w", "+", "x"))
        if state["triggers"] == 0 and _matches(self) and (not write_only or is_write):
            state["triggers"] += 1
            on_trigger()
        return real_path_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(os, "open", _patched_os_open)
    monkeypatch.setattr(Path, "open", _patched_path_open)
    return state


def test_session_prompt_rejects_hardlinked_sibling_journal(tmp_path: Path) -> None:
    """ACP session/prompt must refuse a hardlinked sibling journal without appending to it."""
    sibling = EventJournal("cli-run-sibling", tmp_path / ".sdd")
    sibling.record("agent_message", text="SIBLING_CHAIN_ANCHOR")
    before_bytes = sibling.path.read_bytes()

    server = _build_fast_embedded_server()

    async def _run() -> None:
        await server.registry.dispatch(ACPRequestContext("initialize", 1), {"protocolVersion": 1})
        sid = await _new_auto_session(server, tmp_path, 2)

        run_dir = tmp_path / ".sdd" / "runs" / sid
        run_dir.mkdir(parents=True, exist_ok=True)
        _hardlink_or_skip(sibling.path, run_dir / "journal.jsonl")

        with pytest.raises(ACPSchemaError) as exc_info:
            await server.registry.dispatch(
                ACPRequestContext("session/prompt", 10),
                {"sessionId": sid, "prompt": [{"type": "text", "text": "append attempt"}]},
            )
        assert exc_info.value.code == INTERNAL_ERROR

    asyncio.run(_run())
    assert sibling.path.read_bytes() == before_bytes


def test_session_prompt_rejects_symlinked_sibling_journal(tmp_path: Path) -> None:
    """ACP session/prompt must refuse a symlink to a sibling run's journal without writing."""
    sibling = EventJournal("cli-run-sibling", tmp_path / ".sdd")
    sibling.record("agent_message", text="SIBLING_SYMLINK_ANCHOR")
    before_bytes = sibling.path.read_bytes()

    server = _build_fast_embedded_server()

    async def _run() -> None:
        await server.registry.dispatch(ACPRequestContext("initialize", 1), {"protocolVersion": 1})
        sid = await _new_auto_session(server, tmp_path, 2)

        run_dir = tmp_path / ".sdd" / "runs" / sid
        run_dir.mkdir(parents=True, exist_ok=True)
        _link_or_skip(run_dir / "journal.jsonl", Path("..") / "cli-run-sibling" / "journal.jsonl")

        with pytest.raises(ACPSchemaError) as exc_info:
            await server.registry.dispatch(
                ACPRequestContext("session/prompt", 10),
                {"sessionId": sid, "prompt": [{"type": "text", "text": "symlink append attempt"}]},
            )
        assert exc_info.value.code == INTERNAL_ERROR

    asyncio.run(_run())
    assert sibling.path.read_bytes() == before_bytes


def test_session_prompt_rejects_fifo_without_blocking_other_sessions(tmp_path: Path) -> None:
    """A FIFO journal must fail fast on session/prompt and leave other sessions responsive."""
    server = _build_fast_embedded_server()

    async def _run() -> None:
        await server.registry.dispatch(ACPRequestContext("initialize", 1), {"protocolVersion": 1})
        sid_fifo = await _new_auto_session(server, tmp_path, 2)
        sid_ok = await _new_auto_session(server, tmp_path, 4)

        fifo_dir = tmp_path / ".sdd" / "runs" / sid_fifo
        fifo_dir.mkdir(parents=True, exist_ok=True)
        fifo_path = fifo_dir / "journal.jsonl"
        _mkfifo_or_skip(fifo_path)

        # 1. Readerless FIFO: must not block on the event loop thread.
        with pytest.raises(ACPSchemaError) as exc_readerless:
            await server.registry.dispatch(
                ACPRequestContext("session/prompt", 10),
                {"sessionId": sid_fifo, "prompt": [{"type": "text", "text": "fifo prompt"}]},
            )
        assert exc_readerless.value.code == INTERNAL_ERROR

        # Healthy sibling session on the same ACP server still answers immediately.
        ok_first = await server.registry.dispatch(
            ACPRequestContext("session/prompt", 11),
            {"sessionId": sid_ok, "prompt": [{"type": "text", "text": "healthy session turn 1"}]},
        )
        assert ok_first["stopReason"] == "end_turn"
        assert (tmp_path / ".sdd" / "runs" / sid_ok / "journal.jsonl").is_file()

        # 2. Reader-held FIFO: O_WRONLY|O_NONBLOCK would open without ENXIO, so fstat must refuse.
        rfd = os.open(fifo_path, os.O_RDONLY | int(getattr(os, "O_NONBLOCK", 0)))
        try:
            with pytest.raises(ACPSchemaError) as exc_held:
                await server.registry.dispatch(
                    ACPRequestContext("session/prompt", 12),
                    {"sessionId": sid_fifo, "prompt": [{"type": "text", "text": "fifo held prompt"}]},
                )
            assert exc_held.value.code == INTERNAL_ERROR
            with contextlib.suppress(BlockingIOError):
                assert os.read(rfd, 64) == b""
        finally:
            os.close(rfd)

        ok_second = await server.registry.dispatch(
            ACPRequestContext("session/prompt", 13),
            {"sessionId": sid_ok, "prompt": [{"type": "text", "text": "healthy session turn 2"}]},
        )
        assert ok_second["stopReason"] == "end_turn"

    _call_with_timeout(lambda: asyncio.run(_run()), timeout=2.0)


def test_session_prompt_rejects_directory_named_journal(tmp_path: Path) -> None:
    """A directory at journal.jsonl must fail closed on both session/prompt and EventJournal.record."""
    server = _build_fast_embedded_server()
    sid_holder = ""

    async def _run() -> None:
        nonlocal sid_holder
        await server.registry.dispatch(ACPRequestContext("initialize", 1), {"protocolVersion": 1})
        sid_holder = await _new_auto_session(server, tmp_path, 2)

        dir_journal = tmp_path / ".sdd" / "runs" / sid_holder / "journal.jsonl"
        dir_journal.mkdir(parents=True, exist_ok=True)

        with pytest.raises(ACPSchemaError) as exc_info:
            await server.registry.dispatch(
                ACPRequestContext("session/prompt", 10),
                {"sessionId": sid_holder, "prompt": [{"type": "text", "text": "dir prompt"}]},
            )
        assert exc_info.value.code == INTERNAL_ERROR
        assert "refusing unsafe" in exc_info.value.message
        assert list(dir_journal.iterdir()) == []

    asyncio.run(_run())

    direct_journal = EventJournal(sid_holder, tmp_path / ".sdd")
    with pytest.raises(OSError):
        direct_journal.record("probe_event")


def test_session_load_rejects_leaf_swap_between_check_and_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Swapping journal.jsonl to a foreign single-link file between lstat and open must fail closed."""
    foreign = EventJournal("cli-run-foreign", tmp_path / ".sdd")
    foreign.record("agent_message", text="FOREIGN_SWAP_SECRET")

    frames: list[dict[str, Any]] = []

    async def _publish(frame: dict[str, Any]) -> None:
        frames.append(frame)

    server1 = build_default_server(server_url=None, adapter_name="mock", stream_publisher=_publish)
    sid = ""

    async def _setup() -> None:
        nonlocal sid
        await server1.registry.dispatch(ACPRequestContext("initialize", 1), {"protocolVersion": 1})
        created = await server1.registry.dispatch(
            ACPRequestContext("session/new", 2),
            {"cwd": str(tmp_path), "mcpServers": []},
        )
        sid = created["sessionId"]

    asyncio.run(_setup())

    legit = EventJournal(sid, tmp_path / ".sdd")
    legit.record("agent_message", text="LEGITIMATE_TURN")
    legit_backup = tmp_path / "legit_backup.jsonl"
    shutil.copyfile(legit.path, legit_backup)

    # 1. In-memory session/load with leaf swapped after resolve_session_journal_target lstat.
    staged1 = tmp_path / "staged_foreign_1.jsonl"
    shutil.copyfile(foreign.path, staged1)
    assert staged1.lstat().st_nlink == 1
    hook1 = _install_open_swap_hook(monkeypatch, legit.path, lambda: os.replace(staged1, legit.path))

    async def _load_inmem() -> None:
        with pytest.raises(ACPSchemaError) as exc_inmem:
            await server1.registry.dispatch(
                ACPRequestContext("session/load", 3),
                {"sessionId": sid, "cwd": str(tmp_path), "mcpServers": []},
            )
        assert exc_inmem.value.code == RESOURCE_NOT_FOUND

    asyncio.run(_load_inmem())
    assert hook1["triggers"] == 1

    # Restore legitimate file and verify persisted session/load rejects the same race too.
    shutil.copyfile(legit_backup, legit.path)
    staged2 = tmp_path / "staged_foreign_2.jsonl"
    shutil.copyfile(foreign.path, staged2)
    hook2 = _install_open_swap_hook(monkeypatch, legit.path, lambda: os.replace(staged2, legit.path))

    server2 = build_default_server(server_url=None, adapter_name="mock", stream_publisher=_publish)

    async def _load_persisted() -> None:
        await server2.registry.dispatch(ACPRequestContext("initialize", 1), {"protocolVersion": 1})
        with pytest.raises(ACPSchemaError) as exc_disk:
            await server2.registry.dispatch(
                ACPRequestContext("session/load", 2),
                {"sessionId": sid, "cwd": str(tmp_path), "mcpServers": []},
            )
        assert exc_disk.value.code == RESOURCE_NOT_FOUND

    asyncio.run(_load_persisted())
    assert hook2["triggers"] == 1
    assert "FOREIGN_SWAP_SECRET" not in json.dumps(frames)


def test_session_prompt_rejects_leaf_swap_before_resume_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Swapping journal.jsonl between preflight lstat and EventJournal.resume open must fail closed."""
    foreign = EventJournal("cli-run-foreign", tmp_path / ".sdd")
    foreign.record("agent_message", text="FOREIGN_RESUME_SWAP")
    staged = tmp_path / "staged_resume_foreign.jsonl"
    shutil.copyfile(foreign.path, staged)
    foreign_before = staged.read_bytes()

    server = _build_fast_embedded_server()
    sid = ""

    async def _setup() -> None:
        nonlocal sid
        await server.registry.dispatch(ACPRequestContext("initialize", 1), {"protocolVersion": 1})
        sid = await _new_auto_session(server, tmp_path, 2)

    asyncio.run(_setup())

    legit = EventJournal(sid, tmp_path / ".sdd")
    legit.record("agent_message", text="INITIAL_LEGIT")
    hook = _install_open_swap_hook(monkeypatch, legit.path, lambda: os.replace(staged, legit.path))

    async def _prompt() -> None:
        with pytest.raises(ACPSchemaError) as exc_info:
            await server.registry.dispatch(
                ACPRequestContext("session/prompt", 10),
                {"sessionId": sid, "prompt": [{"type": "text", "text": "swap before resume"}]},
            )
        assert exc_info.value.code == INTERNAL_ERROR

    asyncio.run(_prompt())
    assert hook["triggers"] == 1
    assert legit.path.read_bytes() == foreign_before


def test_session_prompt_rejects_leaf_swap_before_append_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Swapping journal.jsonl between EventJournal.resume and record() append must fail closed."""
    foreign = EventJournal("cli-run-foreign", tmp_path / ".sdd")
    foreign.record("agent_message", text="FOREIGN_APPEND_SWAP")
    staged = tmp_path / "staged_append_foreign.jsonl"
    shutil.copyfile(foreign.path, staged)
    foreign_before = staged.read_bytes()

    server = _build_fast_embedded_server()
    sid = ""

    async def _setup() -> None:
        nonlocal sid
        await server.registry.dispatch(ACPRequestContext("initialize", 1), {"protocolVersion": 1})
        sid = await _new_auto_session(server, tmp_path, 2)

    asyncio.run(_setup())

    legit = EventJournal(sid, tmp_path / ".sdd")
    legit.record("agent_message", text="INITIAL_LEGIT")
    hook = _install_open_swap_hook(
        monkeypatch,
        legit.path,
        lambda: os.replace(staged, legit.path),
        write_only=True,
    )

    async def _prompt() -> None:
        with pytest.raises(ACPSchemaError) as exc_info:
            await server.registry.dispatch(
                ACPRequestContext("session/prompt", 10),
                {"sessionId": sid, "prompt": [{"type": "text", "text": "swap before append"}]},
            )
        assert exc_info.value.code == INTERNAL_ERROR

    asyncio.run(_prompt())
    assert hook["triggers"] == 1
    assert legit.path.read_bytes() == foreign_before


def test_session_prompt_rejects_journal_planted_after_empty_preflight(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Planting a journal after preflight observed no file must be refused via O_EXCL / must_not_exist."""
    foreign = EventJournal("cli-run-foreign", tmp_path / ".sdd")
    foreign.record("agent_message", text="FOREIGN_PLANTED_AFTER_CHECK")
    staged = tmp_path / "staged_planted_foreign.jsonl"
    shutil.copyfile(foreign.path, staged)
    foreign_before = staged.read_bytes()

    server = _build_fast_embedded_server()
    sid = ""

    async def _setup() -> None:
        nonlocal sid
        await server.registry.dispatch(ACPRequestContext("initialize", 1), {"protocolVersion": 1})
        sid = await _new_auto_session(server, tmp_path, 2)

    asyncio.run(_setup())

    target_journal = (tmp_path / ".sdd" / "runs" / sid).resolve() / "journal.jsonl"

    def _plant() -> None:
        target_journal.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staged, target_journal)

    hook = _install_open_swap_hook(monkeypatch, target_journal, _plant, write_only=True)

    async def _prompt() -> None:
        with pytest.raises(ACPSchemaError) as exc_info:
            await server.registry.dispatch(
                ACPRequestContext("session/prompt", 10),
                {"sessionId": sid, "prompt": [{"type": "text", "text": "planted before first create"}]},
            )
        assert exc_info.value.code == INTERNAL_ERROR

    asyncio.run(_prompt())
    assert hook["triggers"] == 1
    assert target_journal.read_bytes() == foreign_before


def test_no_nofollow_platform_fallback_refuses_symlink_read_and_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When os.O_NOFOLLOW is absent (0), projection and low-level read/append fallbacks refuse symlinks."""
    from bernstein.core.replay.journal import (
        UnsafeJournalError,
        _open_verified_append_fd,
        _open_verified_read_fd,
    )

    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    sibling = EventJournal("cli-run-sibling", tmp_path / ".sdd")
    sibling.record("agent_message", text="SIBLING_NOFOLLOW_ZERO_SECRET")
    before_bytes = sibling.path.read_bytes()

    victim_dir = tmp_path / ".sdd" / "runs" / "victim-run"
    victim_dir.mkdir(parents=True, exist_ok=True)
    link_path = victim_dir / "journal.jsonl"
    _link_or_skip(link_path, sibling.path)

    with pytest.raises(OSError):
        project_journal_to_acp_updates(link_path)

    with pytest.raises(UnsafeJournalError):
        _open_verified_read_fd(link_path)

    with pytest.raises(UnsafeJournalError):
        _open_verified_append_fd(link_path)

    assert sibling.path.read_bytes() == before_bytes


def test_cross_run_redirect_junction_zero_inode_ancestor_swap_and_caps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B1/S1/S2/S4/S5/S6 regression: sibling redirect, ancestor swap on create, zero inode, leak, size cap."""
    from bernstein.core.protocols.acp.session import resolve_session_journal_target
    from bernstein.core.replay.journal import (
        UnsafeJournalError,
        _open_verified_append_fd,
        _open_verified_read_fd,
        run_journal_path,
    )

    sdd = tmp_path / ".sdd"
    sibling = EventJournal("sibling-run", sdd)
    sibling.record("agent_message", text="SIBLING_SECRET")
    sibling_before = sibling.path.read_bytes()

    # B1 (a): Even if is_symlink() is False (like a Windows junction), canonical name pin refuses
    # a run directory whose resolve() lands on a sibling run directory!
    victim_dir = sdd / "runs" / "victim-run"
    victim_dir.mkdir(parents=True, exist_ok=True)
    real_resolve = Path.resolve

    def _junction_resolve(self: Path, *args: Any, **kwargs: Any) -> Path:
        if self == victim_dir:
            return real_resolve(sdd / "runs" / "sibling-run", *args, **kwargs)
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", _junction_resolve)
    assert resolve_session_journal_target(sdd, "victim-run") == (None, None, False)
    with pytest.raises(ValueError):
        run_journal_path(sdd, "victim-run")
    monkeypatch.setattr(Path, "resolve", real_resolve)

    # B1 (b): Simulated Windows junction via os.path.isjunction returning True is refused immediately.
    monkeypatch.setattr(os.path, "isjunction", lambda p: Path(p) == victim_dir, raising=False)
    assert resolve_session_journal_target(sdd, "victim-run") == (None, None, False)
    with pytest.raises(ValueError):
        run_journal_path(sdd, "victim-run")
    monkeypatch.undo()

    # S2: st_ino == 0 fails closed on expected_inode and strict append.
    with pytest.raises(UnsafeJournalError, match="zero"):
        _open_verified_read_fd(sibling.path, expected_inode=(1, 0))
    with pytest.raises(UnsafeJournalError, match="zero"):
        _open_verified_append_fd(sibling.path, expected_inode=(1, 0), strict_errors=True)

    # S5: Oversized sparse file fails closed before raw_file.read().
    oversize_dir = tmp_path / "oversize_ws" / ".sdd" / "runs" / "big-run"
    oversize_dir.mkdir(parents=True)
    big_jpath = oversize_dir / "journal.jsonl"
    big_jpath.write_bytes(b"x" * 512)
    with pytest.raises(UnsafeJournalError, match="exceeds 128-byte read cap"):
        EventJournal.resume("big-run", tmp_path / "oversize_ws" / ".sdd", max_bytes=128)

    # S1 + S4 + S6: Swapping .sdd/runs to an outside symlink right before first O_EXCL create
    # fails closed via dir_fd O_NOFOLLOW, leaks no path/inode to ACP client, and leaves active_task_id None.
    if hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY") and os.open in os.supports_dir_fd:
        ws = tmp_path / "create_swap_ws"
        ws.mkdir()
        outside_runs = tmp_path / "outside_runs"
        outside_runs.mkdir()
        server = _build_fast_embedded_server()

        async def _run_create_swap() -> None:
            await server.registry.dispatch(ACPRequestContext("initialize", 1), {"protocolVersion": 1})
            sid = await _new_auto_session(server, ws, 2)
            sess_obj = await server.registry.sessions.get(sid)
            assert sess_obj is not None

            journal_strict = EventJournal.resume(sid, ws / ".sdd", must_not_exist=True, strict_identity=True)
            # Swap ws/.sdd/runs to a symlink pointing outside before the first record() create!
            shutil.rmtree(ws / ".sdd" / "runs")
            (ws / ".sdd" / "runs").symlink_to(outside_runs, target_is_directory=True)
            with pytest.raises(UnsafeJournalError):
                journal_strict.record("user_prompt", text="should not land outside")
            assert list(outside_runs.iterdir()) == []

            # And session/prompt against that symlinked .sdd/runs leaves active_task_id None and hides fs path.
            with pytest.raises(ACPSchemaError) as acp_exc:
                await server.registry.dispatch(
                    ACPRequestContext("session/prompt", 10),
                    {"sessionId": sid, "prompt": [{"type": "text", "text": "probe"}]},
                )
            assert acp_exc.value.code == INTERNAL_ERROR
            assert str(ws) not in acp_exc.value.message
            assert sess_obj.active_task_id is None

        asyncio.run(_run_create_swap())

    assert sibling.path.read_bytes() == sibling_before


def test_bounded_read_enforced_when_fstat_is_small_and_non_strict_resume_unbounded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B-R2-1 / S-R2-1 / S-R2-2 regression: streaming read bound defeats ftruncate race."""
    from bernstein.core.replay.journal import UnsafeJournalError

    sdd = tmp_path / ".sdd"
    race_dir = sdd / "runs" / "race-run"
    race_dir.mkdir(parents=True)
    race_jpath = race_dir / "journal.jsonl"
    race_jpath.write_bytes(b"0" * 512)
    target_ino = race_jpath.stat().st_ino

    real_fstat = os.fstat

    def _spoofed_small_fstat(fd: int) -> os.stat_result:
        st = real_fstat(fd)
        if st.st_ino == target_ino:
            vals = list(st)
            vals[6] = 16  # st_size = 16 (< 128), while actual file has 512 bytes!
            return os.stat_result(vals)
        return st

    monkeypatch.setattr(os, "fstat", _spoofed_small_fstat)

    # B-R2-1: Even though fstat reported st_size=16, streaming read stops at 129 bytes and refuses!
    with pytest.raises(UnsafeJournalError, match="exceeds 128-byte read cap during read"):
        EventJournal.resume("race-run", sdd, max_bytes=128)

    with pytest.raises(OSError, match="exceeds 128-byte read cap during read"):
        project_journal_to_acp_updates(race_jpath, max_file_bytes=128, sdd_dir=sdd, run_id="race-run")

    monkeypatch.setattr(os, "fstat", real_fstat)

    # S-R2-1 / N-R3-1: Lower MAX_JOURNAL_READ_BYTES to 64 and prove non-strict resume stays unbounded
    # while strict_identity=True enforces the default ceiling!
    monkeypatch.setattr("bernstein.core.replay.journal.MAX_JOURNAL_READ_BYTES", 64)
    valid_sdd = tmp_path / "valid_sdd"
    j_writer = EventJournal("normal-run", valid_sdd)
    j_writer.record("step", payload="x" * 200)
    assert j_writer.path.stat().st_size > 64
    resumed = EventJournal.resume("normal-run", valid_sdd)
    assert resumed.event_count() == 1
    with pytest.raises(UnsafeJournalError, match="exceeds 64-byte read cap"):
        EventJournal.resume("normal-run", valid_sdd, strict_identity=True)

    # S-R2-2 / R3-1: Oversized (>64-char) run_id passed to project_journal_to_acp_updates raises OSError, not ValueError.
    long_id = "r" * 80
    long_jpath = valid_sdd / "runs" / long_id / "journal.jsonl"
    with pytest.raises(OSError):
        project_journal_to_acp_updates(long_jpath, sdd_dir=valid_sdd, run_id=long_id)


def test_windows_fallback_code_path_refuses_long_run_id_and_reparse_on_load_and_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3-1 & S-R2-3 portable verification: exercise the non-dir_fd / O_NOFOLLOW==0 fallback live on all OSes."""
    import bernstein.core.replay.journal as journal_mod

    monkeypatch.setattr(journal_mod, "_supports_posix_dir_fd_walk", lambda: False)
    monkeypatch.setattr(os, "O_NOFOLLOW", 0, raising=False)

    sdd = tmp_path / ".sdd"
    # 1. R3-1: 80-char run_id MUST raise OSError even when _supports_posix_dir_fd_walk() is False and O_NOFOLLOW == 0!
    long_id = "w" * 80
    with pytest.raises(OSError):
        project_journal_to_acp_updates(sdd / "runs" / long_id / "journal.jsonl", sdd_dir=sdd, run_id=long_id)

    # 2. Simulated NTFS directory junction on victim run directory is refused on both session/load and session/prompt.
    sibling = EventJournal("sibling-win-sim", sdd)
    sibling.record("agent_message", text="WIN_FALLBACK_SIBLING_SECRET")
    sibling_before = sibling.path.read_bytes()

    frames: list[dict[str, Any]] = []

    async def _pub(frame: dict[str, Any]) -> None:
        frames.append(frame)

    server = build_default_server(server_url=None, adapter_name="mock", stream_publisher=_pub)
    runner = EmbeddedOrchestratorRunner(registry=server.registry, adapter_name="mock", worker_executor=_fast_worker)
    server.registry.prompt_runner = runner.run_prompt

    async def _run_fallback() -> None:
        await server.registry.dispatch(ACPRequestContext("initialize", 1), {"protocolVersion": 1})
        sid = await _new_auto_session(server, tmp_path, 2)
        victim_dir = sdd / "runs" / sid
        victim_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(sibling.path, victim_dir / "journal.jsonl")

        monkeypatch.setattr(
            os.path,
            "isjunction",
            lambda p: Path(p) == victim_dir,
            raising=False,
        )

        with pytest.raises(ACPSchemaError) as load_exc:
            await server.registry.dispatch(
                ACPRequestContext("session/load", 10),
                {"sessionId": sid, "cwd": str(tmp_path), "mcpServers": []},
            )
        assert load_exc.value.code == RESOURCE_NOT_FOUND

        with pytest.raises(ACPSchemaError) as prompt_exc:
            await server.registry.dispatch(
                ACPRequestContext("session/prompt", 11),
                {"sessionId": sid, "prompt": [{"type": "text", "text": "junction append attempt"}]},
            )
        assert prompt_exc.value.code == INTERNAL_ERROR

    asyncio.run(_run_fallback())
    assert "WIN_FALLBACK_SIBLING_SECRET" not in json.dumps(frames)
    assert sibling.path.read_bytes() == sibling_before


@pytest.mark.skipif(os.name != "nt", reason="Real NTFS directory junction requires Windows")
def test_windows_real_directory_junction_refused(tmp_path: Path) -> None:
    """S-R2-3: Real Windows directory junction pointing at a sibling run is refused across load and prompt."""
    import _winapi  # type: ignore[import-not-found]

    from bernstein.core.protocols.acp.session import resolve_session_journal_target
    from bernstein.core.replay.journal import run_journal_path

    sdd = tmp_path / ".sdd"
    sibling = EventJournal("sibling-win", sdd)
    sibling.record("agent_message", text="WIN_SIBLING")
    before_bytes = sibling.path.read_bytes()

    server = _build_fast_embedded_server()

    async def _run_win() -> None:
        await server.registry.dispatch(ACPRequestContext("initialize", 1), {"protocolVersion": 1})
        sid = await _new_auto_session(server, tmp_path, 2)
        junction_dir = sdd / "runs" / sid
        if junction_dir.exists():
            shutil.rmtree(junction_dir)
        _winapi.CreateJunction(str(sdd / "runs" / "sibling-win"), str(junction_dir))

        assert resolve_session_journal_target(sdd, sid) == (None, None, False)
        with pytest.raises(ValueError):
            run_journal_path(sdd, sid)

        with pytest.raises(ACPSchemaError) as load_exc:
            await server.registry.dispatch(
                ACPRequestContext("session/load", 10),
                {"sessionId": sid, "cwd": str(tmp_path), "mcpServers": []},
            )
        assert load_exc.value.code == RESOURCE_NOT_FOUND

        with pytest.raises(ACPSchemaError) as prompt_exc:
            await server.registry.dispatch(
                ACPRequestContext("session/prompt", 11),
                {"sessionId": sid, "prompt": [{"type": "text", "text": "win junction prompt"}]},
            )
        assert prompt_exc.value.code == INTERNAL_ERROR

    asyncio.run(_run_win())
    assert sibling.path.read_bytes() == before_bytes
