"""Run from Trader: python -m tools.etf_flow.collect [--days N]."""

import argparse
import os
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

if __package__:
    from . import sources
else:
    # Direct invocation from WorkSpace, alongside the existing -m entry point.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from tools.etf_flow import sources


BEIJING = timezone(timedelta(hours=8))
DEFAULT_STORAGE = Path(__file__).resolve().parents[3] / "Website" / "storage"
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
   OR (excluded.priority = priority AND excluded.observed_at >= observed_at)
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

    def ingest(source, records, priority=1):
        batch = []
        try:
            for day, code, metric, value in records:
                if day in previous or (metric == "shares" and day in share_days):
                    batch.append((day, code, metric, value, source, priority, stamp))
        except Exception as exc:
            issues.append(f"{source}: {exc}")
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

    for first, last in ranges(required(["159919"], "shares")):
        ingest("深交所基金规模", sources.shenzhen_shares(first, last))
    sh_codes = [code for code in sources.FUNDS if code != "159919"]
    for day in reversed(required(sh_codes, "shares")):
        before = len(issues)
        ingest("上交所基金规模", sources.shanghai_shares(day))
        if len(issues) > before:
            break  # A failed connection should not be repeated for every historical day.

    complete = [day for day in days
                if has_fields(day, sources.FUNDS, ("shares", "nav", "split", "turnover"))
                and (not previous[day] or has_fields(previous[day], sources.FUNDS, ("shares",)))]
    with db:
        db.executemany("DELETE FROM pending_sessions WHERE day=?", [(day,) for day in complete])
    for issue in issues:
        print(issue, file=sys.stderr)
    latest = days[-1]
    for metric in ("turnover", "shares", "nav"):
        covered = sum((latest, code, metric) in known for code in sources.FUNDS)
        print(f"{latest} {metric}: {covered}/4")
    return not issues


def main():
    parser = argparse.ArgumentParser(description="采集沪深300指数和四只ETF的盘后数据")
    parser.add_argument("--days", type=int, help="手动回补最近 N 个交易日；默认空库取近 30 个自然日，已有数据按最新交易日增量更新")
    storage = Path(os.environ.get("OPENWORKSPACE_STORAGE_ROOT") or DEFAULT_STORAGE)
    parser.add_argument("--db", type=Path, default=storage / "etf-flow.sqlite")
    args = parser.parse_args()
    if args.days is not None and not 1 <= args.days <= 500:
        parser.error("--days 必须在 1 到 500 之间")
    args.db.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(args.db, timeout=15) as db:
        return 0 if collect(db, args.days) else 1


if __name__ == "__main__":
    sys.exit(main())
