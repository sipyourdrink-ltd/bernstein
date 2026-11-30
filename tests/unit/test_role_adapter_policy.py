"""Tests for the per-role adapter deny-list policy.

Coverage:

* Empty policy is back-compat - every role/adapter pair allowed.
* Non-empty allow-list rejects any adapter not on the list.
* Deny emits a structured ``role.adapter.denied`` event into the audit log.
* Policy roundtrips through JSON disk persistence.
* CLI ``show`` / ``set`` / ``test`` produce expected output and exit codes.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from bernstein.cli.commands.role_adapter_policy_cmd import security_group
from bernstein.core.security.audit import AuditLog
from bernstein.core.security.role_adapter_policy import (
    ADAPTER_DENY_EVENT_TYPE,
    DEFAULT_POLICY_PATH,
    RoleAdapterDenied,
    RolePolicy,
    RolePolicyConfigError,
    RolePolicyError,
    check,
    enforce,
    enforce_for_workdir,
    get_policy,
    load_persisted_policy,
    load_policy_file,
    reset_policy,
    save_policy_file,
    set_policy,
)


@pytest.fixture(autouse=True)
def _reset_policy_each_test():
    """Reset the global policy after every test to avoid cross-test bleed."""
    yield
    reset_policy()


# ---------------------------------------------------------------------------
# Default semantics - back-compat
# ---------------------------------------------------------------------------


class TestEmptyPolicyBackCompat:
    """Empty allow-list = unrestricted (no behaviour change for existing users)."""

    def test_empty_policy_allows_everything(self) -> None:
        # No global state mutation.
        assert check("backend", "claude") is True
        assert check("security", "claude_routine") is True
        assert check("docs", "anything") is True

    def test_role_with_empty_tuple_is_unrestricted(self) -> None:
        policy = RolePolicy(per_role_allowlists={"backend": ()})
        assert policy.is_allowed("backend", "anything")

    def test_unknown_role_is_unrestricted(self) -> None:
        policy = RolePolicy(per_role_allowlists={"security": ("claude",)})
        # ``backend`` was not configured; allow everything.
        assert policy.is_allowed("backend", "claude_routine")


# ---------------------------------------------------------------------------
# Allow-list enforcement
# ---------------------------------------------------------------------------


class TestDefaultAllowList:
    """An explicit default applies only when a role has no named entry."""

    def test_unlisted_role_uses_default_allowlist(self) -> None:
        policy = RolePolicy.from_dict({"*": ["claude"]})
        assert policy.is_allowed("new-role", "claude")
        assert not policy.is_allowed("new-role", "aider")
        assert policy.allowed_for("new-role") == ("claude",)

    def test_empty_default_denies_every_adapter(self) -> None:
        policy = RolePolicy.from_dict({"*": []})
        assert not policy.is_allowed("new-role", "claude")
        with pytest.raises(RoleAdapterDenied) as denied:
            enforce("new-role", "claude", policy=policy)
        assert denied.value.allowed == ()

    def test_named_role_overrides_default(self) -> None:
        policy = RolePolicy.from_dict({"*": ["claude"], "docs": ["aider"], "backend": []})
        assert policy.is_allowed("docs", "aider")
        assert not policy.is_allowed("docs", "claude")
        assert policy.is_allowed("backend", "anything")

    def test_default_survives_disk_round_trip(self, tmp_path: Path) -> None:
        path = tmp_path / "policy.json"
        save_policy_file(RolePolicy.from_dict({"*": [], "docs": ["aider"]}), path)
        policy = load_policy_file(path)
        assert not policy.is_allowed("new-role", "aider")
        assert policy.is_allowed("docs", "aider")

    def test_cli_default_set_show_and_test(self, tmp_path: Path) -> None:
        runner = CliRunner()
        path = str(tmp_path / "policy.json")
        result = runner.invoke(security_group, ["role-adapter-policy", "set", "--role", "*", "--policy-file", path])
        assert result.exit_code == 0, result.output
        assert "no adapters allowed" in result.output
        shown = runner.invoke(security_group, ["role-adapter-policy", "show", "--policy-file", path])
        assert "no adapters allowed" in shown.output
        denied = runner.invoke(
            security_group,
            ["role-adapter-policy", "test", "--role", "new-role", "--adapter", "claude", "--policy-file", path],
        )
        assert denied.exit_code == 1, denied.output


class TestAllowList:
    """Configured allow-list strictly limits adapter spawn."""

    def test_allowed_adapter_passes(self) -> None:
        policy = RolePolicy(per_role_allowlists={"security": ("claude", "aider")})
        assert policy.is_allowed("security", "claude")
        assert policy.is_allowed("security", "aider")

    def test_denied_adapter_blocked(self) -> None:
        policy = RolePolicy(per_role_allowlists={"security": ("claude",)})
        assert not policy.is_allowed("security", "claude_routine")

    def test_enforce_raises_on_deny(self) -> None:
        policy = RolePolicy(per_role_allowlists={"security": ("claude",)})
        with pytest.raises(RoleAdapterDenied) as excinfo:
            enforce("security", "claude_routine", policy=policy)
        assert excinfo.value.role == "security"
        assert excinfo.value.adapter == "claude_routine"
        assert excinfo.value.allowed == ("claude",)

    def test_enforce_silent_on_allow(self) -> None:
        policy = RolePolicy(per_role_allowlists={"security": ("claude",)})
        # No exception expected.
        enforce("security", "claude", policy=policy)


# ---------------------------------------------------------------------------
# Audit-event emission
# ---------------------------------------------------------------------------


class TestAuditEmission:
    """Deny path writes a ``role.adapter.denied`` event into the chain."""

    def test_deny_emits_audit_event(self, tmp_path: Path) -> None:
        audit_dir = tmp_path / ".sdd" / "audit"
        audit_dir.mkdir(parents=True)
        log = AuditLog(audit_dir, key=b"a" * 32)

        policy = RolePolicy(per_role_allowlists={"security": ("claude",)})
        with pytest.raises(RoleAdapterDenied):
            enforce("security", "claude_routine", audit_log=log, policy=policy)

        # The audit dir has a single jsonl file with one event.
        files = sorted(audit_dir.glob("*.jsonl"))
        assert len(files) == 1
        events = [json.loads(line) for line in files[0].read_text().splitlines() if line.strip()]
        assert len(events) == 1
        ev = events[0]
        assert ev["event_type"] == ADAPTER_DENY_EVENT_TYPE
        assert ev["resource_type"] == "adapter"
        assert ev["resource_id"] == "claude_routine"
        assert ev["details"]["role"] == "security"
        assert ev["details"]["adapter"] == "claude_routine"
        assert ev["details"]["allowed_adapters"] == ["claude"]


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


class TestPersistence:
    """Disk format roundtrips through ``load`` / ``save``."""

    def test_save_and_load(self, tmp_path: Path) -> None:
        path = tmp_path / "policy.json"
        original = RolePolicy(per_role_allowlists={"security": ("claude", "aider"), "docs": ("mock",)})
        save_policy_file(original, path)
        loaded = load_policy_file(path)
        assert loaded.allowed_for("security") == ("aider", "claude")  # sorted
        assert loaded.allowed_for("docs") == ("mock",)

    def test_missing_file_yields_empty_policy(self, tmp_path: Path) -> None:
        loaded = load_policy_file(tmp_path / "does-not-exist.json")
        assert loaded.per_role_allowlists == {}

    def test_malformed_file_yields_empty_policy(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        path = tmp_path / "bad.json"
        path.write_text("{not valid json")
        with caplog.at_level("WARNING"):
            loaded = load_policy_file(path)
        assert loaded.per_role_allowlists == {}
        assert any("failed to load" in m for m in caplog.messages)

    def test_from_dict_normalises_lists(self) -> None:
        policy = RolePolicy.from_dict({"security": ["claude", "aider", "claude"]})
        # Dedup + sort.
        assert policy.allowed_for("security") == ("aider", "claude")

    def test_from_dict_handles_non_list(self) -> None:
        policy = RolePolicy.from_dict({"security": "claude"})  # type: ignore[dict-item]
        # Treated as no-op for the role.
        assert policy.allowed_for("security") == ()


# ---------------------------------------------------------------------------
# Global accessor
# ---------------------------------------------------------------------------


class TestGlobalAccessor:
    """get_policy / set_policy / reset_policy lifecycle."""

    def test_default_policy_is_empty(self) -> None:
        assert get_policy().per_role_allowlists == {}

    def test_set_returns_previous(self) -> None:
        new_policy = RolePolicy(per_role_allowlists={"x": ("y",)})
        previous = set_policy(new_policy)
        assert previous.per_role_allowlists == {}
        assert get_policy() is new_policy

    def test_reset(self) -> None:
        set_policy(RolePolicy(per_role_allowlists={"x": ("y",)}))
        reset_policy()
        assert get_policy().per_role_allowlists == {}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


class TestCLI:
    """End-to-end click runner round-trip."""

    def test_show_empty(self, tmp_path: Path) -> None:
        runner = CliRunner()
        path = tmp_path / "policy.json"
        result = runner.invoke(security_group, ["role-adapter-policy", "show", "--policy-file", str(path)])
        assert result.exit_code == 0, result.output
        assert "empty" in result.output

    def test_set_then_show(self, tmp_path: Path) -> None:
        runner = CliRunner()
        path = tmp_path / "policy.json"

        result = runner.invoke(
            security_group,
            [
                "role-adapter-policy",
                "set",
                "--role",
                "security",
                "--allow",
                "claude",
                "--allow",
                "aider",
                "--policy-file",
                str(path),
            ],
        )
        assert result.exit_code == 0, result.output

        result = runner.invoke(security_group, ["role-adapter-policy", "show", "--policy-file", str(path)])
        assert result.exit_code == 0
        assert "security" in result.output
        assert "claude" in result.output
        assert "aider" in result.output

    def test_set_clear(self, tmp_path: Path) -> None:
        """``set --role X`` (no --allow) clears the allow-list."""
        runner = CliRunner()
        path = tmp_path / "policy.json"

        # Seed.
        runner.invoke(
            security_group,
            ["role-adapter-policy", "set", "--role", "security", "--allow", "claude", "--policy-file", str(path)],
        )
        # Clear.
        result = runner.invoke(
            security_group,
            ["role-adapter-policy", "set", "--role", "security", "--policy-file", str(path)],
        )
        assert result.exit_code == 0
        assert "cleared" in result.output

        loaded = load_policy_file(path)
        assert loaded.allowed_for("security") == ()

    def test_test_allow_path(self, tmp_path: Path) -> None:
        runner = CliRunner()
        path = tmp_path / "policy.json"
        runner.invoke(
            security_group,
            ["role-adapter-policy", "set", "--role", "security", "--allow", "claude", "--policy-file", str(path)],
        )
        result = runner.invoke(
            security_group,
            ["role-adapter-policy", "test", "--role", "security", "--adapter", "claude", "--policy-file", str(path)],
        )
        assert result.exit_code == 0
        assert "ALLOW" in result.output

    def test_test_deny_path(self, tmp_path: Path) -> None:
        runner = CliRunner()
        path = tmp_path / "policy.json"
        runner.invoke(
            security_group,
            ["role-adapter-policy", "set", "--role", "security", "--allow", "claude", "--policy-file", str(path)],
        )
        result = runner.invoke(
            security_group,
            [
                "role-adapter-policy",
                "test",
                "--role",
                "security",
                "--adapter",
                "claude_routine",
                "--policy-file",
                str(path),
            ],
        )
        assert result.exit_code == 1
        assert "DENY" in result.output


# ---------------------------------------------------------------------------
# Default-path constant invariant
# ---------------------------------------------------------------------------


def test_default_policy_path_under_sdd() -> None:
    """The default path must live under .sdd/security/ to match RBAC siblings."""
    assert str(DEFAULT_POLICY_PATH).startswith(".sdd/")
    assert "security" in str(DEFAULT_POLICY_PATH)


# ---------------------------------------------------------------------------
# Strict persisted loader & fail-closed corruption handling (#6648)
# ---------------------------------------------------------------------------


class TestStrictPersistedLoader:
    """``load_persisted_policy`` fails closed on corrupt, mistyped, or unsafe files."""

    def test_error_hierarchy(self) -> None:
        err = RolePolicyConfigError(Path(".sdd/security/role_adapter_policy.json"), "bad json")
        assert isinstance(err, RolePolicyConfigError)
        assert isinstance(err, RoleAdapterDenied)
        assert isinstance(err, RolePolicyError)
        assert isinstance(err, RuntimeError)

    def test_genuine_absence_returns_unrestricted_policy(self, tmp_path: Path) -> None:
        loaded = load_persisted_policy(tmp_path)
        assert loaded.per_role_allowlists == {}
        assert loaded.is_allowed("docs", "qwen") is True

    def test_valid_persisted_policy_allows_and_denies_and_unlisted_allowed(self, tmp_path: Path) -> None:
        policy_path = tmp_path / DEFAULT_POLICY_PATH
        save_policy_file(RolePolicy(per_role_allowlists={"docs": ("codex", "claude")}), policy_path)

        loaded = load_persisted_policy(tmp_path)
        assert loaded.is_allowed("docs", "codex") is True
        assert loaded.is_allowed("docs", "claude") is True
        assert loaded.is_allowed("docs", "qwen") is False
        assert loaded.is_allowed("backend", "qwen") is True

    def test_invalid_json_refuses_fail_closed(self, tmp_path: Path) -> None:
        policy_path = tmp_path / DEFAULT_POLICY_PATH
        policy_path.parent.mkdir(parents=True, exist_ok=True)
        policy_path.write_text("{invalid", encoding="utf-8")

        with pytest.raises(RolePolicyConfigError, match="not valid JSON"):
            load_persisted_policy(tmp_path)
        with pytest.raises(RoleAdapterDenied):
            enforce_for_workdir("docs", "qwen", workdir=tmp_path)

    def test_invalid_utf8_bytes_refuses_fail_closed(self, tmp_path: Path) -> None:
        policy_path = tmp_path / DEFAULT_POLICY_PATH
        policy_path.parent.mkdir(parents=True, exist_ok=True)
        policy_path.write_bytes(b"\xff\xfe\x80\x00")

        with pytest.raises(RolePolicyConfigError, match="not valid UTF-8"):
            load_persisted_policy(tmp_path)

    def test_directory_at_policy_path_refuses_fail_closed(self, tmp_path: Path) -> None:
        policy_path = tmp_path / DEFAULT_POLICY_PATH
        policy_path.mkdir(parents=True, exist_ok=True)

        with pytest.raises(RolePolicyConfigError):
            load_persisted_policy(tmp_path)

    @pytest.mark.parametrize("raw_json", ["[]", '"codex"', "123", "null", "true"])
    def test_top_level_non_object_shapes_refuse_fail_closed(self, tmp_path: Path, raw_json: str) -> None:
        policy_path = tmp_path / DEFAULT_POLICY_PATH
        policy_path.parent.mkdir(parents=True, exist_ok=True)
        policy_path.write_text(raw_json, encoding="utf-8")

        with pytest.raises(RolePolicyConfigError, match="top-level JSON object"):
            load_persisted_policy(tmp_path)

    @pytest.mark.parametrize(
        "payload",
        [
            {"docs": "codex"},
            {"docs": 123},
            {"docs": None},
            {"docs": True},
            {"docs": {"adapter": "codex"}},
        ],
    )
    def test_non_list_role_value_refuses_fail_closed(self, tmp_path: Path, payload: dict[str, object]) -> None:
        """A bare string like ``{"docs": "codex"}`` must never coerce to ``()`` or iterate chars."""
        policy_path = tmp_path / DEFAULT_POLICY_PATH
        policy_path.parent.mkdir(parents=True, exist_ok=True)
        policy_path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(RolePolicyConfigError, match="JSON array"):
            load_persisted_policy(tmp_path)

    @pytest.mark.parametrize(
        "payload",
        [
            {"docs": [123]},
            {"docs": ["codex", 123]},
            {"docs": [""]},
            {"docs": ["   "]},
            {"docs": [True]},
            {"docs": [None]},
        ],
    )
    def test_invalid_list_elements_refuse_fail_closed(self, tmp_path: Path, payload: dict[str, object]) -> None:
        policy_path = tmp_path / DEFAULT_POLICY_PATH
        policy_path.parent.mkdir(parents=True, exist_ok=True)
        policy_path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(RolePolicyConfigError, match="non-empty string"):
            load_persisted_policy(tmp_path)

    @pytest.mark.parametrize("bad_role", ["", "   "])
    def test_empty_role_key_refuses_fail_closed(self, tmp_path: Path, bad_role: str) -> None:
        policy_path = tmp_path / DEFAULT_POLICY_PATH
        policy_path.parent.mkdir(parents=True, exist_ok=True)
        policy_path.write_text(json.dumps({bad_role: ["codex"]}), encoding="utf-8")

        with pytest.raises(RolePolicyConfigError, match="role key must be a non-empty string"):
            load_persisted_policy(tmp_path)

    def test_escaping_symlink_at_policy_path_refuses_fail_closed(self, tmp_path: Path) -> None:
        workspace = tmp_path / "workspace"
        outside = tmp_path / "outside.json"
        outside.write_text('{"docs": ["qwen"]}', encoding="utf-8")
        policy_path = workspace / DEFAULT_POLICY_PATH
        policy_path.parent.mkdir(parents=True, exist_ok=True)
        policy_path.symlink_to(outside)

        with pytest.raises(RolePolicyConfigError):
            load_persisted_policy(workspace)

    def test_broken_symlinks_refuse_fail_closed_not_treated_as_absent(self, tmp_path: Path) -> None:
        workspace_escape = tmp_path / "ws_escape"
        escape_link = workspace_escape / DEFAULT_POLICY_PATH
        escape_link.parent.mkdir(parents=True, exist_ok=True)
        escape_link.symlink_to(tmp_path / "does-not-exist-outside.json")
        with pytest.raises(RolePolicyConfigError):
            load_persisted_policy(workspace_escape)

        workspace_local = tmp_path / "ws_local"
        local_link = workspace_local / DEFAULT_POLICY_PATH
        local_link.parent.mkdir(parents=True, exist_ok=True)
        local_link.symlink_to(local_link.parent / "missing-sibling.json")
        with pytest.raises(RolePolicyConfigError):
            load_persisted_policy(workspace_local)

    def test_symlinked_security_parent_dir_refuses_fail_closed(self, tmp_path: Path) -> None:
        workspace = tmp_path / "workspace"
        outside_dir = tmp_path / "outside_sec"
        outside_dir.mkdir(parents=True)
        (outside_dir / "role_adapter_policy.json").write_text('{"docs": ["qwen"]}', encoding="utf-8")
        (workspace / ".sdd").mkdir(parents=True)
        (workspace / ".sdd" / "security").symlink_to(outside_dir)

        with pytest.raises(RolePolicyConfigError):
            load_persisted_policy(workspace)

    @pytest.mark.skipif(
        sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
        reason="POSIX file mode permission check does not apply on Windows or under root",
    )
    def test_unreadable_policy_file_refuses_fail_closed(self, tmp_path: Path) -> None:
        policy_path = tmp_path / DEFAULT_POLICY_PATH
        policy_path.parent.mkdir(parents=True, exist_ok=True)
        policy_path.write_text('{"docs": ["codex"]}', encoding="utf-8")
        policy_path.chmod(0o000)
        try:
            with pytest.raises(RolePolicyConfigError):
                load_persisted_policy(tmp_path)
        finally:
            policy_path.chmod(0o600)


class TestCLICorruptPolicyHandling:
    """CLI ``show``, ``test``, and ``set`` fail closed on malformed policy files."""

    @pytest.mark.parametrize("bad_text", ["{invalid", '{"docs": "codex"}', "[]"])
    def test_cli_show_reports_error_on_corrupt_policy(self, tmp_path: Path, bad_text: str) -> None:
        runner = CliRunner()
        path = tmp_path / "policy.json"
        path.write_text(bad_text, encoding="utf-8")

        result = runner.invoke(security_group, ["role-adapter-policy", "show", "--policy-file", str(path)])
        assert result.exit_code != 0
        assert "empty (no restrictions)" not in result.output
        assert "invalid role-adapter policy" in result.output

    @pytest.mark.parametrize("bad_text", ["{invalid", '{"docs": "codex"}', '{"docs": [123]}'])
    def test_cli_test_never_claims_allow_on_corrupt_policy(self, tmp_path: Path, bad_text: str) -> None:
        runner = CliRunner()
        path = tmp_path / "policy.json"
        path.write_text(bad_text, encoding="utf-8")

        result = runner.invoke(
            security_group,
            ["role-adapter-policy", "test", "--role", "docs", "--adapter", "qwen", "--policy-file", str(path)],
        )
        assert result.exit_code != 0
        assert "ALLOW" not in result.output
        assert "invalid role-adapter policy" in result.output

    def test_cli_set_refuses_to_clobber_corrupt_file_or_write_through_symlink(self, tmp_path: Path) -> None:
        runner = CliRunner()
        corrupt = tmp_path / "corrupt.json"
        corrupt.write_text("{broken", encoding="utf-8")

        res_corrupt = runner.invoke(
            security_group,
            ["role-adapter-policy", "set", "--role", "docs", "--allow", "codex", "--policy-file", str(corrupt)],
        )
        assert res_corrupt.exit_code != 0
        assert corrupt.read_text(encoding="utf-8") == "{broken"

        target = tmp_path / "target.json"
        target.write_text("{}", encoding="utf-8")
        link = tmp_path / "link.json"
        link.symlink_to(target)
        res_link = runner.invoke(
            security_group,
            ["role-adapter-policy", "set", "--role", "docs", "--allow", "codex", "--policy-file", str(link)],
        )
        assert res_link.exit_code != 0

    def test_cli_subdirectory_resolves_project_root_and_rejects_padded_roles_fifo_oversize_and_dangling_dirs(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """S1/S5/S7/N3/N4/N5 regression: subdirectory CLI discovery, padded keys, FIFO, size cap, symlinks."""
        from bernstein.core.security.role_adapter_policy import MAX_POLICY_FILE_BYTES

        # S1 (#7018 SF2): Running CLI from <root>/src/pkg writes and reads <root>/.sdd/security/...,
        # matching AgentSpawner(workdir=root) rather than writing a shadow file under <root>/src/pkg.
        project_root = tmp_path / "proj"
        (project_root / ".sdd").mkdir(parents=True)
        subdir = project_root / "src" / "pkg"
        subdir.mkdir(parents=True)
        monkeypatch.chdir(subdir)

        runner = CliRunner()
        set_res = runner.invoke(
            security_group,
            ["role-adapter-policy", "set", "--role", "docs", "--allow", "codex"],
        )
        assert set_res.exit_code == 0, set_res.output
        expected_root_policy = (project_root / DEFAULT_POLICY_PATH).resolve()
        assert str(expected_root_policy) in set_res.output
        assert expected_root_policy.is_file()
        assert not (subdir / DEFAULT_POLICY_PATH).exists()

        deny_res = runner.invoke(
            security_group,
            ["role-adapter-policy", "test", "--role", "docs", "--adapter", "qwen"],
        )
        assert deny_res.exit_code == 1
        with pytest.raises(RoleAdapterDenied):
            enforce_for_workdir("docs", "qwen", workdir=project_root)

        # N4: Whitespace-padded role keys fail closed in both CLI set and persisted JSON loader.
        pad_cli = runner.invoke(
            security_group,
            ["role-adapter-policy", "set", "--role", " docs ", "--allow", "codex"],
        )
        assert pad_cli.exit_code != 0

        padded_file = tmp_path / "padded_ws" / DEFAULT_POLICY_PATH
        padded_file.parent.mkdir(parents=True, exist_ok=True)
        padded_file.write_text('{" docs": ["codex"]}', encoding="utf-8")
        with pytest.raises(RolePolicyConfigError, match="whitespace"):
            load_persisted_policy(tmp_path / "padded_ws")

        # N5: Oversized policy file (> MAX_POLICY_FILE_BYTES) fails closed.
        big_ws = tmp_path / "big_ws"
        big_file = big_ws / DEFAULT_POLICY_PATH
        big_file.parent.mkdir(parents=True, exist_ok=True)
        big_file.write_bytes(b" " * (MAX_POLICY_FILE_BYTES + 64))
        with pytest.raises(RolePolicyConfigError, match="limit"):
            load_persisted_policy(big_ws)

        # S7 + N3 + N5: Dangling/in-workspace intermediate symlinks (.sdd/security, .sdd), symlinked parent on
        # absolute CLI path, and FIFO at policy path all fail closed (never treated as absent/allow-all).
        if sys.platform != "win32":
            ws_in_sec = tmp_path / "ws_in_sec"
            (ws_in_sec / ".sdd").mkdir(parents=True)
            (ws_in_sec / ".sdd" / "security").symlink_to(ws_in_sec / "missing_in_ws_dir")
            with pytest.raises(RolePolicyConfigError):
                load_persisted_policy(ws_in_sec)

            ws_dangling_sdd = tmp_path / "ws_dangling_sdd"
            ws_dangling_sdd.mkdir(parents=True)
            (ws_dangling_sdd / ".sdd").symlink_to(ws_dangling_sdd / "missing_sdd")
            with pytest.raises(RolePolicyConfigError):
                load_persisted_policy(ws_dangling_sdd)

            real_dir = tmp_path / "real_parent"
            real_dir.mkdir()
            (real_dir / "policy.json").write_text('{"docs": ["codex"]}', encoding="utf-8")
            sym_parent = tmp_path / "sym_parent"
            sym_parent.symlink_to(real_dir, target_is_directory=True)
            with pytest.raises(RolePolicyConfigError):
                load_persisted_policy(None, path=sym_parent / "policy.json")

            ws_fifo = tmp_path / "ws_fifo"
            fifo_path = ws_fifo / DEFAULT_POLICY_PATH
            fifo_path.parent.mkdir(parents=True, exist_ok=True)
            os.mkfifo(fifo_path)
            with pytest.raises(RolePolicyConfigError):
                load_persisted_policy(ws_fifo)
