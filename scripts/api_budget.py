#!/usr/bin/env python3
"""Hourly GitHub REST budget shared by the coordinator and the github-backup launcher."""
import json
import os
from pathlib import Path
import tempfile

# "<state file>:<hourly budget>:<reserve>", set by the coordinator for its children.
ENV = 'GITHUB_BACKUP_API_BUDGET'
# Reset epochs of one window can differ by a second between responses.
SAME_WINDOW_SECONDS = 60


class WindowBudget:
    """REST requests the backup may still spend in the current rate-limit window.

    GitHub's reset epoch identifies a window. The first remaining value the
    backup sees in a window is its start, and the backup stops at
    floor = max(reserve, start - budget). Spending is measured from GitHub's
    remaining counter, so other clients' concurrent use counts against the
    backup as well: agents come first. The window start is persisted, so the
    budget holds across runs that share a window."""

    def __init__(self, path, budget, reserve, readonly=False):
        self.path = Path(path)
        self.budget = int(budget)
        self.reserve = int(reserve)
        self.readonly = readonly
        self.window = None

    @classmethod
    def from_env(cls, value):
        path, budget, reserve = value.rsplit(':', 2)
        return cls(path, budget, reserve)

    def env(self):
        return f'{self.path}:{self.budget}:{self.reserve}'

    def _load(self):
        try:
            state = json.loads(self.path.read_text())
            if all(isinstance(state.get(k), int) for k in ('reset', 'start')):
                return state
        except (OSError, ValueError, AttributeError):
            pass
        return None

    def _save(self, state):
        if self.readonly:
            return
        try:
            self._write(state)
        except OSError:
            pass  # The in-memory window still bounds this process.

    def _write(self, state):
        temporary = None
        try:
            with tempfile.NamedTemporaryFile('w', dir=self.path.parent, prefix=f'.{self.path.name}.',
                                             delete=False) as stream:
                temporary = Path(stream.name)
                os.fchmod(stream.fileno(), 0o600)
                json.dump(state, stream)
                stream.write('\n')
            os.replace(temporary, self.path)
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()

    def floor(self, remaining, reset):
        """Remaining value at which the backup must stop in this window."""
        state = self.window if self.readonly and self.window else self._load()
        if self.window and (state is None or self.window['reset'] > state['reset']):
            state = self.window  # Newer than the file, e.g. when saving failed.
        if state is None or reset - state['reset'] > SAME_WINDOW_SECONDS:
            state = {'reset': int(reset), 'start': int(remaining)}
            self._save(state)
        self.window = state
        return max(self.reserve, state['start'] - self.budget)

    def left(self, remaining, reset):
        return max(0, remaining - self.floor(remaining, reset))
