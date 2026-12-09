#!/usr/bin/env python3
"""Hourly REST budget: window bookkeeping and the launcher's per-request pacing."""
import io
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from api_budget import WindowBudget
import github_backup_launcher as launcher


class WindowBudgetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'api-budget.json'

    def tearDown(self):
        self.tmp.cleanup()

    def test_budget_counts_from_first_remaining_seen_in_window_and_persists(self):
        budget = WindowBudget(self.path, 500, 1500)
        self.assertEqual(budget.left(4800, 1000), 500)
        # Other clients' use in the same window counts against the backup too.
        self.assertEqual(WindowBudget(self.path, 500, 1500).left(4450, 1000), 150)
        self.assertEqual(WindowBudget(self.path, 500, 1500).left(4300, 1001), 0)
        # A new window starts a new budget.
        self.assertEqual(WindowBudget(self.path, 500, 1500).left(4990, 4600), 500)

    def test_reserve_wins_when_remaining_is_low(self):
        budget = WindowBudget(self.path, 500, 2500)
        self.assertEqual(budget.left(2700, 1000), 200)
        self.assertEqual(budget.left(2400, 1000), 0)

    def test_readonly_budget_never_writes(self):
        budget = WindowBudget(self.path, 500, 1500, readonly=True)
        self.assertEqual(budget.left(5000, 1000), 500)
        self.assertEqual(budget.left(4700, 1000), 200)
        self.assertFalse(self.path.exists())

    def test_unwritable_state_keeps_window_in_memory(self):
        budget = WindowBudget(Path(self.tmp.name) / 'missing' / 'api-budget.json', 500, 1500)
        self.assertEqual(budget.left(5000, 1000), 500)
        self.assertEqual(budget.left(4600, 1000), 100)

    def test_newer_window_in_memory_wins_over_stale_unwritable_file(self):
        WindowBudget(self.path, 500, 1500).left(5000, 1000)  # Older window on disk.
        budget = WindowBudget(self.path, 500, 1500)
        budget._write = lambda state: (_ for _ in ()).throw(OSError('disk full'))
        self.assertEqual(budget.left(4900, 4600), 500)
        self.assertEqual(budget.left(4500, 4600), 100)

    def test_env_round_trip(self):
        budget = WindowBudget.from_env(WindowBudget(self.path, 400, 2500).env())
        self.assertEqual((budget.path, budget.budget, budget.reserve), (self.path, 400, 2500))


class Clock:
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def monotonic(self):
        return self.now


class PacingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.budget = WindowBudget(Path(self.tmp.name) / 'api-budget.json', 3, 100)
        self.clock = Clock()
        self.messages = []
        self.responses = []

        class Response:
            def __init__(self, headers):
                self.headers = headers
            def read(self):
                return b'{}'
            def close(self):
                pass

        def urlopen(request, context=None, timeout=None):
            return Response(self.responses.pop(0))

        def make_request_with_retry(request, auth, max_retries):
            raise AssertionError('original replaced')

        self.gb = SimpleNamespace(urlopen=urlopen, https_ctx=None, time=self.clock,
                                  calculate_retry_delay=lambda attempt, headers: 0,
                                  logger=SimpleNamespace(info=lambda *a: self.messages.append(a[0] % a[1:]),
                                                         warning=lambda *a: None, error=lambda *a: None),
                                  make_request_with_retry=make_request_with_retry)
        launcher.install(self.gb, launcher.SUPPORTED_VERSION, budget=self.budget)

    def tearDown(self):
        self.tmp.cleanup()

    def request(self, remaining, reset=1600, resource='core'):
        self.responses.append({'x-ratelimit-remaining': str(remaining), 'x-ratelimit-reset': str(reset),
                               'x-ratelimit-resource': resource})
        return self.gb.make_request_with_retry(object(), None, 1)

    def test_pauses_until_reset_once_window_budget_is_used(self):
        for remaining in (4999, 4998):
            self.request(remaining)
        self.assertEqual(self.clock.sleeps, [])
        # Window start 4999, budget 3: the floor is 4996, reached by one request.
        self.request(4996)
        self.assertEqual(self.clock.sleeps, [1600 - 1000 + launcher.RESET_MARGIN_SECONDS])
        self.assertIn('API budget reached', self.messages[0])
        # After the reset the new window has a fresh budget.
        self.request(4999, reset=5200)
        self.assertEqual(len(self.clock.sleeps), 1)

    def test_graphql_and_headerless_responses_do_not_count(self):
        self.request(4999)
        self.request(10, resource='graphql')
        self.responses.append({})
        self.gb.make_request_with_retry(object(), None, 1)
        self.assertEqual(self.clock.sleeps, [])

    def test_failed_responses_are_paced_too(self):
        from urllib.error import HTTPError
        self.request(4999)
        def failing(request, context=None, timeout=None):
            self.gb.urlopen = original
            raise HTTPError('https://api.github.com/x', 502, 'Bad Gateway',
                            {'x-ratelimit-remaining': '4996', 'x-ratelimit-reset': '1600'}, None)
        original, self.gb.urlopen = self.gb.urlopen, failing
        self.request(4995)
        self.assertEqual(self.clock.sleeps[0], 1600 - 1000 + launcher.RESET_MARGIN_SECONDS)

    def test_non_retryable_error_is_paced_before_raising(self):
        from urllib.error import HTTPError
        self.request(4999)
        def missing(request, context=None, timeout=None):
            raise HTTPError('https://api.github.com/x', 404, 'Not Found',
                            {'x-ratelimit-remaining': '4996', 'x-ratelimit-reset': '1600'}, None)
        self.gb.urlopen = missing
        with self.assertRaises(HTTPError):
            self.gb.make_request_with_retry(object(), None, 1)
        self.assertEqual(len(self.clock.sleeps), 1)

    def test_reserve_pauses_even_with_budget_left(self):
        self.request(101)
        self.assertEqual(self.clock.sleeps, [])
        self.request(100)
        self.assertEqual(len(self.clock.sleeps), 1)

    def test_no_budget_keeps_previous_behaviour(self):
        gb = SimpleNamespace(**vars(self.gb))
        gb.make_request_with_retry = lambda request, auth, max_retries: None
        launcher.install(gb, launcher.SUPPORTED_VERSION)
        self.responses.append({'x-ratelimit-remaining': '0', 'x-ratelimit-reset': '1600'})
        gb.make_request_with_retry(object(), None, 1)
        self.assertEqual(self.clock.sleeps, [])


if __name__ == '__main__':
    unittest.main()
