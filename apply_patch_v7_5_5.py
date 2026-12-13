import py_compile
import shutil
from datetime import datetime
from pathlib import Path

TARGET = Path("bot_v7_5_1_prop.py")
if not TARGET.exists():
    raise FileNotFoundError(f"Файл {TARGET} не найден в текущей директории.")

ts = datetime.now().strftime("%Y%m%d_%H%M%S")
BACKUP = Path(f"bot_v7_5_1_prop.py.bak_v7_5_5_{ts}")
shutil.copy2(TARGET, BACKUP)
code = TARGET.read_text(encoding="utf-8")

replacements = [
    # 1. Блок 2-3: обновление версии, BB_STD=2.15 и параметров ступенчатого трейлинга
    (
        "BB_STD = 2.05",
        "BB_STD = 2.15",
    ),
    (
        "BE_FEE_BUFFER_PCT = 0.00175",
        "BE_FEE_BUFFER_PCT = 0.00175\n"
        "STEP_TRAILING_RATIO = 1.35\n"
        "STEP_TRAILING_LOCK = 0.65",
    ),
    # 2. Блок 5: возврат порога объёма импульса VWAP до 0.95 (исключаем ложные пробои на низком объёме)
    (
        "MIN_VOL_RATIO_VWAP = 0.65",
        "MIN_VOL_RATIO_VWAP = 0.95",
    ),
    # 3. Блок 9: медианный объём (устойчивый к спайкам США) + откуп тенью BB + возврат наклона 1H для VWAP
    (
        "    avg_vol = sum(vols[-20:]) / 20.0",
        "    sorted_vols = sorted(vols[-20:])\n"
        "    avg_vol = (sorted_vols[9] + sorted_vols[10]) / 2.0  # медианный объём за 20 баров",
    ),
    (
        "    bb_long_price = prev_close <= lower and bullish_bar and not (trend == \"range\" and prev_close < lower * 0.996)\n"
        "    bb_short_price = prev_close >= upper and bearish_bar and not (trend == \"range\" and prev_close > upper * 1.004)",
        "    prev_high = float(closed_ohlc[\"highs\"][-1])\n"
        "    prev_low = float(closed_ohlc[\"lows\"][-1])\n"
        "    bar_rng_bb = max(prev_high - prev_low, 1e-9)\n"
        "    lower_wick_ratio = (min(prev_open, prev_close) - prev_low) / bar_rng_bb\n"
        "    upper_wick_ratio = (prev_high - max(prev_open, prev_close)) / bar_rng_bb\n"
        "    wick_long = (prev_low <= lower) and (prev_close > lower) and (lower_wick_ratio >= 0.40)\n"
        "    wick_short = (prev_high >= upper) and (prev_close < upper) and (upper_wick_ratio >= 0.40)\n"
        "    bb_long_price = (prev_close <= lower or wick_long) and bullish_bar and not (trend == \"range\" and prev_close < lower * 0.996)\n"
        "    bb_short_price = (prev_close >= upper or wick_short) and bearish_bar and not (trend == \"range\" and prev_close > upper * 1.004)",
    ),
    (
        "    bb_long = bb_long_price and vol_ok_bb\n"
        "    bb_short = bb_short_price and vol_ok_bb\n"
        "    vwap_long = vwap_long_price and vol_ok_vwap\n"
        "    vwap_short = vwap_short_price and vol_ok_vwap",
        "    bb_long = bb_long_price and vol_ok_bb\n"
        "    bb_short = bb_short_price and vol_ok_bb\n"
        "    vwap_long = vwap_long_price and vol_ok_vwap\n"
        "    vwap_short = vwap_short_price and vol_ok_vwap\n"
        "\n"
        "    sma20_1h = float(_MTF_1H_CACHE.get(\"sma20\", 0.0))\n"
        "    close_1h = float(_MTF_1H_CACHE.get(\"close\", 0.0))\n"
        "    if sma20_1h > 0:\n"
        "        if vwap_long and close_1h < sma20_1h:\n"
        "            filter_reason = \"slope_1h_bearish\"\n"
        "            vwap_long = False\n"
        "        if vwap_short and close_1h > sma20_1h:\n"
        "            filter_reason = \"slope_1h_bullish\"\n"
        "            vwap_short = False",
    ),
]

for idx, (old, new) in enumerate(replacements, 1):
    if old not in code:
        raise RuntimeError(f"Не найден фрагмент №{idx} для замены. Проверьте текущее состояние {TARGET}.")
    code = code.replace(old, new, 1)

# Опциональное добавление ступенчатого трейлинга в update_breakeven_and_trailing (если ещё не добавлен)
if "STEP_TRAILING_RATIO" in code and "trail_locked" not in code:
    be_long_anchor = 'pos["be_moved"] = True\n            save_state(stats)\n            out_msgs.append(\n                f"🛡 *БЕЗУБЫТОК АКТИВИРОВАН (LONG)*'
    if be_long_anchor in code:
        code = code.replace(
            '            return True\n    elif pos["side"] == "sell":',
            '            return True\n'
            '        if pos.get("be_moved") and not pos.get("trail_locked") and gain >= sl_dist * STEP_TRAILING_RATIO:\n'
            '            trail_px = round(entry_px + sl_dist * STEP_TRAILING_LOCK, 2)\n'
            '            if trail_px > cur_sl and bid >= (trail_px + safe_gap):\n'
            '                pos["sl"] = trail_px\n'
            '                pos["trail_locked"] = True\n'
            '                save_state(stats)\n'
            '                out_msgs.append(f"📈 *ТРЕЙЛИНГ-ФИКСАЦИЯ (LONG)*\\nSL подтянут в `${trail_px:.2f}` (+{STEP_TRAILING_LOCK}×SL).")\n'
            '                return True\n'
            '    elif pos["side"] == "sell":',
            1,
        )

# Расширение /diag текущим отношением объёма и границами BB (Блок 10)
diag_anchor = 'f"1H тренд: `{_MTF_1H_CACHE.get(\'trend\', \'range\')}`"'
if diag_anchor in code and "vol_ratio_live" not in code:
    code = code.replace(
        diag_anchor,
        'f"1H тренд: `{_MTF_1H_CACHE.get(\'trend\', \'range\')}` | Пороги Vol BB/VWAP: `{MIN_VOL_RATIO_BB}/{MIN_VOL_RATIO_VWAP}` | BB_STD: `{BB_STD}`"',
        1,
    )

TARGET.write_text(code, encoding="utf-8")
py_compile.compile(str(TARGET), doraise=True)
print(f"OK: Патч v7.5.5 применён к {TARGET}. Резервная копия: {BACKUP}. Синтаксис проверен.")