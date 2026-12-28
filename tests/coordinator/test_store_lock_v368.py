"""v0.181.368: "database is locked" at the start of a transaction kept the store's lock for good:
Python calls no __exit__ when __enter__ raises, so every other thread of the coordinator waited."""

import sqlite3
import threading

import pytest

from foundry_coordinator.store import Store


def _other_thread_works(st) -> bool:
    done = []
    t = threading.Thread(target=lambda: done.append(st.meta("x") or "ok"), daemon=True)
    t.start()
    t.join(20)
    return bool(done)


def test_a_failed_begin_gives_the_lock_back(tmp_path):
    db = str(tmp_path / "c.sqlite")
    st = Store(db)
    st.conn.execute("PRAGMA busy_timeout=50")
    other = sqlite3.connect(db, isolation_level=None, timeout=0.1)
    other.execute("BEGIN IMMEDIATE")
    with pytest.raises(sqlite3.OperationalError):
        with st.tx():
            pass
    other.execute("ROLLBACK")
    assert _other_thread_works(st)
    with st.tx():
        st.set_meta("x", "1")                        # nested, and a new transaction starts
    assert st.meta("x") == "1" and not st.conn.in_transaction


class _FailsOnce:
    """The connection, with one COMMIT that fails (a full disk, say)."""

    def __init__(self, conn):
        self._c, self.failed = conn, False

    def __getattr__(self, name):
        return getattr(self._c, name)

    def execute(self, sql, *a):
        if sql == "COMMIT" and not self.failed:
            self.failed = True
            raise sqlite3.OperationalError("database or disk is full")
        return self._c.execute(sql, *a)


def test_a_failed_commit_leaves_no_open_transaction_and_no_lock(tmp_path):
    st = Store(str(tmp_path / "c.sqlite"))
    st.conn = _FailsOnce(st.conn)
    with pytest.raises(sqlite3.OperationalError, match="full"):
        with st.tx():
            st.conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('x', 'lost')")
    assert not st.conn.in_transaction and _other_thread_works(st)
    with st.tx():
        st.set_meta("y", "2")
    assert st.meta("y") == "2" and st.meta("x") != "lost"
