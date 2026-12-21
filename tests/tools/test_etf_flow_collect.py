import json
import sqlite3
import sys
from contextlib import closing
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from tools.etf_flow import collect, sources


def test_collector_prefers_configured_then_local_then_existing_legacy_database(tmp_path, monkeypatch):
    monkeypatch.setattr(collect, "WEBSITE", tmp_path)
    monkeypatch.delenv("OPENWORKSPACE_STORAGE_ROOT", raising=False)
    local = tmp_path / "modules/tools/content/etf-flow/storage/etf-flow.sqlite"
    legacy = tmp_path / "storage/etf-flow.sqlite"
    assert collect.default_database() == local
    legacy.parent.mkdir()
    legacy.touch()
    assert collect.default_database() == legacy
    local.parent.mkdir(parents=True)
    local.touch()
    assert collect.default_database() == local
    monkeypatch.setenv("OPENWORKSPACE_STORAGE_ROOT", str(tmp_path / "external"))
    assert collect.default_database() == tmp_path / "external/etf-flow.sqlite"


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
        for code in sources.SHANGHAI:
            yield from records(code, day, day, ["shares"])

    monkeypatch.setattr(sources, "market_closes", quotes)
    monkeypatch.setattr(sources, "latest_turnover", lambda code: [])
    monkeypatch.setattr(sources, "historical_turnover", lambda c, a, b: records(c, a, b, ["turnover"]))
    monkeypatch.setattr(sources, "fund_nav", lambda c, a, b: records(c, a, b, ["nav", "split"]))
    monkeypatch.setattr(sources, "shenzhen_shares", lambda code, a, b: records(code, a, b, ["shares"]))
    monkeypatch.setattr(sources, "tracker_shenzhen_shares", lambda days: [])
    monkeypatch.setattr(sources, "shanghai_shares", shanghai)
    return calls, unavailable


def run(db, day, hour=16, count=None):
    now = datetime.fromisoformat(f"{day}T{hour:02}:00:00+08:00")
    assert collect.collect(db, count, now=now)


def test_export_captures_wal_and_merge_respects_server_data(tmp_path, monkeypatch, market):
    monkeypatch.setattr(collect, "WEBSITE", tmp_path)
    monkeypatch.delenv("OPENWORKSPACE_STORAGE_ROOT", raising=False)
    path = collect.default_database()
    path.parent.mkdir(parents=True)
    snapshot = path.with_name("etf-flow.snapshot.sqlite")
    with closing(sqlite3.connect(path)) as local:
        run(local, "2026-12-18", count=2)
        with local:
            local.execute("UPDATE observations SET value=950 WHERE code='159919' AND metric='shares'")
        monkeypatch.setattr(sys, "argv", ["collect.py", "--export-only"])
        assert collect.main() == 0
    original = snapshot.read_bytes()
    with closing(sqlite3.connect(snapshot)) as shared:
        assert shared.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert shared.execute("PRAGMA quick_check").fetchone() == ("ok",)

    with closing(sqlite3.connect(":memory:")) as server:
        run(server, "2026-12-21", count=1)
        with server:
            server.execute("UPDATE observations SET priority=0 WHERE code='159919' AND day='2026-12-18'")
        collect.merge_snapshot(server, snapshot)
        collect.merge_snapshot(server, snapshot)
        assert server.execute("SELECT COUNT(*) FROM sessions").fetchone() == (3,)
        assert server.execute("""SELECT day,value,priority FROM observations
            WHERE code='159919' AND metric='shares' ORDER BY day""").fetchall() == [
            ("2026-12-16", 950, 1), ("2026-12-17", 950, 1), ("2026-12-18", 950, 1), ("2026-12-21", 900, 1)]
        assert server.execute("""SELECT observed_at FROM observations
            WHERE code='510300' AND metric='shares' AND day='2026-12-18'""").fetchone()[0].startswith("2026-12-21")
    assert snapshot.read_bytes() == original


def test_empty_database_uses_30_calendar_days_and_baseline_assets(market):
    db = sqlite3.connect(":memory:")
    run(db, "2026-12-18")
    stored = db.execute("SELECT day,prev_day FROM sessions ORDER BY day").fetchall()
    assert [day for day, _ in stored] == trading_days(date(2026, 11, 19), date(2026, 12, 18))
    assert stored[0][1] == "2026-11-18"
    assert db.execute("SELECT metric,count(*) FROM observations WHERE day < ? GROUP BY metric",
                      (stored[0][0],)).fetchall() == [("nav", 10), ("shares", 10)]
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


def test_shenzhen_reset_backfills_history_and_reconciles_after_recovery(market, monkeypatch, capsys):
    db = sqlite3.connect(":memory:")
    official = sources.shenzhen_shares
    calls = []

    def reset(code, start, end):
        if code != "159919":
            yield from official(code, start, end)
            return
        # The first page was received before the connection reset.
        yield start, "159919", "shares", 901
        raise ConnectionResetError("reset by peer")

    def backup(needed):
        calls.append(needed)
        for day in needed["159919"]:
            if day < "2026-12-18":
                yield day, "159919", "shares", 10000

    monkeypatch.setattr(sources, "shenzhen_shares", reset)
    monkeypatch.setattr(sources, "tracker_shenzhen_shares", backup)
    run(db, "2026-12-18", count=3)
    log = capsys.readouterr()
    assert "reset by peer" in log.err and "最近全部齐全：2026-12-17" in log.out
    assert calls == [{"159919": {"2026-12-16", "2026-12-17", "2026-12-18"}}]
    shares = """SELECT day,value,priority FROM observations
        WHERE code='159919' AND metric='shares' ORDER BY day"""
    assert db.execute(shares).fetchall() == [
        ("2026-12-15", 901, 1), ("2026-12-16", 10000, 0), ("2026-12-17", 10000, 0)]

    monkeypatch.setattr(sources, "shenzhen_shares", official)
    run(db, "2026-12-21")
    assert ("2026-12-17", 900, 1) in db.execute(shares).fetchall()
    assert not db.execute("SELECT day FROM observations WHERE priority=0").fetchall()
    assert not db.execute("SELECT day FROM pending_sessions").fetchall()
    assert len(calls) == 1


def test_shenzhen_outage_keeps_unfilled_history_pending(market, monkeypatch):
    def offline(*args):
        yield from ()
        raise ConnectionResetError("reset")

    db = sqlite3.connect(":memory:")
    for source in ("shenzhen_shares", "tracker_shenzhen_shares"):
        monkeypatch.setattr(sources, source, offline)
    assert not collect.collect(db, 2, now=datetime.fromisoformat("2026-12-18T16:00:00+08:00"))
    assert db.execute("SELECT count(*) FROM pending_sessions").fetchone() == (2,)
    assert not db.execute("SELECT day FROM observations WHERE code='159919' AND metric='shares'").fetchall()


def test_tracker_reads_only_requested_dated_shares(monkeypatch):
    snapshot = {"dates": ["2026-12-15", "2026-12-16", "2026-12-17"],
                "series": {"159919": {"shares": [197, None, 213.3832]},
                           "159845": {"shares": [1, 2, 3]}, "159915": {"shares": [4, 5, 6]}}}

    def response(*args, **kwargs):
        return SimpleNamespace(raise_for_status=lambda: None, content=(
            '<script type="application/json" id="data-json">' + json.dumps(snapshot) + '</script>').encode())

    monkeypatch.setattr(sources.requests, "get", response)
    dates = {"159919": {"2026-12-16", "2026-12-17", "2026-12-18"},
             "159845": {"2026-12-16"}, "159915": {"2026-12-15"}}
    assert list(sources.tracker_shenzhen_shares(dates)) == [
        ("2026-12-17", "159919", "shares", 21338320000),
        ("2026-12-16", "159845", "shares", 200000000),
        ("2026-12-15", "159915", "shares", 400000000)]
    snapshot["dates"].pop()
    with pytest.raises(ValueError, match="份额序列"):
        list(sources.tracker_shenzhen_shares(dates))


def test_bulk_sources_keep_raw_shares_and_use_beijing_unit_nav_dates(monkeypatch):
    event = {"x": int(datetime.fromisoformat("2024-09-20T00:00:00+08:00").timestamp() * 1000),
             "y": 3.2021, "unitMoney": "拆分：每份基金份额折算份"}
    rows = [{"code": "510310", "date": "2024-09-20", "shares": 62347243999.99999},
            {"code": "510050", "date": "2024-09-20", "shares": 100},
            {"code": "510180", "date": "2024-09-20", "shares": 99}]
    response = SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"rows": rows},
                               content=("var Data_netWorthTrend = " + json.dumps([event]) + ";").encode())
    monkeypatch.setattr(sources.requests, "get", lambda *args, **kwargs: response)
    assert sources.historical_nav("510310") == {"2024-09-20": (3.2021, 1)}
    assert sources.historical_shares() == {("2024-09-20", "510310"): 62347244000,
                                           ("2024-09-20", "510050"): 100}
    assert not sources.is_split("分红：每10份派现金元")
    rows.append(rows[0])
    with pytest.raises(ValueError, match="重复"):
        sources.historical_shares()


def test_historical_range_validates_before_writing_and_keeps_primary_sources(market, monkeypatch):
    start, end = date(2024, 9, 20), date(2024, 9, 23)
    days = ["2024-09-19", "2024-09-20", "2024-09-23"]
    shares = {(d, c): 123 for d in days for c in sources.FUNDS}
    monkeypatch.setattr(sources, "historical_shares", lambda: shares)
    monkeypatch.setattr(sources, "historical_nav", lambda code: {day: (4, 0) for day in days})
    db = sqlite3.connect(":memory:")
    db.executescript(collect.SCHEMA)
    db.execute("INSERT INTO sessions VALUES ('2024-09-20', NULL, 4200)")
    db.execute("INSERT INTO observations VALUES ('2024-09-20','510300','shares',777,'exchange',1,'2024')")
    db.execute("INSERT INTO pending_sessions VALUES ('2024-09-20')")
    db.commit()
    del shares[days[0], "159919"]
    with pytest.raises(ValueError, match="159919"):
        collect.backfill(db, start, end)
    assert db.execute("SELECT COUNT(*) FROM observations").fetchone() == (1,)
    assert db.execute("SELECT COUNT(*) FROM pending_sessions").fetchone() == (1,)
    shares[days[0], "159919"] = 45
    for _ in range(2):
        assert collect.backfill(db, start, end)
    assert db.execute("SELECT * FROM sessions ORDER BY day").fetchall() == [
        (days[1], days[0], 4200), (days[2], days[1], 4000)]
    assert db.execute("SELECT COUNT(*) FROM observations").fetchone() == (102,)
    assert db.execute("SELECT value FROM observations WHERE source='exchange'").fetchone() == (777,)
    assert db.execute("SELECT COUNT(*) FROM pending_sessions").fetchone() == (0,)
    records = dict(db.execute("SELECT metric,value FROM observations WHERE day=? AND code='510310'", (days[1],)))
    assert records["split"] == 1
    assert records["pre_split_shares"] == 124750307415
    assert records["pre_split_nav"] == 1.6003


def test_long_backfill_requires_complete_turnover(market, monkeypatch):
    monkeypatch.setattr(collect.time, "sleep", lambda _: None)
    market[1].add(("2024-09-20", "510300", "turnover"))
    with pytest.raises(ValueError, match="2024-09-20"):
        collect.backfill_turnover("510300", ["2024-09-20", "2024-09-23"])


def test_conversion_and_confirmed_suspension(market, monkeypatch):
    days = ["2022-09-01", "2022-09-02", "2022-09-05"]
    market[1].add((days[1], "512100", "turnover"))
    monkeypatch.setattr(sources, "historical_shares", lambda: {(d, c): 123 for d in days for c in sources.FUNDS})
    monkeypatch.setattr(sources, "historical_nav", lambda code: {day: (4, 0) for day in days})
    db = sqlite3.connect(":memory:")
    collect.backfill(db, date(2022, 9, 2), date(2022, 9, 5))
    row = dict(db.execute("SELECT metric,value FROM observations WHERE day='2022-09-02' AND code='512100'"))
    assert row["split"] == 1 and row["turnover"] == 0
    assert (row["pre_split_shares"], row["pre_split_nav"]) == (10207092000, 0.991)
    assert db.execute("SELECT count(*) FROM observations WHERE metric='turnover' AND value=0").fetchone() == (1,)


def test_new_shenzhen_funds_share_one_fallback_then_recover(market, monkeypatch):
    db = sqlite3.connect(":memory:")
    missing = market[1]
    missing.update([("2026-12-16", "159915", "shares"), ("2026-12-17", "159845", "shares")])
    requests = []

    def backup(needed):
        requests.append(needed)
        for code, days in needed.items():
            for day in days:
                yield day, code, "shares", 123

    monkeypatch.setattr(sources, "tracker_shenzhen_shares", backup)
    run(db, "2026-12-18", count=3)
    assert requests == [{"159915": {"2026-12-16"}, "159845": {"2026-12-17"}}]
    assert db.execute("SELECT count(*) FROM pending_sessions").fetchone() == (3,)
    missing.clear()
    run(db, "2026-12-21")
    assert not db.execute("SELECT day FROM pending_sessions").fetchall()
    assert not db.execute("SELECT day FROM observations WHERE priority=0").fetchall()
    assert len(requests) == 1
