"""Run from Trader: python -m tools.etf_flow.collect [--days N | --start DATE --end DATE]."""

import argparse
import os
import sqlite3
import sys
import tempfile
import time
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


# Conversion-day figures before conversion, from the issuers' results notices.
# Closing shares and NAV remain on the new basis for the next trading day.
CONVERSIONS = {
    # https://notice.10jqka.com.cn/api/pdf/79f8dc0e869a1716.pdf
    ("2022-08-01", "159845"): (6350222278, 0.7587),
    # https://www.sse.com.cn/disclosure/fund/announcement/c/new/2022-09-05/512100_20220905_1_UJdHwEYe.pdf
    ("2022-09-02", "512100"): (10207092000, 0.9910),
    # https://notice.10jqka.com.cn/api/pdf/57f0a3ca00001bd0.pdf
    ("2023-02-28", "159845"): (2265023910, 2.0800),
    # https://www.sse.com.cn/disclosure/fund/announcement/c/new/2024-09-23/510310_20240923_G18B.pdf
    ("2024-09-20", "510310"): (124750307415, 1.6003),
}
# The 512100 notice above confirms a full-day suspension until September 5.
SUSPENSIONS = {("2022-09-02", "512100")}


def announcements(days):
    for (day, code), (units, nav) in CONVERSIONS.items():
        if day in days:
            yield day, code, "split", 1
            yield day, code, "pre_split_shares", units
            yield day, code, "pre_split_nav", nav
    for day, code in SUSPENSIONS:
        if day in days:
            yield day, code, "turnover", 0


def backfill_turnover(code, days):
    # The provider may briefly return HTTP 503 for large historical queries.
    for attempt in range(3):
        try:
            values = {d: value for d, _, _, value in
                      sources.historical_turnover(code, days[0], days[-1])}
            expected = set(days)
            for day, fund in SUSPENSIONS:
                if fund == code and day in expected:
                    expected.remove(day)
                    if values.get(day) == 0:
                        del values[day]
            diff = set(values) ^ expected
            if diff:
                raise ValueError(f"{code} 成交日期与指数不一致：{sorted(diff)[:5]}")
            return values
        except (OSError, ValueError):
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def backfill(db, start, end, *, count=None):
    """Validate the entire date range before committing any history."""
    # Include the session before the first displayed day, even across long holidays.
    limit = count + 2 if count else (datetime.now(BEIJING).date() - start).days + 25
    closes = sources.market_closes(None, end, limit)
    dates = sorted(d for d in closes if d <= end.isoformat())
    if count:
        if len(dates) < count + 1:
            raise ValueError("指数交易日不足，未写入历史")
        start = date.fromisoformat(dates[-count])
    if not dates or dates[0] >= start.isoformat() or dates[-1] < start.isoformat():
        raise ValueError("指数行情未覆盖所选区间及前一交易日")
    days = [d for d in dates if d >= start.isoformat()]
    previous = dates[-len(days) - 1]
    shares = sources.historical_shares()
    stamp = datetime.now(BEIJING).isoformat(timespec="microseconds")
    records = []
    for code in sources.FUNDS:
        nav = sources.historical_nav(code)
        turnover = backfill_turnover(code, days)
        for day in [previous, *days]:
            if (day, code) not in shares or day not in nav:
                raise ValueError(f"{day} {code} 缺少份额或单位净值，未写入历史")
            # Exchange reports and the normal daily collector always take precedence.
            records.append((day, code, "shares", shares[day, code], "红利谷（交易所历史份额）", -1, stamp))
            value, split = nav[day]
            records.append((day, code, "nav", value, "天天基金历史单位净值", 0, stamp))
            if day == previous:
                continue
            records.append((day, code, "split", split, "天天基金历史单位净值", 0, stamp))
            if day in turnover:
                records.append((day, code, "turnover", turnover[day], "搜狐历史成交额", 2, stamp))
        print(f"{code} 已核对 {len(days)} 个交易日")

    records.extend((*record, "基金份额折算或合并结果公告", 3, stamp) for record in announcements(days))
    db.executescript(SCHEMA)
    with db:
        db.executemany("""INSERT INTO sessions VALUES (?, ?, ?) ON CONFLICT(day)
            DO UPDATE SET prev_day=excluded.prev_day""",
            [(day, prev, closes[day].close) for day, prev in zip(days, [previous, *days])])
        db.executemany(UPSERT, records)
        # Keep provisional Shenzhen observations queued for the daily recheck.
        pending = {row[0] for row in db.execute("""SELECT day FROM observations
            WHERE code LIKE '159%' AND metric='shares' AND priority=0 AND day BETWEEN ? AND ?""",
            (previous, days[-1]))}
        db.executemany("DELETE FROM pending_sessions WHERE day=?",
                       [(day,) for day, prev in zip(days, [previous, *days])
                        if day not in pending and prev not in pending])
    print(f"已回补 {days[0]} 至 {days[-1]}（首日前一交易日 {previous}）")
    return True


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
                if day in previous or (metric in ("shares", "nav") and day in share_days):
                    batch.append((day, code, metric, value, source, priority, stamp))
        except Exception as exc:
            errors.append(f"{source}: {exc}")
        with db:
            db.executemany(UPSERT, batch)
        known.update(row[:3] for row in batch)

    def has_fields(day, codes, fields):
        return all((day, code, field) in known for code in codes for field in fields)

    def required(codes, metric):
        candidates = share_days if metric in ("shares", "nav") else days
        return [day for day in candidates
                if (day in previous and day >= start) or not has_fields(day, codes, (metric,))
                or (metric == "nav" and day in previous and not has_fields(day, codes, ("split",)))]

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

    ingest("基金份额折算或合并结果公告", announcements(days), priority=3)
    for code in sources.FUNDS:
        ingest("新浪收盘快照", sources.latest_turnover(code))
        for first, last in ranges(required([code], "turnover")):
            ingest("搜狐历史成交额", sources.historical_turnover(code, first, last), priority=2)
        for first, last in ranges(required([code], "nav")):
            ingest("天天基金单位净值", sources.fund_nav(code, first, last))

    def provisional_shenzhen_days(code):
        return {row[0] for row in db.execute("""SELECT day FROM observations
            WHERE code=? AND metric='shares' AND priority=0 AND day BETWEEN ? AND ?""",
            (code, share_days[0], days[-1]))}

    # Retry each Shenzhen fund separately. Only request its own missing or provisional
    # dates from the mirror, using one shared download for all three funds.
    today = now.date().isoformat()
    fallback, sz_errors = {}, []
    for code in sources.SHENZHEN:
        needed = set(required([code], "shares")) | provisional_shenzhen_days(code)
        errors = []
        for first, last in ranges(sorted(needed)):
            ingest("深交所基金规模", sources.shenzhen_shares(code, first, last), errors=errors)
            if errors:
                break
        sz_errors.extend(f"{code} {err}" for err in errors)
        missing = {day for day in needed if (day, code, "shares") not in known}
        retry = provisional_shenzhen_days(code)
        if retry or (missing and (errors or min(missing) < today)):
            fallback[code] = missing | retry
    backup_errors = []
    if fallback:
        ingest("ETF Tracker（万份精度）", sources.tracker_shenzhen_shares(fallback),
               priority=0, errors=backup_errors)
    provisional = set()
    for code in sources.SHENZHEN:
        retry = provisional_shenzhen_days(code)
        provisional.update(retry)
        if retry:
            print(f"{code} 有 {len(retry)} 个交易日采用备用份额（精确到万份），下次重查深交所。")
    if sz_errors or backup_errors:
        errors = sz_errors + backup_errors
        unresolved = {day for code, required_days in fallback.items() for day in required_days
                      if (day, code, "shares") not in known}
        if any(day < today for day in unresolved) or (unresolved and backup_errors):
            issues.extend(errors)
        else:
            for error in errors:
                print(f"提示：{error}", file=sys.stderr)
    for day in reversed(required(sources.SHANGHAI, "shares")):
        before = len(issues)
        ingest("上交所基金规模", sources.shanghai_shares(day))
        if len(issues) > before:
            break  # A failed connection should not be repeated for every historical day.

    complete = [day for day in days
                if has_fields(day, sources.FUNDS, ("shares", "nav", "split", "turnover"))
                and day not in provisional and previous[day] not in provisional
                and (not previous[day] or has_fields(previous[day], sources.FUNDS, ("shares", "nav")))]
    with db:
        db.executemany("DELETE FROM pending_sessions WHERE day=?", [(day,) for day in complete])
    for issue in issues:
        print(issue, file=sys.stderr)
    latest = days[-1]
    size = len(sources.FUNDS)
    for metric in ("turnover", "shares", "nav"):
        covered = sum((latest, code, metric) in known for code in sources.FUNDS)
        status = f"{latest} {metric}: {covered}/{size}"
        if covered < size:
            params = ",".join("?" for _ in sources.FUNDS)
            last_full = db.execute(f"""SELECT o.day FROM observations o JOIN sessions s ON s.day=o.day
                WHERE o.metric=? AND o.day<=? AND o.code IN ({params})
                GROUP BY o.day HAVING COUNT(*)=? ORDER BY o.day DESC LIMIT 1""",
                (metric, latest, *sources.FUNDS, size)).fetchone()
            history = f"最近全部齐全：{last_full[0]}" if last_full else "库中暂无全部齐全的交易日"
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
    parser = argparse.ArgumentParser(description="采集沪深300指数和十只ETF的盘后数据")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--days", type=int, help="手动回补最近 N 个交易日；默认空库取近 30 个自然日，已有数据按最新交易日增量更新")
    action.add_argument("--start", type=date.fromisoformat, help="按起始日期批量回补历史（YYYY-MM-DD）")
    parser.add_argument("--end", type=date.fromisoformat, help="批量回补的截止日期，默认至最近已收盘交易日")
    action.add_argument("--export-only", action="store_true", help="将现有 ETF 数据导出到 Website 仓库，不联网采集")
    parser.add_argument("--db", type=Path, help="使用独立数据库，采集时跳过 Git 快照同步")
    args = parser.parse_args()
    now = datetime.now(BEIJING)
    closed = now.date() if now.hour >= 15 else now.date() - timedelta(days=1)
    end = args.end or closed
    if args.days is not None and args.days < 1:
        parser.error("--days 必须为正数")
    if args.end and not args.start:
        parser.error("--end 需与 --start 一起使用")
    if args.start and not args.start <= end <= closed:
        parser.error("请检查起止日期，仅支持已收盘的日期")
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
        if args.start or (args.days and args.days > 500):
            success = backfill(db, args.start, end, count=args.days)
        else:
            success = collect(db, args.days)
        if success and os.name == "nt" and args.db is None:
            export_snapshot(db, snapshot)
        return 0 if success else 1


if __name__ == "__main__":
    sys.exit(main())
