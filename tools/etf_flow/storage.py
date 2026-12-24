"""Shared SQLite layout. Only the local delta is writable during collection."""

import os
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path


STORAGE = Path("tools/etf_flow/storage")
LEGACY_STORAGE = Path("modules/tools/content/etf-flow/storage")
BASE = STORAGE / "etf-flow.sqlite"
CACHE = "etf-flow.cache.sqlite"
# Keep the priorities already published in the base (exchange 1, Hongligu -1).
HONGLIGU = "红利谷（交易所历史份额）"
TRACKER = "ETF Tracker（万份精度）"
HONGLIGU_PRIORITY = -1
TRACKER_PRIORITY = -2

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    day TEXT PRIMARY KEY, prev_day TEXT, close REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS observations (
    day TEXT NOT NULL, code TEXT NOT NULL, metric TEXT NOT NULL, value REAL NOT NULL,
    source TEXT NOT NULL, priority INTEGER NOT NULL, observed_at TEXT NOT NULL,
    PRIMARY KEY(day, code, metric)
);
CREATE TABLE IF NOT EXISTS pending_sessions (day TEXT PRIMARY KEY);
"""


@contextmanager
def workspace_lock(trader):
    """Use the publication lock on Linux, serialize local jobs on Windows."""
    if os.name == "nt":
        import msvcrt
        with (trader.parent / ".openworkspace.lock").open("a+b") as lock:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            yield
    else:
        import fcntl
        fd = os.open(trader.parent, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)


def cache_path(trader):
    return trader / STORAGE / CACHE


def migrate(trader):
    """Import a legacy private database once, including committed WAL frames."""
    target = cache_path(trader)
    if target.exists():
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    website = trader.parent / "Website"
    external = os.environ.get("OPENWORKSPACE_STORAGE_ROOT")
    folders = [website / LEGACY_STORAGE, website / "storage"]
    if external:
        folders.insert(0, Path(external))
    for folder in folders:
        if folder.resolve() == target.parent.resolve():
            continue
        old = folder / CACHE
        if not old.is_file():
            old = folder / BASE.name
        if not old.is_file() or old.resolve() == (trader / BASE).resolve():
            continue
        # A consistent backup also works when old storage is on another volume.
        # Keep the original available for rollback until the migration is verified.
        with tempfile.TemporaryDirectory(dir=target.parent) as temp:
            staged = Path(temp) / CACHE
            with closing(sqlite3.connect(old.resolve().as_uri() + "?mode=ro", uri=True)) as source, \
                    closing(sqlite3.connect(staged)) as copy:
                source.backup(copy)
                tables = {r[0] for r in copy.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not {"sessions", "observations"} <= tables or copy.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise ValueError(f"旧运行库校验失败：{old}")
                if copy.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                    raise RuntimeError("旧库备份无法独立使用")
            staged.rename(target)
        print(f"已导入本地运行库：{old} → {target}")
        break
    return target


def prepare(db):
    """Compose read-only views without copying the base into the local database."""
    db.executescript(SCHEMA)
    # Earlier collectors assigned 0 to rounded Tracker values. Demote those
    # private observations so an exact share count can replace them.
    with db:
        db.execute("""UPDATE main.observations SET priority=?
            WHERE metric='shares' AND source=? AND priority=0""", (TRACKER_PRIORITY, TRACKER))
    if not any(row[1] == "base" for row in db.execute("PRAGMA database_list")):
        db.executescript("""
            CREATE TEMP VIEW IF NOT EXISTS all_sessions AS SELECT * FROM main.sessions;
            CREATE TEMP VIEW IF NOT EXISTS all_observations AS SELECT * FROM main.observations;
        """)
        return
    db.executescript("""
        CREATE TEMP VIEW IF NOT EXISTS all_sessions AS
          SELECT s.day, COALESCE(s.prev_day,b.prev_day) AS prev_day, s.close
          FROM main.sessions s LEFT JOIN base.sessions b USING(day)
          UNION ALL SELECT b.* FROM base.sessions b
          WHERE NOT EXISTS (SELECT 1 FROM main.sessions s WHERE s.day=b.day);
        CREATE TEMP VIEW IF NOT EXISTS all_observations AS
          SELECT o.* FROM main.observations o WHERE NOT EXISTS (
            SELECT 1 FROM base.observations b
            WHERE o.day=b.day AND o.code=b.code AND o.metric=b.metric
              AND (b.priority,b.observed_at) > (o.priority,o.observed_at))
          UNION ALL SELECT b.* FROM base.observations b WHERE NOT EXISTS (
            SELECT 1 FROM main.observations o
            WHERE o.day=b.day AND o.code=b.code AND o.metric=b.metric
              AND (o.priority,o.observed_at) >= (b.priority,b.observed_at));
        CREATE TEMP TRIGGER IF NOT EXISTS skip_weaker BEFORE INSERT ON main.observations
          WHEN EXISTS (SELECT 1 FROM base.observations b
            WHERE b.day=NEW.day AND b.code=NEW.code AND b.metric=NEW.metric
              AND (b.priority>NEW.priority OR (b.priority=NEW.priority AND b.observed_at>NEW.observed_at)))
          BEGIN SELECT RAISE(IGNORE); END;
    """)


def compact(db):
    """Discard only values already represented by the checked-out base."""
    with db:
        db.execute("""DELETE FROM observations AS o WHERE EXISTS (
            SELECT 1 FROM base.observations b
            WHERE o.day=b.day AND o.code=b.code AND o.metric=b.metric
            AND ((o.value=b.value AND o.priority<=b.priority AND
                (o.priority<b.priority OR o.source=b.source))
                OR (o.metric='shares' AND o.source IN (?,?) AND o.priority<b.priority)))""",
            (HONGLIGU, TRACKER))
        db.execute("""DELETE FROM sessions AS s WHERE EXISTS (
            SELECT 1 FROM base.sessions b WHERE s.day=b.day AND s.close=b.close
            AND (s.prev_day IS NULL OR s.prev_day=b.prev_day))""")
    if db.execute("PRAGMA main.freelist_count").fetchone()[0] > 32:
        db.execute("VACUUM main")


@contextmanager
def local_store(trader):
    target = migrate(trader)
    base = trader / BASE
    with closing(sqlite3.connect(target.resolve().as_uri(), uri=True, timeout=15)) as db:
        db.execute("PRAGMA main.journal_mode=WAL")
        attached = base.is_file()
        if attached:
            db.execute("ATTACH DATABASE ? AS base", (base.resolve().as_uri() + "?mode=ro",))
        prepare(db)
        if attached:
            compact(db)
            with db:
                db.execute("INSERT OR IGNORE INTO pending_sessions SELECT day FROM base.pending_sessions")
        yield db
        if attached:
            compact(db)
