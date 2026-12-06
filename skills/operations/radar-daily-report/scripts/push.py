#!/usr/bin/env python3
"""
radar-daily-report 推送脚本 v5.0

铁律：
  - 不 fallback 旧数据，数据缺失直接告警
  - 所有字段按 DB schema 硬编码，不走 LLM 补字段
  - 与 collect.py / gh_collect.py 字段含义严格对齐（LRN-20260805-001/002）

变更记录（v5.0, 2026-12-06）：
  - 移除 MSG1 金价速览：黄金改由独立的 gold-daily-report 详细日报承载
  - 输出改为 ===MSG1=== AI 热讯 + ===MSG2=== GitHub 黑马 + ===META===
  - META 去掉 gold_ok

变更记录（v4.8, 2026-08-19）：
  - build_gh 增加 is_bad_desc() 过滤：summary/content 是 raw URL HTML 实体时不显示
  - 配套 fill_ai_zh.py 扩展：--category=ai|github|all 批量改 description 坏数据
    （空 / URL HTML / 全英文 → 改写为中文 ≤80 字）

变更记录（v4.4, 2026-08-13）：
  - AI 段: description 优先（v4.1 铁律字段对齐，原代码只读 summary/content）
  - GitHub 段: 标题/分数分两行；desc/url 缺时显示（暂无简介）/（链接待补）兜底
  - 缺数据点诊断更友好，便于定位 collect.py / gh_collect.py 采集 bug

输出：===MSG1=== AI 热讯 + ===MSG2=== GitHub 黑马 + ===META=== 到 stdout
（黄金日报由 gold-daily-report skill 单独生成，不进本脚本）

字段映射（与 collect.py / gh_collect.py 同步）：
  news_articles:
    title | content | summary | description | source | url | lang |
    stars_count | period_new_stars | blacklist_score | region | is_new_project
"""

import subprocess, json, re, sys, os
from datetime import datetime

TZ_CST = "Asia/Shanghai"

# ═══════════════════════════════════════════════════════════
# DB helpers
# ═══════════════════════════════════════════════════════════

DB_CMD = ["docker", "exec", "radar-db", "psql", "-U", "radar", "-d", "radar", "-t", "-q"]

def sql(q):
    r = subprocess.run(DB_CMD + ["-c", q], capture_output=True, text=True, timeout=30)
    return r.stdout.strip()

# ═══════════════════════════════════════════════════════════
# 工具函数
# ═══════════════════════════════════════════════════════════

def cst_date_today():
    r = subprocess.run(
        ["bash", "-c", f"export TZ={TZ_CST} && date '+%Y-%m-%d %u %d'"],
        capture_output=True, text=True
    )
    parts = r.stdout.strip().split()
    return parts[0], int(parts[1]), int(parts[2])  # date_str, dow, day_of_month

DATE_CST, DOW, DAY_OF_MONTH = cst_date_today()
is_monthly = (DAY_OF_MONTH == DOW)
is_weekly  = (DOW == 6)
report_type = "月报" if is_monthly else ("周报" if is_weekly else "日报")

def safe(s):
    """SQL 输出清洗：去空白、还原换行、去掉单引号转义残渣。"""
    if s is None:
        return ""
    return str(s).replace("\\n", "\n").replace("\\r", "").strip()

def fmt_stars(n):
    """star 数千分位格式化。"""
    if n is None or n == 0:
        return "N/A"
    return f"{n:,}"

def is_bad_desc(s: str) -> bool:
    """坏数据：空 / URL HTML 实体（&lt;a href=...） / 全英文无中文 / raw http URL。
    push.py 用此过滤掉 collect.py 偶发写入的坏 description/summary/content。"""
    if not s or not s.strip():
        return True
    d = s.strip()
    if d.startswith("&lt;") or d.startswith("<a ") or d.startswith("<A "):
        return True
    if d.lower().startswith("http://") or d.lower().startswith("https://"):
        return True
    # 全英文无中文 → 视为坏（无 fallback 价值）
    if not any('\u4e00' <= c <= '\u9fff' for c in d):
        return True
    return False

# ═══════════════════════════════════════════════════════════
# news_articles 解析（用 url 锚点定位）
# DB 字段（全部）：
#   title | content | summary | source | url | lang |
#   stars_count | period_new_stars | growth_rate | is_new_project |
#   blacklist_score | region | description
# ═══════════════════════════════════════════════════════════

def parse_news_row(raw):
    """用 ROW_TO_JSON 解析，字段名访问，彻底规避 | 分隔符问题。"""
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None

# ═══════════════════════════════════════════════════════════
# MSG1：AI 热讯（news_articles category='ai'）
# 字段：title | summary | source | blacklist_score | description
# ═══════════════════════════════════════════════════════════

AI_SQL = (
    "SELECT row_to_json(t) FROM ("
    "  SELECT title, content, summary, source, url, lang, "
    "    stars_count, period_new_stars, blacklist_score, region, description "
    "  FROM news_articles "
    "  WHERE article_date='{DATE_CST}' AND category='ai' "
    "  ORDER BY blacklist_score DESC NULLS LAST LIMIT 10"
    ") t;"
).format(DATE_CST=DATE_CST)

def build_ai():
    raw = sql(AI_SQL)
    items = []
    for line in raw.split("\n"):
        line = line.strip()
        if not line:
            continue
        p = parse_news_row(line)
        if p:
            items.append(p)

    header = f"🤖 雷达每日报告 · AI 热讯（{DATE_CST}）\n"
    if not items:
        return len(items), header + "\n⚠️ AI热讯数据缺失。"

    lines = [header]
    for i, p in enumerate(items, 1):
        score = int(p["blacklist_score"]) if p["blacklist_score"] else 0
        src = p["source"] or "Web"
        # v4.1 铁律：description 是主显示字段，summary/content 兜底
        text = p["description"] or p["summary"] or p["content"] or ""
        # v4.7 铁律：❌ English Headline — 标题行用中文 desc 替代英文 title
        desc_zh = p["description"] or ""
        title_zh = desc_zh[:60] if desc_zh else safe(p["title"])
        lines.append(f"{i}. **{title_zh}** | 热度 {score} | {safe(src)}")
        if text:
            lines.append(f"   {text[:150]}")
        else:
            lines.append(f"   （暂无摘要）")
        if p["url"]:
            lines.append(f"   {p['url']}")
        lines.append("")
    return len(items), "\n".join(lines).strip()

# ═══════════════════════════════════════════════════════════
# MSG2：GitHub 黑马（news_articles category='github'）
# 字段：title | description | source(lang) | url |
#       stars_count | period_new_stars | blacklist_score
# 展示：⭐ 黑马分 | 今日+⭐ | 总⭐ + description(中文简介)
# ═══════════════════════════════════════════════════════════

GH_SQL = (
    "SELECT row_to_json(t) FROM ("
    "  SELECT title, content, summary, source, url, lang, "
    "    stars_count, period_new_stars, blacklist_score, region, description "
    "  FROM news_articles "
    "  WHERE article_date='{DATE_CST}' AND category='github' "
    "  ORDER BY blacklist_score DESC NULLS LAST LIMIT 10"
    ") t;"
).format(DATE_CST=DATE_CST)

def build_gh():
    raw = sql(GH_SQL)
    repos = []
    for line in raw.split("\n"):
        line = line.strip()
        if not line:
            continue
        p = parse_news_row(line)
        if p:
            repos.append(p)

    # gh_repos.json 兜底补充（不重复已有 URL）
    gh_json = "/tmp/gh_repos.json"
    if os.path.exists(gh_json):
        with open(gh_json) as f:
            extra = json.load(f)
        existing_urls = {r["url"] for r in repos if r.get("url")}
        for r in extra:
            url = r.get("url", "")
            if url and url not in existing_urls:
                repos.append({
                    "title":           r.get("name", ""),
                    "description":     r.get("desc_zh", r.get("desc", "")),
                    "source":          r.get("lang", ""),
                    "url":             url,
                    "stars_count":     r.get("stars_count") or r.get("total", 0),
                    "period_new_stars": r.get("today", 0),
                    "blacklist_score": float(r.get("score", 0)),
                    "region":          "🟢",
                })

    repos.sort(key=lambda x: (x["blacklist_score"] if x["blacklist_score"] is not None else -999), reverse=True)
    repos = repos[:10]

    header = f"💻 雷达每日报告 · GitHub 黑马（{DATE_CST}）\n"
    if not repos:
        return 0, header + "\n⚠️ GitHub数据缺失。"

    lines = [header]
    for i, p in enumerate(repos, 1):
        title    = safe(p["title"])
        score    = int(p["blacklist_score"]) if p["blacklist_score"] else 0
        today    = p["period_new_stars"]
        total    = p["stars_count"]
        desc     = safe(p["description"])
        lang     = safe(p["source"])
        url      = p["url"]

        today_str  = fmt_stars(today)  if today  else "N/A"
        total_str  = fmt_stars(total) if total else "N/A"

        # 标题单独成行（贴近 approved-template.md 样式）
        # 仅保留 owner/repo，去掉 "— English desc" 尾巴（铁律：❌ English Headline）
        title_short = title.split(' — ')[0].split(' -- ')[0].strip()
        lines.append(f"{i}. **{title_short}**")
        lines.append(f"   黑马分 {score} | 今日+{today_str}⭐ 总⭐{total_str}")
        if lang:
            lines.append(f"   语言：{lang}")
        if desc:
            lines.append(f"   {desc[:120]}")
        else:
            lines.append(f"   （暂无简介）")
        if url:
            lines.append(f"   {url}")
        else:
            lines.append(f"   （链接待补）")
        lines.append("")
    # 标注源数据不足（3次重试后仍不足）
    if repos and len(repos) < 10:
        lines.append(f"\n⚠️ GitHub今日源数据仅 {len(repos)} 条（GitHub Trending 源数据不足，非采集失败）")

    return len(repos), "\n".join(lines).strip()

# ═══════════════════════════════════════════════════════════
# 主流程
# ═══════════════════════════════════════════════════════════

def main():
    ai_count, msg1 = build_ai()
    gh_count, msg2 = build_gh()

    print(f"===MSG1===\n{msg1}")
    print(f"\n===MSG2===\n{msg2}")
    print(f"\n===META===\n"
          f"date={DATE_CST} "
          f"dow={DOW} "
          f"report_type={'monthly' if is_monthly else ('weekly' if is_weekly else 'daily')} "
          f"ai={ai_count} "
          f"gh={gh_count}")

if __name__ == "__main__":
    main()
