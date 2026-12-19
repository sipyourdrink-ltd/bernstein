"""Tests for bernstein.core.persistence.anchored_read - per-component opens."""

from __future__ import annotations

import errno
import os
import sys
import threading
from typing import TYPE_CHECKING

import pytest

from bernstein.core.persistence.anchored_read import (
    ANCHORED_OPEN_SUPPORTED,
    CONTAINED_READ_SUPPORTED,
    ContainedDirectoryError,
    ContainedEscapeError,
    ContainedIrregularFileError,
    ContainedMissingError,
    ContainedOversizeError,
    ContainedReadUnsupportedError,
    ContainedUnstableError,
    open_anchored,
    read_contained_regular_file,
)

if TYPE_CHECKING:
    from pathlib import Path


def _read_all(fd: int) -> bytes:
    with os.fdopen(fd, "rb") as handle:
        return handle.read()


def _open_fd_count() -> int:
    """Count this process's open descriptors, for leak assertions.

    ``/proc/self/fd`` on Linux, ``/dev/fd`` on macOS and the BSDs; -1 where
    neither exists, which the caller turns into a skip.
    """
    for fd_dir in ("/proc/self/fd", "/dev/fd"):
        if os.path.isdir(fd_dir):
            return len(os.listdir(fd_dir))
    return -1


class TestComponentValidation:
    def test_requires_at_least_one_component(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="at least one path component"):
            open_anchored(tmp_path, flags=os.O_RDONLY)

    @pytest.mark.parametrize("component", ["", ".", "..", "a/b", "sub/"])
    def test_rejects_anything_that_is_not_a_single_name(
        self,
        tmp_path: Path,
        component: str,
    ) -> None:
        """Traversal is refused as a programming error rather than resolved. A
        component that could contain a separator would let the caller walk back
        out of the root the walk exists to anchor on."""
        with pytest.raises(ValueError, match="single names"):
            open_anchored(tmp_path, component, flags=os.O_RDONLY)


class TestAnchoredOpen:
    def test_reads_a_file_below_the_root(self, tmp_path: Path) -> None:
        (tmp_path / "ab").mkdir()
        (tmp_path / "ab" / "blob").write_bytes(b"payload")
        assert _read_all(open_anchored(tmp_path, "ab", "blob", flags=os.O_RDONLY)) == b"payload"

    def test_missing_final_component_raises_enoent(self, tmp_path: Path) -> None:
        (tmp_path / "ab").mkdir()
        with pytest.raises(FileNotFoundError):
            open_anchored(tmp_path, "ab", "blob", flags=os.O_RDONLY)

    def test_missing_intermediate_component_raises_enoent(self, tmp_path: Path) -> None:
        """A caller that treats FileNotFoundError as a miss has to see one from
        an absent parent too, or a missing shard becomes a hard error."""
        with pytest.raises(FileNotFoundError):
            open_anchored(tmp_path, "ab", "blob", flags=os.O_RDONLY)


@pytest.mark.skipif(sys.platform.startswith("win"), reason="POSIX symlink and FIFO semantics")
@pytest.mark.skipif(not ANCHORED_OPEN_SUPPORTED, reason="needs dir_fd and O_NOFOLLOW")
class TestRefusals:
    """What the open refuses: symlinked components, and types the caller said
    it would not accept. The two are separate defences against one outcome --
    a read that lands somewhere it should not, or never returns at all."""

    def test_refuses_a_symlinked_final_component(self, tmp_path: Path) -> None:
        (tmp_path / "ab").mkdir()
        target = tmp_path / "elsewhere"
        target.write_bytes(b"attacker bytes")
        (tmp_path / "ab" / "blob").symlink_to(target)
        with pytest.raises(OSError) as excinfo:
            open_anchored(tmp_path, "ab", "blob", flags=os.O_RDONLY)
        assert excinfo.value.errno == errno.ELOOP

    def test_refuses_a_symlinked_intermediate_component(self, tmp_path: Path) -> None:
        """The component O_NOFOLLOW alone never covered.

        The errno is platform-dependent and deliberately not pinned: Linux
        reports ELOOP for a refused symlink, while macOS and the BSDs report
        ENOTDIR when O_DIRECTORY is also set. Both mean the link was not
        traversed - the target here *is* a directory, so ENOTDIR can only come
        from refusing the link itself. What must hold everywhere is that the
        failure is not a FileNotFoundError, since callers read that as absence.
        """
        decoy = tmp_path / "decoy"
        decoy.mkdir()
        (decoy / "blob").write_bytes(b"attacker bytes")
        (tmp_path / "ab").symlink_to(decoy, target_is_directory=True)
        with pytest.raises(OSError) as excinfo:
            open_anchored(tmp_path, "ab", "blob", flags=os.O_RDONLY)
        assert not isinstance(excinfo.value, FileNotFoundError)
        assert excinfo.value.errno in {errno.ELOOP, errno.ENOTDIR}

    def test_follows_a_symlinked_root(self, tmp_path: Path) -> None:
        """The root is the trust anchor and is opened normally - a symlinked
        root is where the operator chose to put the store."""
        real = tmp_path / "real"
        (real / "ab").mkdir(parents=True)
        (real / "ab" / "blob").write_bytes(b"payload")
        linked = tmp_path / "linked"
        linked.symlink_to(real, target_is_directory=True)
        assert _read_all(open_anchored(linked, "ab", "blob", flags=os.O_RDONLY)) == b"payload"

    def test_a_file_in_place_of_a_directory_is_enotdir(self, tmp_path: Path) -> None:
        (tmp_path / "ab").write_bytes(b"not a directory")
        with pytest.raises(NotADirectoryError):
            open_anchored(tmp_path, "ab", "blob", flags=os.O_RDONLY)

    def test_a_fifo_is_refused_without_stalling(self, tmp_path: Path) -> None:
        """No symlink is involved: a FIFO at the name blocks a plain open until
        a writer appears, which is the reader stall the symlink work is meant
        to prevent, reached by another route. The open must go non-blocking and
        the type must be rejected on the descriptor.

        The test would hang rather than fail if this regressed, so it runs
        under a timeout - a hang is the defect, and a hanging test suite
        reports it as badly as no test at all."""
        (tmp_path / "ab").mkdir()
        os.mkfifo(tmp_path / "ab" / "blob")

        finished = threading.Event()
        result: list[BaseException | None] = []

        def attempt() -> None:
            try:
                open_anchored(
                    tmp_path,
                    "ab",
                    "blob",
                    flags=os.O_RDONLY,
                    require_regular_file=True,
                )
                result.append(None)
            except BaseException as exc:
                result.append(exc)
            finished.set()

        threading.Thread(target=attempt, daemon=True).start()
        assert finished.wait(timeout=10), "open_anchored stalled on a FIFO"
        assert isinstance(result[0], OSError)
        assert result[0].errno == errno.EINVAL

    def test_a_directory_in_place_of_the_blob_is_refused(self, tmp_path: Path) -> None:
        (tmp_path / "ab" / "blob").mkdir(parents=True)
        with pytest.raises(OSError) as excinfo:
            open_anchored(
                tmp_path,
                "ab",
                "blob",
                flags=os.O_RDONLY,
                require_regular_file=True,
            )
        assert excinfo.value.errno == errno.EINVAL

    def test_a_regular_file_is_unaffected_by_the_type_check(self, tmp_path: Path) -> None:
        """The guard must not cost a legitimate read."""
        (tmp_path / "ab").mkdir()
        (tmp_path / "ab" / "blob").write_bytes(b"payload")
        fd = open_anchored(
            tmp_path,
            "ab",
            "blob",
            flags=os.O_RDONLY,
            require_regular_file=True,
        )
        assert _read_all(fd) == b"payload"

    def test_refusing_a_type_leaks_no_descriptors(self, tmp_path: Path) -> None:
        """The rejected descriptor is closed before the raise."""
        before = _open_fd_count()
        if before < 0:
            pytest.skip("no /proc/self/fd or /dev/fd on this platform")
        (tmp_path / "ab" / "blob").mkdir(parents=True)
        for _ in range(50):
            with pytest.raises(OSError):
                open_anchored(
                    tmp_path,
                    "ab",
                    "blob",
                    flags=os.O_RDONLY,
                    require_regular_file=True,
                )
        assert _open_fd_count() == before

    def test_refused_walk_leaks_no_descriptors(self, tmp_path: Path) -> None:
        """Every intermediate descriptor is closed on the way out, including the
        one held when the refusal fires. A walk that leaks here would exhaust
        the table under exactly the condition it is meant to survive."""
        before = _open_fd_count()
        if before < 0:
            pytest.skip("no /proc/self/fd on this platform")
        decoy = tmp_path / "decoy"
        decoy.mkdir()
        (tmp_path / "ab").symlink_to(decoy, target_is_directory=True)
        for _ in range(50):
            with pytest.raises(OSError):
                open_anchored(tmp_path, "ab", "blob", flags=os.O_RDONLY)
        assert _open_fd_count() == before


@pytest.mark.skipif(sys.platform.startswith("win"), reason="POSIX symlink and FIFO semantics")
@pytest.mark.skipif(not CONTAINED_READ_SUPPORTED, reason="needs dir_fd, readlink(dir_fd), and O_NOFOLLOW")
class TestContainedRegularFileRead:
    def test_reads_nested_regular_file_and_within_root_symlinks(self, tmp_path: Path) -> None:
        root = tmp_path / "workdir"
        (root / "real" / "sub").mkdir(parents=True)
        (root / "real" / "sub" / "report.md").write_bytes(b"verified payload")
        (root / "rel_out").symlink_to("real/sub")
        (root / "abs_out").symlink_to(root / "real" / "sub", target_is_directory=True)

        assert read_contained_regular_file(root, "real/sub/report.md") == b"verified payload"
        assert read_contained_regular_file(root, "rel_out/report.md") == b"verified payload"
        assert read_contained_regular_file(root, "abs_out/report.md") == b"verified payload"

    def test_refuses_symlink_hopping_above_root_or_looping(self, tmp_path: Path) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "secret.md").write_bytes(b"outside secret")
        root = tmp_path / "workdir"
        (root / "nested").mkdir(parents=True)
        (root / "nested" / "escape").symlink_to("../../outside")
        (root / "loop_a").symlink_to("loop_b")
        (root / "loop_b").symlink_to("loop_a")

        with pytest.raises(ContainedEscapeError):
            read_contained_regular_file(root, "nested/escape/secret.md")
        with pytest.raises(ContainedEscapeError, match="symbolic link hops"):
            read_contained_regular_file(root, "loop_a/report.md")

    def test_deterministic_component_swap_at_every_hop_never_reads_outside_bytes(self, tmp_path: Path) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "report.md").write_bytes(b"OUTSIDE FIXTURE")
        (outside / "nested").mkdir()
        (outside / "nested" / "report.md").write_bytes(b"OUTSIDE FIXTURE")

        for target_step in (0, 1, 2):
            root = tmp_path / f"work-{target_step}"
            (root / "out" / "nested").mkdir(parents=True)
            (root / "out" / "nested" / "report.md").write_bytes(b"INSIDE FIXTURE")

            def swap_at_step(step: int, _comp: str, *, root_dir: Path = root, ts: int = target_step) -> None:
                if step != ts:
                    return
                if ts == 0:
                    moved = tmp_path / f"moved-out-{ts}"
                    (root_dir / "out").rename(moved)
                    (root_dir / "out").symlink_to(outside, target_is_directory=True)
                elif ts == 1:
                    moved = tmp_path / f"moved-nested-{ts}"
                    (root_dir / "out" / "nested").rename(moved)
                    (root_dir / "out" / "nested").symlink_to(outside, target_is_directory=True)
                else:
                    (root_dir / "out" / "nested" / "report.md").unlink()
                    (root_dir / "out" / "nested" / "report.md").symlink_to(outside / "report.md")

            with pytest.raises(ContainedEscapeError):
                read_contained_regular_file(
                    root,
                    "out/nested/report.md",
                    _before_step=swap_at_step,
                )

    def test_refuses_hardlink_fifo_directory_oversize_and_concurrent_write_without_fd_leak(
        self, tmp_path: Path
    ) -> None:
        outside_file = tmp_path / "outside.txt"
        outside_file.write_bytes(b"outside")
        root = tmp_path / "workdir"
        (root / "out" / "dir_target").mkdir(parents=True)
        os.link(outside_file, root / "out" / "hardlinked.txt")
        os.mkfifo(root / "out" / "pipe.fifo")
        (root / "out" / "big.bin").write_bytes(b"x" * 128)
        changing = root / "out" / "changing.txt"
        changing.write_bytes(b"initial")

        before = _open_fd_count()
        for _ in range(20):
            with pytest.raises(ContainedEscapeError, match="hardlink"):
                read_contained_regular_file(root, "out/hardlinked.txt")
            with pytest.raises(ContainedIrregularFileError):
                read_contained_regular_file(root, "out/pipe.fifo")
            with pytest.raises(ContainedDirectoryError):
                read_contained_regular_file(root, "out/dir_target")
            with pytest.raises(ContainedOversizeError):
                read_contained_regular_file(root, "out/big.bin", max_bytes=64)
            with pytest.raises(ContainedMissingError):
                read_contained_regular_file(root, "out/missing.txt")

        def mutate_mid_read() -> None:
            with changing.open("ab") as handle:
                handle.write(b"-appended")

        with pytest.raises(ContainedUnstableError, match="changed while being read"):
            read_contained_regular_file(root, "out/changing.txt", _during_read=mutate_mid_read)

        if before >= 0:
            assert _open_fd_count() == before

    def test_unsupported_platform_policy_is_explicit(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        import bernstein.core.persistence.anchored_read as ar

        (tmp_path / "report.md").write_bytes(b"fallback ok")
        monkeypatch.setattr(ar, "CONTAINED_READ_SUPPORTED", False)

        with pytest.raises(ContainedReadUnsupportedError, match="not supported"):
            read_contained_regular_file(tmp_path, "report.md", strict_containment=True)
        assert read_contained_regular_file(tmp_path, "report.md", strict_containment=False) == b"fallback ok"

    def test_bounds_depth_steps_and_closes_all_fds_on_multilevel_refusals(self, tmp_path: Path) -> None:
        """B1/S4 regression: deep-tree symlinks, step ceiling, abs-root climb, socket, and non-dir root."""
        import socket

        from bernstein.core.persistence.anchored_read import MAX_CONTAINED_DEPTH

        root = tmp_path / "workdir"
        root.mkdir()

        # 1. Deep directory chain exceeding MAX_CONTAINED_DEPTH fails closed without exhausting RLIMIT_NOFILE.
        cur = root
        for i in range(MAX_CONTAINED_DEPTH + 8):
            cur = cur / f"d{i}"
            cur.mkdir()
        (cur / "report.md").write_bytes(b"too deep")
        deep_rel = "/".join(f"d{i}" for i in range(MAX_CONTAINED_DEPTH + 8)) + "/report.md"
        (root / "deep_link").symlink_to(deep_rel)

        before = _open_fd_count()
        assert before >= 0, "expected /proc/self/fd or /dev/fd on POSIX"

        with pytest.raises(ContainedEscapeError, match="maximum directory depth"):
            read_contained_regular_file(root, "deep_link")
        assert _open_fd_count() == before

        # 2. Step ceiling via chained short symlinks (32 hops <= MAX_SYMLINK_HOPS=40, 32*70=2240 > MAX_CONTAINED_STEPS=2048).
        (root / "sub").mkdir()
        (root / "sub" / "ok.md").write_bytes(b"ok")
        for hop_i in range(32):
            nxt = f"b{hop_i + 1}" if hop_i < 31 else "ok.md"
            (root / "sub" / f"b{hop_i}").symlink_to("../sub/" * 35 + nxt)
        with pytest.raises(ContainedEscapeError, match="path-resolution steps"):
            read_contained_regular_file(root, "sub/b0")
        assert _open_fd_count() == before

        # 3. Multi-level walk failing on intermediate escape, hop limit, and non-directory intermediate file.
        outside = tmp_path / "outside"
        outside.mkdir()
        (root / "a" / "b").mkdir(parents=True)
        (root / "a" / "b" / "esc").symlink_to(outside, target_is_directory=True)
        (root / "a" / "b" / "self_loop").symlink_to("self_loop")
        (root / "a" / "b" / "plain_file").write_bytes(b"not a dir")
        (root / "abs_climb").symlink_to(f"{root.resolve()}/a/../../outside/secret.md")
        (root / "abs_root").symlink_to(str(root.resolve()))

        for _ in range(10):
            with pytest.raises(ContainedEscapeError):
                read_contained_regular_file(root, "a/b/esc/secret.md")
            with pytest.raises(ContainedEscapeError, match="symbolic link hops"):
                read_contained_regular_file(root, "a/b/self_loop/x.md")
            with pytest.raises(ContainedIrregularFileError):
                read_contained_regular_file(root, "a/b/plain_file/x.md")
            with pytest.raises(ContainedEscapeError):
                read_contained_regular_file(root, "abs_climb")
            with pytest.raises(ContainedDirectoryError):
                read_contained_regular_file(root, "abs_root")
        assert _open_fd_count() == before

        # 4. Root that is a regular file raises ContainedIrregularFileError.
        file_root = tmp_path / "not_a_dir.txt"
        file_root.write_bytes(b"x")
        with pytest.raises(ContainedIrregularFileError):
            read_contained_regular_file(file_root, "report.md")

        # 5. Final component that is a Unix domain socket fails closed without leaking descriptors.
        sock_dir = type(tmp_path)("/tmp") / f"br1-sock-{os.getpid()}"
        sock_dir.mkdir(exist_ok=True)
        sock_path = sock_dir / "s.sock"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            if sock_path.exists():
                sock_path.unlink()
            srv.bind(str(sock_path))
            with pytest.raises((ContainedIrregularFileError, OSError)):
                read_contained_regular_file(sock_dir, "s.sock")
        finally:
            srv.close()
            if sock_path.exists():
                sock_path.unlink()
            if sock_dir.exists():
                sock_dir.rmdir()
        assert _open_fd_count() == before
