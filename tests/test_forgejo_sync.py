#!/usr/bin/env python3
"""Behavior tests for the local backup-to-Forgejo synchronizer."""

import csv
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest


ROOT = Path(__file__).resolve().parents[1]
SYNC = ROOT / "scripts" / "forgejo_sync.py"
SYNC_WRAPPER = ROOT / "scripts" / "forgejo-sync.sh"
STAMP = "2026-09-09T10:00:00Z"


FAKE_GIT = r'''#!/usr/bin/env python3
import json, os, pathlib, subprocess, sys
if "push" not in sys.argv[1:]:
    sys.exit(subprocess.run(["/usr/bin/git", *sys.argv[1:]]).returncode)
log = pathlib.Path(os.environ["FAKE_GIT_LOG"])
record = {"argv": sys.argv[1:], "token_env": os.environ.get("FORGEJO_SYNC_TOKEN"),
          "ssl_ca": os.environ.get("GIT_SSL_CAINFO")}
askpass = os.environ.get("GIT_ASKPASS")
if askpass:
    record["username"] = subprocess.run([askpass, "Username for local Forgejo"],
                                         text=True, capture_output=True, check=True).stdout.strip()
    record["password"] = subprocess.run([askpass, "Password for local Forgejo"],
                                         text=True, capture_output=True, check=True).stdout.strip()
with log.open("a", encoding="utf-8") as stream:
    stream.write(json.dumps(record) + "\n")
fail_repository = os.environ.get("FAKE_GIT_FAIL_REPOSITORY", "")
fail_mode = os.environ.get("FAKE_GIT_FAIL_MODE", "")
matches_repo = fail_repository and any(f"/{fail_repository}.git" in arg for arg in sys.argv)
matches_mode = not fail_mode or (fail_mode == "lfs" and "lfs" in sys.argv[1:])
sys.exit(23 if matches_repo and matches_mode else 0)
'''


class ApiHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.calls.append(("GET", self.path, None, self.headers.get("Authorization")))
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length))
        self.server.calls.append(("POST", self.path, payload, self.headers.get("Authorization")))
        self.send_response(201)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b"{}")

    def do_PATCH(self):
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length))
        self.server.calls.append(("PATCH", self.path, payload, self.headers.get("Authorization")))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        response = dict(payload)
        if getattr(self.server, "forced_default_branch", None):
            response["default_branch"] = self.server.forced_default_branch
        self.wfile.write(json.dumps(response).encode())

    def log_message(self, _format, *_arguments):
        pass


class ForgejoSyncTests(unittest.TestCase):
    def setUp(self):
        self.workspace = tempfile.TemporaryDirectory()
        self.root = Path(self.workspace.name)
        self.base = self.root / "backup"
        (self.base / "config").mkdir(parents=True)
        self.token_file = self.root / "sync-secret"
        self.token_file.write_text("test-only-secret\n", encoding="utf-8")
        self.token_file.chmod(0o600)
        self.forgejo_url = "http://127.0.0.1:1"
        self.api = None

    def tearDown(self):
        if self.api:
            self.api.shutdown()
            self.api.server_close()
            self.api_thread.join()
        self.workspace.cleanup()

    def start_api(self):
        self.api = ThreadingHTTPServer(("127.0.0.1", 0), ApiHandler)
        self.api.calls = []
        self.api_thread = threading.Thread(target=self.api.serve_forever, daemon=True)
        self.api_thread.start()
        self.forgejo_url = f"http://127.0.0.1:{self.api.server_port}"

    def install_fake_git(self):
        path = self.root / "git"
        path.write_text(FAKE_GIT, encoding="utf-8")
        path.chmod(0o700)
        self.git_log = self.root / "git-calls.jsonl"
        return path

    def write_source_state(self, rows):
        path = self.base / "config" / "repository-state.tsv"
        with path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
            writer.writerow(("owner", "repository", "last_success_utc"))
            writer.writerows(rows)

    def write_sync_state(self, rows):
        path = self.base / "config" / "forgejo-sync-state.tsv"
        with path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
            writer.writerow(("owner", "repository", "source_success_utc", "synced_utc"))
            writer.writerows(rows)

    def add_mirror(self, owner="alice", repository="demo"):
        mirror = self.base / "data" / owner / "repositories" / repository / "repository"
        mirror.mkdir(parents=True)
        subprocess.run(["git", "init", "--bare", "-q", str(mirror)], check=True)
        return mirror

    def add_commit(self, mirror, branch="main"):
        worktree = self.root / f"work-{mirror.parent.parent.name}-{branch}"
        subprocess.run(["git", "init", "-q", str(worktree)], check=True)
        subprocess.run(["git", "-C", str(worktree), "config", "user.name", "Sync Tester"], check=True)
        subprocess.run(["git", "-C", str(worktree), "config", "user.email", "sync@example.invalid"], check=True)
        (worktree / "README.md").write_text("mirror fixture\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(worktree), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(worktree), "commit", "-q", "-m", "fixture"], check=True)
        subprocess.run(["git", "-C", str(worktree), "branch", "-M", branch], check=True)
        subprocess.run(["git", "-C", str(worktree), "push", "-q", str(mirror), branch], check=True)
        return worktree

    def run_sync(self, *arguments, environment=None):
        return subprocess.run(
            ["python3", "-B", str(SYNC), "--base", str(self.base),
             "--forgejo-url", self.forgejo_url, "--token-file", str(self.token_file),
             *arguments],
            text=True, capture_output=True, env=os.environ | (environment or {}),
        )

    def tree(self):
        return {
            str(path.relative_to(self.base)): path.read_bytes()
            for path in self.base.rglob("*") if path.is_file()
        }

    def test_dry_run_reports_due_mirror_without_mutating_files(self):
        # Performing API, Git, lock-file, or state writes would change this tree.
        self.write_source_state([("alice", "demo", STAMP)])
        self.add_mirror()
        before = self.tree()

        result = self.run_sync("--dry-run")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("alice/demo", result.stdout)
        self.assertIn("due", result.stdout.lower())
        self.assertEqual(self.tree(), before)

    def test_dry_run_skips_repository_already_synced_from_same_success(self):
        # Ignoring sync state would repeatedly push an unchanged backup.
        self.write_source_state([("alice", "demo", STAMP)])
        self.write_sync_state([("alice", "demo", STAMP, "2026-09-09T10:01:00Z")])
        self.add_mirror()

        result = self.run_sync("--dry-run")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("alice/demo", result.stdout)

    def test_full_dry_run_reselects_an_identically_stamped_repository(self):
        self.write_source_state([("alice", "demo", STAMP)])
        self.write_sync_state([("alice", "demo", STAMP, "2026-09-09T10:01:00Z")])
        self.add_mirror()

        result = self.run_sync("--dry-run", "--full")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("alice/demo", result.stdout)

    def test_missing_successful_mirror_fails_without_advancing_sync_state(self):
        # Silently skipping a missing authoritative mirror would hide data loss.
        self.write_source_state([("alice", "missing", STAMP)])

        result = self.run_sync("--dry-run")

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("missing mirror", result.stderr.lower())
        self.assertFalse((self.base / "config" / "forgejo-sync-state.tsv").exists())

    def test_rejects_unsafe_owner_or_repository_names_before_path_use(self):
        # Accepting traversal or URL delimiters could escape the backup tree or API path.
        self.write_source_state([("../escape", "demo?admin=true", STAMP)])

        result = self.run_sync("--dry-run")

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("unsafe repository name", result.stderr.lower())
        self.assertNotIn(str(self.token_file), result.stderr)

    def test_creates_private_api_objects_then_mirrors_supported_refs_once(self):
        # Forgejo blocks its internal pull namespace, but branches, tags, and notes must mirror.
        self.start_api()
        fake_git = self.install_fake_git()
        mirror = self.add_mirror()
        self.write_source_state([("alice", "demo", STAMP)])

        result = self.run_sync(environment={"GIT_BIN": str(fake_git),
                                            "FAKE_GIT_LOG": str(self.git_log)})

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = self.api.calls
        self.assertEqual([(method, path) for method, path, _payload, _auth in calls], [
            ("GET", "/api/v1/orgs/alice"),
            ("POST", "/api/v1/orgs"),
            ("GET", "/api/v1/repos/alice/demo"),
            ("POST", "/api/v1/orgs/alice/repos"),
        ])
        self.assertEqual(calls[1][2]["username"], "alice")
        self.assertEqual(calls[1][2]["visibility"], "private")
        self.assertEqual(calls[3][2], {
            "name": "demo", "private": True, "auto_init": False,
            "has_issues": False, "has_projects": False, "has_pull_requests": False,
            "has_wiki": False,
        })
        git_calls = [json.loads(line) for line in self.git_log.read_text().splitlines()
                     if "lfs" not in json.loads(line)["argv"]]
        self.assertEqual(git_calls[0]["argv"], [
            f"--git-dir={mirror}", "push", "--prune", f"{self.forgejo_url}/alice/demo.git",
            "+refs/heads/*:refs/heads/*",
            "+refs/tags/*:refs/tags/*",
            "+refs/notes/*:refs/notes/*",
        ])
        self.assertEqual(git_calls[0]["username"], "forgejo-sync")
        self.assertEqual(git_calls[0]["password"], "test-only-secret")
        self.assertIsNone(git_calls[0]["token_env"])
        self.assertNotIn("test-only-secret", " ".join(git_calls[0]["argv"]))
        self.assertNotIn("test-only-secret", result.stdout + result.stderr)

    def test_git_uses_configured_private_ca_without_putting_secret_in_environment(self):
        # Omitting GIT_SSL_CAINFO makes authenticated HTTPS cloning fail against the local CA.
        self.start_api()
        fake_git = self.install_fake_git()
        self.add_mirror()
        self.write_source_state([("alice", "demo", STAMP)])
        ca_file = self.root / "forgejo-ca.crt"
        ca_file.write_text("test CA placeholder\n", encoding="utf-8")

        result = self.run_sync("--ca-file", str(ca_file), environment={
            "GIT_BIN": str(fake_git), "FAKE_GIT_LOG": str(self.git_log),
        })

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        record = json.loads(self.git_log.read_text().splitlines()[0])
        self.assertEqual(record["ssl_ca"], str(ca_file))
        self.assertIsNone(record["token_env"])

    def test_sets_forgejo_default_branch_from_valid_source_head_after_push(self):
        # Leaving Forgejo's global default can make a fully mirrored repository look empty.
        self.start_api()
        fake_git = self.install_fake_git()
        mirror = self.add_mirror()
        self.add_commit(mirror, "trunk")
        subprocess.run(["git", f"--git-dir={mirror}", "symbolic-ref", "HEAD", "refs/heads/trunk"],
                       check=True)
        self.write_source_state([("alice", "demo", STAMP)])

        result = self.run_sync(environment={"GIT_BIN": str(fake_git),
                                            "FAKE_GIT_LOG": str(self.git_log)})

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        patches = [(path, payload) for method, path, payload, _auth in self.api.calls
                   if method == "PATCH"]
        self.assertEqual(patches, [("/api/v1/repos/alice/demo", {"default_branch": "trunk"})])

    def test_default_branch_mismatch_keeps_repository_due(self):
        self.start_api()
        self.api.forced_default_branch = "master"
        fake_git = self.install_fake_git()
        mirror = self.add_mirror()
        self.add_commit(mirror, "main")
        subprocess.run(["git", f"--git-dir={mirror}", "symbolic-ref", "HEAD", "refs/heads/main"],
                       check=True)
        self.write_source_state([("alice", "demo", STAMP)])

        result = self.run_sync(environment={"GIT_BIN": str(fake_git),
                                            "FAKE_GIT_LOG": str(self.git_log)})

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("default branch", result.stderr.lower())
        self.assertFalse((self.base / "config" / "forgejo-sync-state.tsv").exists())

    def test_missing_source_head_falls_back_to_first_existing_branch(self):
        # Sending a dangling bare HEAD would still leave Forgejo's file browser empty.
        self.start_api()
        fake_git = self.install_fake_git()
        mirror = self.add_mirror()
        self.add_commit(mirror, "zeta")
        self.add_commit(mirror, "alpha")
        self.write_source_state([("alice", "demo", STAMP)])

        result = self.run_sync(environment={"GIT_BIN": str(fake_git),
                                            "FAKE_GIT_LOG": str(self.git_log)})

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        patches = [payload for method, _path, payload, _auth in self.api.calls if method == "PATCH"]
        self.assertEqual(patches, [{"default_branch": "alpha"}])

    def test_lfs_objects_are_pushed_and_lfs_failure_keeps_repository_due(self):
        # Advancing state before LFS transfer would produce clones with missing large files.
        self.start_api()
        fake_git = self.install_fake_git()
        mirror = self.add_mirror()
        lfs_object = mirror / "lfs" / "objects" / "aa" / "bb" / ("a" * 64)
        lfs_object.parent.mkdir(parents=True)
        lfs_object.write_bytes(b"large file fixture")
        self.write_source_state([("alice", "demo", STAMP)])
        environment = {
            "GIT_BIN": str(fake_git), "FAKE_GIT_LOG": str(self.git_log),
            "FAKE_GIT_FAIL_REPOSITORY": "demo", "FAKE_GIT_FAIL_MODE": "lfs",
        }

        failed = self.run_sync(environment=environment)

        self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
        self.assertFalse((self.base / "config" / "forgejo-sync-state.tsv").exists())
        commands = [json.loads(line)["argv"] for line in self.git_log.read_text().splitlines()]
        self.assertEqual(commands, [
            [f"--git-dir={mirror}", "push", "--prune", f"{self.forgejo_url}/alice/demo.git",
             "+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*",
             "+refs/notes/*:refs/notes/*"],
            [f"--git-dir={mirror}", "lfs", "push", "--all", f"{self.forgejo_url}/alice/demo.git"],
        ])

        retried = self.run_sync(environment=environment | {
            "FAKE_GIT_FAIL_REPOSITORY": "", "FAKE_GIT_FAIL_MODE": "",
        })
        self.assertEqual(retried.returncode, 0, retried.stdout + retried.stderr)
        self.assertTrue((self.base / "config" / "forgejo-sync-state.tsv").is_file())

    def test_success_atomically_records_source_stamp_and_prevents_repeat_push(self):
        # Missing or partial state persistence would re-push a repository after success.
        self.start_api()
        fake_git = self.install_fake_git()
        self.add_mirror()
        self.write_source_state([("alice", "demo", STAMP)])
        environment = {"GIT_BIN": str(fake_git), "FAKE_GIT_LOG": str(self.git_log)}

        first = self.run_sync(environment=environment)
        second = self.run_sync("--dry-run", environment=environment)

        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        state_path = self.base / "config" / "forgejo-sync-state.tsv"
        self.assertTrue(state_path.is_file(), "successful sync did not create its state file")
        with state_path.open(newline="") as stream:
            rows = list(csv.DictReader(stream, delimiter="\t"))
        self.assertEqual([(row["owner"], row["repository"], row["source_success_utc"])
                          for row in rows], [("alice", "demo", STAMP)])
        self.assertTrue(rows[0]["synced_utc"].endswith("Z"))
        mode = state_path.stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)
        self.assertNotIn("alice/demo", second.stdout)
        self.assertEqual(list((self.base / "config").glob(".forgejo-sync-state.tsv.*")), [])

    def test_failed_push_is_retried_while_other_successes_are_retained(self):
        # Aborting or advancing failed state would respectively delay healthy repos or lose the retry.
        self.start_api()
        fake_git = self.install_fake_git()
        self.add_mirror(repository="a-fail")
        self.add_mirror(repository="z-ok")
        self.write_source_state([
            ("alice", "a-fail", STAMP),
            ("alice", "z-ok", STAMP),
        ])
        environment = {
            "GIT_BIN": str(fake_git), "FAKE_GIT_LOG": str(self.git_log),
            "FAKE_GIT_FAIL_REPOSITORY": "a-fail",
        }

        failed = self.run_sync(environment=environment)
        state_after_failure = self.base / "config" / "forgejo-sync-state.tsv"
        self.assertTrue(state_after_failure.is_file(), "healthy repository was not retained")
        with state_after_failure.open(newline="") as stream:
            first_rows = list(csv.DictReader(stream, delimiter="\t"))
        self.assertEqual({row["repository"] for row in first_rows}, {"z-ok"})
        retried = self.run_sync(environment=environment | {"FAKE_GIT_FAIL_REPOSITORY": ""})

        self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
        self.assertEqual(retried.returncode, 0, retried.stdout + retried.stderr)
        calls = [json.loads(line)["argv"] for line in self.git_log.read_text().splitlines()]
        self.assertEqual(sum(any(arg.endswith("/a-fail.git") for arg in argv) for argv in calls), 2)
        self.assertEqual(sum(any(arg.endswith("/z-ok.git") for arg in argv) for argv in calls), 1)
        with (self.base / "config" / "forgejo-sync-state.tsv").open(newline="") as stream:
            rows = list(csv.DictReader(stream, delimiter="\t"))
        self.assertEqual({row["repository"] for row in rows}, {"a-fail", "z-ok"})

    def test_refuses_readable_by_others_token_file_before_external_calls(self):
        # Accepting a group/world-readable credential defeats the private mirror boundary.
        self.write_source_state([("alice", "demo", STAMP)])
        self.add_mirror()
        self.token_file.chmod(0o644)

        result = self.run_sync()

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("permissions", result.stderr.lower())
        self.assertNotIn("test-only-secret", result.stdout + result.stderr)

    def test_shared_backup_lock_contention_exits_with_temporary_failure(self):
        # Running beside the backup writer could mirror a partially updated bare repository.
        self.write_source_state([("alice", "demo", STAMP)])
        self.add_mirror()
        lock_path = self.base / ".backup.lock"
        lock_path.touch()

        with lock_path.open("r") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.run_sync()

        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assertIn("lock is busy", result.stderr.lower())
        self.assertFalse((self.base / "config" / "forgejo-sync-state.tsv").exists())

    def test_duplicate_source_state_rows_are_rejected(self):
        # Last-row-wins handling could sync an ambiguous or stale successful backup stamp.
        self.write_source_state([
            ("alice", "demo", "2026-09-09T09:00:00Z"),
            ("alice", "demo", STAMP),
        ])
        self.add_mirror()

        result = self.run_sync("--dry-run")

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("duplicate", result.stderr.lower())

    def test_empty_or_non_utc_source_success_timestamp_is_rejected(self):
        # Empty/local timestamps cannot safely determine whether a completed backup changed.
        self.add_mirror()
        for bad_stamp in ("", "2026-09-09 10:00:00"):
            with self.subTest(stamp=bad_stamp):
                self.write_source_state([("alice", "demo", bad_stamp)])
                result = self.run_sync("--dry-run")
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("timestamp", result.stderr.lower())

    def test_duplicate_or_malformed_sync_state_is_rejected(self):
        # Treating corrupt sync state as authoritative could suppress a required push.
        self.write_source_state([("alice", "demo", STAMP)])
        self.add_mirror()
        self.write_sync_state([
            ("alice", "demo", STAMP, "not-a-time"),
            ("alice", "demo", STAMP, "2026-09-09T10:01:00Z"),
        ])

        result = self.run_sync("--dry-run")

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertTrue(any(word in result.stderr.lower() for word in ("duplicate", "timestamp")))

    def test_shell_entrypoint_forwards_dry_run_without_bytecode_writes(self):
        # A wrapper that drops arguments or permits bytecode would mutate a read-only run.
        self.write_source_state([("alice", "demo", STAMP)])
        self.add_mirror()
        before_bytecode = {
            str(path): (path.read_bytes(), path.stat().st_mtime_ns)
            for path in (ROOT / "scripts").glob("__pycache__/forgejo_sync*")
        }

        result = subprocess.run(
            ["bash", str(SYNC_WRAPPER), "--base", str(self.base), "--dry-run"],
            text=True, capture_output=True,
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("alice/demo", result.stdout)
        after_bytecode = {
            str(path): (path.read_bytes(), path.stat().st_mtime_ns)
            for path in (ROOT / "scripts").glob("__pycache__/forgejo_sync*")
        }
        self.assertEqual(after_bytecode, before_bytecode)


if __name__ == "__main__":
    unittest.main()
