"""Unit tests for AiderAdapter spawn/kill/is_alive."""

from __future__ import annotations

import itertools
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from bernstein.core.models import ModelConfig

from bernstein.adapters.aider import AiderAdapter

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_popen_mock(pid: int) -> MagicMock:
    m = MagicMock(spec=subprocess.Popen)
    m.pid = pid
    return m


def _inner_cmd(full_cmd: list[str]) -> list[str]:
    """Extract the actual CLI command after the '--' worker separator."""
    sep = full_cmd.index("--")
    return full_cmd[sep + 1 :]


# ---------------------------------------------------------------------------
# AiderAdapter.spawn()
# ---------------------------------------------------------------------------


class TestAiderAdapterSpawn:
    """AiderAdapter.spawn() builds correct command."""

    def test_wrapped_with_worker(self, tmp_path: Path) -> None:
        adapter = AiderAdapter()
        proc_mock = _make_popen_mock(pid=500)
        with patch("bernstein.adapters.aider.subprocess.Popen", return_value=proc_mock) as popen:
            adapter.spawn(
                prompt="fix the bug",
                workdir=tmp_path,
                model_config=ModelConfig(model="gpt-5.4", effort="high"),
                session_id="aider-s1",
            )
        cmd = popen.call_args.args[0]
        assert cmd[0] == sys.executable
        assert cmd[1:3] == ["-m", "bernstein.core.orchestration.worker"]
        inner = _inner_cmd(cmd)
        assert inner[0] == "aider"

    def test_model_flag_passthrough(self, tmp_path: Path) -> None:
        adapter = AiderAdapter()
        proc_mock = _make_popen_mock(pid=501)
        with patch("bernstein.adapters.aider.subprocess.Popen", return_value=proc_mock) as popen:
            adapter.spawn(
                prompt="hello",
                workdir=tmp_path,
                model_config=ModelConfig(model="gpt-5.4", effort="high"),
                session_id="aider-s2",
            )
        inner = _inner_cmd(popen.call_args.args[0])
        assert "--model" in inner
        # gpt-5.4 maps to openai/gpt-5.4
        assert inner[inner.index("--model") + 1] == "openai/gpt-5.4"

    def test_model_map_sonnet(self, tmp_path: Path) -> None:
        adapter = AiderAdapter()
        proc_mock = _make_popen_mock(pid=502)
        with patch("bernstein.adapters.aider.subprocess.Popen", return_value=proc_mock) as popen:
            adapter.spawn(
                prompt="hello",
                workdir=tmp_path,
                model_config=ModelConfig(model="sonnet", effort="high"),
                session_id="aider-s3",
            )
        inner = _inner_cmd(popen.call_args.args[0])
        assert inner[inner.index("--model") + 1] == "anthropic/claude-sonnet-4-6"

    def test_model_map_opus(self, tmp_path: Path) -> None:
        adapter = AiderAdapter()
        proc_mock = _make_popen_mock(pid=503)
        with patch("bernstein.adapters.aider.subprocess.Popen", return_value=proc_mock) as popen:
            adapter.spawn(
                prompt="hello",
                workdir=tmp_path,
                model_config=ModelConfig(model="opus", effort="high"),
                session_id="aider-s4",
            )
        inner = _inner_cmd(popen.call_args.args[0])
        assert inner[inner.index("--model") + 1] == "anthropic/claude-opus-4-7"

    def test_unknown_model_passes_through(self, tmp_path: Path) -> None:
        adapter = AiderAdapter()
        proc_mock = _make_popen_mock(pid=504)
        with patch("bernstein.adapters.aider.subprocess.Popen", return_value=proc_mock) as popen:
            adapter.spawn(
                prompt="hello",
                workdir=tmp_path,
                model_config=ModelConfig(model="some-custom-model", effort="high"),
                session_id="aider-s5",
            )
        inner = _inner_cmd(popen.call_args.args[0])
        assert inner[inner.index("--model") + 1] == "some-custom-model"

    def test_message_flag_used(self, tmp_path: Path) -> None:
        adapter = AiderAdapter()
        proc_mock = _make_popen_mock(pid=505)
        with patch("bernstein.adapters.aider.subprocess.Popen", return_value=proc_mock) as popen:
            adapter.spawn(
                prompt="my-unique-task",
                workdir=tmp_path,
                model_config=ModelConfig(model="gpt-5.4", effort="high"),
                session_id="aider-s6",
            )
        inner = _inner_cmd(popen.call_args.args[0])
        assert "--message" in inner
        assert inner[inner.index("--message") + 1] == "my-unique-task"

    def test_yes_flag_present(self, tmp_path: Path) -> None:
        adapter = AiderAdapter()
        proc_mock = _make_popen_mock(pid=506)
        with patch("bernstein.adapters.aider.subprocess.Popen", return_value=proc_mock) as popen:
            adapter.spawn(
                prompt="hello",
                workdir=tmp_path,
                model_config=ModelConfig(model="gpt-5.4", effort="high"),
                session_id="aider-s7",
            )
        inner = _inner_cmd(popen.call_args.args[0])
        # Aider 0.85+ renamed --yes to --yes-always (argparse still accepts
        # the prefix, but the literal flag name is what appears in --help).
        assert "--yes-always" in inner

    def test_auto_commits_flag_present(self, tmp_path: Path) -> None:
        adapter = AiderAdapter()
        proc_mock = _make_popen_mock(pid=510)
        with patch("bernstein.adapters.aider.subprocess.Popen", return_value=proc_mock) as popen:
            adapter.spawn(
                prompt="hello",
                workdir=tmp_path,
                model_config=ModelConfig(model="gpt-5.4", effort="high"),
                session_id="aider-flags1",
            )
        inner = _inner_cmd(popen.call_args.args[0])
        assert "--auto-commits" in inner

    def test_map_tokens_flag_present(self, tmp_path: Path) -> None:
        adapter = AiderAdapter()
        proc_mock = _make_popen_mock(pid=511)
        with patch("bernstein.adapters.aider.subprocess.Popen", return_value=proc_mock) as popen:
            adapter.spawn(
                prompt="hello",
                workdir=tmp_path,
                model_config=ModelConfig(model="gpt-5.4", effort="high"),
                session_id="aider-flags2",
            )
        inner = _inner_cmd(popen.call_args.args[0])
        assert "--map-tokens" in inner
        assert inner[inner.index("--map-tokens") + 1] == "2048"

    def _spawn(self, workdir: Path, model: str = "gpt-5.4", **kwargs: object) -> tuple[list[str], dict[str, str]]:
        with patch("bernstein.adapters.aider.subprocess.Popen", return_value=_make_popen_mock(pid=520)) as popen:
            AiderAdapter().spawn(
                prompt="hello",
                workdir=workdir,
                model_config=ModelConfig(model=model, effort="high"),
                session_id="aider-files",
                **kwargs,  # type: ignore[arg-type]
            )
        return _inner_cmd(popen.call_args.args[0]), popen.call_args.kwargs["env"]

    def test_bare_model_goes_to_a_configured_gateway(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """litellm rejects a bare name; with a custom base it is an OpenAI-compatible route."""
        monkeypatch.setenv("OPENAI_API_BASE", "http://gateway:20128/v1")
        inner, env = self._spawn(tmp_path, model="fleet-coder")
        assert inner[inner.index("--model") + 1] == "openai/fleet-coder"
        assert env["OPENAI_API_BASE"] == "http://gateway:20128/v1"

    def test_bare_model_is_untouched_without_a_gateway(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("OPENAI_API_BASE", raising=False)
        monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
        inner, _ = self._spawn(tmp_path, model="fleet-coder")
        assert inner[inner.index("--model") + 1] == "fleet-coder"

    def test_declared_files_limit_what_aider_can_open(self, tmp_path: Path) -> None:
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "spec.md").write_text("spec")
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "new [1].py").write_text("x")
        inner, _ = self._spawn(
            tmp_path,
            owned_files=["src/new [1].py", "src/new [1].py"],
            context_files=["docs/spec.md", "docs/missing.md", "src/new [1].py"],
        )
        pairs = list(itertools.pairwise(inner))
        assert [v for k, v in pairs if k == "--file"] == [str(tmp_path / "src/new [1].py")]
        assert [v for k, v in pairs if k == "--read"] == [str(tmp_path / "docs/spec.md")]
        ignore = Path(inner[inner.index("--aiderignore") + 1]).read_text()
        assert ignore.splitlines() == ["*", "!/src/new \\[1\\].py", "!/docs/spec.md"]

    def test_declared_paths_are_normalised_and_stay_in_the_worktree(self, tmp_path: Path) -> None:
        """aider resolves a path before it checks the ignore file, so both must agree."""
        secret = tmp_path / "secret.txt"
        secret.write_text("secret")
        worktree = tmp_path / "wt"
        (worktree / "docs").mkdir(parents=True)
        (worktree / "docs" / "spec.md").write_text("spec")
        (worktree / "link.md").symlink_to(worktree / "docs" / "spec.md")
        (worktree / "leak.txt").symlink_to(secret)
        escapes = ["../secret.txt", str(secret), "leak.txt", "a\n!/**", "nul\0"]

        inner, _ = self._spawn(
            worktree,
            owned_files=["./src/../src/a.py", str(worktree / "src/b.py"), *escapes],
            context_files=["link.md", *escapes],
        )

        pairs = list(itertools.pairwise(inner))
        assert [v for k, v in pairs if k == "--file"] == [str(worktree / "src/a.py"), str(worktree / "src/b.py")]
        assert [v for k, v in pairs if k == "--read"] == [str(worktree / "docs/spec.md")]
        ignore = Path(inner[inner.index("--aiderignore") + 1]).read_text()
        assert ignore.splitlines() == ["*", "!/src/a.py", "!/src/b.py", "!/docs/spec.md"]

    def test_directories_and_globs_are_allowed_but_not_opened(self, tmp_path: Path) -> None:
        """aider exits on a directory among several files and creates a file named like a glob."""
        (tmp_path / "src").mkdir()
        (tmp_path / "app" / "[id]").mkdir(parents=True)
        (tmp_path / "app" / "[id]" / "page.tsx").write_text("x")
        inner, _ = self._spawn(tmp_path, owned_files=["src", "new/", "tests/**", "app/[id]/page.tsx"])
        assert [v for k, v in itertools.pairwise(inner) if k == "--file"] == [str(tmp_path / "app/[id]/page.tsx")]
        ignore = Path(inner[inner.index("--aiderignore") + 1]).read_text()
        assert ignore.splitlines() == ["*", "!/src/", "!/new/", "!/tests/**", "!/app/\\[id\\]/page.tsx"]

    def test_refused_owned_files_do_not_widen_the_scope(self, tmp_path: Path) -> None:
        inner, _ = self._spawn(tmp_path, owned_files=["../../etc/"])
        assert "--file" not in inner
        assert Path(inner[inner.index("--aiderignore") + 1]).read_text() == "*\n"

    def test_no_whitelist_without_owned_files(self, tmp_path: Path) -> None:
        inner, _ = self._spawn(tmp_path)
        assert "--aiderignore" not in inner
        assert "--file" not in inner

    @staticmethod
    def _files(inner: list[str], flag: str) -> list[str]:
        return [v for k, v in itertools.pairwise(inner) if k == flag]

    @staticmethod
    def _allowed(inner: list[str], path: str) -> bool:
        """Match the generated ignore file with the library aider uses."""
        pathspec = pytest.importorskip("pathspec")
        lines = Path(inner[inner.index("--aiderignore") + 1]).read_text().splitlines()
        return not pathspec.PathSpec.from_lines(pathspec.patterns.GitWildMatchPattern, lines).match_file(path)

    def test_child_gets_the_judged_url_under_both_names(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OPENAI_API_BASE", "https://first.example/v1")
        monkeypatch.setenv("OPENAI_BASE_URL", "https://second.example/v1")
        _, env = self._spawn(tmp_path)
        judged = AiderAdapter().forwarded_endpoint()
        assert judged == "https://first.example/v1"
        assert env["OPENAI_API_BASE"] == env["OPENAI_BASE_URL"] == judged

    def test_repository_aiderignore_still_excludes(self, tmp_path: Path) -> None:
        (tmp_path / ".aiderignore").write_text(
            "# local rules\nconfig/secrets.py\n*.pem\nprivate/\n!outside.py\n!config/key.pem\n"
        )
        for rel in ("config/app.py", "config/secrets.py", "private/notes.md", "docs/key.pem"):
            (tmp_path / rel).parent.mkdir(exist_ok=True)
            (tmp_path / rel).write_text("x")

        real_popen = subprocess.Popen
        seen: list[list[str]] = []
        proc = _make_popen_mock(pid=521)

        def popen(cmd: list[str], *args: object, **kwargs: object) -> object:
            if cmd[0] == "git":
                return real_popen(cmd, *args, **kwargs)  # type: ignore[call-overload]
            seen.append(cmd)
            return proc

        with patch("bernstein.adapters.aider.subprocess.Popen", side_effect=popen):
            AiderAdapter().spawn(
                prompt="hello",
                workdir=tmp_path,
                model_config=ModelConfig(model="gpt-5.4", effort="high"),
                session_id="aider-ignore",
                owned_files=["config/", "config/secrets.py"],
                context_files=["private/notes.md", "docs/key.pem", "config/app.py"],
            )

        inner = _inner_cmd(seen[0])
        assert self._allowed(inner, "config/app.py")
        for excluded in ("config/secrets.py", "config/key.pem", "private/notes.md", "docs/key.pem", "outside.py"):
            assert not self._allowed(inner, excluded), excluded
        assert self._files(inner, "--file") == [str(tmp_path / "config/app.py")]
        assert self._files(inner, "--read") == []

    @pytest.mark.parametrize("owned", ["src/", "src", "src/*.py", "src/**", "."])
    def test_a_context_file_inside_the_owned_scope_stays_editable(self, tmp_path: Path, owned: str) -> None:
        (tmp_path / "src" / "deep").mkdir(parents=True)
        (tmp_path / "src" / "deep" / "main.py").write_text("x")

        inner, _ = self._spawn(tmp_path, owned_files=[owned], context_files=["src/deep/main.py"])

        assert self._files(inner, "--file") == [str(tmp_path / "src/deep/main.py")]
        assert self._files(inner, "--read") == []
        assert self._allowed(inner, "src/deep/main.py")

    def test_urls_are_still_detected_without_a_declared_scope(self, tmp_path: Path) -> None:
        (tmp_path / "spec.md").write_text("spec")
        assert "--no-detect-urls" not in self._spawn(tmp_path)[0]
        assert "--no-detect-urls" not in self._spawn(tmp_path, context_files=["spec.md"])[0]
        assert "--no-detect-urls" in self._spawn(tmp_path, owned_files=["a.py"])[0]

    def test_character_classes_are_patterns(self, tmp_path: Path) -> None:
        (tmp_path / "src").mkdir()
        for name in ("test_1.py", "test_2.py", "test_3.py"):
            (tmp_path / "src" / name).write_text("x")

        inner, _ = self._spawn(tmp_path, owned_files=["src/test_[12].py"], context_files=["src/test_2.py"])

        assert self._files(inner, "--file") == [str(tmp_path / "src/test_2.py")]
        assert self._allowed(inner, "src/test_1.py")
        assert self._allowed(inner, "src/test_2.py")
        assert not self._allowed(inner, "src/test_3.py")

    def test_no_auto_lint_flag_present(self, tmp_path: Path) -> None:
        adapter = AiderAdapter()
        proc_mock = _make_popen_mock(pid=512)
        with patch("bernstein.adapters.aider.subprocess.Popen", return_value=proc_mock) as popen:
            adapter.spawn(
                prompt="hello",
                workdir=tmp_path,
                model_config=ModelConfig(model="gpt-5.4", effort="high"),
                session_id="aider-flags3",
            )
        inner = _inner_cmd(popen.call_args.args[0])
        assert "--no-auto-lint" in inner

    def test_creates_log_dir(self, tmp_path: Path) -> None:
        adapter = AiderAdapter()
        proc_mock = _make_popen_mock(pid=507)
        with patch("bernstein.adapters.aider.subprocess.Popen", return_value=proc_mock):
            adapter.spawn(
                prompt="hello",
                workdir=tmp_path,
                model_config=ModelConfig(model="gpt-5.4", effort="high"),
                session_id="aider-s8",
            )
        assert (tmp_path / ".sdd" / "runtime").is_dir()

    def test_spawn_result_pid(self, tmp_path: Path) -> None:
        adapter = AiderAdapter()
        proc_mock = _make_popen_mock(pid=508)
        with patch("bernstein.adapters.aider.subprocess.Popen", return_value=proc_mock):
            result = adapter.spawn(
                prompt="hello",
                workdir=tmp_path,
                model_config=ModelConfig(model="gpt-5.4", effort="high"),
                session_id="aider-s9",
            )
        assert result.pid == 508

    def test_log_path_uses_session_id(self, tmp_path: Path) -> None:
        adapter = AiderAdapter()
        proc_mock = _make_popen_mock(pid=509)
        with patch("bernstein.adapters.aider.subprocess.Popen", return_value=proc_mock):
            result = adapter.spawn(
                prompt="hello",
                workdir=tmp_path,
                model_config=ModelConfig(model="gpt-5.4", effort="high"),
                session_id="my-aider-session",
            )
        assert result.log_path.name == "my-aider-session.log"

    def test_analytics_log_path_uses_session_id(self, tmp_path: Path) -> None:
        adapter = AiderAdapter()
        proc_mock = _make_popen_mock(pid=524)
        with patch("bernstein.adapters.aider.subprocess.Popen", return_value=proc_mock) as popen:
            adapter.spawn(
                prompt="hello",
                workdir=tmp_path,
                model_config=ModelConfig(model="gpt-5.4", effort="high"),
                session_id="aider-analytics-1",
            )
        inner = _inner_cmd(popen.call_args.args[0])
        analytics_idx = inner.index("--analytics-log")
        analytics_path = inner[analytics_idx + 1]
        assert analytics_path.endswith("analytics_aider-analytics-1.jsonl")

    def test_concurrent_spawns_produce_distinct_analytics_logs(self, tmp_path: Path) -> None:
        adapter = AiderAdapter()
        proc_mock_1 = _make_popen_mock(pid=530)
        proc_mock_2 = _make_popen_mock(pid=531)
        with patch(
            "bernstein.adapters.aider.subprocess.Popen",
            side_effect=[proc_mock_1, proc_mock_2],
        ) as popen:
            adapter.spawn(
                prompt="task A",
                workdir=tmp_path,
                model_config=ModelConfig(model="gpt-5.4", effort="high"),
                session_id="worker-a-001",
            )
            adapter.spawn(
                prompt="task B",
                workdir=tmp_path,
                model_config=ModelConfig(model="gpt-5.4", effort="high"),
                session_id="worker-b-002",
            )
        cmd_1 = popen.call_args_list[0].args[0]
        cmd_2 = popen.call_args_list[1].args[0]
        inner_1 = _inner_cmd(cmd_1)
        inner_2 = _inner_cmd(cmd_2)
        analytics_1 = inner_1[inner_1.index("--analytics-log") + 1]
        analytics_2 = inner_2[inner_2.index("--analytics-log") + 1]
        assert analytics_1 != analytics_2
        assert "analytics_worker-a-001.jsonl" in analytics_1
        assert "analytics_worker-b-002.jsonl" in analytics_2


# ---------------------------------------------------------------------------
# AiderAdapter.name()
# ---------------------------------------------------------------------------


class TestAiderAdapterName:
    def test_name(self) -> None:
        assert AiderAdapter().name() == "Aider"


# ---------------------------------------------------------------------------
# Env isolation
# ---------------------------------------------------------------------------


class TestAiderEnvIsolation:
    """spawn() passes only expected API keys to subprocess."""

    def test_env_contains_anthropic_key(self, tmp_path: Path) -> None:
        adapter = AiderAdapter()
        proc_mock = _make_popen_mock(pid=520)
        with (
            patch("bernstein.adapters.aider.subprocess.Popen", return_value=proc_mock) as popen,
            patch.dict(
                "os.environ",
                {"ANTHROPIC_API_KEY": "ant-test", "PATH": "/usr/bin"},
                clear=True,
            ),
        ):
            adapter.spawn(
                prompt="hello",
                workdir=tmp_path,
                model_config=ModelConfig(model="gpt-5.4", effort="high"),
                session_id="aider-env1",
            )
        env = popen.call_args.kwargs.get("env", {})
        assert env.get("ANTHROPIC_API_KEY") == "ant-test"

    def test_env_contains_openai_key(self, tmp_path: Path) -> None:
        adapter = AiderAdapter()
        proc_mock = _make_popen_mock(pid=521)
        with (
            patch("bernstein.adapters.aider.subprocess.Popen", return_value=proc_mock) as popen,
            patch.dict(
                "os.environ",
                {"OPENAI_API_KEY": "sk-test", "PATH": "/usr/bin"},
                clear=True,
            ),
        ):
            adapter.spawn(
                prompt="hello",
                workdir=tmp_path,
                model_config=ModelConfig(model="gpt-5.4", effort="high"),
                session_id="aider-env2",
            )
        env = popen.call_args.kwargs.get("env", {})
        assert env.get("OPENAI_API_KEY") == "sk-test"

    def test_env_contains_azure_key(self, tmp_path: Path) -> None:
        adapter = AiderAdapter()
        proc_mock = _make_popen_mock(pid=522)
        with (
            patch("bernstein.adapters.aider.subprocess.Popen", return_value=proc_mock) as popen,
            patch.dict(
                "os.environ",
                {"AZURE_OPENAI_API_KEY": "az-test", "PATH": "/usr/bin"},
                clear=True,
            ),
        ):
            adapter.spawn(
                prompt="hello",
                workdir=tmp_path,
                model_config=ModelConfig(model="gpt-5.4", effort="high"),
                session_id="aider-env3",
            )
        env = popen.call_args.kwargs.get("env", {})
        assert env.get("AZURE_OPENAI_API_KEY") == "az-test"

    def test_env_excludes_unrelated_keys(self, tmp_path: Path) -> None:
        adapter = AiderAdapter()
        proc_mock = _make_popen_mock(pid=523)
        with (
            patch("bernstein.adapters.aider.subprocess.Popen", return_value=proc_mock) as popen,
            patch.dict(
                "os.environ",
                {
                    "ANTHROPIC_API_KEY": "ant-test",
                    "DATABASE_URL": "postgres://x",
                    "SECRET_KEY": "s3cret",
                    "PATH": "/usr/bin",
                },
                clear=True,
            ),
        ):
            adapter.spawn(
                prompt="hello",
                workdir=tmp_path,
                model_config=ModelConfig(model="gpt-5.4", effort="high"),
                session_id="aider-env4",
            )
        env = popen.call_args.kwargs.get("env", {})
        assert "DATABASE_URL" not in env
        assert "SECRET_KEY" not in env


# ---------------------------------------------------------------------------
# Missing binary / PermissionError
# ---------------------------------------------------------------------------


class TestAiderSpawnMissingBinary:
    def test_file_not_found_raises_runtime_error(self, tmp_path: Path) -> None:
        adapter = AiderAdapter()
        with (
            patch(
                "bernstein.adapters.aider.subprocess.Popen",
                side_effect=FileNotFoundError("No such file"),
            ),
            pytest.raises(RuntimeError, match="not found in PATH"),
        ):
            adapter.spawn(
                prompt="hello",
                workdir=tmp_path,
                model_config=ModelConfig(model="gpt-5.4", effort="high"),
                session_id="missing",
            )

    def test_permission_error_raises_runtime_error(self, tmp_path: Path) -> None:
        adapter = AiderAdapter()
        with (
            patch(
                "bernstein.adapters.aider.subprocess.Popen",
                side_effect=PermissionError("Permission denied"),
            ),
            pytest.raises(RuntimeError, match="[Pp]ermission"),
        ):
            adapter.spawn(
                prompt="hello",
                workdir=tmp_path,
                model_config=ModelConfig(model="gpt-5.4", effort="high"),
                session_id="perm-denied",
            )


# ---------------------------------------------------------------------------
# is_alive() and kill() - inherited from CLIAdapter base
# ---------------------------------------------------------------------------


class TestAiderIsAlive:
    def test_true_when_process_exists(self) -> None:
        adapter = AiderAdapter()
        with patch("bernstein.adapters.base.process_alive", return_value=True):
            assert adapter.is_alive(1234) is True

    def test_false_when_oserror(self) -> None:
        adapter = AiderAdapter()
        with patch("bernstein.adapters.base.process_alive", return_value=False):
            assert adapter.is_alive(9999) is False


class TestAiderKill:
    def test_calls_killpg_with_pid_as_pgid(self) -> None:
        """kill() uses pid directly as pgid (start_new_session=True)."""
        adapter = AiderAdapter()
        with patch("bernstein.adapters.base.reap_process_group") as mock_kill:
            adapter.kill(555)
        mock_kill.assert_called_once_with(555)

    def test_does_not_raise_on_oserror(self) -> None:
        adapter = AiderAdapter()
        with patch("bernstein.adapters.base.reap_process_group", return_value=False):
            adapter.kill(556)  # must not raise


# ---------------------------------------------------------------------------
# Registry integration
# ---------------------------------------------------------------------------


class TestAiderRegistry:
    def test_aider_in_registry(self) -> None:
        from bernstein.adapters.registry import get_adapter

        adapter = get_adapter("aider")
        assert isinstance(adapter, AiderAdapter)

    def test_aider_name_via_registry(self) -> None:
        from bernstein.adapters.registry import get_adapter

        assert get_adapter("aider").name() == "Aider"
