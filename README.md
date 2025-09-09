# 币安爆仓订单因子回测（中文）

## 概览
- 从 InfluxDB 读取币安爆仓订单流（force_orders），按日或分钟聚合。
- 实现并回测 4 类因子：
  - 因子1：大额爆仓方向（可设置阈值与顺/逆势）。
  - 因子2：当期K线涨跌幅影响（可顺/逆向）。
  - 因子3：全市场爆仓数量变化（zscore）。
  - 因子4：BTC/ETH 方向对小币种的引导。
- 支持 Alphalens（因子分层分析）与 PyFolio/empyrical（绩效指标）。
- 提供：日频简易回测、分钟级订单流回测（净流阈值触发）、交易点位图、二维参数热力图。

## 项目结构
- `src/config.py`：连接与运行时配置（优先读取根目录 `config.py`，否则读环境变量）。
- `src/influx_client.py`：InfluxDB 查询工具（DataFrame 返回）。
- `src/prices.py`：K线读取（Influx `klines` 或本地 CSV）。
- `src/etl.py`：构建日频数据集（价格 + 爆仓聚合特征）。
- `src/factors.py`：计算因子 1–4 与综合分数。
- `src/alphanalysis.py`：Alphalens 输入准备与报告生成。
- `src/backtest.py`：日频简易回测与交易点位图。
- `src/intraday.py`：分钟级订单流聚合与回测（净流阈值、持仓周期、手续费）。
- `scripts/build_dataset.py`：构建日频数据集（导出 parquet）。
- `scripts/run_analysis.py`：因子计算 + Alphalens 报告。
- `scripts/run_backtest.py`：日频回测与图表输出。
- `scripts/run_minute_backtest.py`：分钟级订单流回测、持仓网格评估、阈值×持仓热力图。
- `scripts/test_influx.py`：测试 Influx 连通与样本查询。
- `data/`：本地数据产物（被 .gitignore 忽略）。
- `output/`：回测输出（被 .gitignore 忽略）。

## InfluxDB 配置
- 默认：
  - URL: `http://ifdb.lmitis.com:8086`
  - org: `HY`
  - bucket: `binance_forceorder`
  - measurement: `force_orders`
- 令牌：使用环境变量 `INFLUXDB_TOKEN` 或在根目录新建 `config.py`：

```python
# config.py（不要提交到仓库）
INFLUXDB_URL = "http://ifdb.lmitis.com:8086"
INFLUXDB_ORG = "HY"
INFLUXDB_BUCKET = "binance_forceorder"
INFLUXDB_TOKEN = "<你的token>"
```

> 已将 `config.py` 加入 `.gitignore`，避免意外提交。

## 快速开始
1) 安装依赖
- Python 3.10+
- `pip install -r requirements.txt`

2) 配置连接（任选其一）
- 方式A（推荐）：在根目录创建 `config.py`（见上）。
- 方式B：导出环境变量：
  - `export INFLUXDB_URL="http://ifdb.lmitis.com:8086"`
  - `export INFLUXDB_ORG="HY"`
  - `export INFLUXDB_BUCKET="binance_forceorder"`
  - `export INFLUXDB_TOKEN="<你的token>"`

3) 测试连接（可选）
- `PYTHONPATH=. python3 scripts/test_influx.py --start=-1d --limit 5`

## 日频数据与回测
- 构建日频数据集（支持 Influx K线或 CSV）：

```
python scripts/build_dataset.py \
  --start 2024-01-01 --end 2025-01-01 \
  --symbols BTCUSDT,ETHUSDT \
  --liq-threshold 50000 \
  --kline-source influx --kline-measurement klines --kline-interval 1d \
  --out data/daily_dataset.parquet
```

- 因子分析（Alphalens）：
```
python scripts/run_analysis.py \
  --dataset data/daily_dataset.parquet \
  --forward-days 1,3,5 \
  --liq-threshold 50000 \
  --out output
```

- 日频回测与图表：
```
python scripts/run_backtest.py \
  --dataset data/daily_dataset.parquet \
  --liq-threshold 50000 --fees-bps 5 --out auto
```
> `--out auto` 将自动生成 `output_<coinpair>_YYYYMMDD_HHMM` 目录。

- 因子1 顺/逆势与不对称阈值：
  - 顺势（默认）：看到多单爆仓大开多、空单爆仓大开空（阈值正数）。
  - 逆势：增加 `--liq-contrarian`。
  - 不对称阈值：`--long-liq-threshold 50000 --short-liq-threshold -5000`（空侧阈值为负可触发 `< -5000` 规则）。

## 分钟级订单流回测
- 聚合逻辑：
  - 按 1 分钟聚合订单流，计算 `net_flow_usd = 买单金额合计 − 卖单金额合计`。
  - 价格取每分钟的 `avg_price` 或 `price` 的末值，计算 `ret_1m`。
- 信号与执行：
  - 顺势（默认）：`net_flow_usd > 阈值` 开多，`net_flow_usd < -阈值` 开空。
  - 逆势：加 `--contrarian`（`> 阈值` 开空，`< -阈值` 开多）。
  - 信号滞后 1 分钟生效，持有 `hold_minutes` 分钟（到期前保持）。
  - 手续费：按权重变动计费，`--fees-bps`（如 5 表示 0.05%）。

- 基本用法：
```
PYTHONPATH=. python3 scripts/run_minute_backtest.py \
  --start=-14d --symbols ETHUSDT \
  --threshold 50000 --fees-bps 5 \
  --hold-min 60 --contrarian \
  --out auto --plot-symbol ETHUSDT
```

- 持仓分钟网格评估：
```
PYTHONPATH=. python3 scripts/run_minute_backtest.py \
  --start=-14d --symbols ETHUSDT \
  --threshold 50000 --fees-bps 5 \
  --hold-grid 5,10,15,20,25,30,45,60,90,120,180,240 \
  --contrarian --out auto
```

- 二维参数热力图（阈值 × 持仓，指标可选 `cum_return/sharpe/max_drawdown/win_rate`）：
```
PYTHONPATH=. python3 scripts/run_minute_backtest.py \
  --start=-14d --symbols ETHUSDT \
  --threshold-grid 30000,50000,80000,100000 \
  --hold-grid 5,10,15,20,25,30,45,60,90,120,180,240 \
  --metric cum_return --fees-bps 5 --contrarian \
  --out auto --plot-symbol ETHUSDT
```

- 输出
  - 单周期：`bt_stats_intraday.json`（累计收益、夏普、回撤、胜率、均盈/均亏）。
  - 网格：`bt_stats_intraday_grid.(csv|json)`。
  - 热力图：`heatmap_<metric>.png` 与 `heatmap_<metric>.csv`。
  - 价格+净流图：`intraday_<symbol>.png`。

## 注意事项
- Influx 表结构：若为“整洁格式”`_field/_value`，代码会自动 pivot 成宽表；可能会看到 `MissingPivotFunction` 警告，不影响结果。
- 金额推导：优先使用 `usd/quoteQty/notional`；若无则用 `avg_price*quantity`。
- 时区：默认使用 UTC。
- 若 Influx 无 K 线，可在 `data/prices/` 放置 `SYMBOL.csv`（列：`date,open,high,low,close,volume`，UTC）。

## 安全与版本控制
- `config.py` 已加入 `.gitignore`，请勿提交令牌与私密信息。
- 输出目录与本地数据同为忽略项，可安心反复生成与测试。

---
如需将数据导出为 Qlib 二进制格式并使用 Qlib 投研/回测框架，或需要添加新的分钟级/日内因子、做多币对组合优化、自动参数寻优等，欢迎进一步说明需求，我可以在现有结构上快速扩展。

