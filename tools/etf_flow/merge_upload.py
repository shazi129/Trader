"""Validate ETF changes and publish only the base SQLite file to Trader/master."""

import argparse
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.etf_flow import sources, storage
from tools.etf_flow.collect import BEIJING, TRADER


def valid_day(day):
    try:
        parsed = date.fromisoformat(day)
        return parsed.isoformat() == day and parsed.weekday() < 5 and parsed <= datetime.now(BEIJING).date()
    except (TypeError, ValueError):
        return False


def positive(value):
    return isinstance(value, (float, int)) and math.isfinite(value) and value > 0


def valid_observation(row):
    day, code, metric, value, source, priority, stamp = row
    if not valid_day(day) or code not in sources.FUNDS or not isinstance(source, str) or not source.strip():
        return False
    if not isinstance(priority, int) or priority not in range(-1, 4):
        return False
    try:
        datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return False
    if metric == "split":
        return value in (0, 1)
    if metric == "turnover":
        return value == 0 or positive(value)
    if metric in ("shares", "pre_split_shares"):
        return positive(value) and value <= 2**53 - 1 and value == int(value)
    return metric in ("nav", "pre_split_nav") and positive(value)


def check_database(db):
    if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise ValueError("SQLite 完整性检查未通过")
    columns = {
        "sessions": ["day", "prev_day", "close"],
        "observations": ["day", "code", "metric", "value", "source", "priority", "observed_at"],
        "pending_sessions": ["day"],
    }
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if tables != columns.keys() or any(
        [row[1] for row in db.execute(f"PRAGMA table_info({table})")] != names
        for table, names in columns.items()
    ):
        raise ValueError("ETF 库表结构不匹配")


def merge_into(base, cache):
    """Apply validated local values to a disposable copy, never to the live Git file."""
    check_database(base)
    check_database(cache)
    pending = {row[0] for row in cache.execute("SELECT day FROM pending_sessions")}
    existing = {day: (prev, close) for day, prev, close in base.execute("SELECT * FROM sessions")}
    updates = {}
    changes = defaultdict(dict)
    skipped = []

    def reject(reason):
        skipped.append(reason)
        print("保留在增量库：" + reason, file=sys.stderr)

    for day, prev, close in cache.execute("SELECT * FROM sessions"):
        if not valid_day(day):
            reject(f"{day} 交易日期无效")
            continue
        updates[day] = (prev, close)
    calendar = {**existing, **updates}
    preceding = {prev for prev, _ in calendar.values()}
    for row in cache.execute("SELECT * FROM observations"):
        day, code, metric = row[:3]
        if metric == "shares" and row[4] == storage.TRACKER:
            if day not in pending:
                reject(f"{day} {code} 备用份额待复核")
            continue
        if valid_observation(row):
            if metric == "shares" and row[4] == storage.HONGLIGU and base.execute(
                "SELECT 1 FROM observations WHERE day=? AND code=? AND metric='shares' AND priority>?",
                (day, code, row[5]),
            ).fetchone():
                continue
            changes[day][code, metric] = row
        else:
            reject(f"{day} {code} {metric} 数值或元数据无效")

    # A valid change wins over the remote value, irrespective of which Git
    # checkout originally collected it. Never replace an entire day's rows.
    def write(rows):
        base.executemany("""INSERT INTO observations VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(day,code,metric) DO UPDATE SET value=excluded.value,
            source=excluded.source, priority=excluded.priority, observed_at=excluded.observed_at
            WHERE value<>excluded.value OR source<>excluded.source OR priority<>excluded.priority""", rows)

    def values(day):
        fields = {(r[1], r[2]): r for r in base.execute("SELECT * FROM observations WHERE day=?", (day,))}
        fields.update(changes.get(day, {}))
        return fields

    def complete(fields):
        for code in sources.FUNDS:
            if not all((code, key) in fields for key in ("shares", "nav", "turnover", "split")):
                return False
            if fields[code, "split"][3] and not all((code, k) in fields for k in ("pre_split_shares", "pre_split_nav")):
                return False
        return True

    before = base.total_changes
    accepted_days = 0
    with base:
        for day in sorted(set(updates) | set(changes)):
            if day in pending:
                print(f"{day} 仍待补采，保留在增量库")
                continue
            if day not in existing and day not in updates:
                # A history range may include the prior day's shares and NAV only.
                if day not in preceding:
                    reject(f"{day} 缺少交易日")
                elif any(prev == day for prev, _ in existing.values()):
                    write(r for (_, key), r in changes[day].items() if key in ("shares", "nav"))
                continue
            prev, close = updates.get(day, existing.get(day))
            known_prev = existing.get(day, (None,))[0]
            if prev is None:
                prev = known_prev
            earlier = max((d for d in existing if d < day), default=None)
            if (not valid_day(day) or not positive(close) or
                    (prev is not None and (not valid_day(prev) or prev >= day)) or
                    (day in existing and prev != known_prev and prev != earlier)):
                reject(f"{day} 收盘点位或前一交易日无效")
                if day not in existing:
                    continue
                updates.pop(day, None)
                prev, close = existing[day]
            fields = values(day)
            if day not in existing:
                later = min((d for d in calendar if d > day), default=None)
                if (not prev or (earlier and earlier != prev) or
                        (later and calendar[later][0] and calendar[later][0] != day) or not complete(fields)):
                    reject(f"{day} 新交易日数据不完整或日期不一致")
                    continue
                if prev in existing:
                    prior = {(r[1], r[2]) for r in base.execute("SELECT * FROM observations WHERE day=?", (prev,))}
                else:
                    prior = values(prev)
                if prev in pending or not all((c, k) in prior for c in sources.FUNDS for k in ("shares", "nav")):
                    reject(f"{day} 缺少上个交易日的份额或净值")
                    continue
                if prev not in existing:
                    write(r for (_, key), r in changes.get(prev, {}).items() if key in ("shares", "nav"))
            for code in sources.FUNDS:
                split = fields.get((code, "split"))
                conversion = ("pre_split_shares", "pre_split_nav")
                if split and split[3]:
                    if not all((code, k) in fields for k in conversion):
                        reject(f"{day} {code} 缺少折算前数据")
                        for key in ("split", *conversion):
                            changes[day].pop((code, key), None)
                elif any((code, k) in changes[day] for k in conversion):
                    reject(f"{day} {code} 未标记折算")
                    for key in conversion:
                        changes[day].pop((code, key), None)
            if day in updates or changes[day]:
                accepted_days += 1
            if existing.get(day) != (prev, close):
                base.execute("INSERT OR REPLACE INTO sessions VALUES (?,?,?)", (day, prev, close))
                existing[day] = (prev, close)
            write(changes[day].values())
            if complete(fields):
                base.execute("DELETE FROM pending_sessions WHERE day=?", (day,))
    check_database(base)
    return base.total_changes - before, len(skipped), accepted_days


def git(repo, *args, index=None):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    if index:
        env["GIT_INDEX_FILE"] = str(index)
    return subprocess.check_output(["git", "-C", str(repo), *args], env=env, timeout=120)


def upload(trader, folder, parent, candidate):
    # A private index keeps staged user edits out of the data commit. Do not
    # move the local branch or change its files until the push is confirmed.
    index = folder / "index"
    path = storage.BASE.as_posix()
    git(trader, "read-tree", parent, index=index)
    blob = git(trader, "hash-object", "-w", str(candidate)).decode().strip()
    git(trader, "update-index", "--cacheinfo", "100644", blob, path, index=index)
    tree = git(trader, "write-tree", index=index).decode().strip()
    commit = git(trader, "commit-tree", tree, "-p", parent, "-m", "合并 ETF 增量数据").decode().strip()
    git(trader, "push", "origin", commit + ":refs/heads/master")
    return commit


def publish(trader, *, threshold=1, dry_run=False):
    if threshold < 1:
        raise ValueError("合并阈值必须是正整数")
    path = storage.BASE.as_posix()
    cache_file = storage.cache_path(trader)
    if not cache_file.exists():
        print("暂无增量库。旧版首次使用可先运行 collect.py --migrate-only")
        return 0
    with closing(sqlite3.connect(cache_file.resolve().as_uri() + "?mode=ro", uri=True)) as cache:
        cache.execute("BEGIN")
        # Count trading sessions, including historical fixes, but not the
        # preceding baseline that only supplies initial shares and NAV.
        base_file = trader / storage.BASE
        with closing(sqlite3.connect(base_file.resolve().as_uri() + "?mode=ro", uri=True)) as local:
            known = {day for day, in local.execute("SELECT day FROM sessions")}
        added = {day for day, in cache.execute("SELECT day FROM sessions")}
        revised = {day for day, in cache.execute("SELECT DISTINCT day FROM observations")}
        pending = {day for day, in cache.execute("SELECT day FROM pending_sessions")}
        count = sum(valid_day(day) for day in (added | (revised & known)) - pending)
        if count < threshold:
            print(f"可合并日期 {count}，未达到 {threshold} 日阈值")
            return 0
        with tempfile.TemporaryDirectory(prefix="etf-merge-") as temp:
            folder = Path(temp)
            candidate = folder / "etf-flow.sqlite"
            if dry_run:
                shutil.copyfile(base_file, candidate)
            else:
                # A checkout created by git submodule update can be detached.
                # It still has to fast-forward to origin/master before we publish.
                if git(trader, "branch", "--show-current").strip() not in (b"master", b""):
                    raise ValueError("请在 Trader/master 或可快进至 master 的子模块检出上运行合并")
                if git(trader, "status", "--porcelain", "--", path):
                    raise ValueError("基础库有未提交修改，请先处理，增量库已保留")
                git(trader, "fetch", "origin", "refs/heads/master")
                parent = git(trader, "rev-parse", "FETCH_HEAD").decode().strip()
                git(trader, "merge-base", "--is-ancestor", "HEAD", parent)
                candidate.write_bytes(git(trader, "show", f"{parent}:{path}"))
            with closing(sqlite3.connect(candidate)) as base:
                if base.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                    raise RuntimeError("无法生成独立的基础库文件")
                changed, rejected, accepted = merge_into(base, cache)
            if changed and accepted < threshold:
                print(f"校验通过 {accepted} 日，未达到 {threshold} 日阈值，保留全部增量")
                return rejected
            print(f"合并变更 {changed} 条，待处理 {rejected} 项")
            if dry_run:
                return rejected
            commit = upload(trader, folder, parent, candidate) if changed else parent
            remote = git(trader, "ls-remote", "--exit-code", "origin", "refs/heads/master")
            if remote.split()[0].decode() != commit:
                raise RuntimeError("远端已变化，请重新运行合并，增量库已保留")
            git(trader, "merge", "--ff-only", "--no-edit", commit)
            if candidate.read_bytes() != (trader / storage.BASE).read_bytes():
                raise RuntimeError("检出基础库与已确认的版本不一致，增量库已保留")
    # Equality-based cleanup is idempotent, including a retry after a lost push response.
    with storage.local_store(trader):
        pass
    print(f"已确认 Trader/master {commit}，已清理同步成功的增量")
    return rejected


def main():
    parser = argparse.ArgumentParser(description="校验并合并本机 ETF 增量，推送 Trader/master")
    parser.add_argument("--dry-run", action="store_true", help="只用本地基础库试合并，不联网、不写入")
    parser.add_argument("--threshold", type=int, default=1, help="最少增量日期数，手动默认 1")
    args = parser.parse_args()
    try:
        with storage.workspace_lock(TRADER):
            return int(bool(publish(TRADER, threshold=args.threshold, dry_run=args.dry_run)))
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print(f"ETF 合并未完成：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
