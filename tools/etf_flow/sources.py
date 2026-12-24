"""Public end-of-day inputs. Amounts are CNY, shares are fund units."""

import json
import math
import re
from datetime import date, datetime, timedelta, timezone

import requests

from quote_api.sina import SinaQuoteAPI
from quote_api.stock_meta import StockInfo, StockMarket, register
from quote_api.tencent import TencentQuoteAPI


FUNDS = {
    "510300": "华泰柏瑞沪深300", "510310": "易方达沪深300", "510330": "华夏沪深300",
    "159919": "嘉实沪深300", "510050": "华夏上证50", "510500": "南方中证500",
    "512100": "南方中证1000", "159845": "华夏中证1000",
    "159915": "易方达创业板", "588080": "易方达科创50",
}
SHENZHEN = tuple(code for code in FUNDS if code.startswith("159"))
SHANGHAI = tuple(code for code in FUNDS if code not in SHENZHEN)


def is_split(event):
    return any(word in (event or "") for word in ("折算", "拆分", "合并", "分拆"))


def historical_nav(code):
    """Read the fund's daily unit NAV and events, never the cumulative NAV."""
    response = requests.get(f"https://fund.eastmoney.com/pingzhongdata/{code}.js",
                            headers={"Referer": "https://fund.eastmoney.com/"}, timeout=(5, 20))
    response.raise_for_status()
    match = re.search(r"var Data_netWorthTrend\s*=\s*(\[.*?\]);", response.content.decode(), re.S)
    if not match:
        raise ValueError(f"{code} 缺少历史单位净值")
    beijing = timezone(timedelta(hours=8))
    return {datetime.fromtimestamp(row["x"] / 1000, beijing).date().isoformat():
            (number(row["y"]), int(is_split(row.get("unitMoney"))))
            for row in json.loads(match[1])}


def historical_shares(needed=None):
    """Unadjusted exchange shares from the public historical export."""
    response = requests.get("https://hongligu.com/api/etf-observer/data", timeout=(5, 30))
    response.raise_for_status()
    records = {}
    for row in response.json()["rows"]:
        if row["code"] not in FUNDS or row["shares"] is None:
            continue
        key = (row["date"], row["code"])
        if needed is not None and key not in needed:
            continue
        if key in records:
            raise ValueError(f"重复的份额记录 {key}")
        value = number(row["shares"])
        # The export sometimes encodes an integer as e.g. 62347243999.99999.
        if not 1 <= value <= 2**53 - 1 or abs(value - round(value)) > 0.001:
            raise ValueError(f"无效份额 {key}: {value}")
        records[key] = round(value)
    return records


def hongligu_shares(needed):
    """One shared export for both exchanges, filtered to missing code/date pairs."""
    for (day, code), value in historical_shares(needed).items():
        yield day, code, "shares", value


def number(raw, *, zero=False):
    value = float(str(raw).replace(",", ""))
    if not math.isfinite(value) or value < 0 or (not zero and value == 0):
        raise ValueError(f"无效数值 {raw!r}")
    return value


def get_json(url, params, referer):
    response = requests.get(url, params=params, headers={"Referer": referer}, timeout=(5, 12))
    response.raise_for_status()
    return response.json()


def market_closes(start, end, limit):
    """Fetch a bounded range, or the most recent bars when start is None."""
    register("CSI300", StockInfo("沪深300", "000300", StockMarket.SH, "2005-04-08"))
    params = dict(start_date=start, end_date=end.isoformat(), limit=limit)
    quotes = SinaQuoteAPI().get_klines("CSI300", **params)
    by_day = {q.date: q for q in quotes}
    incomplete = start not in by_day if start else len(quotes) < limit - 1
    if incomplete or (end.weekday() < 5 and end.isoformat() not in by_day):
        for quote in TencentQuoteAPI().get_klines("CSI300", **params):
            by_day.setdefault(quote.date, quote)
    return by_day


def market_closes_since(start, end):
    """Overlap on a known trading day so a provider's bar limit cannot skip a long outage."""
    closes = {}
    while start <= end:
        through = min(start + timedelta(days=365), end)
        batch = market_closes(start.isoformat(), through, (through - start).days + 1)
        if start.isoformat() not in batch:
            raise ValueError(f"指数行情未覆盖已有交易日 {start}")
        closes.update(batch)
        if through == end:
            break
        last = max(batch)
        if last <= start.isoformat():
            raise ValueError(f"指数行情在 {start} 后未返回历史数据")
        start = date.fromisoformat(last)
    return closes


def latest_turnover(code):
    market = StockMarket.SZ if code in SHENZHEN else StockMarket.SH
    register(code, StockInfo(FUNDS[code], code, market, ""))
    quote = SinaQuoteAPI().get_daily_quote(code)
    # A fallback K-line without an amount has turnover=0 in DailyQuote.
    if quote and quote.quote_time >= "15:00:00" and quote.turnover > 0:
        yield quote.date, code, "turnover", number(quote.turnover)


def historical_turnover(code, start, end):
    # Sohu hisHq: [day, open, close, change, change%, low, high, lots, CNY 10k, ...].
    data = get_json("https://q.stock.sohu.com/hisHq", {
        "code": "cn_" + code, "start": start.replace("-", ""), "end": end.replace("-", ""),
        "order": "D", "stat": "0", "rt": "json",
    }, "https://q.stock.sohu.com/")
    if not data or data[0].get("status") != 0 or data[0].get("code") != "cn_" + code:
        raise ValueError("历史成交额查询无有效结果")
    for row in data[0]["hq"]:
        yield row[0], code, "turnover", number(row[8], zero=True) * 10000


def fund_nav(code, start, end):
    page = 1
    while True:
        data = get_json("https://api.fund.eastmoney.com/f10/lsjz", {
            "fundCode": code, "pageIndex": page, "pageSize": 20, "startDate": start, "endDate": end,
        }, "https://fundf10.eastmoney.com/")
        if data.get("ErrCode") != 0:
            raise ValueError("净值接口错误")
        rows = data["Data"]["LSJZList"]
        for row in rows:
            yield row["FSRQ"], code, "split", int(is_split(row.get("FHSP")))
            yield row["FSRQ"], code, "nav", number(row["DWJZ"])
        if page * 20 >= int(data["TotalCount"]):
            break
        if not rows:
            raise ValueError("净值历史分页缺失")
        page += 1


def shanghai_shares(day):
    data = get_json("https://query.sse.com.cn/commonQuery.do", {
        "sqlId": "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L", "STAT_DATE": day,
        "isPagination": "true", "pageHelp.pageSize": 10000, "pageHelp.pageNo": 1,
        "pageHelp.beginPage": 1, "pageHelp.cacheSize": 1, "pageHelp.endPage": 1,
    }, "https://www.sse.com.cn/")
    for row in data["result"]:
        code = row["SEC_CODE"]
        if code in SHANGHAI and row["STAT_DATE"] == day:
            yield day, code, "shares", round(number(row["TOT_VOL"]) * 10000)


def shenzhen_shares(code, start, end):
    page = 1
    while True:
        report = get_json("https://www.szse.cn/api/report/ShowReport/data", {
            "SHOWTYPE": "JSON", "CATALOGID": "scsj_fund_jjgm", "TABKEY": "tab1",
            "txtStart": start, "txtEnd": end, "txtDm": code, "jjlb": "ETF", "PAGENO": page,
        }, "https://www.szse.cn/market/fund/volume/etf/index.html")[0]
        meta = report["metadata"]
        if int(meta["pageno"]) != page:
            raise ValueError("深交所返回的页码与请求不一致")
        for row in report["data"]:
            if row["fund_code"] == code:
                yield row["size_date"], code, "shares", round(number(row["current_size"]) * 10000)
        if page >= int(meta["pagecount"]):
            break
        page += 1


def tracker_shenzhen_shares(needed):
    """The published chart stores each dated observation in units of 100 million shares."""
    response = requests.get("https://brfg.github.io/etf-tracker/国家队站/", timeout=(5, 12))
    response.raise_for_status()
    match = re.search(rb"""<script\b[^>]*\sid=["']data-json["'][^>]*>(.*?)</script>""",
                      response.content, re.DOTALL)
    if not match:
        raise ValueError("备用页面缺少份额数据")
    snapshot = json.loads(match[1])
    dates = snapshot["dates"]
    if not dates or dates != sorted(set(dates)):
        raise ValueError("备用来源的日期与份额序列不匹配")
    for code, days in needed.items():
        shares = snapshot["series"].get(code, {}).get("shares", [])
        if len(dates) != len(shares):
            raise ValueError(f"{code} 备用来源的日期与份额序列不匹配")
        for day, value in zip(dates, shares):
            if day in days and value is not None:
                yield day, code, "shares", round(number(value) * 100_000_000)
