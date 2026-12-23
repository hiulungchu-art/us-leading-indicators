#!/usr/bin/env python3
"""
Fetch high-frequency intraday US market & yield quotes → docs/live.json.

Pure Python stdlib (no pip dependencies). Designed for GitHub Actions cron
(e.g. every 15 min during US market hours) and manual runs.

Sources:
  1) Yahoo Finance v8 Chart API (query1 + query2 fallback) — intraday quotes + 15m sparkline
  2) Stooq CSV fallback for core indices & ETFs when Yahoo is rate-limited
  3) Derived live macro signals:
     - Live 10Y - 3M Treasury spread (^TNX - ^IRX)
     - Live NY Fed Probit 12m recession probability estimate
     - HYG / LQD intraday credit health ratio
     - Copper / Gold macro growth ratio
"""
from __future__ import annotations

import json
import math
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
OUT_PATH = DOCS / "live.json"

HKT = timezone(timedelta(hours=8))
NYFED_ALPHA = -0.5333
NYFED_BETA = -0.6330

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

SYMBOLS: list[dict[str, Any]] = [
    {"symbol": "^GSPC", "id": "SPX", "name_zh": "標普 500", "name_en": "S&P 500", "unit": "pts", "decimals": 2, "range": (1000, 30000), "stooq": "^spx"},
    {"symbol": "^IXIC", "id": "NDX", "name_zh": "納斯達克", "name_en": "NASDAQ", "unit": "pts", "decimals": 2, "range": (2000, 60000), "stooq": "^ndq"},
    {"symbol": "^RUT", "id": "RUT", "name_zh": "羅素 2000", "name_en": "Russell 2000", "unit": "pts", "decimals": 2, "range": (500, 10000)},
    {"symbol": "^VIX", "id": "VIX", "name_zh": "VIX 恐慌指數", "name_en": "CBOE VIX", "unit": "idx", "decimals": 2, "range": (5, 120), "invertColor": True},
    {"symbol": "^TNX", "id": "US10Y", "name_zh": "10年美債息", "name_en": "US 10Y Yield", "unit": "%", "decimals": 3, "range": (0.1, 15.0), "scale_check": True},
    {"symbol": "^IRX", "id": "US3M", "name_zh": "3個月美債息", "name_en": "US 3M Yield", "unit": "%", "decimals": 3, "range": (0.0, 15.0), "scale_check": True},
    {"symbol": "^FVX", "id": "US5Y", "name_zh": "5年美債息", "name_en": "US 5Y Yield", "unit": "%", "decimals": 3, "range": (0.0, 15.0), "scale_check": True},
    {"symbol": "^TYX", "id": "US30Y", "name_zh": "30年美債息", "name_en": "US 30Y Yield", "unit": "%", "decimals": 3, "range": (0.5, 15.0), "scale_check": True},
    {"symbol": "DX-Y.NYB", "id": "DXY", "name_zh": "美元指數", "name_en": "US Dollar Index", "unit": "idx", "decimals": 2, "range": (60, 160)},
    {"symbol": "HYG", "id": "HYG", "name_zh": "高收益債 ETF", "name_en": "HY Credit ETF", "unit": "USD", "decimals": 2, "range": (30, 150), "stooq": "hyg.us"},
    {"symbol": "LQD", "id": "LQD", "name_zh": "投資級債 ETF", "name_en": "IG Credit ETF", "unit": "USD", "decimals": 2, "range": (50, 200), "stooq": "lqd.us"},
    {"symbol": "GC=F", "id": "GOLD", "name_zh": "黃金期貨", "name_en": "Gold Futures", "unit": "USD", "decimals": 1, "range": (500, 15000)},
    {"symbol": "HG=F", "id": "COPPER", "name_zh": "銅期貨", "name_en": "Copper Futures", "unit": "USD/lb", "decimals": 3, "range": (1.0, 20.0)},
    {"symbol": "CL=F", "id": "WTI", "name_zh": "WTI 原油", "name_en": "WTI Crude", "unit": "USD", "decimals": 2, "range": (10.0, 300.0)},
]


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _http_get_text(url: str, timeout: int = 12) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json,text/csv,*/*",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _normalize_quote(
    spec: dict[str, Any],
    price: float,
    prev_close: float | None,
    source: str,
    market_state: str | None = None,
    market_ts: int | None = None,
    spark: list[float] | None = None,
) -> dict[str, Any] | None:
    p = float(price)
    pc = float(prev_close) if prev_close is not None else None
    if spec.get("scale_check") and p > 20.0:
        p = p / 10.0
        if pc is not None and pc > 20.0:
            pc = pc / 10.0
    lo, hi = spec["range"]
    if not (lo <= p <= hi) or math.isnan(p) or math.isinf(p):
        return None
    change = round(p - pc, 4) if pc is not None else None
    change_pct = round(((p - pc) / pc) * 100.0, 2) if (pc is not None and pc != 0) else None
    ts_iso = (
        datetime.fromtimestamp(market_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if market_ts
        else datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    return {
        "symbol": spec["symbol"],
        "id": spec["id"],
        "name_zh": spec["name_zh"],
        "name_en": spec["name_en"],
        "unit": spec["unit"],
        "decimals": spec["decimals"],
        "invertColor": bool(spec.get("invertColor")),
        "price": round(p, 4),
        "prevClose": round(pc, 4) if pc is not None else None,
        "change": change,
        "changePct": change_pct,
        "marketState": market_state,
        "timestamp": ts_iso,
        "spark": spark or [],
        "source": source,
    }


def fetch_yahoo_quote(spec: dict[str, Any]) -> dict[str, Any] | None:
    sym = urllib.parse.quote(spec["symbol"], safe="")
    hosts = ["query1.finance.yahoo.com", "query2.finance.yahoo.com"]
    for host in hosts:
        url = f"https://{host}/v8/finance/chart/{sym}?interval=15m&range=1d"
        try:
            payload = json.loads(_http_get_text(url, timeout=10))
            results = (payload.get("chart") or {}).get("result") or []
            if not results:
                continue
            res = results[0]
            meta = res.get("meta") or {}
            price = meta.get("regularMarketPrice")
            if price is None:
                continue
            prev = meta.get("chartPreviousClose") or meta.get("previousClose")
            quotes_arr = ((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
            spark = [round(float(v), 4) for v in quotes_arr if isinstance(v, (int, float))][-24:]
            norm = _normalize_quote(
                spec,
                price=float(price),
                prev_close=float(prev) if prev is not None else None,
                source="yahoo_v8",
                market_state=meta.get("marketState"),
                market_ts=meta.get("regularMarketTime"),
                spark=spark,
            )
            if norm:
                return norm
        except Exception as exc:
            print(f"  Yahoo {host} failed for {spec['symbol']}: {exc}", file=sys.stderr)
    return None


def fetch_stooq_quote(spec: dict[str, Any]) -> dict[str, Any] | None:
    stooq_sym = spec.get("stooq")
    if not stooq_sym:
        return None
    url = f"https://stooq.com/q/l/?s={urllib.parse.quote(stooq_sym)}&f=sd2t2ohlcv&h&e=csv"
    try:
        lines = [ln.strip() for ln in _http_get_text(url, timeout=10).splitlines() if ln.strip()]
        if len(lines) < 2:
            return None
        parts = lines[1].split(",")
        if len(parts) < 7 or parts[6] in ("N/D", ""):
            return None
        close_v = float(parts[6])
        open_v = float(parts[3]) if parts[3] not in ("N/D", "") else None
        return _normalize_quote(spec, price=close_v, prev_close=open_v, source="stooq_csv")
    except Exception as exc:
        print(f"  Stooq failed for {spec['symbol']}: {exc}", file=sys.stderr)
        return None


def compute_derived(quotes: dict[str, Any]) -> dict[str, Any]:
    tnx = quotes.get("^TNX")
    irx = quotes.get("^IRX")
    hyg = quotes.get("HYG")
    lqd = quotes.get("LQD")
    gold = quotes.get("GC=F")
    copper = quotes.get("HG=F")

    spread_10y_3m = None
    nyfed_live_pct = None
    if tnx and irx:
        spread_10y_3m = round(float(tnx["price"]) - float(irx["price"]), 4)
        z = NYFED_ALPHA + NYFED_BETA * spread_10y_3m
        nyfed_live_pct = round(max(0.0, min(100.0, _norm_cdf(z) * 100.0)), 2)

    hyg_lqd_ratio = None
    hyg_lqd_change_pct = None
    if hyg and lqd and lqd["price"]:
        hyg_lqd_ratio = round(float(hyg["price"]) / float(lqd["price"]), 4)
        if hyg.get("prevClose") and lqd.get("prevClose"):
            prev_r = float(hyg["prevClose"]) / float(lqd["prevClose"])
            hyg_lqd_change_pct = round(((hyg_lqd_ratio - prev_r) / prev_r) * 100.0, 2)

    copper_gold = None
    if copper and gold and gold["price"]:
        copper_gold = round((float(copper["price"]) * 1000.0) / float(gold["price"]), 3)

    return {
        "spread_10y_3m": spread_10y_3m,
        "nyfed_live_probit_pct": nyfed_live_pct,
        "hyg_lqd_ratio": hyg_lqd_ratio,
        "hyg_lqd_change_pct": hyg_lqd_change_pct,
        "copper_gold_ratio": copper_gold,
    }


def load_previous_live() -> dict[str, Any]:
    if not OUT_PATH.exists():
        return {}
    try:
        return json.loads(OUT_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def main() -> int:
    DOCS.mkdir(parents=True, exist_ok=True)
    prev = load_previous_live()
    prev_quotes = prev.get("quotes") or {}

    quotes: dict[str, Any] = {}
    errors: list[str] = []
    for spec in SYMBOLS:
        q = fetch_yahoo_quote(spec)
        if q is None:
            q = fetch_stooq_quote(spec)
        if q is not None:
            quotes[spec["symbol"]] = q
            print(f"OK {spec['symbol']:10s} {q['price']} ({q['changePct']}%) [{q['source']}]")
        else:
            errors.append(spec["symbol"])
            if spec["symbol"] in prev_quotes:
                kept = dict(prev_quotes[spec["symbol"]])
                kept["stale"] = True
                quotes[spec["symbol"]] = kept

    now_utc = datetime.now(timezone.utc)
    now_hkt = datetime.now(HKT)
    payload = {
        "fetched_at": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "fetched_at_hkt": now_hkt.strftime("%Y-%m-%d %H:%M:%S HKT"),
        "source": "github_actions_live",
        "quotes_count": len(quotes),
        "quotes": quotes,
        "derived": compute_derived(quotes),
        "errors": errors,
    }

    OUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {OUT_PATH} ({len(quotes)}/{len(SYMBOLS)} quotes, errors={len(errors)})")
    return 0 if quotes else 1


if __name__ == "__main__":
    raise SystemExit(main())
