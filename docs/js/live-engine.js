/**
 * US Leading Indicators — Client-Side Real-Time Data & Signal Engine
 *
 * 3-Tier Real-Time Architecture for Static GitHub Pages:
 *   Tier 1: Direct browser intraday polling (Cloudflare Worker / Finnhub API / CORS-relayed Yahoo v8)
 *   Tier 2: High-frequency GitHub Actions `live.json` (local + orphan `live-data` branch via raw.githubusercontent.com)
 *   Tier 3: Official FRED + NY Fed + Chauvet-Piger baseline (`data.json` + `history_ref.json`)
 *
 * Also handles:
 *   - Real-time NY Fed Probit recalculation from live 10Y-3M Treasury spread
 *   - Dynamic client-side rule-based badge & site risk recalculation
 *   - Historical normal-band percentile calculation & sync with history_ref.json
 *   - Stale manual indicator detection + local override & JSON export
 *   - US Market Session clock (ET & HKT) + visibility-aware auto-polling
 */
(function (global) {
  "use strict";

  const STORAGE_KEYS = {
    SETTINGS: "usli_live_settings_v1",
    MANUAL_OVERRIDES: "usli_manual_overrides_v1",
    LAST_LIVE: "usli_last_live_cache_v1",
  };

  const DEFAULT_SETTINGS = {
    pollSeconds: 30,
    autoRefresh: true,
    proxyUrl: "", // Optional Cloudflare Worker URL e.g. https://your-worker.workers.dev
    finnhubKey: "", // Optional free Finnhub key for native CORS quotes
    enableBrowserLive: true,
    liveBranchRawUrl:
      "https://raw.githubusercontent.com/hiulungchu-art/us-leading-indicators/live-data/live.json",
  };

  // NY Fed Estrella-Mishkin published probit parameters (sample 1959-01 to 2009-12)
  const NYFED_ALPHA = -0.5333;
  const NYFED_BETA = -0.633;

  // Live intraday symbols tracked
  const LIVE_SYMBOLS = [
    { symbol: "^GSPC", id: "SPX", name_zh: "標普 500", name_en: "S&P 500", unit: "pts", decimals: 2, range: [1000, 30000], finnhubProxy: "SPY" },
    { symbol: "^IXIC", id: "NDX", name_zh: "納斯達克", name_en: "NASDAQ", unit: "pts", decimals: 2, range: [2000, 60000], finnhubProxy: "QQQ" },
    { symbol: "^RUT", id: "RUT", name_zh: "羅素 2000", name_en: "Russell 2000", unit: "pts", decimals: 2, range: [500, 10000], finnhubProxy: "IWM" },
    { symbol: "^VIX", id: "VIX", name_zh: "VIX 恐慌指數", name_en: "CBOE VIX", unit: "idx", decimals: 2, range: [5, 120], invertColor: true },
    { symbol: "^TNX", id: "US10Y", name_zh: "10年美債息", name_en: "US 10Y Yield", unit: "%", decimals: 3, range: [0.1, 15], yahooScaleCheck: true },
    { symbol: "^IRX", id: "US3M", name_zh: "3個月美債息", name_en: "US 3M Yield", unit: "%", decimals: 3, range: [0.0, 15], yahooScaleCheck: true },
    { symbol: "^TYX", id: "US30Y", name_zh: "30年美債息", name_en: "US 30Y Yield", unit: "%", decimals: 3, range: [0.5, 15], yahooScaleCheck: true },
    { symbol: "DX-Y.NYB", id: "DXY", name_zh: "美元指數", name_en: "US Dollar Index", unit: "idx", decimals: 2, range: [60, 160] },
    { symbol: "HYG", id: "HYG", name_zh: "高收益債 ETF", name_en: "HY Credit ETF", unit: "USD", decimals: 2, range: [30, 150], finnhubProxy: "HYG" },
    { symbol: "LQD", id: "LQD", name_zh: "投資級債 ETF", name_en: "IG Credit ETF", unit: "USD", decimals: 2, range: [50, 200], finnhubProxy: "LQD" },
    { symbol: "GC=F", id: "GOLD", name_zh: "黃金期貨", name_en: "Gold Futures", unit: "USD", decimals: 1, range: [500, 15000] },
    { symbol: "HG=F", id: "COPPER", name_zh: "銅期貨", name_en: "Copper Futures", unit: "USD/lb", decimals: 3, range: [1, 20] },
  ];

  // Category grouping for UI clarity
  const SERIES_CATEGORIES = {
    T10Y2Y: { cat: "rates", label_zh: "利率與孳息曲線", higherBetter: true, threshold: 0 },
    T10Y3M: { cat: "rates", label_zh: "利率與孳息曲線", higherBetter: true, threshold: 0 },
    T10YFF: { cat: "rates", label_zh: "利率與孳息曲線", higherBetter: true, threshold: 0 },
    DGS3MO: { cat: "rates", label_zh: "利率與孳息曲線", higherBetter: null },
    DGS2: { cat: "rates", label_zh: "利率與孳息曲線", higherBetter: null },
    DGS5: { cat: "rates", label_zh: "利率與孳息曲線", higherBetter: null },
    DGS10: { cat: "rates", label_zh: "利率與孳息曲線", higherBetter: null },
    DGS30: { cat: "rates", label_zh: "利率與孳息曲線", higherBetter: null },
    DFF: { cat: "rates", label_zh: "利率與孳息曲線", higherBetter: null },
    WALCL: { cat: "liquidity", label_zh: "流動性與通脹", higherBetter: true },
    WTREGEN: { cat: "liquidity", label_zh: "流動性與通脹", higherBetter: false },
    RRPONTSYD: { cat: "liquidity", label_zh: "流動性與通脹", higherBetter: false },
    M2SL: { cat: "liquidity", label_zh: "流動性與通脹", higherBetter: true },
    DFII10: { cat: "inflation", label_zh: "流動性與通脹", higherBetter: false },
    T10YIE: { cat: "inflation", label_zh: "流動性與通脹", higherBetter: null },
    CPIAUCSL: { cat: "inflation", label_zh: "流動性與通脹", higherBetter: false },
    PCEPILFE: { cat: "inflation", label_zh: "流動性與通脹", higherBetter: false },
    BAMLH0A0HYM2: { cat: "credit", label_zh: "信用與市場壓力", higherBetter: false, threshold: 5.0 },
    VIXCLS: { cat: "credit", label_zh: "信用與市場壓力", higherBetter: false, threshold: 25 },
    NFCI: { cat: "credit", label_zh: "信用與市場壓力", higherBetter: false, threshold: 0 },
    STLFSI4: { cat: "credit", label_zh: "信用與市場壓力", higherBetter: false, threshold: 0 },
    SP500: { cat: "credit", label_zh: "信用與市場壓力", higherBetter: true },
    ICSA: { cat: "labor", label_zh: "勞動市場", higherBetter: false, threshold: 280000 },
    IC4WSA: { cat: "labor", label_zh: "勞動市場", higherBetter: false, threshold: 250000 },
    UNRATE: { cat: "labor", label_zh: "勞動市場", higherBetter: false },
    SAHMREALTIME: { cat: "labor", label_zh: "勞動市場", higherBetter: false, threshold: 0.5 },
    PAYEMS: { cat: "labor", label_zh: "勞動市場", higherBetter: true },
    PERMIT: { cat: "housing", label_zh: "樓市與實體景氣", higherBetter: true },
    HOUST: { cat: "housing", label_zh: "樓市與實體景氣", higherBetter: true },
    INDPRO: { cat: "housing", label_zh: "樓市與實體景氣", higherBetter: true },
    UMCSENT: { cat: "housing", label_zh: "樓市與實體景氣", higherBetter: true },
    CFNAIMA3: { cat: "housing", label_zh: "樓市與實體景氣", higherBetter: true, threshold: -0.7 },
  };

  /* --------------------------------------------------------------------------
   * Math helpers (Standard Normal CDF for NY Fed Probit)
   * -------------------------------------------------------------------------- */
  function erf(x) {
    // Abramowitz and Stegun formula 7.1.26 (max error 1.5e-7)
    const sign = x >= 0 ? 1 : -1;
    const ax = Math.abs(x);
    const a1 = 0.254829592;
    const a2 = -0.284496736;
    const a3 = 1.421413741;
    const a4 = -1.453152027;
    const a5 = 1.061405429;
    const p = 0.3275911;
    const t = 1.0 / (1.0 + p * ax);
    const y =
      1.0 -
      (((((a5 * t + a4) * t + a3) * t + a2) * t + a1) * t) * Math.exp(-ax * ax);
    return sign * y;
  }

  function normCdf(x) {
    return 0.5 * (1.0 + erf(x / Math.SQRT2));
  }

  function nyFedProbitPct(spread10y3m) {
    if (spread10y3m == null || isNaN(spread10y3m)) return null;
    const z = NYFED_ALPHA + NYFED_BETA * spread10y3m;
    const pct = normCdf(z) * 100.0;
    return Math.max(0, Math.min(100, Math.round(pct * 100) / 100));
  }

  /* --------------------------------------------------------------------------
   * Settings & Manual Overrides (localStorage)
   * -------------------------------------------------------------------------- */
  function loadSettings() {
    try {
      const raw = localStorage.getItem(STORAGE_KEYS.SETTINGS);
      return raw ? Object.assign({}, DEFAULT_SETTINGS, JSON.parse(raw)) : Object.assign({}, DEFAULT_SETTINGS);
    } catch (_) {
      return Object.assign({}, DEFAULT_SETTINGS);
    }
  }

  function saveSettings(partial) {
    const next = Object.assign(loadSettings(), partial);
    try {
      localStorage.setItem(STORAGE_KEYS.SETTINGS, JSON.stringify(next));
    } catch (_) {}
    return next;
  }

  function loadManualOverrides() {
    try {
      const raw = localStorage.getItem(STORAGE_KEYS.MANUAL_OVERRIDES);
      return raw ? JSON.parse(raw) : {};
    } catch (_) {
      return {};
    }
  }

  function saveManualOverride(key, patch) {
    const all = loadManualOverrides();
    all[key] = Object.assign({}, all[key] || {}, patch, {
      overridden_at: new Date().toISOString().slice(0, 10),
    });
    try {
      localStorage.setItem(STORAGE_KEYS.MANUAL_OVERRIDES, JSON.stringify(all));
    } catch (_) {}
    return all;
  }

  function clearManualOverrides() {
    try {
      localStorage.removeItem(STORAGE_KEYS.MANUAL_OVERRIDES);
    } catch (_) {}
    return {};
  }

  function buildExportableManualJson(baseManual) {
    const overrides = loadManualOverrides();
    const out = JSON.parse(JSON.stringify(baseManual || { indicators: {} }));
    out.updated = new Date().toISOString().slice(0, 10);
    Object.keys(overrides).forEach((k) => {
      if (!out.indicators[k]) out.indicators[k] = {};
      const ov = overrides[k];
      if (ov.value != null && !isNaN(Number(ov.value))) {
        out.indicators[k].value = Number(ov.value);
        out.indicators[k].value_fmt = String(ov.value);
      }
      if (ov.date) out.indicators[k].date = ov.date;
      if (ov.trend) out.indicators[k].trend = ov.trend;
      if (ov.mom_pct !== undefined && ov.mom_pct !== "") {
        out.indicators[k].mom_pct = Number(ov.mom_pct);
      }
      out.indicators[k].released = ov.overridden_at || out.updated;
    });
    return out;
  }

  /* --------------------------------------------------------------------------
   * US Market Session Clock (ET & HKT)
   * -------------------------------------------------------------------------- */
  function getUsMarketStatus(nowDate) {
    const now = nowDate || new Date();
    let etParts = {};
    let hktStr = "";
    try {
      const etFmt = new Intl.DateTimeFormat("en-US", {
        timeZone: "America/New_York",
        weekday: "short",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
        hour12: false,
      });
      etFmt.formatToParts(now).forEach((p) => {
        etParts[p.type] = p.value;
      });
      hktStr = new Intl.DateTimeFormat("zh-Hant", {
        timeZone: "Asia/Hong_Kong",
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
        hour12: false,
      }).format(now);
    } catch (_) {
      return {
        state: "UNKNOWN",
        label_zh: "美股時段",
        label_en: "US Market",
        isActive: true,
        etTime: "--:--",
        hktTime: now.toLocaleTimeString(),
        recommendedPollSec: 60,
      };
    }

    const wd = etParts.weekday || "";
    const hh = parseInt(etParts.hour || "0", 10) % 24;
    const mm = parseInt(etParts.minute || "0", 10);
    const mins = hh * 60 + mm;
    const isWeekend = wd === "Sat" || wd === "Sun";
    const etTime = `${String(hh).padStart(2, "0")}:${String(mm).padStart(2, "0")}:${etParts.second || "00"} ET`;

    if (isWeekend) {
      return {
        state: "CLOSED",
        label_zh: "美股休市（週末）",
        label_en: "Weekend Closed",
        isActive: false,
        etTime,
        hktTime: hktStr + " HKT",
        recommendedPollSec: 300,
      };
    }
    if (mins >= 9 * 60 + 30 && mins < 16 * 60) {
      return {
        state: "REGULAR",
        label_zh: "美股盤中交易",
        label_en: "US Market Open",
        isActive: true,
        etTime,
        hktTime: hktStr + " HKT",
        recommendedPollSec: 30,
      };
    }
    if (mins >= 4 * 60 && mins < 9 * 60 + 30) {
      return {
        state: "PRE_MARKET",
        label_zh: "美股盤前交易",
        label_en: "Pre-Market",
        isActive: true,
        etTime,
        hktTime: hktStr + " HKT",
        recommendedPollSec: 60,
      };
    }
    if (mins >= 16 * 60 && mins < 20 * 60) {
      return {
        state: "AFTER_HOURS",
        label_zh: "美股盤後交易",
        label_en: "After-Hours",
        isActive: true,
        etTime,
        hktTime: hktStr + " HKT",
        recommendedPollSec: 60,
      };
    }
    return {
      state: "CLOSED",
      label_zh: "美股休市",
      label_en: "Market Closed",
      isActive: false,
      etTime,
      hktTime: hktStr + " HKT",
      recommendedPollSec: 180,
    };
  }

  /* --------------------------------------------------------------------------
   * Freshness & Historical Normal Band Enrichment
   * -------------------------------------------------------------------------- */
  function daysSince(dateStr) {
    if (!dateStr) return null;
    let iso = String(dateStr).trim();
    if (/^\d{4}-\d{2}$/.test(iso)) iso += "-15";
    else if (/^\d{4}-Q([1-4])$/i.test(iso)) {
      const m = iso.match(/^(\d{4})-Q([1-4])$/i);
      const month = String(parseInt(m[2], 10) * 3).padStart(2, "0");
      iso = `${m[1]}-${month}-01`;
    }
    const ts = Date.parse(iso);
    if (isNaN(ts)) return null;
    return Math.max(0, Math.floor((Date.now() - ts) / 86400000));
  }

  function computeNormalPosition(value, normal) {
    if (value == null || !normal || normal.p10 == null || normal.p90 == null) return null;
    const p10 = Number(normal.p10);
    const p90 = Number(normal.p90);
    const med = Number(normal.median != null ? normal.median : normal.mean);
    const span = p90 - p10;
    if (!span || isNaN(span)) return null;
    // Map [p10 - 0.25*span, p90 + 0.25*span] → [0, 100] so markers outside p10-p90 stay visible
    const lo = p10 - span * 0.25;
    const hi = p90 + span * 0.25;
    const pos = Math.max(2, Math.min(98, ((value - lo) / (hi - lo)) * 100));
    const p10Pos = ((p10 - lo) / (hi - lo)) * 100; // 16.67%
    const p90Pos = ((p90 - lo) / (hi - lo)) * 100; // 83.33%
    const medPos = Math.max(2, Math.min(98, ((med - lo) / (hi - lo)) * 100));
    let zone = "normal";
    let zone_zh = "正常帶內";
    if (value < p10) {
      zone = "below_p10";
      zone_zh = "低於歷史 p10";
    } else if (value > p90) {
      zone = "above_p90";
      zone_zh = "高於歷史 p90";
    }
    return {
      pos: Math.round(pos * 10) / 10,
      p10Pos: Math.round(p10Pos * 10) / 10,
      p90Pos: Math.round(p90Pos * 10) / 10,
      medPos: Math.round(medPos * 10) / 10,
      p10_fmt: normal.p10_fmt,
      p90_fmt: normal.p90_fmt,
      median_fmt: normal.median_fmt,
      zone,
      zone_zh,
    };
  }

  function enrichBundle(data, historyRef, liveData) {
    const out = JSON.parse(JSON.stringify(data || {}));
    const overrides = loadManualOverrides();
    const normals = (historyRef && historyRef.normals) || {};

    // 1. Enrich FRED series with deltas, category, normal position, and sync historyRef latest
    if (out.fred) {
      Object.keys(out.fred).forEach((sid) => {
        const s = out.fred[sid];
        const hist = s.history || [];
        const meta = SERIES_CATEGORIES[sid] || { cat: "macro", label_zh: "宏觀指標", higherBetter: null };
        s.category = s.category || meta.cat;
        s.category_zh = meta.label_zh;
        s.higher_is_better = meta.higherBetter;
        s.threshold = meta.threshold !== undefined ? meta.threshold : null;
        s.age_days = daysSince(s.date);

        // Compute clean deltas if backend hasn't already attached metrics
        if (!s.metrics && hist.length >= 2) {
          const latest = Number(s.value);
          const prev = Number(hist[hist.length - 2].v);
          const ref1m = Number(hist[Math.max(0, hist.length - (hist.length > 30 ? 15 : 2))].v);
          const first = Number(hist[0].v);
          s.metrics = {
            delta_1obs: Math.round((latest - prev) * 10000) / 10000,
            pct_1obs: prev ? Math.round(((latest - prev) / Math.abs(prev)) * 10000) / 100 : null,
            delta_1m: Math.round((latest - ref1m) * 10000) / 10000,
            pct_1m: ref1m ? Math.round(((latest - ref1m) / Math.abs(ref1m)) * 10000) / 100 : null,
            delta_window: Math.round((latest - first) * 10000) / 10000,
            pct_window: first ? Math.round(((latest - first) / Math.abs(first)) * 10000) / 100 : null,
          };
        }

        // Attach historical normal band
        if (normals[sid]) {
          s.normal_pos = computeNormalPosition(s.value, normals[sid]);
        }
      });
    }

    // Sync historyRef latest values with fresh data.json so dates never contradict!
    let syncedHistory = historyRef ? JSON.parse(JSON.stringify(historyRef)) : null;
    if (syncedHistory && syncedHistory.normals && out.fred) {
      Object.keys(syncedHistory.normals).forEach((sid) => {
        if (out.fred[sid]) {
          syncedHistory.normals[sid].latest = {
            date: out.fred[sid].date,
            value: out.fred[sid].value,
            value_fmt: out.fred[sid].value_fmt,
            synced_live: true,
          };
        }
      });
    }

    // 2. Apply local manual overrides & staleness detection
    if (out.manual && out.manual.indicators) {
      Object.keys(out.manual.indicators).forEach((k) => {
        const ind = out.manual.indicators[k];
        if (overrides[k]) {
          const ov = overrides[k];
          if (ov.value != null && !isNaN(Number(ov.value))) {
            ind.value = Number(ov.value);
            ind.value_fmt = String(ov.value);
          }
          if (ov.date) ind.date = ov.date;
          if (ov.trend) ind.trend = ov.trend;
          if (ov.mom_pct !== undefined && ov.mom_pct !== "") ind.mom_pct = Number(ov.mom_pct);
          ind.local_override = true;
          ind.released = ov.overridden_at || ind.released;
        }
        const age = daysSince(ind.released || ind.date);
        ind.age_days = age;
        ind.is_stale = age != null && age > 45;
      });
    }

    // 3. Recompute dynamic live badge & site_risk if live quotes or local overrides exist
    const liveQuotes = (liveData && liveData.quotes) || {};
    const recalc = computeLiveBadgeAndRisk(out, liveQuotes, Object.keys(overrides).length > 0);
    out.live_badge = recalc.badge;
    out.live_site_risk = recalc.site_risk;
    out.live_derived = computeLiveDerived(liveQuotes, out);
    out.macro_engine = computeClientMacroEngine(out, liveData, Object.keys(overrides).length > 0);
    out.macro_narrative = computeMacroNarrative(out);
    out.live = liveData || null;

    return { data: out, historyRef: syncedHistory };
  }

  /* --------------------------------------------------------------------------
   * Institutional Macro Bull/Bear Engine (Augments backend or synthesizes live)
   * -------------------------------------------------------------------------- */
  function clampScore(v) {
    return Math.max(0, Math.min(100, Math.round(v)));
  }

  function computeClientMacroEngine(data, liveData, hasManualOverrides) {
    const f = data.fred || {};
    const inds = (data.manual && data.manual.indicators) || {};
    const quotes = (liveData && liveData.quotes) || {};
    const base = data.macro_engine ? JSON.parse(JSON.stringify(data.macro_engine)) : {};

    const numVal = (sid) => (f[sid] && f[sid].value != null ? Number(f[sid].value) : null);
    const livePrice = (sym) => (quotes[sym] && quotes[sym].price != null ? Number(quotes[sym].price) : null);

    // Yield curve (prefer backend full curve, overlay live Yahoo yields if available)
    const ycDefs = [
      { tenor: "3M", sid: "DGS3MO", ysym: "^IRX" },
      { tenor: "2Y", sid: "DGS2", ysym: null },
      { tenor: "5Y", sid: "DGS5", ysym: "^FVX" },
      { tenor: "10Y", sid: "DGS10", ysym: "^TNX" },
      { tenor: "30Y", sid: "DGS30", ysym: "^TYX" },
    ];
    let ycLatest = (base.yield_curve && base.yield_curve.latest && base.yield_curve.latest.slice()) || [];
    let yc1m = (base.yield_curve && base.yield_curve.ago_1m && base.yield_curve.ago_1m.slice()) || [];
    if (!ycLatest.length) {
      ycDefs.forEach((d) => {
        const lv = d.ysym ? livePrice(d.ysym) : null;
        const fv = numVal(d.sid);
        if (lv != null) ycLatest.push({ tenor: d.tenor, sid: d.sid, value: Math.round(lv * 1000) / 1000, live: true });
        else if (fv != null) ycLatest.push({ tenor: d.tenor, sid: d.sid, value: Math.round(fv * 1000) / 1000 });
      });
      // Graceful fallback using FRED DFF + T10YFF / T10Y2Y when individual tenors not yet fetched
      if (ycLatest.length < 3) {
        const dff = numVal("DFF");
        const t10ff = numVal("T10YFF");
        const t210 = numVal("T10Y2Y");
        if (dff != null && t10ff != null) {
          const y10 = dff + t10ff;
          const y2 = t210 != null ? y10 - t210 : y10 - 0.16;
          ycLatest = [
            { tenor: "FF/3M", sid: "DFF", value: Math.round(dff * 100) / 100, estimated: true },
            { tenor: "2Y", sid: "DGS2", value: Math.round(y2 * 100) / 100, estimated: true },
            { tenor: "10Y", sid: "DGS10", value: Math.round(y10 * 100) / 100, estimated: true },
          ];
        }
      }
    } else {
      // Overlay live intraday Yahoo yields onto matching tenors
      ycLatest = ycLatest.map((pt) => {
        const def = ycDefs.find((d) => d.tenor === pt.tenor);
        const lv = def && def.ysym ? livePrice(def.ysym) : null;
        return lv != null ? Object.assign({}, pt, { value: Math.round(lv * 1000) / 1000, live: true }) : pt;
      });
    }

    const cur2s10s = numVal("T10Y2Y");
    const d1m2s10s = (f.T10Y2Y && f.T10Y2Y.metrics && f.T10Y2Y.metrics.delta_1m) || null;
    const trap =
      (base.yield_curve && base.yield_curve.un_inversion_watch) || {
        was_inverted_18m: false,
        current_spread_2s10s: cur2s10s,
        state: cur2s10s != null && cur2s10s < 0 ? "inverted" : d1m2s10s != null && d1m2s10s < -0.1 ? "flattening" : "normal",
        label_zh:
          cur2s10s != null && cur2s10s < 0
            ? "倒掛警示（長短利差為負）"
            : d1m2s10s != null && d1m2s10s < -0.1
            ? "正斜率收窄／趨平中（留意動能）"
            : "正斜率正常區間",
      };
    const yieldCurve = { latest: ycLatest, ago_1m: yc1m, un_inversion_watch: trap };

    // SPX technicals (augment with live price)
    const liveSpx = livePrice("^GSPC");
    let spxTech = base.spx_technicals || null;
    if (spxTech && liveSpx != null) {
      const ma200 = spxTech.ma200;
      const hi52 = Math.max(spxTech.high_52w || liveSpx, liveSpx);
      spxTech = Object.assign({}, spxTech, {
        latest: Math.round(liveSpx * 100) / 100,
        pct_vs_ma200: ma200 ? Math.round(((liveSpx - ma200) / ma200) * 10000) / 100 : null,
        high_52w: Math.round(hi52 * 100) / 100,
        drawdown_52w_pct: hi52 ? Math.round(((liveSpx - hi52) / hi52) * 10000) / 100 : 0,
        live: true,
      });
    } else if (!spxTech && f.SP500 && f.SP500.history && f.SP500.history.length >= 5) {
      const vals = f.SP500.history.map((h) => Number(h.v));
      const cur = liveSpx != null ? liveSpx : Number(f.SP500.value);
      const hi = Math.max.apply(null, vals.concat([cur]));
      const dd = hi ? ((cur - hi) / hi) * 100 : 0;
      spxTech = {
        latest: Math.round(cur * 100) / 100,
        date: f.SP500.date,
        ma50: null,
        ma200: null,
        pct_vs_ma200: null,
        high_52w: Math.round(hi * 100) / 100,
        drawdown_52w_pct: Math.round(dd * 100) / 100,
        golden_cross: null,
        regime_zh: dd > -8 ? "高檔強勢整理" : dd > -15 ? "區間回調警戒" : "顯著回撤（偏弱）",
        approx_window: true,
      };
    }

    // Cycle Clock (Growth vs Inflation/Real-rate)
    let cycleClock = base.cycle_clock || null;
    if (!cycleClock || hasManualOverrides) {
      const ismV = inds.ISM_PMI && inds.ISM_PMI.value != null ? Number(inds.ISM_PMI.value) : null;
      const leiMom = inds.LEI && inds.LEI.mom_pct != null ? Number(inds.LEI.mom_pct) : null;
      const ic4V = numVal("IC4WSA");
      const cfnaiV = numVal("CFNAIMA3");
      const gPts = [];
      if (ismV != null) gPts.push(Math.max(-2, Math.min(2, (ismV - 50) / 3)));
      if (leiMom != null) gPts.push(Math.max(-2, Math.min(2, leiMom * 2.5)));
      if (cfnaiV != null) gPts.push(Math.max(-2, Math.min(2, cfnaiV * 2.2)));
      if (ic4V != null) gPts.push(ic4V < 220000 ? 1.0 : ic4V > 270000 ? -1.0 : 0.0);
      const growthScore = gPts.length ? Math.round((gPts.reduce((a, b) => a + b, 0) / gPts.length) * 100) / 100 : 0;

      const dffV = numVal("DFF");
      const tips10 = numVal("DFII10");
      const be10 = numVal("T10YIE");
      const iPts = [];
      if (be10 != null) iPts.push(Math.max(-2, Math.min(2, (be10 - 2.25) / 0.35)));
      if (tips10 != null) iPts.push(Math.max(-2, Math.min(2, (tips10 - 1.5) / 0.6)));
      else if (dffV != null) iPts.push(Math.max(-2, Math.min(2, (dffV - 3.5) / 1.2)));
      const inflScore = iPts.length ? Math.round((iPts.reduce((a, b) => a + b, 0) / iPts.length) * 100) / 100 : 0.25;

      let quad = "reflation",
        qZh = "過熱／再通脹擴張",
        qDesc = "經濟維持擴張但利率或通脹黏性偏強，宜兼顧估值安全邊際與盈利品質。";
      if (growthScore >= 0 && inflScore < 0) {
        quad = "goldilocks";
        qZh = "復甦／金髮姑娘";
        qDesc = "增長穩健且通脹/實質利率壓力受控，歷史上最利好風險資產與成長股。";
      } else if (growthScore < 0 && inflScore >= 0) {
        quad = "stagflation";
        qZh = "滯脹警戒";
        qDesc = "增長放緩同時利率／物價居高不下，政策空間受限，股債波動上升。";
      } else if (growthScore < 0 && inflScore < 0) {
        quad = "recession";
        qZh = "衰退／通縮防衛";
        qDesc = "增長與通脹同步降溫，防禦資產與長端國債通常較具避險價值。";
      }
      cycleClock = {
        growth_score: growthScore,
        inflation_score: inflScore,
        quadrant: quad,
        label_zh: qZh,
        desc_zh: qDesc,
      };
    }

    // Five-Pillar Composite (augment or compute client-side)
    let fivePillars = base.five_pillars || null;
    if (!fivePillars || hasManualOverrides || liveSpx != null || livePrice("^VIX") != null) {
      const hyV = numVal("BAMLH0A0HYM2");
      const ic4V = numVal("IC4WSA");
      const sahmV = numVal("SAHMREALTIME");
      const vixV = livePrice("^VIX") != null ? livePrice("^VIX") : numVal("VIXCLS");
      const nfciV = numVal("NFCI");
      const ismV = inds.ISM_PMI && inds.ISM_PMI.value != null ? Number(inds.ISM_PMI.value) : null;
      const leiMom = inds.LEI && inds.LEI.mom_pct != null ? Number(inds.LEI.mom_pct) : null;
      const tcbC = inds.TCB_CONSUMER && inds.TCB_CONSUMER.value != null ? Number(inds.TCB_CONSUMER.value) : null;
      const umcV = numVal("UMCSENT");
      const live10y3m = data.live_derived && data.live_derived.spread_10y_3m != null ? data.live_derived.spread_10y_3m : numVal("T10Y3M");
      const tips10 = numVal("DFII10");

      let rS = 55;
      if (cur2s10s != null) rS += cur2s10s > 0.25 ? 22 : cur2s10s > 0 ? 12 : -25;
      if (live10y3m != null) rS += live10y3m > 0.3 ? 18 : live10y3m > 0 ? 8 : -22;
      if (tips10 != null) rS += tips10 < 1.5 ? 10 : tips10 > 2.2 ? -12 : 0;
      if (trap.state === "un_inversion_trap") rS -= 10;

      let lS = 55;
      const nl = base.net_liquidity;
      if (nl && nl.available) lS += nl.status === "expanding" ? 20 : nl.status === "contracting" ? -20 : 0;
      if (nfciV != null) lS += nfciV < -0.2 ? 15 : nfciV > 0.2 ? -25 : 5;
      else if (data.live_derived && data.live_derived.hyg_lqd_change_pct != null) {
        lS += data.live_derived.hyg_lqd_change_pct > 0.1 ? 8 : data.live_derived.hyg_lqd_change_pct < -0.2 ? -10 : 0;
      }
      if (hyV != null) lS += hyV < 3.4 ? 10 : hyV > 4.5 ? -15 : 0;

      let cS = 55;
      if (hyV != null) cS += hyV < 3.2 ? 20 : hyV < 3.8 ? 8 : hyV < 5.0 ? -15 : -35;
      if (vixV != null) cS += vixV < 16 ? 12 : vixV < 22 ? 0 : vixV < 30 ? -15 : -30;
      if (spxTech) {
        if (spxTech.pct_vs_ma200 != null) cS += spxTech.pct_vs_ma200 > 2 ? 15 : spxTech.pct_vs_ma200 > 0 ? 5 : -22;
        else cS += spxTech.drawdown_52w_pct > -6 ? 12 : spxTech.drawdown_52w_pct > -12 ? 0 : -18;
      }

      let labS = 55;
      if (ic4V != null) labS += ic4V < 210000 ? 20 : ic4V < 240000 ? 8 : ic4V < 280000 ? -18 : -32;
      if (sahmV != null) labS += sahmV < 0.2 ? 15 : sahmV < 0.35 ? 0 : sahmV < 0.5 ? -20 : -38;
      else if (numVal("UNRATE") != null) labS += numVal("UNRATE") < 4.2 ? 12 : numVal("UNRATE") > 4.8 ? -15 : 0;

      let eS = 50;
      if (ismV != null) eS += ismV >= 52 ? 18 : ismV >= 50 ? 4 : -20;
      if (leiMom != null) eS += leiMom > 0 ? 10 : leiMom <= -0.3 ? -14 : -6;
      if (tcbC != null) eS += tcbC >= 100 ? 8 : tcbC < 88 ? -10 : 0;
      if (umcV != null) eS += umcV >= 75 ? 8 : umcV < 60 ? -12 : 0;

      const pillars = [
        { id: "rates", label_zh: "利率與曲線", weight: 0.2, score: clampScore(rS) },
        { id: "liquidity", label_zh: "流動性與環境", weight: 0.2, score: clampScore(lS) },
        { id: "credit_tech", label_zh: "信用與技術", weight: 0.25, score: clampScore(cS) },
        { id: "labor", label_zh: "勞動與衰退", weight: 0.2, score: clampScore(labS) },
        { id: "economy", label_zh: "實體與調查", weight: 0.15, score: clampScore(eS) },
      ];
      const composite = clampScore(pillars.reduce((acc, p) => acc + p.score * p.weight, 0));
      const tone = composite >= 62 ? "bull" : composite <= 40 ? "bear" : "neutral";
      fivePillars = {
        composite_bull_score: composite,
        tone,
        label_zh: tone === "bull" ? "偏牛擴張" : tone === "bear" ? "偏熊防衛" : "震盪過渡",
        pillars,
      };
    }

    // 10-Point Signposts fallback
    let signposts = base.signposts || null;
    if (!signposts || hasManualOverrides) {
      const hyV = numVal("BAMLH0A0HYM2");
      const ic4V = numVal("IC4WSA");
      const umcV = numVal("UMCSENT");
      const ismV = inds.ISM_PMI ? Number(inds.ISM_PMI.value) : null;
      const leiMom = inds.LEI && inds.LEI.mom_pct != null ? Number(inds.LEI.mom_pct) : null;
      const vixV = livePrice("^VIX") != null ? livePrice("^VIX") : numVal("VIXCLS");
      const sahmV = numVal("SAHMREALTIME");
      const nfciV = numVal("NFCI");
      const nl = base.net_liquidity;

      signposts = [
        { id: "curve_2s10s", name_zh: "2s10s 曲線 / 解除倒掛", value_fmt: cur2s10s != null ? `${cur2s10s >= 0 ? "+" : ""}${cur2s10s.toFixed(2)} pp` : "—", threshold_zh: "倒掛 <0 或解除觀察", status: trap.state === "inverted" ? "triggered" : trap.state === "ok" || trap.state === "normal" ? "ok" : "watch", pillar: "rates" },
        { id: "sahm", name_zh: "薩姆規則 Sahm Rule", value_fmt: sahmV != null ? `${sahmV.toFixed(2)} pp` : "待同步", threshold_zh: "≥0.50 觸發衰退", status: sahmV == null ? "ok" : sahmV >= 0.5 ? "triggered" : sahmV >= 0.35 ? "watch" : "ok", pillar: "labor" },
        { id: "hy_oas", name_zh: "高收益債利差 HY OAS", value_fmt: hyV != null ? `${hyV.toFixed(2)}%` : "—", threshold_zh: "≥3.5% 留意 / ≥5% 危機", status: hyV == null ? "ok" : hyV >= 5 ? "triggered" : hyV >= 3.5 ? "watch" : "ok", pillar: "credit_tech" },
        { id: "spx_200d", name_zh: "標普500 高檔回撤/均線", value_fmt: spxTech ? (spxTech.pct_vs_ma200 != null ? `${spxTech.pct_vs_ma200 >= 0 ? "+" : ""}${spxTech.pct_vs_ma200.toFixed(1)}%` : `${spxTech.drawdown_52w_pct.toFixed(1)}%`) : "—", threshold_zh: "破200DMA或回撤>10%", status: !spxTech ? "ok" : spxTech.drawdown_52w_pct < -15 ? "triggered" : spxTech.drawdown_52w_pct < -8 ? "watch" : "ok", pillar: "credit_tech" },
        { id: "net_liq", name_zh: "聯儲淨流動性 (3M)", value_fmt: nl && nl.available ? `${nl.chg_3m_b >= 0 ? "+" : ""}${nl.chg_3m_b}B` : "待下次排程", threshold_zh: "<-$50B 為淨回籠", status: !nl || !nl.available ? "ok" : nl.chg_3m_b < -150 ? "triggered" : nl.chg_3m_b < -50 ? "watch" : "ok", pillar: "liquidity" },
        { id: "nfci", name_zh: "芝加哥聯儲 NFCI", value_fmt: nfciV != null ? nfciV.toFixed(2) : "待下次排程", threshold_zh: ">0 金融條件收緊", status: nfciV == null ? "ok" : nfciV > 0.5 ? "triggered" : nfciV > 0 ? "watch" : "ok", pillar: "liquidity" },
        { id: "claims", name_zh: "初領救濟 4週平均", value_fmt: ic4V != null ? Math.round(ic4V).toLocaleString() : "—", threshold_zh: ">250k 警戒 / >280k 惡化", status: ic4V == null ? "ok" : ic4V > 280000 ? "triggered" : ic4V > 240000 ? "watch" : "ok", pillar: "labor" },
        { id: "ism_lei", name_zh: "ISM PMI / LEI 月變動", value_fmt: ismV != null ? `${ismV} / ${leiMom != null ? (leiMom > 0 ? "+" : "") + leiMom + "%" : "—"}` : "—", threshold_zh: "PMI<50 或 LEI 連跌", status: ismV != null && ismV < 48 ? "triggered" : (leiMom != null && leiMom < -0.2) || (ismV != null && ismV < 50) ? "watch" : "ok", pillar: "economy" },
        { id: "sentiment", name_zh: "消費者信心與預期", value_fmt: umcV != null ? `UMC ${umcV.toFixed(1)}` : "—", threshold_zh: "UMC<65 / TCB預期<80", status: umcV != null && umcV < 55 ? "triggered" : umcV != null && umcV < 65 ? "watch" : "ok", pillar: "economy" },
        { id: "vix", name_zh: "VIX 恐慌指數", value_fmt: vixV != null ? vixV.toFixed(2) : "待同步", threshold_zh: "≥20 警戒 / ≥30 恐慌", status: vixV == null ? "ok" : vixV >= 30 ? "triggered" : vixV >= 20 ? "watch" : "ok", pillar: "credit_tech" },
      ];
    }

    // Active Divergences
    let divergences = base.divergences || [];
    if (!divergences.length || hasManualOverrides) {
      divergences = [];
      const hyV = numVal("BAMLH0A0HYM2");
      const umcV = numVal("UMCSENT");
      const ic4V = numVal("IC4WSA");
      const ismV = inds.ISM_PMI ? Number(inds.ISM_PMI.value) : null;
      const leiMom = inds.LEI && inds.LEI.mom_pct != null ? Number(inds.LEI.mom_pct) : null;
      if (hyV != null && spxTech && hyV >= 3.5 && spxTech.drawdown_52w_pct > -8) {
        divergences.push({
          severity: "watch",
          title_zh: "股債信用背離",
          detail_zh: `標普 500 仍在高檔（回撤 ${spxTech.drawdown_52w_pct.toFixed(1)}%），但高收益債利差 HY OAS 升至 ${hyV.toFixed(2)}%（逼近歷史 p90），需警惕信用市場領先股市轉弱。`,
        });
      }
      if (umcV != null && umcV < 60 && ic4V != null && ic4V < 220000) {
        divergences.push({
          severity: "watch",
          title_zh: "軟硬數據明顯分歧",
          detail_zh: `硬數據就業極度強勁（4週初領 ${Math.round(ic4V).toLocaleString()}），但密歇根消費者信心僅 ${umcV.toFixed(1)}（低於歷史 p10），反映家庭對物價與利率體感偏弱。`,
        });
      }
      if (leiMom != null && leiMom < -0.2 && ismV != null && ismV >= 52) {
        divergences.push({
          severity: "watch",
          title_zh: "領先指標 vs 製造業分歧",
          detail_zh: `ISM 製造業 PMI (${ismV}) 維持強擴張，但 Conference Board LEI 月跌 ${leiMom}%（建築許可與消費預期拖累未來 6 個月動能）。`,
        });
      }
      if (trap.state === "un_inversion_trap" || trap.state === "flattening") {
        divergences.push({ severity: "info", title_zh: "殖利率曲線動能提醒", detail_zh: trap.label_zh });
      }
    }

    return {
      generated_at: base.generated_at || data.generated_at,
      net_liquidity: base.net_liquidity || null,
      yoy_derived: base.yoy_derived || {},
      spx_technicals: spxTech,
      yield_curve: yieldCurve,
      cycle_clock: cycleClock,
      five_pillars: fivePillars,
      signposts,
      divergences,
    };
  }

  function computeMacroNarrative(data) {
    const b = data.live_badge || data.badge || {};
    const me = data.macro_engine || {};
    const fp = me.five_pillars || {};
    const cc = me.cycle_clock || {};
    const pp = (data.public_probs && data.public_probs.primary) || {};
    const f = data.fred || {};

    const parts = [];
    parts.push(
      `綜合五大宏觀支柱評分 ${fp.composite_bull_score != null ? fp.composite_bull_score : "—"}/100（${fp.label_zh || b.status}）與核心 5 票規則（${b.score >= 0 ? "+" : ""}${b.score}/${b.votes_cast || 5} 票 · ${b.status}），目前美林時鐘定位於「${cc.label_zh || "擴張觀察"}」。`
    );
    const highlights = [];
    if (f.T10Y2Y) highlights.push(`2s10s 利差 ${f.T10Y2Y.value >= 0 ? "+" : ""}${f.T10Y2Y.value_fmt} pp`);
    if (f.IC4WSA) highlights.push(`4週初領救濟 ${f.IC4WSA.value_fmt} 維持低位`);
    if (f.BAMLH0A0HYM2) highlights.push(`HY OAS ${f.BAMLH0A0HYM2.value_fmt}%`);
    if (pp.value_pct != null) highlights.push(`NY Fed 12個月衰退概率 ${Number(pp.value_pct).toFixed(1)}%（明顯低於 2000 年 38.4% 與 2007 年 36.9% 衰退前水位）`);
    if (highlights.length) parts.push(highlights.join("，") + "。");

    const divs = me.divergences || [];
    if (divs.length) {
      parts.push(`關鍵背離提示：${divs.slice(0, 2).map((d) => d.title_zh).join("、")}，建議配合下方雙軸疊圖與熊市預警清單持續追蹤拐點。`);
    }
    return parts.join("");
  }

  function getUpcomingMacroCalendar(nowDate) {
    const now = nowDate || new Date();
    const y = now.getFullYear();
    const m = now.getMonth();
    const nextDate = (day) => {
      let dt = new Date(y, m, day);
      if (dt < now) dt = new Date(y, m + 1, day);
      return `${dt.getFullYear()}-${String(dt.getMonth() + 1).padStart(2, "0")}-${String(dt.getDate()).padStart(2, "0")}`;
    };
    // Next Thursday for Weekly Initial Claims
    const dow = now.getDay();
    const daysToThu = (4 - dow + 7) % 7 || 7;
    const thu = new Date(now.getTime() + daysToThu * 86400000);
    const thuStr = `${thu.getFullYear()}-${String(thu.getMonth() + 1).padStart(2, "0")}-${String(thu.getDate()).padStart(2, "0")}`;

    return [
      { date: thuStr, name_zh: "初領失業救濟 (ICSA)", cadence: "每週四 21:30 HKT", impact: "high", target: "勞動市場" },
      { date: nextDate(1), name_zh: "ISM 製造業 PMI", cadence: "每月首個工作日 23:00 HKT", impact: "high", target: "手動指標" },
      { date: nextDate(5), name_zh: "非農就業 NFP / 失業率", cadence: "每月首個週五 21:30 HKT", impact: "high", target: "薩姆規則" },
      { date: nextDate(12), name_zh: "美國 CPI 通脹報告", cadence: "每月中旬 21:30 HKT", impact: "high", target: "美林時鐘" },
      { date: nextDate(19), name_zh: "Conference Board LEI", cadence: "每月約 18–22 日", impact: "med", target: "手動指標" },
      { date: nextDate(27), name_zh: "核心 PCE / TCB 消費者信心", cadence: "每月底 21:30–23:00 HKT", impact: "high", target: "手動/FRED" },
    ].sort((a, b) => a.date.localeCompare(b.date));
  }

  /* --------------------------------------------------------------------------
   * Client-Side Signal & Risk Recalculation (Mirrors scripts/fetch_fred.py)
   * -------------------------------------------------------------------------- */
  function computeLiveDerived(quotes, data) {
    const tnx = quotes["^TNX"];
    const irx = quotes["^IRX"];
    const hyg = quotes["HYG"];
    const lqd = quotes["LQD"];
    const gold = quotes["GC=F"];
    const copper = quotes["HG=F"];
    const vix = quotes["^VIX"];
    const spx = quotes["^GSPC"];

    let live10y3m = null;
    let liveNyFedPct = null;
    if (tnx && irx && tnx.price != null && irx.price != null) {
      live10y3m = Math.round((tnx.price - irx.price) * 1000) / 1000;
      liveNyFedPct = nyFedProbitPct(live10y3m);
    }

    let hygLqdRatio = null;
    let hygLqdChangePct = null;
    if (hyg && lqd && hyg.price && lqd.price) {
      hygLqdRatio = Math.round((hyg.price / lqd.price) * 10000) / 10000;
      if (hyg.prevClose && lqd.prevClose) {
        const prevRatio = hyg.prevClose / lqd.prevClose;
        hygLqdChangePct = Math.round(((hygLqdRatio - prevRatio) / prevRatio) * 10000) / 100;
      }
    }

    let copperGoldRatio = null;
    if (copper && gold && copper.price && gold.price) {
      copperGoldRatio = Math.round(((copper.price * 1000) / gold.price) * 1000) / 1000;
    }

    // Compare live SPX to FRED SPX lookback reference
    let spxLiveVsRefPct = null;
    const fredSpx = data && data.fred && data.fred.SP500;
    if (spx && spx.price && fredSpx && fredSpx.history && fredSpx.history.length >= 3) {
      const refIdx = Math.max(0, Math.floor(fredSpx.history.length / 3));
      const prior = fredSpx.history[refIdx].v;
      if (prior) {
        spxLiveVsRefPct = Math.round(((spx.price - prior) / prior) * 1000) / 10;
      }
    }

    return {
      spread_10y_3m: live10y3m,
      nyfed_live_probit_pct: liveNyFedPct,
      hyg_lqd_ratio: hygLqdRatio,
      hyg_lqd_change_pct: hygLqdChangePct,
      copper_gold_ratio: copperGoldRatio,
      vix_regime:
        vix && vix.price != null
          ? vix.price >= 30
            ? { level: "panic", label_zh: "恐慌區 (≥30)" }
            : vix.price >= 20
            ? { level: "elevated", label_zh: "警戒區 (20–30)" }
            : { level: "calm", label_zh: "平靜區 (<20)" }
          : null,
      spx_live_vs_ref_pct: spxLiveVsRefPct,
    };
  }

  function computeLiveBadgeAndRisk(data, quotes, hasOverrides) {
    const baseBadge = data.badge || {};
    const baseRisk = data.site_risk || {};
    const liveSpx = quotes && quotes["^GSPC"] && quotes["^GSPC"].price;
    if (!liveSpx && !hasOverrides) {
      return { badge: baseBadge, site_risk: baseRisk };
    }

    const votes = [];
    const add = (name, vote, detail, isLive) => votes.push({ name, vote, detail, isLive: !!isLive });

    // 1) 2s10s
    const t = data.fred && data.fred.T10Y2Y;
    if (t) {
      const v = Number(t.value);
      if (v > 0.1) add("2s10s", 1, `+${v.toFixed(2)} pp 正斜率`, false);
      else if (v < -0.05) add("2s10s", -1, `${v.toFixed(2)} pp 倒掛`, false);
      else add("2s10s", 0, `${v.toFixed(2)} pp 接近平坦`, false);
    }

    // 2) ISM PMI (supports live browser override!)
    const ism = data.manual && data.manual.indicators && data.manual.indicators.ISM_PMI;
    if (ism && ism.value != null) {
      const pv = Number(ism.value);
      const tag = ism.local_override ? " (本地更新)" : "";
      if (pv >= 52) add("ISM PMI", 1, `${pv} ≥ 52 擴張${tag}`, !!ism.local_override);
      else if (pv < 48) add("ISM PMI", -1, `${pv} < 48 收縮${tag}`, !!ism.local_override);
      else add("ISM PMI", 0, `${pv} 近臨界${tag}`, !!ism.local_override);
    }

    // 3) Claims
    const claims = (data.fred && (data.fred.IC4WSA || data.fred.ICSA)) || null;
    if (claims && claims.history && claims.history.length >= 5) {
      const latest = Number(claims.value);
      const prior = Number(claims.history[Math.max(0, claims.history.length - 5)].v);
      const pct = prior ? (latest - prior) / prior : 0;
      if (latest > 280000 || pct > 0.08) add("失業救濟", -1, `${Math.round(latest).toLocaleString()}（升幅/高水平）`, false);
      else if (latest < 230000 && pct < 0.03) add("失業救濟", 1, `${Math.round(latest).toLocaleString()} 低位穩定`, false);
      else add("失業救濟", 0, `${Math.round(latest).toLocaleString()} 中性`, false);
    }

    // 4) HY OAS
    const hy = data.fred && data.fred.BAMLH0A0HYM2;
    if (hy) {
      const hv = Number(hy.value);
      const hist = hy.history || [];
      const prior = hist.length >= 2 ? Number(hist[Math.max(0, hist.length - 22)].v) : hv;
      const widen = hv - prior;
      if (hv >= 5.0 || widen >= 0.5) add("HY OAS", -1, `${hv.toFixed(2)}%（走闊）`, false);
      else if (hv <= 3.5 && widen <= 0.15) add("HY OAS", 1, `${hv.toFixed(2)}% 偏緊`, false);
      else add("HY OAS", 0, `${hv.toFixed(2)}% 中性`, false);
    }

    // 5) S&P 500 — uses LIVE intraday price if available!
    const spx = data.fred && data.fred.SP500;
    if (spx && spx.history && spx.history.length) {
      const latest = liveSpx ? Number(liveSpx) : Number(spx.value);
      const prior = Number(spx.history[Math.max(0, Math.floor(spx.history.length / 3))].v);
      const ret = prior ? (latest - prior) / prior : 0;
      const tag = liveSpx ? " (盤中實時)" : "";
      if (ret > 0.03) add("標普500", 1, `相對近期 +${(ret * 100).toFixed(1)}%${tag}`, !!liveSpx);
      else if (ret < -0.05) add("標普500", -1, `相對近期 ${(ret * 100).toFixed(1)}%${tag}`, !!liveSpx);
      else add("標普500", 0, `相對近期 ${ret >= 0 ? "+" : ""}${(ret * 100).toFixed(1)}%${tag}`, !!liveSpx);
    }

    const score = votes.reduce((a, b) => a + b.vote, 0);
    const n = votes.length || 1;
    let status = "過渡",
      status_en = "Transitional",
      tone = "neutral";
    if (score >= 2) {
      status = "偏牛";
      status_en = "Lean bullish";
      tone = "bull";
    } else if (score <= -2) {
      status = "偏熊";
      status_en = "Lean bearish";
      tone = "bear";
    }

    const raw = (100.0 * (n - score)) / (2.0 * n);
    const clamped = Math.max(5, Math.min(95, Math.round(raw * 10) / 10));

    return {
      badge: Object.assign({}, baseBadge, {
        status,
        status_en,
        tone,
        score,
        votes_cast: n,
        votes,
        is_live_recalc: !!liveSpx || !!hasOverrides,
      }),
      site_risk: Object.assign({}, baseRisk, {
        value_pct: clamped,
        value_pct_raw: raw,
        score,
        votes_cast: n,
        status,
        status_en,
        tone,
        is_live_recalc: !!liveSpx || !!hasOverrides,
      }),
    };
  }

  /* --------------------------------------------------------------------------
   * Network Fetchers (Resilient multi-tier with strict timeout & validation)
   * -------------------------------------------------------------------------- */
  async function fetchJsonWithTimeout(url, timeoutMs) {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), timeoutMs || 7000);
    try {
      const resp = await fetch(url, { signal: ctrl.signal, cache: "no-store" });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      return await resp.json();
    } finally {
      clearTimeout(timer);
    }
  }

  function normalizeQuote(spec, price, prevClose, meta) {
    if (price == null || isNaN(price)) return null;
    let p = Number(price);
    let pc = prevClose != null && !isNaN(prevClose) ? Number(prevClose) : null;
    // Yahoo yield tickers (^TNX, ^IRX, ^TYX) sometimes return 10x yield (e.g. 42.5 => 4.25%)
    if (spec.yahooScaleCheck && p > 20) {
      p = p / 10.0;
      if (pc != null && pc > 20) pc = pc / 10.0;
    }
    if (spec.range && (p < spec.range[0] || p > spec.range[1])) return null;
    const change = pc != null ? p - pc : null;
    const changePct = pc ? (change / pc) * 100 : null;
    return {
      symbol: spec.symbol,
      id: spec.id,
      name_zh: spec.name_zh,
      name_en: spec.name_en,
      unit: spec.unit,
      decimals: spec.decimals,
      invertColor: !!spec.invertColor,
      price: Math.round(p * 10000) / 10000,
      prevClose: pc != null ? Math.round(pc * 10000) / 10000 : null,
      change: change != null ? Math.round(change * 10000) / 10000 : null,
      changePct: changePct != null ? Math.round(changePct * 100) / 100 : null,
      marketState: (meta && meta.marketState) || null,
      timestamp: (meta && meta.regularMarketTime) ? new Date(meta.regularMarketTime * 1000).toISOString() : new Date().toISOString(),
      spark: (meta && meta.spark) || null,
      source: (meta && meta.source) || "live",
    };
  }

  async function fetchViaCloudflareWorker(workerUrl) {
    const clean = workerUrl.replace(/\/+$/, "");
    const syms = LIVE_SYMBOLS.map((s) => s.symbol).join(",");
    const payload = await fetchJsonWithTimeout(`${clean}/quotes?symbols=${encodeURIComponent(syms)}&_=${Date.now()}`, 7000);
    const quotes = {};
    LIVE_SYMBOLS.forEach((spec) => {
      const q = payload.quotes && payload.quotes[spec.symbol];
      if (!q) return;
      const norm = normalizeQuote(spec, q.price, q.prevClose, {
        marketState: q.marketState,
        regularMarketTime: q.regularMarketTime,
        spark: q.spark,
        source: "cloudflare_worker",
      });
      if (norm) quotes[spec.symbol] = norm;
    });
    if (!Object.keys(quotes).length) throw new Error("Worker returned 0 quotes");
    return { quotes, source: "cloudflare_worker", fetched_at: new Date().toISOString() };
  }

  async function fetchViaFinnhub(apiKey) {
    const targets = LIVE_SYMBOLS.filter((s) => s.finnhubProxy);
    const quotes = {};
    await Promise.all(
      targets.map(async (spec) => {
        try {
          const url = `https://finnhub.io/api/v1/quote?symbol=${encodeURIComponent(spec.finnhubProxy)}&token=${encodeURIComponent(apiKey)}`;
          const j = await fetchJsonWithTimeout(url, 6000);
          if (j && j.c > 0) {
            // Finnhub proxies like SPY/QQQ/IWM use ETF price; store under ETF id & mark proxy
            quotes[spec.symbol] = {
              symbol: spec.finnhubProxy,
              id: spec.id,
              name_zh: `${spec.name_zh} (${spec.finnhubProxy})`,
              name_en: `${spec.name_en} (${spec.finnhubProxy})`,
              unit: "USD",
              decimals: 2,
              price: j.c,
              prevClose: j.pc,
              change: j.d,
              changePct: j.dp,
              timestamp: j.t ? new Date(j.t * 1000).toISOString() : new Date().toISOString(),
              source: "finnhub_direct",
            };
          }
        } catch (_) {}
      })
    );
    if (!Object.keys(quotes).length) throw new Error("Finnhub returned 0 quotes");
    return { quotes, source: "finnhub_direct", fetched_at: new Date().toISOString() };
  }

  async function fetchYahooSingleViaProxy(spec) {
    const targetUrl = `https://query1.finance.yahoo.com/v8/finance/chart/${encodeURIComponent(spec.symbol)}?interval=15m&range=1d`;
    const relays = [
      (u) => `https://corsproxy.io/?url=${encodeURIComponent(u)}`,
      (u) => `https://api.allorigins.win/raw?url=${encodeURIComponent(u)}`,
      (u) => `https://api.codetabs.com/v1/proxy?quest=${encodeURIComponent(u)}`,
    ];
    for (let i = 0; i < relays.length; i++) {
      try {
        const j = await fetchJsonWithTimeout(relays[i](targetUrl), 5500);
        const res = j && j.chart && j.chart.result && j.chart.result[0];
        if (!res || !res.meta) continue;
        const m = res.meta;
        const closes = (res.indicators && res.indicators.quote && res.indicators.quote[0] && res.indicators.quote[0].close) || [];
        const spark = closes.filter((v) => typeof v === "number" && !isNaN(v)).slice(-24);
        const norm = normalizeQuote(spec, m.regularMarketPrice, m.chartPreviousClose || m.previousClose, {
          marketState: m.marketState,
          regularMarketTime: m.regularMarketTime,
          spark,
          source: "yahoo_browser_live",
        });
        if (norm) return norm;
      } catch (_) {
        // try next relay
      }
    }
    return null;
  }

  async function fetchViaBrowserYahoo() {
    // Prioritize core 6 real-time macro tickers first for speed
    const priority = LIVE_SYMBOLS.slice(0, 10);
    const results = await Promise.all(priority.map(fetchYahooSingleViaProxy));
    const quotes = {};
    results.forEach((q) => {
      if (q) quotes[q.symbol] = q;
    });
    if (!Object.keys(quotes).length) throw new Error("Browser CORS relays unreachable");
    return { quotes, source: "yahoo_browser_live", fetched_at: new Date().toISOString() };
  }

  async function fetchServerLiveJson(settings) {
    const candidates = ["live.json?_=" + Date.now()];
    if (settings.liveBranchRawUrl && location.protocol.startsWith("http")) {
      candidates.push(settings.liveBranchRawUrl + "?_=" + Date.now());
    }
    for (let i = 0; i < candidates.length; i++) {
      try {
        const j = await fetchJsonWithTimeout(candidates[i], 5000);
        if (j && j.quotes && Object.keys(j.quotes).length) {
          return j;
        }
      } catch (_) {}
    }
    return null;
  }

  /* --------------------------------------------------------------------------
   * Main Controller Class
   * -------------------------------------------------------------------------- */
  class MacroLiveController {
    constructor(opts) {
      this.opts = opts || {};
      this.settings = loadSettings();
      this.baseData = null;
      this.baseHistory = null;
      this.liveData = null;
      this.countdown = this.settings.pollSeconds;
      this._tickTimer = null;
      this._isFetching = false;
      this._listeners = { update: [], status: [], tick: [] };
    }

    on(event, fn) {
      if (this._listeners[event]) this._listeners[event].push(fn);
      return this;
    }

    _emit(event, payload) {
      (this._listeners[event] || []).forEach((fn) => {
        try {
          fn(payload);
        } catch (err) {
          console.error("[MacroLiveEngine]", err);
        }
      });
    }

    async init() {
      this._emit("status", { state: "loading", text: "載入官方 FRED 與歷史基準數據…" });
      // Load cached live quotes first for instant first paint
      try {
        const cached = localStorage.getItem(STORAGE_KEYS.LAST_LIVE);
        if (cached) this.liveData = JSON.parse(cached);
      } catch (_) {}

      const ts = Date.now();
      const [dataRes, histRes, manualRes, serverLive] = await Promise.allSettled([
        fetchJsonWithTimeout(`data.json?_=${ts}`, 10000),
        fetchJsonWithTimeout(`history_ref.json?_=${ts}`, 10000),
        fetchJsonWithTimeout(`manual.json?_=${ts}`, 8000),
        fetchServerLiveJson(this.settings),
      ]);

      if (dataRes.status === "fulfilled") {
        this.baseData = dataRes.value;
      } else {
        throw new Error("無法載入 data.json: " + (dataRes.reason && dataRes.reason.message));
      }

      // Auto-merge standalone manual.json whenever it is newer than data.json's embedded copy
      if (manualRes.status === "fulfilled" && manualRes.value && manualRes.value.indicators) {
        const embeddedDate = String((this.baseData.manual && this.baseData.manual.updated) || "");
        const standaloneDate = String(manualRes.value.updated || "");
        if (!embeddedDate || standaloneDate >= embeddedDate) {
          this.baseData.manual = manualRes.value;
        }
      }

      if (histRes.status === "fulfilled") {
        this.baseHistory = histRes.value;
      }

      if (serverLive.status === "fulfilled" && serverLive.value) {
        this.liveData = serverLive.value;
      }

      this._emitEnriched("static_loaded");

      // Trigger non-blocking Tier-1 live intraday fetch immediately
      if (this.settings.enableBrowserLive) {
        this.refreshLive({ includeStatic: false });
      }

      this.startPolling();
      this._bindVisibility();
    }

    _emitEnriched(reason) {
      if (!this.baseData) return;
      const enriched = enrichBundle(this.baseData, this.baseHistory, this.liveData);
      this._emit("update", {
        data: enriched.data,
        historyRef: enriched.historyRef,
        live: this.liveData,
        market: getUsMarketStatus(),
        settings: this.settings,
        reason,
      });
    }

    async refreshLive(options) {
      if (this._isFetching) return;
      this._isFetching = true;
      const includeStatic = !options || options.includeStatic !== false;
      this._emit("status", { state: "syncing", text: "正在同步實時市場報價…" });

      try {
        // Optionally refresh data.json + manual.json + live.json from server
        if (includeStatic) {
          const [d, m, sl] = await Promise.allSettled([
            fetchJsonWithTimeout(`data.json?_=${Date.now()}`, 8000),
            fetchJsonWithTimeout(`manual.json?_=${Date.now()}`, 6000),
            fetchServerLiveJson(this.settings),
          ]);
          if (d.status === "fulfilled" && d.value) this.baseData = d.value;
          if (m.status === "fulfilled" && m.value && m.value.indicators && this.baseData) {
            const emb = String((this.baseData.manual && this.baseData.manual.updated) || "");
            if (!emb || String(m.value.updated || "") >= emb) this.baseData.manual = m.value;
          }
          if (sl.status === "fulfilled" && sl.value) this.liveData = sl.value;
        }

        // Tier-1 Browser Live Quotes
        let freshLive = null;
        if (this.settings.enableBrowserLive) {
          if (this.settings.proxyUrl) {
            try {
              freshLive = await fetchViaCloudflareWorker(this.settings.proxyUrl);
            } catch (_) {}
          }
          if (!freshLive && this.settings.finnhubKey) {
            try {
              freshLive = await fetchViaFinnhub(this.settings.finnhubKey);
            } catch (_) {}
          }
          if (!freshLive) {
            try {
              freshLive = await fetchViaBrowserYahoo();
            } catch (_) {}
          }
        }

        if (freshLive && Object.keys(freshLive.quotes || {}).length) {
          // Merge onto previous live quotes so partial failures keep good quotes
          const merged = Object.assign({}, (this.liveData && this.liveData.quotes) || {}, freshLive.quotes);
          this.liveData = {
            quotes: merged,
            source: freshLive.source,
            fetched_at: freshLive.fetched_at,
            fetched_at_hkt: new Date().toLocaleTimeString("zh-Hant", { hour12: false }) + " HKT",
          };
          try {
            localStorage.setItem(STORAGE_KEYS.LAST_LIVE, JSON.stringify(this.liveData));
          } catch (_) {}
          this._emit("status", {
            state: "live",
            text: `實時已同步 · ${this.liveData.fetched_at_hkt}`,
            source: freshLive.source,
          });
        } else if (this.liveData && Object.keys(this.liveData.quotes || {}).length) {
          this._emit("status", {
            state: "cached",
            text: `使用最新伺服快照 (${this.liveData.source || "live.json"})`,
            source: this.liveData.source || "live.json",
          });
        } else {
          this._emit("status", {
            state: "fred_only",
            text: `FRED 官方收盤基準 · 實時報價需開啟瀏覽器連線或設定 Proxy`,
            source: "fred_json",
          });
        }

        this._emitEnriched("live_refresh");
      } finally {
        this._isFetching = false;
        this.countdown = this.settings.pollSeconds;
      }
    }

    updateSettings(partial) {
      this.settings = saveSettings(partial);
      this.countdown = this.settings.pollSeconds;
      if (this.settings.autoRefresh) this.startPolling();
      else this.stopPolling();
      this._emitEnriched("settings_updated");
    }

    overrideManual(key, patch) {
      saveManualOverride(key, patch);
      this._emitEnriched("manual_override");
    }

    resetManualOverrides() {
      clearManualOverrides();
      this._emitEnriched("manual_reset");
    }

    downloadManualJson() {
      const obj = buildExportableManualJson(this.baseData && this.baseData.manual);
      const blob = new Blob([JSON.stringify(obj, null, 2) + "\n"], { type: "application/json" });
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = "manual.json";
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 2000);
    }

    startPolling() {
      this.stopPolling();
      if (!this.settings.autoRefresh) return;
      this.countdown = this.settings.pollSeconds;
      this._tickTimer = setInterval(() => {
        if (document.hidden) return;
        this.countdown -= 1;
        this._emit("tick", {
          countdown: Math.max(0, this.countdown),
          market: getUsMarketStatus(),
        });
        if (this.countdown <= 0) {
          this.countdown = this.settings.pollSeconds;
          this.refreshLive({ includeStatic: true });
        }
      }, 1000);
    }

    stopPolling() {
      if (this._tickTimer) {
        clearInterval(this._tickTimer);
        this._tickTimer = null;
      }
    }

    _bindVisibility() {
      document.addEventListener("visibilitychange", () => {
        if (!document.hidden && this.settings.autoRefresh) {
          this.refreshLive({ includeStatic: true });
        }
      });
    }
  }

  global.MacroLiveEngine = {
    Controller: MacroLiveController,
    LIVE_SYMBOLS,
    SERIES_CATEGORIES,
    nyFedProbitPct,
    getUsMarketStatus,
    computeNormalPosition,
    computeClientMacroEngine,
    computeMacroNarrative,
    getUpcomingMacroCalendar,
    daysSince,
    loadSettings,
    saveSettings,
    loadManualOverrides,
    buildExportableManualJson,
    enrichBundle,
  };
})(window);
