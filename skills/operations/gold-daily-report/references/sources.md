# 数据源与口径

## 脚本自动抓取

| 字段 | 来源 | 口径 |
|---|---|---|
| `fast.goldUsd` | `https://qt.gtimg.cn/q=hf_GC` | COMEX 黄金连续合约报价，不冒充伦敦现货金 |
| `fast.goldCny` | `https://hq.sinajs.cn/list=gds_AU9999` | 上金所 AU9999，元/克；东财日 K 仅作最近收盘兜底 |
| `fast.dxy` | `https://query1.finance.yahoo.com/v8/finance/chart/DX-Y.NYB?range=5d&interval=1d` | 美元指数报价与全日涨跌字段；东财日 K 作最近收盘兜底；新浪仅作最新价兜底，此时涨跌幅留空 |
| `fast.brent` / `fast.wti` | 腾讯 `hf_OIL` / `hf_CL` | 原油期货连续合约报价 |
| `rates.real` | `https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv` | `daily_treasury_real_yield_curve`，10 YR 为 10Y TIPS 实际收益率 |
| `rates.nominal` | 同上 | `daily_treasury_yield_curve`，名义收益率；与实际曲线分开 |
| `rates.breakeven10y` | 脚本计算 | 同日名义 10Y 减实际 10Y，仅在两曲线日期一致时使用 |
| `fiscal.debt` | `https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v2/accounting/od/debt_to_penny` | 美国联邦债务总额，按记录日期引用 |
| `fiscal.auction30y` | `https://www.treasurydirect.gov/TA_WS/securities/auctioned?format=json&days=60` | 最近有投标倍数的 30 年期国债拍卖，可能是续发 |
| `macro.corePce` | `https://fred.stlouisfed.org/graph/fredgraph.csv?id=PCEPILFE` | 核心 PCE 价格指数，脚本计算同比；观察期是月份 |

## 需要另行核验的慢变量

- 全球央行购金：世界黄金协会月度或季度报告。
- 美元储备占比：IMF COFER，注明季度和汇率调整口径。
- 中国实物需求：世界黄金协会、中国黄金协会或上金所，区分金条金币、首饰、出库量和进口量。

这些序列更新频率低。没有本期新数据时写“本期未更新”，不要把上一期数字改标成今天。
