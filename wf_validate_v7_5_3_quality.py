import time
from datetime import datetime, timezone
import requests


def fetch_okx_history(inst_id: str = "BTC-USDT-SWAP", bar: str = "15m", total_bars: int = 2880) -> dict:
    rows = []
    after = ""
    while len(rows) < total_bars:
        params = {"instId": inst_id, "bar": bar, "limit": "300"}
        if after:
            params["after"] = after
        r = requests.get("https://www.okx.com/api/v5/market/history-candles", params=params, timeout=10)
        r.raise_for_status()
        batch = r.json().get("data", [])
        if not batch:
            break
        rows.extend(batch)
        after = batch[-1][0]
        time.sleep(0.12)
    rows = list(reversed(rows[:total_bars]))
    return {
        "ts": [int(x[0]) / 1000.0 for x in rows],
        "opens": [float(x[1]) for x in rows],
        "highs": [float(x[2]) for x in rows],
        "lows": [float(x[3]) for x in rows],
        "closes": [float(x[4]) for x in rows],
        "volumes": [float(x[5]) for x in rows],
    }


def get_1h_context_at(ohlc_1h: dict, ts_15m: float) -> tuple[str, float, float]:
    closes = [c for t, c in zip(ohlc_1h["ts"], ohlc_1h["closes"]) if (t + 3600) <= ts_15m]
    if len(closes) < 50:
        return "range", 0.0, 0.0
    sma20 = sum(closes[-20:]) / 20.0
    sma50 = sum(closes[-50:]) / 50.0
    tr = "up" if sma20 > sma50 * 1.003 else ("down" if sma20 < sma50 * 0.997 else "range")
    return tr, closes[-1], sma20


def is_vol_expanding(highs: list[float], lows: list[float], closes: list[float], atr: float) -> bool:
    if len(closes) < 35 or atr <= 0:
        return False
    if (highs[-1] - lows[-1]) > atr * 2.2:
        return True
    widths = []
    for k in range(10):
        idx = len(closes) - k
        w_slice = closes[idx - 20 : idx]
        m = sum(w_slice) / 20.0
        s = (sum((x - m) ** 2 for x in w_slice) / 20.0) ** 0.5
        widths.append(2.0 * 2.2 * s)
    avg_w = sum(widths[1:]) / len(widths[1:])
    return avg_w > 0 and (widths[0] / avg_w) > 1.35


def simulate_slice(
    ohlc_15m: dict,
    ohlc_1h: dict,
    start_idx: int,
    end_idx: int,
    init_bal: float,
    atr_mult: float,
    tp_sl_mult: float,
    cfg: dict,
) -> dict:
    bal = init_bal
    day_start_bal = init_bal
    cur_day = ""
    pos = None

    trades = []
    wins = 0
    be_count = 0
    consec_stops = 0
    last_stop_ts = 0.0
    last_tp_ts = 0.0
    daily_trades = 0
    daily_pnl = 0.0
    max_day_dd = 0.0
    max_tot_dd = 0.0
    skips = {}

    for i in range(start_idx, end_idx):
        ts = ohlc_15m["ts"][i]
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        day_str = dt.strftime("%Y-%m-%d")
        if day_str != cur_day:
            cur_day = day_str
            day_start_bal = bal
            daily_trades = 0
            daily_pnl = 0.0

        bar_open = ohlc_15m["opens"][i]
        bar_high = ohlc_15m["highs"][i]
        bar_low = ohlc_15m["lows"][i]

        if pos:
            worst_px = bar_low if pos["side"] == "buy" else bar_high
            best_px = bar_high if pos["side"] == "buy" else bar_low
            unreal_worst = (worst_px - pos["entry"]) * pos["qty"] if pos["side"] == "buy" else (pos["entry"] - worst_px) * pos["qty"]
            unreal_best = (best_px - pos["entry"]) * pos["qty"] if pos["side"] == "buy" else (pos["entry"] - best_px) * pos["qty"]

            eq_low = bal + unreal_worst
            day_dd = (day_start_bal - eq_low) / day_start_bal
            tot_dd = (5000.0 - eq_low) / 5000.0
            max_day_dd = max(max_day_dd, day_dd)
            max_tot_dd = max(max_tot_dd, tot_dd)

            # Ступень 1: Безубыток+ при прохождении 1.0 * SL
            if not pos["be_moved"]:
                tp_dist = abs(pos["tp"] - pos["entry"])
                min_fee_off = pos["entry"] * 0.00095
                be_off = max(min_fee_off, min(pos["entry"] * 0.00175, tp_dist * 0.55))
                if pos["side"] == "buy" and (bar_high - pos["entry"]) >= pos["sl_dist"]:
                    pos["sl"] = round(pos["entry"] + be_off, 2)
                    pos["be_moved"] = True
                elif pos["side"] == "sell" and (pos["entry"] - bar_low) >= pos["sl_dist"]:
                    pos["sl"] = round(pos["entry"] - be_off, 2)
                    pos["be_moved"] = True

            # Ступень 2 (v7.5.3): Фиксация +0.65 * SL при прохождении 1.35 * SL
            if cfg["step_trailing"] and pos["be_moved"] and not pos.get("trail_locked"):
                if pos["side"] == "buy" and (bar_high - pos["entry"]) >= pos["sl_dist"] * 1.35:
                    pos["sl"] = max(pos["sl"], round(pos["entry"] + pos["sl_dist"] * 0.65, 2))
                    pos["trail_locked"] = True
                elif pos["side"] == "sell" and (pos["entry"] - bar_low) >= pos["sl_dist"] * 1.35:
                    pos["sl"] = min(pos["sl"], round(pos["entry"] - pos["sl_dist"] * 0.65, 2))
                    pos["trail_locked"] = True

            exit_px = None
            reason = ""
            if day_dd >= 0.022 or tot_dd >= 0.041:
                exit_px, reason = worst_px, "PROP_DD_GUARD"
            elif (daily_pnl + unreal_best) / day_start_bal >= 0.0375:
                exit_px, reason = best_px, "CONSISTENCY_CAP"
            elif pos["side"] == "buy":
                if bar_low <= pos["sl"]:
                    exit_px, reason = pos["sl"], ("BE" if pos["be_moved"] else "SL")
                elif bar_high >= pos["tp"]:
                    exit_px, reason = pos["tp"], "TP"
            else:
                if bar_high >= pos["sl"]:
                    exit_px, reason = pos["sl"], ("BE" if pos["be_moved"] else "SL")
                elif bar_low <= pos["tp"]:
                    exit_px, reason = pos["tp"], "TP"

            if exit_px is not None:
                gross = (exit_px - pos["entry"]) * pos["qty"] if pos["side"] == "buy" else (pos["entry"] - exit_px) * pos["qty"]
                exit_fee = 0.0002 if reason == "TP" else 0.00055
                fee = (pos["entry"] * pos["qty"] * 0.0002) + (exit_px * pos["qty"] * exit_fee)
                net = gross - fee
                bal += net
                daily_pnl += net
                trades.append(net)
                if reason == "BE":
                    be_count += 1
                if net > 0:
                    wins += 1
                if reason == "SL" or net < 0:
                    consec_stops += 1
                    last_stop_ts = ts
                else:
                    consec_stops = 0
                    last_tp_ts = ts
                pos = None
            continue

        if consec_stops >= 2 and (ts - last_stop_ts) < 12 * 3600:
            skips["cross_day_cb"] = skips.get("cross_day_cb", 0) + 1
            continue
        if daily_trades >= 3:
            skips["max_daily"] = skips.get("max_daily", 0) + 1
            continue
        cur_min = dt.hour * 60 + dt.minute
        if cur_min >= (22 * 60 + 30) or cur_min < 15:
            skips["eod_utc"] = skips.get("eod_utc", 0) + 1
            continue
        if (ts - last_stop_ts) < 4.0 * 3600 or (ts - last_tp_ts) < 2.0 * 3600:
            skips["cooldown"] = skips.get("cooldown", 0) + 1
            continue

        closes = ohlc_15m["closes"][i - 100 : i]
        opens = ohlc_15m["opens"][i - 100 : i]
        highs = ohlc_15m["highs"][i - 100 : i]
        lows = ohlc_15m["lows"][i - 100 : i]
        vols = ohlc_15m["volumes"][i - 100 : i]

        prev_c, prev_o = closes[-1], opens[-1]
        avg_vol = sum(vols[-20:]) / 20.0

        trs = [max(highs[k] - lows[k], abs(highs[k] - closes[k - 1]), abs(lows[k] - closes[k - 1])) for k in range(1, len(closes))]
        atr = sum(trs[-14:]) / 14.0
        if atr / prev_c < cfg["min_atr_pct"] or vols[-1] < avg_vol * 0.55:
            skips["low_atr_vol"] = skips.get("low_atr_vol", 0) + 1
            continue

        ma20 = sum(closes[-20:]) / 20.0
        std20 = (sum((x - ma20) ** 2 for x in closes[-20:]) / 20.0) ** 0.5
        upper = ma20 + 2.2 * std20
        lower = ma20 - 2.2 * std20
        sma50 = sum(closes[-50:]) / 50.0
        trend_15m = "up" if ma20 > sma50 * 1.003 else ("down" if ma20 < sma50 * 0.997 else "range")
        trend_1h, close_1h, sma20_1h = get_1h_context_at(ohlc_1h, ts)
        vol_exp = is_vol_expanding(highs, lows, closes, atr)
        vwap = sum(((h + l + c) / 3.0) * v for h, l, c, v in zip(highs[-20:], lows[-20:], closes[-20:], vols[-20:])) / max(sum(vols[-20:]), 1e-9)

        bullish = prev_c > prev_o
        bearish = prev_c < prev_o

        bb_long = (prev_c <= lower) and bullish and not (trend_15m == "range" and prev_c < lower * 0.996)
        bb_short = (prev_c >= upper) and bearish and not (trend_15m == "range" and prev_c > upper * 1.004)
        vwap_long = (trend_15m == "up") and (prev_c > vwap) and bullish and (vols[-1] > avg_vol) and (prev_c <= ma20 + (upper - ma20) * 0.45)
        vwap_short = (trend_15m == "down") and (prev_c < vwap) and bearish and (vols[-1] > avg_vol) and (prev_c >= ma20 - (ma20 - lower) * 0.45)

        long_sig = (bb_long and not vol_exp) or vwap_long
        short_sig = (bb_short and not vol_exp) or vwap_short
        if not long_sig and not short_sig:
            continue

        if long_sig and trend_1h == "down":
            skips["mtf_1h"] = skips.get("mtf_1h", 0) + 1
            long_sig = False
        if short_sig and trend_1h == "up":
            skips["mtf_1h"] = skips.get("mtf_1h", 0) + 1
            short_sig = False

        # Дополнительный фильтр наклона 1H для VWAP-пробоев
        if cfg["strict_1h_slope"] and sma20_1h > 0:
            if vwap_long and close_1h < sma20_1h:
                skips["slope_1h"] = skips.get("slope_1h", 0) + 1
                long_sig = False
            if vwap_short and close_1h > sma20_1h:
                skips["slope_1h"] = skips.get("slope_1h", 0) + 1
                short_sig = False

        if trend_15m == "up" and short_sig:
            skips["trend_15m"] = skips.get("trend_15m", 0) + 1
            short_sig = False
        if trend_15m == "down" and long_sig:
            skips["trend_15m"] = skips.get("trend_15m", 0) + 1
            long_sig = False

        pos_24h = (prev_c - min(lows[-96:])) / max(max(highs[-96:]) - min(lows[-96:]), 1e-9)
        if short_sig and pos_24h <= 0.18:
            skips["edge_24h"] = skips.get("edge_24h", 0) + 1
            short_sig = False
        if long_sig and pos_24h >= 0.82:
            skips["edge_24h"] = skips.get("edge_24h", 0) + 1
            long_sig = False

        if not long_sig and not short_sig:
            continue

        side = "buy" if long_sig else "sell"
        entry = bar_open
        sl_dist = atr * (atr_mult + (0.15 if side == "buy" else 0.25))
        tp_dist = min(entry * 0.015, sl_dist * tp_sl_mult)
        eff_sl = sl_dist + entry * 0.00175
        qty = round(min((bal * 0.006) / eff_sl, (bal * 1.90) / entry), 3)
        if qty <= 0:
            continue

        pos = {
            "side": side,
            "entry": entry,
            "qty": qty,
            "sl_dist": sl_dist,
            "sl": entry - sl_dist if side == "buy" else entry + sl_dist,
            "tp": entry + tp_dist if side == "buy" else entry - tp_dist,
            "be_moved": False,
        }
        daily_trades += 1

    ret_pct = (bal - init_bal) / init_bal * 100.0
    wr = (wins / len(trades) * 100.0) if trades else 0.0
    return {
        "end_bal": bal,
        "ret_pct": ret_pct,
        "day_dd": max_day_dd * 100.0,
        "tot_dd": max_tot_dd * 100.0,
        "trades": len(trades),
        "be": be_count,
        "wr": wr,
        "skips": skips,
    }


def run_wfo(ohlc_15m: dict, ohlc_1h: dict, cfg: dict, label: str) -> dict:
    print(f"\n==================== {label} ====================")
    print("Win | OOS Period (UTC)      | ATR_m | TPxSL | Train%  | OOS%    | DayDD% | TotDD% | Trd | BE | WR%   | Balance $ | Status")
    print("-" * 127)

    bal = 5000.0
    train_bars = 960
    oos_bars = 480
    total_trades = 0
    max_day_dd = 0.0
    max_tot_dd = 0.0
    agg_skips = {}

    win_num = 0
    for start in range(train_bars, len(ohlc_15m["closes"]) - oos_bars + 1, oos_bars):
        win_num += 1
        best_params = (1.8, 1.8)
        best_score = -999.0
        best_train_ret = 0.0

        for atr_m in (1.6, 1.8, 2.0):
            for tp_m in (1.6, 1.8, 2.0):
                tr_res = simulate_slice(ohlc_15m, ohlc_1h, start - train_bars, start, 5000.0, atr_m, tp_m, cfg)
                if tr_res["day_dd"] < 2.2 and tr_res["tot_dd"] < 4.1:
                    score = tr_res["ret_pct"] - (0.35 * tr_res["tot_dd"])
                    if score > best_score:
                        best_score = score
                        best_params = (atr_m, tp_m)
                        best_train_ret = tr_res["ret_pct"]

        oos_res = simulate_slice(ohlc_15m, ohlc_1h, start, start + oos_bars, bal, best_params[0], best_params[1], cfg)
        bal = oos_res["end_bal"]
        total_trades += oos_res["trades"]
        max_day_dd = max(max_day_dd, oos_res["day_dd"])
        max_tot_dd = max(max_tot_dd, oos_res["tot_dd"])
        for k, v in oos_res["skips"].items():
            agg_skips[k] = agg_skips.get(k, 0) + v

        t0 = datetime.fromtimestamp(ohlc_15m["ts"][start], tz=timezone.utc).strftime("%m-%d %H:%M")
        t1 = datetime.fromtimestamp(ohlc_15m["ts"][start + oos_bars - 1], tz=timezone.utc).strftime("%m-%d %H:%M")
        status = "PASS" if (oos_res["day_dd"] < 3.0 and oos_res["tot_dd"] < 5.0) else "FAIL"
        print(
            f"{win_num:<3} | {t0}..{t1} | {best_params[0]:<5.1f} | {best_params[1]:<5.1f} | "
            f"{best_train_ret:+6.2f}% | {oos_res['ret_pct']:+6.2f}% | {oos_res['day_dd']:5.2f}% | "
            f"{oos_res['tot_dd']:5.2f}% | {oos_res['trades']:<3} | {oos_res['be']:<2} | "
            f"{oos_res['wr']:5.1f}% | $ {bal:7.2f} | {status}"
        )

    print("-" * 127)
    tot_ret = (bal - 5000.0) / 5000.0 * 100.0
    print(f"FINAL OOS: $5000.00 -> ${bal:.2f} ({tot_ret:+.2f}%) | Trades: {total_trades} | Skips: {agg_skips}")
    return {
        "OOS%": f"{tot_ret:+.2f}%",
        "Balance": f"${bal:.2f}",
        "DayDD%": f"{max_day_dd:.2f}%",
        "TotDD%": f"{max_tot_dd:.2f}%",
        "Trades": total_trades,
    }


if __name__ == "__main__":
    ohlc_15m = fetch_okx_history("BTC-USDT-SWAP", "15m", total_bars=2880)
    ohlc_1h = fetch_okx_history("BTC-USDT-SWAP", "1H", total_bars=800)

    cfg_base = {"min_atr_pct": 0.00045, "strict_1h_slope": False, "step_trailing": False}
    cfg_qual = {"min_atr_pct": 0.00065, "strict_1h_slope": True, "step_trailing": True}

    r_base = run_wfo(ohlc_15m, ohlc_1h, cfg_base, "WALK-FORWARD: bot_v7_5_1_prop (Baseline)")
    r_qual = run_wfo(ohlc_15m, ohlc_1h, cfg_qual, "WALK-FORWARD: bot_v7_5_3_prop (Quality Filter + Step Trail)")

    print("\n| Метрика | Baseline (v7.5.1-prop) | Quality (v7.5.3-prop) |")
    print("| :--- | :---: | :---: |")
    for k in ["OOS%", "Balance", "DayDD%", "TotDD%", "Trades"]:
        print(f"| **{k}** | {r_base[k]} | {r_qual[k]} |")