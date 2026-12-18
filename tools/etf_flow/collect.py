"""Run from Trader: python -m tools.etf_flow.collect [--days N]."""

import argparse
import os
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

if __package__:
    from . import sources
else:
    # Direct invocation from WorkSpace, alongside the existing -m entry point.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from tools.etf_flow import sources


BEIJING = timezone(timedelta(hours=8))
WEBSITE = Path(__file__).resolve().parents[3] / "Website"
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
UPSERT = """
INSERT INTO observations VALUES (?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(day, code, metric) DO UPDATE SET
    value=excluded.value, source=excluded.source, priority=excluded.priority,
    observed_at=excluded.observed_at
WHERE excluded.priority > priority
   OR (excluded.priority = priority AND excluded.observed_at > observed_at)
"""


def sync_sessions(db, now, count, issues):
    today = now.date()
    end = today if now.hour >= 15 else today - timedelta(days=1)
    end_day = end.isoformat()
    latest = db.execute("SELECT MAX(day) FROM sessions WHERE day <= ?", (end_day,)).fetchone()[0]
    start = latest or (today - timedelta(days=29)).isoformat()
    try:
        if latest and count is None:
            closes = sources.market_closes_since(date.fromisoformat(latest), end)
        else:
            # Extra index bars locate the true preceding session across weekends/holidays.
            closes = sources.market_closes(None, end, (count or 30) + 2)
            ordered = sorted(closes)
            if len(ordered) < 2 or (count is None and ordered[0] >= start):
                raise ValueError("指数行情缺少区间首日的前一交易日")
            if count is not None:
                start = ordered[max(1, len(ordered) - count)]
    except Exception as exc:
        issues.append(f"指数行情: {exc}")
        closes = {}
        if count is not None:
            start = db.execute("""SELECT MIN(day) FROM (SELECT day FROM sessions
                WHERE day <= ? ORDER BY day DESC LIMIT ?)""", (end_day, count)).fetchone()[0] or start

    dates = sorted(closes)
    with db:
        db.executemany("""INSERT INTO sessions VALUES (?, ?, ?) ON CONFLICT(day)
            DO UPDATE SET prev_day=COALESCE(excluded.prev_day, sessions.prev_day),
                          close=CASE WHEN ? THEN excluded.close ELSE sessions.close END""",
            [(day, dates[i-1] if i else None, closes[day].close, closes[day].source == "sina")
             for i, day in enumerate(dates) if start <= day <= end_day])
        # Advance the index and mark the work in the same transaction. A partial run
        # must not lose unfinished fund data when MAX(sessions.day) moves forward.
        db.execute("""INSERT OR IGNORE INTO pending_sessions
            SELECT day FROM sessions WHERE day BETWEEN ? AND ?""", (start, end_day))
    previous = dict(db.execute("""SELECT s.day,s.prev_day FROM pending_sessions p
        JOIN sessions s ON s.day=p.day WHERE s.day <= ? ORDER BY s.day""", (end_day,)))
    if not previous:
        raise RuntimeError("尚未获得区间内的沪深 300 交易日历。" + " ".join(issues))
    print(f"采集区间 {start} 至 {end_day}（北京时间）")
    return start, previous


def collect(db, count=None, *, now=None):
    now = datetime.now(BEIJING) if now is None else now.astimezone(BEIJING)
    stamp = now.isoformat(timespec="microseconds")
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    issues = []
    start, previous = sync_sessions(db, now, count, issues)
    days = list(previous)
    share_days = sorted(set(days) | {day for day in previous.values() if day})
    known = {(d, c, m) for d, c, m in db.execute(
        "SELECT day,code,metric FROM observations WHERE day BETWEEN ? AND ?", (share_days[0], days[-1]))}

    def ingest(source, records, priority=1, *, errors=issues):
        batch = []
        try:
            for day, code, metric, value in records:
                if day in previous or (metric == "shares" and day in share_days):
                    batch.append((day, code, metric, value, source, priority, stamp))
        except Exception as exc:
            errors.append(f"{source}: {exc}")
        with db:
            db.executemany(UPSERT, batch)
        known.update(row[:3] for row in batch)

    def has_fields(day, codes, fields):
        return all((day, code, field) in known for code in codes for field in fields)

    def required(codes, metric):
        candidates = share_days if metric == "shares" else days
        fields = ("nav", "split") if metric == "nav" else (metric,)
        return [day for day in candidates
                if (day in previous and day >= start) or not has_fields(day, codes, fields)]

    def ranges(needed):
        # Isolated missing days should not cause another download of the intervening history.
        # Sixty trading sessions are also safely within the Shenzhen report's six-month limit.
        chunk = []
        for day in needed:
            if chunk and (previous.get(day) != chunk[-1] or len(chunk) == 60):
                yield chunk[0], chunk[-1]
                chunk = []
            chunk.append(day)
        if chunk:
            yield chunk[0], chunk[-1]

    for code in sources.FUNDS:
        ingest("新浪收盘快照", sources.latest_turnover(code))
        for first, last in ranges(required([code], "turnover")):
            ingest("搜狐历史成交额", sources.historical_turnover(code, first, last), priority=2)
        for first, last in ranges(required([code], "nav")):
            ingest("天天基金单位净值", sources.fund_nav(code, first, last))

    def provisional_shenzhen_days():
        return {row[0] for row in db.execute("""SELECT day FROM observations
            WHERE code='159919' AND metric='shares' AND priority=0 AND day BETWEEN ? AND ?""",
            (share_days[0], days[-1]))}

    sz_needed = set(required(["159919"], "shares")) | provisional_shenzhen_days()
    sz_errors = []
    for first, last in ranges(sorted(sz_needed)):
        ingest("深交所基金规模", sources.shenzhen_shares(first, last), errors=sz_errors)
        if sz_errors:
            break
    provisional = provisional_shenzhen_days()
    missing = {day for day in sz_needed if (day, "159919", "shares") not in known}
    backup_errors = []
    # An empty official report for today is ordinary after the close. Consult the
    # mirror on source failure or for a historical gap, including provisional revisions.
    today = now.date().isoformat()
    if (missing or provisional) and (sz_errors or provisional or any(day < today for day in missing)):
        ingest("ETF Tracker（万份精度）", sources.tracker_shenzhen_shares(missing | provisional),
               priority=0, errors=backup_errors)
        provisional = provisional_shenzhen_days()
        if provisional:
            print(f"嘉实 159919 有 {len(provisional)} 个交易日采用备用份额（精确到万份），下次重查深交所。")
    if sz_errors or backup_errors:
        errors = sz_errors + backup_errors
        unresolved = {day for day in missing if (day, "159919", "shares") not in known}
        if any(day < today for day in unresolved) or (unresolved and backup_errors):
            issues.extend(errors)
        else:
            for error in errors:
                print(f"提示：{error}", file=sys.stderr)
    sh_codes = [code for code in sources.FUNDS if code != "159919"]
    for day in reversed(required(sh_codes, "shares")):
        before = len(issues)
        ingest("上交所基金规模", sources.shanghai_shares(day))
        if len(issues) > before:
            break  # A failed connection should not be repeated for every historical day.

    complete = [day for day in days
                if has_fields(day, sources.FUNDS, ("shares", "nav", "split", "turnover"))
                and day not in provisional and previous[day] not in provisional
                and (not previous[day] or has_fields(previous[day], sources.FUNDS, ("shares",)))]
    with db:
        db.executemany("DELETE FROM pending_sessions WHERE day=?", [(day,) for day in complete])
    for issue in issues:
        print(issue, file=sys.stderr)
    latest = days[-1]
    for metric in ("turnover", "shares", "nav"):
        covered = sum((latest, code, metric) in known for code in sources.FUNDS)
        status = f"{latest} {metric}: {covered}/4"
        if covered < len(sources.FUNDS):
            last_full = db.execute("""SELECT o.day FROM observations o JOIN sessions s ON s.day=o.day
                WHERE o.metric=? AND o.day<=? AND o.code IN (?,?,?,?)
                GROUP BY o.day HAVING COUNT(*)=4 ORDER BY o.day DESC LIMIT 1""",
                (metric, latest, *sources.FUNDS)).fetchone()
            history = f"最近四只齐全：{last_full[0]}" if last_full else "库中暂无四只齐全的交易日"
            status += f"（待补采，{history}）"
        print(status)
    return not issues


def feature_storage():
    return WEBSITE / "modules" / "tools" / "content" / "etf-flow" / "storage"


def default_database():
    if storage := os.environ.get("OPENWORKSPACE_STORAGE_ROOT"):
        return Path(storage) / "etf-flow.sqlite"
    local = feature_storage() / "etf-flow.sqlite"
    legacy = WEBSITE / "storage" / "etf-flow.sqlite"
    return legacy if not local.exists() and legacy.exists() else local


def merge_snapshot(db, snapshot):
    """Bring Git history into the runtime DB before choosing the incremental interval."""
    if not snapshot.is_file():
        return
    db.executescript(SCHEMA)
    with closing(sqlite3.connect(snapshot.resolve().as_uri() + "?mode=ro", uri=True)) as shared:
        with db:
            # Existing sessions keep their own retry state, including completed repairs.
            db.executemany("""INSERT OR IGNORE INTO pending_sessions
                SELECT ?1 WHERE NOT EXISTS (SELECT 1 FROM sessions WHERE day=?1)""",
                shared.execute("SELECT day FROM pending_sessions"))
            db.executemany("""INSERT INTO sessions VALUES (?, ?, ?) ON CONFLICT(day)
                DO UPDATE SET prev_day=excluded.prev_day WHERE sessions.prev_day IS NULL""",
                shared.execute("SELECT day,prev_day,close FROM sessions"))
            db.executemany(UPSERT, shared.execute(
                "SELECT day,code,metric,value,source,priority,observed_at FROM observations"))


def export_snapshot(db, snapshot, *, include_previous=False):
    """Publish one complete SQLite image, including committed rows still in the WAL."""
    tables = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if tables != {"sessions", "observations", "pending_sessions"}:
        raise ValueError("请选择 ETF 采集器生成的数据库")
    if not db.execute("SELECT 1 FROM sessions LIMIT 1").fetchone():
        raise ValueError("没有可导出的交易日")
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=snapshot.parent) as directory:
        temp = Path(directory) / snapshot.name
        with closing(sqlite3.connect(temp)) as backup:
            db.backup(backup)
            backup.execute("PRAGMA journal_mode=DELETE")
            if include_previous:
                merge_snapshot(backup, snapshot)
            if backup.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise ValueError("ETF 数据快照校验失败")
        os.replace(temp, snapshot)
    print(f"已导出 ETF 数据快照 {snapshot}")


def main():
    parser = argparse.ArgumentParser(description="采集沪深300指数和四只ETF的盘后数据")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--days", type=int, help="手动回补最近 N 个交易日；默认空库取近 30 个自然日，已有数据按最新交易日增量更新")
    action.add_argument("--export-only", action="store_true", help="将现有 ETF 数据导出到 Website 仓库，不联网采集")
    parser.add_argument("--db", type=Path, help="使用独立数据库，采集时跳过 Git 快照同步")
    args = parser.parse_args()
    if args.days is not None and not 1 <= args.days <= 500:
        parser.error("--days 必须在 1 到 500 之间")
    database = args.db or default_database()
    snapshot = feature_storage() / "etf-flow.snapshot.sqlite"
    if database.resolve() == snapshot.resolve():
        parser.error("请使用运行库路径，快照由采集器导出")
    if args.export_only:
        if not database.is_file():
            parser.error(f"找不到运行库 {database}")
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            export_snapshot(db, snapshot, include_previous=True)
        return 0
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database, timeout=15)) as db:
        if args.db is None:
            merge_snapshot(db, snapshot)
        success = collect(db, args.days)
        if success and os.name == "nt" and args.db is None:
            export_snapshot(db, snapshot)
        return 0 if success else 1


if __name__ == "__main__":
    sys.exit(main())
