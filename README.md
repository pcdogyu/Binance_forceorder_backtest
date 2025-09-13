# 币安爆仓订单因子回测（中文）

## 概览
- 从 InfluxDB 读取币安爆仓订单流（force_orders），按日或分钟聚合。
- 实现并回测 4 类因子：
  - 因子1：大额爆仓方向（可设置阈值与顺/逆势）。
  - 因子2：当期K线涨跌幅影响（可顺/逆向）。
  - 因子3：全市场爆仓数量变化（zscore）。
  - 因子4：BTC/ETH 方向对小币种的引导。
- 支持 Alphalens（因子分层分析）与 PyFolio/empyrical（绩效指标）。
- 提供：日频简易回测、分钟级订单流回测（净流阈值触发，默认逆势映射）、交易点位图、二维参数热力图。
- 关键口径（分钟频）：
  - 净爆仓（净流）定义：`net_flow_usd = BUY − SELL`（BUY=空单爆仓为正，SELL=多单爆仓为负）。
  - 阈值方向：
    - `--threshold-sign +`（空单爆仓/BUY 主导）：仅使用 `net_flow_usd > 0` 的样本，触发条件 `net_flow_usd ≥ |thr|`。
    - `--threshold-sign -`（多单爆仓/SELL 主导）：仅使用 `net_flow_usd < 0` 的样本，触发条件 `|net_flow_usd| ≥ |thr|`（等价 `≤ -|thr|`）。
    - `both`：默认展开为 4 种组合（BUY 开多/开空，SELL 开多/开空）分别回测与出图。
  - 热图 Y 轴：
    - SELL 侧（`-`）：Y 轴显示“正阈值”，自下而上递增（1000, 2000, …）。
    - BUY 侧（`+`）：Y 轴显示“负阈值”，自上而下递减（-1000, -2000, …）。
  - 热图（Sharpe 配色）：Sharpe>0 用绿→蓝渐变，Sharpe<0 用红→紫渐变。
  - 方向映射（分钟频默认）：空单爆仓(+)→开空，多单爆仓(-)→开多；可用 `--no-contrarian` 切换为顺势。
  - 输出命名：目录 `output_<coin>_<侧别>_<动作>_<YYYYMMDD_HHMM>`；所有 CSV/PNG 文件名均带同样的 tag，易于对照。
  - 运行心跳：长任务期间每分钟打印一次进度心跳（可重复上一条），避免“卡住”错觉。

## 项目结构
- `src/config.py`：连接与运行时配置（优先读取根目录 `config.py`，否则读环境变量）。
- `src/influx_client.py`：InfluxDB 查询工具（DataFrame 返回）。
- `src/prices.py`：K线读取（Influx `klines` 或本地 CSV）。
- `src/etl.py`：构建日频数据集（价格 + 爆仓聚合特征）。
- `src/factors.py`：计算因子 1–4 与综合分数。
- `src/alphanalysis.py`：Alphalens 输入准备与报告生成。
- `src/backtest.py`：日频简易回测与交易点位图。
- `src/intraday.py`：分钟级订单流聚合与回测（净流阈值、持仓周期、手续费）。
- `scripts/export_last15m_flow.py`：导出最近 N 分钟的 BUY/SELL/净额分钟表（默认最近 60 分钟，支持位置参数分钟数，CSV 索引可输出为 `Asia/Shanghai`）。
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

- 因子1 顺/逆势与不对称阈值（说明针对日频因子脚本；分钟频见下文）：
  - 顺势（默认，日频脚本）：看到多单爆仓大开多、空单爆仓大开空（阈值正数）。
  - 逆势（日频脚本）：增加 `--liq-contrarian`。
  - 不对称阈值：`--long-liq-threshold 50000 --short-liq-threshold -5000`（空侧阈值为负可触发 `< -5000` 规则）。

## 分钟级订单流回测
### 聚合与信号
- 1 分钟聚合，净爆仓 `net_flow_usd = BUY − SELL`；价格选 `avg_price/price` 的分钟末值，得到 `ret_1m`。
- 方向与阈值：
  - `--threshold-sign +`（空单爆仓/BUY 主导）：仅用 `net_flow_usd>0`，触发 `net_flow_usd ≥ |thr|`。
  - `--threshold-sign -`（多单爆仓/SELL 主导）：仅用 `net_flow_usd<0`，触发 `|net_flow_usd| ≥ |thr|`。
  - `both`：默认展开为 4 组动作（BUY 开多/开空、SELL 开多/开空）分别回测。
  - 映射默认值（分钟频脚本）：默认采用“逆势”映射（空单爆仓→开空，多单爆仓→开多）。如需顺势，请添加 `--no-contrarian`。
- 执行与成本：信号滞后 1 分钟生效，持有 `hold_minutes` 分钟；权重变动按 `--fees-bps` 计费。

- 基本用法：
```
PYTHONPATH=. python3 scripts/run_minute_backtest.py \
  --start=-14d --symbols ETHUSDT \
  --threshold 50000 --fees-bps 5 \
  --hold-min 60 \
  --out auto --plot-symbol ETHUSDT
```

- 持仓分钟网格评估：
```
PYTHONPATH=. python3 scripts/run_minute_backtest.py \
  --start=-14d --symbols ETHUSDT \
  --threshold 50000 --fees-bps 5 \
  --hold-grid 5,10,15,20,25,30,45,60,90,120,180,240 \
  --out auto
```

- 二维参数热力图（阈值 × 持仓，指标可选 `cum_return/sharpe/max_drawdown/win_rate`）：
```
PYTHONPATH=. python3 scripts/run_minute_backtest.py \
  --start=-14d --symbols ETHUSDT \
  --threshold-grid 30000,50000,80000,100000 \
  --hold-grid 5,10,15,20,25,30,45,60,90,120,180,240 \
  --metric sharpe --color-scheme retsharpe \
  --threshold-sign + \
  --out auto --plot-symbol ETHUSDT
```
> 热图 Y 轴：SELL 侧（`-`）为“正阈值自下而上递增”；BUY 侧（`+`）为“负阈值自上而下递减”。Sharpe>0 渐变（绿→蓝），Sharpe<0 渐变（红→紫）。

小贴士：若需改为“顺势”交易（空单爆仓→开多，多单爆仓→开空），在任意分钟脚本命令中追加 `--no-contrarian` 即可。

- 输出
  - 单周期：`bt_stats_intraday_<tag>.json`（累计收益、夏普、回撤、胜率、均盈/均亏）。
  - 网格：`bt_stats_intraday_grid_<tag>.(csv|json)`；原始/过滤网格 `bt_stats_intraday_heatmap_(raw|filtered)_<tag>.(csv|json)`。
  - 热力图：`heatmap_<metric>_<tag>.png` 与 `heatmap_<metric>_<tag>.csv`；邻域小图 `heatmap_sharpe_best_{3x3,5x5}_<tag>.{png,csv}`。
  - 价格+净流图：`intraday_<symbol>_<tag>.png`；交易点位图：`trades_<symbol>_<tag>.png`。
  - 其中 `<tag>=<coin>_<侧别>_<动作>_<YYYYMMDD_HHMM>`。

### 批量运行（交互）
```
python3 scripts/run_minute_backtest_batch.py
```
- 当阈值方向选择 both 时，脚本自动生成并依次运行 4 个组合：
  - 空单爆仓(BUY) 开多 / 空单爆仓(BUY) 开空
  - 多单爆仓(SELL) 开多 / 多单爆仓(SELL) 开空
- 输入阈值区间支持百分比步进或固定间隔，内部在“绝对值域”生成后再按方向赋符号；支持“420...” 这类宽松数字输入。
 - 目录与文件命名与单次脚本一致。

### 批量运行（非交互）
- 最近 6 小时，双侧展开（四组合），默认逆势映射；不指定指标时自动输出“累计回报 + Sharpe”两张热力图：
```
python3 -m scripts.run_minute_backtest_batch \
  --symbols DOGEUSDT \
  --lookback=-6h \
  --signal-sign both --position both \
  --threshold-grid 5000,7000,9000 \
  --hold-grid 1,5,10,15,30,60 \
  --out output_DOGEUSDT
```
- 指定多指标（例如再加胜率）：
```
python3 -m scripts.run_minute_backtest_batch \
  --symbols DOGEUSDT --lookback=-6h \
  --signal-sign both --position both \
  --threshold-grid 5000,7000,9000 \
  --hold-grid 1,5,10,15,30,60 \
  --metrics cum_return,sharpe,win_rate \
  --out output_DOGEUSDT
```
> 若需顺势映射，请在命令后追加 `--no-contrarian`。

### 导出最近 N 分钟净流表
```
PYTHONPATH=. python3 -m scripts.export_last15m_flow 60 \
  --symbols BTCUSDT,ETHUSDT --tz Asia/Shanghai --out auto
```
- 输出目录：`output_<coin>_netflow_<YYYYMMDD-HHMM>`；文件 `net_flow_usd.csv`。
- 列：每币对三列（空单爆仓金额(BUY)、多单爆仓金额(SELL)、净爆仓金额(BUY-SELL)）。
- 位置参数 `60` 表示最近 60 分钟（默认 60）。

## 注意事项
- Influx 表结构：若为“整洁格式”`_field/_value`，代码会自动 pivot 成宽表；可能会看到 `MissingPivotFunction` 警告，不影响结果。
- 金额推导：优先使用 `usd/quoteQty/notional`；若无则用 `avg_price*quantity`。
- 时区：导出脚本默认以 `Asia/Shanghai` 输出；回测图支持 `--tz` 与 `--tz-label`；心跳日志默认每分钟输出一次。
- 若 Influx 无 K 线，可在 `data/prices/` 放置 `SYMBOL.csv`（列：`date,open,high,low,close,volume`，UTC）。

## 安全与版本控制
- `config.py` 已加入 `.gitignore`，请勿提交令牌与私密信息。
- 输出目录与本地数据同为忽略项，可安心反复生成与测试。

---
如需将数据导出为 Qlib 二进制格式并使用 Qlib 投研/回测框架，或需要添加新的分钟级/日内因子、做多币对组合优化、自动参数寻优等，欢迎进一步说明需求，我可以在现有结构上快速扩展。
