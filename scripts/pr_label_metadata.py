#!/usr/bin/env python3
"""Guard and label PR metadata without checking out PR code or posting comments."""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote

SIZE_LIMITS = (("size/xs", 10), ("size/s", 100), ("size/m", 500), ("size/l", 1000))
SIZE_LABELS = {name for name, _ in SIZE_LIMITS} | {"size/xl"}
IGNORED_FILES = ("package-lock.json", "yarn.lock", "pnpm-lock.yaml", "*.lock")
MAX_FILE_PAGES = 30  # GitHub's pull-request files API exposes at most 3,000 files.


class MetadataError(RuntimeError):
    """An incomplete or changed snapshot must not authorize a label write."""


class GitHub:
    def __init__(self, repository: str) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
            raise MetadataError("Expected one explicit owner/repository.")
        self.repository = repository

    def request(self, route: str, method: str = "GET", body: Any = None) -> Any:
        command = [
            "gh",
            "api",
            "--method",
            method,
            "-H",
            "X-GitHub-Api-Version: 2026-03-10",
            f"repos/{self.repository}/{route}",
        ]
        if body is not None:
            command += ["--input", "-"]
        result = subprocess.run(
            command,
            input=json.dumps(body) if body is not None else None,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        if result.returncode:
            # Do not echo response bodies, credentials, or subprocess environment.
            raise MetadataError(f"GitHub {method} {route.split('?')[0]} failed.")
        return json.loads(result.stdout) if result.stdout.strip() else None


def require_current(
    api: GitHub,
    number: int,
    head: str,
    base: str | None = None,
) -> dict[str, Any]:
    pr = api.request(f"pulls/{number}")
    if (
        pr.get("number") != number
        or pr.get("state") != "open"
        or pr.get("head", {}).get("sha") != head
        or pr.get("base", {}).get("repo", {}).get("full_name") != api.repository
        or not re.fullmatch(r"[0-9a-f]{40}", pr.get("base", {}).get("sha", ""))
        or (base is not None and pr["base"]["sha"] != base)
    ):
        raise MetadataError("PR state, repository, head, or base changed; obtain a fresh plan.")
    return pr


def size_label(changes: int) -> str:
    return next((name for name, limit in SIZE_LIMITS if changes < limit), "size/xl")


def count_changes(api: GitHub, number: int, expected_files: int) -> dict[str, Any]:
    if type(expected_files) is not int or expected_files < 0:
        raise MetadataError("Missing or invalid changed-file count.")
    total = 0
    seen: set[str] = set()
    for page in range(1, min((expected_files + 99) // 100, MAX_FILE_PAGES) + 1):
        files = api.request(f"pulls/{number}/files?per_page=100&page={page}")
        if not isinstance(files, list) or len(files) > 100:
            raise MetadataError("Invalid changed-file page.")
        for item in files:
            name = item.get("filename")
            counts = (item.get("additions"), item.get("deletions"))
            if (
                not isinstance(name, str)
                or name in seen
                or any(type(value) is not int or value < 0 for value in counts)
            ):
                raise MetadataError("Invalid or duplicate changed-file metadata.")
            seen.add(name)
            # These fixed patterns preserve the previous Bash full-path glob behavior.
            if not any(fnmatch.fnmatchcase(name, pattern) for pattern in IGNORED_FILES):
                total += sum(counts)
            if total >= SIZE_LIMITS[-1][1]:
                return {"changes": total, "lower_bound": len(seen) < expected_files}
        if len(files) < 100:
            break
    if len(seen) != expected_files:
        raise MetadataError("Incomplete changed-file pagination; refusing a smaller size.")
    return {"changes": total, "lower_bound": False}


def read_labels(api: GitHub, number: int) -> set[str]:
    names: set[str] = set()
    for page in range(1, 101):
        labels = api.request(f"issues/{number}/labels?per_page=100&page={page}")
        if not isinstance(labels, list) or len(labels) > 100:
            raise MetadataError("Invalid label page.")
        names.update(item["name"] for item in labels)
        if len(labels) < 100:
            return names
    raise MetadataError("Incomplete label pagination.")


def label_size(
    api: GitHub,
    number: int,
    head: str,
    base: str | None = None,
    *,
    apply: bool = False,
) -> dict[str, Any]:
    pr = require_current(api, number, head, base)
    base = pr["base"]["sha"]
    count = count_changes(api, number, pr.get("changed_files"))
    require_current(api, number, head, base)
    before = read_labels(api, number)
    selected = size_label(count["changes"])
    stale = sorted((before & SIZE_LABELS) - {selected})
    result = {
        "number": number,
        "head_sha": head,
        "base_sha": base,
        **count,
        "size_label": selected,
        "labels_before": sorted(before),
        "add": [] if selected in before else [selected],
        "remove": stale,
        "mode": "apply" if apply else "report",
        "status": "PLANNED",
    }
    if not apply:
        return result
    if selected not in before:
        require_current(api, number, head, base)
        api.request(f"issues/{number}/labels", "POST", {"labels": [selected]})
    for label in stale:
        require_current(api, number, head, base)
        api.request(f"issues/{number}/labels/{quote(label, safe='')}", "DELETE")
    after = read_labels(api, number)
    require_current(api, number, head, base)
    if after & SIZE_LABELS != {selected} or not before - SIZE_LABELS <= after:
        raise MetadataError("Label readback differs from the approved size-only delta.")
    return {**result, "labels_after": sorted(after), "status": "VERIFIED"}


def parse_sha(value: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}", value):
        raise argparse.ArgumentTypeError("Expected the complete lowercase 40-character head SHA.")
    return value


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("guard", "size"))
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--number", required=True, type=int)
    parser.add_argument("--expected-head", required=True, type=parse_sha)
    parser.add_argument("--expected-base", type=parse_sha)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.number <= 0:
        parser.error("--number must be positive")
    try:
        api = GitHub(args.repo)
        if args.command == "guard":
            pr = require_current(api, args.number, args.expected_head, args.expected_base)
            result = {
                "pr_number": args.number,
                "head_sha": args.expected_head,
                "base_sha": pr["base"]["sha"],
                "status": "GUARDED",
            }
            if output := os.environ.get("GITHUB_OUTPUT"):
                with Path(output).open("a", encoding="utf-8") as handle:
                    for key in ("pr_number", "head_sha", "base_sha"):
                        handle.write(f"{key}={result[key]}\n")
        else:
            result = label_size(
                api,
                args.number,
                args.expected_head,
                args.expected_base,
                apply=args.apply,
            )
        print(json.dumps(result, sort_keys=True))
        return 0
    except (MetadataError, KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as error:
        print(json.dumps({"status": "HOLD", "reason": str(error)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
