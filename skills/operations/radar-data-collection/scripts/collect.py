#!/usr/bin/env python3
"""
雷达数据采集 v4.0 — 确定性脚本，无 LLM 自由发挥。

铁律：
  1. 所有字段映射、来源 URL、解析规则全部硬编码在本文件
  2. cron 只负责执行 `python3 collect.py`，不塞 prompt 指令
  3. 任何业务判断（选哪条新闻、翻译什么）必须走固定 API/规则，不走 LLM

CRON调用:
  export TZ=Asia/Shanghai && python3 ~/.shared-agent-skills/operations/radar-data-collection/scripts/collect.py [YYYY-MM-DD]
"""

import os, sys, time, subprocess, json, re
from datetime import datetime

# ═══════════════════════════════════════════════════════════
# 运行时配置（北京时间固定，不依赖 LLM 判断）
# ═══════════════════════════════════════════════════════════

os.environ["TZ"] = "Asia/Shanghai"

TODAY = sys.argv[1] if len(sys.argv) > 1 else None
if not TODAY:
    r = subprocess.run(
        ["docker", "exec", "radar-db", "date", "+%Y-%m-%d"],
        capture_output=True, text=True, timeout=5
    )
    TODAY = r.stdout.strip() or datetime.now().strftime("%Y-%m-%d")

# 网络
AIHOT_API           = "https://aihot.news/api/v1/items?mode=selected&limit=10"
AIHOT_UA            = "aihot-skill/2.0.0"

# GitHub 外部脚本
GH_SCRIPT = os.path.expanduser("~/.shared-agent-skills/operations/radar-data-collection/scripts/gh_collect.py")

# 重试
MAX_RETRIES = 3
RETRY_DELAY = 30  # 秒；原 300s 会让 04:00 采集挂 10 分钟以上，cron 迟迟不落库

# ═══════════════════════════════════════════════════════════
# DB helpers（确定性，无 LLM）
# ═══════════════════════════════════════════════════════════

def psql(sql):
    r = subprocess.run(
        ["docker", "exec", "radar-db", "psql", "-U", "radar", "-d", "radar",
         "-t", "-c", sql],
        capture_output=True, text=True, timeout=30
    )
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip())
    return r.stdout.strip()

def count_news(cat):
    raw = psql(f"SELECT COUNT(*) FROM news_articles WHERE article_date='{TODAY}' AND category='{cat}';").strip()
    return int(raw) if raw else 0

def count_gold():
    raw = psql(f"SELECT COUNT(*) FROM gold_prices WHERE price_date='{TODAY}';").strip()
    return int(raw) if raw else 0

def clean_news(cat):
    psql(f"DELETE FROM news_articles WHERE article_date='{TODAY}' AND category='{cat}';")

def clean_gold():
    psql(f"DELETE FROM gold_prices WHERE price_date='{TODAY}';")

def esc(s):
    if s is None: return "NULL"
    v = str(s).replace("'", "''").replace("\n", " ")[:10000]
    return f"'{v}'"

def insert_news(cat, title, content, source, url, lang, score=1.0, summary="", description="", region=None):
    """确定性 INSERT — 全字段硬编码，不走 LLM 决策。
    字段：
      cat:        github/ai
      region:     🟢（仅 github 用作默认标签）
    """
    if not region:
        region = "🟢"
    psql(f"""INSERT INTO news_articles
        (article_date, category, title, content, source, url, lang,
         blacklist_score, summary, description, region)
    VALUES
        ('{TODAY}', {esc(cat)}, {esc(title)}, {esc(content)},
         {esc(source)}, {esc(url)}, {esc(lang)},
         {score}, {esc(summary)}, {esc(description[:300] if description else '')},
         {esc(region)})
    ON CONFLICT DO NOTHING;""")

def insert_gold(intl_price, intl_change_pct, dom_price, dom_change_pct,
                tips_yield, tips_change, gold_note=""):
    """金价 INSERT — 字段含义固定（铁律）：
      intl_price_change   = (今-昨)/昨 × 100  (百分比)
      domestic_price_change = (今-昨)/昨 × 100 (百分比)
      shanghai_gold_rmb_per_gram = 同 domestic_price_cny
      gold_note = 采集说明（数据源/时间/异常）
    """
    if not gold_note:
        gold_note = f"采集于 {TODAY} | 腾讯GC + 东财AU9999 + Treasury.gov"
    psql(f"""INSERT INTO gold_prices
        (price_date, intl_price_usd, intl_price_change,
         domestic_price_cny, domestic_price_change,
         tips_yield_10y, tips_yield_change, shanghai_gold_rmb_per_gram,
         gold_note)
    VALUES
        ('{TODAY}', {intl_price}, {intl_change_pct},
         {dom_price}, {dom_change_pct}, {tips_yield}, {tips_change}, {dom_price},
         {esc(gold_note)})
    ON CONFLICT (price_date) DO UPDATE SET
        intl_price_usd=EXCLUDED.intl_price_usd,
        intl_price_change=EXCLUDED.intl_price_change,
        domestic_price_cny=EXCLUDED.domestic_price_cny,
        domestic_price_change=EXCLUDED.domestic_price_change,
        tips_yield_10y=EXCLUDED.tips_yield_10y,
        tips_yield_change=EXCLUDED.tips_yield_change,
        shanghai_gold_rmb_per_gram=EXCLUDED.shanghai_gold_rmb_per_gram,
        gold_note=EXCLUDED.gold_note;""")

def lock_set(tag):
    psql(f"""INSERT INTO push_locks (lock_date, locked_by)
    VALUES ('{TODAY}', '{tag}')
    ON CONFLICT (lock_date) DO UPDATE SET locked_at=NOW(), locked_by='{tag}';""")

# ═══════════════════════════════════════════════════════════
# 网络 helpers（确定性，无 LLM）
# ═══════════════════════════════════════════════════════════

import urllib.request
from urllib.error import URLError, HTTPError
import gzip

def http_get(url, headers=None, timeout=30):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            # 2026-11-30：AIHOT 改为只发压缩内容（未带 Accept-Encoding 时返回
            # 406 compression_required）。urllib 不自动发也不自动解 gzip，
            # 这里按响应头判断并解压。
            if (resp.headers.get("Content-Encoding", "") or "").lower() == "gzip":
                try:
                    raw = gzip.decompress(raw)
                except OSError:
                    pass
            return raw.decode("utf-8", errors="replace")
    except Exception as e:
        print(f"  WARN http_get {url[-30:]}: {e}")
        return None

def http_json(url, headers=None, timeout=30):
    txt = http_get(url, headers=headers, timeout=timeout)
    return json.loads(txt) if txt else None

# ═══════════════════════════════════════════════════════════
# 重试 wrapper
# ═══════════════════════════════════════════════════════════

def retry(fn, max_retries=MAX_RETRIES, delay_sec=RETRY_DELAY):
    for attempt in range(1, max_retries + 1):
        try:
            if fn() is not False:
                return True
        except Exception as e:
            print(f"  Attempt {attempt}/{max_retries} FAILED: {e}")
        if attempt < max_retries:
            print(f"  Retry in {delay_sec}s...")
            time.sleep(delay_sec)
    return False

# ═══════════════════════════════════════════════════════════
# 业务规则（铁律，全部硬编码，不走 LLM）
# ═══════════════════════════════════════════════════════════

# ── 规则 1：黄金 ──────────────────────────────────────────
RULE_GOLD = {
    "required_count": 1,
    # 国际金价：腾讯行情（COMEX 期货 USD/oz）
    "intl_url":    "https://qt.gtimg.cn/q=hf_GC",
    "intl_header":  {"Referer": "https://gu.qq.com/"},
    # 国内金价：东财沪金现货 AU9999（CNY/g）
    "dom_secid":   "118.AU9999",
    "dom_url":     "https://push2.eastmoney.com/api/qt/stock/get",
    # TIPS 十年期国债收益率：treasury.gov CSV
    "tips_url":    ("https://home.treasury.gov/resource-center/data-chart-center/"
                    "interest-rates/daily-treasury-rates.csv/2026/all"
                    "?type=daily_treasury_real_yield_curve"
                    "&field_tdr_date_value=2026&download=true"),
    "tips_header": {"User-Agent": "Mozilla/5.0", "Accept": "text/csv"},
    # TIPS 备用源：FRED DFII10（10Y TIPS 实际收益率，与财政部同源同值）
    "tips_fred_url": "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DFII10",
}

def _fetch_intl_gold():
    """国际金价：腾讯 hf_GC（COMEX 期货 USD/oz），字段以逗号分隔。"""
    raw = http_get(RULE_GOLD["intl_url"], headers=RULE_GOLD["intl_header"])
    if not raw:
        raise ValueError("Tencent hf_GC empty")
    # 格式: v_hf_GC="4109.90,0.05,..."
    m = re.search(r'v_hf_GC\s*=\s*"([^"]+)"', raw)
    if not m:
        raise ValueError(f"No v_hf_GC in response: {raw[:200]}")
    fields = m.group(1).split(',')
    if len(fields) < 5:
        raise ValueError(f"hf_GC fields too few: {fields}")
    price = float(fields[0])
    if price < 1000 or price > 10000:  # sanity check
        raise ValueError(f"hf_GC price suspect: {price}")
    # 涨跌额: fields[1] (USD/oz) — 仅供日志，不入库
    change_abs = float(fields[1]) if fields[1] else 0.0
    # 涨跌幅%: (今-昨)/昨 × 100
    # 腾讯 v_hf_GC 字段索引（实测 2026-08-05 12:10 CST）：
    #   [0]=当前价 [1]=涨跌额 [2]=开盘 [3]=最高 [4]=振幅/最新?
    #   [5]=昨收(prev_close) [6]=时间 [7]=今日开盘(?)
    #   [8]=?? [9-12]=其他
    # prev_close 正确索引是 [5]，不是 [4]
    prev = float(fields[5]) if len(fields) > 5 and fields[5] else None
    if not prev or prev <= 0:
        # 兜底：用 change_abs 反推
        if change_abs:
            prev = price - change_abs
        else:
            prev = None
    change_pct = round((price - prev) / prev * 100, 2) if prev else 0.0
    return price, change_abs, change_pct

def _fetch_dom_gold():
    """国内金价：东财沪金现货 AU9999（分/g），转元/g。
    主接口失败则用 kline 备用接口。"""
    import time as _time

    # ── 主接口：push2.eastmoney.com 实时报价 ──
    # 字段含义（东财 secid=118.AU9999，实测 2026-08-05 12:10 CST）：
    #   f43  = 最新价（分/g，÷100 转元/g）
    #   f44  = 最高（分）
    #   f45  = 开盘（分）
    #   f46  = 最低（分）
    #   f60  = 昨收（分，÷100 转元/g）  ← 用于 change_pct 兜底
    #   f169 = 涨跌额（分，÷100 转元/g）
    #   f170 = 涨跌幅（原始 = pct × 100，÷100 转 %）  ← 主要用这个
    try:
        ts = str(int(_time.time() * 1000))
        url = (f"{RULE_GOLD['dom_url']}?secid={RULE_GOLD['dom_secid']}"
               f"&fields=f43,f44,f60,f169,f170&_={ts}")
        raw = http_get(url, headers={
            "Referer": "https://quote.eastmoney.com/",
            "User-Agent": "Mozilla/5.0"
        }, timeout=8)
        if raw:
            data = json.loads(raw)
            info = data.get("data", {})
            price_fen = float(info.get("f43", 0) or 0)
            if price_fen > 0:
                price = round(price_fen / 100, 2)
                # 优先用 f170（涨跌幅 × 100），除以 100 得百分比
                pct_raw = info.get("f170", 0)
                if pct_raw:
                    change_pct = round(float(pct_raw) / 100, 2)
                else:
                    # 兜底：f60 昨收（分）反推
                    yest_fen = float(info.get("f60", 0) or 0)
                    if yest_fen > 0:
                        change_pct = round((price - yest_fen/100) / (yest_fen/100) * 100, 2)
                    else:
                        change_pct = 0.0
                print(f"  [DOM_GOLD] Eastmoney OK: ¥{price}/g ({change_pct:+.2f}%)")
                return price, change_pct
    except Exception as e:
        print(f"  [DOM_GOLD] Eastmoney failed: {e}")

    # ── 备用接口：kline 历史收盘价 ──
    try:
        ts = str(int(_time.time() * 1000))
        kline_url = (
            f"https://push2his.eastmoney.com/api/qt/stock/kline/get"
            f"?secid=118.AU9999"
            f"&fields1=f1,f2,f3,f4,f5"
            f"&fields2=f51,f52,f53,f54,f55,f56"
            f"&klt=101&fqt=1&end=20501231&lmt=1&_={ts}"
        )
        raw = http_get(kline_url, headers={
            "Referer": "https://quote.eastmoney.com/",
            "User-Agent": "Mozilla/5.0"
        }, timeout=8)
        if raw:
            data = json.loads(raw)
            klines = data.get("data", {}).get("klines", [])
            if klines:
                # kline: "YYYY-MM-DD,开盘,收盘,最高,最低,成交量"
                last = klines[0].split(",")
                price = round(float(last[2]), 2)  # 收盘价
                print(f"  [DOM_GOLD] Kline fallback OK: ¥{price}/g (close)")
                return price, None  # change_pct=None 表示用不到
    except Exception as e:
        print(f"  [DOM_GOLD] Kline failed: {e}")

    # ── 兜底接口：新浪财经沪金现货（东财整体不可用时）──
    # 2026-11-27 实测：push2.eastmoney.com / push2his.eastmoney.com 均返回
    # "Empty reply from server"（非参数问题），单一东财源会导致整轮采集失败。
    # 新浪字段口径（与 gold-daily-report 插件一致）：
    #   0=最新价 4=最高 5=最低 6=时间 7=昨收 8=开盘 12=日期 13=名称
    try:
        raw = http_get("https://hq.sinajs.cn/list=gds_AU9999", headers={
            "Referer": "https://finance.sina.com.cn",
            "User-Agent": "Mozilla/5.0"
        }, timeout=8)
        if raw:
            m = re.search(r'hq_str_gds_AU9999="([^"]*)"', raw)
            if m:
                f = m.group(1).split(",")
                price = float(f[0])
                prev = float(f[7]) if len(f) > 7 and f[7] else 0.0
                if 300 < price < 3000:
                    change_pct = round((price - prev) / prev * 100, 2) if prev > 0 else None
                    if change_pct is None:
                        print(f"  [DOM_GOLD] Sina OK: ¥{price}/g (涨跌幅缺失)")
                    else:
                        print(f"  [DOM_GOLD] Sina OK: ¥{price}/g ({change_pct:+.2f}%)")
                    return price, change_pct
                raise ValueError(f"Sina AU9999 out of range: {price}")
    except Exception as e:
        print(f"  [DOM_GOLD] Sina failed: {e}")

    raise ValueError("All domestic gold sources failed")

def _fetch_tips_fred():
    """TIPS 备用源：FRED DFII10（10-Year TIPS 实际收益率常数到期序列）。

    2026-12-02 实测：treasury.gov 的 daily-treasury-rates.csv 端点整体返回 404
    （所有 URL 变体均 404，非参数问题），导致金价整轮采集失败。
    FRED 的 DFII10 即 10Y TIPS 实际收益率，与财政部 daily_treasury_real_yield_curve
    的 10 YR 同源同值（实测 11-27 均为 2.79），可作等价兜底。
    """
    # FRED 对浏览器式 UA（Mozilla/5.0）会挂起直到读超时，必须用 curl 式 UA
    # （2026-12-02 实测：Mozilla/5.0 → read timeout；curl/8.7.1 → 正常 200）
    raw = http_get(RULE_GOLD["tips_fred_url"], timeout=45, headers={
        "User-Agent": "curl/8.7.1",
        "Accept": "*/*",
    })
    if not raw:
        raise ValueError("FRED DFII10 empty")
    lines = [l.strip() for l in raw.strip().split("\n") if l.strip()]
    if len(lines) < 2:
        raise ValueError(f"FRED CSV too short: {len(lines)}")
    # 升序 CSV：取最后两个非空值（最新有值交易日 + 其前一个有值交易日）
    vals = []
    for l in lines[1:]:
        parts = l.split(",")
        if len(parts) < 2:
            continue
        v = parts[1].strip().strip('"')
        if not v:
            continue
        try:
            vals.append((parts[0].strip(), float(v)))
        except ValueError:
            continue
    if not vals:
        raise ValueError("FRED DFII10 no values")
    tips_yield = vals[-1][1]
    prev_tips = vals[-2][1] if len(vals) >= 2 else tips_yield
    tips_change = round(tips_yield - prev_tips, 3)
    print(f"  [TIPS] FRED OK: {tips_yield:.3f}% ({tips_change:+.3f}pp) "
          f"@{vals[-1][0]} [fallback]")
    return tips_yield, tips_change

def _fetch_tips():
    """TIPS 十年期国债真实收益率：treasury.gov CSV，取最新交易日。

    2026-12-02：treasury.gov CSV 端点 404 时自动退回 FRED DFII10（等价口径）。
    """
    try:
        raw = http_get(RULE_GOLD["tips_url"], headers=RULE_GOLD["tips_header"])
        if not raw:
            raise ValueError("Treasury.gov empty")
        lines = raw.strip().split("\n")
        if len(lines) < 2:
            raise ValueError(f"Treasury CSV too short: {len(lines)}")
        # 第一行是 header
        header = [h.strip().strip('"') for h in lines[0].split(",")]
        # 找到 '10 YR' 列，兼容 '10 Yr' 等大小写变体
        col_name = next((h for h in header if h.upper() == "10 YR"), None)
        if col_name is None:
            # 尝试替代列名
            for h in header:
                if "10" in h and "YR" in h.upper():
                    col_name = h
                    break
            else:
                raise ValueError(f"No '10 YR' in header: {header}")
        col_idx = header.index(col_name)
        # 从最后一行读（最新交易日）
        last = [h.strip().strip('"') for h in lines[1].split(",")]
        tips_yield = float(last[col_idx])
        # 读倒数第二行（昨日）算涨跌
        prev_tips = 0.0
        if len(lines) >= 3:
            prev = [h.strip().strip('"') for h in lines[2].split(",")]
            prev_tips = float(prev[col_idx])
        tips_change = round(tips_yield - prev_tips, 3)
        return tips_yield, tips_change
    except Exception as e:
        print(f"  [TIPS] Treasury.gov failed: {e} -> fallback to FRED DFII10")
        return _fetch_tips_fred()

def step_gold():
    print(f"[GOLD] Fetching for {TODAY}")
    clean_gold()

    def attempt():
        intl_price, intl_change_abs, intl_change_pct = _fetch_intl_gold()
        dom_price, dom_change_pct  = _fetch_dom_gold()
        dom_change_pct = dom_change_pct if dom_change_pct is not None else 0.0
        tips_yield, tips_change = _fetch_tips()

        # 采集说明：异常源标出，避免 push.py 误判
        gold_note = (
            f"采集于 {TODAY} | "
            f"国际GC=${intl_price:.2f} ({intl_change_pct:+.2f}%) | "
            f"国内AU9999=¥{dom_price:.2f} ({dom_change_pct:+.2f}%) | "
            f"美10Y TIPS={tips_yield:.3f}% ({tips_change:+.3f}pp)"
        )
        insert_gold(intl_price, intl_change_pct, dom_price, dom_change_pct,
                    tips_yield, tips_change, gold_note=gold_note)

        cnt = count_gold()
        if cnt < RULE_GOLD["required_count"]:
            raise ValueError(f"Gold row not inserted: {cnt}")
        print(f"  ✅ Gold: ${intl_price:.2f}/oz ({intl_change_pct:+.2f}%) "
              f"| ¥{dom_price:.2f}/g ({dom_change_pct:+.2f}%) "
              f"| TIPS10Y: {tips_yield:.3f}% ({tips_change:+.3f}pp)")
    return retry(attempt)


# ── 规则 2：AI 热讯 ──────────────────────────────────────
RULE_AI = {
    "required_count": 10,
    "api_url": AIHOT_API,
    "ua": AIHOT_UA,
    "take": 10,
    "score_field": "score",     # aihot 热度分字段
    "title_field": "title",
    "summary_field": "summary",  # 用于 content + summary 双写
    "source_field": "source",
    "url_field": "url",
}

def step_ai():
    print(f"[AI] Fetching for {TODAY}")
    clean_news("ai")

    def attempt():
        resp = http_get(RULE_AI["api_url"],
                        headers={"User-Agent": RULE_AI["ua"],
                                 "Accept-Encoding": "gzip"},
                        timeout=30)
        if not resp:
            raise ValueError("aihot empty")
        data = json.loads(resp)
        items = data.get("items", [])
        if not items:
            raise ValueError("No items")

        for entry in items[:RULE_AI["take"]]:
            title   = entry.get(RULE_AI["title_field"], "")
            summary = entry.get(RULE_AI["summary_field"], "")
            content = summary  # summary 即 content
            src_raw = entry.get(RULE_AI["source_field"], "aihot")
            source  = src_raw.get("name") if isinstance(src_raw, dict) else (src_raw or "aihot")
            links   = entry.get("links") or {}
            url     = links.get("original") or links.get("aihot") or entry.get(RULE_AI["url_field"], "") or ""
            score   = float(entry.get(RULE_AI["score_field"], 0)) or 0.0
            insert_news("ai", title, content, source, url, "zh", score,
                        summary=summary, description=summary[:100])

        cnt = count_news("ai")
        if cnt < RULE_AI["required_count"]:
            raise ValueError(f"Only {cnt}/{RULE_AI['required_count']} AI items")
        print(f"  ✅ AI: {cnt} items")
    return retry(attempt)


# ── 规则 3：GitHub 黑马 ─────────────────────────────────
RULE_GITHUB = {
    "required_count": 10,
    "script": GH_SCRIPT,
    "black_horse_formula": {
        "<5k":   2.0,
        "5k-20k": 1.5,
        "20k-100k": 1.0,
        "≥100k":  0.8,
    },
}

def step_github():
    print(f"[GITHUB] Fetching for {TODAY}")
    # cron 04:00 已先独立跑过 gh_collect.py；行数达标则跳过，绝不清空重采
    existing = count_news("github")
    if existing >= RULE_GITHUB["required_count"]:
        print(f"  ✅ GitHub: {existing} items（cron 已采集，skip clean+recollect）")
        return True
    clean_news("github")

    def attempt():
        if not os.path.exists(RULE_GITHUB["script"]):
            raise FileNotFoundError(RULE_GITHUB["script"])
        r = subprocess.run(
            ["bash", "-c",
             f'export TZ=Asia/Shanghai && python3 "{RULE_GITHUB["script"]}" "{TODAY}"'],
            capture_output=True, text=True, timeout=600
        )
        cnt = count_news("github")
        if cnt < RULE_GITHUB["required_count"]:
            raise ValueError(f"github {cnt}/{RULE_GITHUB['required_count']}: {r.stdout[-300:]}")
        print(f"  ✅ GitHub: {cnt} items (description 字段已写入)")
    return retry(attempt, max_retries=MAX_RETRIES, delay_sec=60)


# ═══════════════════════════════════════════════════════════
# 主流程
# ═══════════════════════════════════════════════════════════

def run():
    print("=" * 60)
    print(f"Radar Collector v4.0 | {TODAY} | TZ=Asia/Shanghai")
    print("=" * 60)

    lock_set("collector")

    results = {}
    results["gold"]     = step_gold()
    results["ai"]       = step_ai()
    results["github"]   = step_github()

    # 自检
    print("")
    print("FINAL SELF-CHECK")
    checks = [
        ("gold",     count_gold,         RULE_GOLD["required_count"]),
        ("ai",       lambda: count_news("ai"),       RULE_AI["required_count"]),
        ("github",   lambda: count_news("github"),   RULE_GITHUB["required_count"]),
    ]

    all_pass = True
    for name, count_fn, min_cnt in checks:
        cnt = count_fn()
        ok = cnt >= min_cnt
        icon = "✅" if ok else "❌"
        print(f"  {icon} {name:<10} {cnt}/{min_cnt}")
        if not ok:
            all_pass = False

    lock_set("collector-done" if all_pass else "collector-partial")
    print("=" * 60)
    return True

if __name__ == "__main__":
    run()
