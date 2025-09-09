Binance Force-Order Factor Backtest

Overview
- Pulls Binance force liquidation orders from InfluxDB and aggregates to daily per symbol.
- Builds factor set based on your four ideas (thresholded liquidation direction, bar return, market-wide liquidation change, BTC/ETH direction → small caps).
- Runs factor analysis with Alphalens and performance/tearsheet via PyFolio (empyrical).
- Includes a minimal daily-frequency backtester and trade plots. Qlib can be plugged in if installed.

Project Structure
- `src/config.py`: Connection and runtime config (read from env by default).
- `src/influx_client.py`: InfluxDB query helpers.
- `src/prices.py`: Price loader from Influx `klines` or CSV fallback.
- `src/etl.py`: Build a daily dataset (prices + liquidation aggregates).
- `src/factors.py`: Compute factors 1–4 and composite signals.
- `src/alphanalysis.py`: Prepare Alphalens inputs and run reports.
- `src/backtest.py`: Simple daily backtest and plotting.
- `scripts/build_dataset.py`: CLI to pull+build dataset parquet.
- `scripts/run_analysis.py`: CLI to compute factors and Alphalens/PyFolio.
- `scripts/run_backtest.py`: CLI to run backtest and export plots.
- `data/`: Local artifacts (git-ignored).
- `output/`: Reports and plots (created by scripts).

InfluxDB
- URL: `http://ifdb.lmitis.com:8086`
- org: `HY`
- bucket: `binance_forceorder`
- measurement: `force_orders`
- token: Set via env `INFLUXDB_TOKEN` (do not hardcode in code/repo).

Quick Start
1) Python env
   - Python 3.10+
   - `pip install -r requirements.txt`

2) Set environment
   - `export INFLUXDB_URL="http://ifdb.lmitis.com:8086"`
   - `export INFLUXDB_ORG="HY"`
   - `export INFLUXDB_BUCKET="binance_forceorder"`
   - `export INFLUXDB_TOKEN="<your_token_here>"`

3) Build dataset (adjust dates/symbols/threshold)
   - `python scripts/build_dataset.py --start 2024-01-01 --end 2025-01-01 --symbols BTCUSDT,ETHUSDT --liq-threshold 50000 --kline-source influx --kline-measurement klines --kline-interval 1d`

   If you don’t have klines in Influx, prepare a CSV per symbol in `data/prices/` as `SYMBOL.csv` with columns: `date,open,high,low,close,volume` (date in UTC). Then run with `--kline-source csv`.

4) Run factor analysis
   - `python scripts/run_analysis.py --dataset data/daily_dataset.parquet --forward-days 1,3,5 --out output`
   - Tuning flags: `--liq-threshold`, `--long-liq-threshold`, `--short-liq-threshold`, `--liq-contrarian`, `--kbar-contrarian`, `--mkt-lookback`, `--leader-weight`, `--w-liq`, `--w-kbar`, `--w-mkt`, `--w-leader`.

5) Backtest & plots
   - `python scripts/run_backtest.py --dataset data/daily_dataset.parquet --liq-threshold 50000 --fees-bps 5 --out output`
   - Tuning flags mirror analysis: `--long-liq-threshold`, `--short-liq-threshold`, `--liq-contrarian`, `--kbar-contrarian`, `--mkt-lookback`, `--leader-weight`, `--w-liq`, `--w-kbar`, `--w-mkt`, `--w-leader`.
   - Outputs `output/bt_stats.json` including win_rate, max_drawdown (回撤), profit_factor, payoff_ratio, etc., and a per-symbol trade plot.
   - Auto-named output dir: set `--out auto` to save as `output_<coinpair>_YYYYMMDD_HHMM` (e.g., `output_BTCUSDT_20250909_1403`).

Notes
- Factors are computed daily to fit Alphalens/PyFolio flow. Intraday variants can be added, but Qlib/Alphalens examples are clearest at daily.
- Mapping of liquidation side → long/short is configurable (see `config.py`). By default, liquidation SELL is treated as closing a long (long_liq).
- Qlib integration: once you are happy with factors, we can export to Qlib bin format and run its portfolio/backtest engine. The code is structured to make that addition straightforward.

Tuning Factor Directions
- Factor 1 (liquidations): set `--liq-contrarian` to trade opposite to the large liquidation side. Omit it to trade in the same direction as the liquidation stream.
- Factor 2 (bar return): set `--kbar-contrarian` to fade large same-day moves.

Asymmetric Threshold Example (单一币对):
- 规则A（金额为正/绝对值聚合）：多单爆仓金额 > 50000 开多；空单爆仓金额 > 5000 开空。
- 运行（仅回测该币对，且只使用因子1）：
  - `python scripts/build_dataset.py --start 2024-01-01 --end 2025-01-01 --symbols BTCUSDT --liq-threshold 1`  # 阈值占位，无关
  - `python scripts/run_backtest.py --dataset data/daily_dataset.parquet \
      --long-liq-threshold 50000 --short-liq-threshold 5000 \
      --w-liq 1 --w-kbar 0 --w-mkt 0 --w-leader 0 \
      --fees-bps 5 --plot-symbol BTCUSDT --out output`
  
Signed Short Amounts Example（源数据空单为负数）:
- 规则B：多单爆仓金额 > 50000 开多；空单爆仓金额 < -5000 开空。
- 运行（仅使用因子1）：
  - `python scripts/run_backtest.py --dataset data/daily_dataset.parquet \
      --long-liq-threshold 50000 --short-liq-threshold -5000 \
      --w-liq 1 --w-kbar 0 --w-mkt 0 --w-leader 0 \
      --fees-bps 5 --plot-symbol BTCUSDT --out output`
  - 我们在因子层对阈值方向做了自动判定：阈值为正则用 >=；阈值为负则用 <=。
