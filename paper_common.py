"""Shared deterministic paper fills and durable local storage."""
import fcntl
import json
import os
import tempfile
from contextlib import contextmanager


def long_daily_exit(bar, stop, target, *, at_open_only=False):
    if bar['open'] <= stop:
        return bar['open'], 'gap_stop'
    if bar['open'] >= target:
        return bar['open'], 'gap_target'
    if not at_open_only:
        if bar['low'] <= stop:
            return stop, 'stop'
        if bar['high'] >= target:
            return target, 'target'
    return None, None


def require_paper():
    if any(os.getenv(k) for k in ('LIVE_TRADING', 'ROBINHOOD_TOKEN', 'ROBINHOOD_API_KEY')):
        raise RuntimeError('Live credentials or flags prohibited')


@contextmanager
def ledger_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def save_json(path, state):
    tmp = None
    try:
        with tempfile.NamedTemporaryFile('w', dir=path.parent, delete=False) as f:
            tmp = f.name
            json.dump(state, f, indent=2, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)
