"""
Deadlock retry for collector saves (BaseCollector._save_with_retry).

    cd backend && python tests/test_save_retry.py
"""

import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
# BaseCollector writes per-collector log files to LOG_DIR (default /app/logs/collectors,
# not writable in CI): use a throwaway directory.
os.environ["LOG_DIR"] = tempfile.mkdtemp(prefix="orbits-test-logs-")

from app.collectors import base  # noqa: E402
from app.schemas.array import ArrayConfig  # noqa: E402

base.time.sleep = lambda s: None  # no real waiting in tests
DEADLOCK = ("('40001', '[40001] [Microsoft][ODBC Driver 17 for SQL Server][SQL Server]Transaction "
            "(Process ID 87) was deadlocked on lock resources with another process')")


def make(ctype, failures):
    """A collector whose save() fails with the given messages, then succeeds."""
    class Fake(base.BaseCollector):
        VENDOR, COLLECTOR_TYPE = "hpe", ctype

        def __init__(self):
            super().__init__(ArrayConfig(name="32w9", vendor="hpe"))
            self.calls = 0

        def authenticate(self):
            return True

        def collect(self):
            return {"volumes": {"v": 1}}

        def save(self, data, result):
            self.calls += 1
            if self.calls <= len(failures):
                result.errors.append(failures[self.calls - 1])
                return False
            return True

        def _write_to_cache(self, data):
            pass
    return Fake()


def test_volumes_deadlock_retried_until_success():
    c = make("volumes", [DEADLOCK, DEADLOCK])
    r = c.run()
    assert r.success and c.calls == 3 and r.errors == []


def test_volumes_gives_up_after_three():
    c = make("volumes", [DEADLOCK] * 5)
    r = c.run()
    assert not r.success and c.calls == 3


def test_other_failure_not_retried():
    c = make("volumes", ["partial collect: 3216 of ~8192 volumes"])
    r = c.run()
    assert not r.success and c.calls == 1


def test_alerts_never_retried():
    c = make("alerts", [DEADLOCK])
    r = c.run()
    assert not r.success and c.calls == 1


def test_postgres_deadlock_detected():
    assert base.BaseCollector._is_deadlock("deadlock detected (SQLSTATE 40P01)")


def test_volume_saves_serialised_across_threads():
    import threading
    import time as _t
    state = {"active": 0, "max": 0}
    lock = threading.Lock()

    def slow_save(self, data, result):
        with lock:
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
        _t.perf_counter()  # stay in save while other threads try to enter
        end = _t.perf_counter() + 0.05
        while _t.perf_counter() < end:
            pass
        with lock:
            state["active"] -= 1
        return True

    collectors = []
    for _ in range(6):
        c = make("volumes", [])
        c.save = slow_save.__get__(c)
        collectors.append(c)
    threads = [threading.Thread(target=c.run) for c in collectors]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert state["max"] == 1, state


if __name__ == "__main__":
    n = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            n += 1
    print(f"{n} save-retry tests passed")
