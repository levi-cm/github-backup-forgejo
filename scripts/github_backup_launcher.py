#!/usr/bin/env python3
"""Project-owned request overlay; package reinstalls cannot erase this launcher."""
import io
import inspect
import os
from http.client import IncompleteRead
import importlib.metadata
import socket
import sys
from urllib.error import HTTPError, URLError

from api_budget import ENV, WindowBudget

SUPPORTED_VERSION = '0.65.1'
# Connection/DNS errors keep retrying (1, 2, 4, ... s backoff) while at most
# this many seconds of wall-clock time, timeouts included, have passed since the
# first such error of a request: outages up to ~2 min occurred (2026-12).
# --retries still bounds HTTP status retries; each kind has its own backoff.
# The library's request retry loops (retrieve_data, GraphQL) do not catch these
# errors; its per-item loops (discussions, PR reviews, ...) catch them and move
# on to the next item, so a persistent outage costs one budget per such item.
CONNECTION_RETRY_SECONDS = 150
# Margin after GitHub's reset epoch before a paused run continues.
RESET_MARGIN_SECONDS = 5

def pacer(gb, budget):
    """Pause at the hourly budget floor until the rate-limit window resets.

    Checked after every REST response, so the backup overshoots its window
    budget by at most one request, and one large repository is spread across
    windows instead of spending past the budget."""
    def pace(headers):
        if (headers.get('x-ratelimit-resource') or 'core') != 'core':
            return  # GraphQL and search have separate quotas.
        try:
            remaining = int(headers['x-ratelimit-remaining'])
            reset = int(headers['x-ratelimit-reset'])
        except (KeyError, TypeError, ValueError):
            return
        floor = budget.floor(remaining, reset)
        if remaining > floor:
            return
        wait = max(0, reset - gb.time.time()) + RESET_MARGIN_SECONDS
        gb.logger.info('API budget reached: %s REST requests remain at floor %s; pausing %.0fs until the rate-limit window resets',
                       remaining, floor, wait)
        gb.time.sleep(wait)
    return pace

def install(gb, version, timeout=60, budget=None):
    if version != SUPPORTED_VERSION:
        raise RuntimeError('unsupported GitHub backup version; timeout overlay requires review')
    required = ('urlopen', 'https_ctx', 'logger', 'calculate_retry_delay', 'time', 'make_request_with_retry')
    if not all(hasattr(gb, name) for name in required):
        raise RuntimeError('unsupported GitHub backup request interface')
    if tuple(inspect.signature(gb.make_request_with_retry).parameters) != ('request','auth','max_retries'):
        raise RuntimeError('unsupported GitHub backup request signature')
    pace = pacer(gb, budget) if budget is not None else None
    def request_with_retry(request, auth, max_retries=5):
        http_retries = connection_retries = 0
        connection_started = None
        while True:
            try:
                response = gb.urlopen(request, context=gb.https_ctx, timeout=timeout)
                try:
                    body = response.read()
                finally:
                    response.close()
                response.read = io.BytesIO(body).read
                if pace is not None:
                    pace(response.headers)
                return response
            except HTTPError as error:
                # GitHub returned a transient 499 for a slow GraphQL request (2026-11-29).
                retryable = (error.code in (499,500,502,503,504) or
                             error.code in (403,429) and int(error.headers.get('x-ratelimit-remaining',1)) < 1)
                if not retryable or http_retries == max_retries:
                    gb.logger.error('HTTP request failed (status %s); no credentials logged', error.code)
                    raise
                if pace is not None:
                    pace(error.headers)  # Failed requests count against the quota too.
                delay = gb.calculate_retry_delay(http_retries,error.headers)
                http_retries += 1
                error.close()
            except (URLError, socket.error, IncompleteRead) as error:
                now = gb.time.monotonic()
                connection_started = now if connection_started is None else connection_started
                delay = gb.calculate_retry_delay(connection_retries,{})
                if now - connection_started + delay > CONNECTION_RETRY_SECONDS:
                    gb.logger.error('Connection/read request failed after %s attempts',connection_retries+1)
                    raise
                connection_retries += 1
            gb.logger.warning('HTTP connection/read retry %s in %.1fs',http_retries+connection_retries,delay)
            gb.time.sleep(delay)
    gb.make_request_with_retry = request_with_retry
    gb.HTTP_TIMEOUT = timeout

def main():
    try:
        from github_backup import github_backup as gb
        version = importlib.metadata.version('github-backup')
        budget = None
        if os.environ.get(ENV):
            budget = WindowBudget.from_env(os.environ[ENV])
        install(gb,version,budget=budget)
    except Exception:
        print('ERROR timeout overlay unavailable: missing or unsupported GitHub backup package/interface',file=sys.stderr)
        return 10
    if sys.argv[1:] == ['--check']:
        print('GitHub backup 0.65.1 maintained timeout overlay available')
        return 0
    from github_backup.cli import main as backup_main
    return backup_main()

if __name__ == '__main__':
    sys.exit(main())
