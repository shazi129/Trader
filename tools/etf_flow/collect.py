"""Run from Trader: python -m tools.etf_flow.collect [--days N | --start DATE --end DATE]."""

import argparse
import os
import sqlite3
import sys
import time
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

if __package__:
    from . import sources, storage
else:
    # Direct invocation from WorkSpace, alongside the existing -m entry point.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from tools.etf_flow import sources, storage


BEIJING = timezone(timedelta(hours=8))
TRADER = Path(__file__).resolve().parents[2]
SCHEMA = storage.SCHEMA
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
            records.append((day, code, "shares", shares[day, code], storage.HONGLIGU, storage.HONGLIGU_PRIORITY, stamp))
            value, split = nav[day]
            records.append((day, code, "nav", value, "天天基金历史单位净值", 0, stamp))
            if day == previous:
                continue
            records.append((day, code, "split", split, "天天基金历史单位净值", 0, stamp))
            if day in turnover:
                records.append((day, code, "turnover", turnover[day], "搜狐历史成交额", 2, stamp))
        print(f"{code} 已核对 {len(days)} 个交易日")

    records.extend((*record, "基金份额折算或合并结果公告", 3, stamp) for record in announcements(days))
    storage.prepare(db)
    with db:
        db.executemany("""INSERT INTO sessions VALUES (?, ?, ?) ON CONFLICT(day)
            DO UPDATE SET prev_day=excluded.prev_day""",
            [(day, prev, closes[day].close) for day, prev in zip(days, [previous, *days])])
        db.executemany(UPSERT, records)
        # Keep provisional Shenzhen observations queued for the daily recheck.
        pending = {row[0] for row in db.execute("""SELECT day FROM all_observations
            WHERE metric='shares' AND source=? AND day BETWEEN ? AND ?""",
            (storage.TRACKER, previous, days[-1]))}
        db.executemany("DELETE FROM pending_sessions WHERE day=?",
                       [(day,) for day, prev in zip(days, [previous, *days])
                        if day not in pending and prev not in pending])
    print(f"已回补 {days[0]} 至 {days[-1]}（首日前一交易日 {previous}）")
    return True


def sync_sessions(db, now, count, issues):
    today = now.date()
    end = today if now.hour >= 15 else today - timedelta(days=1)
    end_day = end.isoformat()
    latest = db.execute("SELECT MAX(day) FROM all_sessions WHERE day <= ?", (end_day,)).fetchone()[0]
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
            start = db.execute("""SELECT MIN(day) FROM (SELECT day FROM all_sessions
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
            SELECT day FROM all_sessions WHERE day BETWEEN ? AND ?""", (start, end_day))
    previous = dict(db.execute("""SELECT s.day,s.prev_day FROM pending_sessions p
        JOIN all_sessions s ON s.day=p.day WHERE s.day <= ? ORDER BY s.day""", (end_day,)))
    if not previous:
        raise RuntimeError("尚未获得区间内的沪深 300 交易日历。" + " ".join(issues))
    print(f"采集区间 {start} 至 {end_day}（北京时间）")
    return start, previous


def collect_shares(db, share_days, ranges, stamp, known, today, issues):
    """Fill only missing shares and upgrade the local rounded estimates."""
    needed = {(day, code) for day in share_days for code in sources.FUNDS
              if (day, code, "shares") not in known}
    needed.update((day, code) for day, code in db.execute("""
        SELECT day,code FROM all_observations
        WHERE metric='shares' AND source=? AND day BETWEEN ? AND ?""",
        (storage.TRACKER, share_days[0], share_days[-1]))
        if day in share_days and code in sources.FUNDS)
    errors = []

    def fetch(source, priority, requested, provider, *args):
        batch = []
        try:
            for day, code, metric, value in provider(*args):
                if metric == "shares" and (day, code) in requested:
                    batch.append((day, code, metric, value, source, priority, stamp))
        except Exception as exc:
            # Preserve any complete pages received before a connection failure.
            dates = sorted(d for d, _ in requested)
            codes = ",".join(sorted({c for _, c in requested}))
            errors.append(f"{source} {codes} {dates[0]} 至 {dates[-1]}: {exc}")
        with db:
            db.executemany(UPSERT, batch)
        known.update(row[:3] for row in batch)
        needed.difference_update(row[:2] for row in batch)
        return len(batch)

    for code in sources.SHENZHEN:
        missing = sorted(day for day, fund in needed if fund == code)
        for first, last in reversed(list(ranges(missing))):
            requested = {(day, code) for day in missing if first <= day <= last}
            before = len(errors)
            fetch("深交所基金规模", 1, requested, sources.shenzhen_shares, code, first, last)
            if len(errors) > before:
                break
    for day in sorted({d for d, c in needed if c in sources.SHANGHAI}, reverse=True):
        requested = {(day, c) for c in sources.SHANGHAI if (day, c) in needed}
        before = len(errors)
        fetch("上交所基金规模", 1, requested, sources.shanghai_shares, day)
        if len(errors) > before:
            break

    if needed:
        requested = needed.copy()
        filled = fetch(storage.HONGLIGU, storage.HONGLIGU_PRIORITY, requested,
                       sources.hongligu_shares, requested)
        if filled:
            print(f"红利谷已补齐 {filled} 条交易所份额。")

    # Keep the existing Shenzhen-only mirror as the last, provisional fallback.
    fallback = {}
    for day, code in needed:
        if code in sources.SHENZHEN and (day, code, "shares") not in known:
            fallback.setdefault(code, set()).add(day)
    provisional = {day for day, code in needed if (day, code, "shares") in known}
    if fallback:
        requested = {(d, c) for c, dates in fallback.items() for d in dates}
        fetch(storage.TRACKER, storage.TRACKER_PRIORITY, requested, sources.tracker_shenzhen_shares, fallback)
        provisional.update(day for day, code in requested if (day, code, "shares") in known)
    if provisional:
        print(f"{len(provisional)} 个交易日含万份精度的临时份额，下次采集继续复核。")
    if any(day < today and (day, code, "shares") not in known for day, code in needed):
        issues.extend(errors)
    else:
        for error in errors:
            print(f"提示：{error}", file=sys.stderr)
    return provisional


def collect(db, count=None, *, now=None):
    now = datetime.now(BEIJING) if now is None else now.astimezone(BEIJING)
    stamp = now.isoformat(timespec="microseconds")
    db.execute("PRAGMA main.journal_mode=WAL")
    storage.prepare(db)
    issues = []
    start, previous = sync_sessions(db, now, count, issues)
    days = list(previous)
    share_days = sorted(set(days) | {day for day in previous.values() if day})
    known = {(d, c, m) for d, c, m in db.execute(
        "SELECT day,code,metric FROM all_observations WHERE day BETWEEN ? AND ?", (share_days[0], days[-1]))}

    def ingest(source, records, priority=1):
        batch = []
        try:
            for day, code, metric, value in records:
                if day in previous or (metric == "nav" and day in share_days):
                    batch.append((day, code, metric, value, source, priority, stamp))
        except Exception as exc:
            issues.append(f"{source}: {exc}")
        with db:
            db.executemany(UPSERT, batch)
        known.update(row[:3] for row in batch)

    def has_fields(day, codes, fields):
        return all((day, code, field) in known for code in codes for field in fields)

    def required(codes, metric):
        candidates = share_days if metric == "nav" else days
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

    provisional = collect_shares(db, share_days, ranges, stamp, known, now.date().isoformat(), issues)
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
            last_full = db.execute(f"""SELECT o.day FROM all_observations o JOIN all_sessions s ON s.day=o.day
                WHERE o.metric=? AND o.day<=? AND o.code IN ({params})
                GROUP BY o.day HAVING COUNT(*)=? ORDER BY o.day DESC LIMIT 1""",
                (metric, latest, *sources.FUNDS, size)).fetchone()
            history = f"最近全部齐全：{last_full[0]}" if last_full else "库中暂无全部齐全的交易日"
            status += f"（待补采，{history}）"
        print(status)
    return not issues


def default_database():
    return storage.cache_path(TRADER)


def main():
    parser = argparse.ArgumentParser(description="采集沪深300指数和十只ETF的盘后数据")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--days", type=int, help="手动回补最近 N 个交易日；默认空库取近 30 个自然日，已有数据按最新交易日增量更新")
    action.add_argument("--start", type=date.fromisoformat, help="按起始日期批量回补历史（YYYY-MM-DD）")
    parser.add_argument("--end", type=date.fromisoformat, help="批量回补的截止日期，默认至最近已收盘交易日")
    action.add_argument("--migrate-only", action="store_true", help="迁移旧运行库并清理已同步数据，不联网")
    parser.add_argument("--db", type=Path, help="独立测试库，跳过基础库与自动上传")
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

    def run(db):
        if args.start or (args.days and args.days > 500):
            return backfill(db, args.start, end, count=args.days)
        return collect(db, args.days)

    if args.db is not None:
        if args.migrate_only or args.db.resolve() in {(TRADER / storage.BASE).resolve(), default_database().resolve()}:
            parser.error("--db 仅供独立数据库使用")
        args.db.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(args.db, timeout=15)) as db:
            return 0 if run(db) else 1

    with storage.workspace_lock(TRADER):
        with storage.local_store(TRADER) as db:
            if args.migrate_only:
                return 0
            success = run(db)
        if os.environ.get("ETF_FLOW_AUTO_PUSH", "1") == "1" and (TRADER / storage.BASE).is_file():
            from tools.etf_flow.merge_upload import publish
            if publish(TRADER, threshold=int(os.environ.get("ETF_FLOW_MERGE_DAYS", "60"))):
                return 1
    return 0 if success else 1


if __name__ == "__main__":
    sys.exit(main())
