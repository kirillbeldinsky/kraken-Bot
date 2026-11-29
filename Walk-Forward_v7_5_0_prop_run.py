import os
import time
import numpy as np
import pandas as pd
import requests

CSV_FILE = "candles_30d.csv"
OKX_INST_ID = "BTC-USDT-SWAP"
BINANCE_SYMBOL = "BTCUSDT"
TIMEFRAME = 15

# Параметры проп-челленджа HyroTrader One-Step
START_BALANCE = 10000.0
PROP_TARGET_PCT = 0.10          # +10.0% цель
PROP_DAILY_DD_LIMIT = 0.04      # 4.0% дневной лимит
PROP_MAX_DD_LIMIT = 0.08        # 8.0% общий лимит
BOT_DAILY_DD_GUARD = 0.025      # 2.5% внутренний стоп по дневному эквити
BOT_MAX_DD_GUARD = 0.065        # 6.5% внутренний стоп по общему эквити

# Параметры стратегии v7.5.0-PROP
BB_PERIOD = 20
BB_STD = 2.2
ATR_PERIOD = 14
ATR_MULTIPLIER = 1.8
TAKE_PROFIT_PCT = 0.015
RISK_PCT = 0.013
MAX_LEVERAGE = 2.5
MIN_ATR_PCT = 0.00045

# Комиссии деривативных бирж HyroTrader (OKX / Bybit USDT-Perp)
FEE_MAKER = 0.0002              # 0.02% Maker (лимитный вход и TP)
FEE_TAKER = 0.00055             # 0.055% Taker (рыночный SL)

COOLDOWN_BARS = 16              # 4 часа
MAX_TRADES_PER_DAY = 3
MAX_CONSECUTIVE_STOPS = 2
MAX_CROSS_DAY_STOPS = 3
CROSS_DAY_CB_BARS = 48

BB_EXPANSION_MAX = 1.35
IMPULSE_BAR_ATR_MAX = 2.2


def _parse_timestamps(raw_series: pd.Series) -> pd.Series:
    numeric = pd.to_numeric(raw_series, errors="coerce")
    non_null = raw_series.dropna()
    if len(non_null) > 0 and numeric.notna().sum() == len(non_null):
        med = float(numeric.dropna().abs().median())
        unit = "ms" if med >= 1e11 else "s"
        return pd.to_datetime(numeric, unit=unit, utc=True, errors="coerce")
    return pd.to_datetime(raw_series.astype(str).str.strip(), utc=True, errors="coerce")


def _fetch_candles(limit_bars: int = 2880) -> pd.DataFrame:
    """Загружает исторические 15m свечи с OKX (или Binance/Kraken в качестве резерва)."""
    rows = []
    after_ms = None
    try:
        while len(rows) < limit_bars:
            params = {"instId": OKX_INST_ID, "bar": "15m", "limit": "300"}
            if after_ms is not None:
                params["after"] = str(after_ms)
            r = requests.get("https://www.okx.com/api/v5/market/history-candles", params=params, timeout=15)
            r.raise_for_status()
            batch = r.json().get("data", [])
            if not batch:
                break
            rows.extend(batch)
            after_ms = int(batch[-1][0])
            time.sleep(0.12)
        if len(rows) >= 300:
            rows = list(reversed(rows))[-limit_bars:]
            return pd.DataFrame({
                "time": [int(c[0]) // 1000 for c in rows],
                "open": [float(c[1]) for c in rows],
                "high": [float(c[2]) for c in rows],
                "low": [float(c[3]) for c in rows],
                "close": [float(c[4]) for c in rows],
                "volume": [float(c[5]) for c in rows],
            })
    except Exception as exc:
        print(f"[INFO] OKX history fallback: {exc}", flush=True)

    end_ms = int(time.time() * 1000)
    for url in ("https://api.binance.us/api/v3/klines", "https://api.binance.com/api/v3/klines"):
        b_rows = []
        cur_end = end_ms
        try:
            while len(b_rows) < limit_bars:
                batch_size = min(1000, limit_bars - len(b_rows))
                resp = requests.get(
                    url,
                    params={"symbol": BINANCE_SYMBOL, "interval": "15m", "limit": batch_size, "endTime": cur_end},
                    timeout=15,
                )
                resp.raise_for_status()
                batch = resp.json()
                if not isinstance(batch, list) or not batch:
                    break
                b_rows = batch + b_rows
                cur_end = int(batch[0][0]) - 1
                time.sleep(0.1)
            if len(b_rows) >= 200:
                sliced = b_rows[-limit_bars:]
                return pd.DataFrame({
                    "time": [int(r[0]) // 1000 for r in sliced],
                    "open": [float(r[1]) for r in sliced],
                    "high": [float(r[2]) for r in sliced],
                    "low": [float(r[3]) for r in sliced],
                    "close": [float(r[4]) for r in sliced],
                    "volume": [float(r[5]) for r in sliced],
                })
        except Exception as exc:
            print(f"[INFO] {url} unavailable: {exc}", flush=True)

    resp = requests.get("https://api.kraken.com/0/public/OHLC?pair=XXBTZUSD&interval=15", timeout=15)
    resp.raise_for_status()
    result = resp.json().get("result", {})
    pair_key = next((k for k in result.keys() if k != "last"), None)
    ohlc = result[pair_key][-720:]
    return pd.DataFrame({
        "time": [int(c[0]) for c in ohlc],
        "open": [float(c[1]) for c in ohlc],
        "high": [float(c[2]) for c in ohlc],
        "low": [float(c[3]) for c in ohlc],
        "close": [float(c[4]) for c in ohlc],
        "volume": [float(c[6]) for c in ohlc],
    })


def load_candles(csv_path: str = CSV_FILE) -> pd.DataFrame:
    if os.path.exists(csv_path):
        df = pd.read_csv(csv_path)
    else:
        df = _fetch_candles(limit_bars=2880)
        df.to_csv(csv_path, index=False)

    time_col = next((c for c in ["time", "timestamp", "open_time", "ts", "datetime", "date"] if c in df.columns), None)
    if time_col is not None:
        df["dt"] = _parse_timestamps(df[time_col])
    elif isinstance(df.index, pd.DatetimeIndex):
        idx = df.index
        df["dt"] = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
    else:
        raise ValueError("Не найдена колонка времени в CSV.")

    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    df = df.dropna(subset=["dt", "open", "high", "low", "close", "volume"]).copy()
    df = df[(df["close"] > 0) & (df["high"] >= df["low"]) & (df["volume"] >= 0)]
    df = df.sort_values("dt").drop_duplicates(subset=["dt"]).reset_index(drop=True)
    df["day"] = df["dt"].dt.strftime("%Y-%m-%d")
    return df


def compute_features(df: pd.DataFrame, bb_std: float = BB_STD) -> pd.DataFrame:
    d = df.copy()
    c, h, l, v = d["close"], d["high"], d["low"], d["volume"]

    ma20 = c.rolling(BB_PERIOD, min_periods=BB_PERIOD).mean()
    std20 = c.rolling(BB_PERIOD, min_periods=BB_PERIOD).std(ddof=0)
    d["upper"] = ma20 + bb_std * std20
    d["lower"] = ma20 - bb_std * std20
    d["avg_vol"] = v.rolling(BB_PERIOD, min_periods=BB_PERIOD).mean()

    sma20 = c.rolling(20, min_periods=20).mean()
    sma50 = c.rolling(50, min_periods=50).mean()
    d["trend"] = np.where(sma20 < sma50 * 0.997, "down", np.where(sma20 > sma50 * 1.003, "up", "range"))

    tp = (h + l + c) / 3.0
    v_sum = v.rolling(20, min_periods=20).sum().replace(0, np.nan)
    d["vwap"] = (tp * v).rolling(20, min_periods=20).sum() / v_sum

    prev_c = c.shift(1)
    tr = pd.concat([h - l, (h - prev_c).abs(), (l - prev_c).abs()], axis=1).max(axis=1)
    d["atr"] = tr.rolling(ATR_PERIOD, min_periods=ATR_PERIOD).mean()

    avg_std10 = std20.rolling(10, min_periods=10).mean()
    bb_exp = (avg_std10 > 0) & (std20 > avg_std10 * BB_EXPANSION_MAX)
    impulse_bar = (h - l) > (d["atr"] * IMPULSE_BAR_ATR_MAX)
    d["vol_expanding"] = (bb_exp | impulse_bar).fillna(False)
    return d


def simulate_prop_window(
    d: pd.DataFrame,
    start_idx: int,
    end_idx: int,
    atr_mult: float = ATR_MULTIPLIER,
    risk_pct: float = RISK_PCT,
    fee_maker: float = FEE_MAKER,
    fee_taker: float = FEE_TAKER,
    start_balance: float = START_BALANCE,
    initial_account_balance: float = START_BALANCE,
) -> dict:
    balance = float(start_balance)
    day_start_eq = balance
    worst_daily_dd = 0.0
    worst_total_dd = 0.0

    pos = None
    last_stop_idx = -999999
    consecutive_stops = 0
    cur_day = None
    daily_trades = 0
    daily_stops = 0
    daily_locked = False

    trades = 0
    wins = 0
    total_fees_paid = 0.0
    prop_breached = False

    for i in range(max(1, start_idx), min(len(d), end_idx)):
        bar = d.iloc[i]
        prev = d.iloc[i - 1]
        day = bar["day"]

        if day != cur_day:
            cur_day = day
            day_start_eq = balance
            daily_trades = 0
            daily_stops = 0
            daily_locked = False

        # Внутрисвечная оценка плавающего эквити (как проверяет проп-фирма HyroTrader)
        if pos is not None:
            worst_px = float(bar["low"]) if pos["side"] == "buy" else float(bar["high"])
            unrealized_worst = (
                (worst_px - pos["entry"]) * pos["qty"]
                if pos["side"] == "buy"
                else (pos["entry"] - worst_px) * pos["qty"]
            )
            intraday_eq = balance + unrealized_worst - (worst_px * pos["qty"] * fee_taker)
        else:
            intraday_eq = balance

        cur_daily_dd = (intraday_eq - day_start_eq) / day_start_eq
        cur_total_dd = (intraday_eq - initial_account_balance) / initial_account_balance
        worst_daily_dd = min(worst_daily_dd, cur_daily_dd)
        worst_total_dd = min(worst_total_dd, cur_total_dd)

        if cur_daily_dd <= -PROP_DAILY_DD_LIMIT or cur_total_dd <= -PROP_MAX_DD_LIMIT:
            prop_breached = True

        # Управление открытой позицией
        if pos is not None:
            exit_p = None
            is_stop = False
            if pos["side"] == "buy":
                if bar["low"] <= pos["sl"]:
                    exit_p, is_stop = pos["sl"], True
                elif bar["high"] >= pos["tp"]:
                    exit_p, is_stop = pos["tp"], False
            else:
                if bar["high"] >= pos["sl"]:
                    exit_p, is_stop = pos["sl"], True
                elif bar["low"] <= pos["tp"]:
                    exit_p, is_stop = pos["tp"], False

            # Аварийный стоп-кран бота при касании буфера 2.5% дневного DD
            if exit_p is None and cur_daily_dd <= -BOT_DAILY_DD_GUARD:
                exit_p = float(bar["close"])
                is_stop = True
                daily_locked = True

            if exit_p is not None:
                qty = pos["qty"]
                entry_p = pos["entry"]
                gross = (exit_p - entry_p) * qty if pos["side"] == "buy" else (entry_p - exit_p) * qty
                fees = entry_p * qty * fee_maker + exit_p * qty * (fee_taker if is_stop else fee_maker)
                net = gross - fees

                balance += net
                total_fees_paid += fees
                trades += 1
                if net > 0:
                    wins += 1
                    daily_stops = 0
                    consecutive_stops = 0
                if is_stop:
                    last_stop_idx = i
                    daily_stops += 1
                    consecutive_stops += 1
                pos = None
            continue

        if daily_locked or prop_breached:
            continue
        if (balance - day_start_eq) / day_start_eq <= -BOT_DAILY_DD_GUARD:
            continue
        if (balance - initial_account_balance) / initial_account_balance <= -BOT_MAX_DD_GUARD:
            continue
        if consecutive_stops >= MAX_CROSS_DAY_STOPS and (i - last_stop_idx) < CROSS_DAY_CB_BARS:
            continue
        if daily_stops >= MAX_CONSECUTIVE_STOPS or daily_trades >= MAX_TRADES_PER_DAY:
            continue
        if (i - last_stop_idx) < COOLDOWN_BARS:
            continue

        c_p = float(prev["close"])
        atr_v = float(prev["atr"])
        lo_v = float(prev["lower"])
        hi_v = float(prev["upper"])
        vwap_v = float(prev["vwap"])
        avg_v = float(prev["avg_vol"])
        vol_v = float(prev["volume"])
        trend = str(prev["trend"])
        vol_exp = bool(prev["vol_expanding"])

        if np.isnan(atr_v) or np.isnan(lo_v) or np.isnan(hi_v) or np.isnan(vwap_v) or atr_v <= 0:
            continue
        if vol_v < avg_v * 0.55 or (atr_v / c_p) < MIN_ATR_PCT:
            continue

        vol_spike = vol_v > avg_v
        bb_long = (c_p <= lo_v) and not (trend == "range" and c_p < lo_v * 0.996)
        bb_short = (c_p >= hi_v) and not (trend == "range" and c_p > hi_v * 1.004)
        vwap_long = c_p > vwap_v and vol_spike and trend == "up" and c_p < hi_v
        vwap_short = c_p < vwap_v and vol_spike and trend == "down" and c_p > lo_v

        long_sig = (bb_long and not vol_exp) or vwap_long
        short_sig = (bb_short and not vol_exp) or vwap_short

        entry_p = float(bar["open"])
        sl_dist = atr_v * atr_mult
        if sl_dist <= 0 or entry_p <= sl_dist:
            continue

        tot_gain = (balance - initial_account_balance) / initial_account_balance
        eff_risk = 0.008 if tot_gain >= 0.075 else risk_pct
        qty = min((balance * eff_risk) / sl_dist, (balance * MAX_LEVERAGE) / entry_p)
        if qty <= 0:
            continue

        if long_sig and trend != "down":
            pos = {
                "side": "buy",
                "entry": entry_p,
                "qty": qty,
                "sl": entry_p - sl_dist,
                "tp": entry_p * (1.0 + TAKE_PROFIT_PCT),
            }
            daily_trades += 1
        elif short_sig and trend != "up":
            pos = {
                "side": "sell",
                "entry": entry_p,
                "qty": qty,
                "sl": entry_p + sl_dist,
                "tp": entry_p * (1.0 - TAKE_PROFIT_PCT),
            }
            daily_trades += 1

    ret_pct = ((balance - start_balance) / start_balance) * 100.0
    return {
        "return_pct": float(ret_pct),
        "worst_daily_dd_%": float(worst_daily_dd * 100.0),
        "worst_total_dd_%": float(worst_total_dd * 100.0),
        "trades": trades,
        "wins": wins,
        "fees_$": float(total_fees_paid),
        "end_balance": float(balance),
        "prop_breached": prop_breached,
    }


def run_walk_forward(
    df: pd.DataFrame,
    risk_pct: float = RISK_PCT,
    fee_maker: float = FEE_MAKER,
    fee_taker: float = FEE_TAKER,
    train_bars: int = 960,
    test_bars: int = 480,
) -> pd.DataFrame:
    if len(df) < train_bars + test_bars:
        test_bars = max(60, len(df) // 4)
        train_bars = max(80, test_bars * 2)

    warmup = 60
    bal = START_BALANCE
    rows = []
    w_num = 0

    for test_start in range(train_bars, len(df) - test_bars + 1, test_bars):
        w_num += 1
        train_start = max(0, test_start - train_bars)
        test_end = test_start + test_bars

        tr_df = compute_features(df.iloc[train_start:test_start].reset_index(drop=True), BB_STD)
        res_tr = simulate_prop_window(
            tr_df, warmup, len(tr_df), risk_pct=risk_pct, fee_maker=fee_maker, fee_taker=fee_taker
        )

        wu_start = max(0, test_start - warmup)
        oos_df = compute_features(df.iloc[wu_start:test_end].reset_index(drop=True), BB_STD)
        oos_start = test_start - wu_start
        res_oos = simulate_prop_window(
            oos_df,
            oos_start,
            len(oos_df),
            risk_pct=risk_pct,
            fee_maker=fee_maker,
            fee_taker=fee_taker,
            start_balance=bal,
            initial_account_balance=START_BALANCE,
        )

        bal = res_oos["end_balance"]
        wr = (res_oos["wins"] / res_oos["trades"] * 100.0) if res_oos["trades"] > 0 else 0.0

        rows.append({
            "win": w_num,
            "tr_%": round(res_tr["return_pct"], 2),
            "oos_%": round(res_oos["return_pct"], 2),
            "day_dd_%": round(res_oos["worst_daily_dd_%"], 2),
            "tot_dd_%": round(res_oos["worst_total_dd_%"], 2),
            "trd": res_oos["trades"],
            "wr_%": round(wr, 1),
            "fees_$": round(res_oos["fees_$"], 2),
            "bal_$": round(bal, 2),
            "ok_prop": "PASS" if not res_oos["prop_breached"] else "FAIL",
        })

    return pd.DataFrame(rows)


def _summary_row(rep: pd.DataFrame, label: str) -> dict:
    if rep.empty:
        return {"scenario": label, "end_bal_$": START_BALANCE, "net_%": 0.0, "max_day_dd_%": 0.0, "max_tot_dd_%": 0.0, "fees_$": 0.0, "status": "N/A"}
    end_bal = float(rep["bal_$"].iloc[-1])
    breached = (rep["ok_prop"] == "FAIL").any()
    return {
        "scenario": label,
        "end_bal_$": round(end_bal, 2),
        "net_%": round(((end_bal - START_BALANCE) / START_BALANCE) * 100.0, 2),
        "max_day_dd_%": round(float(rep["day_dd_%"].min()), 2),
        "max_tot_dd_%": round(float(rep["tot_dd_%"].min()), 2),
        "fees_$": round(float(rep["fees_$"].sum()), 2),
        "status": "FAIL (DD)" if breached else "PASS (DD OK)",
    }


if __name__ == "__main__":
    print("[1/3] Loading 15m dataset...", flush=True)
    data = load_candles(CSV_FILE)
    print(f"[2/3] Loaded {len(data)} candles ({data['dt'].iloc[0]} -> {data['dt'].iloc[-1]})", flush=True)

    print("[3/3] Running Walk-Forward under HyroTrader rules (Daily DD <= 4%, Max DD <= 8%)...", flush=True)

    # Сценарий 1: Биржевые комиссии OKX / Bybit Perp (0.02% Maker / 0.055% Taker), риск 1.3%
    rep_perp = run_walk_forward(data, risk_pct=0.013, fee_maker=0.0002, fee_taker=0.00055)
    print("\n=== 1. HYROTRADER PERP FEES (Maker 0.02% / Taker 0.055%) | RISK 1.3% ===", flush=True)
    print(rep_perp.to_string(index=False), flush=True)

    # Сценарий 2: Повышенный риск 1.6% под быстрый набор +10% (Maker 0.02% / Taker 0.055%)
    rep_perp_aggr = run_walk_forward(data, risk_pct=0.016, fee_maker=0.0002, fee_taker=0.00055)
    print("\n=== 2. HYROTRADER PERP FEES (Maker 0.02% / Taker 0.055%) | RISK 1.6% ===", flush=True)
    print(rep_perp_aggr.to_string(index=False), flush=True)

    # Сценарий 3: Консервативный с учётом проскальзывания +0.04% (0.06% / 0.095%) | RISK 1.3%
    rep_slip = run_walk_forward(data, risk_pct=0.013, fee_maker=0.0006, fee_taker=0.00095)
    print("\n=== 3. STRESS: PERP FEES + SLIPPAGE (0.06% / 0.095%) | RISK 1.3% ===", flush=True)
    print(rep_slip.to_string(index=False), flush=True)

    summary = pd.DataFrame([
        _summary_row(rep_perp, "Perp 0.02%/0.055% | Risk 1.3%"),
        _summary_row(rep_perp_aggr, "Perp 0.02%/0.055% | Risk 1.6%"),
        _summary_row(rep_slip, "Stress +Slippage  | Risk 1.3%"),
    ])
    print("\n=== HYROTRADER WALK-FORWARD SUMMARY ===", flush=True)
    print(summary.to_string(index=False), flush=True)
