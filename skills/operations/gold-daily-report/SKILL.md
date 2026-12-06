---
name: gold-daily-report
description: "生成数据可核验、结论明确的中文每日黄金详细分析（六只手表框架）。Use when 用户说 黄金日报、今日黄金分析、金价日报、六只手看黄金、gold daily report。不用于单纯实时报价、个股分析或脱离数据的目标价预测。"
category: operations
---
# 黄金每日详细分析

独立于 radar AI/GitHub 两段的「黄金专场」。只看黄金，输出短线 + 中线两层结论，所有数字必须能用当日取数结果复现。

每日日报自动化会作为第三节（===MSG3=== 黄金日报）调用本 skill；单独触发时同样按本契约输出。

## 执行入口

```bash
node "$SKILL_DIR/scripts/fetch-dashboard.mjs" --compact
```

- `SKILL_DIR` 为本 SKILL.md 所在目录；脚本只用 Node 内置模块，无 npm 依赖，需要 Node ≥ 18。
- 每次生成前**必须重新运行**，不得沿用上一轮数字。12 小时内同一交易时段可视为同一批行情，但需在报告里标明取数时间。
- 输出只写回对话/指定文件，**不调用外部推送**（hermes send / lark-cli / 微信通道），除非用户当次明确要求。

## 流程

1. 取数，解析 JSON。
2. 先做数据体检，再写分析：
   - `warnings` 非空的来源不得当作正常数据；
   - 检查每个字段的 `quoteDate` / `date` / `quoteKind`；
   - `quoteKind: realtime_price_only` 只给价格，不能推断涨跌方向；
   - `last_close` 只能写「最近收盘」，不能写成实时价。
3. 慢变量（实际利率、名义利率、债务、拍卖、央行购金、实物需求）必须带观察日期，禁止把周度/月度数据说成当日变化。
4. 按权重综合判断，不做六项等权投票：
   - **实际利率（10Y TIPS）** 权重最高：上行压制、下行减压。`2.5%` 只是观察线，不是机械买卖线。
   - **美元信用**：DXY 只反映短期价格通道；储备占比才是长期信用，不能用单日点位证明信用变化。
   - **地缘与能源**：同时写避险利好与「油价→通胀→利率」压力；方向冲突时结论是波动放大，不强行单边。
   - **美国财政**：债务、30Y 名义收益率、拍卖投标倍数、10Y 盈亏平衡通胀率一起看；长端利率上行不自动等于利多黄金。
   - **央行购金 / 实物需求**：中期底座，没有同口径新数据就写「暂不判断」，不补造。
5. 交叉校验：国际金价与上金所 AU9999 的涨跌幅差异，可能来自汇率或国内溢价；没有汇率数据时**只指出差异，不强行归因**。

## 输出契约

一页中文 Markdown，默认 800–1200 字，顺序固定：

1. **标题 + 一句话结论**：标注行情日期，直接给短线、中线方向（偏强 / 震荡 / 偏弱）。
2. **核心数据**：表格，最多 6 行 —— COMEX 金价、AU9999、10Y TIPS、30Y 名义收益率、DXY、布伦特或 WTI；慢变量附数据日期，并注明是否休市/非实时。
3. **六只手表**：每项一行，格式「数据 / 当前作用 / 结论」。缺数据明示「暂不判断」，不省略该项。
4. **交叉校验与背离**：至少写 1 条数据之间的冲突或印证（如实际利率上行 vs 金价上涨）。
5. **操作含义**：研究性倾向（不追高 / 等确认 / 分批观察）+ 2–3 个会推翻结论的具体信号（带价位或指标阈值）。
6. **数据说明**：列 `warnings` 中影响判断的缺口、数据口径与来源链接。全文数据与结论必须一致。

## 数据体检铁律（实战踩坑）

| 现象 | 处理 |
|---|---|
| DXY 只有价格、无涨跌（Yahoo 429 / 备用源断连） | 只写点位，写「方向暂不判断」，不得脑补涨跌 |
| `macro.corePce = null`（FRED 超时） | 明说本期缺失，不得用上期数字顶替，也不得假装通胀维度已覆盖 |
| 30Y 拍卖为几十天前的发行批次 | 标注发行日期，不能当本周需求信号 |
| 周末 / 节假日取数 | 标题或数据表标注「休市，以下为最近收盘」，不得暗示当日新行情 |
| 实际利率与金价同向上行 | 指出背离，结论倾向「偏强但不宜追高」，不硬编因果 |
| 央行购金、实物需求无新数据 | 一律「暂不判断」，禁止引用记忆中的月度数字 |
| 单一来源失败 | 保留其余数据，对应项写「暂缺」，末尾披露，不整份停发 |
| 实际利率或金价同时缺失 | 标题注明「数据不完整」，只给有限结论 |

## 禁止事项

- 不承诺收益、不给个性化仓位、不给固定目标价。
- 不用旧数据冒充今日数据；不把名义收益率当 TIPS 实际利率。
- 不读取或复用 radar `push.py` 的 MSG1（那是三段日报的金价速览，口径不同）。
- 不因单个来源失败而编造或跳过分析。

## 字段与来源

见 [references/sources.md](references/sources.md)：每个字段的来源 URL、口径、慢变量核验方式。

核心字段映射（`fetch-dashboard.mjs --compact` 输出）：

| JSON 路径 | 含义 | 显示 |
|---|---|---|
| `fast.goldUsd.price/changePct` | COMEX 黄金连续合约 | 美元/盎司，带涨跌幅 |
| `fast.goldCny.price/changePct` | 上金所 AU9999 | 元/克，带区间与昨收 |
| `fast.dxy.value/changePct` | 美元指数 | 可能仅有价格 |
| `fast.brent|wti.price/changePct` | 原油期货 | 美元/桶 |
| `rates.real.tenors.y10` | 10Y TIPS 实际利率 | `value` + `changeBp`，带 `date` |
| `rates.nominal.tenors.y30` | 30Y 名义收益率 | 带 `date` |
| `rates.breakeven10y` | 10Y 盈亏平衡通胀 | 两曲线同日才可用 |
| `fiscal.debt.totalTrillion/changeVsPrevDayBillion` | 联邦债务 | 带 `date` |
| `fiscal.auction30y.bidToCover/highYield/issueDate` | 30Y 拍卖 | 必须标发行日 |
| `macro.corePce` | 核心 PCE 同比 | 常为 null |

## 验收

生成后自检：

```bash
node "$SKILL_DIR/scripts/fetch-dashboard.mjs" --compact | node -e "
let s='';process.stdin.on('data',d=>s+=d).on('end',()=>{
  const j=JSON.parse(s);
  console.log('gold',j.fast.goldUsd.price,'cny',j.fast.goldCny.price,
    'tips',j.rates.real.tenors.y10.value,'warnings',j.warnings.length);
});"
```

- 报告中的每个数字都能在 JSON 里找到对应字段。
- 所有慢变量都有日期；所有缺口都有「暂缺 / 暂不判断」标注。
- 结论与数据方向不矛盾；背离处已显式说明。
