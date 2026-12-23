#!/usr/bin/env python3
"""
Fetch US leading-indicator series from FRED → docs/data.json.

Supports:
  1) FRED API when FRED_API_KEY is set (preferred, more reliable)
  2) Keyless CSV download from fred.stlouisfed.org/graph/fredgraph.csv?id=SERIES

Merges docs/manual.json (Conference Board LEI, ISM PMI, confidence) into output.
Computes a transparent rule-based cycle badge (偏牛 / 偏熊 / 過渡).
"""
from __future__ import annotations

import json
import math
import re
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
MANUAL_PATH = DOCS / "manual.json"
OUT_PATH = DOCS / "data.json"
PUBLIC_PROBS_PATH = DOCS / "public_probs.json"
DATA_DIR = Path(__file__).resolve().parent / "data"

# NY Fed Treasury term-spread model (Estrella–Mishkin / NY Fed published chart).
# Parameters from Prob_Rec.pdf footnote (est. Jan 1959–Dec 2009).
NYFED_ALPHA = -0.5333
NYFED_BETA = -0.6330
NYFED_PAGE = "https://www.newyorkfed.org/research/capital_markets/ycfaq"
NYFED_PDF = "https://www.newyorkfed.org/medialibrary/media/research/capital_markets/Prob_Rec.pdf"

# Approx. history windows for sparklines (calendar days of lookback)
SERIES = {
    # 利率與殖利率曲線
    "T10Y2Y": {"label_zh": "2s10s 孳息曲線", "label_en": "2s10s yield curve", "unit": "pp", "lookback_days": 560, "freq": "d", "category": "rates", "higher_is_better": True},
    "T10Y3M": {"label_zh": "10年−3個月利差", "label_en": "10y−3m Treasury spread", "unit": "pp", "lookback_days": 560, "freq": "d", "category": "rates", "higher_is_better": True},
    "T10YFF": {"label_zh": "10年−聯邦基金", "label_en": "10y−Fed Funds", "unit": "pp", "lookback_days": 365, "freq": "d", "category": "rates", "higher_is_better": True},
    "DGS3MO": {"label_zh": "3個月美債殖利率", "label_en": "US 3M Treasury yield", "unit": "%", "lookback_days": 220, "freq": "d", "category": "rates", "higher_is_better": None},
    "DGS2": {"label_zh": "2年期美債殖利率", "label_en": "US 2Y Treasury yield", "unit": "%", "lookback_days": 220, "freq": "d", "category": "rates", "higher_is_better": None},
    "DGS5": {"label_zh": "5年期美債殖利率", "label_en": "US 5Y Treasury yield", "unit": "%", "lookback_days": 220, "freq": "d", "category": "rates", "higher_is_better": None},
    "DGS10": {"label_zh": "10年期美債殖利率", "label_en": "US 10Y Treasury yield", "unit": "%", "lookback_days": 220, "freq": "d", "category": "rates", "higher_is_better": None},
    "DGS30": {"label_zh": "30年期美債殖利率", "label_en": "US 30Y Treasury yield", "unit": "%", "lookback_days": 220, "freq": "d", "category": "rates", "higher_is_better": None},
    "DFF": {"label_zh": "有效聯邦基金利率", "label_en": "Effective Fed Funds", "unit": "%", "lookback_days": 365, "freq": "d", "category": "rates", "higher_is_better": None},
    # 流動性與貨幣供給
    "WALCL": {"label_zh": "聯儲總資產", "label_en": "Fed Total Assets", "unit": "M USD", "lookback_days": 540, "freq": "w", "category": "liquidity", "higher_is_better": True},
    "WTREGEN": {"label_zh": "美國財政部 TGA", "label_en": "Treasury General Account", "unit": "M USD", "lookback_days": 540, "freq": "w", "category": "liquidity", "higher_is_better": False},
    "RRPONTSYD": {"label_zh": "隔夜逆回購 ON RRP", "label_en": "Overnight Reverse Repo", "unit": "B USD", "lookback_days": 540, "freq": "d", "category": "liquidity", "higher_is_better": False},
    "M2SL": {"label_zh": "M2 貨幣供給", "label_en": "M2 Money Supply", "unit": "B USD", "lookback_days": 800, "freq": "m", "category": "liquidity", "higher_is_better": True},
    # 通脹與實質利率
    "DFII10": {"label_zh": "10年 TIPS 實質利率", "label_en": "10Y Real Yield (TIPS)", "unit": "%", "lookback_days": 365, "freq": "d", "category": "inflation", "higher_is_better": False},
    "T10YIE": {"label_zh": "10年預期通脹率", "label_en": "10Y Breakeven Inflation", "unit": "%", "lookback_days": 365, "freq": "d", "category": "inflation", "higher_is_better": None},
    "CPIAUCSL": {"label_zh": "美國 CPI 物價指數", "label_en": "Headline CPI Index", "unit": "index", "lookback_days": 800, "freq": "m", "category": "inflation", "higher_is_better": False},
    "PCEPILFE": {"label_zh": "核心 PCE 物價指數", "label_en": "Core PCE Price Index", "unit": "index", "lookback_days": 800, "freq": "m", "category": "inflation", "higher_is_better": False},
    # 信用與市場壓力
    "BAMLH0A0HYM2": {"label_zh": "美高收益OAS", "label_en": "US HY OAS", "unit": "%", "lookback_days": 365, "freq": "d", "category": "credit", "higher_is_better": False},
    "VIXCLS": {"label_zh": "VIX 波動率指數", "label_en": "CBOE VIX", "unit": "index", "lookback_days": 365, "freq": "d", "category": "credit", "higher_is_better": False},
    "NFCI": {"label_zh": "芝加哥聯儲金融狀況", "label_en": "Chicago Fed NFCI", "unit": "index", "lookback_days": 365, "freq": "w", "category": "credit", "higher_is_better": False},
    "STLFSI4": {"label_zh": "聖路易斯金融壓力", "label_en": "St. Louis Fed FSI", "unit": "index", "lookback_days": 365, "freq": "w", "category": "credit", "higher_is_better": False},
    "SP500": {"label_zh": "標普500", "label_en": "S&P 500", "unit": "index", "lookback_days": 420, "freq": "d", "category": "credit", "higher_is_better": True},
    # 勞動市場
    "ICSA": {"label_zh": "初領失業救濟", "label_en": "Initial jobless claims", "unit": "claims", "lookback_days": 240, "freq": "w", "category": "labor", "higher_is_better": False},
    "IC4WSA": {"label_zh": "初領4週平均", "label_en": "Claims 4-week avg", "unit": "claims", "lookback_days": 240, "freq": "w", "category": "labor", "higher_is_better": False},
    "UNRATE": {"label_zh": "失業率", "label_en": "Unemployment rate", "unit": "%", "lookback_days": 730, "freq": "m", "category": "labor", "higher_is_better": False},
    "SAHMREALTIME": {"label_zh": "薩姆規則衰退指標", "label_en": "Sahm Rule indicator", "unit": "pp", "lookback_days": 730, "freq": "m", "category": "labor", "higher_is_better": False},
    "PAYEMS": {"label_zh": "非農就業", "label_en": "Nonfarm payrolls", "unit": "thou", "lookback_days": 730, "freq": "m", "category": "labor", "higher_is_better": True},
    # 樓市與實體景氣
    "PERMIT": {"label_zh": "建築許可", "label_en": "Building permits", "unit": "SAAR thou", "lookback_days": 800, "freq": "m", "category": "housing", "higher_is_better": True},
    "HOUST": {"label_zh": "房屋開工", "label_en": "Housing starts", "unit": "SAAR thou", "lookback_days": 800, "freq": "m", "category": "housing", "higher_is_better": True},
    "INDPRO": {"label_zh": "工業生產指數", "label_en": "Industrial production", "unit": "index", "lookback_days": 800, "freq": "m", "category": "housing", "higher_is_better": True},
    "UMCSENT": {"label_zh": "密歇根消費者信心", "label_en": "Michigan sentiment", "unit": "index", "lookback_days": 730, "freq": "m", "category": "housing", "higher_is_better": True},
    "CFNAIMA3": {"label_zh": "芝加哥聯儲活動指數(3M)", "label_en": "Chicago Fed CFNAI-MA3", "unit": "index", "lookback_days": 730, "freq": "m", "category": "housing", "higher_is_better": True},
}

HKT = timezone(timedelta(hours=8))


DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_re_ym = re.compile(r"^\d{4}-\d{2}$")
USER_AGENT = "us-leading-indicators/1.0 (GitHub Pages; educational; +https://github.com/hiulungchu-art/us-leading-indicators)"

# Set after first confirmed FRED HTML/maintenance response; skip further FRED hits in this run.
_FRED_MAINTENANCE = False


# Sanity ranges: reject HTML-parse artifacts (e.g. CSS "400") and other garbage.
VALUE_RANGES: dict[str, tuple[float, float]] = {
    "T10Y2Y": (-10.0, 10.0),
    "T10YFF": (-15.0, 15.0),
    "T10Y3M": (-15.0, 15.0),
    "DGS3MO": (0.0, 25.0),
    "DGS2": (0.0, 25.0),
    "DGS5": (0.0, 25.0),
    "DGS10": (0.0, 25.0),
    "DGS30": (0.0, 25.0),
    "DFF": (0.0, 30.0),
    "WALCL": (1_000_000.0, 20_000_000.0),
    "WTREGEN": (0.0, 5_000_000.0),
    "RRPONTSYD": (0.0, 5_000.0),
    "M2SL": (5_000.0, 50_000.0),
    "DFII10": (-5.0, 15.0),
    "T10YIE": (-2.0, 10.0),
    "CPIAUCSL": (100.0, 600.0),
    "PCEPILFE": (50.0, 400.0),
    "ICSA": (50_000.0, 2_000_000.0),
    "IC4WSA": (50_000.0, 2_000_000.0),
    "BAMLH0A0HYM2": (0.0, 30.0),
    "VIXCLS": (5.0, 120.0),
    "NFCI": (-5.0, 10.0),
    "STLFSI4": (-5.0, 15.0),
    "SAHMREALTIME": (-1.0, 15.0),
    "CFNAIMA3": (-10.0, 10.0),
    "PERMIT": (200.0, 5000.0),
    "HOUST": (200.0, 5000.0),
    "INDPRO": (50.0, 200.0),
    "UMCSENT": (20.0, 120.0),
    "SP500": (100.0, 50_000.0),
    "UNRATE": (0.0, 30.0),
    "PAYEMS": (50_000.0, 300_000.0),
    "RECPROUSM156N": (0.0, 100.0),
}


def _looks_like_html(text: str) -> bool:
    head = text.lstrip()[:300].lower()
    return (
        head.startswith("<!doctype")
        or head.startswith("<html")
        or "<html" in head
        or "site maintenance" in head
        or "fonts.googleapis.com" in head
    )


def _http_get(url: str, timeout: int = 60) -> tuple[bytes, str]:
    """GET bytes + content-type. Raises if body looks like an HTML error/maintenance page."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/csv,application/json,*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        raw = resp.read()
    # Soft content-type check: FRED CSV sometimes omits type; always sniff body.
    text_head = raw[:800].decode("utf-8", errors="replace")
    if "text/html" in ctype or _looks_like_html(text_head):
        raise RuntimeError(f"HTML response (not data) from {url.split('?', 1)[0]} ctype={ctype!r}")
    return raw, ctype


def _parse_fred_csv_text(series_id: str, raw: str) -> list[tuple[str, float]]:
    """Parse FRED-style CSV; require DATE/observation_date header and YYYY-MM-DD dates."""
    if _looks_like_html(raw):
        raise RuntimeError(f"{series_id}: got HTML instead of CSV")
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if len(lines) < 2:
        raise RuntimeError(f"{series_id}: empty CSV")
    header = lines[0].lower()
    # Real FRED CSV starts with observation_date,<id> or DATE,<id>
    if not (
        header.startswith("observation_date")
        or header.startswith("date,")
        or header.startswith('"observation_date"')
        or header.startswith('"date"')
    ):
        raise RuntimeError(f"{series_id}: bad CSV header {lines[0][:80]!r}")
    if series_id.upper() not in lines[0].upper() and "DATE" not in lines[0].upper() and "observation_date" not in header:
        # header may be DATE,VALUE without series id — still OK if date-like
        pass
    out: list[tuple[str, float]] = []
    lo_hi = VALUE_RANGES.get(series_id)
    for ln in lines[1:]:
        parts = ln.split(",")
        if len(parts) < 2:
            continue
        d, v = parts[0].strip().strip('"'), parts[1].strip().strip('"')
        if not DATE_RE.match(d):
            continue  # skip non-date rows (never treat HTML fragments as dates)
        if not v or v.upper() == ".":
            continue
        try:
            fv = float(v)
        except ValueError:
            continue
        if lo_hi is not None and not (lo_hi[0] <= fv <= lo_hi[1]):
            continue
        out.append((d, fv))
    if not out:
        raise RuntimeError(f"{series_id}: no valid numeric observations in CSV")
    return out


def _validate_points(series_id: str, points: list[tuple[str, float]]) -> list[tuple[str, float]]:
    lo_hi = VALUE_RANGES.get(series_id)
    out: list[tuple[str, float]] = []
    for d, v in points:
        if not DATE_RE.match(d):
            continue
        if lo_hi is not None and not (lo_hi[0] <= v <= lo_hi[1]):
            continue
        out.append((d, v))
    if not out:
        raise RuntimeError(f"{series_id}: all observations failed sanity checks")
    return out


def clamp_recession_pct(value: float, label: str = "recession_pct") -> float:
    """Recession probabilities must be 0–100. Never allow HTML '400' artifacts through."""
    v = float(value)
    if not (0.0 <= v <= 100.0) or math.isnan(v) or math.isinf(v):
        raise RuntimeError(f"{label}: value {v!r} outside 0–100")
    return v


def fetch_csv_series(series_id: str, start: str | None = None) -> list[tuple[str, float]]:
    """Keyless FRED graph CSV (+ mirror). Returns [(date_iso, value), ...] oldest→newest."""
    global _FRED_MAINTENANCE
    if _FRED_MAINTENANCE:
        raise RuntimeError(f"{series_id}: skipped — FRED site maintenance this run")
    params = {"id": series_id}
    if start:
        params["cosd"] = start
    qs = urllib.parse.urlencode(params)
    urls = [
        "https://fred.stlouisfed.org/graph/fredgraph.csv?" + qs,
        "https://fred.mino.mobi/?" + qs,
    ]
    errors: list[str] = []
    for url in urls:
        try:
            raw, _ctype = _http_get(url, timeout=12)
            return _parse_fred_csv_text(series_id, raw.decode("utf-8", errors="replace"))
        except Exception as e:
            err = str(e)
            errors.append(f"{url.split('?',1)[0]}: {e}")
            if "HTML response" in err or "maintenance" in err.lower():
                _FRED_MAINTENANCE = True
                # Don't burn minutes on curl/mino once FRED itself is in maintenance.
                raise RuntimeError(f"{series_id}: CSV fetch failed — " + " | ".join(errors)) from e
    # curl --http1.1 sometimes bypasses flaky stacks (only when not clearly maintenance)
    try:
        return _curl_fred_csv(series_id, start=start, timeout=12)
    except Exception as e:
        errors.append(f"curl: {e}")
    raise RuntimeError(f"{series_id}: CSV fetch failed — " + " | ".join(errors))


def fetch_api_series(series_id: str, api_key: str, start: str | None = None) -> list[tuple[str, float]]:
    global _FRED_MAINTENANCE
    if _FRED_MAINTENANCE:
        raise RuntimeError(f"{series_id}: skipped — FRED site maintenance this run")
    params = {
        "series_id": series_id,
        "api_key": api_key,
        "file_type": "json",
        "sort_order": "asc",
    }
    if start:
        params["observation_start"] = start
    url = "https://api.stlouisfed.org/fred/series/observations?" + urllib.parse.urlencode(params)
    raw, ctype = _http_get(url)
    text = raw.decode("utf-8", errors="replace")
    if _looks_like_html(text) or "text/html" in ctype:
        _FRED_MAINTENANCE = True
        raise RuntimeError(f"{series_id}: API returned HTML (maintenance?)")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"{series_id}: API JSON parse failed: {e}") from e
    if "error_code" in data or "error_message" in data:
        raise RuntimeError(f"{series_id}: API error {data.get('error_code')} {data.get('error_message')}")
    obs = data.get("observations") or []
    out: list[tuple[str, float]] = []
    lo_hi = VALUE_RANGES.get(series_id)
    for o in obs:
        v = (o.get("value") or "").strip()
        d = (o.get("date") or "").strip()
        if not DATE_RE.match(d):
            continue
        if not v or v == ".":
            continue
        try:
            fv = float(v)
        except ValueError:
            continue
        if lo_hi is not None and not (lo_hi[0] <= fv <= lo_hi[1]):
            continue
        out.append((d, fv))
    if not out:
        raise RuntimeError(f"{series_id}: API returned no valid observations")
    return out


def start_for(lookback_days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=lookback_days + 14)).strftime("%Y-%m-%d")


def sparkline(points: list[tuple[str, float]], max_n: int = 60) -> list[dict[str, Any]]:
    if len(points) <= max_n:
        sel = points
    else:
        step = len(points) / max_n
        sel = [points[int(i * step)] for i in range(max_n - 1)] + [points[-1]]
    return [{"d": d, "v": round(v, 4)} for d, v in sel]


def _point_near_days_ago(points: list[tuple[str, float]], days_ago: int) -> tuple[str, float]:
    """Find the observation on or before (latest_date - days_ago) on FULL un-downsampled points."""
    if not points:
        raise ValueError("empty points")
    latest_dt = datetime.strptime(points[-1][0], "%Y-%m-%d")
    target = (latest_dt - timedelta(days=days_ago)).strftime("%Y-%m-%d")
    hit = points[0]
    for d, v in points:
        if d <= target:
            hit = (d, v)
        else:
            break
    return hit


def compute_series_metrics(points: list[tuple[str, float]], series_id: str) -> dict[str, Any]:
    """Exact multi-horizon deltas & range computed on raw points BEFORE sparkline downsampling."""
    if not points:
        return {}
    latest_d, latest_v = points[-1]
    prev_v = points[-2][1] if len(points) >= 2 else latest_v
    d1_date, d1m_v = _point_near_days_ago(points, 30)
    d3_date, d3m_v = _point_near_days_ago(points, 90)
    d4w_date, d4w_v = _point_near_days_ago(points, 28)

    def _pct(curr: float, base: float) -> float | None:
        if base == 0:
            return None
        return round(((curr - base) / abs(base)) * 100.0, 2)

    vals = [v for _, v in points]
    return {
        "prev_value": round(prev_v, 4),
        "delta_1obs": round(latest_v - prev_v, 4),
        "pct_1obs": _pct(latest_v, prev_v),
        "ref_1m_date": d1_date,
        "delta_1m": round(latest_v - d1m_v, 4),
        "pct_1m": _pct(latest_v, d1m_v),
        "ref_4w_date": d4w_date,
        "delta_4w": round(latest_v - d4w_v, 4),
        "pct_4w": _pct(latest_v, d4w_v),
        "ref_3m_date": d3_date,
        "delta_3m": round(latest_v - d3m_v, 4),
        "pct_3m": _pct(latest_v, d3m_v),
        "high_window": round(max(vals), 4),
        "low_window": round(min(vals), 4),
        "n_obs_raw": len(points),
    }


def trend_label(points: list[tuple[str, float]], series_id: str) -> str:
    """Short zh trend phrase from exact calendar-day change on raw points."""
    if len(points) < 2:
        return "資料不足"
    latest = points[-1][1]
    if series_id in ("ICSA", "IC4WSA", "NFCI", "STLFSI4"):
        ref = _point_near_days_ago(points, 28)[1]
    elif series_id in ("PERMIT", "HOUST", "UMCSENT", "UNRATE", "PAYEMS", "SAHMREALTIME", "CFNAIMA3"):
        ref = _point_near_days_ago(points, 62)[1]
    else:
        ref = _point_near_days_ago(points, 30)[1]
    delta = latest - ref
    eps = abs(ref) * 0.002 if ref else 0.01
    if series_id == "SAHMREALTIME":
        if latest >= 0.50:
            return "觸發衰退門檻 (≥0.50)"
        if latest >= 0.35:
            return "逼近警戒 (≥0.35)"
        return "安全區間 (<0.35)"
    if series_id in ("NFCI", "STLFSI4"):
        if latest > 0.5:
            return "顯著收緊／高壓"
        if latest > 0.0:
            return "高於平均壓力"
        return "寬鬆／低壓力" if delta <= 0.05 else "仍寬鬆但略收緊"
    if series_id == "CFNAIMA3":
        if latest <= -0.70:
            return "低於衰退門檻 (≤−0.70)"
        if latest < 0:
            return "低於趨勢增長"
        return "高於趨勢增長"
    if series_id in ("ICSA", "IC4WSA", "BAMLH0A0HYM2", "UNRATE", "VIXCLS"):
        # higher = worse for cycle
        thr = (
            0.02 if series_id == "BAMLH0A0HYM2"
            else 1000 if "ICS" in series_id
            else 1.5 if series_id == "VIXCLS"
            else 0.05
        )
        if delta > max(eps, thr):
            return "惡化 ↑"
        if delta < -max(eps, thr):
            return "改善 ↓"
        return "大致平穩"
    if series_id in ("T10Y2Y", "T10YFF", "T10Y3M"):
        if latest < 0:
            return "倒掛" if delta <= 0 else "仍倒掛但收窄"
        if delta < -0.05:
            return "走平／收窄"
        if delta > 0.05:
            return "走陡"
        return "正斜率穩定"
    if series_id in ("DFF", "DGS3MO", "DGS2", "DGS5", "DGS10", "DGS30", "DFII10", "T10YIE"):
        if abs(delta) < 0.05:
            return "大致持平"
        return "上升" if delta > 0 else "下降"
    if series_id in ("WALCL", "M2SL", "INDPRO"):
        if delta > abs(ref) * 0.005:
            return "擴張 ↑"
        if delta < -abs(ref) * 0.005:
            return "收縮 ↓"
        return "大致平穩"
    if series_id in ("WTREGEN", "RRPONTSYD"):
        if delta > max(eps, abs(ref) * 0.02):
            return "回籠 ↑"
        if delta < -max(eps, abs(ref) * 0.02):
            return "釋放 ↓"
        return "大致平穩"
    if series_id in ("CPIAUCSL", "PCEPILFE"):
        if delta > abs(ref) * 0.004:
            return "升溫 ↑"
        if delta < -abs(ref) * 0.001:
            return "回落 ↓"
        return "溫和"
    if series_id == "PAYEMS":
        if delta > 50:
            return "就業增加"
        if delta < -50:
            return "就業減少"
        return "變化不大"
    # higher better: SP500, PERMIT, HOUST, UMCSENT
    if delta > max(eps, abs(ref) * 0.01):
        return "上升 ↑"
    if delta < -max(eps, abs(ref) * 0.01):
        return "回落 ↓"
    return "大致平穩"


def format_value(series_id: str, v: float) -> str:
    if series_id in ("ICSA", "IC4WSA"):
        return f"{int(round(v)):,}"
    if series_id in ("WALCL", "WTREGEN"):
        return f"{v/1000.0:,.0f}B"
    if series_id in ("M2SL", "RRPONTSYD"):
        return f"{v:,.1f}"
    if series_id in ("PERMIT", "HOUST", "PAYEMS"):
        return f"{v:,.0f}"
    if series_id in ("SP500", "CPIAUCSL", "PCEPILFE", "INDPRO"):
        return f"{v:,.2f}"
    if series_id in (
        "T10Y2Y", "T10Y3M", "T10YFF", "DGS3MO", "DGS2", "DGS5", "DGS10", "DGS30",
        "DFF", "DFII10", "T10YIE", "BAMLH0A0HYM2", "UNRATE", "SAHMREALTIME",
        "NFCI", "STLFSI4", "CFNAIMA3", "VIXCLS",
    ):
        return f"{v:.2f}"
    return f"{v:.1f}"


def load_manual() -> dict[str, Any]:
    if not MANUAL_PATH.exists():
        return {"indicators": {}, "notes": ""}
    with MANUAL_PATH.open(encoding="utf-8") as f:
        data = json.load(f)
    today = datetime.now(HKT).date()
    for _k, ind in (data.get("indicators") or {}).items():
        if not isinstance(ind, dict):
            continue
        ref_str = str(ind.get("released") or ind.get("date") or "").strip()
        age_days = None
        try:
            if DATE_RE.match(ref_str):
                age_days = max(0, (today - datetime.strptime(ref_str, "%Y-%m-%d").date()).days)
            elif _re_ym.match(ref_str):
                age_days = max(0, (today - datetime.strptime(ref_str + "-15", "%Y-%m-%d").date()).days)
        except Exception:
            age_days = None
        ind["age_days"] = age_days
        ind["is_stale"] = bool(age_days is not None and age_days > 45)
    return data



def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _monthly_avg_last_complete(points: list[tuple[str, float]]) -> tuple[str, float] | None:
    """Latest calendar month with at least one obs that is not the current incomplete month when possible."""
    from collections import defaultdict

    by_m: dict[str, list[float]] = defaultdict(list)
    for d, v in points:
        by_m[d[:7]].append(v)
    if not by_m:
        return None
    months = sorted(by_m.keys())
    now_ym = datetime.now(timezone.utc).strftime("%Y-%m")
    # Prefer last fully closed month when current month has data too
    if months[-1] == now_ym and len(months) >= 2:
        ym = months[-2]
    else:
        ym = months[-1]
    avg = sum(by_m[ym]) / len(by_m[ym])
    return ym, avg


def parse_nyfed_pdf() -> dict[str, Any] | None:
    """Best-effort parse of official Prob_Rec.pdf for printed probability + as-of."""
    try:
        raw, _ctype = _http_get(NYFED_PDF, timeout=45)
    except Exception as e:
        print(f"  NY Fed PDF fetch failed: {e}", file=sys.stderr)
        return None
    # Prefer pdftotext if present
    txt = ""
    try:
        import subprocess
        import tempfile

        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
            f.write(raw)
            pdf_path = f.name
        r = subprocess.run(
            ["pdftotext", "-layout", pdf_path, "-"],
            capture_output=True,
            timeout=30,
        )
        Path(pdf_path).unlink(missing_ok=True)
        if r.returncode == 0:
            txt = r.stdout.decode("utf-8", errors="replace")
    except Exception:
        txt = ""
    if not txt:
        # crude binary extract of printable runs
        txt = re.sub(rb"[^\x20-\x7e\n]+", b" ", raw).decode("ascii", errors="ignore")

    # e.g. "Sep 2027 = 12.7587%"  (horizon label year) and "through Sep 2026" / "Updated 04-Oct-2026"
    prob_m = re.search(
        r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+(\d{4})\s*=\s*([0-9]+(?:\.[0-9]+)?)\s*%",
        txt,
    )
    # data-through month often appears near "data through"
    through_m = re.search(
        r"data through\s+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+(\d{4})",
        txt,
        re.I,
    )
    updated_m = re.search(
        r"Updated\s+(\d{1,2})-([A-Za-z]{3})-(\d{4})",
        txt,
    )
    spread_m = re.search(
        r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+(\d{4})\s*=\s*(-?[0-9]+(?:\.[0-9]+)?)\s*(?!\s*%)",
        txt,
    )
    if not prob_m:
        return None
    mon = {
        "Jan": "01", "Feb": "02", "Mar": "03", "Apr": "04", "May": "05", "Jun": "06",
        "Jul": "07", "Aug": "08", "Sep": "09", "Oct": "10", "Nov": "11", "Dec": "12",
    }
    # Probability chart labels the *horizon* month (data month + 12m)
    horizon_mon, horizon_year, prob_s = prob_m.group(1), prob_m.group(2), prob_m.group(3)
    value_pct = clamp_recession_pct(round(float(prob_s), 4), "nyfed_pdf")
    if through_m:
        data_ym = f"{through_m.group(2)}-{mon[through_m.group(1)]}"
    else:
        # infer: horizon − 12 months
        hy, hm = int(horizon_year), int(mon[horizon_mon])
        hm -= 12
        while hm <= 0:
            hm += 12
            hy -= 1
        data_ym = f"{hy}-{hm:02d}"
    updated = None
    if updated_m:
        um = {k.lower(): v for k, v in {
            "jan": "01", "feb": "02", "mar": "03", "apr": "04", "may": "05", "jun": "06",
            "jul": "07", "aug": "08", "sep": "09", "oct": "10", "nov": "11", "dec": "12",
        }.items()}
        updated = f"{updated_m.group(3)}-{um[updated_m.group(2).lower()]}-{int(updated_m.group(1)):02d}"
    spread = float(spread_m.group(3)) if spread_m else None
    return {
        "value_pct": value_pct,
        "date": data_ym,
        "horizon_label": f"{horizon_mon} {horizon_year}",
        "updated_on_source": updated,
        "spread_pp": spread,
        "fetch_method": "nyfed_pdf",
    }


def compute_nyfed_from_fred(api_key: str | None) -> dict[str, Any]:
    """Apply published NY Fed probit to FRED T10Y3M monthly average (not our invention)."""
    start = (datetime.now(timezone.utc) - timedelta(days=400)).strftime("%Y-%m-%d")
    points = None
    src = "fred"
    errors: list[str] = []
    if api_key:
        try:
            points = fetch_api_series("T10Y3M", api_key, start=start)
            src = "fred_api"
        except Exception as e:
            errors.append(f"api:{e}")
    if points is None:
        try:
            points = fetch_csv_series("T10Y3M", start=start)
            src = "fred_csv"
        except Exception as e:
            errors.append(f"csv:{e}")
    if points is None:
        try:
            points = fetch_h15_treasury_spreads()["T10Y3M"]
            src = "fed_h15_derived"
        except Exception as e:
            errors.append(f"h15:{e}")
    if points is None:
        # eco3min / local mirror via history loader
        try:
            monthly, tag = _load_t10y3m_history(api_key)
            # synthesize points from monthly averages (mid-month date)
            points = [(f"{ym}-15", v) for ym, v in sorted(monthly.items()) if ym >= start[:7]]
            src = tag
        except Exception as e:
            errors.append(f"mirror:{e}")
    if not points:
        raise RuntimeError("T10Y3M unavailable: " + "; ".join(errors))
    points = _validate_points("T10Y3M", points)
    got = _monthly_avg_last_complete(points)
    if not got:
        raise RuntimeError("T10Y3M: no monthly average")
    ym, spread = got
    z = NYFED_ALPHA + NYFED_BETA * spread
    value_pct = round(_norm_cdf(z) * 100.0, 4)
    clamp_recession_pct(value_pct, "nyfed_probit")
    # horizon = data month + 12m
    y, m = int(ym[:4]), int(ym[5:7])
    m += 12
    while m > 12:
        m -= 12
        y += 1
    months = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    return {
        "value_pct": value_pct,
        "date": ym,
        "horizon_label": f"{months[m]} {y}",
        "spread_pp": round(spread, 5),
        "updated_on_source": None,
        "fetch_method": f"nyfed_probit_t10y3m:{src}",
        "fred_spread_id": "T10Y3M",
        "parameters": {"alpha": NYFED_ALPHA, "beta": NYFED_BETA},
    }


def fetch_ny_fed_prob(api_key: str | None) -> dict[str, Any]:
    """
    Primary public model: NY Fed 12-month-ahead recession probability from 10y−3m spread.
    Prefer official PDF print; fall back to same published formula on FRED/mirror T10Y3M.
    PDF alone is enough when FRED is in maintenance.
    """
    computed = None
    computed_err = None
    try:
        computed = compute_nyfed_from_fred(api_key)
        clamp_recession_pct(computed["value_pct"], "nyfed_probit")
    except Exception as e:
        computed_err = str(e)
        print(f"  NY Fed probit/FRED unavailable: {e}", file=sys.stderr)

    pdf = None
    try:
        pdf = parse_nyfed_pdf()
    except Exception as e:
        print(f"  NY Fed PDF parse error: {e}", file=sys.stderr)

    if pdf is None and computed is None:
        raise RuntimeError(
            "ny_fed_prob unavailable "
            f"(probit={computed_err!r}, pdf=None)"
        )

    if pdf and computed:
        chosen = {**computed, **{k: v for k, v in pdf.items() if v is not None}}
        chosen["probit_crosscheck_pct"] = computed["value_pct"]
        if abs(pdf["value_pct"] - computed["value_pct"]) < 0.5:
            chosen["fetch_method"] = "nyfed_pdf+probit_check"
        else:
            chosen["fetch_method"] = "nyfed_pdf"
            chosen["note_divergence"] = True
    elif pdf:
        chosen = dict(pdf)
        chosen.setdefault("fetch_method", "nyfed_pdf")
    else:
        chosen = dict(computed)

    value_pct = clamp_recession_pct(float(chosen["value_pct"]), "ny_fed")
    date = str(chosen.get("date") or "")
    if not re.match(r"^\d{4}-\d{2}$", date) and not DATE_RE.match(date):
        raise RuntimeError(f"ny_fed_prob: bad date {date!r}")

    out = {
        "id": "ny_fed_yield_curve",
        "primary": True,
        "value_pct": round(value_pct, 2),
        "value_pct_raw": float(value_pct),
        "date": date[:7] if len(date) >= 7 else date,
        "horizon_label": chosen.get("horizon_label"),
        "model_name": "NY Fed — Probability of US Recession Predicted by Treasury Spread (10y−3m)",
        "model_name_zh": "紐約聯儲 · 國債期限利差衰退概率（10年−3個月，12個月前瞻）",
        "source_url": NYFED_PAGE,
        "chart_pdf_url": NYFED_PDF,
        "fred_related_url": "https://fred.stlouisfed.org/series/T10Y3M",
        "updated_on_source": chosen.get("updated_on_source"),
        "spread_pp": chosen.get("spread_pp"),
        "fetch_method": chosen.get("fetch_method"),
        "parameters": {"alpha": NYFED_ALPHA, "beta": NYFED_BETA, "sample": "1959-01 to 2009-12"},
        "note_zh": "公開模型（NY Fed / Estrella–Mishkin 類期限利差 probit），非本站預測、非投資建議。官方 CSV/XLS 目前未提供；數值來自官方 PDF 圖表及／或以 FRED T10Y3M 月均套用其公開參數。",
        "note_en": "Published NY Fed model, not this site's forecast. Not investment advice.",
    }
    if chosen.get("probit_crosscheck_pct") is not None:
        out["probit_crosscheck_pct"] = chosen["probit_crosscheck_pct"]
    return out


def fetch_chauvet_piger(api_key: str | None) -> dict[str, Any]:
    """Secondary: FRED RECPROUSM156N — smoothed *current* recession probability (Chauvet–Piger)."""
    start = (datetime.now(timezone.utc) - timedelta(days=800)).strftime("%Y-%m-%d")
    points = None
    method = "fred_csv_or_api"
    errors: list[str] = []
    if api_key:
        try:
            points = fetch_api_series("RECPROUSM156N", api_key, start=start)
            method = "fred_api"
        except Exception as e:
            errors.append(f"api:{e}")
    if points is None:
        try:
            points = fetch_csv_series("RECPROUSM156N", start=start)
            method = "fred_csv"
        except Exception as e:
            errors.append(f"csv:{e}")
    if points is None:
        local = DATA_DIR / "RECPROUSM156N.csv"
        if local.exists():
            pts = _load_csv_pairs(local)
            points = _validate_points("RECPROUSM156N", pts)
            method = "local_fred_cache"
    if not points:
        raise RuntimeError("RECPROUSM156N unavailable: " + "; ".join(errors))
    d, v = points[-1]
    value_pct = clamp_recession_pct(float(v), "chauvet_piger")
    if not DATE_RE.match(d):
        raise RuntimeError(f"RECPROUSM156N: bad date {d!r}")
    return {
        "id": "chauvet_piger_smoothed",
        "primary": False,
        "value_pct": round(value_pct, 2),
        "value_pct_raw": float(value_pct),
        "date": d[:7],
        "observation_date": d,
        "model_name": "Smoothed U.S. Recession Probabilities (Chauvet–Piger)",
        "model_name_zh": "平滑美國衰退概率（Chauvet–Piger，當前狀態）",
        "source_url": "https://fred.stlouisfed.org/series/RECPROUSM156N",
        "fred_id": "RECPROUSM156N",
        "note_zh": "公開模型：估計「而家是否處於衰退」嘅平滑概率，唔係 12 個月前瞻。非本站預測、非投資建議。",
        "note_en": "Published nowcast-style smoothed probability (not 12m-ahead). Not this site's forecast.",
        "fetch_method": method,
    }



# Pre-crash / pre-recession anchors for public-model comparison (not invented dates).
# Values = nearest month on/before target; NY Fed = published α/β × T10Y3M monthly avg.
CRASH_PROB_ANCHORS: list[dict[str, Any]] = [
    {
        "episode_id": "1990_recession",
        "label_zh": "1990 衰退前（~6個月）",
        "label_en": "1990 recession −6m",
        "role": "before_nber_~6m",
        "target_ym": "1990-01",
        "context_zh": "NBER 1990-07→1991-03",
        "show_in_main_table": True,
    },
    {
        "episode_id": "1990_recession",
        "label_zh": "1990 NBER 開始月",
        "label_en": "1990 NBER start",
        "role": "near_nber_start",
        "target_ym": "1990-07",
        "context_zh": "NBER 開始",
        "show_in_main_table": True,
    },
    {
        "episode_id": "2000_02_dotcom",
        "label_zh": "科網 · 股峰前~6個月",
        "label_en": "Dot-com −6m before equity peak",
        "role": "before_equity_peak_~6m",
        "target_ym": "1999-09",
        "context_zh": "標普高峰約 2000-03；NBER 2001-03→2001-11",
        "show_in_main_table": True,
    },
    {
        "episode_id": "2000_02_dotcom",
        "label_zh": "科網 · NBER 前~6個月",
        "label_en": "Dot-com −6m before NBER",
        "role": "before_nber_~6m",
        "target_ym": "2000-09",
        "context_zh": "NBER 2001-03 前約半年",
        "show_in_main_table": True,
    },
    {
        "episode_id": "2007_09_gfc",
        "label_zh": "金融海嘯 · 股峰前~6個月",
        "label_en": "GFC −6m before equity peak",
        "role": "before_equity_peak_~6m",
        "target_ym": "2007-04",
        "context_zh": "標普高峰約 2007-10；NBER 2007-12→2009-06",
        "show_in_main_table": True,
    },
    {
        "episode_id": "2007_09_gfc",
        "label_zh": "金融海嘯 · 股峰附近",
        "label_en": "GFC near equity peak",
        "role": "near_equity_peak",
        "target_ym": "2007-10",
        "context_zh": "股峰附近、NBER 前約 2 個月",
        "show_in_main_table": True,
    },
    {
        "episode_id": "2020_covid",
        "label_zh": "COVID · 股峰前~6個月",
        "label_en": "COVID −6m before equity peak",
        "role": "before_equity_peak_~6m",
        "target_ym": "2019-08",
        "context_zh": "標普高峰約 2020-02-19；NBER 2020-02→2020-04",
        "show_in_main_table": True,
    },
    {
        "episode_id": "1987_black_monday",
        "label_zh": "1987 黑色星期一前~6個月（事後套用）",
        "label_en": "1987 Black Monday −6m (retrospective)",
        "role": "before_crash_~6m",
        "target_ym": "1987-04",
        "context_zh": "股災 1987-10-19；非 NBER 衰退。當時未有而家呢份 NY Fed 公開圖表；用同一套公開 α/β 事後套用（參數樣本 1959–2009 含 1987）。",
        "retrospective_nyfed": True,
        "show_in_main_table": True,
    },
    # Chauvet–Piger rises into recessions (nowcast) — secondary rows
    {
        "episode_id": "2000_02_dotcom",
        "label_zh": "科網 · 衰退早期（CP）",
        "label_en": "Dot-com early recession (CP)",
        "role": "early_recession_cp",
        "target_ym": "2001-06",
        "context_zh": "Chauvet–Piger 進入衰退後上升（而家狀態，非 12m 前瞻）",
        "show_in_main_table": False,
        "cp_rising_row": True,
    },
    {
        "episode_id": "2007_09_gfc",
        "label_zh": "金融海嘯 · 衰退早期（CP）",
        "label_en": "GFC early recession (CP)",
        "role": "early_recession_cp",
        "target_ym": "2008-06",
        "context_zh": "Chauvet–Piger 進入衰退後上升",
        "show_in_main_table": False,
        "cp_rising_row": True,
    },
    {
        "episode_id": "2020_covid",
        "label_zh": "COVID · 衰退月（CP）",
        "label_en": "COVID recession month (CP)",
        "role": "early_recession_cp",
        "target_ym": "2020-03",
        "context_zh": "Chauvet–Piger 急升至極高（而家狀態）",
        "show_in_main_table": False,
        "cp_rising_row": True,
    },
]


def _monthly_averages(points: list[tuple[str, float]]) -> dict[str, float]:
    from collections import defaultdict

    by_m: dict[str, list[float]] = defaultdict(list)
    for d, v in points:
        by_m[d[:7]].append(v)
    return {ym: sum(vs) / len(vs) for ym, vs in by_m.items()}


def _nearest_ym(series: dict[str, float], target_ym: str) -> tuple[str, float] | None:
    keys = [k for k in series if k <= target_ym]
    if not keys:
        return None
    k = keys[-1]
    return k, series[k]


def _load_csv_pairs(path: Path, date_col_hint: str | None = None) -> list[tuple[str, float]]:
    raw = path.read_text(encoding="utf-8", errors="replace")
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if len(lines) < 2:
        raise RuntimeError(f"{path}: empty")
    header = [h.strip() for h in lines[0].split(",")]
    # pick date col and value col
    date_i, val_i = 0, 1
    if date_col_hint and date_col_hint in header:
        date_i = header.index(date_col_hint)
    for i, h in enumerate(header):
        hu = h.upper()
        if hu in ("OBSERVATION_DATE", "DATE") or h.lower() == "date":
            date_i = i
        elif hu not in ("OBSERVATION_DATE", "DATE") and h.lower() != "date" and i != date_i:
            val_i = i
    # if 2 cols, value is the other
    if len(header) == 2:
        val_i = 1 - date_i
    out: list[tuple[str, float]] = []
    for ln in lines[1:]:
        parts = ln.split(",")
        if len(parts) <= max(date_i, val_i):
            continue
        d, v = parts[date_i].strip(), parts[val_i].strip()
        if not v or v == ".":
            continue
        try:
            out.append((d, float(v)))
        except ValueError:
            continue
    if not out:
        raise RuntimeError(f"{path}: no numeric rows")
    return out


def _curl_fred_csv(series_id: str, start: str | None = None, end: str | None = None, timeout: int = 45) -> list[tuple[str, float]]:
    """FRED graph CSV via curl --http1.1 (more reliable than urllib on some hosts)."""
    import subprocess

    params = {"id": series_id}
    if start:
        params["cosd"] = start
    if end:
        params["coed"] = end
    url = "https://fred.stlouisfed.org/graph/fredgraph.csv?" + urllib.parse.urlencode(params)
    r = subprocess.run(
        ["curl", "--http1.1", "-sL", "--max-time", str(timeout), "-A", "us-leading-indicators/1.0", url],
        capture_output=True,
        timeout=timeout + 5,
    )
    if r.returncode != 0 or not r.stdout:
        raise RuntimeError(f"curl {series_id} failed rc={r.returncode}")
    text = r.stdout.decode("utf-8", errors="replace")
    return _parse_fred_csv_text(series_id, text)


def _load_t10y3m_history(api_key: str | None) -> tuple[dict[str, float], str]:
    """Monthly averages of T10Y3M for NY Fed reconstruction. Returns (ym→spread, source_tag)."""
    errors: list[str] = []
    if api_key:
        try:
            pts = fetch_api_series("T10Y3M", api_key, start="1982-01-01")
            return _monthly_averages(pts), "fred_api"
        except Exception as e:
            errors.append(f"api:{e}")
    try:
        raw, _ctype = _http_get("https://eco3min.fr/dataset/yield-curve-10y-3m.csv", timeout=45)
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = DATA_DIR / "T10Y3M_mirror.csv"
        tmp.write_bytes(raw)
        pts = _load_csv_pairs(tmp)
        return _monthly_averages(pts), "eco3min_fred_mirror"
    except Exception as e:
        errors.append(f"eco:{e}")
    local = DATA_DIR / "T10Y3M_mirror.csv"
    if local.exists():
        pts = _load_csv_pairs(local)
        return _monthly_averages(pts), "local_mirror_cache"
    try:
        pts = _curl_fred_csv("T10Y3M", start="1982-01-01", timeout=25)
        return _monthly_averages(pts), "fred_csv_curl"
    except Exception as e:
        errors.append(f"curl:{e}")
    raise RuntimeError("T10Y3M history unavailable: " + "; ".join(errors))



def _load_recpro_history(api_key: str | None) -> tuple[dict[str, float], str]:
    """RECPROUSM156N monthly map."""
    errors: list[str] = []
    if api_key:
        try:
            pts = fetch_api_series("RECPROUSM156N", api_key, start="1967-01-01")
            return {d[:7]: v for d, v in pts}, "fred_api"
        except Exception as e:
            errors.append(f"api:{e}")
    local = DATA_DIR / "RECPROUSM156N.csv"
    if local.exists():
        pts = _load_csv_pairs(local)
        series = {d[:7]: v for d, v in pts}
        try:
            tip = _curl_fred_csv("RECPROUSM156N", start="2024-01-01", timeout=25)
            for d, v in tip:
                series[d[:7]] = v
            lines = ["observation_date,RECPROUSM156N"] + [
                f"{ym}-01,{series[ym]}" for ym in sorted(series)
            ]
            local.write_text("\n".join(lines) + "\n", encoding="utf-8")
            return series, "local_fred_cache+tip_curl"
        except Exception as e:
            errors.append(f"curl_tip:{e}")
            return series, "local_fred_cache"
    chunks = [
        ("1967-01-01", "1989-12-31"),
        ("1990-01-01", "2009-12-31"),
        ("2010-01-01", "2026-12-31"),
    ]
    merged: list[tuple[str, float]] = []
    try:
        for a, b in chunks:
            merged.extend(_curl_fred_csv("RECPROUSM156N", start=a, end=b, timeout=40))
        if merged:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            lines = ["observation_date,RECPROUSM156N"] + [f"{d},{v}" for d, v in merged]
            (DATA_DIR / "RECPROUSM156N.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
            return {d[:7]: v for d, v in merged}, "fred_csv_curl_chunked"
    except Exception as e:
        errors.append(f"curl:{e}")
    raise RuntimeError("RECPROUSM156N history unavailable: " + "; ".join(errors))



def build_crash_comparisons(
    api_key: str | None,
    ny_live: dict[str, Any] | None,
    cp_live: dict[str, Any] | None,
) -> dict[str, Any]:
    """
    Dated 而家 vs 大股災／衰退前 comparison for NY Fed (reconstructed) + Chauvet–Piger.
    Site rule risk is intentionally omitted from historical crash % (not calibrated).
    """
    t10, t10_src = _load_t10y3m_history(api_key)
    rec, rec_src = _load_recpro_history(api_key)

    rows: list[dict[str, Any]] = []

    # Current row — prefer live published figures
    now_ny = None
    if ny_live and ny_live.get("value_pct") is not None:
        now_ny = {
            "available": True,
            "value_pct": round(float(ny_live["value_pct"]), 2),
            "value_pct_raw": float(ny_live.get("value_pct_raw", ny_live["value_pct"])),
            "obs_ym": ny_live.get("date"),
            "spread_pp": ny_live.get("spread_pp"),
            "method": ny_live.get("fetch_method") or "live",
            "source_note": "Official NY Fed chart / same published α/β",
        }
    now_cp = None
    if cp_live and cp_live.get("value_pct") is not None:
        now_cp = {
            "available": True,
            "value_pct": round(float(cp_live["value_pct"]), 2),
            "value_pct_raw": float(cp_live.get("value_pct_raw", cp_live["value_pct"])),
            "obs_ym": cp_live.get("date"),
            "method": cp_live.get("fetch_method") or "live",
            "source_note": "FRED RECPROUSM156N",
        }
    rows.append(
        {
            "id": "now",
            "episode_id": "now",
            "label_zh": "而家",
            "label_en": "Now",
            "role": "current",
            "target_ym": (ny_live or {}).get("date") or (cp_live or {}).get("date"),
            "context_zh": "最新公開模型讀數",
            "show_in_main_table": True,
            "ny_fed": now_ny or {"available": False, "reason": "live_ny_unavailable"},
            "chauvet_piger": now_cp or {"available": False, "reason": "live_cp_unavailable"},
        }
    )

    for a in CRASH_PROB_ANCHORS:
        ym = a["target_ym"]
        ny_hit = _nearest_ym(t10, ym)
        cp_hit = _nearest_ym(rec, ym)
        ny_obj: dict[str, Any]
        if ny_hit:
            obs_ym, spread = ny_hit
            z = NYFED_ALPHA + NYFED_BETA * spread
            pct = _norm_cdf(z) * 100.0
            ny_obj = {
                "available": True,
                "value_pct": round(pct, 2),
                "value_pct_raw": round(pct, 4),
                "obs_ym": obs_ym,
                "target_ym": ym,
                "spread_pp": round(spread, 5),
                "method": "nyfed_probit_t10y3m_monthly_avg",
                "parameters": {"alpha": NYFED_ALPHA, "beta": NYFED_BETA, "sample": "1959-01 to 2009-12"},
                "retrospective": bool(a.get("retrospective_nyfed")),
                "source_note": "Published NY Fed α/β × FRED T10Y3M monthly average (not invented)",
            }
        else:
            ny_obj = {"available": False, "reason": "no_t10y3m", "target_ym": ym}

        cp_obj: dict[str, Any]
        if cp_hit:
            obs_ym, val = cp_hit
            cp_obj = {
                "available": True,
                "value_pct": round(float(val), 2),
                "value_pct_raw": float(val),
                "obs_ym": obs_ym,
                "target_ym": ym,
                "method": "fred_RECPROUSM156N",
                "source_note": "FRED RECPROUSM156N (smoothed; revises)",
            }
        else:
            cp_obj = {"available": False, "reason": "no_recpro", "target_ym": ym}

        rows.append(
            {
                "id": f"{a['episode_id']}__{a['role']}",
                "episode_id": a["episode_id"],
                "label_zh": a["label_zh"],
                "label_en": a["label_en"],
                "role": a["role"],
                "target_ym": ym,
                "context_zh": a.get("context_zh"),
                "show_in_main_table": bool(a.get("show_in_main_table", True)),
                "cp_rising_row": bool(a.get("cp_rising_row")),
                "ny_fed": ny_obj,
                "chauvet_piger": cp_obj,
            }
        )

    return {
        "title_zh": "而家 vs 大股災／衰退前",
        "title_en": "Now vs levels before major crashes / recessions",
        "methodology_zh": (
            "NY Fed：同一套公開 probit（α=−0.5333、β=−0.6330，樣本 1959-01–2009-12）"
            "套落 FRED T10Y3M 月均，計 12 個月前瞻衰退概率；「而家」優先用官方 PDF 圖表。"
            "Chauvet–Piger：FRED RECPROUSM156N 平滑「而家是否衰退」概率（會修訂）。"
            "錨點取目標月或之前最近一個月。數值唔會虛構。"
            "本站規則評估% 並非歷史校準／回測股災概率，故唔放入呢張對照表。"
        ),
        "methodology_en": (
            "NY Fed: published α/β on FRED T10Y3M monthly averages (12m-ahead); "
            "Now prefers official PDF. Chauvet–Piger: FRED RECPROUSM156N (nowcast; revises). "
            "Nearest month on/before each anchor. No invented numbers. "
            "Site rule risk % is not historically calibrated — omitted from this table."
        ),
        "sources": {
            "ny_fed_page": NYFED_PAGE,
            "ny_fed_pdf": NYFED_PDF,
            "t10y3m": "https://fred.stlouisfed.org/series/T10Y3M",
            "recpro": "https://fred.stlouisfed.org/series/RECPROUSM156N",
            "nber": "https://www.nber.org/research/data/us-business-cycle-expansions-and-contractions",
        },
        "fetch_sources": {"t10y3m": t10_src, "recpro": rec_src},
        "site_risk_note_zh": (
            "本站規則評估係領先指標投票映射，唔係概率校準、未做股災回測，"
            "所以對照表只放 NY Fed / Chauvet–Piger 公開模型。"
        ),
        "site_risk_note_en": (
            "Site rule risk is a transparent vote mapping — not a calibrated probability "
            "and not backtested to crashes. Crash history table covers published models only."
        ),
        "rows": rows,
        "generated_with": {
            "nyfed_alpha": NYFED_ALPHA,
            "nyfed_beta": NYFED_BETA,
        },
    }


def compute_site_risk(badge: dict[str, Any]) -> dict[str, Any]:
    """
    Map transparent vote score → 0–100 衰退／急挫風險%.

    Equal-weight mapping of each vote:
      +1 → 0%,  0 → 50%,  −1 → 100%
    Equivalent closed form:
      risk = 100 * (votes_cast − score) / (2 * votes_cast)
    Then clamp to [cap_min, cap_max] so we never imply false certainty of 0% or 100%.
    """
    votes = badge.get("votes") or []
    n = int(badge.get("votes_cast") or len(votes) or 0)
    score = int(badge.get("score") or 0)
    cap_min, cap_max = 5, 95
    components = []
    for v in votes:
        vote = int(v.get("vote") or 0)
        if vote > 0:
            r = 0.0
        elif vote < 0:
            r = 100.0
        else:
            r = 50.0
        components.append({"name": v.get("name"), "vote": vote, "risk_contrib": r, "detail": v.get("detail")})
    if n <= 0:
        raw = 50.0
        formula_used = "no_votes→50"
    else:
        raw = 100.0 * (n - score) / (2.0 * n)
        formula_used = "100*(n-score)/(2*n)"
    clamped = max(cap_min, min(cap_max, raw))
    return {
        "id": "site_rule_risk",
        "label_zh": "本站規則評估 · 衰退／急挫風險",
        "label_en": "Site rule-based recession/crash risk",
        "value_pct": round(clamped, 1),
        "value_pct_raw": round(raw, 4),
        "score": score,
        "votes_cast": n,
        "status": badge.get("status"),
        "status_en": badge.get("status_en"),
        "tone": badge.get("tone"),
        "cap_min": cap_min,
        "cap_max": cap_max,
        "formula_zh": (
            "各訊號票等權：+1→0%、0→50%、−1→100%，再平均；"
            f"等價式 risk = 100×(票數−得分)/(2×票數)，再夾喺 {cap_min}–{cap_max}。"
            "透明規則，非 ML、非 NY Fed 模型。"
        ),
        "formula_en": (
            "Equal-weight: +1→0%, 0→50%, −1→100%, then average; "
            f"equiv. 100*(n-score)/(2*n), clamped to [{cap_min},{cap_max}]. Not ML."
        ),
        "formula_used": formula_used,
        "components": components,
        "note_zh": "由本頁同一套領先指標投票映射而成，唔係概率校準、未做歷史股災回測，唔係投資建議。",
        "note_en": "Mapped from the same on-page votes — not a calibrated probability. Not investment advice.",
    }


def compute_badge(fred: dict[str, Any], manual: dict[str, Any]) -> dict[str, Any]:
    """
    Transparent rule-based status. Each signal votes +1 (偏牛), -1 (偏熊), 0 (中性).
    Documented in README.
    """
    votes: list[dict[str, Any]] = []

    def add(name: str, vote: int, detail: str) -> None:
        votes.append({"name": name, "vote": vote, "detail": detail})

    # 1) 2s10s sign
    t = fred.get("T10Y2Y")
    if t:
        v = t["value"]
        if v > 0.1:
            add("2s10s", 1, f"+{v:.2f} pp 正斜率")
        elif v < -0.05:
            add("2s10s", -1, f"{v:.2f} pp 倒掛")
        else:
            add("2s10s", 0, f"{v:.2f} pp 接近平坦")

    # 2) ISM PMI vs 50
    ism = (manual.get("indicators") or {}).get("ISM_PMI") or {}
    if ism.get("value") is not None:
        pv = float(ism["value"])
        if pv >= 52:
            add("ISM PMI", 1, f"{pv} ≥ 52 擴張")
        elif pv < 48:
            add("ISM PMI", -1, f"{pv} < 48 收縮")
        else:
            add("ISM PMI", 0, f"{pv} 近臨界")

    # 3) Claims trend: exact 4-week delta from raw metrics (avoids sparkline downsampling drift)
    icsa = fred.get("ICSA")
    ic4 = fred.get("IC4WSA")
    claims_src = ic4 or icsa
    if claims_src:
        latest = claims_src["value"]
        metrics = claims_src.get("metrics") or {}
        if metrics.get("pct_4w") is not None:
            pct = float(metrics["pct_4w"]) / 100.0
        elif len(claims_src.get("history") or []) >= 5:
            hist = [(h["d"], h["v"]) for h in claims_src["history"]]
            prior = hist[max(0, len(hist) - 5)][1]
            pct = (latest - prior) / prior if prior else 0.0
        else:
            pct = 0.0
        if latest > 280000 or pct > 0.08:
            add("失業救濟", -1, f"{int(latest):,}（4週 {pct*100:+.1f}%／高水平）")
        elif latest < 230000 and pct < 0.03:
            add("失業救濟", 1, f"{int(latest):,} 低位穩定（4週 {pct*100:+.1f}%）")
        else:
            add("失業救濟", 0, f"{int(latest):,} 中性（4週 {pct*100:+.1f}%）")

    # 4) HY OAS direction: exact 1-month calendar delta from raw metrics
    hy = fred.get("BAMLH0A0HYM2")
    if hy:
        hv = hy["value"]
        metrics = hy.get("metrics") or {}
        if metrics.get("delta_1m") is not None:
            widen = float(metrics["delta_1m"])
        else:
            hist = hy.get("history") or []
            prior = hist[max(0, len(hist) - 22)]["v"] if len(hist) >= 2 else hv
            widen = hv - prior
        if hv >= 5.0 or widen >= 0.5:
            add("HY OAS", -1, f"{hv:.2f}%（1月 {widen:+.2f} pp 走闊）")
        elif hv <= 3.5 and widen <= 0.15:
            add("HY OAS", 1, f"{hv:.2f}% 偏緊（1月 {widen:+.2f} pp）")
        else:
            add("HY OAS", 0, f"{hv:.2f}% 中性（1月 {widen:+.2f} pp）")

    # 5) SPX vs exact 3-month (~90d) window from raw metrics (fixes downsampling mismatch)
    spx = fred.get("SP500")
    if spx:
        metrics = spx.get("metrics") or {}
        if metrics.get("pct_3m") is not None:
            ret = float(metrics["pct_3m"]) / 100.0
        elif spx.get("history"):
            hist = spx["history"]
            latest = spx["value"]
            prior = hist[max(0, len(hist) // 3)]["v"]
            ret = (latest - prior) / prior if prior else 0.0
        else:
            ret = 0.0
        if ret > 0.03:
            add("標普500", 1, f"近3個月 +{ret*100:.1f}%")
        elif ret < -0.05:
            add("標普500", -1, f"近3個月 {ret*100:.1f}%")
        else:
            add("標普500", 0, f"近3個月 {ret*100:+.1f}%")

    # Extended institutional early-warning monitors (informational; core 5 votes remain transparent)
    extended_signals: list[dict[str, Any]] = []
    sahm = fred.get("SAHMREALTIME")
    if sahm:
        sv = float(sahm["value"])
        extended_signals.append({
            "id": "SAHMREALTIME",
            "name": "薩姆規則 Sahm Rule",
            "value": sv,
            "status": "alert" if sv >= 0.5 else ("warn" if sv >= 0.35 else "ok"),
            "detail": f"{sv:.2f} pp（門檻 0.50）",
        })
    nfci = fred.get("NFCI")
    if nfci:
        nv = float(nfci["value"])
        extended_signals.append({
            "id": "NFCI",
            "name": "芝加哥聯儲 NFCI",
            "value": nv,
            "status": "alert" if nv > 0.5 else ("warn" if nv > 0.0 else "ok"),
            "detail": f"{nv:+.2f}（<0 為寬鬆）",
        })
    vix = fred.get("VIXCLS")
    if vix:
        vv = float(vix["value"])
        extended_signals.append({
            "id": "VIXCLS",
            "name": "CBOE VIX",
            "value": vv,
            "status": "alert" if vv >= 30 else ("warn" if vv >= 20 else "ok"),
            "detail": f"{vv:.2f}（<20 平靜）",
        })
    t3m = fred.get("T10Y3M")
    if t3m:
        tv = float(t3m["value"])
        extended_signals.append({
            "id": "T10Y3M",
            "name": "10y−3m 利差",
            "value": tv,
            "status": "alert" if tv < -0.25 else ("warn" if tv < 0 else "ok"),
            "detail": f"{tv:+.2f} pp（NY Fed 核心輸入）",
        })

    score = sum(v["vote"] for v in votes)
    n = len(votes) or 1
    if score >= 2:
        status = "偏牛"
        status_en = "Lean bullish"
        tone = "bull"
    elif score <= -2:
        status = "偏熊"
        status_en = "Lean bearish"
        tone = "bear"
    else:
        status = "過渡"
        status_en = "Transitional"
        tone = "neutral"

    return {
        "status": status,
        "status_en": status_en,
        "tone": tone,
        "score": score,
        "votes_cast": n,
        "votes": votes,
        "extended_signals": extended_signals,
        "rule_summary_zh": "票數加總：≥+2 偏牛；≤−2 偏熊；其餘過渡。訊號：2s10s、ISM PMI、失業救濟、HY OAS、標普500。",
    }


def _series_value_ok(series_id: str, date: str, value: float) -> bool:
    if not DATE_RE.match(str(date)[:10] if len(str(date)) >= 10 else str(date)):
        # allow YYYY-MM-DD only for fred series
        if not DATE_RE.match(str(date)):
            return False
    lo_hi = VALUE_RANGES.get(series_id)
    if lo_hi is None:
        return True
    try:
        v = float(value)
    except (TypeError, ValueError):
        return False
    return lo_hi[0] <= v <= lo_hi[1]


def load_previous_payload() -> dict[str, Any] | None:
    """Load prior docs/data.json if present and not obviously corrupt."""
    if not OUT_PATH.exists():
        return None
    try:
        prev = json.loads(OUT_PATH.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(prev, dict):
        return None
    fred = prev.get("fred") or {}
    # If majority of series look like HTML artifacts, treat as corrupt and ignore.
    bad = 0
    total = 0
    for sid, row in fred.items():
        if not isinstance(row, dict):
            continue
        total += 1
        if not _series_value_ok(sid, str(row.get("date") or ""), row.get("value")):
            bad += 1
    if total and bad >= max(1, total // 2):
        print(f"  Ignoring corrupt previous data.json ({bad}/{total} series failed sanity)", file=sys.stderr)
        return None
    return prev


def fetch_h15_treasury_spreads() -> dict[str, list[tuple[str, float]]]:
    """
    Fed H.15 constant-maturity yields → T10Y2Y / T10Y3M when FRED is down.
    Columns: 1m,3m,6m,1y,2y,3y,5y,7y,10y,20y,30y after Time Period.
    """
    import csv
    import io

    url = (
        "https://www.federalreserve.gov/datadownload/Output.aspx?"
        "rel=H15&series=bf17364827e38702b42a58cf8eaa3f78&lastobs=180"
        "&from=&to=&filetype=csv&label=include&layout=seriescolumn&type=package"
    )
    import subprocess

    text = ""
    try:
        raw, _ctype = _http_get(url, timeout=30)
        text = raw.decode("utf-8", errors="replace")
    except Exception as e_urllib:
        r = subprocess.run(
            ["curl", "-sL", "--max-time", "45", "-A", USER_AGENT, url],
            capture_output=True,
            timeout=50,
        )
        if r.returncode != 0 or not r.stdout:
            raise RuntimeError(f"H.15 urllib failed ({e_urllib}); curl rc={r.returncode}") from e_urllib
        text = r.stdout.decode("utf-8", errors="replace")
    if _looks_like_html(text):
        # retry once via curl even if urllib returned an HTML interstitial
        r = subprocess.run(
            ["curl", "-sL", "--max-time", "45", "-A", USER_AGENT, url],
            capture_output=True,
            timeout=50,
        )
        if r.returncode != 0 or not r.stdout:
            raise RuntimeError("H.15 returned HTML")
        text = r.stdout.decode("utf-8", errors="replace")
        if _looks_like_html(text):
            raise RuntimeError("H.15 returned HTML")
    rows = list(csv.reader(io.StringIO(text)))
    data_start = None
    for i, r in enumerate(rows):
        if r and r[0].strip() == "Time Period":
            data_start = i + 1
            break
    if data_start is None:
        raise RuntimeError("H.15: Time Period header not found")
    t10y2y: list[tuple[str, float]] = []
    t10y3m: list[tuple[str, float]] = []
    dgs3mo: list[tuple[str, float]] = []
    dgs2: list[tuple[str, float]] = []
    dgs5: list[tuple[str, float]] = []
    dgs10: list[tuple[str, float]] = []
    dgs30: list[tuple[str, float]] = []
    for r in rows[data_start:]:
        if len(r) < 10:
            continue
        d = r[0].strip()
        if not DATE_RE.match(d):
            continue
        def _f(cell: str) -> float | None:
            cell = (cell or "").strip()
            if not cell or cell.upper() == "ND":
                return None
            try:
                return float(cell)
            except ValueError:
                return None
        y3m, y2, y5, y10 = _f(r[2]), _f(r[5]), _f(r[7]), _f(r[9])
        y30 = _f(r[11]) if len(r) > 11 else None
        if y3m is not None:
            dgs3mo.append((d, round(y3m, 4)))
        if y2 is not None:
            dgs2.append((d, round(y2, 4)))
        if y5 is not None:
            dgs5.append((d, round(y5, 4)))
        if y10 is not None:
            dgs10.append((d, round(y10, 4)))
        if y30 is not None:
            dgs30.append((d, round(y30, 4)))
        if y10 is not None and y2 is not None:
            t10y2y.append((d, round(y10 - y2, 4)))
        if y10 is not None and y3m is not None:
            t10y3m.append((d, round(y10 - y3m, 4)))
    if not t10y2y:
        raise RuntimeError("H.15: no T10Y2Y points")
    return {
        "T10Y2Y": t10y2y,
        "T10Y3M": t10y3m,
        "DGS3MO": dgs3mo,
        "DGS2": dgs2,
        "DGS5": dgs5,
        "DGS10": dgs10,
        "DGS30": dgs30,
    }


def fetch_one(
    series_id: str,
    meta: dict[str, Any],
    api_key: str | None,
) -> tuple[dict[str, Any], list[tuple[str, float]]]:
    start = start_for(meta["lookback_days"])
    points: list[tuple[str, float]] | None = None
    source: str = "unknown"
    errors: list[str] = []

    if api_key:
        try:
            points = fetch_api_series(series_id, api_key, start=start)
            source = "fred_api"
        except Exception as e:
            errors.append(f"api:{e}")
            print(f"  API failed for {series_id} ({e}); trying CSV", file=sys.stderr)

    if points is None:
        try:
            points = fetch_csv_series(series_id, start=start)
            source = "fred_csv" if not api_key else "fred_csv_fallback"
        except Exception as e:
            errors.append(f"csv:{e}")

    # Fed H.15 fallback for Treasury yields & spreads when FRED graph/API are in maintenance
    if points is None and series_id in ("T10Y2Y", "T10Y3M", "DGS3MO", "DGS2", "DGS5", "DGS10", "DGS30"):
        try:
            h15 = fetch_h15_treasury_spreads().get(series_id)
            if h15:
                points = h15
                source = "fed_h15_derived"
        except Exception as e:
            errors.append(f"h15:{e}")

    if not points:
        raise RuntimeError(f"{series_id}: fetch failed — " + " | ".join(errors))

    points = _validate_points(series_id, points)

    # Keep only lookback window
    cutoff = (datetime.now(timezone.utc) - timedelta(days=meta["lookback_days"])).strftime("%Y-%m-%d")
    points = [(d, v) for d, v in points if d >= cutoff] or points[-60:]

    latest_d, latest_v = points[-1]
    if not _series_value_ok(series_id, latest_d, latest_v):
        raise RuntimeError(f"{series_id}: latest observation failed sanity ({latest_d}, {latest_v})")
    metrics = compute_series_metrics(points, series_id)
    row = {
        "id": series_id,
        "label_zh": meta["label_zh"],
        "label_en": meta["label_en"],
        "unit": meta["unit"],
        "freq": meta.get("freq"),
        "category": meta.get("category", "macro"),
        "higher_is_better": meta.get("higher_is_better"),
        "value": latest_v,
        "value_fmt": format_value(series_id, latest_v),
        "date": latest_d,
        "trend": trend_label(points, series_id),
        "metrics": metrics,
        "history": sparkline(points),
        "source": source,
        "fred_url": f"https://fred.stlouisfed.org/series/{series_id}",
    }
    return row, points


def _nearest_on_or_before_pts(points: list[tuple[str, float]], target_date: str) -> tuple[str, float] | None:
    hit = None
    for d, v in points:
        if d <= target_date:
            hit = (d, v)
        else:
            break
    return hit


def _compute_yoy_pct(points: list[tuple[str, float]]) -> dict[str, Any] | None:
    if not points or len(points) < 13:
        return None
    latest_d, latest_v = points[-1]
    try:
        dt = datetime.strptime(latest_d, "%Y-%m-%d")
        target_1y = (dt - timedelta(days=365)).strftime("%Y-%m-%d")
    except Exception:
        return None
    hit = _nearest_on_or_before_pts(points, target_1y)
    if not hit or hit[1] == 0:
        return None
    yoy = ((latest_v - hit[1]) / abs(hit[1])) * 100.0
    # Prior YoY (~3m ago) for momentum direction
    target_prev = (dt - timedelta(days=92)).strftime("%Y-%m-%d")
    prev_end = _nearest_on_or_before_pts(points, target_prev)
    yoy_prev = None
    if prev_end:
        try:
            pdt = datetime.strptime(prev_end[0], "%Y-%m-%d")
            p_base = _nearest_on_or_before_pts(points, (pdt - timedelta(days=365)).strftime("%Y-%m-%d"))
            if p_base and p_base[1] != 0:
                yoy_prev = ((prev_end[1] - p_base[1]) / abs(p_base[1])) * 100.0
        except Exception:
            yoy_prev = None
    return {
        "yoy_pct": round(yoy, 2),
        "yoy_3m_ago": round(yoy_prev, 2) if yoy_prev is not None else None,
        "date": latest_d,
        "base_date": hit[0],
        "direction": (
            "rising" if (yoy_prev is not None and yoy - yoy_prev > 0.15)
            else "falling" if (yoy_prev is not None and yoy - yoy_prev < -0.15)
            else "flat"
        ),
    }


def _clamp_score(v: float) -> int:
    return int(max(0, min(100, round(v))))


def build_macro_engine(
    fred: dict[str, Any],
    raw_points: dict[str, list[tuple[str, float]]],
    manual: dict[str, Any],
    ny_live: dict[str, Any] | None,
    cp_live: dict[str, Any] | None,
) -> dict[str, Any]:
    """
    Institutional macro bull/bear analysis bundle:
      - Fed Net Liquidity (WALCL/1000 - WTREGEN/1000 - RRPONTSYD in Billions USD)
      - Exact YoY % for CPIAUCSL, PCEPILFE, M2SL, INDPRO, PERMIT + PAYEMS 3m avg change
      - SPX technicals (MA50, MA200, 52W high & drawdown, golden cross)
      - Full Treasury yield curve (3M, 2Y, 5Y, 10Y, 30Y) + un-inversion trap detector
      - Macro Cycle Clock quadrant (Growth vs Inflation/Real-rate pressure)
      - 5-Pillar weighted Bull/Bear Composite Score (0-100)
      - 10-point Bear Market Signpost Checklist
      - Active Macro Divergences
    """
    # 1. Fed Net Liquidity in Billions USD (CRITICAL: WALCL & WTREGEN are Millions USD, RRPONTSYD is Billions USD)
    net_liq: dict[str, Any] | None = None
    walcl_pts = raw_points.get("WALCL") or []
    tga_pts = raw_points.get("WTREGEN") or []
    rrp_pts = raw_points.get("RRPONTSYD") or []
    if walcl_pts and tga_pts and rrp_pts:
        nl_series: list[tuple[str, float]] = []
        for wd, wv in walcl_pts:
            th = _nearest_on_or_before_pts(tga_pts, wd)
            rh = _nearest_on_or_before_pts(rrp_pts, wd)
            if not th or not rh:
                continue
            val_b = (wv / 1000.0) - (th[1] / 1000.0) - rh[1]
            nl_series.append((wd, round(val_b, 2)))
        if len(nl_series) >= 2:
            cur_d, cur_b = nl_series[-1]
            d1m = _point_near_days_ago(nl_series, 30)[1]
            d3m = _point_near_days_ago(nl_series, 91)[1]
            d6m = _point_near_days_ago(nl_series, 182)[1]
            chg_3m_b = round(cur_b - d3m, 1)
            chg_3m_pct = round((chg_3m_b / d3m) * 100.0, 2) if d3m else 0.0
            status = "expanding" if chg_3m_b > 50 else ("contracting" if chg_3m_b < -50 else "neutral")
            net_liq = {
                "available": True,
                "date": cur_d,
                "value_b": round(cur_b, 1),
                "value_t": round(cur_b / 1000.0, 3),
                "value_fmt": f"${cur_b/1000.0:.2f}T",
                "walcl_b": round(walcl_pts[-1][1] / 1000.0, 1),
                "tga_b": round(tga_pts[-1][1] / 1000.0, 1),
                "rrp_b": round(rrp_pts[-1][1], 1),
                "chg_1m_b": round(cur_b - d1m, 1),
                "chg_3m_b": chg_3m_b,
                "chg_3m_pct": chg_3m_pct,
                "chg_6m_b": round(cur_b - d6m, 1),
                "status": status,
                "status_zh": "淨擴張 ↑" if status == "expanding" else ("淨回籠 ↓" if status == "contracting" else "大致平穩"),
                "formula": "(WALCL / 1000) − (WTREGEN / 1000) − RRPONTSYD (B USD)",
                "history": sparkline(nl_series, 60),
            }

    # 2. Exact YoY % & PAYEMS 3m avg monthly delta
    yoy_derived: dict[str, Any] = {}
    for sid in ("CPIAUCSL", "PCEPILFE", "M2SL", "INDPRO", "PERMIT"):
        pts = raw_points.get(sid)
        if pts:
            y = _compute_yoy_pct(pts)
            if y:
                yoy_derived[sid] = y
    pay_pts = raw_points.get("PAYEMS") or []
    if len(pay_pts) >= 4:
        deltas = [pay_pts[i][1] - pay_pts[i - 1][1] for i in range(len(pay_pts) - 3, len(pay_pts))]
        yoy_derived["payems_3m_avg_k"] = round(sum(deltas) / len(deltas), 1)
        yoy_derived["payems_last_mom_k"] = round(deltas[-1], 1)

    # 3. S&P 500 Technicals (MA50, MA200, 52w high & drawdown)
    spx_tech: dict[str, Any] | None = None
    spx_pts = raw_points.get("SP500") or []
    if len(spx_pts) >= 20:
        latest_spx = spx_pts[-1][1]
        vals = [v for _, v in spx_pts]
        ma50 = sum(vals[-50:]) / len(vals[-50:]) if len(vals) >= 50 else None
        ma200 = sum(vals[-200:]) / len(vals[-200:]) if len(vals) >= 200 else None
        cutoff_52w = (datetime.strptime(spx_pts[-1][0], "%Y-%m-%d") - timedelta(days=366)).strftime("%Y-%m-%d")
        vals_52w = [v for d, v in spx_pts if d >= cutoff_52w] or vals
        hi_52w = max(vals_52w)
        dd_52w = ((latest_spx - hi_52w) / hi_52w) * 100.0 if hi_52w else 0.0
        pct_vs_200 = ((latest_spx - ma200) / ma200) * 100.0 if ma200 else None
        golden = (ma50 > ma200) if (ma50 is not None and ma200 is not None) else None
        if pct_vs_200 is not None:
            regime_zh = "多頭結構（站穩200日線）" if (pct_vs_200 > 0 and dd_52w > -10) else ("均線整理／警戒" if (pct_vs_200 > -3 or dd_52w > -15) else "熊市結構（跌破200日線）")
        else:
            regime_zh = "高檔整理" if dd_52w > -10 else "回調警戒"
        spx_tech = {
            "latest": round(latest_spx, 2),
            "date": spx_pts[-1][0],
            "ma50": round(ma50, 2) if ma50 is not None else None,
            "ma200": round(ma200, 2) if ma200 is not None else None,
            "pct_vs_ma200": round(pct_vs_200, 2) if pct_vs_200 is not None else None,
            "high_52w": round(hi_52w, 2),
            "drawdown_52w_pct": round(dd_52w, 2),
            "golden_cross": golden,
            "regime_zh": regime_zh,
        }

    # 4. Yield Curve Snapshot & Un-inversion Bull-Trap Detector
    curve_defs = [("3M", "DGS3MO"), ("2Y", "DGS2"), ("5Y", "DGS5"), ("10Y", "DGS10"), ("30Y", "DGS30")]
    latest_curve = []
    ago_1m_curve = []
    for lbl, sid in curve_defs:
        pts = raw_points.get(sid) or []
        if pts:
            latest_curve.append({"tenor": lbl, "sid": sid, "value": round(pts[-1][1], 3), "date": pts[-1][0]})
            p1m = _point_near_days_ago(pts, 30)
            ago_1m_curve.append({"tenor": lbl, "sid": sid, "value": round(p1m[1], 3), "date": p1m[0]})
    t210_pts = raw_points.get("T10Y2Y") or []
    was_inverted_18m = any(v < 0 for _, v in t210_pts) if t210_pts else False
    cur_2s10s = fred.get("T10Y2Y", {}).get("value")
    d1m_2s10s = (fred.get("T10Y2Y", {}).get("metrics") or {}).get("delta_1m")
    if cur_2s10s is not None and cur_2s10s < 0:
        trap_state, trap_zh = "inverted", "倒掛警示（長短利差為負）"
    elif cur_2s10s is not None and was_inverted_18m and 0 <= cur_2s10s <= 0.50:
        trap_state, trap_zh = "un_inversion_trap", "解除倒掛觀察期（歷史衰退多發生於轉正走陡階段）"
    elif d1m_2s10s is not None and d1m_2s10s < -0.10:
        trap_state, trap_zh = "flattening", "正斜率收窄／趨平中"
    else:
        trap_state, trap_zh = "normal", "正斜率正常區間"
    yield_curve = {
        "latest": latest_curve,
        "ago_1m": ago_1m_curve,
        "un_inversion_watch": {
            "was_inverted_18m": was_inverted_18m,
            "current_spread_2s10s": round(float(cur_2s10s), 2) if cur_2s10s is not None else None,
            "state": trap_state,
            "label_zh": trap_zh,
        },
    }

    # 5. Macro Cycle Clock (Growth Momentum vs Inflation / Real-Rate Pressure)
    inds = (manual.get("indicators") or {})
    ism_v = (inds.get("ISM_PMI") or {}).get("value")
    lei_mom = (inds.get("LEI") or {}).get("mom_pct")
    cfnai_v = (fred.get("CFNAIMA3") or {}).get("value")
    indpro_yoy = (yoy_derived.get("INDPRO") or {}).get("yoy_pct")
    ic4_v = (fred.get("IC4WSA") or {}).get("value")
    g_pts: list[float] = []
    if ism_v is not None:
        g_pts.append(max(-2.0, min(2.0, (float(ism_v) - 50.0) / 3.0)))
    if cfnai_v is not None:
        g_pts.append(max(-2.0, min(2.0, float(cfnai_v) * 2.2)))
    if indpro_yoy is not None:
        g_pts.append(max(-2.0, min(2.0, float(indpro_yoy) / 2.0)))
    if lei_mom is not None:
        g_pts.append(max(-2.0, min(2.0, float(lei_mom) * 2.5)))
    if ic4_v is not None:
        g_pts.append(1.0 if float(ic4_v) < 220000 else (-1.0 if float(ic4_v) > 270000 else 0.0))
    growth_score = round(sum(g_pts) / len(g_pts), 2) if g_pts else 0.0

    cpi_y = yoy_derived.get("CPIAUCSL")
    pce_y = yoy_derived.get("PCEPILFE")
    be10 = (fred.get("T10YIE") or {}).get("value")
    tips10 = (fred.get("DFII10") or {}).get("value")
    dff_v = (fred.get("DFF") or {}).get("value")
    i_pts: list[float] = []
    if pce_y:
        i_pts.append(max(-2.0, min(2.0, (float(pce_y["yoy_pct"]) - 2.3) / 0.8)))
    elif cpi_y:
        i_pts.append(max(-2.0, min(2.0, (float(cpi_y["yoy_pct"]) - 2.5) / 1.0)))
    if be10 is not None:
        i_pts.append(max(-2.0, min(2.0, (float(be10) - 2.25) / 0.35)))
    if tips10 is not None:
        i_pts.append(max(-2.0, min(2.0, (float(tips10) - 1.5) / 0.6)))
    elif dff_v is not None:
        i_pts.append(max(-2.0, min(2.0, (float(dff_v) - 3.5) / 1.2)))
    inflation_score = round(sum(i_pts) / len(i_pts), 2) if i_pts else 0.0

    if growth_score >= 0 and inflation_score < 0:
        quad, quad_zh, quad_desc = "goldilocks", "復甦／金髮姑娘", "增長穩健且通脹/實質利率壓力受控，歷史上最利好風險資產與成長股。"
    elif growth_score >= 0 and inflation_score >= 0:
        quad, quad_zh, quad_desc = "reflation", "過熱／再通脹擴張", "經濟維持擴張但通脹或高利率黏性偏強，關注估值壓縮、週期與抗通脹資產。"
    elif growth_score < 0 and inflation_score >= 0:
        quad, quad_zh, quad_desc = "stagflation", "滯脹警戒", "增長放緩同時通脹／利率居高不下，政策空間受限，對股債均具挑戰。"
    else:
        quad, quad_zh, quad_desc = "recession", "衰退／通縮防衛", "增長與通脹同步降溫，防禦資產與長端國債通常較具避險價值。"
    cycle_clock = {
        "growth_score": growth_score,
        "inflation_score": inflation_score,
        "quadrant": quad,
        "label_zh": quad_zh,
        "desc_zh": quad_desc,
    }

    # 6. Five-Pillar Weighted Bull/Bear Index (0-100)
    # Pillar 1: Rates & Curve (20%)
    r_score = 55.0
    if cur_2s10s is not None:
        r_score += 22.0 if cur_2s10s > 0.25 else (12.0 if cur_2s10s > 0 else -25.0)
    t103m = (fred.get("T10Y3M") or {}).get("value")
    if t103m is not None:
        r_score += 18.0 if t103m > 0.30 else (8.0 if t103m > 0 else -22.0)
    if tips10 is not None:
        r_score += 10.0 if tips10 < 1.5 else (-12.0 if tips10 > 2.2 else 0.0)
    if trap_state == "un_inversion_trap":
        r_score -= 10.0

    # Pillar 2: Liquidity & Financial Conditions (20%)
    l_score = 55.0
    if net_liq:
        l_score += 20.0 if net_liq["status"] == "expanding" else (-20.0 if net_liq["status"] == "contracting" else 0.0)
    m2_y = (yoy_derived.get("M2SL") or {}).get("yoy_pct")
    if m2_y is not None:
        l_score += 12.0 if m2_y > 2.0 else (-18.0 if m2_y < 0 else 4.0)
    nfci_v = (fred.get("NFCI") or {}).get("value")
    if nfci_v is not None:
        l_score += 15.0 if nfci_v < -0.2 else (-25.0 if nfci_v > 0.2 else 5.0)
    stl_v = (fred.get("STLFSI4") or {}).get("value")
    if stl_v is not None:
        l_score += 10.0 if stl_v < -0.2 else (-20.0 if stl_v > 0.5 else 0.0)

    # Pillar 3: Credit & Market Technicals (25%)
    c_score = 55.0
    hy_v = (fred.get("BAMLH0A0HYM2") or {}).get("value")
    if hy_v is not None:
        c_score += 20.0 if hy_v < 3.2 else (8.0 if hy_v < 3.8 else (-15.0 if hy_v < 5.0 else -35.0))
    vix_v = (fred.get("VIXCLS") or {}).get("value")
    if vix_v is not None:
        c_score += 12.0 if vix_v < 16 else (0.0 if vix_v < 22 else (-15.0 if vix_v < 30 else -30.0))
    if spx_tech:
        if spx_tech["pct_vs_ma200"] is not None:
            c_score += 15.0 if spx_tech["pct_vs_ma200"] > 2 else (5.0 if spx_tech["pct_vs_ma200"] > 0 else -22.0)
        if spx_tech["drawdown_52w_pct"] < -15:
            c_score -= 18.0
        elif spx_tech["drawdown_52w_pct"] < -10:
            c_score -= 8.0

    # Pillar 4: Labor & Recession Triggers (20%)
    lab_score = 55.0
    if ic4_v is not None:
        lab_score += 20.0 if ic4_v < 210000 else (8.0 if ic4_v < 240000 else (-18.0 if ic4_v < 280000 else -32.0))
    sahm_v = (fred.get("SAHMREALTIME") or {}).get("value")
    if sahm_v is not None:
        lab_score += 15.0 if sahm_v < 0.2 else (0.0 if sahm_v < 0.35 else (-20.0 if sahm_v < 0.50 else -38.0))
    p3m = yoy_derived.get("payems_3m_avg_k")
    if p3m is not None:
        lab_score += 12.0 if p3m > 120 else (0.0 if p3m > 50 else -20.0)

    # Pillar 5: Real Economy & Surveys (15%)
    e_score = 50.0
    if ism_v is not None:
        e_score += 18.0 if float(ism_v) >= 52 else (4.0 if float(ism_v) >= 50 else -20.0)
    if lei_mom is not None:
        e_score += 10.0 if float(lei_mom) > 0 else (-14.0 if float(lei_mom) <= -0.3 else -6.0)
    tcb_c = (inds.get("TCB_CONSUMER") or {}).get("value")
    if tcb_c is not None:
        e_score += 8.0 if float(tcb_c) >= 100 else (-10.0 if float(tcb_c) < 88 else 0.0)
    umc_v = (fred.get("UMCSENT") or {}).get("value")
    if umc_v is not None:
        e_score += 8.0 if float(umc_v) >= 75 else (-12.0 if float(umc_v) < 60 else 0.0)
    if indpro_yoy is not None:
        e_score += 10.0 if indpro_yoy > 1.0 else (-12.0 if indpro_yoy < -0.5 else 0.0)

    pillars = [
        {"id": "rates", "label_zh": "利率與曲線", "weight": 0.20, "score": _clamp_score(r_score)},
        {"id": "liquidity", "label_zh": "流動性與環境", "weight": 0.20, "score": _clamp_score(l_score)},
        {"id": "credit_tech", "label_zh": "信用與技術", "weight": 0.25, "score": _clamp_score(c_score)},
        {"id": "labor", "label_zh": "勞動與衰退", "weight": 0.20, "score": _clamp_score(lab_score)},
        {"id": "economy", "label_zh": "實體與調查", "weight": 0.15, "score": _clamp_score(e_score)},
    ]
    composite = _clamp_score(sum(p["score"] * p["weight"] for p in pillars))
    comp_tone = "bull" if composite >= 62 else ("bear" if composite <= 40 else "neutral")
    comp_label = "偏牛擴張" if comp_tone == "bull" else ("偏熊防衛" if comp_tone == "bear" else "震盪過渡")

    # 7. 10-Point Bear Market Signpost Checklist
    def _sp(sid: str, name: str, val_fmt: str, thr: str, status: str, pillar: str) -> dict[str, str]:
        return {"id": sid, "name_zh": name, "value_fmt": val_fmt, "threshold_zh": thr, "status": status, "pillar": pillar}

    signposts = [
        _sp(
            "curve_2s10s", "2s10s 曲線 / 解除倒掛",
            f"{cur_2s10s:+.2f} pp" if cur_2s10s is not None else "—",
            "倒掛 <0 或解除觀察",
            "triggered" if trap_state == "inverted" else ("watch" if trap_state in ("un_inversion_trap", "flattening") else "ok"),
            "rates",
        ),
        _sp(
            "sahm", "薩姆規則 Sahm Rule",
            f"{sahm_v:.2f} pp" if sahm_v is not None else "待同步",
            "≥0.50 觸發衰退",
            "ok" if sahm_v is None else ("triggered" if sahm_v >= 0.50 else ("watch" if sahm_v >= 0.35 else "ok")),
            "labor",
        ),
        _sp(
            "hy_oas", "高收益債利差 HY OAS",
            f"{hy_v:.2f}%" if hy_v is not None else "—",
            "≥4.5% 警戒 / ≥5% 危機",
            "ok" if hy_v is None else ("triggered" if hy_v >= 5.0 else ("watch" if hy_v >= 3.5 else "ok")),
            "credit_tech",
        ),
        _sp(
            "spx_200d", "標普500 vs 200日均線",
            f"{spx_tech['pct_vs_ma200']:+.1f}%" if (spx_tech and spx_tech["pct_vs_ma200"] is not None) else (f"回撤 {spx_tech['drawdown_52w_pct']:.1f}%" if spx_tech else "—"),
            "跌破200DMA轉弱",
            "ok" if not spx_tech else (
                "triggered" if ((spx_tech["pct_vs_ma200"] is not None and spx_tech["pct_vs_ma200"] < -2) or spx_tech["drawdown_52w_pct"] < -15)
                else ("watch" if ((spx_tech["pct_vs_ma200"] is not None and spx_tech["pct_vs_ma200"] < 1) or spx_tech["drawdown_52w_pct"] < -8) else "ok")
            ),
            "credit_tech",
        ),
        _sp(
            "net_liq", "聯儲淨流動性 (3M)",
            f"{net_liq['chg_3m_b']:+.0f}B" if net_liq else "待同步",
            "<-$50B 為淨回籠",
            "ok" if not net_liq else ("triggered" if net_liq["chg_3m_b"] < -150 else ("watch" if net_liq["chg_3m_b"] < -50 else "ok")),
            "liquidity",
        ),
        _sp(
            "nfci", "芝加哥聯儲 NFCI",
            f"{nfci_v:+.2f}" if nfci_v is not None else "待同步",
            ">0 金融條件收緊",
            "ok" if nfci_v is None else ("triggered" if nfci_v > 0.5 else ("watch" if nfci_v > 0 else "ok")),
            "liquidity",
        ),
        _sp(
            "claims", "初領救濟 4週平均",
            f"{int(ic4_v):,}" if ic4_v is not None else "—",
            ">250k 警戒 / >280k 惡化",
            "ok" if ic4_v is None else ("triggered" if ic4_v > 280000 else ("watch" if ic4_v > 240000 else "ok")),
            "labor",
        ),
        _sp(
            "ism_lei", "ISM PMI & LEI 動能",
            f"{ism_v} / {lei_mom:+.1f}%" if (ism_v is not None and lei_mom is not None) else "—",
            "PMI<50 或 LEI 連跌",
            "triggered" if (ism_v is not None and float(ism_v) < 48) else ("watch" if ((lei_mom is not None and float(lei_mom) < -0.2) or (ism_v is not None and float(ism_v) < 50)) else "ok"),
            "economy",
        ),
        _sp(
            "sentiment", "消費者信心與預期",
            f"UMC {umc_v:.1f}" if umc_v is not None else "—",
            "UMC <65 / TCB預期 <80",
            "triggered" if (umc_v is not None and float(umc_v) < 55) else ("watch" if (umc_v is not None and float(umc_v) < 65) else "ok"),
            "economy",
        ),
        _sp(
            "vix", "VIX 恐慌指數",
            f"{vix_v:.2f}" if vix_v is not None else "待同步",
            "≥20 警戒 / ≥30 恐慌",
            "ok" if vix_v is None else ("triggered" if vix_v >= 30 else ("watch" if vix_v >= 20 else "ok")),
            "credit_tech",
        ),
    ]

    # 8. Auto-detected Macro Divergences
    divergences: list[dict[str, str]] = []
    if hy_v is not None and spx_tech and hy_v >= 3.5 and spx_tech["drawdown_52w_pct"] > -8:
        divergences.append({
            "severity": "watch",
            "title_zh": "股債信用背離",
            "detail_zh": f"標普 500 仍在高檔（回撤 {spx_tech['drawdown_52w_pct']:.1f}%），但高收益債利差 HY OAS 已走闊至 {hy_v:.2f}%（逼近歷史 p90），需警惕信用市場領先股市轉弱。",
        })
    if umc_v is not None and float(umc_v) < 60 and ic4_v is not None and float(ic4_v) < 220000:
        divergences.append({
            "severity": "watch",
            "title_zh": "軟硬數據明顯分歧",
            "detail_zh": f"硬數據就業極度強勁（4週初領 {int(ic4_v):,}），但密歇根消費者信心僅 {umc_v:.1f}（低於歷史 p10），反映家庭對物價與利率體感偏弱。",
        })
    if lei_mom is not None and float(lei_mom) < -0.2 and ism_v is not None and float(ism_v) >= 52:
        divergences.append({
            "severity": "watch",
            "title_zh": "領先指標 vs 製造業分歧",
            "detail_zh": f"ISM 製造業 PMI ({ism_v}) 仍處強擴張區間，但 Conference Board LEI 月跌 {lei_mom}%，顯示建築許可與消費預期正在拖累未來動能。",
        })
    if trap_state in ("un_inversion_trap", "flattening"):
        divergences.append({
            "severity": "info",
            "title_zh": "殖利率曲線動能提醒",
            "detail_zh": trap_zh,
        })

    return {
        "generated_at": datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT"),
        "net_liquidity": net_liq,
        "yoy_derived": yoy_derived,
        "spx_technicals": spx_tech,
        "yield_curve": yield_curve,
        "cycle_clock": cycle_clock,
        "five_pillars": {
            "composite_bull_score": composite,
            "tone": comp_tone,
            "label_zh": comp_label,
            "pillars": pillars,
        },
        "signposts": signposts,
        "divergences": divergences,
        "nyfed_pct": ny_live.get("value_pct") if ny_live else None,
        "cp_pct": cp_live.get("value_pct") if cp_live else None,
    }


def sync_history_ref_latest(fred: dict[str, Any]) -> None:
    """Keep docs/history_ref.json `latest` snapshots aligned with docs/data.json."""
    href_path = DOCS / "history_ref.json"
    if not href_path.exists():
        return
    try:
        href = json.loads(href_path.read_text(encoding="utf-8"))
        normals = href.get("normals") or {}
        changed = False
        for sid, norm in normals.items():
            row = fred.get(sid)
            if not row or not isinstance(norm, dict):
                continue
            new_latest = {
                "date": row["date"],
                "value": row["value"],
                "value_fmt": row["value_fmt"],
            }
            if norm.get("latest") != new_latest:
                norm["latest"] = new_latest
                changed = True
            # Attach historical p10/median/p90 summary onto fred row too
            row["history_norm"] = {
                "mean": norm.get("mean"),
                "median": norm.get("median"),
                "p10": norm.get("p10"),
                "p90": norm.get("p90"),
                "p10_fmt": norm.get("p10_fmt"),
                "p90_fmt": norm.get("p90_fmt"),
                "median_fmt": norm.get("median_fmt"),
            }
        if changed:
            href["latest_synced_at"] = datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT")
            href_path.write_text(json.dumps(href, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except Exception as e:
        print(f"  history_ref sync warning: {e}", file=sys.stderr)


def main() -> int:
    DOCS.mkdir(parents=True, exist_ok=True)
    api_key = (os.environ.get("FRED_API_KEY") or "").strip() or None
    mode = "api+csv_fallback" if api_key else "csv_keyless"
    print(f"Fetch mode: {mode}")

    previous = load_previous_payload()
    prev_fred = (previous or {}).get("fred") or {}

    fred: dict[str, Any] = {}
    raw_points_map: dict[str, list[tuple[str, float]]] = {}
    errors: list[str] = []
    kept_previous: list[str] = []
    for sid, meta in SERIES.items():
        print(f"Fetching {sid}...")
        try:
            fred[sid], raw_pts = fetch_one(sid, meta, api_key)
            raw_points_map[sid] = raw_pts
            print(f"  → {fred[sid]['value_fmt']} @ {fred[sid]['date']} [{fred[sid]['source']}]")
        except Exception as e:
            msg = f"{sid}: {e}"
            print(f"  ERROR {msg}", file=sys.stderr)
            errors.append(msg)
            prev_row = prev_fred.get(sid)
            if (
                isinstance(prev_row, dict)
                and _series_value_ok(sid, str(prev_row.get("date") or ""), prev_row.get("value"))
            ):
                kept = dict(prev_row)
                kept["source"] = f"previous_good:{(prev_row.get('source') or 'unknown')}"
                kept["stale"] = True
                fred[sid] = kept
                kept_previous.append(sid)
                print(
                    f"  → kept previous good {kept.get('value_fmt')} @ {kept.get('date')} [previous_good]",
                    file=sys.stderr,
                )

    sync_history_ref_latest(fred)
    manual = load_manual()
    badge = compute_badge(fred, manual)
    site_risk = compute_site_risk(badge)
    now_hkt = datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT")

    public_models: list[dict[str, Any]] = []
    public_probs: dict[str, Any] = {
        "generated_at": now_hkt,
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "disclaimer_zh": "公開模型數值，非本站預測、非投資建議。",
        "disclaimer_en": "Published model figures — not this site's forecast. Not investment advice.",
        "models": [],
        "site_risk": site_risk,
    }

    prev_models = ((previous or {}).get("public_probs") or {}).get("models") or []

    def _prev_model(mid: str) -> dict[str, Any] | None:
        for m in prev_models:
            if isinstance(m, dict) and m.get("id") == mid:
                try:
                    clamp_recession_pct(float(m.get("value_pct")), mid)
                except Exception:
                    return None
                return m
        return None

    print("Fetching NY Fed recession probability...")
    try:
        ny = fetch_ny_fed_prob(api_key)
        public_models.append(ny)
        print(f"  → NY Fed {ny['value_pct']}% as-of {ny['date']} [{ny['fetch_method']}]")
    except Exception as e:
        msg = f"ny_fed_prob: {e}"
        print(f"  ERROR {msg}", file=sys.stderr)
        errors.append(msg)
        prev_ny = _prev_model("ny_fed_yield_curve")
        if prev_ny:
            kept = dict(prev_ny)
            kept["fetch_method"] = f"previous_good:{(prev_ny.get('fetch_method') or 'unknown')}"
            kept["stale"] = True
            public_models.append(kept)
            print(f"  → kept previous NY Fed {kept.get('value_pct')}% @ {kept.get('date')}", file=sys.stderr)

    print("Fetching Chauvet–Piger (RECPROUSM156N)...")
    try:
        cp = fetch_chauvet_piger(api_key)
        public_models.append(cp)
        print(f"  → Chauvet–Piger {cp['value_pct']}% as-of {cp['date']}")
    except Exception as e:
        msg = f"RECPROUSM156N: {e}"
        print(f"  ERROR {msg}", file=sys.stderr)
        errors.append(msg)
        prev_cp = _prev_model("chauvet_piger_smoothed")
        if prev_cp:
            kept = dict(prev_cp)
            kept["fetch_method"] = f"previous_good:{(prev_cp.get('fetch_method') or 'unknown')}"
            kept["stale"] = True
            public_models.append(kept)
            print(f"  → kept previous Chauvet–Piger {kept.get('value_pct')}% @ {kept.get('date')}", file=sys.stderr)

    public_probs["models"] = public_models
    primary = next((m for m in public_models if m.get("primary")), public_models[0] if public_models else None)

    ny_live = next((m for m in public_models if m.get("id") == "ny_fed_yield_curve"), None)
    cp_live = next((m for m in public_models if m.get("id") == "chauvet_piger_smoothed"), None)
    crash_comp = None
    print("Building crash/recession probability comparisons...")
    try:
        crash_comp = build_crash_comparisons(api_key, ny_live, cp_live)
        # attach current site risk % into the honesty note
        crash_comp["site_risk_note_zh"] = (
            f"本站規則評估而家 {site_risk['value_pct']}% 係領先指標投票映射，"
            "唔係概率校準、未做股災回測，所以對照表只放 NY Fed / Chauvet–Piger 公開模型。"
        )
        crash_comp["site_risk_current_pct"] = site_risk["value_pct"]
        public_probs["crash_comparisons"] = crash_comp
        n_main = sum(1 for r in crash_comp["rows"] if r.get("show_in_main_table"))
        print(f"  → {n_main} main-table rows (t10={crash_comp['fetch_sources']['t10y3m']}, "
              f"recpro={crash_comp['fetch_sources']['recpro']})")
    except Exception as e:
        msg = f"crash_comparisons: {e}"
        print(f"  ERROR {msg}", file=sys.stderr)
        errors.append(msg)

    macro_engine = None
    try:
        macro_engine = build_macro_engine(fred, raw_points_map, manual, ny_live, cp_live)
        fp = macro_engine["five_pillars"]
        print(
            f"Macro engine OK: bull_score={fp['composite_bull_score']}/100 ({fp['label_zh']}), "
            f"quadrant={macro_engine['cycle_clock']['quadrant']}, "
            f"net_liq={(macro_engine['net_liquidity'] or {}).get('value_fmt', 'n/a')}"
        )
    except Exception as e:
        msg = f"macro_engine: {e}"
        print(f"  ERROR {msg}", file=sys.stderr)
        errors.append(msg)

    payload = {
        "generated_at": now_hkt,
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "fetch_mode": mode,
        "badge": badge,
        "site_risk": site_risk,
        "macro_engine": macro_engine,
        "public_probs": {
            "primary": primary,
            "models": public_models,
            "crash_comparisons": crash_comp,
            "disclaimer_zh": public_probs["disclaimer_zh"],
            "disclaimer_en": public_probs["disclaimer_en"],
        },
        "fred": fred,
        "manual": manual,
        "errors": errors,
        "disclaimer_zh": "只供參考，非投資建議。公開衰退概率係官方／FRED 已發布模型，唔係本站預測。",
        "disclaimer_en": "For reference only. Not investment advice. Public recession probs are published models, not this site's forecast.",
    }

    # Final sanity gate — never persist HTML-parse artifacts (e.g. 400% probs).
    for sid, row in fred.items():
        if not _series_value_ok(sid, str(row.get("date") or ""), row.get("value")):
            raise RuntimeError(f"refusing to write corrupt series {sid}: {row.get('date')!r}={row.get('value')!r}")
    for m in public_models:
        clamp_recession_pct(float(m["value_pct"]), m.get("id") or "model")
        d = str(m.get("date") or "")
        if not (DATE_RE.match(d) or _re_ym.match(d)):
            raise RuntimeError(f"refusing to write model {m.get('id')} with bad date {d!r}")

    payload["kept_previous_series"] = kept_previous
    public_probs["models"] = public_models

    OUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    PUBLIC_PROBS_PATH.write_text(json.dumps(public_probs, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        f"Wrote {OUT_PATH} + {PUBLIC_PROBS_PATH} "
        f"(badge={badge['status']}, site_risk={site_risk['value_pct']}%, "
        f"series={len(fred)}, public_models={len(public_models)}, "
        f"kept_previous={len(kept_previous)}, errors={len(errors)})"
    )
    # Success if we have usable series OR public models; partial FRED outage is OK.
    return 0 if (fred or public_models) else 1


if __name__ == "__main__":
    raise SystemExit(main())
