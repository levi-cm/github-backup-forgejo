#!/usr/bin/env python3
"""Audit tracked Git objects without printing any matched secret value."""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import subprocess
import sys


RULES: tuple[tuple[str, re.Pattern[bytes]], ...] = (
    ("credential", re.compile(rb"(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|glpat-[A-Za-z0-9_-]{20,})")),
    ("private-key", re.compile(rb"-----BEGIN (?:OPENSSH |RSA |EC |DSA )?PRIVATE KEY-----")),
    ("cloud-key", re.compile(rb"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("source-home-path", re.compile(rb"/home/[A-Za-z0-9._-]+/(?:github-backup|\.config/gh)(?:/|\b)")),
    ("private-ip", re.compile(
        rb"\b(?:"
        rb"10\.(?!0\.0\.0/8)(?:\d{1,3}\.){2}\d{1,3}|"
        rb"192\.168\.(?!0\.0/16)\d{1,3}\.\d{1,3}|"
        rb"172\.(?:1[6-9]|2[0-9]|3[01])\.(?!0\.0/12)\d{1,3}\.\d{1,3}"
        rb")(?:/\d{1,2})?\b"
    )),
    ("snapshot-id", re.compile(rb"(?i)\b(?:snapshot|restic)[^\n]{0,24}\b[0-9a-f]{8}\b")),
)


def git(repo: Path, *arguments: str, input_data: bytes | None = None) -> bytes:
    completed = subprocess.run(
        ["git", "-C", str(repo), *arguments],
        input=input_data,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if completed.returncode:
        message = completed.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(message or f"git {' '.join(arguments)} failed")
    return completed.stdout


def tracked_blobs(repo: Path):
    seen: set[tuple[str, str]] = set()
    for entry in git(repo, "ls-files", "-s", "-z").split(b"\0"):
        if not entry:
            continue
        metadata, path_raw = entry.split(b"\t", 1)
        _mode, oid_raw, stage = metadata.split()
        if stage != b"0":
            continue
        oid = oid_raw.decode("ascii")
        path = path_raw.decode("utf-8", "replace")
        seen.add((oid, path))
        yield oid, path, git(repo, "cat-file", "-p", oid)
    for raw_line in git(repo, "rev-list", "--objects", "--all").splitlines():
        oid_raw, separator, path_raw = raw_line.partition(b" ")
        if not separator:
            continue
        oid = oid_raw.decode("ascii")
        path = path_raw.decode("utf-8", "replace")
        if (oid, path) in seen or git(repo, "cat-file", "-t", oid).strip() != b"blob":
            continue
        seen.add((oid, path))
        yield oid, path, git(repo, "cat-file", "-p", oid)


def audit(repo: Path, forbidden: list[str]) -> list[tuple[str, str, str]]:
    findings: set[tuple[str, str, str]] = set()
    forbidden_bytes = [("forbidden-literal", value.encode("utf-8")) for value in forbidden if value]
    for oid, path, content in tracked_blobs(repo):
        if b"\x00" in content:
            continue
        for category, pattern in RULES:
            if pattern.search(content):
                findings.add((category, path, oid[:12]))
        for category, literal in forbidden_bytes:
            if literal in content:
                findings.add((category, path, oid[:12]))
    return sorted(findings)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--forbid", action="append", default=[], metavar="LITERAL")
    arguments = parser.parse_args()
    try:
        findings = audit(arguments.repo.resolve(), arguments.forbid)
    except (OSError, RuntimeError) as error:
        print(f"publication audit could not run: {error}", file=sys.stderr)
        return 2
    if findings:
        for category, path, oid in findings:
            print(f"{category}: {path} (blob {oid})")
        print(f"publication audit failed with {len(findings)} finding(s)")
        return 1
    print("publication audit passed: tracked files and Git history are clean")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
