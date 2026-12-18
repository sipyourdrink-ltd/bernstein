#!/usr/bin/env python3
"""Pinned-SHA design-system sync & offline CI verifier for sipyourdrink-ltd/design.

Modes:
  python3 tools/sync_design.py --check
    Offline CI check (requires zero private-repo credentials):
      1. Validates `design.lock.json` schema, repository slug, paths, and 40-char pinned `ref`.
      2. Verifies every mapped local file stays inside repo root and matches its locked SHA-256 digest.
      3. Scans `hygienePaths` for zero banned Unicode TR51 emoji codepoints and strict finite JSON.

  python3 tools/sync_design.py --sync [--design-dir /path/to/design] [--ref <40-hex-sha>]
    Developer/agent sync:
      1. Resolves exact 40-char commit SHA from `--ref`, `$DESIGN_REF`, `--design-dir`, or `gh api`.
      2. Prefetches all upstream blobs in memory before writing (atomic working-tree update).
      3. Writes mapped local files within repo root, updates `design.lock.json`, and runs `--check`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.parse
from pathlib import Path

SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
SHA64_RE = re.compile(r"^[0-9a-f]{64}$")
REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*$")
SAFE_REL_PATH_RE = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._/-]*$")
SAFE_REF_RE = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._/-]*$")

# Unicode TR51 Emoji_Presentation=Yes characters + Variation Selector-16 (U+FE0F) sequences.
EMOJI_RE = re.compile(
    "(?:["
    "\U0001F004\U0001F0CF\U0001F18E"
    "\U0001F191-\U0001F19A"
    "\U0001F1E6-\U0001F1FF"
    "\U0001F201\U0001F21A\U0001F22F"
    "\U0001F232-\U0001F236"
    "\U0001F238-\U0001F23A"
    "\U0001F250-\U0001F251"
    "\U0001F300-\U0001FAFF"
    "\u231A-\u231B\u23E9-\u23EC\u23F0\u23F3\u25FD-\u25FE"
    "\u2614-\u2615\u2648-\u2653\u267F\u2693\u26A1\u26AA-\u26AB"
    "\u26BD-\u26BE\u26C4-\u26C5\u26CE\u26D4\u26EA\u26F2-\u26F3"
    "\u26F5\u26FA\u26FD\u2705\u270A-\u270B\u2728\u274C\u274E"
    "\u2753-\u2755\u2757\u2795-\u2797\u27B0\u27BF\u2B1B-\u2B1C"
    "\u2B50\u2B55"
    r"]|[^\s][\uFE0F\u20E3])"
)

SKIP_DIRS = {
    ".git",
    "node_modules",
    ".next",
    "dist",
    "build",
    "out",
    "coverage",
    "vendor",
    ".venv",
    "__pycache__",
}

EXTS = {".ts", ".tsx", ".js", ".jsx", ".html", ".css", ".json"}
DEFAULT_EXCLUDES = ["packages/templates", "public/cv/layouts", "tests", "__tests__"]


def reject_non_finite(token: str) -> None:
    raise ValueError(f"non-standard JSON constant {token!r}")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def validate_rel_path(rel: str, label: str, allow_dot: bool = False) -> None:
    if not isinstance(rel, str) or not rel:
        raise ValueError(f"{label} must be a non-empty string")
    if rel == ".":
        if allow_dot:
            return
        raise ValueError(f"{label} cannot be '.'")
    if (
        not SAFE_REL_PATH_RE.match(rel)
        or rel.startswith(("/", "-"))
        or rel.endswith("/")
        or "//" in rel
        or any(seg in {"", ".", ".."} for seg in rel.split("/"))
    ):
        raise ValueError(f"unsafe {label}: {rel!r}")


def resolve_confined(root: Path, rel: str, label: str, allow_missing: bool = False, allow_dot: bool = False) -> Path:
    validate_rel_path(rel, label, allow_dot=allow_dot)
    root_real = root.resolve()
    candidate = root / rel
    cur = root_real
    if rel != ".":
        parts = rel.split("/")
        for idx, part in enumerate(parts):
            nxt = cur / part
            is_last = idx == len(parts) - 1
            if nxt.is_symlink():
                raise ValueError(f"refusing symlink in {label}: {rel!r}")
            if nxt.exists():
                resolved_nxt = nxt.resolve()
                if not resolved_nxt.is_relative_to(root_real):
                    raise ValueError(f"{label} escapes repository root: {rel!r}")
                cur = resolved_nxt
            else:
                if not allow_missing:
                    if is_last:
                        return candidate
                    raise ValueError(f"missing parent directory for {label}: {rel!r}")
                cur = nxt
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root_real):
        raise ValueError(f"{label} escapes repository root: {rel!r}")
    return candidate


def is_excluded(rel: str, parts: tuple[str, ...], excludes: list[str]) -> bool:
    for ex in excludes:
        norm = Path(ex).as_posix().strip("/")
        if not norm or norm == ".":
            continue
        if "/" in norm:
            if rel == norm or rel.startswith(norm + "/"):
                return True
        elif norm in parts:
            return True
    return False


def scan_emoji(root: Path, rel_paths: list[str], excludes: list[str]) -> tuple[int, list[tuple[str, int, str, str]]]:
    hits: list[tuple[str, int, str, str]] = []
    scanned = 0
    root_real = root.resolve()
    for rel in rel_paths:
        target = resolve_confined(root, rel, "hygienePath", allow_missing=False, allow_dot=True)
        if not target.exists():
            raise RuntimeError(f"hygiene path does not exist: {rel}")
        target_real = target.resolve()
        files = [target] if target.is_file() else sorted(target.rglob("*"))
        for f in files:
            if f.is_symlink():
                continue
            f_real = f.resolve()
            if not f_real.is_relative_to(root_real) or not f_real.is_file():
                continue
            rel_to_target = () if target.is_file() else f_real.relative_to(target_real).parts
            if any(p in SKIP_DIRS for p in rel_to_target):
                continue
            rel_parts = f_real.relative_to(root_real).parts
            if f.suffix.lower() not in EXTS:
                continue
            rel_f = f_real.relative_to(root_real).as_posix()
            if is_excluded(rel_f, rel_parts, excludes):
                continue
            text = f.read_text(encoding="utf-8")
            if f.suffix.lower() == ".json":
                json.loads(text, parse_constant=reject_non_finite)
            scanned += 1
            for lineno, line in enumerate(text.splitlines(), 1):
                found = EMOJI_RE.findall(line)
                if found:
                    hits.append((rel_f, lineno, "".join(sorted(set(found))), line.strip()[:120]))
    return scanned, hits


def validate_repo_slug(repo_slug: object) -> str:
    if (
        not isinstance(repo_slug, str)
        or not REPO_SLUG_RE.match(repo_slug)
        or ".." in repo_slug
        or any(seg in {".", ".."} for seg in repo_slug.split("/"))
    ):
        raise ValueError(f"invalid source repository slug: {repo_slug!r}")
    return repo_slug


def load_lock(lock_path: Path) -> dict:
    raw = json.loads(lock_path.read_text(encoding="utf-8"), parse_constant=reject_non_finite)
    if not isinstance(raw, dict):
        raise ValueError("lockfile root must be a JSON object")
    return raw


def resolve_ref(design_dir: Path | None, explicit_ref: str | None, repo_slug: str) -> str:
    cand = explicit_ref or os.environ.get("DESIGN_REF")
    if cand is not None:
        if not isinstance(cand, str) or not SAFE_REF_RE.match(cand) or cand.startswith("-") or ".." in cand:
            raise ValueError(f"unsafe ref {cand!r}")
        if SHA40_RE.match(cand):
            return cand
        if design_dir and (design_dir / ".git").exists():
            return subprocess.check_output(
                ["git", "-C", str(design_dir), "rev-parse", "--verify", "--end-of-options", f"{cand}^{{commit}}"],
                text=True,
            ).strip()
        enc_ref = urllib.parse.quote(cand, safe="")
        return subprocess.check_output(
            ["gh", "api", f"repos/{repo_slug}/commits/{enc_ref}", "--jq", ".sha"],
            text=True,
        ).strip()
    if design_dir and (design_dir / ".git").exists():
        return subprocess.check_output(
            ["git", "-C", str(design_dir), "rev-parse", "--verify", "HEAD^{commit}"],
            text=True,
        ).strip()
    return subprocess.check_output(
        ["gh", "api", f"repos/{repo_slug}/commits/main", "--jq", ".sha"],
        text=True,
    ).strip()


def fetch_upstream_blob(design_dir: Path | None, repo_slug: str, ref: str, upstream_path: str) -> bytes:
    validate_rel_path(upstream_path, "upstream path")
    if upstream_path == ".":
        raise ValueError("upstream path cannot be '.'")
    if design_dir and (design_dir / ".git").exists():
        res = subprocess.run(
            ["git", "-C", str(design_dir), "show", f"{ref}:{upstream_path}"],
            capture_output=True,
            check=False,
        )
        if res.returncode == 0:
            return res.stdout
    enc_path = "/".join(urllib.parse.quote(seg, safe="") for seg in upstream_path.split("/"))
    return subprocess.check_output(
        [
            "gh",
            "api",
            f"repos/{repo_slug}/contents/{enc_path}?ref={ref}",
            "-H",
            "Accept: application/vnd.github.raw",
        ]
    )


def extract_excludes(lock: dict) -> list[str]:
    if "excludePaths" in lock and lock["excludePaths"] is not None:
        ex = lock["excludePaths"]
        if not isinstance(ex, list) or not all(isinstance(x, str) for x in ex):
            raise ValueError("excludePaths must be a list of strings")
        return ex
    return list(DEFAULT_EXCLUDES)


def run_check(root: Path, lock_path: Path) -> int:
    if not lock_path.is_file():
        print(f"sync_design FAIL: missing {lock_path}", file=sys.stderr)
        return 1

    try:
        lock = load_lock(lock_path)
        repo_slug = validate_repo_slug(lock.get("source"))
        ref = lock.get("ref", "")
        sv = lock.get("schemaVersion")
        if isinstance(sv, bool) or sv != 1 or not isinstance(ref, str) or not SHA40_RE.match(ref):
            raise ValueError(f"invalid schemaVersion or non-40-hex ref {ref!r}")
        files = lock.get("files")
        if not isinstance(files, dict) or not files:
            raise ValueError("files must be a non-empty object")
        hygiene_paths = lock.get("hygienePaths") if "hygienePaths" in lock and lock["hygienePaths"] is not None else ["."]
        if not isinstance(hygiene_paths, list) or not hygiene_paths or not all(isinstance(x, str) for x in hygiene_paths):
            raise ValueError("hygienePaths must be a non-empty list of strings")
        excludes = extract_excludes(lock)
    except Exception as exc:
        print(f"sync_design FAIL: invalid {lock_path.name}: {exc}", file=sys.stderr)
        return 1

    drifted: list[str] = []
    for local_rel, meta in sorted(files.items()):
        try:
            if not isinstance(meta, dict):
                raise ValueError(f"entry for {local_rel!r} must be an object")
            upstream = meta.get("upstream", "")
            validate_rel_path(upstream, f"upstream for {local_rel!r}")
            expected = meta.get("sha256", "")
            if not isinstance(expected, str) or not SHA64_RE.match(expected):
                raise ValueError(f"invalid sha256 for {local_rel!r}")
            p = resolve_confined(root, local_rel, f"local path {local_rel!r}", allow_missing=False)
        except Exception as exc:
            print(f"sync_design FAIL: {exc}", file=sys.stderr)
            return 1

        if not p.is_file():
            drifted.append(f"{local_rel} (missing; upstream={meta.get('upstream')})")
            continue
        actual = sha256_bytes(p.read_bytes())
        if actual != expected:
            drifted.append(f"{local_rel} (sha256 {actual[:12]} != locked {expected[:12]})")

    if drifted:
        print("sync_design FAIL: drifted or missing vendored design artifacts:", file=sys.stderr)
        for item in drifted:
            print(f"  - {item}", file=sys.stderr)
        return 1

    try:
        scanned, hits = scan_emoji(root, hygiene_paths, excludes)
    except Exception as exc:
        print(f"sync_design FAIL: {exc}", file=sys.stderr)
        return 1

    if scanned == 0:
        print(f"sync_design FAIL: scanned 0 UI/JSON files across {hygiene_paths!r}", file=sys.stderr)
        return 1

    if hits:
        print(f"sync_design FAIL: {len(hits)} line(s) contain banned emoji codepoints:", file=sys.stderr)
        for rel, lineno, chars, snippet in hits[:40]:
            print(f"  {rel}:{lineno} [{chars}] {snippet}", file=sys.stderr)
        return 1

    print(
        f"sync_design PASS: {len(files)} artifact(s) match {repo_slug}@{ref[:8]} "
        f"and 0 emoji across {scanned} UI/JSON file(s)."
    )
    return 0


def run_sync(root: Path, lock_path: Path, design_dir: Path | None, explicit_ref: str | None) -> int:
    if not lock_path.is_file():
        print(f"sync_design FAIL: create {lock_path.name} with file mappings before --sync", file=sys.stderr)
        return 1

    try:
        lock = load_lock(lock_path)
        repo_slug = validate_repo_slug(lock.get("source", "sipyourdrink-ltd/design"))
        files = lock.get("files")
        if not isinstance(files, dict) or not files:
            raise ValueError("files must be a non-empty object")
        ref = resolve_ref(design_dir, explicit_ref, repo_slug)
        if not SHA40_RE.match(ref):
            raise ValueError(f"resolved ref {ref!r} is not a 40-char commit SHA")

        staged: list[tuple[Path, str, bytes]] = []
        for local_rel, meta in sorted(files.items()):
            if not isinstance(meta, dict) or "upstream" not in meta:
                raise ValueError(f"entry for {local_rel!r} missing upstream path")
            dest = resolve_confined(root, local_rel, f"local path {local_rel!r}", allow_missing=True)
            if dest.exists() and dest.is_dir():
                raise ValueError(f"local path {local_rel!r} is an existing directory")
            blob = fetch_upstream_blob(design_dir, repo_slug, ref, meta["upstream"])
            staged.append((dest, local_rel, blob))
    except Exception as exc:
        print(f"sync_design FAIL: {exc}", file=sys.stderr)
        return 1

    for dest, local_rel, blob in staged:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(blob)
        files[local_rel]["sha256"] = sha256_bytes(blob)

    lock["schemaVersion"] = 1
    lock["source"] = repo_slug
    lock["ref"] = ref
    lock_path.write_text(json.dumps(lock, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"sync_design: synced {len(staged)} artifact(s) from {repo_slug}@{ref[:8]}")
    return run_check(root, lock_path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync or verify sipyourdrink-ltd/design artifacts.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help="Verify design.lock.json digests and zero-emoji hygiene")
    group.add_argument("--sync", action="store_true", help="Sync mapped files from sipyourdrink-ltd/design")
    parser.add_argument("--root", default=None, help="Consumer repository root (defaults to parent of tools/)")
    parser.add_argument("--lock", default="design.lock.json", help="Lockfile path relative to root")
    parser.add_argument(
        "--design-dir",
        default=os.environ.get("DESIGN_DIR"),
        help="Optional local checkout of sipyourdrink-ltd/design (or set $DESIGN_DIR)",
    )
    parser.add_argument("--ref", default=None, help="Exact commit SHA or ref in sipyourdrink-ltd/design")
    args = parser.parse_args(argv)

    script_path = Path(__file__).resolve()
    default_root = script_path.parent.parent if script_path.parent.name in {"tools", "scripts"} else Path.cwd()
    root = Path(args.root).resolve() if args.root else default_root
    try:
        lock_path = resolve_confined(root, args.lock, "lockfile path", allow_missing=True)
    except Exception as exc:
        print(f"sync_design FAIL: {exc}", file=sys.stderr)
        return 1
    design_dir = Path(args.design_dir).resolve() if args.design_dir and Path(args.design_dir).exists() else None

    if args.sync:
        return run_sync(root, lock_path, design_dir, args.ref)
    return run_check(root, lock_path)


if __name__ == "__main__":
    raise SystemExit(main())
