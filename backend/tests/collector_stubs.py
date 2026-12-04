"""
Shared setup for collector tests that run without a database or the ODBC driver.

Import it first:  `import collector_stubs  # noqa: F401`

- puts backend/ on sys.path
- LOG_DIR -> a temp dir (BaseCollector writes per-collector log files)
- a stand-in `pyodbc` module when the real one isn't installed (CI installs only the
  pure-Python deps); app.db.session needs the name at import time, the tests never
  open a connection
- FakeCursor / fake_cursor(): a recording cursor to patch over get_db_cursor /
  get_fast_cursor in a collector module
"""

import contextlib
import os
import sys
import tempfile
import types

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.environ.setdefault("LOG_DIR", tempfile.mkdtemp(prefix="orbits-test-logs-"))

try:
    import pyodbc  # noqa: F401
except ImportError:
    _m = types.ModuleType("pyodbc")
    _m.pooling = True
    _m.drivers = lambda: []
    _m.connect = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no database in tests"))
    _m.Connection = object
    _m.Cursor = object
    _m.Error = Exception
    sys.modules["pyodbc"] = _m


# No network from tests: KeePass lookups fail fast (patched before any collector
# module does `from app.services.keepass import get_credentials`).
def _no_keepass(*a, **k):
    raise RuntimeError("KeePass is not available in tests")


from app.services import keepass as _keepass  # noqa: E402

_keepass.get_credentials = _no_keepass
_keepass.get_sql_credentials = _no_keepass


class FakeCursor:
    """Records (sql, params); answers SELECTs from `answers` (substring -> rows)."""

    def __init__(self, answers=None):
        self.answers = answers or {}
        self.calls = []
        self.rowcount = 0
        self._rows = []

    def execute(self, sql, *params):
        if len(params) == 1 and isinstance(params[0], (tuple, list)):
            params = tuple(params[0])
        self.calls.append((" ".join(sql.split()), params))
        self._rows = []
        for key, rows in self.answers.items():
            if key in sql:
                self._rows = list(rows(params) if callable(rows) else rows)
                break
        self.rowcount = len(self._rows) if sql.lstrip().upper().startswith("SELECT") else 1
        return self

    def executemany(self, sql, seq):
        seq = list(seq)
        self.calls.append((" ".join(sql.split()), seq))
        self.rowcount = len(seq)
        return self

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def sql(self, needle):
        """Every recorded call whose SQL contains `needle`."""
        return [c for c in self.calls if needle in c[0]]


def fake_cursor(cur):
    """A get_db_cursor()/get_fast_cursor() replacement yielding `cur`."""
    @contextlib.contextmanager
    def _cm():
        yield cur
    return _cm


def run_tests(namespace, label):
    n = 0
    for name, fn in sorted(namespace.items()):
        if name.startswith("test_") and callable(fn):
            fn()
            n += 1
    print(f"{n} {label} tests passed")
