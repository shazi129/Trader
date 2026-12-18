import sqlite3
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from tools.etf_flow import collect, sources


def trading_days(start, end):
    days = (start + timedelta(days=i) for i in range((end - start).days + 1))
    return [day.isoformat() for day in days if day.weekday() < 5]


@pytest.fixture
def market(monkeypatch):
    calls = []
    unavailable = set()

    def quotes(start, end, limit):
        calls.append(("index", start, end.isoformat()))
        first = date.fromisoformat(start) if start else end - timedelta(days=90)
        return {day: SimpleNamespace(close=4000, source="sina")
                for day in trading_days(first, end)[-limit:]}

    def records(code, start, end, fields):
        calls.append((code, fields[0], start, end))
        for day in trading_days(date.fromisoformat(start), date.fromisoformat(end)):
            for field in fields:
                if (day, code, field) not in unavailable:
                    yield day, code, field, {"shares": 900, "turnover": 1000, "nav": 4, "split": 0}[field]

    def shanghai(day):
        for code in sources.FUNDS:
            if code != "159919":
                yield from records(code, day, day, ["shares"])

    monkeypatch.setattr(sources, "market_closes", quotes)
    monkeypatch.setattr(sources, "latest_turnover", lambda code: [])
    monkeypatch.setattr(sources, "historical_turnover", lambda c, a, b: records(c, a, b, ["turnover"]))
    monkeypatch.setattr(sources, "fund_nav", lambda c, a, b: records(c, a, b, ["nav", "split"]))
    monkeypatch.setattr(sources, "shenzhen_shares", lambda a, b: records("159919", a, b, ["shares"]))
    monkeypatch.setattr(sources, "shanghai_shares", shanghai)
    return calls, unavailable


def run(db, day, hour=16, count=None):
    now = datetime.fromisoformat(f"{day}T{hour:02}:00:00+08:00")
    assert collect.collect(db, count, now=now)


def test_empty_database_uses_30_calendar_days_and_only_baseline_shares(market):
    db = sqlite3.connect(":memory:")
    run(db, "2026-12-18")
    stored = db.execute("SELECT day,prev_day FROM sessions ORDER BY day").fetchall()
    assert [day for day, _ in stored] == trading_days(date(2026, 11, 19), date(2026, 12, 18))
    assert stored[0][1] == "2026-11-18"
    assert db.execute("SELECT DISTINCT metric FROM observations WHERE day < ?", (stored[0][0],)).fetchall() == [("shares",)]
    assert not db.execute("SELECT * FROM pending_sessions").fetchall()


def test_incremental_includes_latest_and_retries_only_unfinished_history(market):
    calls, missing = market
    db = sqlite3.connect(":memory:")
    missing.add(("2026-12-10", "159919", "shares"))
    run(db, "2026-12-18")
    missing.clear()
    calls.clear()
    run(db, "2026-12-21", hour=7)
    assert calls[0] == ("index", "2026-12-18", "2026-12-20")
    assert ("159919", "shares", "2026-12-10", "2026-12-10") in calls
    assert ("159919", "shares", "2026-12-18", "2026-12-18") in calls
    assert not db.execute("SELECT * FROM pending_sessions").fetchall()
    calls.clear()
    run(db, "2026-12-21")
    assert calls[0] == ("index", "2026-12-18", "2026-12-21")
    assert all(item[2] >= "2026-12-18" for item in calls[1:])
    assert db.execute("SELECT prev_day FROM sessions WHERE day='2026-12-21'").fetchone() == ("2026-12-18",)
    size = db.execute("SELECT count(*) FROM observations").fetchone()
    calls.clear()
    run(db, "2026-12-21")
    assert calls[0] == ("index", "2026-12-21", "2026-12-21")
    assert db.execute("SELECT count(*) FROM observations").fetchone() == size


def test_explicit_day_count_backfills_and_long_gap_is_chunked(market):
    db = sqlite3.connect(":memory:")
    run(db, "2025-01-10", count=2)
    assert db.execute("SELECT MIN(day),MAX(day) FROM sessions").fetchone() == ("2025-01-09", "2025-01-10")
    calls, _ = market
    calls.clear()
    run(db, "2026-12-18")
    spans = [row for row in calls if row[0] == "index"]
    assert len(spans) == 2
    assert spans[0][1] == "2025-01-10" and spans[-1][-1] == "2026-12-18"
    assert db.execute("SELECT count(*) FROM sessions").fetchone()[0] == len(trading_days(date(2025, 1, 9), date(2026, 12, 18)))
