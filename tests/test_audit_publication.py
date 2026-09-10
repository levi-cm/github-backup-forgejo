#!/usr/bin/env python3
"""Behavior tests for the publication safety audit."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
AUDIT = ROOT / "scripts" / "audit-publication.py"


class PublicationAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self.workspace = tempfile.TemporaryDirectory()
        self.repo = Path(self.workspace.name)
        subprocess.run(["git", "init", "-q", "-b", "main", self.repo], check=True)
        subprocess.run(["git", "-C", self.repo, "config", "user.name", "Audit Test"], check=True)
        subprocess.run(["git", "-C", self.repo, "config", "user.email", "audit@example.test"], check=True)

    def tearDown(self) -> None:
        self.workspace.cleanup()

    def write_commit(self, path: str, content: str) -> None:
        destination = self.repo / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(content, encoding="utf-8")
        subprocess.run(["git", "-C", self.repo, "add", path], check=True)
        subprocess.run(["git", "-C", self.repo, "commit", "-q", "-m", "fixture"], check=True)

    def run_audit(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["python3", str(AUDIT), "--repo", str(self.repo), *arguments],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )

    def test_rejects_token_without_echoing_its_value(self) -> None:
        secret = "ghp_" + "A" * 36
        self.write_commit("accidental.txt", f"access_token={secret}\n")

        result = self.run_audit()

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("credential", result.stdout)
        self.assertIn("accidental.txt", result.stdout)
        self.assertNotIn(secret, result.stdout + result.stderr)

    def test_rejects_a_secret_staged_but_not_committed(self) -> None:
        secret = "github_pat_" + "B" * 30
        destination = self.repo / "staged.txt"
        destination.write_text(secret + "\n", encoding="utf-8")
        subprocess.run(["git", "-C", self.repo, "add", "staged.txt"], check=True)

        result = self.run_audit()

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("credential", result.stdout)
        self.assertIn("staged.txt", result.stdout)
        self.assertNotIn(secret, result.stdout + result.stderr)

    def test_forbidden_literal_is_found_after_deletion_from_head(self) -> None:
        private_identifier = "private-installation-marker"
        self.write_commit("old.txt", private_identifier + "\n")
        (self.repo / "old.txt").unlink()
        subprocess.run(["git", "-C", self.repo, "add", "-u"], check=True)
        subprocess.run(["git", "-C", self.repo, "commit", "-q", "-m", "remove fixture"], check=True)

        result = self.run_audit("--forbid", private_identifier)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("forbidden-literal", result.stdout)
        self.assertIn("old.txt", result.stdout)
        self.assertNotIn(private_identifier, result.stdout + result.stderr)

    def test_clean_repository_passes(self) -> None:
        self.write_commit("README.md", "Portable backup documentation.\n")

        result = self.run_audit()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("publication audit passed", result.stdout)

    def test_allows_scores_and_network_cidrs_but_rejects_host_addresses(self) -> None:
        self.write_commit(
            "policy.txt",
            "score=10.0 networks=10.0.0.0/8,172.16.0.0/12,192.168.0.0/16\n",
        )

        clean = self.run_audit()
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)

        host_address = ".".join(("192", "168", "44", "23"))
        self.write_commit("host.txt", f"management={host_address}\n")
        unsafe = self.run_audit()
        self.assertEqual(unsafe.returncode, 1, unsafe.stdout + unsafe.stderr)
        self.assertIn("private-ip", unsafe.stdout)
        self.assertIn("host.txt", unsafe.stdout)


if __name__ == "__main__":
    unittest.main()
