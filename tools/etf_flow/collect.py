"""Run from Trader: python -m tools.etf_flow.collect [--days 60]."""

import argparse
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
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
"""
UPSERT = """
INSERT INTO observations VALUES (?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(day, code, metric) DO UPDATE SET
    value=excluded.value, source=excluded.source, priority=excluded.priority,
    observed_at=excluded.observed_at
WHERE excluded.priority > priority
   OR (excluded.priority = priority AND excluded.observed_at >= observed_at)
"""


def collect(db, count):
    now = datetime.now(BEIJING)
    stamp = now.isoformat(timespec="microseconds")
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    issues = []
    try:
        closes = sources.market_closes(count, now)
    except Exception as exc:
        print(f"指数行情: {exc}", file=sys.stderr)
        closes = {}
    if len(closes) >= 2:
        # The extra preceding session supplies the baseline, including across holidays.
        dates = sorted(closes)[-(count + 1):]
        with db:
            db.executemany("""INSERT INTO sessions VALUES (?, ?, ?) ON CONFLICT(day)
                DO UPDATE SET prev_day=COALESCE(excluded.prev_day, sessions.prev_day),
                              close=CASE WHEN ? THEN excluded.close ELSE sessions.close END""",
                [(day, dates[i-1] if i else None, closes[day].close, closes[day].source == "sina")
                 for i, day in enumerate(dates)])
    else:
        issues.append("指数未返回足够的交易日，使用已存交易日补缺")
    days = sorted(row[0] for row in db.execute(
        "SELECT day FROM sessions ORDER BY day DESC LIMIT ?", (count + 1,)))
    if not days:
        raise RuntimeError("尚未获得沪深 300 交易日历")
    day_set = set(days)
    known = {(d, c, m) for d, c, m in db.execute(
        "SELECT day,code,metric FROM observations WHERE day BETWEEN ? AND ?", (days[0], days[-1]))}

    def ingest(source, records, priority=1):
        batch = []
        try:
            for day, code, metric, value in records:
                if day in day_set:
                    batch.append((day, code, metric, value, source, priority, stamp))
        except Exception as exc:
            issues.append(f"{source}: {exc}")
        with db:
            db.executemany(UPSERT, batch)
        known.update(row[:3] for row in batch)

    def required(codes, metric):
        # Always revisit recent dates for corrections, and retry old holes in the window.
        return [day for day in days if day >= days[max(0, len(days)-3)]
                or any((day, code, metric) not in known for code in codes)]

    for code in sources.FUNDS:
        ingest("新浪收盘快照", sources.latest_turnover(code))
        start = required([code], "turnover")[0]
        ingest("搜狐历史成交额", sources.historical_turnover(code, start, days[-1]), priority=2)
        start = required([code], "nav")[0]
        ingest("天天基金单位净值", sources.fund_nav(code, start, days[-1]))

    start = required(["159919"], "shares")[0]
    # The Shenzhen report limits each query to six months.
    sz_days = [day for day in days if day >= start]
    for offset in range(0, len(sz_days), 60):
        chunk = sz_days[offset:offset+60]
        ingest("深交所基金规模", sources.shenzhen_shares(chunk[0], chunk[-1]))
    sh_codes = [code for code in sources.FUNDS if code != "159919"]
    for day in reversed(required(sh_codes, "shares")):
        before = len(issues)
        ingest("上交所基金规模", sources.shanghai_shares(day))
        if len(issues) > before:
            break  # A failed connection should not be repeated for every historical day.

    for issue in issues:
        print(issue, file=sys.stderr)
    latest = days[-1]
    for metric in ("turnover", "shares", "nav"):
        covered = sum((latest, code, metric) in known for code in sources.FUNDS)
        print(f"{latest} {metric}: {covered}/4")
    return not issues


def main():
    parser = argparse.ArgumentParser(description="采集沪深300指数和四只ETF的盘后数据")
    parser.add_argument("--days", type=int, default=60, help="回查交易日数，默认60")
    storage = Path(os.environ.get("OPENWORKSPACE_STORAGE_ROOT") or DEFAULT_STORAGE)
    parser.add_argument("--db", type=Path, default=storage / "etf-flow.sqlite")
    args = parser.parse_args()
    if not 1 <= args.days <= 500:
        parser.error("--days 必须在 1 到 500 之间")
    args.db.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(args.db, timeout=15) as db:
        return 0 if collect(db, args.days) else 1


if __name__ == "__main__":
    sys.exit(main())
