import statistics
import time
from datetime import datetime, timezone
import requests


def fetch_okx_history(inst_id: str = "BTC-USDT-SWAP", bar: str = "15m", total_bars: int = 3600) -> dict:
    """Загружает историю 15m свечей с OKX (3600 баров ≈ 37.5 дней)."""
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
        time.sleep(0.15)
    rows = list(reversed(rows[:total_bars]))
    return {
        "ts": [int(x[0]) / 1000.0 for x in rows],
        "opens": [float(x[1]) for x in rows],
        "highs": [float(x[2]) for x in rows],
        "lows": [float(x[3]) for x in rows],
        "closes": [float(x[4]) for x in rows],
        "volumes": [float(x[5]) for x in rows],
    }


def get_1h_context_at(ohlc: dict, idx: int) -> tuple[str, float, float]:
    """Строит синтетический 1H таймфрейм строго из закрытых 15m баров [:idx] без lookahead."""
    start_idx = max(0, idx - 260)
    closes_15m = ohlc["closes"][start_idx:idx]
    if len(closes_15m) < 204:
        return "range", 0.0, 0.0
    usable = (len(closes_15m) // 4) * 4
    trimmed = closes_15m[-usable:]
    closes_1h = [trimmed[k + 3] for k in range(0, len(trimmed), 4)]
    if len(closes_1h) < 50:
        return "range", 0.0, 0.0
    sma20 = sum(closes_1h[-20:]) / 20.0
    sma50 = sum(closes_1h[-50:]) / 50.0
    last_c = closes_1h[-1]
    if sma20 > sma50 * 1.003:
        return "up", last_c, sma20
    if sma20 < sma50 * 0.997:
        return "down", last_c, sma20
    return "range", last_c, sma20


def run_wfo_simulation(ohlc: dict, mode: str = "unfreeze_raw") -> dict:
    """
    mode:
      - 'unfreeze_raw': текущий патч разморозки (BB_STD=2.05, avg_vol, vol_bb=0.38, vol_vwap=0.65, без 1H slope)
      - 'unfreeze_v2':  доработанный патч (BB_STD=2.15 + wick rejection, median_vol, vol_bb=0.38, vol_vwap=0.95, 1H slope + step trail)
    """
    start_bal = 5060.78
    bal = start_bal
    day_start_bal = start_bal
    cur_day = ""

    risk_pct = 0.006
    risk_pct_profit_lock = 0.005
    max_leverage = 1.90
    tp_sl_mult = 2.0
    be_trigger = 1.0
    be_buf = 0.00175

    use_step_trail = mode == "unfreeze_v2"
    trail_trigger = 1.35
    trail_lock = 0.65

    bb_std = 2.05 if mode == "unfreeze_raw" else 2.15
    min_atr_pct = 0.00055
    min_vol_bb = 0.38
    min_vol_vwap = 0.65 if mode == "unfreeze_raw" else 0.95
    edge_24h = 0.14

    fee_maker = 0.0002
    fee_taker = 0.00055
    sl_slip = 0.0010

    prop_safe_day_dd = 0.022
    prop_safe_tot_dd = 0.041
    prop_consistency_cap = 0.0375

    pos = None
    trades = []
    branch_counts = {"bb": 0, "vwap": 0}
    wins = 0
    skips = {"low_vol_bb": 0, "low_vol_vwap": 0, "slope_1h": 0, "guard": 0}
    consec_stops = 0
    last_stop_ts = 0.0
    last_tp_ts = 0.0
    daily_trades = 0
    daily_pnl = 0.0

    max_day_dd = 0.0
    max_tot_dd = 0.0
    prop_breaches = 0

    warmup = 300
    oos_step = 480
    n = len(ohlc["closes"])

    for win_start in range(warmup, n - 1, oos_step):
        win_end = min(win_start + oos_step, n - 1)
        for i in range(win_start, win_end):
            ts = ohlc["ts"][i]
            dt = datetime.fromtimestamp(ts, tz=timezone.utc)
            day_str = dt.strftime("%Y-%m-%d")
            if day_str != cur_day:
                cur_day = day_str
                day_start_bal = bal
                daily_trades = 0
                daily_pnl = 0.0

            bar_open = ohlc["opens"][i]
            bar_high = ohlc["highs"][i]
            bar_low = ohlc["lows"][i]

            if pos:
                worst_px = bar_low if pos["side"] == "buy" else bar_high
                best_px = bar_high if pos["side"] == "buy" else bar_low

                unreal_worst = (
                    (worst_px - pos["entry"]) * pos["qty"]
                    if pos["side"] == "buy"
                    else (pos["entry"] - worst_px) * pos["qty"]
                )
                unreal_best = (
                    (best_px - pos["entry"]) * pos["qty"]
                    if pos["side"] == "buy"
                    else (pos["entry"] - best_px) * pos["qty"]
                )

                eq_low = bal + unreal_worst
                day_dd = (day_start_bal - eq_low) / day_start_bal
                tot_dd = (start_bal - eq_low) / start_bal
                max_day_dd = max(max_day_dd, day_dd)
                max_tot_dd = max(max_tot_dd, tot_dd)

                if day_dd >= 0.03 or tot_dd >= 0.05:
                    prop_breaches += 1

                exit_px = None
                reason = ""

                if day_dd >= prop_safe_day_dd or tot_dd >= prop_safe_tot_dd:
                    exit_px, reason = worst_px, "PROP_DD_GUARD"
                elif (daily_pnl + unreal_best) / day_start_bal >= prop_consistency_cap:
                    exit_px, reason = best_px, "CONSISTENCY_CAP"
                else:
                    if not pos["be_moved"]:
                        min_fee_off = pos["entry"] * (fee_maker + fee_taker + 0.0002)
                        be_off = max(min_fee_off, min(pos["entry"] * be_buf, pos["tp_dist"] * 0.55))
                        if pos["side"] == "buy" and (bar_high - pos["entry"]) >= pos["sl_dist"] * be_trigger:
                            pos["sl"] = pos["entry"] + be_off
                            pos["be_moved"] = True
                        elif pos["side"] == "sell" and (pos["entry"] - bar_low) >= pos["sl_dist"] * be_trigger:
                            pos["sl"] = pos["entry"] - be_off
                            pos["be_moved"] = True

                    if use_step_trail and pos["be_moved"] and not pos["trail_moved"]:
                        if pos["side"] == "buy" and (bar_high - pos["entry"]) >= pos["sl_dist"] * trail_trigger:
                            pos["sl"] = max(pos["sl"], pos["entry"] + pos["sl_dist"] * trail_lock)
                            pos["trail_moved"] = True
                        elif pos["side"] == "sell" and (pos["entry"] - bar_low) >= pos["sl_dist"] * trail_trigger:
                            pos["sl"] = min(pos["sl"], pos["entry"] - pos["sl_dist"] * trail_lock)
                            pos["trail_moved"] = True

                    if pos["side"] == "buy":
                        if bar_low <= pos["sl"]:
                            exit_px = pos["sl"]
                            reason = "TRAIL" if pos["trail_moved"] else ("BE" if pos["be_moved"] else "SL")
                        elif bar_high >= pos["tp"]:
                            exit_px, reason = pos["tp"], "TP"
                    else:
                        if bar_high >= pos["sl"]:
                            exit_px = pos["sl"]
                            reason = "TRAIL" if pos["trail_moved"] else ("BE" if pos["be_moved"] else "SL")
                        elif bar_low <= pos["tp"]:
                            exit_px, reason = pos["tp"], "TP"

                if exit_px is not None:
                    gross = (
                        (exit_px - pos["entry"]) * pos["qty"]
                        if pos["side"] == "buy"
                        else (pos["entry"] - exit_px) * pos["qty"]
                    )
                    exit_fee = fee_maker if reason == "TP" else fee_taker
                    slip_cost = (exit_px * pos["qty"] * sl_slip) if reason == "SL" else 0.0
                    fee = (pos["entry"] * pos["qty"] * fee_maker) + (exit_px * pos["qty"] * exit_fee) + slip_cost
                    net = gross - fee

                    bal += net
                    daily_pnl += net
                    trades.append(net)
                    branch_counts[pos["branch_type"]] += 1

                    if reason == "SL" or net < 0:
                        consec_stops += 1
                        last_stop_ts = ts
                    else:
                        wins += 1
                        consec_stops = 0
                        last_tp_ts = ts
                    pos = None
                continue

            closes = ohlc["closes"][i - 100 : i]
            opens = ohlc["opens"][i - 100 : i]
            highs = ohlc["highs"][i - 100 : i]
            lows = ohlc["lows"][i - 100 : i]
            vols = ohlc["volumes"][i - 100 : i]

            prev_c, prev_o = closes[-1], opens[-1]
            prev_h, prev_l = highs[-1], lows[-1]
            bar_rng = max(prev_h - prev_l, 1e-9)

            ma20 = sum(closes[-20:]) / 20.0
            std20 = (sum((x - ma20) ** 2 for x in closes[-20:]) / 20.0) ** 0.5
            upper, lower = ma20 + bb_std * std20, ma20 - bb_std * std20
            sma50 = sum(closes[-50:]) / 50.0
            trend = "up" if ma20 > sma50 * 1.003 else ("down" if ma20 < sma50 * 0.997 else "range")
            trend_1h, close_1h, sma20_1h = get_1h_context_at(ohlc, i)

            trs = [
                max(highs[k] - lows[k], abs(highs[k] - closes[k - 1]), abs(lows[k] - closes[k - 1]))
                for k in range(1, len(closes))
            ]
            atr = sum(trs[-14:]) / 14.0
            if atr / prev_c < min_atr_pct:
                continue

            ref_vol = (sum(vols[-20:]) / 20.0) if mode == "unfreeze_raw" else statistics.median(vols[-20:])
            last_vol = vols[-1]
            vol_ok_bb = last_vol >= ref_vol * min_vol_bb
            vol_ok_vwap = last_vol >= ref_vol * min_vol_vwap

            widths = []
            for k in range(10):
                idx_w = len(closes) - k
                sl_w = closes[idx_w - 20 : idx_w]
                m_w = sum(sl_w) / 20.0
                s_w = (sum((x - m_w) ** 2 for x in sl_w) / 20.0) ** 0.5
                widths.append(2.0 * bb_std * s_w)
            avg_w = sum(widths[1:]) / len(widths[1:])
            vol_exp = (bar_rng > atr * 2.2) or (avg_w > 0 and (widths[0] / avg_w) > 1.35)

            vwap = sum(
                ((h + l + c) / 3.0) * v for h, l, c, v in zip(highs[-20:], lows[-20:], closes[-20:], vols[-20:])
            ) / max(sum(vols[-20:]), 1e-9)

            bullish_bar = prev_c > prev_o
            bearish_bar = prev_c < prev_o

            if mode == "unfreeze_raw":
                bb_long_price = prev_c <= lower and bullish_bar and not (trend == "range" and prev_c < lower * 0.996)
                bb_short_price = prev_c >= upper and bearish_bar and not (trend == "range" and prev_c > upper * 1.004)
            else:
                lower_wick_ratio = (min(prev_o, prev_c) - prev_l) / bar_rng
                upper_wick_ratio = (prev_h - max(prev_o, prev_c)) / bar_rng
                wick_long = prev_l <= lower and prev_c > lower and lower_wick_ratio >= 0.40
                wick_short = prev_h >= upper and prev_c < upper and upper_wick_ratio >= 0.40
                bb_long_price = (prev_c <= lower or wick_long) and bullish_bar and not (trend == "range" and prev_c < lower * 0.996)
                bb_short_price = (prev_c >= upper or wick_short) and bearish_bar and not (trend == "range" and prev_c > upper * 1.004)

            vwap_long_price = (
                trend == "up"
                and trend_1h != "down"
                and prev_c > vwap
                and bullish_bar
                and prev_c <= ma20 + (upper - ma20) * 0.55
            )
            vwap_short_price = (
                trend == "down"
                and trend_1h != "up"
                and prev_c < vwap
                and bearish_bar
                and prev_c >= ma20 - (ma20 - lower) * 0.55
            )

            if (bb_long_price or bb_short_price) and not vol_ok_bb:
                skips["low_vol_bb"] += 1
            if (vwap_long_price or vwap_short_price) and not vol_ok_vwap:
                skips["low_vol_vwap"] += 1

            bb_long = bb_long_price and vol_ok_bb and not vol_exp
            bb_short = bb_short_price and vol_ok_bb and not vol_exp
            vwap_long = vwap_long_price and vol_ok_vwap
            vwap_short = vwap_short_price and vol_ok_vwap

            if mode == "unfreeze_v2" and sma20_1h > 0:
                if vwap_long and close_1h < sma20_1h:
                    skips["slope_1h"] += 1
                    vwap_long = False
                if vwap_short and close_1h > sma20_1h:
                    skips["slope_1h"] += 1
                    vwap_short = False

            long_sig = (bb_long or vwap_long) and (trend_1h != "down") and (trend != "down")
            short_sig = (bb_short or vwap_short) and (trend_1h != "up") and (trend != "up")

            if not long_sig and not short_sig:
                continue

            cur_min = dt.hour * 60 + dt.minute
            in_eod = cur_min >= 22 * 60 + 30 or cur_min < 15
            pos_24h = (prev_c - min(lows[-96:])) / max(max(highs[-96:]) - min(lows[-96:]), 1e-9)
            cb_active = consec_stops >= 2 and (ts - last_stop_ts) < 12 * 3600
            cd_active = (ts - last_stop_ts) < 4 * 3600 or (ts - last_tp_ts) < 2 * 3600
            dd_low = ((day_start_bal - bal) / day_start_bal >= (prop_safe_day_dd - risk_pct)) or (
                (start_bal - bal) / start_bal >= (prop_safe_tot_dd - risk_pct)
            )
            cons_cap = daily_pnl >= day_start_bal * (prop_consistency_cap * 0.85)

            if (
                in_eod
                or cb_active
                or cd_active
                or dd_low
                or cons_cap
                or daily_trades >= 3
                or (long_sig and pos_24h >= (1.0 - edge_24h))
                or (short_sig and pos_24h <= edge_24h)
            ):
                skips["guard"] += 1
                continue

            side = "buy" if long_sig else "sell"
            b_type = ("vwap" if vwap_long else "bb") if side == "buy" else ("vwap" if vwap_short else "bb")

            entry = bar_open
            sl_dist = atr * (1.95 if side == "buy" else 2.05)
            tp_dist = min(entry * 0.015, sl_dist * tp_sl_mult)
            cur_risk = risk_pct_profit_lock if ((bal - start_bal) / start_bal >= 0.075) else risk_pct
            eff_sl = sl_dist + entry * (fee_maker + fee_taker + sl_slip)
            qty = min((bal * cur_risk) / eff_sl, (bal * max_leverage) / entry)

            pos = {
                "side": side,
                "branch_type": b_type,
                "entry": entry,
                "qty": qty,
                "sl_dist": sl_dist,
                "tp_dist": tp_dist,
                "sl": entry - sl_dist if side == "buy" else entry + sl_dist,
                "tp": entry + tp_dist if side == "buy" else entry - tp_dist,
                "be_moved": False,
                "trail_moved": False,
            }
            daily_trades += 1

    oos_ret = (bal - start_bal) / start_bal * 100.0
    wr = (wins / len(trades) * 100.0) if trades else 0.0
    pf = (
        sum(x for x in trades if x > 0) / abs(sum(x for x in trades if x < 0))
        if any(x < 0 for x in trades)
        else 99.0
    )
    return {
        "OOS%": f"{oos_ret:+.2f}%",
        "FinalBal": f"${bal:.2f}",
        "DayDD%": f"{max_day_dd * 100:.2f}%",
        "TotDD%": f"{max_tot_dd * 100:.2f}%",
        "WR%": f"{wr:.1f}%",
        "PF": f"{pf:.2f}",
        "Trades": f"{len(trades)} (BB:{branch_counts['bb']}/VWAP:{branch_counts['vwap']})",
        "Skips": str(skips),
        "Breaches": str(prop_breaches),
    }


if __name__ == "__main__":
    print("Загрузка 3600 свечей 15m (≈37.5 дней) с OKX...")
    data = fetch_okx_history(total_bars=3600)
    r_raw = run_wfo_simulation(data, mode="unfreeze_raw")
    r_v2 = run_wfo_simulation(data, mode="unfreeze_v2")

    print("\n| Метрика | Unfreeze Raw (текущий) | Unfreeze + Guardrails (v7.5.5) |")
    print("| :--- | :---: | :---: |")
    for k in ["OOS%", "FinalBal", "DayDD%", "TotDD%", "WR%", "PF", "Trades", "Skips", "Breaches"]:
        print(f"| **{k}** | {r_raw[k]} | {r_v2[k]} |")