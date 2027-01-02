"""Unit tests for RovoAdapter spawn/name."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from bernstein.core.models import ModelConfig

from bernstein.adapters.rovo import RovoAdapter
from tests.unit._adapter_test_helpers import inner_cmd, make_popen_mock

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


pytestmark = pytest.mark.usefixtures("no_watchdog_threads")


def _which_only(*binaries: str) -> Callable[[str], str | None]:
    """Return a ``shutil.which`` stub that resolves only ``binaries``."""

    def stub(name: str) -> str | None:
        return f"/usr/local/bin/{name}" if name in binaries else None

    return stub


class TestRovoAdapterSpawn:
    """RovoAdapter.spawn() builds the run command for whichever CLI is installed."""

    @pytest.mark.parametrize(
        ("on_path", "expected_prefix"),
        [
            pytest.param(("rovo",), ["rovo", "run"], id="rovo-only"),
            pytest.param(("rovo", "acli"), ["rovo", "run"], id="rovo-preferred-over-acli"),
            pytest.param(("acli",), ["acli", "rovodev", "run"], id="acli-only-fallback"),
            pytest.param((), ["rovo", "run"], id="neither-names-rovo"),
        ],
    )
    def test_spawn_builds_run_command(
        self,
        tmp_path: Path,
        on_path: tuple[str, ...],
        expected_prefix: list[str],
    ) -> None:
        adapter = RovoAdapter()
        proc_mock = make_popen_mock(pid=700)
        with (
            patch("bernstein.adapters.rovo.shutil.which", side_effect=_which_only(*on_path)),
            patch("bernstein.adapters.rovo.subprocess.Popen", return_value=proc_mock) as popen,
        ):
            adapter.spawn(
                prompt="fix the bug",
                workdir=tmp_path,
                model_config=ModelConfig(model="sonnet", effort="high"),
                session_id="rovo-s1",
            )
        assert inner_cmd(popen.call_args.args[0]) == [*expected_prefix, "--yolo", "fix the bug"]


class TestRovoSpawnMissingBinary:
    def test_spawn_translates_missing_cli(self, tmp_path: Path) -> None:
        adapter = RovoAdapter()
        with (
            patch("bernstein.adapters.rovo.shutil.which", side_effect=_which_only()),
            patch(
                "bernstein.adapters.rovo.subprocess.Popen",
                side_effect=FileNotFoundError("No such file"),
            ),
            pytest.raises(RuntimeError) as excinfo,
        ):
            adapter.spawn(
                prompt="hello",
                workdir=tmp_path,
                model_config=ModelConfig(model="sonnet", effort="high"),
                session_id="rovo-missing",
            )
        message = str(excinfo.value)
        assert message.startswith("rovo not found in PATH")
        assert "rovo login" in message
        assert "acli rovodev" in message

    def test_spawn_names_resolved_cli_on_permission_error(self, tmp_path: Path) -> None:
        adapter = RovoAdapter()
        with (
            patch("bernstein.adapters.rovo.shutil.which", side_effect=_which_only("acli")),
            patch(
                "bernstein.adapters.rovo.subprocess.Popen",
                side_effect=PermissionError("not executable"),
            ),
            pytest.raises(RuntimeError, match=r"^Permission denied executing acli: not executable$"),
        ):
            adapter.spawn(
                prompt="hello",
                workdir=tmp_path,
                model_config=ModelConfig(model="sonnet", effort="high"),
                session_id="rovo-denied",
            )


class TestRovoAdapterName:
    def test_name(self) -> None:
        assert RovoAdapter().name() == "Rovo Dev"
