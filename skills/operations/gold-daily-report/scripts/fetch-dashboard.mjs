#!/usr/bin/env node
/**
 * Gold daily dashboard snapshot fetcher.
 *
 * Pulls the fast variables of the "six hands" gold framework from primary or
 * near-primary sources and prints one JSON object on stdout. Stdlib only,
 * Node >= 18 (node:http / node:https, no third-party packages).
 *
 * Design rules:
 *   - One failing source must never poison the rest: each fetch is isolated and
 *     reports null plus a warning entry.
 *   - Every numeric field carries its own observation date, so a stale monthly
 *     series can never masquerade as today's move.
 *   - 10Y real yield comes from daily_treasury_real_yield_curve. The nominal
 *     curve is a SEPARATE series; never label nominal 10Y as TIPS.
 *
 * Usage:
 *   node fetch-dashboard.mjs                 # JSON to stdout
 *   node fetch-dashboard.mjs --out snap.json # also write to file
 *   node fetch-dashboard.mjs --compact       # single-line JSON
 */

import { writeFileSync } from "node:fs";
import http from "node:http";
import https from "node:https";
import zlib from "node:zlib";

const TIMEOUT_MS = 20_000;
const UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36";

const warnings = [];

/**
 * GET via node:https instead of global fetch. On this class of host, undici
 * stalls on treasurydirect.gov and is reset by push2.eastmoney.com while the
 * TLSv1.2 / HTTP1.1 path succeeds, so the stdlib client is the reliable one.
 */
function getOnce(target, { headers, timeout, family }) {
  return new Promise((resolve, reject) => {
    const u = new URL(target);
    const lib = u.protocol === "http:" ? http : https;
    const options = { timeout, headers: { "User-Agent": UA, ...headers } };
    if (family) options.family = family;
    const req = lib.get(u, options, (res) => {
      const chunks = [];
      res.on("data", (c) => chunks.push(c));
      res.on("end", () => {
        let buf = Buffer.concat(chunks);
        const enc = String(res.headers["content-encoding"] || "").toLowerCase();
        try {
          if (enc === "gzip") buf = zlib.gunzipSync(buf);
          else if (enc === "deflate") buf = zlib.inflateSync(buf);
          else if (enc === "br") buf = zlib.brotliDecompressSync(buf);
        } catch (err) {
          reject(new Error(`decode ${enc} failed: ${err.message}`));
          return;
        }
        resolve({ status: res.statusCode, headers: res.headers, body: buf.toString("utf8") });
      });
    });
    req.on("timeout", () => req.destroy(new Error(`timeout after ${timeout}ms`)));
    req.on("error", reject);
  });
}

async function request(url, { headers = {}, timeout = TIMEOUT_MS, _redirects = 4 } = {}) {
  let res;
  try {
    res = await getOnce(url, { headers, timeout, family: 4 });
  } catch (err) {
    if (!/ENETUNREACH|EAI_AGAIN|ECONNREFUSED|EADDRNOTAVAIL/.test(err.code || err.message)) throw err;
    res = await getOnce(url, { headers, timeout });
  }
  if ([301, 302, 303, 307, 308].includes(res.status)) {
    if (!res.headers.location || _redirects <= 0) throw new Error(`redirect loop for ${url}`);
    const next = new URL(res.headers.location, url).toString();
    return request(next, { headers, timeout, _redirects: _redirects - 1 });
  }
  if (res.status < 200 || res.status >= 300) throw new Error(`HTTP ${res.status} for ${url}`);
  return res.body;
}

const getJson = async (url, opts) => JSON.parse(await request(url, opts));

function round(n, d = 2) {
  const f = 10 ** d;
  return Math.round(n * f) / f;
}

function isNum(v) {
  return typeof v === "number" && Number.isFinite(v);
}

async function guarded(label, fn) {
  try {
    return await fn();
  } catch (err) {
    warnings.push(`${label}: ${err.message}`);
    return null;
  }
}

/** Tencent futures quote: f[0]=price, f[1]=reported %, f[7]=previous close. */
async function fetchTencent(symbol, label, { min, max }) {
  const raw = await request(`https://qt.gtimg.cn/q=hf_${symbol}`);
  const m = raw.match(new RegExp(`v_hf_${symbol}\\s*=\\s*"([^"]+)"`));
  if (!m) throw new Error("no v_hf_ payload in response");
  const f = m[1].split(",");
  const price = Number(f[0]);
  const prevClose = Number(f[7]);
  if (!isNum(price) || price < min || price > max) {
    throw new Error(`price out of sanity range: ${f[0]}`);
  }
  if (!isNum(prevClose) || prevClose <= 0) {
    throw new Error(`previous close missing or invalid: ${f[7]}`);
  }
  const change = price - prevClose;
  return {
    label,
    price: round(price, 2),
    change: round(change, 2),
    changePct: round((change / prevClose) * 100, 2),
    prevClose: round(prevClose, 2),
    quoteTime: f[6] || null,
    quoteDate: /^\d{4}-\d{2}-\d{2}$/.test(f[12] || "") ? f[12] : null,
    quoteKind: "realtime",
    source: `qt.gtimg.cn hf_${symbol}`,
  };
}

/**
 * USD index: Yahoo chart metadata exposes price and full-day change explicitly.
 * Eastmoney 100.UDI daily close remains the fallback.
 */
async function fetchDxy() {
  try {
    const payload = await getJson(
      "https://query1.finance.yahoo.com/v8/finance/chart/DX-Y.NYB?range=5d&interval=1d",
      { timeout: 12_000 },
    );
    const result = payload.chart?.result?.[0];
    const meta = result?.meta ?? {};
    const value = meta.regularMarketPrice;
    if (!isNum(value) || value < 50 || value > 200) throw new Error(`DXY out of range: ${value}`);
    const change = isNum(meta.fulldayChange) ? meta.fulldayChange : null;
    const changePct = isNum(meta.fulldayChangePercent)
      ? meta.fulldayChangePercent
      : isNum(meta.regularMarketChangePercent) ? meta.regularMarketChangePercent : null;
    const prevClose = isNum(change) ? value - change : null;
    const timestamps = result?.timestamp ?? [];
    const lastTimestamp = timestamps[timestamps.length - 1];
    return {
      label: "美元指数",
      value: round(value, 2),
      change: isNum(change) ? round(change, 2) : null,
      changePct: isNum(changePct) ? round(changePct, 2) : null,
      prevClose: isNum(prevClose) ? round(prevClose, 2) : null,
      quoteTime: isNum(meta.regularMarketTime) ? new Date(meta.regularMarketTime * 1000).toISOString() : null,
      quoteDate: isNum(lastTimestamp) ? new Date(lastTimestamp * 1000).toISOString().slice(0, 10) : null,
      quoteKind: "realtime",
      source: "query1.finance.yahoo.com DX-Y.NYB chart",
    };
  } catch (primaryErr) {
    warnings.push(`dxy realtime fallback: ${primaryErr.message}`);
    const url =
      "https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=100.UDI" +
      "&fields1=f1,f2,f3,f4,f5&fields2=f51,f53&klt=101&fqt=1&lmt=2";
    const klines = (await getJson(url, { headers: { Referer: "https://quote.eastmoney.com/" } })).data?.klines;
    if (!klines?.length) throw new Error("no kline row for 100.UDI");
    const rows = klines.slice(-2);
    const last = rows[rows.length - 1];
    const prevRow = rows.length > 1 ? rows[rows.length - 2] : null;
    const [date, close] = last.split(",");
    const value = Number(close);
    const prev = prevRow ? Number(prevRow.split(",")[1]) : null;
    if (!isNum(value) || value < 50 || value > 200) throw new Error(`DXY close out of range: ${close}`);
    return {
      label: "美元指数",
      value: round(value, 2),
      change: isNum(prev) ? round(value - prev, 2) : null,
      changePct: isNum(prev) ? round(((value - prev) / prev) * 100, 2) : null,
      prevClose: isNum(prev) ? round(prev, 2) : null,
      quoteDate: date,
      quoteKind: "last_close",
      source: "push2his.eastmoney.com 100.UDI kline",
    };
  }
}

/** Last-resort DXY quote: Sina exposes a clear latest price, but not a reliable previous close here. */
async function fetchDxyWithPriceFallback() {
  try {
    return await fetchDxy();
  } catch (fallbackErr) {
    warnings.push(`dxy price-only fallback: ${fallbackErr.message}`);
    const raw = await request("https://hq.sinajs.cn/list=DINIW", {
      headers: { Referer: "https://finance.sina.com.cn" },
      timeout: 12_000,
    });
    const m = raw.match(/hq_str_DINIW="([^"]*)"/);
    if (!m) throw new Error("no hq_str_DINIW payload");
    const f = m[1].split(",");
    const value = Number(f[1]);
    if (!isNum(value) || value < 50 || value > 200) throw new Error(`DXY out of range: ${f[1]}`);
    return {
      label: "美元指数",
      value: round(value, 2),
      change: null,
      changePct: null,
      prevClose: null,
      quoteTime: f[0] || null,
      quoteDate: /^\d{4}-\d{2}-\d{2}$/.test(f[10] || "") ? f[10] : null,
      quoteKind: "realtime_price_only",
      source: "hq.sinajs.cn DINIW (price only)",
    };
  }
}

/** SGE AU9999: Sina gds_AU9999 realtime, Eastmoney daily kline as fallback. */
async function fetchDomesticGold() {
  try {
    const raw = await request("https://hq.sinajs.cn/list=gds_AU9999", {
      headers: { Referer: "https://finance.sina.com.cn" },
      timeout: 12_000,
    });
    const m = raw.match(/hq_str_gds_AU9999="([^"]*)"/);
    if (!m || !m[1]) throw new Error("no hq_str_gds_AU9999 payload");
    // 0=最新 4=最高 5=最低 6=时间 7=昨收 8=开盘 12=日期 13=名称
    const f = m[1].split(",");
    const price = Number(f[0]);
    const prev = Number(f[7]);
    if (!isNum(price) || price < 300 || price > 3000) throw new Error(`AU9999 out of range: ${f[0]}`);
    return {
      label: "上金所AU9999",
      price: round(price, 2),
      changePct: isNum(prev) && prev > 0 ? round(((price - prev) / prev) * 100, 2) : null,
      high: isNum(Number(f[4])) ? round(Number(f[4]), 2) : null,
      low: isNum(Number(f[5])) ? round(Number(f[5]), 2) : null,
      prevClose: isNum(prev) ? round(prev, 2) : null,
      quoteTime: f[6] || null,
      quoteDate: /^\d{4}-\d{2}-\d{2}$/.test(f[12] || "") ? f[12] : null,
      quoteKind: "realtime",
      source: "hq.sinajs.cn gds_AU9999",
    };
  } catch (primaryErr) {
    warnings.push(`goldCny realtime fallback: ${primaryErr.message}`);
  }
  const klineUrl =
    "https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=118.AU9999" +
    "&fields1=f1,f2,f3,f4,f5&fields2=f51,f52,f53,f54,f55,f56&klt=101&fqt=1&lmt=1";
  const data = (await getJson(klineUrl, { headers: { Referer: "https://quote.eastmoney.com/" } })).data;
  const last = data?.klines?.[0];
  if (!last) throw new Error("no kline row for 118.AU9999");
  const row = last.split(",");
  const close = Number(row[2]);
  if (!isNum(close) || close < 300 || close > 3000) throw new Error(`AU9999 close out of range: ${row[2]}`);
  return {
    label: "上金所AU9999",
    price: round(close, 2),
    changePct: null,
    quoteDate: row[0],
    quoteKind: "last_close",
    source: "push2his.eastmoney.com 118.AU9999 kline",
  };
}

/** Treasury daily CSV -> array of {date, values} newest first. */
function parseTreasuryCsv(text) {
  const lines = text.trim().split(/\r?\n/).filter(Boolean);
  if (lines.length < 2) throw new Error("CSV too short");
  const header = lines[0].split(",").map((h) => h.trim().replace(/^"|"$/g, ""));
  const rows = [];
  for (const line of lines.slice(1)) {
    const cells = line.split(",").map((c) => c.trim().replace(/^"|"$/g, ""));
    const [m, d, y] = (cells[0] || "").split("/");
    if (!y) continue;
    const date = `${y}-${m.padStart(2, "0")}-${d.padStart(2, "0")}`;
    const values = {};
    header.slice(1).forEach((name, i) => {
      const v = Number(cells[i + 1]);
      if (Number.isFinite(v)) values[name] = v;
    });
    if (Object.keys(values).length) rows.push({ date, values });
  }
  if (!rows.length) throw new Error("no parsable rows");
  rows.sort((a, b) => (a.date < b.date ? 1 : -1));
  return rows;
}

function pickCurveValue(values, wanted) {
  const norm = (s) => s.replace(/\s+/g, " ").trim().toUpperCase();
  const target = norm(wanted);
  for (const [k, v] of Object.entries(values)) {
    if (norm(k) === target) return v;
  }
  // Tolerate header variants such as "10 YR" vs "10 Yr" or "10-year".
  const short = target.replace(/\s*(YR|YEAR)$/, "");
  for (const [k, v] of Object.entries(values)) {
    const nk = norm(k);
    if (nk.startsWith(short) && /(YR|YEAR)$/.test(nk)) return v;
  }
  return null;
}

function curveSnapshot(rows, keys, label) {
  const [latest, prev] = rows;
  const out = { date: latest.date, prevDate: prev?.date ?? null, source: label, tenors: {} };
  for (const [alias, header] of Object.entries(keys)) {
    const v = pickCurveValue(latest.values, header);
    const p = prev ? pickCurveValue(prev.values, header) : null;
    out.tenors[alias] = {
      value: isNum(v) ? round(v, 2) : null,
      prev: isNum(p) ? round(p, 2) : null,
      changeBp: isNum(v) && isNum(p) ? round((v - p) * 100, 1) : null,
    };
  }
  return out;
}

async function fetchTreasuryCurve(type, keys, label) {
  const currentYear = new Date().getUTCFullYear();
  let lastError;
  for (const year of [currentYear, currentYear - 1]) {
    const url =
      "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/" +
      `daily-treasury-rates.csv/${year}/all?type=${type}` +
      `&field_tdr_date_value=${year}&download=true`;
    try {
      const rows = parseTreasuryCsv(await request(url, { headers: { Accept: "text/csv" } }));
      return curveSnapshot(rows, keys, label);
    } catch (err) {
      lastError = err;
    }
  }
  throw lastError;
}

/**
 * FRED 兜底：单序列 CSV（升序，DATE,VALUE），跳空值行。
 * 2026-12-02 起 treasury.gov 的 daily-treasury-rates.csv 端点整体 404
 * （所有年份/参数变体均 404，非参数问题），实际与名义曲线会同时取空。
 * FRED 的 DFII10 / DGS10 / DGS30 与财政部曲线同源同值（实测 11-30 分别为
 * 2.78 / 4.93 / 5.31），可作等价替代。
 */
async function fetchFredSeries(id) {
  const url = `https://fred.stlouisfed.org/graph/fredgraph.csv?id=${id}`;
  const text = await request(url, {
    headers: { "User-Agent": "curl/8.7.1", Accept: "*/*" },
    timeout: 45_000,
  });
  const rows = [];
  for (const line of text.trim().split(/\r?\n/).slice(1)) {
    const [date, raw] = line.split(",");
    const v = Number((raw || "").trim());
    if (!date || !Number.isFinite(v)) continue;
    rows.push({ date: date.trim(), value: v });
  }
  if (!rows.length) throw new Error(`FRED ${id}: no parsable rows`);
  rows.sort((a, b) => (a.date < b.date ? 1 : -1));
  return rows;
}

async function fetchFredCurve(series, keys, label) {
  const byId = Object.entries(series);
  const fetched = await Promise.all(
    byId.map(async ([alias, id]) => [alias, id, await fetchFredSeries(id)]),
  );
  const dates = new Set(fetched.flatMap(([, , rows]) => rows.map((r) => r.date)));
  const sorted = [...dates].sort().reverse();
  if (!sorted.length) throw new Error(`${label}: no dates`);
  const pick = (rows, date) => rows.find((r) => r.date === date)?.value ?? null;
  const latest = sorted[0];
  const prev = sorted[1] ?? null;
  const out = { date: latest, prevDate: prev, source: `${label} (FRED fallback)`, tenors: {} };
  for (const [alias, , rows] of fetched) {
    const v = pick(rows, latest);
    const p = prev ? pick(rows, prev) : null;
    out.tenors[alias] = {
      value: isNum(v) ? round(v, 2) : null,
      prev: isNum(p) ? round(p, 2) : null,
      changeBp: isNum(v) && isNum(p) ? round((v - p) * 100, 1) : null,
    };
  }
  return out;
}

async function fetchRealCurve() {
  try {
    return await fetchTreasuryCurve(
      "daily_treasury_real_yield_curve",
      { y5: "5 YR", y10: "10 YR", y30: "30 YR" },
      "treasury.gov real yield curve (TIPS)",
    );
  } catch (err) {
    warnings.push(`realCurve treasury fallback: ${err.message}`);
    return fetchFredCurve(
      { y5: "DFII5", y10: "DFII10", y30: "DFII30" },
      { y5: "5 YR", y10: "10 YR", y30: "30 YR" },
      "treasury.gov real yield curve (TIPS)",
    );
  }
}

async function fetchNominalCurve() {
  try {
    return await fetchTreasuryCurve(
      "daily_treasury_yield_curve",
      { y2: "2 Yr", y10: "10 Yr", y30: "30 Yr" },
      "treasury.gov nominal yield curve",
    );
  } catch (err) {
    warnings.push(`nominalCurve treasury fallback: ${err.message}`);
    return fetchFredCurve(
      { y2: "DGS2", y10: "DGS10", y30: "DGS30" },
      { y2: "2 Yr", y10: "10 Yr", y30: "30 Yr" },
      "treasury.gov nominal yield curve",
    );
  }
}

async function fetchDebt() {
  const url =
    "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v2/accounting/od/" +
    "debt_to_penny?sort=-record_date&page%5Bsize%5D=2";
  const rows = (await getJson(url)).data;
  if (!rows?.length) throw new Error("no debt rows");
  const [latest, prev] = rows;
  const total = Number(latest.tot_pub_debt_out_amt);
  const prevTotal = prev ? Number(prev.tot_pub_debt_out_amt) : null;
  if (!Number.isFinite(total)) throw new Error("debt total not numeric");
  return {
    date: latest.record_date,
    prevDate: prev?.record_date ?? null,
    totalUsd: total,
    totalTrillion: round(total / 1e12, 3),
    changeVsPrevDayBillion: Number.isFinite(prevTotal) ? round((total - prevTotal) / 1e9, 1) : null,
    source: "fiscaldata.treasury.gov debt_to_penny",
  };
}

async function fetchAuction() {
  const url = "https://www.treasurydirect.gov/TA_WS/securities/auctioned?format=json&days=60";
  const rows = await getJson(url);
  if (!Array.isArray(rows) || !rows.length) throw new Error("no auction rows");
  const bonds = rows
    .filter((r) => r.originalSecurityTerm === "30-Year" && r.securityType === "Bond")
    .filter((r) => Number(r.bidToCoverRatio) > 0)
    .sort((a, b) => (a.announcementDate < b.announcementDate ? 1 : -1));
  if (!bonds.length) throw new Error("no 30-Year bond auction in window");
  const r = bonds[0];
  return {
    term: "30-Year",
    description: r.securityDescription,
    announcementDate: (r.announcementDate || "").slice(0, 10) || null,
    issueDate: (r.issueDate || "").slice(0, 10) || null,
    bidToCover: round(Number(r.bidToCoverRatio), 2),
    highYield: r.highYield ? round(Number(r.highYield), 3) : null,
    offeringAmountBillion: r.offeringAmount ? round(Number(r.offeringAmount) / 1e9, 1) : null,
    source: "treasurydirect.gov auctioned securities",
  };
}

/** Core PCE price index (monthly) -> YoY %. Observation date is the month, not today. */
async function fetchCorePce() {
  const csv = await request("https://fred.stlouisfed.org/graph/fredgraph.csv?id=PCEPILFE");
  const lines = csv.trim().split(/\r?\n/).slice(1);
  const series = lines
    .map((l) => l.split(","))
    .filter((c) => c.length >= 2 && /^\d{4}-\d{2}-\d{2}$/.test(c[0]) && Number.isFinite(Number(c[1])))
    .map(([d, v]) => ({ date: d.slice(0, 7), value: Number(v) }));
  if (series.length < 13) throw new Error("PCEPILFE series too short for YoY");
  const latest = series[series.length - 1];
  const yoyOf = (point) => {
    const [y, m] = point.date.split("-").map(Number);
    const base = series.find((s) => s.date === `${y - 1}-${String(m).padStart(2, "0")}`);
    return base ? round(((point.value - base.value) / base.value) * 100, 2) : null;
  };
  const prev = series[series.length - 2];
  const latestYoy = yoyOf(latest);
  if (!isNum(latestYoy)) throw new Error("YoY base month missing");
  return {
    date: latest.date,
    yoyPct: latestYoy,
    prevMonth: prev.date,
    prevYoyPct: yoyOf(prev),
    source: "fred.stlouisfed.org PCEPILFE",
  };
}

function buildSnapshot(results) {
  const [goldUsd, brent, wti, dxy, goldCny, real, nominal, debt, auction, corePce] = results;
  const real10 = real?.tenors?.y10?.value ?? null;
  const nominal10 = nominal?.tenors?.y10?.value ?? null;
  const curveDatesMatch = Boolean(real?.date && real.date === nominal?.date);
  const breakeven10 = curveDatesMatch && isNum(real10) && isNum(nominal10)
    ? round(nominal10 - real10, 2)
    : null;

  const now = new Date();
  const cst = new Date(now.getTime() + 8 * 3600_000).toISOString().replace("Z", "+08:00");

  return {
    schemaVersion: 1,
    generatedAt: cst,
    tradingDate: goldUsd?.quoteDate ?? null,
    fast: { goldUsd, goldCny, dxy, brent, wti },
    rates: {
      real,
      nominal,
      breakeven10y: isNum(breakeven10) ? round(breakeven10, 2) : null,
      derived: {
        real10AboveWatchLine: isNum(real10) ? real10 >= 2.5 : null,
        real10ToNominal10Gap: breakeven10,
      },
    },
    fiscal: { debt, auction30y: auction },
    macro: { corePce },
    warnings,
    sourceRules: {
      realYield: "daily_treasury_real_yield_curve 的 10 YR 列（TIPS），不是名义曲线",
      nominalYield: "daily_treasury_yield_curve 的 10 Yr / 30 Yr 列",
      manualMonthly: [
        "WGC 央行购金（月度）",
        "WGC 中国实物需求 / SGE 出库（月度）",
      ],
    },
  };
}

const args = process.argv.slice(2);
const outIdx = args.indexOf("--out");
const outPath = outIdx >= 0 ? args[outIdx + 1] : null;
const compact = args.includes("--compact");

const results = await Promise.all([
  guarded("goldUsd", () => fetchTencent("GC", "COMEX黄金", { min: 1000, max: 12000 })),
  guarded("brent", () => fetchTencent("OIL", "布伦特原油", { min: 20, max: 400 })),
  guarded("wti", () => fetchTencent("CL", "WTI原油", { min: 20, max: 400 })),
  guarded("dxy", fetchDxyWithPriceFallback),
  guarded("goldCny", fetchDomesticGold),
  guarded("realCurve", fetchRealCurve),
  guarded("nominalCurve", fetchNominalCurve),
  guarded("debt", fetchDebt),
  guarded("auction30y", fetchAuction),
  guarded("corePce", fetchCorePce),
]);

const snapshot = buildSnapshot(results);
const text = compact ? JSON.stringify(snapshot) : JSON.stringify(snapshot, null, 2);
if (outPath) writeFileSync(outPath, `${text}\n`, "utf8");
process.stdout.write(`${text}\n`);
