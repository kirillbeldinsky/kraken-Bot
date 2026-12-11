#!/usr/bin/env python3
"""
Walk-Forward_v7_5_1_prop_run.py
Walk-Forward Optimization & Validation script strictly synchronized with bot_v7_5_1_prop.py.

Key mechanics replicated from bot_v7_5_1_prop.py:
- Closed-bar indicator evaluation (no lookahead bias) + next-bar execution
- Adaptive Take Profit: tp_dist = min(entry * TAKE_PROFIT_PCT, sl_dist * TP_SL_MULT)
- Breakeven+ activation at 1.0 * initial_sl_dist (BE_TRIGGER_RATIO = 1.0) with dynamic fee buffer:
  be_offset = max(entry * (FEE_MAKER + FEE_TAKER + 0.0002), min(entry * BE_FEE_BUFFER_PCT, tp_dist * 0.55))
- Asymmetric SL ATR multipliers: (ATR_MULTIPLIER + 0.15) for LONG, (ATR_MULTIPLIER + 0.25) for SHORT
- Risk sizing with profit-lock downshift (0.6% -> 0.5% after +7.5% profit) & MAX_LEVERAGE = 1.90
- MTF 1H trend filter (closed 1H bars via .shift(1) to prevent lookahead bias)
- 15m trend filter, 24h range edge filter (RANGE_24H_EDGE_PCT = 0.18), EOD no-entry window (22:30-00:15 UTC)
- Anti-impulse & BB expansion filter (BB_EXPANSION_MAX = 1.35, IMPULSE_BAR_ATR_MAX = 2.2)
- Cooldowns (4h after stop/loss, 2h after TP) & cross-day stop circuit breaker (2 stops -> 12h pause)
- Prop-firm equity drawdown guards (Safe Daily DD 2.2% / Max 3.0%, Safe Total DD 4.1% / Max 5.0%, Consistency Cap 3.75%)
"""

import os
import time
import requests
import numpy as np
import pandas as pd

# --- DATA & PATH CONFIG ---
CSV_PATH = "candles_30d.csv"
OKX_INST_ID = "BTC-USDT-SWAP"
TIMEFRAME = 15

# --- STRATEGY & RISK PARAMETERS (synced with bot_v7_5_1_prop.py) ---
PROP_START_BALANCE = 5000.0
RISK_PCT = 0.006                    # 0.6% base risk
RISK_PCT_PROFIT_LOCK = 0.005        # 0.5% risk after +7.5% profit
MAX_LEVERAGE = 1.90                 # cap notional <= 1.90x balance

BB_PERIOD = 20
BB_STD = 2.2
VWAP_PERIOD = 20
ATR_PERIOD = 14
ATR_MULTIPLIER = 1.8

TAKE_PROFIT_PCT = 0.015             # +1.5% TP ceiling
TP_SL_MULT = 2.0                    # adaptive TP = min(1.5%, 2.0 * sl_dist)
BE_TRIGGER_RATIO = 1.0              # move SL to BE+ at 1.0 * sl_dist
BE_FEE_BUFFER_PCT = 0.00175         # +0.175% target fee buffer for BE

# --- EXECUTION & FEES ---
FEE_MAKER = 0.0002                  # 0.02% Maker
FEE_TAKER = 0.00055                 # 0.055% Taker
SL_SLIPPAGE_BUFFER = 0.0010         # 0.10% slippage buffer
LIMIT_TTL_BARS = 1                  # 5-min / 1-bar window for limit entry fill

# --- FILTERS & CIRCUIT BREAKERS ---
MIN_ATR_PCT = 0.00045
TREND_FILTER = True
RANGE_24H_EDGE_PCT = 0.18
EOD_NO_NEW_START_MIN = 22 * 60 + 30  # 22:30 UTC
EOD_NO_NEW_END_MIN = 15              # 00:15 UTC

COOLDOWN_BARS = 16                  # 4 hours (16 * 15m)
TP_COOLDOWN_BARS = 8                # 2 hours (8 * 15m)
MAX_TRADES_PER_DAY = 3

MAX_CONSECUTIVE_STOPS = 2
MAX_CROSS_DAY_STOPS = 2
CROSS_DAY_CB_BARS = 48              # 12 hours (48 * 15m)

PROP_MAX_DAILY_LOSS_PCT = 0.03
PROP_SAFE_DAILY_STOP_PCT = 0.022
PROP_MAX_TOTAL_LOSS_PCT = 0.05
PROP_SAFE_TOTAL_STOP_PCT = 0.041
PROP_CONSISTENCY_DAY_CAP_PCT = 0.0375

BB_EXPANSION_MAX = 1.35
IMPULSE_BAR_ATR_MAX = 2.2
VWAP_BAND_CAP = 0.45


def fetch_okx_history_30d(inst_id: str = OKX_INST_ID, target_bars: int = 2880) -> pd.DataFrame:
    """Downloads up to 2880 15m candles (~30 days) from OKX public API."""
    all_rows = []
    after_ts = None
    url = f"https://www.okx.com/api/v5/market/history-candles?instId={inst_id}&bar=15m&limit=300"

    while len(all_rows) < target_bars:
        req_url = url if after_ts is None else f"{url}&after={after_ts}"
        r = requests.get(req_url, timeout=15)
        r.raise_for_status()
        payload = r.json()
        rows = payload.get("data", []) if isinstance(payload, dict) else []
        if not rows:
            break
        all_rows.extend(rows)
        after_ts = rows[-1][0]
        time.sleep(0.15)

    if not all_rows:
        raise RuntimeError("Failed to fetch historical candles from OKX.")

    all_rows = list(reversed(all_rows))[-target_bars:]
    df = pd.DataFrame({
        "time": pd.to_datetime([int(c[0]) for c in all_rows], unit="ms", utc=True),
        "open": [float(c[1]) for c in all_rows],
        "high": [float(c[2]) for c in all_rows],
        "low": [float(c[3]) for c in all_rows],
        "close": [float(c[4]) for c in all_rows],
        "volume": [float(c[5]) for c in all_rows],
    })
    return df.drop_duplicates(subset=["time"]).sort_values("time").reset_index(drop=True)


def load_candles_df(csv_path: str = CSV_PATH) -> pd.DataFrame:
    """Loads candles from local CSV (auto-detecting timestamp column) or fetches from OKX."""
    if os.path.exists(csv_path):
        df = pd.read_csv(csv_path)
        time_col = next(
            (c for c in ["time", "timestamp", "open_time", "datetime", "date"] if c in df.columns),
            None,
        )
        if time_col is None:
            raise KeyError(f"No timestamp column found in {csv_path}. Available: {list(df.columns)}")
        if pd.api.types.is_numeric_dtype(df[time_col]):
            unit = "ms" if df[time_col].iloc[0] > 1e11 else "s"
            df["dt"] = pd.to_datetime(df[time_col], unit=unit, utc=True)
        else:
            df["dt"] = pd.to_datetime(df[time_col], utc=True)
    else:
        print(f"[INFO] {csv_path} not found — fetching 30 days of 15m candles from OKX...")
        df = fetch_okx_history_30d()
        df["dt"] = df["time"]
        df.to_csv(csv_path, index=False)
        print(f"[INFO] Saved {len(df)} candles to {csv_path}")

    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["dt", "open", "high", "low", "close", "volume"]).copy()
    df = df[(df["close"] > 0) & (df["high"] >= df["low"])].sort_values("dt").reset_index(drop=True)
    return df


def prepare_indicators(df: pd.DataFrame, bb_std: float = BB_STD, use_mtf_1h: bool = True) -> pd.DataFrame:
    """Computes all bot_v7_5_1_prop indicators using causal rolling windows (zero lookahead bias)."""
    out = df.copy()

    # Bollinger Bands (ddof=0 matches get_bb in bot_v7_5_1_prop.py)
    out["ma20"] = out["close"].rolling(BB_PERIOD).mean()
    out["std20"] = out["close"].rolling(BB_PERIOD).std(ddof=0)
    out["upper"] = out["ma20"] + bb_std * out["std20"]
    out["lower"] = out["ma20"] - bb_std * out["std20"]
    out["sma50"] = out["close"].rolling(50).mean()

    # Volume SMA20
    out["avg_vol"] = out["volume"].rolling(20).mean()

    # ATR 14 (SMA of True Range, matching get_atr in bot_v7_5_1_prop.py)
    prev_close = out["close"].shift(1)
    tr = pd.concat([
        out["high"] - out["low"],
        (out["high"] - prev_close).abs(),
        (out["low"] - prev_close).abs(),
    ], axis=1).max(axis=1)
    out["atr"] = tr.rolling(ATR_PERIOD).mean()

    # Rolling VWAP (20 bars, matching get_vwap)
    tp = (out["high"] + out["low"] + out["close"]) / 3.0
    pv = tp * out["volume"]
    out["vwap"] = pv.rolling(VWAP_PERIOD).sum() / out["volume"].rolling(VWAP_PERIOD).sum().replace(0, np.nan)

    # 15m Trend (get_trend)
    out["trend_15m"] = "range"
    out.loc[out["ma20"] < out["sma50"] * 0.997, "trend_15m"] = "down"
    out.loc[out["ma20"] > out["sma50"] * 1.003, "trend_15m"] = "up"

    # Volatility expansion / impulse check (is_volatility_expanding)
    bb_width = 2.0 * bb_std * out["std20"]
    avg_width_prev9 = bb_width.shift(1).rolling(9).mean()
    bar_range = out["high"] - out["low"]
    out["vol_exp"] = (bar_range > out["atr"] * IMPULSE_BAR_ATR_MAX) | (
        (avg_width_prev9 > 0) & ((bb_width / avg_width_prev9) > BB_EXPANSION_MAX)
    )

    # 24h High / Low position (get_24h_range_metrics, 96 bars)
    out["high_24h"] = out["high"].rolling(96, min_periods=20).max()
    out["low_24h"] = out["low"].rolling(96, min_periods=20).min()
    rng_24h = (out["high_24h"] - out["low_24h"]).replace(0, np.nan)
    out["pos_24h"] = ((out["close"] - out["low_24h"]) / rng_24h).fillna(0.5)

    # Causal 1H MTF trend (.shift(1) ensures only fully closed 1H candles are visible)
    if use_mtf_1h:
        df_1h = (
            out.set_index("dt")["close"]
            .resample("1h", label="left", closed="left")
            .last()
            .dropna()
            .to_frame("close_1h")
        )
        df_1h["sma20_1h"] = df_1h["close_1h"].rolling(20).mean()
        df_1h["sma50_1h"] = df_1h["close_1h"].rolling(50).mean()
        df_1h["trend_1h"] = "range"
        df_1h.loc[df_1h["sma20_1h"] < df_1h["sma50_1h"] * 0.997, "trend_1h"] = "down"
        df_1h.loc[df_1h["sma20_1h"] > df_1h["sma50_1h"] * 1.003, "trend_1h"] = "up"
        df_1h["trend_1h_closed"] = df_1h["trend_1h"].shift(1).fillna("range")

        out["hour_bucket"] = out["dt"].dt.floor("1h")
        out = out.merge(
            df_1h[["trend_1h_closed"]],
            left_on="hour_bucket",
            right_index=True,
            how="left",
        )
        out["trend_1h"] = out["trend_1h_closed"].fillna("range")
        out.drop(columns=["hour_bucket", "trend_1h_closed"], inplace=True)
    else:
        out["trend_1h"] = "range"

    return out


def simulate_window(
    df_win: pd.DataFrame,
    start_balance: float = PROP_START_BALANCE,
    atr_mult: float = ATR_MULTIPLIER,
    tp_sl_mult: float = TP_SL_MULT,
    be_trigger_ratio: float = BE_TRIGGER_RATIO,
    carry_pos: dict | None = None,
) -> tuple[dict, dict | None]:
    """Simulates a window with exact bot_v7_5_1_prop.py entry, BE+, adaptive TP, and prop guards."""
    balance = float(start_balance)
    day_start_balance = float(start_balance)
    cur_day = None

    daily_trades = 0
    daily_pnl = 0.0
    daily_stop_streak = 0
    consecutive_stops = 0

    last_stop_idx = -9999
    last_tp_idx = -9999

    trades = 0
    wins = 0
    be_exits = 0
    total_fees = 0.0
    missed_limits = 0
    blocked_1h = 0

    max_daily_dd_pct = 0.0
    max_total_dd_pct = 0.0
    prop_breached = False
    breach_reason = ""

    pos = carry_pos.copy() if carry_pos else None
    pending = None

    for i in range(1, len(df_win)):
        row = df_win.iloc[i]
        prev = df_win.iloc[i - 1]
        bar_day = row["dt"].strftime("%Y-%m-%d")

        if cur_day != bar_day:
            cur_day = bar_day
            day_start_balance = balance
            daily_trades = 0
            daily_pnl = 0.0
            daily_stop_streak = 0

        # 1. Pending limit order fill check on bar i
        if pending is not None and pos is None:
            lim_px = pending["limit_px"]
            filled = (
                (pending["side"] == "buy" and row["low"] <= lim_px)
                or (pending["side"] == "sell" and row["high"] >= lim_px)
            )
            if filled:
                entry_fee = lim_px * pending["qty"] * FEE_MAKER
                total_fees += entry_fee
                pos = {
                    "side": pending["side"],
                    "branch": pending["branch"],
                    "entry": lim_px,
                    "qty": pending["qty"],
                    "sl": pending["sl"],
                    "tp": pending["tp"],
                    "initial_sl_dist": pending["initial_sl_dist"],
                    "be_moved": False,
                    "entry_fee": entry_fee,
                }
                daily_trades += 1
            else:
                missed_limits += 1
            pending = None

        # 2. Manage open position (Prop DD guards, Consistency Cap, Breakeven+, SL/TP)
        if pos is not None:
            qty = pos["qty"]
            entry = pos["entry"]
            tp = pos["tp"]
            init_sl_dist = pos["initial_sl_dist"]
            tp_dist = abs(tp - entry)

            # Worst intrabar equity check
            if pos["side"] == "buy":
                worst_px = min(row["low"], pos["sl"]) if row["low"] <= pos["sl"] else row["low"]
                best_px = row["high"]
                worst_upnl = (worst_px - entry) * qty
                best_upnl = (best_px - entry) * qty
            else:
                worst_px = max(row["high"], pos["sl"]) if row["high"] >= pos["sl"] else row["high"]
                best_px = row["low"]
                worst_upnl = (entry - worst_px) * qty
                best_upnl = (entry - best_px) * qty

            worst_eq = balance + worst_upnl
            d_dd = (day_start_balance - worst_eq) / day_start_balance if day_start_balance > 0 else 0.0
            t_dd = (PROP_START_BALANCE - worst_eq) / PROP_START_BALANCE
            max_daily_dd_pct = max(max_daily_dd_pct, d_dd * 100.0)
            max_total_dd_pct = max(max_total_dd_pct, t_dd * 100.0)

            if d_dd >= PROP_MAX_DAILY_LOSS_PCT:
                prop_breached = True
                breach_reason = f"DAILY_DD({d_dd*100:.2f}%)"
            if t_dd >= PROP_MAX_TOTAL_LOSS_PCT:
                prop_breached = True
                breach_reason = f"TOTAL_DD({t_dd*100:.2f}%)"

            closed = False
            exit_px = 0.0
            close_reason = ""
            exit_fee_rate = FEE_TAKER

            # Check safe DD guard or Consistency Day Cap intrabar
            day_profit_pct = (daily_pnl + best_upnl) / day_start_balance if day_start_balance > 0 else 0.0
            if d_dd >= PROP_SAFE_DAILY_STOP_PCT or t_dd >= PROP_SAFE_TOTAL_STOP_PCT:
                closed = True
                exit_px = worst_px
                close_reason = "PROP_DD_GUARD"
            elif day_profit_pct >= PROP_CONSISTENCY_DAY_CAP_PCT:
                closed = True
                target_upnl = day_start_balance * PROP_CONSISTENCY_DAY_CAP_PCT - daily_pnl
                exit_px = entry + (target_upnl / qty) if pos["side"] == "buy" else entry - (target_upnl / qty)
                close_reason = "CONSISTENCY_CAP"

            # Check initial SL first (conservative intrabar ordering before BE activation)
            if not closed and not pos["be_moved"]:
                if pos["side"] == "buy" and row["low"] <= pos["sl"]:
                    closed = True
                    exit_px = pos["sl"] * (1.0 - SL_SLIPPAGE_BUFFER)
                    close_reason = "SL"
                elif pos["side"] == "sell" and row["high"] >= pos["sl"]:
                    closed = True
                    exit_px = pos["sl"] * (1.0 + SL_SLIPPAGE_BUFFER)
                    close_reason = "SL"

            # Activate Breakeven+ if favorable excursion >= be_trigger_ratio * initial_sl_dist
            if not closed and not pos["be_moved"] and init_sl_dist > 0 and tp_dist > 0:
                min_fee_offset = entry * (FEE_MAKER + FEE_TAKER + 0.0002)
                target_offset = entry * BE_FEE_BUFFER_PCT
                be_offset = max(min_fee_offset, min(target_offset, tp_dist * 0.55))

                if pos["side"] == "buy":
                    if (row["high"] - entry) >= init_sl_dist * be_trigger_ratio:
                        be_px = round(entry + be_offset, 2)
                        if be_px > pos["sl"]:
                            pos["sl"] = be_px
                            pos["be_moved"] = True
                else:
                    if (entry - row["low"]) >= init_sl_dist * be_trigger_ratio:
                        be_px = round(entry - be_offset, 2)
                        if be_px < pos["sl"]:
                            pos["sl"] = be_px
                            pos["be_moved"] = True

            # Check TP or moved BE stop
            if not closed:
                if pos["side"] == "buy":
                    if row["high"] >= tp:
                        closed = True
                        exit_px = tp
                        close_reason = "TP"
                        exit_fee_rate = FEE_MAKER
                    elif pos["be_moved"] and row["close"] <= pos["sl"]:
                        closed = True
                        exit_px = pos["sl"]
                        close_reason = "BE"
                else:
                    if row["low"] <= tp:
                        closed = True
                        exit_px = tp
                        close_reason = "TP"
                        exit_fee_rate = FEE_MAKER
                    elif pos["be_moved"] and row["close"] >= pos["sl"]:
                        closed = True
                        exit_px = pos["sl"]
                        close_reason = "BE"

            if closed:
                gross = (exit_px - entry) * qty if pos["side"] == "buy" else (entry - exit_px) * qty
                exit_fee = exit_px * qty * exit_fee_rate
                total_fees += exit_fee
                net_pnl = gross - pos["entry_fee"] - exit_fee

                balance += net_pnl
                daily_pnl += net_pnl
                trades += 1
                if close_reason == "BE":
                    be_exits += 1

                if net_pnl > 0:
                    wins += 1

                is_stop = (close_reason == "SL") or (net_pnl < 0)
                if is_stop:
                    last_stop_idx = i
                    daily_stop_streak += 1
                    consecutive_stops += 1
                else:
                    last_tp_idx = i
                    daily_stop_streak = 0
                    consecutive_stops = 0

                pos = None
                if prop_breached:
                    break
            else:
                continue

        if prop_breached:
            break

        # 3. Evaluate new signal on closed bar i - 1 (evaluate_entry_signal)
        if consecutive_stops >= MAX_CROSS_DAY_STOPS or daily_stop_streak >= MAX_CONSECUTIVE_STOPS:
            if (i - last_stop_idx) < CROSS_DAY_CB_BARS:
                continue
            consecutive_stops = 0
            daily_stop_streak = 0

        realized_day_dd = (day_start_balance - balance) / day_start_balance if day_start_balance > 0 else 0.0
        realized_tot_dd = (PROP_START_BALANCE - balance) / PROP_START_BALANCE
        if realized_day_dd >= (PROP_SAFE_DAILY_STOP_PCT - RISK_PCT) or realized_tot_dd >= (PROP_SAFE_TOTAL_STOP_PCT - RISK_PCT):
            continue

        if daily_pnl >= day_start_balance * (PROP_CONSISTENCY_DAY_CAP_PCT * 0.85):
            continue

        if daily_trades >= MAX_TRADES_PER_DAY:
            continue

        cur_min = row["dt"].hour * 60 + row["dt"].minute
        if cur_min >= EOD_NO_NEW_START_MIN or cur_min < EOD_NO_NEW_END_MIN:
            continue

        if (i - last_stop_idx) < COOLDOWN_BARS:
            continue

        if (i - last_tp_idx) < TP_COOLDOWN_BARS:
            continue

        if pd.isna(prev["sma50"]) or pd.isna(prev["atr"]) or pd.isna(prev["vwap"]):
            continue

        prev_close = float(prev["close"])
        prev_open = float(prev["open"])
        last_vol = float(prev["volume"])
        avg_vol = float(prev["avg_vol"])
        atr = float(prev["atr"])

        if atr <= 0 or (atr / prev_close) < MIN_ATR_PCT:
            continue
        if last_vol < avg_vol * 0.55:
            continue

        ma20 = float(prev["ma20"])
        upper = float(prev["upper"])
        lower = float(prev["lower"])
        vwap = float(prev["vwap"])
        trend = prev["trend_15m"]
        trend_1h = prev["trend_1h"]
        vol_exp = bool(prev["vol_exp"])
        pos_24h = float(prev["pos_24h"])

        bullish_bar = prev_close > prev_open
        bearish_bar = prev_close < prev_open

        bb_long = (prev_close <= lower) and bullish_bar and not (trend == "range" and prev_close < lower * 0.996)
        bb_short = (prev_close >= upper) and bearish_bar and not (trend == "range" and prev_close > upper * 1.004)

        vwap_long = (
            (trend == "up")
            and (prev_close > vwap)
            and bullish_bar
            and (last_vol > avg_vol)
            and (prev_close <= ma20 + (upper - ma20) * VWAP_BAND_CAP)
        )
        vwap_short = (
            (trend == "down")
            and (prev_close < vwap)
            and bearish_bar
            and (last_vol > avg_vol)
            and (prev_close >= ma20 - (ma20 - lower) * VWAP_BAND_CAP)
        )

        long_sig = (bb_long and not vol_exp) or vwap_long
        short_sig = (bb_short and not vol_exp) or vwap_short

        if long_sig and trend_1h == "down":
            blocked_1h += 1
            long_sig = False
        if short_sig and trend_1h == "up":
            blocked_1h += 1
            short_sig = False

        if TREND_FILTER and trend == "up" and short_sig:
            short_sig = False
        if TREND_FILTER and trend == "down" and long_sig:
            long_sig = False

        if short_sig and pos_24h <= RANGE_24H_EDGE_PCT:
            short_sig = False
        if long_sig and pos_24h >= (1.0 - RANGE_24H_EDGE_PCT):
            long_sig = False

        if not long_sig and not short_sig:
            continue

        side = "buy" if long_sig else "sell"
        branch = ("vwap_long" if vwap_long else "bb_long") if side == "buy" else ("vwap_short" if vwap_short else "bb_short")
        entry_px = round(float(row["open"]), 2)

        if side == "buy":
            sl_dist = atr * (atr_mult + 0.15)
            sl_px = round(entry_px - sl_dist, 2)
            tp_dist = min(entry_px * TAKE_PROFIT_PCT, sl_dist * tp_sl_mult)
            tp_px = round(entry_px + tp_dist, 2)
        else:
            sl_dist = atr * (atr_mult + 0.25)
            sl_px = round(entry_px + sl_dist, 2)
            tp_dist = min(entry_px * TAKE_PROFIT_PCT, sl_dist * tp_sl_mult)
            tp_px = round(entry_px - tp_dist, 2)

        profit_pct = (balance - PROP_START_BALANCE) / PROP_START_BALANCE
        cur_risk_pct = RISK_PCT_PROFIT_LOCK if profit_pct >= 0.075 else RISK_PCT
        risk_usd = balance * cur_risk_pct
        eff_sl_dist = sl_dist + entry_px * (FEE_MAKER + FEE_TAKER + SL_SLIPPAGE_BUFFER)

        qty_by_risk = risk_usd / eff_sl_dist
        qty_by_lev = (balance * MAX_LEVERAGE) / entry_px
        qty = round(min(qty_by_risk, qty_by_lev), 3)
        if qty <= 0:
            continue

        pending = {
            "side": side,
            "branch": branch,
            "limit_px": entry_px,
            "qty": qty,
            "sl": sl_px,
            "tp": tp_px,
            "initial_sl_dist": round(sl_dist, 2),
        }

    ret_pct = (balance - start_balance) / start_balance * 100.0
    win_rate = (wins / trades * 100.0) if trades > 0 else 0.0
    status = f"FAIL ({breach_reason})" if prop_breached else "PASS"

    summary = {
        "end_bal": balance,
        "ret_pct": ret_pct,
        "day_dd_pct": max_daily_dd_pct,
        "tot_dd_pct": max_total_dd_pct,
        "trades": trades,
        "wins": wins,
        "be_exits": be_exits,
        "wr_pct": win_rate,
        "fees_usd": total_fees,
        "missed_lim": missed_limits,
        "blk_1h": blocked_1h,
        "status": status,
    }
    return summary, pos


def run_walk_forward(
    df_raw: pd.DataFrame,
    train_bars: int = 960,
    test_bars: int = 480,
    use_mtf_1h: bool = True,
) -> pd.DataFrame:
    """Runs rolling Walk-Forward Optimization & Out-of-Sample validation for bot_v7_5_1_prop."""
    df = prepare_indicators(df_raw, bb_std=BB_STD, use_mtf_1h=use_mtf_1h)
    print(f"\n==================== WALK-FORWARD: bot_v7_5_1_prop (MTF 1H={use_mtf_1h}) ====================")
    print(f"Candles: {len(df)} | Range: {df['dt'].iloc[0]} -> {df['dt'].iloc[-1]}")
    print(f"Start Balance: ${PROP_START_BALANCE:.2f} | Base Risk: {RISK_PCT*100:.2f}% | Max Lev: {MAX_LEVERAGE}x")

    # Parameter grid around v7.5.1 defaults (atr_mult, tp_sl_mult)
    grid = [
        (1.6, 2.0),
        (1.8, 2.0),
        (2.0, 2.0),
        (1.8, 2.2),
    ]

    oos_balance = PROP_START_BALANCE
    carry_pos = None
    rows = []

    header = (
        f"{'Win':<4} | {'OOS Period (UTC)':<23} | {'ATR_m':<5} | {'TPxSL':<5} | "
        f"{'Train%':>7} | {'OOS%':>7} | {'DayDD%':>6} | {'TotDD%':>6} | "
        f"{'Trd':>4} | {'BE':>3} | {'WR%':>5} | {'Balance $':>10} | {'Status'}"
    )
    print(header)
    print("-" * len(header))

    start = 0
    win_idx = 0
    while start + train_bars + test_bars <= len(df):
        win_idx += 1
        train_df = df.iloc[start : start + train_bars].reset_index(drop=True)
        test_df = df.iloc[start + train_bars : start + train_bars + test_bars].reset_index(drop=True)

        best_cfg = (ATR_MULTIPLIER, TP_SL_MULT)
        best_score = -9999.0
        best_train_ret = 0.0

        for atr_m, tpsl_m in grid:
            tr_res, _ = simulate_window(
                train_df,
                start_balance=PROP_START_BALANCE,
                atr_mult=atr_m,
                tp_sl_mult=tpsl_m,
            )
            score = tr_res["ret_pct"] if tr_res["status"] == "PASS" else (-500.0 + tr_res["ret_pct"])
            if score > best_score:
                best_score = score
                best_cfg = (atr_m, tpsl_m)
                best_train_ret = tr_res["ret_pct"]

        oos_res, carry_pos = simulate_window(
            test_df,
            start_balance=oos_balance,
            atr_mult=best_cfg[0],
            tp_sl_mult=best_cfg[1],
            carry_pos=carry_pos,
        )
        oos_balance = oos_res["end_bal"]
        period_str = f"{test_df['dt'].iloc[0].strftime('%m-%d %H:%M')}..{test_df['dt'].iloc[-1].strftime('%m-%d %H:%M')}"

        print(
            f"{win_idx:<4} | {period_str:<23} | {best_cfg[0]:<5.1f} | {best_cfg[1]:<5.1f} | "
            f"{best_train_ret:>+6.2f}% | {oos_res['ret_pct']:>+6.2f}% | "
            f"{oos_res['day_dd_pct']:>5.2f}% | {oos_res['tot_dd_pct']:>5.2f}% | "
            f"{oos_res['trades']:>4} | {oos_res['be_exits']:>3} | {oos_res['wr_pct']:>4.1f}% | "
            f"${oos_balance:>9.2f} | {oos_res['status']}"
        )

        rows.append({
            "window": win_idx,
            "period": period_str,
            "atr_mult": best_cfg[0],
            "tp_sl_mult": best_cfg[1],
            "train_ret_pct": round(best_train_ret, 2),
            "oos_ret_pct": round(oos_res["ret_pct"], 2),
            "day_dd_pct": round(oos_res["day_dd_pct"], 2),
            "tot_dd_pct": round(oos_res["tot_dd_pct"], 2),
            "trades": oos_res["trades"],
            "be_exits": oos_res["be_exits"],
            "wr_pct": round(oos_res["wr_pct"], 1),
            "end_bal": round(oos_balance, 2),
            "status": oos_res["status"],
        })
        start += test_bars

    net_tot_pct = (oos_balance - PROP_START_BALANCE) / PROP_START_BALANCE * 100.0
    print("-" * len(header))
    print(f"FINAL OOS SUMMARY: ${PROP_START_BALANCE:.2f} -> ${oos_balance:.2f} ({net_tot_pct:+.2f}%)\n")
    return pd.DataFrame(rows)


if __name__ == "__main__":
    candles = load_candles_df(CSV_PATH)
    # 1. Fixed baseline run with exact v7.5.1 defaults
    df_ind = prepare_indicators(candles, bb_std=BB_STD, use_mtf_1h=True)
    fixed_res, _ = simulate_window(df_ind, start_balance=PROP_START_BALANCE)
    print(
        f"[FIXED v7.5.1 FULL-PERIOD CHECK] End Bal: ${fixed_res['end_bal']:.2f} ({fixed_res['ret_pct']:+.2f}%) | "
        f"Trades: {fixed_res['trades']} (BE: {fixed_res['be_exits']}) | WR: {fixed_res['wr_pct']:.1f}% | "
        f"Max DayDD: {fixed_res['day_dd_pct']:.2f}% | Max TotDD: {fixed_res['tot_dd_pct']:.2f}% | Status: {fixed_res['status']}"
    )

    # 2. Rolling Walk-Forward Optimization & OOS Validation
    wf_df = run_walk_forward(candles, train_bars=960, test_bars=480, use_mtf_1h=True)
    wf_df.to_json("walk_forward_v7_5_1_results.json", orient="records", indent=2)
