"""Apex Terminal: local market terminal backend. stdlib only: `python3 server.py` -> http://127.0.0.1:8765

Sources: Yahoo chart/search/fundamentals endpoints (unofficial, personal use only);
Frankfurter, US Treasury yield CSV, BLS public API v1, BIS policy rates and CFTC Commitments of Traders (documented, keyless).
Yahoo's quoteSummary/options endpoints need a session cookie + crumb, obtained automatically (still unofficial).
The screens below marked "ported from Amber" re-implement the data logic of Amber Terminal (MIT, (c) 2026 Lewis Jackson,
https://part-timequant.com/bloomberg) in Python: Nasdaq's public JSON API (unofficial), NY Fed, Treasury and TreasuryDirect.
"""
import atexit, csv, datetime as dt, email.utils, html, http.cookiejar, io, json, math, os, re, signal, subprocess, sys, threading, time, urllib.error, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).parent
RANGES = {"1d", "5d", "1mo", "6mo", "1y", "5y"}
INTERVALS = {"1m", "5m", "15m", "1d", "1wk"}
SYMBOL = re.compile(r"^[\w.^=\-]{1,15}$")
ALPACA = bool(os.environ.get("APCA_API_KEY_ID") and os.environ.get("APCA_API_SECRET_KEY"))  # keys live only in the environment
CACHE = {}  # shortcut: unbounded in-memory cache, fine for a personal watchlist; add LRU if exposed to others


def fetch(url, ttl=30, parse=json.loads, headers=None):
    hit = CACHE.get(url)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", **(headers or {})})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = parse(r.read().decode())
    CACHE[url] = (time.time(), data)
    return data


def yahoo(symbol, rng, interval):
    if not SYMBOL.match(symbol) or rng not in RANGES or interval not in INTERVALS:
        raise ValueError("bad symbol/range/interval")
    prepost = "&includePrePost=true" if interval in ("1m", "5m", "15m") else ""  # intraday charts show pre/after-hours bars
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?range={rng}&interval={interval}{prepost}"
    res = fetch(url, 15 if interval == "1m" else 30)["chart"]["result"][0]
    m, q = res["meta"], (res.get("indicators", {}).get("quote") or [{}])[0]  # thin tickers can have no bars at all
    step = {"1m": 60, "5m": 300, "15m": 900}.get(interval, 1)  # Yahoo stamps the live bar with the trade time; snap to bar start
    candles = list({t - t % step: {"time": t - t % step, "open": o, "high": h, "low": l, "close": c}
                    for t, o, h, l, c in zip(res.get("timestamp") or [], q.get("open") or [], q.get("high") or [], q.get("low") or [], q.get("close") or [])
                    if None not in (o, h, l, c)}.values())
    price, prev = m["regularMarketPrice"], m.get("chartPreviousClose")
    return {
        "symbol": m["symbol"], "name": (m.get("shortName") or m["symbol"]).strip(), "currency": m.get("currency"),
        "price": price, "prev": prev, "pct": (price / prev - 1) * 100 if prev else None, "candles": candles, "high52": m.get("fiftyTwoWeekHigh"), "low52": m.get("fiftyTwoWeekLow"), "volume": m.get("regularMarketVolume"),
        **extended(m.get("currentTradingPeriod") or {}, candles, price, time.time()),
    }


def extended(periods, candles, close, now):
    """Session now (pre/regular/post/closed) and the latest pre- or after-hours trade vs the last regular close."""
    session = next((k for k in ("pre", "regular", "post") if k in periods and periods[k]["start"] <= now < periods[k]["end"]), "closed")
    for k in (("pre",) if session == "pre" else ("post",) if session in ("post", "closed") else ()):
        w = periods.get(k)
        bars = [c for c in candles if w and w["start"] <= c["time"] < w["end"]]
        if bars and close:
            px = bars[-1]["close"]
            return {"session": session, "ext_session": k, "ext_price": px, "ext_pct": (px / close - 1) * 100, "ext_time": bars[-1]["time"]}
    return {"session": session}


def quote(symbol):
    try:
        d = yahoo(symbol, "1d", "1m")
        d.pop("candles")
        return d
    except Exception as e:
        return {"symbol": symbol, "error": str(e)}


def search(q):
    q = q.strip()[:40]
    if not q:
        return {"quotes": [], "news": []}
    d = fetch(f"https://query1.finance.yahoo.com/v1/finance/search?q={urllib.parse.quote(q)}&quotesCount=8&newsCount=8", 120)
    return {
        "quotes": [{"symbol": x["symbol"], "name": x.get("shortname") or x.get("longname") or "", "type": x.get("quoteType"), "exch": x.get("exchDisp")}
                   for x in d.get("quotes", []) if "symbol" in x],
        "news": [{"title": n["title"], "publisher": n.get("publisher"), "link": n.get("link"), "time": n.get("providerPublishTime")}
                 for n in d.get("news", []) if n.get("title")],
    }


FIN = ["TotalRevenue", "GrossProfit", "OperatingIncome", "NetIncome", "DilutedEPS", "FreeCashFlow", "CashAndCashEquivalents", "TotalDebt"]


def financials(symbol):
    if not SYMBOL.match(symbol):
        raise ValueError("bad symbol")
    types = ",".join("annual" + f for f in FIN)
    url = f"https://query1.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/{urllib.parse.quote(symbol)}?type={types}&period1=1420070400&period2={int(time.time())}"
    rows = {}
    for res in fetch(url, 3600)["timeseries"]["result"]:
        key = res["meta"]["type"][0]
        for pt in res.get(key) or []:
            if pt:
                rows.setdefault(key[6:], {})[pt["asOfDate"][:4]] = pt["reportedValue"]["raw"]
    years = sorted({y for r in rows.values() for y in r})[-5:]
    return {"symbol": symbol, "years": years, "rows": [{"item": f, "values": [rows.get(f, {}).get(y) for y in years]} for f in FIN]}


def yields():
    for year in (time.gmtime().tm_year, time.gmtime().tm_year - 1):  # early January the new year's file is empty
        url = f"https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/{year}/all?type=daily_treasury_yield_curve&field_tdr_date_value={year}&page&_format=csv"
        rows = list(csv.reader(io.StringIO(fetch(url, 3600, parse=str))))
        if len(rows) > 1:
            head, last = rows[0], rows[1]  # newest first
            pts = [(t, float(v)) for t, v in zip(head[1:], last[1:]) if v]
            return {"date": last[0], "tenors": [t for t, _ in pts], "values": [v for _, v in pts]}
    raise ValueError("no treasury data")


def sma_backtest(closes, fast, slow):
    """Long when SMA(fast) > SMA(slow) at a close, flat otherwise; signal applies to the next bar. No costs."""
    strat, hold, pos, trades, peak, mdd = [1.0], [1.0], 0, 0, 1.0, 0.0
    for i in range(1, len(closes)):
        r = closes[i] / closes[i - 1] - 1
        strat.append(strat[-1] * (1 + r * pos))
        hold.append(hold[-1] * (1 + r))
        peak = max(peak, strat[-1])
        mdd = min(mdd, strat[-1] / peak - 1)
        if i >= slow - 1:
            new = int(sum(closes[i - fast + 1:i + 1]) / fast > sum(closes[i - slow + 1:i + 1]) / slow)
            trades += new != pos
            pos = new
    return {"strategy": strat, "hold": hold, "trades": trades, "max_drawdown": mdd * 100,
            "strategy_return": (strat[-1] - 1) * 100, "hold_return": (hold[-1] - 1) * 100}


def backtest(symbol, fast, slow):
    fast, slow = int(fast), int(slow)
    if not (2 <= fast < slow <= 250):
        raise ValueError("need 2 <= fast < slow <= 250")
    candles = yahoo(symbol, "5y", "1d")["candles"]
    r = sma_backtest([c["close"] for c in candles], fast, slow)
    times = [c["time"] for c in candles]
    r["strategy"] = [{"time": t, "value": v} for t, v in zip(times, r["strategy"])]
    r["hold"] = [{"time": t, "value": v} for t, v in zip(times, r["hold"])]
    return r


def describe(symbol):
    q = quote(symbol)
    if "error" in q:
        raise ValueError(q["error"])
    m = next((x for x in fetch(f"https://query1.finance.yahoo.com/v1/finance/search?q={urllib.parse.quote(symbol)}&quotesCount=5&newsCount=0", 3600).get("quotes", [])
              if x.get("symbol") == q["symbol"]), {})
    kinds = ["MarketCap", "PeRatio", "ForwardPeRatio", "PsRatio", "PbRatio", "EnterprisesValueEBITDARatio"]
    url = (f"https://query1.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/{urllib.parse.quote(symbol)}"
           f"?type={','.join('trailing' + k for k in kinds)}&period1={int(time.time()) - 90 * 86400}&period2={int(time.time())}")
    val = {}
    for res in fetch(url, 3600)["timeseries"]["result"]:
        pts = [p for p in res.get(res["meta"]["type"][0]) or [] if p]
        if pts:
            val[res["meta"]["type"][0][8:]] = pts[-1]["reportedValue"]["raw"]  # latest point
    return {**q, "longName": m.get("longname") or q["name"], "type": m.get("typeDisp") or m.get("quoteType"),
            "exchange": m.get("exchDisp"), "sector": m.get("sectorDisp"), "industry": m.get("industryDisp"), "valuation": val}


MOVERS = {"day_gainers", "day_losers", "most_actives"}


def movers(kind):
    if kind not in MOVERS:
        raise ValueError("bad movers type")
    d = fetch(f"https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved?scrIds={kind}&count=25", 60)
    return [{"symbol": x["symbol"], "name": x.get("shortName", ""), "price": x.get("regularMarketPrice"),
             "pct": x.get("regularMarketChangePercent"), "volume": x.get("regularMarketVolume"), "cap": x.get("marketCap")}
            for x in d["finance"]["result"][0]["quotes"]]


# BLS v1 allows ~25 requests/day per IP without a key, so this is cached for 12h
ECO = {"CUUR0000SA0": ("CPI (YoY %)", "yoy"), "CUUR0000SA0L1E": ("Core CPI (YoY %)", "yoy"), "WPUFD4": ("PPI final demand (YoY %)", "yoy"),
       "LNS14000000": ("Unemployment rate %", "level"), "CES0000000001": ("Nonfarm payrolls (MoM, thous.)", "diff"),
       "CES0500000003": ("Avg hourly earnings (YoY %)", "yoy"), "LNS11300000": ("Participation rate %", "level")}


def transform(pts, how):
    """pts: {(year, month): value}. Match by calendar month so a skipped release month can't shift the comparison."""
    def prior(y, m):
        return (y - 1, m) if how == "yoy" else ((y, m - 1) if m > 1 else (y - 1, 12))
    out = []
    for (y, m), v in sorted(pts.items()):
        if how == "level":
            out.append((f"{y}-{m:02d}", v))
        elif prior(y, m) in pts:
            p = pts[prior(y, m)]
            out.append((f"{y}-{m:02d}", (v / p - 1) * 100 if how == "yoy" else v - p))
    return out


def economy():
    body = json.dumps({"seriesid": list(ECO)}).encode()
    key = "bls:" + ",".join(ECO)
    hit = CACHE.get(key)
    if hit and time.time() - hit[0] < 12 * 3600:
        return hit[1]
    req = urllib.request.Request("https://api.bls.gov/publicAPI/v1/timeseries/data/", body, {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        d = json.load(r)
    if d.get("status") != "REQUEST_SUCCEEDED":
        raise ValueError("; ".join(d.get("message") or ["BLS request failed"]))
    out = []
    for s in d["Results"]["series"]:
        name, how = ECO[s["seriesID"]]
        pts = {(int(p["year"]), int(p["period"][1:])): float(p["value"]) for p in s["data"]
               if p["period"][:1] == "M" and p["period"] != "M13" and p["value"] not in ("-", "")}
        out.append({"name": name, "series": s["seriesID"], "points": transform(pts, how)[-13:]})
    CACHE[key] = (time.time(), out)
    return out


# ---------- Yahoo endpoints that need a session cookie + crumb (unofficial) ----------
UA = {"User-Agent": "Mozilla/5.0"}
OPENER = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
CRUMB, CRUMB_LOCK = [None, 0.0], threading.Lock()


def yahoo_crumb(force=False):
    with CRUMB_LOCK:
        if force or not CRUMB[0] or time.time() - CRUMB[1] > 3600:
            try:
                OPENER.open(urllib.request.Request("https://fc.yahoo.com/", headers=UA), timeout=10)
            except urllib.error.HTTPError:
                pass  # a 404 is normal here; the response still sets the session cookie
            req = urllib.request.Request("https://query1.finance.yahoo.com/v1/test/getcrumb", headers=UA)
            CRUMB[:] = [OPENER.open(req, timeout=10).read().decode(), time.time()]
        return CRUMB[0]


def yahoo_auth(url, ttl):
    hit = CACHE.get(url)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    for attempt in (0, 1):  # one retry with a fresh crumb if Yahoo says 401
        full = url + ("&" if "?" in url else "?") + "crumb=" + urllib.parse.quote(yahoo_crumb(force=bool(attempt)))
        try:
            with OPENER.open(urllib.request.Request(full, headers=UA), timeout=15) as r:
                data = json.load(r)
            break
        except urllib.error.HTTPError as e:
            if e.code != 401 or attempt:
                raise
    CACHE[url] = (time.time(), data)
    return data


def raw(x):
    return x.get("raw") if isinstance(x, dict) else x


def summary(symbol, modules, ttl=300):
    """modules must be a constant from this file, never user input."""
    if not SYMBOL.match(symbol):
        raise ValueError("bad symbol")
    d = yahoo_auth(f"https://query2.finance.yahoo.com/v10/finance/quoteSummary/{urllib.parse.quote(symbol)}?modules={modules}", ttl)["quoteSummary"]
    if not d.get("result"):
        raise ValueError((d.get("error") or {}).get("description") or "no data for " + symbol)
    return d["result"][0]


def filings(symbol):
    out = []
    for f in summary(symbol, "secFilings").get("secFilings", {}).get("filings", [])[:40]:
        ex = (f.get("exhibits") or [{}])[0]
        out.append({"date": f.get("date"), "type": f.get("type"), "title": f.get("title"), "url": ex.get("url") or f.get("edgarUrl")})
    return out


def trade_kind(text):
    t = (text or "").lower()
    return "sell" if t.startswith("sale") else "buy" if t.startswith("purchase") else "other"


def insiders(symbol):
    return [{"date": (t.get("startDate") or {}).get("fmt"), "name": t.get("filerName"), "relation": t.get("filerRelation"),
             "text": t.get("transactionText"), "kind": trade_kind(t.get("transactionText")),
             "shares": raw(t.get("shares")), "value": raw(t.get("value"))}
            for t in summary(symbol, "insiderTransactions").get("insiderTransactions", {}).get("transactions", [])]


def holders(symbol):
    r = summary(symbol, "majorHoldersBreakdown,institutionOwnership,fundOwnership")
    b = r.get("majorHoldersBreakdown", {})
    own = lambda k: [{"name": o.get("organization"), "pct": raw(o.get("pctHeld")), "shares": raw(o.get("position")), "value": raw(o.get("value")),
                      "chg": raw(o.get("pctChange")), "date": (o.get("reportDate") or {}).get("fmt")} for o in r.get(k, {}).get("ownershipList", [])]
    return {"insiders_pct": raw(b.get("insidersPercentHeld")), "institutions_pct": raw(b.get("institutionsPercentHeld")),
            "institutions_float_pct": raw(b.get("institutionsFloatPercentHeld")), "institutions_count": raw(b.get("institutionsCount")),
            "institutions": own("institutionOwnership"), "funds": own("fundOwnership")}


def options(symbol, date):
    if not SYMBOL.match(symbol):
        raise ValueError("bad symbol")
    q = f"?date={int(date)}" if date else ""  # int(): the only user value that reaches the URL besides the validated symbol
    res = yahoo_auth(f"https://query2.finance.yahoo.com/v7/finance/options/{urllib.parse.quote(symbol)}{q}", 20)["optionChain"]["result"]
    if not res:
        raise ValueError("no options for " + symbol)
    r, o = res[0], (res[0].get("options") or [{}])[0]
    leg = lambda c: [{"strike": x.get("strike"), "last": x.get("lastPrice"), "bid": x.get("bid"), "ask": x.get("ask"), "volume": x.get("volume"),
                      "oi": x.get("openInterest"), "iv": x.get("impliedVolatility"), "itm": x.get("inTheMoney")} for x in c]
    return {"symbol": symbol, "price": (r.get("quote") or {}).get("regularMarketPrice"), "expirations": r.get("expirationDates", []),
            "date": o.get("expirationDate"), "calls": leg(o.get("calls", [])), "puts": leg(o.get("puts", []))}


# ---------- Fed funds futures (CBOT ZQ): implied rate = 100 - price ----------
MONTH_CODES = "FGHJKMNQUVXZ"


def zq_symbols(n=10, now=None):
    t = time.gmtime(now if now is not None else time.time())
    y, m, out = t.tm_year, t.tm_mon, []
    for _ in range(n):
        out.append((f"{y}-{m:02d}", f"ZQ{MONTH_CODES[m - 1]}{y % 100:02d}.CBT"))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def fomc():
    months = zq_symbols()
    with ThreadPoolExecutor(8) as ex:
        qs = list(ex.map(quote, [sym for _, sym in months]))
    rows = [{"month": mth, "symbol": q["symbol"], "price": q["price"], "rate": 100 - q["price"],
             "prev_rate": 100 - q["prev"] if q.get("prev") else None}
            for (mth, _), q in zip(months, qs) if "error" not in q]
    return {"contracts": rows, "policy_rate": next((c["rate"] for c in cbrates() if c["code"] == "US"), None)}


# ---------- Central bank policy rates (BIS) ----------
CB = {"US": "United States", "XM": "Euro area", "GB": "United Kingdom", "JP": "Japan", "CA": "Canada", "CH": "Switzerland", "AU": "Australia",
      "NZ": "New Zealand", "SE": "Sweden", "NO": "Norway", "IN": "India", "CN": "China", "BR": "Brazil", "MX": "Mexico", "KR": "South Korea", "ZA": "South Africa"}


def cb_summary(rows):
    """rows: (area, date, value) with possible NaNs. Returns last value and the last change per area."""
    by = {}
    for area, date, v in rows:
        if math.isfinite(v):  # BIS leaves NaN gaps; comparing across them would invent changes
            by.setdefault(area, []).append((date, v))
    out = []
    for code, name in CB.items():
        h = sorted(by.get(code, []))
        if not h:
            continue
        ch = next((i for i in range(len(h) - 1, 0, -1) if h[i][1] != h[i - 1][1]), None)
        out.append({"code": code, "name": name, "rate": h[-1][1], "date": h[-1][0],
                    "changed": h[ch][0] if ch else None, "prior": h[ch - 1][1] if ch else None})
    return out


def cbrates():
    start = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 500 * 86400))
    url = f"https://stats.bis.org/api/v2/data/dataflow/BIS/WS_CBPOL/1.0/D.{'+'.join(CB)}?startPeriod={start}&format=csv&detail=dataonly"
    rows = csv.DictReader(io.StringIO(fetch(url, 6 * 3600, parse=str)))
    return cb_summary([(r["REF_AREA"], r["TIME_PERIOD"], float(r["OBS_VALUE"] or "nan")) for r in rows])


# ---------- CFTC Commitments of Traders (legacy futures-only, weekly) ----------
COT = {"13874A": ("E-mini S&P 500", "Equity"), "209742": ("Nasdaq-100 mini", "Equity"), "042601": ("UST 2Y note", "Rates"), "043602": ("UST 10Y note", "Rates"),
       "099741": ("Euro FX", "FX"), "097741": ("Japanese yen", "FX"), "096742": ("British pound", "FX"), "092741": ("Swiss franc", "FX"),
       "090741": ("Canadian dollar", "FX"), "232741": ("Australian dollar", "FX"), "088691": ("Gold", "Metals"), "084691": ("Silver", "Metals"),
       "085692": ("Copper", "Metals"), "067651": ("WTI crude", "Energy"), "023651": ("Natural gas", "Energy")}


def cot_rows(rows):
    by = {}
    for r in rows:
        by.setdefault(r["cftc_contract_market_code"].strip(), set()).add(
            (r["report_date_as_yyyy_mm_dd"][:10], int(r["noncomm_positions_long_all"]) - int(r["noncomm_positions_short_all"]), int(r["open_interest_all"])))
    out = []
    for code, (name, group) in COT.items():
        h = sorted(by.get(code, []))
        if len(h) < 2:
            continue
        out.append({"code": code, "name": name, "group": group, "date": h[-1][0], "net": h[-1][1], "chg": h[-1][1] - h[-2][1], "oi": h[-1][2],
                    "net_pct_oi": h[-1][1] / h[-1][2] * 100 if h[-1][2] else None, "history": [x[1] for x in h[-12:]]})
    return out


def cot():
    q = urllib.parse.urlencode({
        "$where": "cftc_contract_market_code in(" + ",".join(f"'{c}'" for c in COT) + ")",  # codes are constants from COT
        "$order": "report_date_as_yyyy_mm_dd DESC", "$limit": "300",
        "$select": "cftc_contract_market_code,report_date_as_yyyy_mm_dd,open_interest_all,noncomm_positions_long_all,noncomm_positions_short_all"},
        quote_via=urllib.parse.quote)
    return cot_rows(fetch("https://publicreporting.cftc.gov/resource/6dca-aqww.json?" + q, 6 * 3600))


# ================= Ported from Amber Terminal (MIT, (c) 2026 Lewis Jackson) =================
NQ = {"Origin": "https://www.nasdaq.com", "Referer": "https://www.nasdaq.com/", "Accept": "application/json, text/plain, */*"}
TICKER = re.compile(r"^[A-Za-z]{1,5}([.\-][A-Za-z])?$")  # plain US tickers only: Nasdaq's endpoints cover US-listed stocks


def nq(path, ttl):
    return fetch("https://api.nasdaq.com/api/" + path, ttl, headers=NQ)


def pnum(v):
    """'$1,234.5' / '2.9%' / '' / 'N/A' -> float or None."""
    try:
        n = float(re.sub(r"[$,%\s]", "", str(v if v is not None else "")))
        return n if math.isfinite(n) else None
    except ValueError:
        return None


def ny_today():
    return dt.datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")


def us_ticker(symbol):
    if not TICKER.match(symbol or ""):
        raise ValueError("This screen covers US-listed stocks (Nasdaq's free data); give a plain ticker like AAPL")
    return symbol.upper()


# ---------- EQS: equity screener over every US-listed stock ----------
EQS_MAX = 200
EQS_SORTS = {"ticker", "name", "price", "changePct", "volume", "marketCap", "sector", "country"}
EQS_PRESETS = {
    "MEGA": {"capMin": 200e9}, "LARGE": {"capMin": 10e9}, "MID": {"capMin": 2e9, "capMax": 10e9}, "SMALL": {"capMin": 300e6, "capMax": 2e9},
    "MICRO": {"capMax": 300e6}, "TECH": {"sector": "Technology"}, "FINANCE": {"sector": "Finance"}, "HEALTH": {"sector": "Health Care"},
    "ENERGY": {"sector": "Energy"}, "INDUSTRIALS": {"sector": "Industrials"}, "UTILITIES": {"sector": "Utilities"},
    "STAPLES": {"sector": "Consumer Staples"}, "DISCRETIONARY": {"sector": "Consumer Discretionary"}, "MATERIALS": {"sector": "Basic Materials"},
    "TELECOM": {"sector": "Telecommunications"}, "REALESTATE": {"sector": "Real Estate"}, "US": {"country": "United States"},
    "GAINERS": {"sort": "changePct", "dir": "desc", "chgMin": 0, "priceMin": 5, "capMin": 300e6},
    "LOSERS": {"sort": "changePct", "dir": "asc", "chgMax": 0, "priceMin": 5, "capMin": 300e6},
    "ACTIVE": {"sort": "volume", "dir": "desc"},
}


def amount(v):
    """'10B' / '500M' / '2.5K' / '1,000' -> number; blank or junk -> None."""
    m = re.match(r"^\s*(-?[\d,]*\.?\d+)\s*([KMBT])?\s*$", str(v if v is not None else ""), re.I)
    if not m:
        return None
    return float(m.group(1).replace(",", "")) * {"K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}.get((m.group(2) or "").upper(), 1)


def eqs_filters(q):
    f = {}
    for w in re.split(r"[\s,]+", (q.get("preset") or "").upper()):
        f.update(EQS_PRESETS.get(w, {}))
    for k in ("capMin", "capMax", "priceMin", "priceMax", "chgMin", "chgMax", "volMin"):
        v = amount(q.get(k))
        if v is not None:
            f[k] = v
    for k in ("sector", "country"):
        if q.get(k):
            f[k] = str(q[k])
    if q.get("sort") in EQS_SORTS:
        f["sort"] = q["sort"]
    if q.get("dir") in ("asc", "desc"):
        f["dir"] = q["dir"]
    f.setdefault("sort", "marketCap")
    f.setdefault("dir", "asc" if f["sort"] in ("ticker", "name", "sector", "country") else "desc")
    return f


def eqs_screen(rows, f):
    def ok(r):
        within = lambda v, lo, hi: (lo is None or (v is not None and v >= lo)) and (hi is None or (v is not None and v <= hi))
        if f.get("sector") and r["sector"] != f["sector"] or f.get("country") and r["country"] != f["country"]:
            return False
        if ("capMin" in f or "capMax" in f) and not ((r["marketCap"] or 0) > 0 and within(r["marketCap"], f.get("capMin"), f.get("capMax"))):
            return False  # no market cap on file can't pass a market-cap filter
        return (within(r["price"], f.get("priceMin"), f.get("priceMax")) and within(r["changePct"], f.get("chgMin"), f.get("chgMax"))
                and (f.get("volMin") is None or (r["volume"] or 0) >= f["volMin"]))
    hit = [r for r in rows if ok(r)]
    k, rev = f["sort"], f["dir"] == "desc"
    hit.sort(key=lambda r: r["ticker"])  # stable tie-break
    hit.sort(key=lambda r: (r[k] is None, (r[k] or 0) if k not in ("ticker", "name", "sector", "country") else str(r[k] or "").lower()), reverse=False)
    if rev:  # None-last must hold for descending too
        have = [r for r in hit if r[k] is not None]
        hit = list(reversed(have)) + [r for r in hit if r[k] is None]
    return {"total": len(hit), "rows": hit[:EQS_MAX]}


def eqs(q):
    raw = fetch("https://api.nasdaq.com/api/screener/stocks?tableonly=true&limit=25&offset=0&download=true", 6 * 3600, headers=NQ)
    data = raw.get("data") or {}
    rows = [{"ticker": (r.get("symbol") or "").strip(), "name": (r.get("name") or "").strip(), "price": pnum(r.get("lastsale")),
             "changePct": pnum(r.get("pctchange")), "volume": pnum(r.get("volume")), "marketCap": pnum(r.get("marketCap")),
             "sector": r.get("sector") or "", "industry": r.get("industry") or "", "country": r.get("country") or ""}
            for r in (data.get("rows") or data.get("data", {}).get("rows") or [])]
    rows = [r for r in rows if r["ticker"] and not re.search(r"[\^/]", r["ticker"])]
    f = eqs_filters(q)
    count = lambda k: [{"name": n, "n": c} for n, c in sorted(
        {x: sum(1 for r in rows if r[k] == x) for x in {r[k] for r in rows if r[k]}}.items(), key=lambda kv: -kv[1])]
    return {"filters": f, "universe": len(rows), **eqs_screen(rows, f), "sectors": count("sector"), "countries": count("country")}


# ---------- ANR: analyst ratings and price targets ----------
def parse_targets(j):
    o = (j.get("data") or {}).get("consensusOverview") or {}
    hist = [{"date": (h.get("z") or {}).get("date"), "buy": (h.get("z") or {}).get("buy"), "hold": (h.get("z") or {}).get("hold"),
             "sell": (h.get("z") or {}).get("sell"), "consensus": (h.get("z") or {}).get("consensus"), "meanTarget": h.get("y")}
            for h in (j.get("data") or {}).get("historicalConsensus") or []]
    buy, hold, sell = o.get("buy"), o.get("hold"), o.get("sell")
    return {"buy": buy, "hold": hold, "sell": sell, "analysts": buy + hold + sell if None not in (buy, hold, sell) else None,
            "consensus": hist[-1]["consensus"] if hist else None, "low": o.get("lowPriceTarget"), "mean": o.get("priceTarget"),
            "high": o.get("highPriceTarget"), "history": hist}


def anr(symbol):
    t = us_ticker(symbol)
    with ThreadPoolExecutor(2) as ex:
        tp, rt = ex.map(lambda p: nq(f"analyst/{t}/{p}", 3 * 3600), ("targetprice", "ratings"))
    out = parse_targets(tp)
    if out["analysts"] is None and out["mean"] is None:
        raise ValueError(f"Nasdaq has no analyst ratings for {t}")
    price = quote(t).get("price")
    rd = rt.get("data") or {}
    return {"symbol": t, "price": price, "upsidePct": (out["mean"] / price - 1) * 100 if price and out["mean"] else None, **out,
            "firms": rd.get("brokerNames") or [], "changes": (rd.get("upgradesDowngrades") or [])[:20]}


# ---------- EE: earnings estimates, surprises, next report ----------
def parse_forecast(j):
    rows = lambda t: [{"period": r.get("fiscalEnd"), "consensus": pnum(r.get("consensusEPSForecast")), "high": pnum(r.get("highEPSForecast")),
                       "low": pnum(r.get("lowEPSForecast")), "estimates": pnum(r.get("noOfEstimates")), "up": pnum(r.get("up")), "down": pnum(r.get("down"))}
                      for r in ((t or {}).get("rows") or [])]
    d = j.get("data") or {}
    return {"quarterly": rows(d.get("quarterlyForecast")), "yearly": rows(d.get("yearlyForecast"))}


def parse_surprise(j):
    out = []
    for r in ((j.get("data") or {}).get("earningsSurpriseTable") or {}).get("rows") or []:
        eps, est = pnum(r.get("eps")), pnum(r.get("consensusForecast"))
        out.append({"period": r.get("fiscalQtrEnd"), "reported": r.get("dateReported"), "eps": eps, "consensus": est, "surprisePct": pnum(r.get("percentageSurprise")),
                    "beat": None if eps is None or est is None else "Beat" if eps > est else "Missed" if eps < est else "Met"})
    return out


def ee(symbol):
    t = us_ticker(symbol)
    def one(path):
        try:
            return nq(path, 3 * 3600)
        except Exception:
            return {}
    with ThreadPoolExecutor(3) as ex:
        fc, su, dd = ex.map(one, (f"analyst/{t}/earnings-forecast", f"company/{t}/earnings-surprise", f"analyst/{t}/earnings-date"))
    forecast, surprises = parse_forecast(fc), parse_surprise(su)
    if not (forecast["quarterly"] or forecast["yearly"] or surprises):
        raise ValueError(f"Nasdaq has no earnings estimates for {t}")
    d = dd.get("data") or {}
    return {"symbol": t, **forecast, "surprises": surprises, "nextReport": (d.get("announcement") or "").strip() or None, "note": d.get("reportText")}


# ---------- ERN: earnings calendar for one day ----------
ERN_TIME = {"time-pre-market": "BMO", "time-after-hours": "AMC", "time-not-supplied": "–"}


def ern(day):
    day = day or ny_today()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", day):
        raise ValueError("date must be YYYY-MM-DD")
    dt.date.fromisoformat(day)  # rejects 2026-13-45
    rows = (nq(f"calendar/earnings?date={day}", 900).get("data") or {}).get("rows") or []
    out = [{"time": ERN_TIME.get(r.get("time"), "–"), "symbol": r.get("symbol"), "name": (r.get("name") or "").strip(), "eps": pnum(r.get("eps")),
            "surprise": pnum(r.get("surprise")), "marketCap": pnum(r.get("marketCap")), "quarter": r.get("fiscalQuarterEnding"),
            "forecast": pnum(r.get("epsForecast")), "estimates": pnum(r.get("noOfEsts"))} for r in rows if r.get("symbol")]
    out.sort(key=lambda r: -(r["marketCap"] or 0))
    return {"date": day, "count": len(out), "rows": out[:300]}


# ---------- DVD: dividend history, next ex-date, yield, frequency ----------
def mdy_iso(v):
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", str(v or "").strip())
    return f"{m[3]}-{int(m[1]):02d}-{int(m[2]):02d}" if m else None


def parse_nq_dividends(j):
    rows = ((j.get("data") or {}).get("dividends") or {}).get("rows")
    if not isinstance(rows, list):
        return None
    out = [{"exDate": mdy_iso(r.get("exOrEffDate")), "amount": pnum(r.get("amount")), "type": r.get("type") or "Cash", "declared": mdy_iso(r.get("declarationDate")),
            "record": mdy_iso(r.get("recordDate")), "paid": mdy_iso(r.get("paymentDate"))} for r in rows]
    return sorted((r for r in out if r["exDate"] and r["amount"] is not None), key=lambda r: r["exDate"], reverse=True)


def parse_yahoo_dividends(j):
    res = (j.get("chart") or {}).get("result") or []
    if not res:
        return None
    off = (res[0].get("meta") or {}).get("gmtoffset") or 0
    out = [{"exDate": dt.datetime.fromtimestamp(d["date"] + off, dt.timezone.utc).strftime("%Y-%m-%d"), "amount": d.get("amount"), "type": "Cash"}
           for d in ((res[0].get("events") or {}).get("dividends") or {}).values() if isinstance(d.get("amount"), (int, float))]
    return sorted(out, key=lambda r: r["exDate"], reverse=True)


DIV_FREQ = [(45, 12, "Monthly"), (120, 4, "Quarterly"), (240, 2, "Twice a year"), (float("inf"), 1, "Once a year")]


def _days(a, b):
    return (dt.date.fromisoformat(a) - dt.date.fromisoformat(b)).days


def summarize_dividends(history, price, today):
    """history newest first; price may be None."""
    regular = [d for d in history if re.search("cash", d["type"], re.I) and not re.search("special", d["type"], re.I)]
    recent = regular[:9]
    gaps = sorted(_days(recent[i]["exDate"], d["exDate"]) for i, d in enumerate(recent[1:]))
    gap = gaps[len(gaps) // 2] if gaps else None
    f = next((x for x in DIV_FREQ if gap < x[0]), None) if gap is not None else None
    last = regular[0] if regular else None
    nxt = next((d for d in reversed(history) if d["exDate"] > today), None)
    stopped = bool(last and gap and _days(today, last["exDate"]) > gap * 2 + 15)  # skipped two payments: probably stopped
    per_year = f[1] if f and not stopped else None
    indicated = last["amount"] * per_year if per_year and last else None
    year_ago = (dt.date.fromisoformat(today) - dt.timedelta(days=365)).isoformat()
    trailing = sum(d["amount"] for d in history if year_ago < d["exDate"] <= today)
    return {"frequency": "No recent dividend" if stopped else f[2] if f else "Not enough history" if regular else "Doesn't pay", "perYear": per_year,
            "lastAmount": last["amount"] if last else None, "lastExDate": next((d["exDate"] for d in history if d["exDate"] <= today), None),
            "nextExDate": nxt["exDate"] if nxt else None, "nextPayDate": nxt.get("paid") if nxt else None, "nextAmount": nxt["amount"] if nxt else None,
            "indicatedAnnual": indicated, "yieldPct": indicated / price * 100 if indicated and price else None,
            "trailing12m": trailing or None, "trailingYieldPct": trailing / price * 100 if trailing and price else None}


def dvd(symbol):
    t = us_ticker(symbol)
    try:
        history = parse_nq_dividends(nq(f"quote/{t}/dividends?assetclass=stocks", 3 * 3600))
    except Exception:
        history = None
    src = "Nasdaq dividend history"
    if not history:  # NYSE and other listings: Nasdaq has none, so use ex-dates and amounts from Yahoo
        history = parse_yahoo_dividends(fetch(f"https://query1.finance.yahoo.com/v8/finance/chart/{t}?interval=1d&range=10y&events=div", 3 * 3600)) or []
        src = "Yahoo dividend events (ex-dates and amounts only)"
    price = quote(t).get("price")
    return {"symbol": t, "price": price, **summarize_dividends(history, price, ny_today()), "history": history[:60], "source": src}


# ---------- BTMM: US money markets ----------
NYFED = "https://markets.newyorkfed.org/api/rates"
FUNDING = [("SOFR", "secured/sofr", "SOFR", "Secured overnight financing rate: the cost of borrowing cash overnight against Treasuries"),
           ("EFFR", "unsecured/effr", "Fed funds (EFFR)", "What banks pay each other overnight; the Fed steers it inside its target range"),
           ("OBFR", "unsecured/obfr", "Overnight bank funding (OBFR)", "Fed funds plus overnight eurodollar borrowing by US banks")]


def nyfed_row(j):
    lst = sorted((r for r in (j.get("refRates") or []) if pnum(r.get("percentRate")) is not None), key=lambda r: r["effectiveDate"], reverse=True)
    if not lst:
        return None
    a, b = lst[0], lst[1] if len(lst) > 1 else None
    return {"rate": a["percentRate"], "date": a["effectiveDate"], "prev": b["percentRate"] if b else None,
            "changeBp": round((a["percentRate"] - b["percentRate"]) * 100) if b else None,
            "targetFrom": a.get("targetRateFrom"), "targetTo": a.get("targetRateTo")}


def tsy_rows(kind):
    """Daily Treasury table, newest first: [{date, values: {column: float}}]. Falls back a year in early January."""
    out, year = [], dt.datetime.now(dt.timezone.utc).year
    for y in (year, year - 1):
        url = f"https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/{y}/all?type={kind}&field_tdr_date_value={y}&page&_format=csv"
        rows = list(csv.reader(io.StringIO(fetch(url, 3600, parse=str))))
        for r in rows[1:]:
            out.append({"date": mdy_iso(r[0]), "values": {h: float(v) for h, v in zip(rows[0][1:], r[1:]) if v}})
        if len(out) >= 2:
            break
    return out


def day_row(rows, key):
    have = [r for r in rows if key in r["values"]]
    if not have:
        return None
    a, b = have[0], have[1] if len(have) > 1 else None
    return {"rate": a["values"][key], "date": a["date"], "prev": b["values"][key] if b else None,
            "changeBp": round((a["values"][key] - b["values"][key]) * 100) if b else None}


def btmm():
    def fund(f):
        try:
            row = nyfed_row(fetch(f"{NYFED}/{f[1]}/last/2.json", 900))
            return row or {"error": "No data"}
        except Exception as e:
            return {"error": str(e)}
    with ThreadPoolExecutor(3) as ex:
        funding = list(ex.map(fund, FUNDING))
    bills, curve = tsy_rows("daily_treasury_bill_rates"), tsy_rows("daily_treasury_yield_curve")
    effr = funding[1]
    return {"funding": [{"key": f[0], "name": f[2], "what": f[3], **r,
                         "note": f"Fed target range {effr['targetFrom']:.2f}% to {effr['targetTo']:.2f}%" if f[0] == "EFFR" and effr.get("targetFrom") is not None else ""}
                        for f, r in zip(FUNDING, funding)],
            "bills": [{"name": n, **(day_row(bills, f"{k} COUPON EQUIVALENT") or {"error": "No data"})}
                      for k, n in (("4 WEEKS", "4-week bill"), ("13 WEEKS", "13-week (3-month) bill"), ("26 WEEKS", "26-week (6-month) bill"), ("52 WEEKS", "52-week (1-year) bill"))],
            "notes": [{"name": n, **(day_row(curve, k) or {"error": "No data"})} for k, n in (("2 Yr", "2-year note"), ("10 Yr", "10-year note"))]}


# ---------- AUCT: Treasury auctions ----------
TD = "https://www.treasurydirect.gov/TA_WS/securities"
TD_KIND = {"Bill": "bill", "Note": "note", "Bond": "bond", "TIPS": "TIPS", "FRN": "FRN", "CMB": "cash management bill"}


def auction_row(r):
    typ = "CMB" if r.get("cashManagementBillCMB") == "Yes" else "FRN" if r.get("floatingRate") == "Yes" else r.get("type") or r.get("securityType")
    term = str(r.get("term") or r.get("originalSecurityTerm") or r.get("securityTerm") or "").strip()
    day = lambda v: v[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", v or "") else None
    if typ in ("Bill", "CMB"):
        rate, kind = pnum(r.get("highDiscountRate") if r.get("highDiscountRate") not in (None, "") else r.get("highRate")), "discount rate"  # TreasuryDirect now sends highRate
    elif typ == "FRN":
        rate, kind = pnum(r.get("highDiscountMargin")), "margin"
    else:
        rate, kind = pnum(r.get("highYield")), "real yield" if typ == "TIPS" else "yield"
    return {"cusip": r.get("cusip"), "type": typ, "name": f"{term.lower()} {TD_KIND.get(typ, str(typ).lower())}", "reopening": r.get("reopening") == "Yes",
            "auction": day(r.get("auctionDate") or r.get("competitiveAuctionCloseDate")), "issue": day(r.get("issueDate")), "maturity": day(r.get("maturityDate")),
            "offering": pnum(r.get("offeringAmount")), "coupon": None if typ in ("Bill", "CMB", "FRN") else pnum(r.get("interestRate")),
            "rate": rate, "rateKind": kind, "bidToCover": pnum(r.get("bidToCoverRatio")), "accepted": pnum(r.get("totalAccepted"))}


def split_auctions(upcoming, auctioned, today):
    recent = sorted((r for r in map(auction_row, auctioned if isinstance(auctioned, list) else [])
                     if r["auction"] and r["auction"] <= today and (r["rate"] is not None or r["bidToCover"] is not None)),
                    key=lambda r: (r["auction"], r["issue"] or ""), reverse=True)
    done = {(r["cusip"], r["auction"]) for r in recent}
    up = sorted((r for r in map(auction_row, upcoming if isinstance(upcoming, list) else [])
                 if r["auction"] and r["auction"] >= today and (r["cusip"], r["auction"]) not in done), key=lambda r: (r["auction"], r["issue"] or ""))
    return {"upcoming": up, "recent": recent}


def auct():
    def one(path):
        try:
            return fetch(f"{TD}/{path}", 3600)
        except Exception:
            return None
    with ThreadPoolExecutor(2) as ex:
        up, done = ex.map(one, ("upcoming?format=json", "auctioned?format=json&days=30"))
    if up is None and done is None:
        raise ValueError("TreasuryDirect didn't send auction data; try again in a minute")
    return {**split_auctions(up, done, ny_today()), "partial": "upcoming" if up is None else "recent" if done is None else None}


# ---------- CAL: economic calendar, today + 4 days ----------
def cal_cell(v):
    return html.unescape(str(v if v is not None else "")).strip() or None


def parse_cal_day(j, day):
    rows = (j.get("data") or {}).get("rows")
    if not isinstance(rows, list):
        raise ValueError("no rows")
    out = []
    for r in rows:
        g = str(r.get("gmt") or "").strip()  # despite its name this is New York wall-clock time
        out.append({"day": day, "time": g if re.match(r"^\d{1,2}:\d{2}$", g) else None, "country": cal_cell(r.get("country")), "event": cal_cell(r.get("eventName")),
                    "actual": cal_cell(r.get("actual")), "consensus": cal_cell(r.get("consensus")), "previous": cal_cell(r.get("previous"))})
    return out


def cal():
    today = dt.date.fromisoformat(ny_today())
    days = [(today + dt.timedelta(days=i)).isoformat() for i in range(5)]
    bust = int(time.time() // 300)
    def one(day):
        # Nasdaq files each day's events one date late (date=D+1 returns D); Amber checked this against Forex Factory
        ask = (dt.date.fromisoformat(day) + dt.timedelta(days=1)).isoformat()
        try:
            return parse_cal_day(nq(f"calendar/economicevents?date={ask}&_={bust}", 300), day)
        except Exception:
            return None
    with ThreadPoolExecutor(5) as ex:
        got = list(ex.map(one, days))
    if all(g is None for g in got):
        raise ValueError("Nasdaq's economic calendar didn't answer; try again in a few minutes")
    rows = sorted((r for g in got if g for r in g), key=lambda r: (r["day"], r["time"] is None, (r["time"] or "").zfill(5)))
    return {"rows": rows, "missed": [d for d, g in zip(days, got) if g is None and dt.date.fromisoformat(d).weekday() < 5]}  # a quiet weekend isn't a failure


# ---------- TOP: market headlines merged from public RSS feeds (titles and links only) ----------
CNBC_RSS = lambda i: f"https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id={i}"
NEWS_FEEDS = {  # chosen by probing ~40 candidates for freshness; MarketWatch's real-time feeds (a year stale), GlobeNewswire, BLS, Treasury, Reuters etc. were dead or blocked
    "ALL": [("CNBC", CNBC_RSS(100003114)), ("WSJ", "https://feeds.content.dowjones.io/public/rss/RSSMarketsMain"),
            ("MarketWatch", "https://feeds.content.dowjones.io/public/rss/mw_topstories"), ("FT", "https://www.ft.com/markets?format=rss"),
            ("Bloomberg", "https://feeds.bloomberg.com/markets/news.rss"), ("Nasdaq", "https://www.nasdaq.com/feed/rssoutbound?category=Markets"),
            ("Benzinga", "https://www.benzinga.com/feed"), ("Seeking Alpha", "https://seekingalpha.com/market_currents.xml"),
            ("Investing.com", "https://www.investing.com/rss/market_overview.rss"), ("NYT", "https://rss.nytimes.com/services/xml/rss/nyt/Business.xml"),
            ("Guardian", "https://www.theguardian.com/uk/business/rss")],
    "WIRE": [("Benzinga", "https://www.benzinga.com/feed"), ("Seeking Alpha", "https://seekingalpha.com/market_currents.xml"),
             ("PR Newswire", "https://www.prnewswire.com/rss/financial-services-latest-news/financial-services-latest-news-list.rss"),
             ("Nasdaq", "https://www.nasdaq.com/feed/rssoutbound?category=Stocks"), ("Investing.com", "https://www.investing.com/rss/market_overview.rss")],
    "TECH": [("CNBC", CNBC_RSS(19854910)), ("WSJ", "https://feeds.content.dowjones.io/public/rss/RSSWSJD"),
             ("Bloomberg", "https://feeds.bloomberg.com/technology/news.rss"), ("FT", "https://www.ft.com/technology?format=rss")],
    "ECON": [("CNBC", CNBC_RSS(20910258)), ("Bloomberg", "https://feeds.bloomberg.com/economics/news.rss"),
             ("FT", "https://www.ft.com/global-economy?format=rss")],
    "POLICY": [("Federal Reserve", "https://www.federalreserve.gov/feeds/press_all.xml"), ("Fed (FOMC)", "https://www.federalreserve.gov/feeds/press_monetary.xml"),
               ("ECB", "https://www.ecb.europa.eu/rss/press.html"), ("Bank of England", "https://www.bankofengland.co.uk/rss/news")],
}


def parse_feed(text, source):
    """RSS 2.0 or Atom -> [{title, url, source, time}]; items without a title or an http(s) link are dropped."""
    root = ET.fromstring(text.encode("utf-8"))
    atom = "{http://www.w3.org/2005/Atom}"
    out = []
    for it in root.iter(atom + "entry") if root.tag == atom + "feed" else root.iter("item"):
        title = html.unescape((it.findtext("title") or it.findtext(atom + "title") or "")).strip()
        link = (it.findtext("link") or "").strip() or next((l.get("href") for l in it.findall(atom + "link") if l.get("href")), "")
        stamp = it.findtext("pubDate") or it.findtext(atom + "updated") or it.findtext(atom + "published") or ""
        try:
            t = email.utils.parsedate_to_datetime(stamp).timestamp()
        except (TypeError, ValueError):
            try:
                t = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
            except ValueError:
                t = 0
        if title and re.match(r"^https?://", link):
            out.append({"title": " ".join(title.split()), "url": link, "source": source, "time": t})
    return out


def merge_news(lists, limit=80):
    """Newest first; when two feeds carry the same headline the newest copy stays."""
    seen, out = set(), []
    for item in sorted((i for l in lists for i in l), key=lambda i: -i["time"]):
        key = re.sub(r"[^a-z0-9]+", " ", item["title"].lower()).strip()
        if key and key not in seen:
            seen.add(key)
            out.append(item)
    return out[:limit]


GENERIC_WORDS = {"advanced", "american", "global", "general", "united", "first", "national", "international", "capital", "new", "north", "south", "western",
                 "eastern", "vaneck", "ishares", "invesco", "vanguard", "spdr", "proshares", "direxion", "ultrapro", "wisdomtree"}
NAME_SUFFIX = re.compile(r",?\s+(Inc\.?|Corp\.?|Corporation|Holdings?|Ltd\.?|plc|Co\.?|Company|Group|PBC|N\.V\.|S\.A\.|ETF|Trust|Class [A-Z]|Common Stock|Ordinary Shares|Common Shares)\b.*$", re.I)


LEGAL_SUFFIX = re.compile(r",?\s+(Inc\.?|Corp\.?|Corporation|Ltd\.?|plc|Co\.?|Company|PBC|N\.V\.|S\.A\.|Class [A-Z]|Common Stock|Ordinary Shares|Common Shares)\b.*$", re.I)


def name_key(name):
    """A phrase headlines would use for a company: 'NVIDIA Corporation' -> 'NVIDIA', 'Arm Holdings plc' -> 'Arm Holdings'."""
    for suffix in (NAME_SUFFIX, LEGAL_SUFFIX):  # heavy strip first; if that leaves nothing distinctive, strip only legal forms
        words = suffix.sub("", name or "").strip(" ,.").split()
        if not words:
            continue
        first = words[0].split(".")[0]
        if len(first) >= 5 and first.lower() not in GENERIC_WORDS:
            return first
        if len(words) >= 2:
            return " ".join(words)
    return None


def mentions(title, ticker, name):
    """Whole-word uppercase ticker (>= 2 letters), or the company's name, in a headline."""
    if len(ticker) >= 2 and re.search(rf"(?<![A-Za-z0-9]){re.escape(ticker)}(?![A-Za-z0-9])", title):
        return True
    key = name_key(name)
    return bool(key and re.search(rf"\b{re.escape(key)}\b", title, re.I))


def read_feeds(feeds):
    def one(feed):
        try:
            return feed[0], parse_feed(fetch(feed[1], 30, parse=str), feed[0])
        except Exception:
            return feed[0], None  # one dead feed must not blank the screen
    with ThreadPoolExecutor(12) as ex:
        return list(ex.map(one, feeds))


def pool_feeds():
    seen, out = set(), []
    for g in ("ALL", "WIRE", "TECH"):
        for f in NEWS_FEEDS[g]:
            if f[1] not in seen:
                seen.add(f[1])
                out.append(f)
    return out


def news(group, watch=None, symbol=None):
    """group: a NEWS_FEEDS key. watch: comma list of tickers -> headlines that mention any. symbol: one ticker -> its Yahoo feed + mentions."""
    group = (group or "ALL").upper()
    if group not in NEWS_FEEDS:
        raise ValueError("news group must be one of " + ", ".join(NEWS_FEEDS))
    if symbol or watch:
        syms = [symbol] if symbol else [x for x in watch.split(",") if x][:40]
        syms = [x.upper() for x in syms if SYMBOL.match(x)]
        if not syms:
            raise ValueError("no valid symbols")
        with ThreadPoolExecutor(8) as ex:
            names = dict(zip(syms, [q.get("name", "") for q in ex.map(quote, syms)]))
        feeds = pool_feeds() + ([("Yahoo Finance", f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={urllib.parse.quote(syms[0])}&region=US&lang=en-US")] if symbol else [])
        res = read_feeds(feeds)
        hit = lambda i: any(mentions(i["title"], t, names.get(t, "")) for t in syms if re.match(r"^[A-Z]+$", t))
        lists = [[i for i in r if hit(i) or n == "Yahoo Finance"] for n, r in res if r]  # Yahoo's per-ticker feed is on-topic by construction
        limit = 60
    else:
        res = read_feeds(NEWS_FEEDS[group])
        lists, limit = [r for _, r in res if r], 100
    items = merge_news(lists, limit)
    if not items and not any(r for _, r in res):
        raise ValueError("None of the news feeds answered; try again in a minute")
    return {"group": group, "items": items, "missed": [n for n, r in res if not r], "sources": sum(1 for _, r in res if r), "of": len(res)}


def route(path, qs):
    arg = lambda k, default="": qs.get(k, [default])[0]
    if path == "/api/chart":
        return yahoo(arg("symbol"), arg("range", "6mo"), arg("interval", "1d"))
    if path == "/api/quotes":
        symbols = [s for s in arg("symbols").split(",") if s][:50]
        with ThreadPoolExecutor(8) as ex:
            return list(ex.map(quote, symbols))
    if path == "/api/search":
        return search(arg("q"))
    if path == "/api/financials":
        return financials(arg("symbol"))
    if path == "/api/yields":
        return yields()
    if path == "/api/backtest":
        return backtest(arg("symbol"), arg("fast", "20"), arg("slow", "50"))
    if path == "/api/filings":
        return filings(arg("symbol"))
    if path == "/api/insiders":
        return insiders(arg("symbol"))
    if path == "/api/holders":
        return holders(arg("symbol"))
    if path == "/api/options":
        return options(arg("symbol"), arg("date"))
    if path == "/api/fomc":
        return fomc()
    if path == "/api/cbrates":
        return cbrates()
    if path == "/api/cot":
        return cot()
    flat = {k: v[0] for k, v in qs.items()}
    if path == "/api/eqs":
        return eqs(flat)
    if path == "/api/anr":
        return anr(arg("symbol"))
    if path == "/api/ee":
        return ee(arg("symbol"))
    if path == "/api/ern":
        return ern(arg("date"))
    if path == "/api/dvd":
        return dvd(arg("symbol"))
    if path == "/api/btmm":
        return btmm()
    if path == "/api/auct":
        return auct()
    if path == "/api/cal":
        return cal()
    if path == "/api/news":
        return news(arg("group"), arg("watch"), arg("symbol"))
    if path == "/api/config":
        return {"alpaca": ALPACA}
    if path == "/api/des":
        return describe(arg("symbol"))
    if path == "/api/movers":
        return movers(arg("type", "most_actives"))
    if path == "/api/eco":
        return economy()
    if path == "/api/fx":
        return fetch("https://api.frankfurter.dev/v1/latest?base=USD&symbols=EUR,GBP,JPY,CHF,CAD,AUD,CNY,INR", 300)
    return None


def api_response(raw_path):
    """(status, JSON bytes) for an /api/* request. Shared by the local server and the Vercel function."""
    u = urllib.parse.urlparse(raw_path)
    try:
        data = route(u.path, urllib.parse.parse_qs(u.query))
    except Exception as e:
        return 502, json.dumps({"error": str(e)}).encode()
    if data is None:
        return 404, b'{"error":"not found"}'
    return 200, json.dumps(data).encode()


class H(BaseHTTPRequestHandler):
    def reply(self, code, body, ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/":
            return self.reply(200, (HERE / "public" / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/pricing.js":
            return self.reply(200, (HERE / "public" / "pricing.js").read_bytes(), "text/javascript; charset=utf-8")
        code, body = api_response(self.path)
        self.reply(code, body)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    # assert-based self-check for the input guard (the only security boundary here)
    assert SYMBOL.match("^GSPC") and SYMBOL.match("GC=F") and not SYMBOL.match("A&range=1d") and not SYMBOL.match("")
    # backtest: signal turns long at close 2 (no look-ahead), so strategy earns 2 -> 5 = 2.5x; flat series earns nothing
    bt = sma_backtest([1, 1, 1, 2, 3, 4, 5], 2, 3)
    assert bt["trades"] == 1 and abs(bt["strategy"][-1] - 2.5) < 1e-9 and bt["hold"][-1] == 5, bt
    assert sma_backtest([5] * 10, 2, 3)["strategy_return"] == 0
    # eco: a missing month must be skipped, not compared against the wrong month
    gap = {(2024, 10): 100.0, (2025, 9): 103.0, (2025, 10): 110.0, (2025, 11): 104.0, (2025, 12): 104.5}
    yoy = transform(gap, "yoy")
    assert len(yoy) == 1 and yoy[0][0] == "2025-10" and abs(yoy[0][1] - 10) < 1e-9, yoy
    assert transform({(2025, 12): 5.0, (2026, 1): 7.0, (2026, 3): 9.0}, "diff") == [("2026-01", 2.0)]
    per = {"pre": {"start": 100, "end": 200}, "regular": {"start": 200, "end": 300}, "post": {"start": 300, "end": 400}}
    bars = [{"time": 150, "close": 101.0}, {"time": 190, "close": 102.0}, {"time": 250, "close": 99.0}, {"time": 350, "close": 98.0}]
    pre = extended(per, bars, 100.0, 195)
    assert pre["session"] == pre["ext_session"] == "pre" and pre["ext_price"] == 102.0 and abs(pre["ext_pct"] - 2) < 1e-9, pre
    assert extended(per, bars, 100.0, 250) == {"session": "regular"}
    assert extended(per, bars, 100.0, 500)["ext_price"] == 98.0 and extended(per, [], 100.0, 195) == {"session": "pre"}
    assert trade_kind("Sale at price 352.26") == "sell" and trade_kind("Purchase at price 10") == "buy" and trade_kind("") == "other"
    # a ticker with no bars yet must still return its price, not crash
    _orig_fetch = fetch
    try:
        globals()["fetch"] = lambda *a, **k: {"chart": {"result": [{"meta": {"symbol": "X", "regularMarketPrice": 5.0, "chartPreviousClose": 4.0, "currency": "USD"}, "indicators": {"quote": [{}]}}]}}
        CACHE.clear(); nb = yahoo("X", "1d", "1m")
        assert nb["price"] == 5.0 and nb["candles"] == [] and abs(nb["pct"] - 25) < 1e-9, nb
    finally:
        globals()["fetch"] = _orig_fetch; CACHE.clear()
    assert [s for _, s in zq_symbols(3, 1795171347)] == ["ZQX26.CBT", "ZQZ26.CBT", "ZQF27.CBT"], zq_symbols(3, 1795171347)  # Nov 2026 wraps into Jan 2027
    nan = float("nan")
    cb = cb_summary([("US", "2026-01-01", 3.0), ("US", "2026-02-01", nan), ("US", "2026-03-01", 3.25), ("US", "2026-04-01", 3.25), ("XM", "2026-01-01", 2.0)])
    assert cb[0]["rate"] == 3.25 and cb[0]["changed"] == "2026-03-01" and cb[0]["prior"] == 3.0, cb  # NaN gap must not count as a change
    assert cb[1]["changed"] is None
    mk = lambda c, d, l, s: {"cftc_contract_market_code": c, "report_date_as_yyyy_mm_dd": d + "T00:00:00.000", "noncomm_positions_long_all": str(l), "noncomm_positions_short_all": str(s), "open_interest_all": "1000"}
    ct = cot_rows([mk("088691", "2026-11-03", 100, 40), mk("088691", "2026-11-10", 130, 40), mk("088691", "2026-11-10", 130, 40)])
    assert ct[0]["net"] == 90 and ct[0]["chg"] == 30 and ct[0]["history"] == [60, 90], ct  # duplicate rows collapse
    # ---- ported-screen checks (pure functions, fixed inputs) ----
    assert pnum("$1,234.5") == 1234.5 and pnum("2.9%") == 2.9 and pnum("N/A") is None and pnum(None) is None
    assert amount("10B") == 10e9 and amount("2.5K") == 2500 and amount("1,000") == 1000 and amount("x") is None and amount("") is None
    rows = [{"ticker": t, "name": t, "price": p, "changePct": c, "volume": 1, "marketCap": m, "sector": s, "country": "United States"}
            for t, p, c, m, s in (("A", 10, 1.0, 5e9, "Technology"), ("B", 20, -2.0, 50e9, "Technology"), ("C", 30, 3.0, None, "Technology"), ("D", 40, 0.5, 300e9, "Energy"))]
    assert [r["ticker"] for r in eqs_screen(rows, eqs_filters({"preset": "TECH LARGE"}))["rows"]] == ["B"]  # C has no market cap; A (5B) is under LARGE (10B); D is Energy
    assert [r["ticker"] for r in eqs_screen(rows, eqs_filters({"preset": "GAINERS"}))["rows"]] == ["A", "D"]  # cap >= 300M, price >= 5, change >= 0; biggest gain first (B falls, C has no cap)
    asc = eqs_screen(rows, eqs_filters({"sort": "marketCap", "dir": "asc"}))["rows"]
    assert [r["ticker"] for r in asc] == ["A", "B", "D", "C"], [r["ticker"] for r in asc]  # missing values sort last either way
    desc = eqs_screen(rows, eqs_filters({"sort": "marketCap"}))["rows"]
    assert [r["ticker"] for r in desc] == ["D", "B", "A", "C"], [r["ticker"] for r in desc]
    h = [{"exDate": d, "amount": 0.25, "type": "Cash"} for d in ("2026-08-14", "2026-05-15", "2026-02-14", "2025-11-14")]
    sm = summarize_dividends(h, 100.0, "2026-11-20")
    assert sm["frequency"] == "Quarterly" and sm["perYear"] == 4 and sm["indicatedAnnual"] == 1.0 and sm["yieldPct"] == 1.0, sm
    assert abs(sm["trailing12m"] - 0.75) < 1e-9 and sm["lastExDate"] == "2026-08-14" and sm["nextExDate"] is None, sm
    stopped = summarize_dividends([{"exDate": "2024-01-10", "amount": 1.0, "type": "Cash"}, {"exDate": "2023-10-10", "amount": 1.0, "type": "Cash"}], 50.0, "2026-11-20")
    assert stopped["frequency"] == "No recent dividend" and stopped["yieldPct"] is None, stopped
    fut = summarize_dividends([{"exDate": "2026-12-01", "amount": 0.3, "type": "Cash"}] + h, 100.0, "2026-11-20")
    assert fut["nextExDate"] == "2026-12-01" and fut["nextAmount"] == 0.3, fut
    assert summarize_dividends([], 10.0, "2026-11-20")["frequency"] == "Doesn't pay"
    nf = nyfed_row({"refRates": [{"effectiveDate": "2026-11-17", "percentRate": 3.92}, {"effectiveDate": "2026-11-18", "percentRate": 3.9, "targetRateFrom": 3.75, "targetRateTo": 4.0}]})
    assert nf["rate"] == 3.9 and nf["prev"] == 3.92 and nf["changeBp"] == -2 and nf["targetTo"] == 4.0, nf
    tr = [{"date": "2026-11-19", "values": {"13 WEEKS COUPON EQUIVALENT": 4.26}}, {"date": "2026-11-18", "values": {"13 WEEKS COUPON EQUIVALENT": 4.2}}]
    assert day_row(tr, "13 WEEKS COUPON EQUIVALENT")["changeBp"] == 6 and day_row(tr, "nope") is None
    ar = auction_row({"type": "Bill", "term": "13-Week", "highDiscountRate": "4.160", "auctionDate": "2026-11-17T00:00:00", "bidToCoverRatio": "2.9", "cusip": "X"})
    assert ar["rate"] == 4.16 and ar["rateKind"] == "discount rate" and ar["auction"] == "2026-11-17" and ar["name"] == "13-week bill", ar
    sp = split_auctions([{"type": "Note", "term": "10-Year", "auctionDate": "2026-11-20T00:00:00", "cusip": "N", "offeringAmount": "39000000000"},
                         {"type": "Bill", "term": "13-Week", "auctionDate": "2026-11-17T00:00:00", "cusip": "X"}],
                        [{"type": "Bill", "term": "13-Week", "highDiscountRate": "4.1", "auctionDate": "2026-11-17T00:00:00", "cusip": "X"}], "2026-11-20")
    assert [r["cusip"] for r in sp["upcoming"]] == ["N"] and [r["cusip"] for r in sp["recent"]] == ["X"], sp  # held auctions leave "upcoming"
    assert auction_row({"type": "Bill", "originalSecurityTerm": "17-Week", "highRate": "4.050", "competitiveAuctionCloseDate": "2026-11-19T00:00:00"})["rate"] == 4.05
    assert auction_row({"type": "Note", "term": "10-Year", "competitiveAuctionCloseDate": "2026-11-19T00:00:00"})["auction"] == "2026-11-19"  # TreasuryDirect's current field name
    assert parse_cal_day({"data": {"rows": [{"gmt": "08:30", "eventName": "CPI &amp; core", "actual": "&nbsp;", "country": "United States"}]}}, "2026-11-20")[0]["event"] == "CPI & core"
    try:
        parse_cal_day({}, "2026-11-20")
        raise SystemExit("parse_cal_day must reject a response without rows")
    except ValueError:
        pass
    for bad in ("../x", "AAPL&x=1", "TOOLONGX", ""):
        try:
            us_ticker(bad)
            raise SystemExit("us_ticker accepted " + repr(bad))
        except ValueError:
            pass
    rss = """<rss><channel>
      <item><title>Fed &amp; markets &#8217;s day</title><link>https://a.example/1</link><pubDate>Fri, 20 Nov 2026 11:00:00 GMT</pubDate></item>
      <item><title>No link here</title><pubDate>Fri, 20 Nov 2026 11:00:00 GMT</pubDate></item>
      <item><title>Bad link</title><link>javascript:alert(1)</link><pubDate>Fri, 20 Nov 2026 11:00:00 GMT</pubDate></item>
      <item><title>Same headline</title><link>https://a.example/2</link><pubDate>Fri, 20 Nov 2026 09:00:00 GMT</pubDate></item></channel></rss>"""
    a = parse_feed(rss, "A")
    assert [i["title"] for i in a] == ["Fed & markets \u2019s day", "Same headline"], a  # entities decoded; link-less and non-http items dropped
    b = parse_feed("<rss><channel><item><title>same headline!</title><link>https://b.example/2</link><pubDate>Fri, 20 Nov 2026 10:00:00 GMT</pubDate></item></channel></rss>", "B")
    m = merge_news([a, b])
    assert [i["source"] for i in m] == ["A", "B"] and len(m) == 2, m  # duplicate title: the newer (B, 10:00) copy replaces A's 09:00 copy
    atom = parse_feed('<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>T</title><link href="https://c.example/x"/><updated>2026-11-20T10:00:00Z</updated></entry></feed>', "C")
    assert atom[0]["url"] == "https://c.example/x" and atom[0]["time"] > 0, atom
    assert name_key("NVIDIA Corporation") == "NVIDIA" and name_key("Advanced Micro Devices, Inc.") == "Advanced Micro Devices", name_key("Advanced Micro Devices, Inc.")
    assert name_key("Meta Platforms, Inc.") == "Meta Platforms" and name_key("Amazon.com, Inc.") == "Amazon" and name_key("VanEck Semiconductor ETF") == "VanEck Semiconductor"
    assert name_key("Anthropic, PBC Class A Common Stock") == "Anthropic" and name_key("") is None and name_key("ARK Innovation ETF") == "ARK Innovation"
    assert mentions("Nvidia stock hits new low", "NVDA", "NVIDIA Corporation") and mentions("TSLA jumps 5%", "TSLA", "Tesla, Inc.")
    assert mentions("Advanced Micro Devices surges", "AMD", "Advanced Micro Devices, Inc.") and not mentions("Advanced materials rally", "AMD", "Advanced Micro Devices, Inc.")
    assert not mentions("Armed forces rally", "ARM", "Arm Holdings plc") and not mentions("Wall Street harmless", "ARM", "Arm Holdings plc")  # tickers match whole words only
    assert mentions("Arm Holdings jumps", "ARM", "Arm Holdings plc") and not mentions("Apple pie recipe contest", "AAPL", "") 
    if ALPACA:  # the relay inherits our environment; it is the only process that sees the keys
        relay = subprocess.Popen(["node", str(HERE / "alpaca-relay.mjs")])
        atexit.register(relay.terminate)
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # so a plain `kill` also runs atexit
    else:
        print("Alpaca off: set APCA_API_KEY_ID and APCA_API_SECRET_KEY to enable IEX real-time stocks")
    print("http://127.0.0.1:8765")
    ThreadingHTTPServer(("127.0.0.1", 8765), H).serve_forever()
