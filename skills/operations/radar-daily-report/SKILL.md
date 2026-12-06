---
name: radar-daily-report
description: "每日日报：AI 热讯 + GitHub 黑马 + 黄金日报三段，从 radar DB 读取 AI/GitHub，黄金由 gold-daily-report 单独取数分析。结果输出到本会话，不调用外部推送。"
category: operations
---
# 每日日报（AI + GitHub + 黄金）

执行入口由 Trae 每日定时任务触发。三段各自独立，缺数据只标注对应段，不阻塞其他段。

## 执行流程

```bash
TODAY=$(TZ=Asia/Shanghai date '+%Y-%m-%d')
SCRIPT_DIR=/Users/apple/.shared-agent-skills/operations/radar-daily-report/scripts
COLLECT_DIR=/Users/apple/.shared-agent-skills/operations/radar-data-collection/scripts
```

### STEP 0 数据检查（只查 AI / GitHub）

```bash
docker exec radar-db psql -U radar -d radar -tAc "
SELECT category, count(*) FROM news_articles
WHERE article_date='$TODAY' GROUP BY 1 ORDER BY 1;"
```

- AI ≥ 8 且 GitHub ≥ 10 → 跳过补采。
- 任一不达标 → 补采，不 fallback 旧数据：
  ```bash
  for i in 1 2 3; do
    python3 "$COLLECT_DIR/gh_collect.py" "$TODAY" && break
    [ $i -lt 3 ] && sleep 30
  done
  python3 "$COLLECT_DIR/collect.py" "$TODAY"
  ```
- ⚠️ `collect.py` 不带参数时会用 UTC 日期（00:00–08:00 CST 会错落到前一天），**必须显式传 `$TODAY`**。
- 黄金不再查 `gold_prices`：黄金段由 gold-daily-report 实时取数。

### STEP 1 补全中文字段

```bash
python3 "$SCRIPT_DIR/fill_ai_zh.py" --list --category=all --days=1 > /tmp/radar_zh_todo.json
```

列表非空时，用执行任务的 agent 自身模型为每条写 1 句 ≤80 字中文说明（客观陈述、不以「本文/此项目」开头、不含英文），写 `/tmp/radar_zh_done.json` 后：

```bash
python3 "$SCRIPT_DIR/fill_ai_zh.py" --apply /tmp/radar_zh_done.json
```

### STEP 2 生成 AI / GitHub 两段

```bash
python3 "$SCRIPT_DIR/push.py"
```

输出：

```
===MSG1===
<AI 热讯>
===MSG2===
<GitHub 黑马>
===META===
date=YYYY-MM-DD dow=N report_type=daily|weekly|monthly ai=X gh=Y
```

### STEP 3 生成黄金日报（第三节）

调用 `gold-daily-report` skill（同仓库 `skills/operations/gold-daily-report/`）：

```bash
node /Users/apple/.shared-agent-skills/operations/gold-daily-report/scripts/fetch-dashboard.mjs --compact
```

按该 skill 的输出契约生成 800–1200 字中文详细分析，作为 `===MSG3=== 黄金日报`。要点：

- 六只手表（实际利率 / 美元信用 / 地缘能源 / 财政 / 央行购金 / 实物需求）逐项写，缺数据写「暂不判断」；
- 慢变量标观察日期，周末/假日标「休市，最近收盘」；
- DXY 只有价格时不得判方向；corePCE 缺失要明示；
- 不承诺收益、不给目标价、不编数。

### STEP 4 输出

按 `===MSG1===`、`===MSG2===`、`===MSG3===` 三段完整写入最终回复；Trae 定时任务会自动投递最终回复。**不要调用 hermes send / lark-cli / 微信通道**，除非用户当次明确要求。

存档（可选）：

```bash
mkdir -p ~/.shared-agent-skills/operations/radar-daily-report/archives
# 写入 archives/$TODAY.md，开头 "# 每日日报 YYYY-MM-DD"
```

## 输出格式

| 段 | 内容 | 数据来源 |
|---|---|---|
| MSG1 | AI 热讯，10 条，热度分 + 来源 + 中文摘要 + 链接 | `news_articles category='ai'` |
| MSG2 | GitHub 黑马，10 条，黑马分 + 今日新增⭐ + 总⭐ + 语言 + 中文简介 | `news_articles category='github'` |
| MSG3 | 黄金日报，六只手表详细分析 | gold-daily-report 实时取数 |

## 数据字段映射（push.py）

`news_articles` 按 `row_to_json` 读取，按字段名访问：

| category | 读取字段 | 显示 |
|---|---|---|
| `ai` | title / description(中文) / source / url / blacklist_score | 序号 · 中文标题 · 热度分 · 来源 + 摘要 |
| `github` | title / description(中文) / source(=lang) / url / stars_count / period_new_stars / blacklist_score | 黑马分 · 今日+⭐ · 总⭐ + 中文简介 |

## 异常处理

| 条件 | 处理 |
|---|---|
| AI = 0 | MSG1 写「⚠️ AI热讯数据缺失」，不阻塞 MSG2/MSG3 |
| AI < 5 | MSG1 正常输出并在开头标注「⚠️ AI 数据偏少」 |
| GitHub = 0（3 次重试后） | MSG2 写「⚠️ GitHub数据缺失」 |
| GitHub 1–9（3 次重试后） | MSG2 正常发送，末尾标注「⚠️ GitHub今日源数据仅 N 条」 |
| 黄金取数失败 | MSG3 写「⚠️ 金价数据缺失」，其余段照发 |
| 任一段失败 | 其他段照发，不整份中止 |

禁止：fallback 旧数据、用旧数据冒充今日、因单段失败跳过整份日报。

## 验收

```bash
# 1. push.py 只应出现 MSG1 / MSG2 / META
python3 "$SCRIPT_DIR/push.py" | grep -c "===MSG1==="   # 1
python3 "$SCRIPT_DIR/push.py" | grep -c "===MSG2==="   # 1
python3 "$SCRIPT_DIR/push.py" | grep -c "===MSG3==="   # 0

# 2. 中文字段无坏数据
docker exec radar-db psql -U radar -d radar -tAc "
SELECT count(*) FROM news_articles WHERE article_date='$TODAY'
AND (description !~ '[一-龥]' OR description ~ '<think>' OR length(coalesce(description,''))<20)"
```

- 三段齐全；MSG3 为详细黄金分析而非金价表格速览。
- 日报里不再出现「金价速览」段。

## 相关

- 黄金详细分析契约：`skills/operations/gold-daily-report/SKILL.md`
- 采集技能：`skills/operations/radar-data-collection/SKILL.md`
- 版式参考：`references/approved-template.md`
