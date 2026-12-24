import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import date, timedelta

import pytest

from tools.etf_flow import collect, merge_upload as merge, sources, storage


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args])


DAY = "2026-12-18"
NEXT = "2026-12-21"
STAMP = "2026-12-21T16:00:00+08:00"


def add_day(db, day, prev):
    db.execute("INSERT INTO sessions VALUES (?,?,4000)", (day, prev))
    for code in sources.FUNDS:
        for key, value in {"shares": 100, "nav": 4, "turnover": 300, "split": 0}.items():
            db.execute("INSERT INTO observations VALUES (?,?,?,?,?,?,?)",
                       (day, code, key, value, "exchange", 1, STAMP))


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENWORKSPACE_STORAGE_ROOT", raising=False)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    for key, value in (("NAME", "ETF test"), ("EMAIL", "test@example.invalid")):
        for role in ("AUTHOR", "COMMITTER"):
            monkeypatch.setenv(f"GIT_{role}_{key}", value)
    trader = tmp_path / "Trader"
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "--bare", "-b", "master", str(remote))
    git(tmp_path, "init", "-b", "master", str(trader))
    git(trader, "remote", "add", "origin", str(remote))
    base = trader / storage.BASE
    base.parent.mkdir(parents=True)
    with closing(sqlite3.connect(base)) as db, db:
        db.executescript(storage.SCHEMA)
        add_day(db, DAY, "2026-12-17")
    git(trader, "add", storage.BASE.as_posix())
    git(trader, "commit", "-m", "base")
    git(trader, "push", "-u", "origin", "master")
    with storage.local_store(trader) as db, db:
        add_day(db, NEXT, DAY)
    return trader, remote


def test_merge_push_conflict_and_remote_only_change(checkout, tmp_path):
    trader, remote = checkout
    other = tmp_path / "other"
    git(tmp_path, "clone", str(remote), str(other))
    with closing(sqlite3.connect(other / storage.BASE)) as db, db:
        db.execute("UPDATE observations SET value=500 WHERE metric='shares'")
    git(other, "commit", "-am", "remote change")
    git(other, "push")
    with storage.local_store(trader) as db, db:
        db.execute("INSERT INTO observations VALUES (?, '159919','shares',700,'local',1,?)", (DAY, STAMP))
    (trader / "personal").write_text("never push")
    git(trader, "add", "personal")
    original = git(trader, "rev-parse", "HEAD")
    assert merge.publish(trader, threshold=60) == 0
    assert merge.publish(trader, dry_run=True) == 0
    assert original == git(trader, "rev-parse", "HEAD")
    assert merge.publish(trader, threshold=2) == 0
    assert git(remote, "ls-tree", "-r", "--name-only", "master").decode().splitlines() == [storage.BASE.as_posix()]
    assert git(trader, "diff", "--cached", "--name-only").strip() == b"personal"
    assert git(remote, "show", "master:" + storage.BASE.as_posix()) == (trader / storage.BASE).read_bytes()
    with storage.local_store(trader) as db:
        assert db.execute("SELECT count(*) FROM observations").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM base.sessions").fetchone()[0] == 2
        result = dict(db.execute("SELECT code,value FROM base.observations WHERE day=? AND metric='shares'", (DAY,)))
        assert result["159919"] == 700
        assert result["510300"] == 500
    head = git(trader, "rev-parse", "HEAD")
    assert merge.publish(trader) == 0
    assert head == git(trader, "rev-parse", "HEAD")


@pytest.mark.parametrize("external", [False, True])
def test_upgrade_preserves_pending_and_wal_data_without_reimport(tmp_path, monkeypatch, external):
    trader = tmp_path / "Trader"
    old_dir = tmp_path / "Website" / storage.LEGACY_STORAGE
    monkeypatch.delenv("OPENWORKSPACE_STORAGE_ROOT", raising=False)
    if external:
        old_dir = tmp_path / "external"
        monkeypatch.setenv("OPENWORKSPACE_STORAGE_ROOT", str(old_dir))
    old_dir.mkdir(parents=True)
    base = trader / storage.BASE
    base.parent.mkdir(parents=True)
    with closing(sqlite3.connect(base)) as db, db:
        db.executescript(storage.SCHEMA)
        add_day(db, DAY, "2026-12-17")
    legacy = old_dir / (storage.CACHE if not external else "etf-flow.sqlite")
    with closing(sqlite3.connect(legacy)) as source:
        source.executescript(storage.SCHEMA)
        source.execute("PRAGMA journal_mode=WAL")
        with source:
            add_day(source, DAY, "2026-12-17")
            add_day(source, NEXT, DAY)
            source.execute("INSERT INTO pending_sessions VALUES (?)", (NEXT,))
        monkeypatch.setattr(collect, "TRADER", trader)
        monkeypatch.setattr(sys, "argv", ["collect.py", "--migrate-only"])
        assert collect.main() == 0
    with storage.local_store(trader) as db, db:
        assert db.execute("SELECT day FROM sessions").fetchall() == [(NEXT,)]
        assert db.execute("SELECT day FROM pending_sessions").fetchall() == [(NEXT,)]
        assert db.execute("SELECT count(*) FROM all_sessions").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM observations").fetchone() == (40,)
        db.execute("DELETE FROM pending_sessions")
    assert collect.main() == 0
    with storage.local_store(trader) as db:
        assert not db.execute("SELECT * FROM pending_sessions").fetchall()
    assert not list(base.parent.glob("etf-flow.sqlite-*"))


def test_push_rejection_does_not_change_live_base_or_clean_delta(checkout, tmp_path):
    trader, remote = checkout
    original = (trader / storage.BASE).read_bytes()
    git(trader, "remote", "set-url", "--push", "origin", str(tmp_path / "missing.git"))
    with pytest.raises(subprocess.CalledProcessError):
        merge.publish(trader)
    assert original == (trader / storage.BASE).read_bytes()
    assert git(trader, "rev-parse", "HEAD") == git(remote, "rev-parse", "HEAD")
    with storage.local_store(trader) as db:
        assert db.execute("SELECT count(*) FROM observations").fetchone()[0] == 40
    git(trader, "remote", "set-url", "--push", "origin", str(remote))
    assert merge.publish(trader) == 0


def test_automatic_upload_counts_60_distinct_nonpending_days(checkout, monkeypatch):
    trader, remote = checkout
    git(trader, "switch", "--detach")
    monkeypatch.setattr(collect, "TRADER", trader)
    monkeypatch.setattr(sys, "argv", ["collect.py"])
    monkeypatch.setattr(collect, "collect", lambda db, days: True)
    monkeypatch.delenv("ETF_FLOW_MERGE_DAYS", raising=False)
    monkeypatch.setenv("ETF_FLOW_AUTO_PUSH", "0")
    head = git(remote, "rev-parse", "HEAD")
    # Extend history backwards. The initial shares/NAV have no trading session.
    with storage.local_store(trader) as db, db:
        day = date.fromisoformat("2026-12-17")
        for _ in range(59):
            prev = day - timedelta(days=3 if day.weekday() == 0 else 1)
            add_day(db, day.isoformat(), prev.isoformat())
            day = prev
        db.execute("""INSERT INTO observations SELECT ?,code,metric,value,source,priority,observed_at
                      FROM observations WHERE day=? AND metric IN ('shares','nav')""", (day.isoformat(), NEXT))
    assert collect.main() == 0
    assert git(remote, "rev-parse", "HEAD") == head
    monkeypatch.delenv("ETF_FLOW_AUTO_PUSH", raising=False)
    with storage.local_store(trader) as db, db:
        db.execute("INSERT INTO pending_sessions VALUES (?)", (NEXT,))
    assert collect.main() == 0
    assert git(remote, "rev-parse", "HEAD") == head
    with storage.local_store(trader) as db, db:
        db.execute("DELETE FROM pending_sessions")
        db.execute("UPDATE observations SET value=-1 WHERE day=? AND code='510300' AND metric='shares'", (NEXT,))
    assert collect.main() == 1
    assert git(remote, "rev-parse", "HEAD") == head
    with storage.local_store(trader) as db, db:
        db.execute("UPDATE observations SET value=100 WHERE day=? AND code='510300' AND metric='shares'", (NEXT,))
    assert collect.main() == 0
    assert git(remote, "rev-parse", "HEAD") != head
    assert git(trader, "rev-parse", "HEAD") == git(remote, "rev-parse", "HEAD")
    assert not git(trader, "branch", "--show-current").strip()
    with storage.local_store(trader) as db:
        assert db.execute("PRAGMA base.journal_mode").fetchone() == ("delete",)
        assert db.execute("PRAGMA main.journal_mode").fetchone() == ("wal",)
        assert db.execute("SELECT count(*) FROM base.sessions").fetchone() == (61,)
        assert db.execute("SELECT count(*) FROM observations").fetchone() == (0,)


def test_lost_confirmation_retries_without_a_second_commit(checkout, monkeypatch):
    trader, remote = checkout
    original = git(trader, "rev-parse", "HEAD")

    def fail_confirmation(repo, command, *args, **kwargs):
        if command == "ls-remote":
            raise subprocess.TimeoutExpired(command, 120)
        return original_git(repo, command, *args, **kwargs)

    original_git = merge.git
    with monkeypatch.context() as patch:
        patch.setattr(merge, "git", fail_confirmation)
        with pytest.raises(subprocess.TimeoutExpired):
            merge.publish(trader)
    uploaded = git(remote, "rev-parse", "HEAD")
    assert uploaded != original == git(trader, "rev-parse", "HEAD")
    with storage.local_store(trader) as db:
        assert db.execute("SELECT count(*) FROM observations").fetchone() == (40,)
    assert merge.publish(trader) == 0
    assert uploaded == git(remote, "rev-parse", "HEAD") == git(trader, "rev-parse", "HEAD")
    with storage.local_store(trader) as db:
        assert db.execute("SELECT count(*) FROM observations").fetchone() == (0,)


def test_invalid_conflict_and_pending_days_remain_local(checkout):
    trader, _ = checkout
    with storage.local_store(trader) as db, db:
        db.execute("INSERT INTO pending_sessions VALUES (?)", (NEXT,))
        db.execute("INSERT INTO observations VALUES (?, '159919','shares',-1,'local',1,?)", (DAY, STAMP))
        db.execute("INSERT INTO observations VALUES (?, '510300','nav',3.99,'local',1,?)", (DAY, STAMP))
    assert merge.publish(trader) > 0
    with storage.local_store(trader) as db:
        assert db.execute("SELECT value FROM base.observations WHERE code='159919' AND metric='shares'").fetchone() == (100,)
        assert db.execute("SELECT value FROM base.observations WHERE code='510300' AND metric='nav'").fetchone() == (3.99,)
        assert db.execute("SELECT count(*) FROM observations").fetchone()[0] == 41
        assert db.execute("SELECT day FROM sessions").fetchall() == [(NEXT,)]
        assert db.execute("SELECT day FROM pending_sessions").fetchall() == [(NEXT,)]


def test_invalid_price_and_incomplete_session_do_not_upload(checkout):
    trader, remote = checkout
    head = git(remote, "rev-parse", "HEAD")
    with storage.local_store(trader) as db, db:
        db.execute("DELETE FROM observations WHERE code='159919' AND metric='shares'")
        db.execute("INSERT INTO sessions VALUES (?, NULL, -1)", (DAY,))
    assert merge.publish(trader) > 0
    assert git(remote, "rev-parse", "HEAD") == head


def test_remote_exchange_beats_local_hongligu_but_new_day_can_use_it(checkout, tmp_path):
    trader, remote = checkout
    other = tmp_path / "other"
    git(tmp_path, "clone", str(remote), str(other))
    with closing(sqlite3.connect(other / storage.BASE)) as db, db:
        add_day(db, NEXT, DAY)
        db.execute("DELETE FROM observations WHERE day=? AND code='159845' AND metric='shares'", (NEXT,))
    git(other, "commit", "-am", "partial exchange update")
    git(other, "push")
    with storage.local_store(trader) as db, db:
        db.execute("""UPDATE observations SET value=321, source=?, priority=?
                      WHERE day=? AND metric='shares'""", (storage.HONGLIGU, storage.HONGLIGU_PRIORITY, NEXT))
    assert merge.publish(trader) == 0
    with storage.local_store(trader) as db:
        shares = dict(db.execute("SELECT code,value FROM base.observations WHERE day=? AND metric='shares'", (NEXT,)))
        assert shares["159919"] == 100
        assert shares["159845"] == 321
        assert db.execute("SELECT count(*) FROM observations").fetchone() == (0,)


@pytest.mark.parametrize("key,value", [("shares", -1), ("nav", float("inf")), ("split", 2),
                                      ("turnover", -1), ("unknown", 4), ("shares", 1.5)])
def test_invalid_values(key, value):
    assert not merge.valid_observation((DAY, "510300", key, value, "exchange", 1, STAMP))
