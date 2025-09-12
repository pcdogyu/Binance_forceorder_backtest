from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional, Tuple
import os
import pandas as pd
import numpy as np

from .influx_client import InfluxConnector


def _derive_amount_usd(df: pd.DataFrame) -> pd.Series:
    # Prefer direct notional columns; else price * quantity
    for c in ["usd", "quoteQty", "quote_qty", "notional", "amount_usd"]:
        if c in df.columns:
            return pd.to_numeric(df[c], errors="coerce")
    price_col = None
    for c in ["avg_price", "price"]:
        if c in df.columns:
            price_col = c
            break
    qty_col = None
    for c in ["quantity", "cum_qty", "last_qty", "qty"]:
        if c in df.columns:
            qty_col = c
            break
    if price_col and qty_col:
        return pd.to_numeric(df[price_col], errors="coerce") * pd.to_numeric(df[qty_col], errors="coerce")
    raise ValueError("Unable to derive USD notional from order flow (need usd/quoteQty/notional or price*quantity)")


def build_minute_orderflow(
    ic: InfluxConnector,
    start: str,
    stop: str,
    symbols: Iterable[str],
    measurement: str = "force_orders",
    include_market: bool = True,
    leader_symbols: Tuple[str, ...] = ("BTCUSDT", "ETHUSDT"),
) -> pd.DataFrame:
    """
    Build 1-minute aggregated order-flow dataset:
      - net_flow_usd: BUY notional minus SELL notional per minute per symbol
      - close: last price proxy in minute (avg_price or price)
    Returns DataFrame indexed by [ts, symbol] with columns [close, net_flow_usd]
    """
    raw = ic.fetch_force_orders(start=start, stop=stop, measurement=measurement, symbols=symbols)
    if raw.empty:
        return pd.DataFrame()
    df = raw.reset_index().rename(columns={"_time": "ts"})
    df["ts"] = pd.to_datetime(df["ts"], utc=True)

    # Pivot tidy _field/_value if present
    if {"_field", "_value"}.issubset(df.columns):
        df = df.pivot_table(index=["ts", "symbol", "side"], columns="_field", values="_value", aggfunc="last").reset_index()

    # Amount in USD and side sign: BUY +1, SELL -1
    amt = _derive_amount_usd(df)
    side = df.get("side")
    if side is None:
        raise ValueError("Order flow missing 'side' column")
    side_u = side.astype(str).str.upper()
    sign = side_u.map({"BUY": 1.0, "SELL": -1.0}).fillna(0.0)
    df["signed_usd"] = pd.to_numeric(amt, errors="coerce") * sign

    # Price proxy
    price = df.get("avg_price")
    if price is None:
        price = df.get("price")
    df["price"] = pd.to_numeric(price, errors="coerce")

    # Minute bucket
    df["minute"] = df["ts"].dt.floor("min")

    g = df.groupby(["minute", "symbol"], as_index=False)
    agg = g.agg({"signed_usd": "sum", "price": "last"}).rename(columns={"signed_usd": "net_flow_usd", "price": "close"})
    agg = agg.set_index(["minute", "symbol"]).sort_index()

    # Forward-fill close to compute returns if minutes missing prints
    close = agg["close"].unstack("symbol").sort_index().ffill()
    ret = close.pct_change().stack().rename("ret_1m")
    out = agg.join(ret, how="left")
    out.index = out.index.set_names(["ts", "symbol"])  # rename index level

    # Market-wide liquidation counts and change
    if include_market:
        try:
            raw_mkt = ic.fetch_force_orders(start=start, stop=stop, measurement=measurement, symbols=None)
            m = raw_mkt.reset_index()
        except Exception:
            m = df.copy()
        m["ts"] = pd.to_datetime(m.get("_time", m.get("ts")), utc=True)
        m["minute"] = m["ts"].dt.floor("min")
        mkt_cnt = m.groupby("minute").size().rename("mkt_liq_cnt").sort_index()
        mkt_chg = mkt_cnt.pct_change().rename("mkt_liq_cnt_chg")
        out = out.join(mkt_cnt, on="ts").join(mkt_chg, on="ts")

    # Leader alignment (BTC/ETH combined)
    if leader_symbols:
        leader = out.reset_index().query("symbol in @leader_symbols").groupby("ts")["net_flow_usd"].sum().rename("leader_net_flow_usd")
        out = out.join(leader, on="ts")
        leaders_sign = np.sign(out["leader_net_flow_usd"].fillna(0.0))
        sym_sign = np.sign(out["net_flow_usd"].fillna(0.0))
        out["leader_align"] = (leaders_sign * sym_sign) > 0
    return out


def run_minute_backtest(
    df: pd.DataFrame,
    threshold_usd: float = 5000.0,
    fees_bps: float = 1.0,
    hold_minutes: int = 1,
    contrarian: bool = False,
    long_liq_action: Optional[str] = None,  # 'long'/'short'/'none'
    short_liq_action: Optional[str] = None,  # 'long'/'short'/'none'
    threshold_sign: str = "both",
    use_factor2: bool = False,
    ret_abs_threshold: float = 0.008,
    ret_direction: str = "abs",  # one of: abs, up, down
    use_factor3: bool = False,
    mkt_drop_threshold: float = 0.3,
    use_factor4: bool = False,
    only_long: bool = False,
    only_short: bool = False,
    # Debug options
    debug: bool = False,
    debug_print: bool = False,
    diag_out_dir: Optional[str] = None,
    diag_symbols: Optional[Iterable[str]] = None,
) -> tuple[pd.Series, pd.DataFrame]:
    """
    Simple intraday one-period horizon backtest (updated signal logic):
      - Use database net flow: net_flow_usd = BUY − SELL
      - '+' side: use only net_flow_usd > 0 (BUY-dominant, 空单爆仓)，trigger when net_flow_usd >= |thr|
      - '-' side: use only net_flow_usd < 0 (SELL-dominant, 多单爆仓)，trigger when |net_flow_usd| >= |thr|
      - Position applies next minute (lag 1). Equal-weight across active signals.
    Returns (portfolio_return_series, weights_wide)
    """
    sig = (df["net_flow_usd"].unstack("symbol").fillna(0.0))
    thr = abs(float(threshold_usd))
    # Positive side: keep only >0 values (others set to 0), compare magnitude >= thr
    pos_mag = sig.where(sig > 0.0, 0.0)
    cond_pos = (pos_mag >= thr).astype(int)
    # Negative side: keep only <0 values, compare absolute magnitude >= thr
    neg_mag = (-sig.where(sig < 0.0, 0.0))
    cond_neg = (neg_mag >= thr).astype(int)
    # Apply side filter
    if threshold_sign == '+':
        cond_neg.iloc[:, :] = 0
    elif threshold_sign == '-':
        cond_pos.iloc[:, :] = 0

    # If explicit mapping provided, override legacy contrarian logic
    if (long_liq_action is not None) or (short_liq_action is not None):
        long_mat = pd.DataFrame(0, index=sig.index, columns=sig.columns, dtype=int)
        short_mat = pd.DataFrame(0, index=sig.index, columns=sig.columns, dtype=int)
        # '+' side → map via long_liq_action
        if long_liq_action == 'long':
            long_mat = long_mat.add(cond_pos, fill_value=0).astype(int)
        elif long_liq_action == 'short':
            short_mat = short_mat.add(cond_pos, fill_value=0).astype(int)
        # '-' side → map via short_liq_action
        if short_liq_action == 'long':
            long_mat = long_mat.add(cond_neg, fill_value=0).astype(int)
        elif short_liq_action == 'short':
            short_mat = short_mat.add(cond_neg, fill_value=0).astype(int)
    else:
        if contrarian:
            long_mat = cond_neg
            short_mat = cond_pos
        else:
            long_mat = cond_pos
            short_mat = cond_neg
    if only_long:
        short_mat[:] = 0
    if only_short:
        long_mat[:] = 0
    raw_sig = (long_mat - short_mat).astype(int)

    # Build per-symbol positions with holding window
    idx = raw_sig.index
    cols = list(raw_sig.columns)
    pos = pd.DataFrame(0, index=idx, columns=cols, dtype=float)
    if hold_minutes < 1:
        hold_minutes = 1
    # For each symbol, implement TTL holding logic
    for c in cols:
        ttl = 0
        p = 0
        for i, t in enumerate(idx):
            s = raw_sig.at[t, c]
            if s != 0:
                p = int(s)
                ttl = hold_minutes
            else:
                if ttl > 0:
                    ttl -= 1
                else:
                    p = 0
            pos.iat[i, pos.columns.get_loc(c)] = p

    # Optional filters as trade mask
    mask = pd.DataFrame(True, index=idx, columns=cols)
    f2_mask = pd.DataFrame(True, index=idx, columns=cols)
    f3_mask = pd.DataFrame(True, index=idx, columns=cols)
    f4_mask = pd.DataFrame(True, index=idx, columns=cols)
    if use_factor2 and "ret_1m" in df.columns:
        r = df["ret_1m"].unstack("symbol").reindex(index=idx, columns=cols).fillna(0.0)
        if ret_direction == "up":
            cond = r >= ret_abs_threshold
        elif ret_direction == "down":
            cond = r <= -abs(ret_abs_threshold)
        else:  # abs
            cond = r.abs() >= ret_abs_threshold
        f2_mask = cond
        mask &= cond
    if use_factor3 and "mkt_liq_cnt_chg" in df.columns:
        chg = df["mkt_liq_cnt_chg"].reindex(idx).fillna(0.0)
        sudden = (chg <= -abs(mkt_drop_threshold))
        f3w = pd.DataFrame({c: sudden.values for c in cols}, index=idx)
        f3_mask = f3w
        mask &= f3w
    if use_factor4 and "leader_align" in df.columns:
        la = df["leader_align"].unstack("symbol").reindex(index=idx, columns=cols).fillna(False)
        f4_mask = la
        mask &= la

    pos_before_mask = pos.copy()
    pos = pos.where(mask, 0)

    # Equal-weight across active positions per minute
    weights = pos.div(pos.abs().sum(axis=1).replace(0, np.nan), axis=0).fillna(0.0)

    ret = df["ret_1m"].unstack("symbol").fillna(0.0)
    w_lag = weights.shift(1).fillna(0.0)
    port_ret = (w_lag * ret).sum(axis=1)

    # Transaction costs: weight changes minute-to-minute
    turnover = w_lag.sub(w_lag.shift(1).fillna(0.0)).abs().sum(axis=1)
    costs = turnover * fees_bps / 1e4
    port_ret_after = port_ret - costs
    # Build diagnostics if requested
    if debug:
        try:
            # Prepare wide frames used for diagnostics
            ret_w = df.get("ret_1m")
            ret_w = ret_w.unstack("symbol").reindex(index=idx, columns=cols).fillna(0.0) if ret_w is not None else pd.DataFrame(0.0, index=idx, columns=cols)
            mkt_chg = df.get("mkt_liq_cnt_chg")
            la_w = df.get("leader_align")
            la_w = la_w.unstack("symbol").reindex(index=idx, columns=cols).fillna(False) if la_w is not None else pd.DataFrame(False, index=idx, columns=cols)

            # Event detection after mask
            pos_after = np.sign(pos).astype(int)
            pos_after_prev = pos_after.shift(1).fillna(0).astype(int)
            changed = pos_after.ne(pos_after_prev)

            # Flatten diagnostics (long format)
            recs = []
            for t in idx:
                for c in cols:
                    if diag_symbols is not None and c not in diag_symbols:
                        continue
                    row = {
                        'ts': t,
                        'symbol': c,
                        'net_flow_usd': float(sig.at[t, c]) if c in sig.columns else 0.0,
                        'ret_1m': float(ret_w.at[t, c]) if c in ret_w.columns else 0.0,
                        'cond_pos': int(cond_pos.at[t, c]) if c in cond_pos.columns else 0,
                        'cond_neg': int(cond_neg.at[t, c]) if c in cond_neg.columns else 0,
                        'raw_sig': int(raw_sig.at[t, c]) if c in raw_sig.columns else 0,
                        'pos_before_mask': float(pos_before_mask.at[t, c]) if c in pos_before_mask.columns else 0.0,
                        'f2_pass': bool(f2_mask.at[t, c]) if c in f2_mask.columns else True,
                        'f3_pass': bool(f3_mask.at[t, c]) if c in f3_mask.columns else True,
                        'f4_pass': bool(f4_mask.at[t, c]) if c in f4_mask.columns else True,
                        'mask_all': bool(mask.at[t, c]) if c in mask.columns else True,
                        'pos_after_mask': float(pos.at[t, c]) if c in pos.columns else 0.0,
                        'weight_lag': float(w_lag.at[t, c]) if c in w_lag.columns else 0.0,
                    }
                    # Reason when blocked
                    reasons = []
                    if not row['mask_all']:
                        if not row['f2_pass']:
                            reasons.append('f2_ret')
                        if not row['f3_pass']:
                            reasons.append('f3_mkt')
                        if not row['f4_pass']:
                            reasons.append('f4_leader')
                    row['block_reasons'] = ','.join(reasons)
                    # Event label
                    ev = None
                    if changed.at[t, c]:
                        if pos_after.at[t, c] > 0:
                            ev = 'entry_long'
                        elif pos_after.at[t, c] < 0:
                            ev = 'entry_short'
                        else:
                            ev = 'exit_flat'
                    row['event'] = ev
                    recs.append(row)
            diag = pd.DataFrame.from_records(recs)

            # Print concise event-based logs
            if debug_print:
                # Only print entries/exits and blocks
                events = diag.dropna(subset=['event'])
                for _, r in events.iterrows():
                    print(f"[intraday debug] {r['ts']} {r['symbol']} {r['event']} raw_sig={r['raw_sig']} pos_before={r['pos_before_mask']} pos_after={r['pos_after_mask']} ret={r['ret_1m']:.4f} flow={r['net_flow_usd']:.0f}")
                blocks = diag[(diag['pos_before_mask'] != 0) & (~diag['mask_all'])]
                for _, r in blocks.iterrows():
                    print(f"[intraday debug] {r['ts']} {r['symbol']} blocked by {r['block_reasons']} raw_sig={r['raw_sig']} ret={r['ret_1m']:.4f} flow={r['net_flow_usd']:.0f}")

            # Save diagnostics CSV
            if diag_out_dir:
                os.makedirs(diag_out_dir, exist_ok=True)
                thr_tag = int(thr) if float(thr).is_integer() else thr
                out_path = os.path.join(diag_out_dir, f"debug_intraday_th{thr_tag}_hm{hold_minutes}.csv")
                diag.to_csv(out_path, index=False)
        except Exception as _e:
            # Do not fail the backtest if diagnostics fail
            pass

    return port_ret_after, weights


def plot_trades_intraday(
    df: pd.DataFrame,
    weights: pd.DataFrame,
    symbol: str,
    out_path: Optional[str] = None,
    price_alpha: float = 0.9,
    marker_size: int = 80,
    tz_label: str = "",
    tz: Optional[str] = None,
):
    """
    Plot close price with entry/exit markers based on positions for a single symbol.
    - Entry long: green '^'
    - Entry short: red 'v'
    - Exit to flat: black 'x'
    """
    import matplotlib.pyplot as plt

    close = df["close"].unstack("symbol")[symbol]
    w = weights[symbol]
    # Convert indices for plotting if tz provided
    try:
        if tz:
            if getattr(close.index, 'tz', None) is None:
                close.index = close.index.tz_localize('UTC')
            close.index = close.index.tz_convert(tz)
            if getattr(w.index, 'tz', None) is None:
                w.index = w.index.tz_localize('UTC')
            w.index = w.index.tz_convert(tz)
    except Exception:
        pass
    pos = np.sign(w).fillna(0.0)
    changes = pos.ne(pos.shift(1).fillna(0.0))
    long_in = changes & (pos > 0)
    short_in = changes & (pos < 0)
    exit_flat = changes & (pos == 0)

    fig, ax = plt.subplots(figsize=(12, 5))
    ax.plot(close.index, close.values, color="b", alpha=price_alpha, label=f"{symbol} close")
    ax.scatter(close.index[long_in], close[long_in], marker='^', s=marker_size, color='g', edgecolors='k', linewidths=0.5, label='Long entry')
    ax.scatter(close.index[short_in], close[short_in], marker='v', s=marker_size, color='r', edgecolors='k', linewidths=0.5, label='Short entry')
    ax.scatter(close.index[exit_flat], close[exit_flat], marker='x', s=marker_size*0.6, color='k', linewidths=1.0, label='Exit')
    suffix = f" [{tz_label}]" if tz_label else ""
    ax.set_title(f"{symbol} trades (1m){suffix}")
    ax.legend()
    fig.tight_layout()
    if out_path:
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        fig.savefig(out_path)
    return fig
