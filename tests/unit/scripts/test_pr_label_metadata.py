"""Boundary, pagination, and stale-head guards for the silent metadata writer."""

from __future__ import annotations

import copy
import fnmatch
import importlib.util
import re
import unittest
from pathlib import Path
from urllib.parse import unquote

SPEC = importlib.util.spec_from_file_location(
    "pr_label_metadata",
    Path(__file__).resolve().parents[3] / "scripts/pr_label_metadata.py",
)
assert SPEC and SPEC.loader
metadata = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(metadata)
HEAD, BASE = "a" * 40, "b" * 40


def changed_file(name: str, additions: int = 1, deletions: int = 0) -> dict:
    return {"filename": name, "additions": additions, "deletions": deletions}


class FakeGitHub:
    repository = "example/project"

    def __init__(self, files=(), labels=()) -> None:
        self.files = list(files)
        self.labels = set(labels)
        self.changed_files = len(self.files)
        self.head, self.base, self.state = HEAD, BASE, "open"
        self.writes = []
        self.file_pages = []
        self.change_after_files = False
        self.change_after_add = False
        self.fail_add = False

    def request(self, route, method="GET", body=None):
        if method != "GET":
            self.writes.append((method, route, body))
            if method == "POST":
                if self.fail_add:
                    raise metadata.MetadataError("addition rejected")
                self.labels.update(body["labels"])
                if self.change_after_add:
                    self.head = "c" * 40
            else:
                self.labels.discard(unquote(route.rsplit("/", 1)[-1]))
            return None
        if route == "pulls/17":
            return {
                "number": 17,
                "state": self.state,
                "head": {"sha": self.head},
                "base": {"sha": self.base, "repo": {"full_name": self.repository}},
                "changed_files": self.changed_files,
            }
        page = int(route.rsplit("=", 1)[-1])
        if "/files?" in route:
            self.file_pages.append(page)
            if self.change_after_files:
                self.head = "c" * 40
            return copy.deepcopy(self.files[(page - 1) * 100 : page * 100])
        return [{"name": name} for name in sorted(self.labels)[(page - 1) * 100 : page * 100]]


class SizePolicyTests(unittest.TestCase):
    def test_dependency_paths_cover_manifests_without_claiming_workflow_changes(self):
        root = Path(__file__).resolve().parents[3]
        text = (root / ".github/labeler.yml").read_text(encoding="utf-8")
        block = text.partition("\ndependencies:\n")[2].split("\n\n", 1)[0]
        patterns = re.findall(r'^\s+- "([^"]+)"\s*$', block, re.MULTILINE)
        cases = {
            "pyproject.toml": True,
            "sdk/pyproject.toml": True,
            "requirements-dev.txt": True,
            "docs/requirements.txt": True,
            "uv.lock": True,
            "tools/uv.lock": True,
            "package.json": True,
            "package-lock.json": True,
            "web/package-lock.json": True,
            ".github/adapter-clis/package.json": True,
            ".github/adapter-clis/package-lock.json": True,
            ".github/workflows/ci.yml": False,
            "docs/assets/webui-renders.json": False,
            "src/example.py": False,
            "web/src/package.json.txt": False,
        }
        for path, expected in cases.items():
            with self.subTest(path=path):
                self.assertEqual(any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns), expected)

    def test_strict_threshold_boundaries(self):
        for count, label in [
            (0, "xs"),
            (9, "xs"),
            (10, "s"),
            (99, "s"),
            (100, "m"),
            (499, "m"),
            (500, "l"),
            (999, "l"),
            (1000, "xl"),
        ]:
            with self.subTest(count=count):
                self.assertEqual(metadata.size_label(count), "size/" + label)

    def test_root_lockfiles_and_full_path_globs(self):
        files = [
            changed_file("package-lock.json", 800),
            changed_file("yarn.lock", 800),
            changed_file("pnpm-lock.yaml", 800),
            changed_file("nested/deps.lock", 800),
            changed_file("nested/package-lock.json", 12, 3),
            changed_file("code.py", 1, 4),
        ]
        result = metadata.label_size(FakeGitHub(files), 17, HEAD)
        self.assertEqual(result["changes"], 20)
        self.assertEqual(result["size_label"], "size/s")

    def test_deleted_lines_still_count(self):
        result = metadata.label_size(FakeGitHub([changed_file("removed.py", 0, 100)]), 17, HEAD)
        self.assertEqual(result["size_label"], "size/m")

    def test_complete_file_pagination(self):
        api = FakeGitHub([changed_file(f"f{i}") for i in range(201)])
        self.assertEqual(metadata.label_size(api, 17, HEAD)["changes"], 201)
        self.assertEqual(api.file_pages, [1, 2, 3])

    def test_incomplete_page_cannot_become_small_label(self):
        api = FakeGitHub([changed_file(f"f{i}") for i in range(100)])
        api.changed_files = 101
        with self.assertRaises(metadata.MetadataError):
            metadata.label_size(api, 17, HEAD, apply=True)
        self.assertFalse(api.writes)

    def test_api_cap_holds_when_ignored_files_hide_tail(self):
        api = FakeGitHub([changed_file(f"f{i}.lock") for i in range(3000)])
        api.changed_files = 3001
        with self.assertRaises(metadata.MetadataError):
            metadata.label_size(api, 17, HEAD, apply=True)
        self.assertFalse(api.writes)

    def test_large_partial_count_is_sufficient_for_xl(self):
        api = FakeGitHub([changed_file("large.py", 1000)])
        api.changed_files = 4000
        result = metadata.label_size(api, 17, HEAD)
        self.assertEqual(result["size_label"], "size/xl")
        self.assertTrue(result["lower_bound"])
        self.assertEqual(api.file_pages, [1])

    def test_invalid_and_duplicate_file_metadata_hold(self):
        for files in [[changed_file("a", -1)], [changed_file("a"), changed_file("a")]]:
            with self.subTest(files=files):
                api = FakeGitHub(files)
                with self.assertRaises(metadata.MetadataError):
                    metadata.label_size(api, 17, HEAD, apply=True)
                self.assertFalse(api.writes)

    def test_report_mode_has_no_writes(self):
        api = FakeGitHub([changed_file("a", 10)], ["size/xs", "bug"])
        result = metadata.label_size(api, 17, HEAD)
        self.assertEqual(result["remove"], ["size/xs"])
        self.assertFalse(api.writes)

    def test_closed_changed_head_and_changed_base_hold(self):
        for field, value in [("state", "closed"), ("head", "c" * 40), ("base", "c" * 40)]:
            with self.subTest(field=field):
                api = FakeGitHub([changed_file("a")])
                setattr(api, field, value)
                with self.assertRaises(metadata.MetadataError):
                    metadata.label_size(api, 17, HEAD, BASE, apply=True)
                self.assertFalse(api.writes)

    def test_head_change_during_reads_prevents_all_writes(self):
        api = FakeGitHub([changed_file("a")])
        api.change_after_files = True
        with self.assertRaises(metadata.MetadataError):
            metadata.label_size(api, 17, HEAD, apply=True)
        self.assertFalse(api.writes)

    def test_add_before_removing_only_stale_size_labels(self):
        api = FakeGitHub([changed_file("a", 1000)], ["size/xs", "size/l", "bug", "size/custom"])
        result = metadata.label_size(api, 17, HEAD, apply=True)
        self.assertEqual(result["status"], "VERIFIED")
        self.assertEqual(api.labels, {"size/xl", "bug", "size/custom"})
        self.assertEqual([call[0] for call in api.writes], ["POST", "DELETE", "DELETE"])
        self.assertTrue(all("/comments" not in call[1] for call in api.writes))

    def test_failed_add_never_removes_previous_size(self):
        api = FakeGitHub([changed_file("a", 10)], ["size/xs"])
        api.fail_add = True
        with self.assertRaises(metadata.MetadataError):
            metadata.label_size(api, 17, HEAD, apply=True)
        self.assertEqual(api.labels, {"size/xs"})
        self.assertEqual(len(api.writes), 1)

    def test_changed_head_after_add_prevents_removal(self):
        api = FakeGitHub([changed_file("a", 10)], ["size/xs"])
        api.change_after_add = True
        with self.assertRaises(metadata.MetadataError):
            metadata.label_size(api, 17, HEAD, apply=True)
        self.assertEqual(len(api.writes), 1)

    def test_current_size_is_idempotent_and_preserves_paginated_labels(self):
        labels = {f"area-{i}" for i in range(105)} | {"size/xs"}
        api = FakeGitHub([changed_file("a")], labels)
        metadata.label_size(api, 17, HEAD, apply=True)
        self.assertEqual(api.labels, labels)
        self.assertFalse(api.writes)


if __name__ == "__main__":
    unittest.main()
