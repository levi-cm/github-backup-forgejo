#!/usr/bin/env python3
"""Behavior tests for the local activity rating calculation."""

import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPOSITORY_ROOT / "scripts" / "activity_ratings.py"
MODULE_SPEC = importlib.util.spec_from_file_location("activity_ratings", MODULE_PATH)
activity_ratings = importlib.util.module_from_spec(MODULE_SPEC)
MODULE_SPEC.loader.exec_module(activity_ratings)


UTC = timezone.utc
CLOCK = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)


class ActivityRatingsTests(unittest.TestCase):
    """The tests use real bare Git repositories and archival JSON fixtures."""

    def setUp(self):
        self.workspace = tempfile.TemporaryDirectory()
        self.base = Path(self.workspace.name)
        self.repo = self.base / "data" / "example-owner" / "repositories" / "example-repo"
        (self.repo / "repository").mkdir(parents=True)
        subprocess.run(["git", "init", "--bare", str(self.repo / "repository")], check=True, capture_output=True)

    def tearDown(self):
        self.workspace.cleanup()

    def write_metadata(self, relative_path, payload):
        path = self.repo / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")

    def add_commit(self, when, branch="main"):
        worktree = self.base / "worktree"
        if not worktree.exists():
            subprocess.run(["git", "clone", str(self.repo / "repository"), str(worktree)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(worktree), "config", "user.name", "Activity Tester"], check=True)
            subprocess.run(["git", "-C", str(worktree), "config", "user.email", "activity@example.invalid"], check=True)
        (worktree / "activity.txt").write_text(str(when.timestamp()), encoding="utf-8")
        subprocess.run(["git", "-C", str(worktree), "add", "activity.txt"], check=True)
        iso = when.strftime("%Y-%m-%dT%H:%M:%S+0000")
        environment = os.environ | {"GIT_AUTHOR_DATE": iso, "GIT_COMMITTER_DATE": iso}
        subprocess.run(["git", "-C", str(worktree), "commit", "-m", "activity"], check=True, capture_output=True, env=environment)
        subprocess.run(["git", "-C", str(worktree), "branch", "-f", branch, "HEAD"], check=True)
        subprocess.run(["git", "-C", str(worktree), "push", "--all"], check=True, capture_output=True)

    def add_tag(self, when, name="v1.0.0"):
        worktree = self.base / "worktree"
        iso = when.strftime("%Y-%m-%dT%H:%M:%S+0000")
        environment = os.environ | {"GIT_AUTHOR_DATE": iso, "GIT_COMMITTER_DATE": iso}
        subprocess.run(["git", "-C", str(worktree), "tag", "-a", name, "-m", name], check=True, env=environment)
        subprocess.run(["git", "-C", str(worktree), "push", "--tags"], check=True, capture_output=True)

    def rating(self):
        return activity_ratings.calculate_ratings(self.base, CLOCK)[0]

    def test_score_boundaries_map_to_the_expected_ratings(self):
        # A changed threshold comparison would make each boundary assertion fail.
        cases = [
            (0.0, 1), (0.09, 1), (0.10, 2), (0.24, 2), (0.25, 3),
            (0.49, 3), (0.50, 4), (0.99, 4), (1.0, 5), (1.99, 5),
            (2.0, 6), (3.99, 6), (4.0, 7), (7.99, 7), (8.0, 8),
            (15.99, 8), (16.0, 9), (31.99, 9), (32.0, 10),
        ]
        for points, expected in cases:
            with self.subTest(points=points):
                self.assertEqual(activity_ratings.rating_for_points(points), expected)

    def test_decays_a_commit_by_half_after_seven_days(self):
        # Removing time decay would report the original weight of four points.
        self.add_commit(CLOCK - timedelta(days=7))
        self.assertAlmostEqual(self.rating().decayed_points, 2.0, places=6)

    def test_includes_events_exactly_at_the_180_day_cutoff(self):
        # Excluding the stated boundary would incorrectly yield no activity points.
        self.write_metadata("issues/1.json", {"id": 1, "updated_at": "2026-03-12T12:00:00Z"})
        self.assertAlmostEqual(self.rating().decayed_points, 2 ** (-180 / 7), places=12)

    def test_counts_a_commit_reachable_from_two_refs_only_once(self):
        # Dropping commit-hash deduplication would count this four-point commit twice.
        self.add_commit(CLOCK - timedelta(hours=1), branch="copied-ref")
        rating = self.rating()
        self.assertEqual(rating.commits_1d, 1)
        self.assertAlmostEqual(rating.decayed_points, 4 * 2 ** (-1 / (7 * 24)), places=6)

    def test_deduplicates_metadata_by_type_id_and_timestamp(self):
        # Losing metadata deduplication would count these two copies as two issue events.
        event = {"id": 42, "updated_at": "2026-09-07T12:00:00Z"}
        self.write_metadata("issues/42.json", [event, event])
        self.assertAlmostEqual(self.rating().decayed_points, 2 ** (-1 / 7), places=6)

    def test_scans_each_required_local_metadata_event_type_and_git_tags(self):
        # Removing a path classifier or Git tag scan loses its corresponding event weight.
        self.add_commit(CLOCK)
        self.add_tag(CLOCK)
        self.write_metadata("pulls/1.json", {
            "id": 1, "created_at": "2026-09-08T12:00:00Z", "updated_at": "2026-09-08T12:00:00Z",
            "merged_at": "2026-09-08T12:00:00Z",
            "review_data": [{"id": 10, "submitted_at": "2026-09-08T12:00:00Z"}],
            "comment_regular_data": [{"id": 6, "created_at": "2026-09-08T12:00:00Z"}],
        })
        self.write_metadata("discussions/2.json", {"id": 2, "updated_at": "2026-09-08T12:00:00Z"})
        self.write_metadata("releases/3.json", {"id": 3, "published_at": "2026-09-08T12:00:00Z"})
        self.write_metadata("issues/4.json", {
            "id": 4, "updated_at": "2026-09-08T12:00:00Z",
            "comment_data": [{"id": 5, "created_at": "2026-09-08T12:00:00Z"}],
        })
        self.assertAlmostEqual(self.rating().decayed_points, 24.0, places=6)

    def test_tags_come_from_git_not_unrecognized_json_files(self):
        # The CLI does not write standalone tag JSON; accepting it adds a fake event.
        self.add_commit(CLOCK)
        self.add_tag(CLOCK)
        self.write_metadata("tags/fake.json", {"id": "fake", "created_at": "2026-09-08T12:00:00Z"})
        self.assertAlmostEqual(self.rating().decayed_points, 5.0, places=6)

    def test_installed_archival_collections_score_seven_unique_nested_events(self):
        # Root-only extraction misses all seven installed REST/GraphQL events;
        # generic recursion would also score unrelated user/repository objects.
        stamp = "2026-09-08T12:00:00Z"
        issue_comment = {"id": 101, "created_at": stamp, "body": "issue comment"}
        regular_comment = {"id": 102, "updated_at": stamp, "body": "PR conversation"}
        review_comment = {"id": 103, "created_at": stamp, "body": "PR inline comment"}
        review = {"id": 104, "submitted_at": stamp, "state": "APPROVED"}
        reply = {"id": None, "databaseId": 107, "createdAt": stamp, "body": "reply"}
        discussion = {
            "id": "D_105", "databaseId": 105, "number": 5, "updatedAt": stamp,
            "comment_count": 1, "comment_data": [{
                "id": "DC_106", "databaseId": 106, "createdAt": stamp,
                "reply_count": 1, "reply_data": [reply, reply],
            }],
            "author": {"id": "U_1", "updatedAt": stamp},
            "repository": {"id": "R_1", "updatedAt": stamp,
                           "comment_data": [{"id": 999, "createdAt": stamp}]},
        }
        self.write_metadata("issues/1.json", {"id": 1, "comment_data": [issue_comment]})
        self.write_metadata("pulls/2.json", {
            "id": 2, "comment_data": [review_comment],
            "comment_regular_data": [regular_comment, issue_comment], "review_data": [review],
        })
        self.write_metadata("discussions/5.json", discussion)
        events = set(activity_ratings.events_from_metadata(self.repo))
        self.assertEqual(events, {
            ("comment", "101", CLOCK), ("comment", "102", CLOCK),
            ("comment", "103", CLOCK), ("review", "104", CLOCK),
            ("discussion", "D_105", CLOCK), ("comment", "DC_106", CLOCK),
            ("comment", "107", CLOCK),
        })
        self.assertAlmostEqual(self.rating().decayed_points, 10.0, places=6)

    def test_downloaded_json_assets_and_attachments_never_contribute_events(self):
        # Classifying by any ancestor directory admits arbitrary downloaded content.
        stamp = "2026-09-08T12:00:00Z"
        paths = ["releases/v1.0/manifest.json", "releases/v1.0/42.json"]
        for namespace in ("issues", "pulls", "discussions"):
            paths.extend((f"{namespace}/attachments/42/manifest.json",
                          f"{namespace}/attachments/42/42.json"))
        for relative in paths:
            with self.subTest(path=relative):
                self.write_metadata(relative, {
                    "id": "download", "created_at": stamp, "updated_at": stamp,
                    "merged_at": stamp, "published_at": stamp, "updatedAt": stamp,
                    "comment_data": [{"id": "comment", "createdAt": stamp,
                                      "reply_data": [{"id": "reply", "createdAt": stamp}]}],
                    "review_data": [{"id": "review", "submitted_at": stamp}],
                })
                self.assertEqual(list(activity_ratings.events_from_metadata(self.repo)), [])
                self.assertEqual(self.rating().decayed_points, 0.0)
            (self.repo / relative).unlink()

    def test_only_recognized_archival_record_paths_contribute_events(self):
        # Filtering downloads alone still admits unrelated JSON in arbitrary subtrees.
        for relative in ("issues/manifest.json", "pulls/notes.json", "discussions/config.json",
                         "issues/archive/1.json", "pulls/1/reviews/2.json",
                         "issues/1/comments/2.json", "other/discussions/1.json",
                         "repository/releases/v1.json"):
            with self.subTest(path=relative):
                self.write_metadata(relative, {
                    "id": 1, "created_at": "2026-09-08T12:00:00Z",
                    "submitted_at": "2026-09-08T12:00:00Z",
                })
                self.assertEqual(list(activity_ratings.events_from_metadata(self.repo)), [])
            (self.repo / relative).unlink()

    def test_release_metadata_accepts_sanitized_and_reserved_looking_tag_names(self):
        # Numeric-only names or a blanket manifest/attachments blacklist loses real releases.
        for tag in ("v1.0", "feature__v2.0", "manifest", "attachments"):
            self.write_metadata(f"releases/{tag}.json", {
                "id": tag, "tag_name": tag, "published_at": "2026-09-08T12:00:00Z",
                "assets": [{"id": "asset", "created_at": "2026-09-08T12:00:00Z"}],
            })
        self.assertEqual(set(activity_ratings.events_from_metadata(self.repo)), {
            ("release", tag, CLOCK) for tag in ("v1.0", "feature__v2.0", "manifest", "attachments")
        })
        self.assertEqual(self.rating().decayed_points, 8.0)

    def test_invalid_numeric_timestamps_are_ignored_without_raising(self):
        # Unchecked fromtimestamp raises on overflow/non-finite values; bool is not a timestamp.
        for value in (1788868800000, 10 ** 400, -(10 ** 400), float("inf"),
                      float("-inf"), float("nan"), True, False):
            with self.subTest(value=value):
                self.assertIsNone(activity_ratings.parse_utc(value))
        self.assertEqual(activity_ratings.parse_utc(1788868800), CLOCK)
        self.assertEqual(activity_ratings.parse_utc(1788868800.0), CLOCK)

    def test_cli_rates_empty_bare_mirror(self):
        result = subprocess.run(
            ["python3", str(MODULE_PATH), "--base", str(self.base), "--clock", "2026-09-08T12:00:00Z"],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        output = self.base / "config" / "activity-ratings.tsv"
        self.assertEqual(output.read_bytes().splitlines()[1].split(b"\t")[2], b"1")

    def test_cli_keeps_prior_ratings_when_git_history_cannot_be_read(self):
        for minute in range(5, 0, -1):
            self.add_commit(CLOCK - timedelta(minutes=minute))
        command = ["python3", str(MODULE_PATH), "--base", str(self.base), "--clock", "2026-09-08T12:00:00Z"]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        output = self.base / "config" / "activity-ratings.tsv"
        prior = output.read_bytes()
        self.assertEqual(prior.splitlines()[1].split(b"\t")[2], b"9")

        mirror = self.repo / "repository"
        (mirror / "HEAD").rename(mirror / "HEAD.saved")
        result = subprocess.run(command, capture_output=True, text=True)

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(output.read_bytes(), prior)
        self.assertIn(str(mirror), result.stderr)
        self.assertIn("not a git repository", result.stderr)

    def test_cli_refreshes_ratings_despite_invalid_timestamps_and_downloaded_json(self):
        # One bad record must not abort the CLI or prevent replacing a stale ratings file.
        stamp = "2026-09-08T12:00:00Z"
        invalid = (1788868800000, 10 ** 400, -(10 ** 400), float("inf"),
                   float("-inf"), float("nan"), True, False, "invalid", {}, [])
        for number, value in enumerate(invalid, 1):
            self.write_metadata(f"issues/{number}.json", {"id": number, "updated_at": value})
        self.write_metadata("pulls/1.json", {"id": 1, "review_data": [{
            "id": 123, "submitted_at": 1788868800000, "created_at": stamp,
        }]})
        self.write_metadata("releases/v1.0.json", {"id": 1, "published_at": stamp})
        for directory in ("releases/v1.0", "issues/attachments/42",
                          "pulls/attachments/42", "discussions/attachments/42"):
            self.write_metadata(f"{directory}/manifest.json", {"id": "fake", "updated_at": stamp})
            self.write_metadata(f"{directory}/overflow.json", {"id": "bad", "updated_at": 1788868800000})
        config = self.base / "config"
        config.mkdir()
        output = config / "activity-ratings.tsv"
        output.write_text("stale ratings\n", encoding="utf-8")
        result = subprocess.run(
            ["python3", str(MODULE_PATH), "--base", str(self.base), "--clock", stamp],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(output.read_text(encoding="utf-8").splitlines()[1].split("\t"), [
            "example-owner", "example-repo", "7", "5.000000", "0", "0", "0", stamp, stamp,
        ])

    def test_oversized_json_integer_preserves_timestamp_fallback_and_cli_output(self):
        # Default JSON integer decoding aborts before a valid fallback can be used;
        # discarding the entire record or rejecting ordinary integers loses an event.
        stamp = "2026-09-08T12:00:00Z"
        self.write_metadata("issues/2.json", {"id": 2, "updated_at": 1788868800})
        (self.repo / "issues" / "1.json").write_text(
            '{"id": 1, "updated_at": ' + "9" * 5000 + ', "created_at": "' + stamp + '"}',
            encoding="utf-8",
        )
        result = subprocess.run(
            ["python3", str(MODULE_PATH), "--base", str(self.base), "--clock", stamp],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(set(activity_ratings.events_from_metadata(self.repo)), {
            ("issue", "1", CLOCK), ("issue", "2", CLOCK),
        })
        output = self.base / "config" / "activity-ratings.tsv"
        self.assertEqual(output.read_text(encoding="utf-8").splitlines()[1].split("\t"), [
            "example-owner", "example-repo", "6", "2.000000", "0", "0", "0", stamp, stamp,
        ])

    def test_malformed_nested_collections_do_not_hide_valid_archived_events(self):
        # Bad optional fields must not discard other valid reviews/comments.
        self.write_metadata("pulls/2.json", {
            "id": 2, "comment_data": [None, "bad", {"id": 1, "created_at": "invalid"}],
            "comment_regular_data": None,
            "review_data": [False, {"id": 2, "submitted_at": "2026-09-08T12:00:00Z"}],
        })
        self.write_metadata("discussions/5.json", {
            "id": "D_5", "createdAt": "invalid", "comment_data": [{
                "id": "DC_6", "updatedAt": "invalid", "createdAt": "2026-09-08T12:00:00Z",
                "reply_data": "malformed",
            }],
        })
        self.assertEqual(set(activity_ratings.events_from_metadata(self.repo)), {
            ("review", "2", CLOCK), ("comment", "DC_6", CLOCK),
        })
        self.assertAlmostEqual(self.rating().decayed_points, 4.0, places=6)

    def test_fourteen_commits_in_seven_days_force_rating_ten(self):
        # Removing the sustained-development rule would leave the natural rating at nine.
        for offset in range(14):
            self.add_commit(CLOCK - timedelta(days=7) + timedelta(minutes=offset + 1))
        rating = self.rating()
        self.assertEqual(rating.commits_7d, 14)
        self.assertGreater(rating.decayed_points, 28)
        self.assertLess(rating.decayed_points, 32)
        self.assertEqual(rating.rating, 10)

    def test_override_is_a_minimum_not_a_replacement(self):
        # Treating overrides as replacement can incorrectly lower an earned rating.
        (self.base / "config").mkdir()
        (self.base / "config" / "rating-overrides.conf").write_text("example-owner/example-repo=6\n", encoding="utf-8")
        self.write_metadata("issues/1.json", {"id": 1, "updated_at": "2026-09-08T12:00:00Z"})
        self.assertEqual(self.rating().rating, 6)

    def test_override_below_earned_rating_does_not_lower_activity(self):
        # Replacing an earned rating with the override would lower seven to six.
        self.add_commit(CLOCK)
        (self.base / "config").mkdir()
        (self.base / "config" / "rating-overrides.conf").write_text("example-owner/example-repo=6\n", encoding="utf-8")
        self.assertEqual(self.rating().rating, 7)

    def test_whitespace_override_can_raise_to_ten_but_zero_is_rejected(self):
        # Accepting zero would violate the one-through-ten rating scale; ignoring whitespace would lose the minimum.
        (self.base / "config").mkdir()
        overrides = self.base / "config" / "rating-overrides.conf"
        overrides.write_text("example-owner/example-repo 10\n", encoding="utf-8")
        self.assertEqual(self.rating().rating, 10)
        overrides.write_text("example-owner/example-repo 0\n", encoding="utf-8")
        self.assertEqual(self.rating().rating, 1)

    def test_cli_writes_the_required_tsv_schema_with_clock_input(self):
        # Omitting an output field or ignoring --clock breaks this consumer-facing artifact.
        self.write_metadata("releases/1.json", {"id": 1, "published_at": "2026-09-08T12:00:00Z"})
        result = subprocess.run(
            ["python3", str(MODULE_PATH), "--base", str(self.base), "--clock", "2026-09-08T12:00:00Z"],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.stdout, "")
        output = (self.base / "config" / "activity-ratings.tsv").read_text(encoding="utf-8").splitlines()
        self.assertEqual(output[0].split("\t"), [
            "owner", "repository", "rating", "decayed_points", "commits_1d", "commits_7d",
            "commits_30d", "last_activity_utc", "calculated_utc",
        ])
        fields = output[1].split("\t")
        self.assertEqual(fields[0:3], ["example-owner", "example-repo", "6"])
        self.assertEqual(fields[7:9], ["2026-09-08T12:00:00Z", "2026-09-08T12:00:00Z"])
        self.assertEqual(list((self.base / "config").glob(".activity-ratings.tsv.*")), [])
        self.assertEqual((self.base / "config" / "activity-ratings.tsv").stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main(verbosity=2)
