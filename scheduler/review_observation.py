"""Local, non-authoritative review telemetry scoped to the current asyncio task."""
from contextvars import ContextVar
import json
import os
from pathlib import Path
import tempfile
import time

current = ContextVar('review_observation', default=None)


class ReviewObservation:
    def __init__(self, state, key):
        self.path = Path(state) / 'review-observations' / (key + '.json')
        try:
            previous = json.loads(self.path.read_text())
        except (OSError, ValueError):
            previous = {}
        interruptions = previous.get('interruptions', 0)
        if previous.get('phase') in ('scanning', 'interrupted', 'verifying', 'finalizing'):
            interruptions += 1
        self.data = {'pid': os.getpid(), 'started': time.time(), 'interruptions': interruptions}

    def update(self, phase, reason=''):
        now = time.time()
        if phase == self.data.get('phase') and reason == self.data.get('reason') and now - self.data['updated'] < 15:
            return
        self.data.update(phase=phase, reason=reason, updated=now)
        try:
            self.path.parent.mkdir(mode=0o700, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=self.path.parent, mode='w', delete=False) as out:
                try:
                    json.dump(self.data, out)
                    out.flush()
                    os.replace(out.name, self.path)
                finally:
                    Path(out.name).unlink(missing_ok=True)
        except OSError:
            pass  # Monitor availability must not decide the outcome of a review.


def observe(phase, reason=''):
    observer = current.get()
    if observer:
        observer.update(phase, reason)


def failure_kind(error):
    text = str(error or '').lower()
    if any(s in text for s in ('connection reset', 'econnreset', 'enotfound', 'network is unreachable',
                               'could not resolve host', 'temporary failure in name resolution', 'stream disconnected',
                               'connection refused', 'econnrefused', 'network connection was lost')):
        return 'connection'
    if 'timed out' in text or 'timeout' in text:
        return 'timeout'
    if 'incomplete_response' in text:
        return 'incomplete'
    return ''
