#!/usr/bin/env python3
"""Calculate local GitHub backup activity ratings without network access."""

import argparse
import csv
import json
import math
import os
import subprocess
import signal
import time
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

DEFAULT_BASE = Path(os.environ.get("GITHUB_BACKUP_BASE", "/opt/github-backup-forgejo"))
HALF_LIFE_DAYS = 7
CUTOFF_DAYS = 180
WEIGHTS = {
    "commit": 4, "pr_opened": 3, "pr_updated": 3, "pr_merged": 3, "review": 3,
    "discussion": 2, "release": 2, "issue": 1, "comment": 1, "tag": 1,
}
THRESHOLDS = (0.10, 0.25, 0.50, 1, 2, 4, 8, 16, 32)
HEADER = (
    "owner", "repository", "rating", "decayed_points", "commits_1d", "commits_7d",
    "commits_30d", "last_activity_utc", "calculated_utc",
)


class ActivityRating:
    def __init__(self, owner, repository, rating, decayed_points, commits_1d, commits_7d,
                 commits_30d, last_activity):
        self.owner = owner
        self.repository = repository
        self.rating = rating
        self.decayed_points = decayed_points
        self.commits_1d = commits_1d
        self.commits_7d = commits_7d
        self.commits_30d = commits_30d
        self.last_activity = last_activity


def parse_utc(value):
    """Return an aware UTC timestamp, or None for missing/unparseable metadata."""
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value, tz=timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def utc_text(value):
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def rating_for_points(points):
    """Map decayed points to the unforced one-through-ten rating scale."""
    return 1 + sum(points >= threshold for threshold in THRESHOLDS)


def git_output(arguments, timeout=300):
    # Rating refresh also runs inside the coordinator's lock. Include inherited
    # child pipes in its deadline and fail instead of committing partial ratings.
    process = subprocess.Popen(arguments, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, start_new_session=True)
    try:
        output, _ = process.communicate(timeout=timeout)
        return output if process.returncode == 0 else ""
    except subprocess.TimeoutExpired:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(process.pid, sig)
            except ProcessLookupError:
                break
            if sig == signal.SIGTERM:
                time.sleep(1)
        process.wait(timeout=5)
        raise RuntimeError('Activity-rating Git command exceeded finite deadline') from None
    finally:
        process.stdout.close()
        process.stderr.close()


def git_events(git_dir):
    """Yield deduplicated commit and tag events from every local ref."""
    commits = set()
    raw_commits = git_output(["git", f"--git-dir={git_dir}", "log", "--all", "--format=%H%x00%ct"])
    for line in raw_commits.splitlines():
        try:
            commit_hash, seconds = line.split("\x00", 1)
            occurred = datetime.fromtimestamp(int(seconds), tz=timezone.utc)
        except (TypeError, ValueError, OverflowError):
            continue
        key = ("commit", commit_hash, occurred)
        if key not in commits:
            commits.add(key)
            yield key

    tags = set()
    raw_tags = git_output([
        "git", f"--git-dir={git_dir}", "for-each-ref", "refs/tags",
        "--format=%(refname:short)%00%(creatordate:iso-strict)",
    ])
    for line in raw_tags.splitlines():
        try:
            name, timestamp = line.split("\x00", 1)
        except ValueError:
            continue
        occurred = parse_utc(timestamp)
        key = ("tag", name, occurred)
        if name and occurred and key not in tags:
            tags.add(key)
            yield key


def metadata_kind(path):
    """Recognize record files written directly inside the CLI's resource folders.

    Release assets live in releases/<tag>/; all three attachment namespaces
    live in <resource>/attachments/<number>/. Neither is archival event JSON.
    Comments, reviews, and replies are nested fields in the numbered records.
    """
    if len(path.parts) != 2 or path.suffix != ".json":
        return None
    resource = path.parts[0]
    if resource == "releases":
        return "release"
    if path.stem.isascii() and path.stem.isdecimal():
        return {"issues": "issue", "pulls": "pr", "discussions": "discussion"}.get(resource)
    return None


def metadata_records(payload):
    if isinstance(payload, dict):
        return (payload,)
    if isinstance(payload, list):
        return tuple(item for item in payload if isinstance(item, dict))
    return ()


def archival_records(payload, kind):
    """Traverse only the CLI's explicit archival event collections."""
    collections = {
        "issue": (("comment_data", "comment"),),
        "pr": (("comment_data", "comment"), ("comment_regular_data", "comment"),
               ("review_data", "review")),
        "discussion": (("comment_data", "comment"),),
        "comment": (("reply_data", "comment"),),
    }
    for record in metadata_records(payload):
        yield kind, record
        for field, child_kind in collections.get(kind, ()):
            yield from archival_records(record.get(field), child_kind)


def record_id(record, fallback):
    return str(next((record[field] for field in ("id", "node_id", "databaseId", "number")
                     if record.get(field) is not None), fallback))


def timestamp_for(record, fields):
    for field in fields:
        occurred = parse_utc(record.get(field))
        if occurred:
            return occurred
    return None


def metadata_integer(token):
    """Discard an integer token exceeding Python's limit, preserving its record."""
    try:
        return int(token)
    except ValueError:
        return None


def events_from_metadata(repository):
    """Yield unique metadata events, keyed by kind, GitHub ID, and timestamp."""
    seen = set()
    for path in sorted(repository.glob("*/*.json")):
        try:
            relative = path.relative_to(repository)
            kind = metadata_kind(relative)
            if kind is None:
                continue
            payload = json.loads(path.read_text(encoding="utf-8"), parse_int=metadata_integer)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        for index, (record_kind, record) in enumerate(archival_records(payload, kind)):
            identifier = record_id(record, f"{relative}:{index}")
            if record_kind == "pr":
                candidates = (
                    ("pr_opened", timestamp_for(record, ("created_at",))),
                    ("pr_updated", timestamp_for(record, ("updated_at",))),
                    ("pr_merged", timestamp_for(record, ("merged_at",))),
                )
            elif record_kind == "review":
                candidates = (("review", timestamp_for(record, ("submitted_at", "updated_at", "created_at"))),)
            elif record_kind == "release":
                candidates = (("release", timestamp_for(record, ("published_at", "created_at", "updated_at"))),)
            else:
                candidates = ((record_kind, timestamp_for(record, (
                    "updated_at", "updatedAt", "created_at", "createdAt", "published_at"))),)
            for event_type, occurred in candidates:
                key = (event_type, identifier, occurred)
                if occurred and key not in seen:
                    seen.add(key)
                    yield key


def repository_paths(base):
    root = base / "data"
    if not root.is_dir():
        return ()
    paths = []
    for owner in sorted(root.iterdir()):
        repositories = owner / "repositories"
        if not owner.is_dir() or not repositories.is_dir():
            continue
        for repository in sorted(repositories.iterdir()):
            if repository.is_dir() and (repository / "repository").is_dir():
                paths.append((owner.name, repository.name, repository))
    return tuple(paths)


def read_overrides(base):
    """Read optional `owner/repository=minimum-rating` entries."""
    path = base / "config" / "rating-overrides.conf"
    if not path.is_file():
        return {}
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        if "=" in line:
            target, value = (part.strip() for part in line.split("=", 1))
        else:
            parts = line.split()
            if len(parts) != 2:
                continue
            target, value = parts
        if "/" not in target:
            continue
        owner, repository = target.split("/", 1)
        try:
            minimum = int(value)
        except ValueError:
            continue
        if owner and repository and 1 <= minimum <= 10:
            values[(owner, repository)] = minimum
    return values


def calculate_ratings(base, clock=None):
    """Calculate activity ratings for every stored repository under *base*."""
    base = Path(base)
    clock = clock or datetime.now(timezone.utc)
    if clock.tzinfo is None:
        raise ValueError("clock must include a timezone")
    clock = clock.astimezone(timezone.utc)
    cutoff = clock - timedelta(days=CUTOFF_DAYS)
    overrides = read_overrides(base)
    ratings = []
    for owner, name, repository in repository_paths(base):
        events = set(git_events(repository / "repository")) | set(events_from_metadata(repository))
        recent = [(event_type, identifier, occurred) for event_type, identifier, occurred in events
                  if cutoff <= occurred <= clock]
        points = sum(WEIGHTS[event_type] * math.pow(2, -(clock - occurred).total_seconds() / (HALF_LIFE_DAYS * 86400))
                     for event_type, _, occurred in recent)
        commit_times = [occurred for event_type, _, occurred in recent if event_type == "commit"]
        commits_1d = sum(occurred > clock - timedelta(days=1) for occurred in commit_times)
        commits_7d = sum(occurred > clock - timedelta(days=7) for occurred in commit_times)
        commits_30d = sum(occurred > clock - timedelta(days=30) for occurred in commit_times)
        rating = rating_for_points(points)
        if commits_7d >= 14:
            rating = 10
        rating = max(rating, overrides.get((owner, name), 0))
        last_activity = max((occurred for _, _, occurred in recent), default=None)
        ratings.append(ActivityRating(owner, name, rating, points, commits_1d, commits_7d, commits_30d, last_activity))
    return ratings


def write_ratings(base, ratings, clock):
    """Atomically replace the consumer TSV with the current calculation."""
    config = Path(base) / "config"
    config.mkdir(parents=True, exist_ok=True)
    destination = config / "activity-ratings.tsv"
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="", dir=config,
                                     prefix=".activity-ratings.tsv.", delete=False) as temporary:
        writer = csv.writer(temporary, delimiter="\t", lineterminator="\n")
        writer.writerow(HEADER)
        for result in ratings:
            writer.writerow((
                result.owner, result.repository, result.rating, f"{result.decayed_points:.6f}",
                result.commits_1d, result.commits_7d, result.commits_30d,
                utc_text(result.last_activity) if result.last_activity else "", utc_text(clock),
            ))
        temporary_name = temporary.name
    os.replace(temporary_name, destination)
    os.chmod(destination, 0o600)


def main(argv=None):
    from backup_lock import backup_lock
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, default=Path(os.environ.get("GITHUB_BACKUP_BASE", DEFAULT_BASE)))
    parser.add_argument("--clock", help="UTC calculation time in ISO-8601 form (for reproducible runs)")
    arguments = parser.parse_args(argv)
    clock = parse_utc(arguments.clock) if arguments.clock else datetime.now(timezone.utc)
    if clock is None:
        parser.error("--clock must be a timezone-aware ISO-8601 timestamp")
    arguments.base.mkdir(parents=True, exist_ok=True)
    try:
        with backup_lock(arguments.base):
            write_ratings(arguments.base, calculate_ratings(arguments.base, clock), clock)
    except BlockingIOError:
        print("SKIP another backup or rating run holds .backup.lock", file=sys.stderr)
        return 75
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
