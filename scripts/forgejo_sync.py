#!/usr/bin/env python3
"""Synchronize successfully backed-up bare repositories into local Forgejo."""

import argparse
import csv
import json
import os
from pathlib import Path
import re
import ssl
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from backup_lock import backup_lock


DEFAULT_BASE = Path(os.environ.get("GITHUB_BACKUP_BASE", "/opt/github-backup-forgejo"))
SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z")
SYNC_HEADER = ("owner", "repository", "source_success_utc", "synced_utc")


class ForgejoAPI:
    def __init__(self, base_url, token, ca_file=None):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.context = None
        if self.base_url.startswith("https://"):
            self.context = ssl.create_default_context(cafile=str(ca_file) if ca_file else None)

    def request(self, method, path, payload=None, missing_ok=False):
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = Request(
            self.base_url + path,
            data=body,
            method=method,
            headers={"Authorization": f"token {self.token}", "Accept": "application/json",
                     "Content-Type": "application/json"},
        )
        try:
            with urlopen(request, context=self.context, timeout=30) as response:
                raw = response.read()
                return json.loads(raw) if raw else {}
        except HTTPError as error:
            if missing_ok and error.code == 404:
                return None
            raise RuntimeError(f"Forgejo API {method} {path} returned HTTP {error.code}") from error
        except (OSError, URLError) as error:
            raise RuntimeError(f"Forgejo API {method} {path} failed: {error}") from error

    def ensure_repository(self, owner, repository):
        escaped_owner = quote(owner, safe="")
        escaped_repository = quote(repository, safe="")
        if self.request("GET", f"/api/v1/orgs/{escaped_owner}", missing_ok=True) is None:
            self.request("POST", "/api/v1/orgs", {
                "username": owner, "visibility": "private",
            })
        if self.request("GET", f"/api/v1/repos/{escaped_owner}/{escaped_repository}",
                        missing_ok=True) is None:
            self.request("POST", f"/api/v1/orgs/{escaped_owner}/repos", {
                "name": repository, "private": True, "auto_init": False,
                "has_issues": False, "has_projects": False, "has_pull_requests": False,
                "has_wiki": False,
            })

    def set_default_branch(self, owner, repository, branch):
        path = f"/api/v1/repos/{quote(owner, safe='')}/{quote(repository, safe='')}"
        for attempt in range(3):
            response = self.request("PATCH", path, {"default_branch": branch})
            if response.get("default_branch") == branch:
                return
            if attempt < 2:
                time.sleep(0.25)
        raise RuntimeError(
            f"Forgejo did not set default branch for {owner}/{repository} to {branch}"
        )


def git_capture(git_bin, mirror, *arguments):
    completed = subprocess.run(
        [git_bin, f"--git-dir={mirror}", *arguments],
        text=True, capture_output=True, check=False,
    )
    return completed.stdout.strip() if completed.returncode == 0 else ""


def source_default_branch(git_bin, mirror):
    heads = set(filter(None, git_capture(
        git_bin, mirror, "for-each-ref", "--format=%(refname:short)", "refs/heads/",
    ).splitlines()))
    if not heads:
        return None
    symbolic = git_capture(git_bin, mirror, "symbolic-ref", "--quiet", "--short", "HEAD")
    return symbolic if symbolic in heads else sorted(heads)[0]


def push_mirror(git_bin, mirror, remote_url, username, token_file, ca_file):
    with tempfile.TemporaryDirectory(prefix="forgejo-askpass-") as directory:
        os.chmod(directory, 0o700)
        askpass = Path(directory) / "askpass"
        askpass.write_text(
            "#!/bin/sh\n"
            "case \"$1\" in\n"
            "  *Username*) printf '%s\\n' \"$FORGEJO_SYNC_USERNAME\" ;;\n"
            "  *Password*) exec /bin/cat -- \"$FORGEJO_TOKEN_FILE\" ;;\n"
            "  *) exit 1 ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        askpass.chmod(0o700)
        environment = os.environ.copy()
        environment.update({
            "GIT_ASKPASS": str(askpass),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_SSL_CAINFO": str(ca_file),
            "FORGEJO_SYNC_USERNAME": username,
            "FORGEJO_TOKEN_FILE": str(token_file),
        })
        commands = [("repository", [
            "push", "--prune", remote_url,
            "+refs/heads/*:refs/heads/*",
            "+refs/tags/*:refs/tags/*",
            "+refs/notes/*:refs/notes/*",
        ])]
        lfs_objects = mirror / "lfs" / "objects"
        if lfs_objects.is_dir() and any(path.is_file() for path in lfs_objects.rglob("*")):
            commands.append(("LFS", ["lfs", "push", "--all", remote_url]))
        for label, arguments in commands:
            completed = subprocess.run(
                [git_bin, f"--git-dir={mirror}", *arguments],
                env=environment, text=True, capture_output=True, check=False,
            )
            if completed.returncode:
                raise RuntimeError(f"Git {label} push failed with status {completed.returncode}: "
                                   f"{completed.stderr.strip()}")


def read_rows(path):
    if not path.is_file():
        raise RuntimeError(f"required state file is missing: {path}")
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream, delimiter="\t"))


def read_token(path):
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as error:
        raise RuntimeError(f"cannot open Forgejo token file: {error}") from error
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077:
            raise RuntimeError("Forgejo token file permissions must deny group and other access")
        with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
            descriptor = -1
            token = stream.read().strip()
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if not token:
        raise RuntimeError("Forgejo token file is empty")
    return token


def read_sync_state(base):
    sync_path = base / "config" / "forgejo-sync-state.tsv"
    sync_rows = read_rows(sync_path) if sync_path.is_file() else []
    state = {}
    for row in sync_rows:
        key = (row.get("owner", ""), row.get("repository", ""))
        if key in state:
            raise RuntimeError(f"duplicate sync state row: {key[0]}/{key[1]}")
        if not SAFE_NAME.fullmatch(key[0]) or not SAFE_NAME.fullmatch(key[1]):
            raise RuntimeError(f"unsafe repository name in sync state: {key[0]}/{key[1]}")
        for field in ("source_success_utc", "synced_utc"):
            try:
                datetime.strptime(row.get(field, ""), "%Y-%m-%dT%H:%M:%SZ")
            except (TypeError, ValueError) as error:
                raise RuntimeError(f"invalid {field} timestamp for {key[0]}/{key[1]}") from error
        state[key] = row
    return state


def read_source_state(base):
    rows = read_rows(base / "config" / "repository-state.tsv")
    seen = set()
    for row in rows:
        key = (row.get("owner", ""), row.get("repository", ""))
        if key in seen:
            raise RuntimeError(f"duplicate source state row: {key[0]}/{key[1]}")
        seen.add(key)
        timestamp = row.get("last_success_utc", "")
        try:
            datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%SZ")
        except (TypeError, ValueError) as error:
            raise RuntimeError(f"invalid source success timestamp for {key[0]}/{key[1]}") from error
    return rows


def due_repositories(base, sync_state=None, full=False):
    sync_state = read_sync_state(base) if sync_state is None else sync_state
    repositories = []
    for row in read_source_state(base):
        owner = row.get("owner", "")
        repository = row.get("repository", "")
        source_success = row.get("last_success_utc", "")
        if not SAFE_NAME.fullmatch(owner) or not SAFE_NAME.fullmatch(repository):
            raise RuntimeError(f"unsafe repository name: {owner}/{repository}")
        mirror = base / "data" / owner / "repositories" / repository / "repository"
        if not mirror.is_dir():
            raise RuntimeError(f"missing mirror for {owner}/{repository}: {mirror}")
        prior = sync_state.get((owner, repository), {})
        if full or prior.get("source_success_utc") != source_success:
            repositories.append((owner, repository, source_success, mirror))
    return repositories


def atomic_sync_state(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", text=True,
    )
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=SYNC_HEADER, delimiter="\t", lineterminator="\n")
            writer.writeheader()
            for key in sorted(state):
                writer.writerow(state[key])
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def parse_arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path,
                        default=Path(os.environ.get("GITHUB_BACKUP_BASE", DEFAULT_BASE)))
    parser.add_argument("--forgejo-url", default=os.environ.get("FORGEJO_URL", "https://127.0.0.1:48731"))
    parser.add_argument("--token-file", type=Path,
                        default=Path(os.environ.get("FORGEJO_TOKEN_FILE", "/run/credentials/forgejo-token")))
    parser.add_argument("--ca-file", type=Path,
                        default=Path(os.environ.get("FORGEJO_CA_FILE", "/etc/github-backup-forgejo/forgejo-ca.crt")))
    parser.add_argument("--username", default=os.environ.get("FORGEJO_SYNC_USERNAME", "forgejo-sync"))
    parser.add_argument("--full", action="store_true",
                        help="synchronize every successful local mirror regardless of sync state")
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args(argv)


def main(argv=None):
    arguments = parse_arguments(argv)
    try:
        with backup_lock(arguments.base, arguments.dry_run):
            sync_state = read_sync_state(arguments.base)
            due = due_repositories(arguments.base, sync_state, arguments.full)
            if arguments.dry_run:
                for owner, repository, _stamp, _mirror in due:
                    print(f"due\t{owner}/{repository}")
                return 0
            token = read_token(arguments.token_file)
            api = ForgejoAPI(arguments.forgejo_url, token, arguments.ca_file)
            git_bin = os.environ.get("GIT_BIN", "/usr/bin/git")
            failures = []
            for owner, repository, _stamp, mirror in due:
                try:
                    api.ensure_repository(owner, repository)
                    remote = (f"{arguments.forgejo_url.rstrip('/')}/"
                              f"{quote(owner, safe='')}/{quote(repository, safe='')}.git")
                    push_mirror(git_bin, mirror, remote, arguments.username,
                                arguments.token_file, arguments.ca_file)
                    default_branch = source_default_branch(git_bin, mirror)
                    if default_branch:
                        api.set_default_branch(owner, repository, default_branch)
                    key = (owner, repository)
                    sync_state[key] = {
                        "owner": owner,
                        "repository": repository,
                        "source_success_utc": _stamp,
                        "synced_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    }
                    atomic_sync_state(arguments.base / "config" / "forgejo-sync-state.tsv", sync_state)
                except (OSError, RuntimeError) as error:
                    failures.append(f"{owner}/{repository}: {str(error).replace(token, '[REDACTED]')}")
            if failures:
                for failure in failures:
                    print(f"Forgejo sync failed: {failure}", file=sys.stderr)
                return 1
    except BlockingIOError:
        print("Forgejo sync skipped: backup lock is busy", file=sys.stderr)
        return 75
    except (OSError, RuntimeError) as error:
        print(f"Forgejo sync failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
