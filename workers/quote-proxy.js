/**
 * Optional Free-Tier Cloudflare Worker — CORS-Free Real-Time Market Quote Relay
 *
 * Deploy in 60 seconds (100,000 free requests/day):
 *   1. Cloudflare Dashboard → Workers & Pages → Create Worker
 *   2. Paste this file → Deploy
 *   3. Copy your Worker URL (e.g. https://usli-quotes.yourname.workers.dev)
 *      into the dashboard Settings drawer (實時連線設定).
 *
 * Endpoint:
 *   GET /quotes?symbols=^GSPC,^VIX,^TNX,^IRX,HYG,LQD,DX-Y.NYB,^RUT,GC=F,HG=F
 */

const ALLOWED_SYMBOLS = new Set([
  "^GSPC", "^IXIC", "^RUT", "^VIX",
  "^TNX", "^IRX", "^FVX", "^TYX",
  "DX-Y.NYB", "HYG", "LQD", "GC=F", "HG=F", "CL=F",
  "SPY", "QQQ", "IWM", "TLT", "SHY",
]);

const CORS_HEADERS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type",
};

async function fetchYahooSymbol(sym) {
  const url = `https://query1.finance.yahoo.com/v8/finance/chart/${encodeURIComponent(sym)}?interval=15m&range=1d`;
  const resp = await fetch(url, {
    headers: {
      "User-Agent": "Mozilla/5.0 (compatible; USLeadingIndicators/2.0)",
      Accept: "application/json",
    },
    cf: { cacheTtl: 15, cacheEverything: true },
  });
  if (!resp.ok) return null;
  const json = await resp.json();
  const res = json?.chart?.result?.[0];
  if (!res?.meta) return null;
  const m = res.meta;
  const closes = res?.indicators?.quote?.[0]?.close || [];
  return {
    symbol: sym,
    price: m.regularMarketPrice,
    prevClose: m.chartPreviousClose ?? m.previousClose ?? null,
    marketState: m.marketState ?? null,
    regularMarketTime: m.regularMarketTime ?? null,
    spark: closes.filter((v) => typeof v === "number" && !Number.isNaN(v)).slice(-24),
  };
}

export default {
  async fetch(request) {
    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: CORS_HEADERS });
    }
    const url = new URL(request.url);
    if (url.pathname !== "/quotes" && url.pathname !== "/") {
      return new Response(JSON.stringify({ error: "Not found" }), {
        status: 404,
        headers: { ...CORS_HEADERS, "Content-Type": "application/json" },
      });
    }

    const rawSyms = (url.searchParams.get("symbols") || "^GSPC,^VIX,^TNX,^IRX,HYG,LQD").split(",");
    const symbols = rawSyms.map((s) => s.trim()).filter((s) => ALLOWED_SYMBOLS.has(s)).slice(0, 16);

    const results = await Promise.all(
      symbols.map(async (s) => {
        try {
          return [s, await fetchYahooSymbol(s)];
        } catch (_) {
          return [s, null];
        }
      })
    );

    const quotes = {};
    for (const [sym, data] of results) {
      if (data) quotes[sym] = data;
    }

    return new Response(
      JSON.stringify({
        fetched_at: new Date().toISOString(),
        source: "cloudflare_worker",
        quotes,
      }),
      {
        status: 200,
        headers: {
          ...CORS_HEADERS,
          "Content-Type": "application/json",
          "Cache-Control": "public, max-age=15",
        },
      }
    );
  },
};
