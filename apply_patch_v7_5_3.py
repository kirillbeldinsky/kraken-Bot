import py_compile
import shutil
from pathlib import Path

TARGET = Path("bot_v7_5_1_prop.py")
BACKUP = Path("bot_v7_5_1_prop.py.bak")

if not TARGET.exists():
    raise FileNotFoundError(f"Файл {TARGET} не найден в текущей директории.")

shutil.copy2(TARGET, BACKUP)
code = TARGET.read_text(encoding="utf-8")

replacements = [
    # 1. Блок 2: обновление версии
    (
        'VERSION = "v7.5.1-prop"',
        'VERSION = "v7.5.3-prop"',
    ),
    # 2. Блок 3: параметры ступенчатого трейлинга после BE+
    (
        "BE_FEE_BUFFER_PCT = 0.00175         # целевой буфер комиссий +0.175% для уровня безубытка",
        "BE_FEE_BUFFER_PCT = 0.00175         # целевой буфер комиссий +0.175% для уровня безубытка\n"
        "STEP_TRAILING_RATIO = 1.35          # активация фиксации прибыли при 1.35 * sl_dist\n"
        "STEP_TRAILING_LOCK = 0.65           # фиксация +0.65 * sl_dist при срабатывании ступени",
    ),
    # 3. Блок 5: повышение MIN_ATR_PCT с 0.00045 до 0.00065
    (
        "MIN_ATR_PCT = 0.00045",
        "MIN_ATR_PCT = 0.00065",
    ),
    # 4. Блок 6: расширение кэша 1H (добавляем close и sma20)
    (
        '_MTF_1H_CACHE = {"ts": 0.0, "trend": "range"}',
        '_MTF_1H_CACHE = {"ts": 0.0, "trend": "range", "close": 0.0, "sma20": 0.0}',
    ),
    # 5. Блок 8: сохранение close_1h и sma20_1h в get_trend_1h()
    (
        '    _MTF_1H_CACHE["ts"] = now\n'
        '    _MTF_1H_CACHE["trend"] = tr\n'
        "    return tr",
        '    _MTF_1H_CACHE["ts"] = now\n'
        '    _MTF_1H_CACHE["trend"] = tr\n'
        '    _MTF_1H_CACHE["close"] = float(closed_closes[-1])\n'
        '    _MTF_1H_CACHE["sma20"] = float(sma20_1h)\n'
        "    return tr",
    ),
    # 6. Блок 9: ступенчатый трейлинг после безубытка в update_breakeven_and_trailing()
    (
        '            out_msgs.append(\n'
        '                f"🛡 *БЕЗУБЫТОК АКТИВИРОВАН (LONG)*\\n"\n'
        '                f"Цена прошла `1.0×SL` (`+${gain:.2f}`).\\n"\n'
        '                f"SL перенесён в `${be_px:.2f}` (передвиньте SL в терминале!)."\n'
        '            )\n'
        '            return True\n'
        '    elif pos["side"] == "sell":\n'
        '        gain = entry_px - ask\n'
        '        be_px = round(entry_px - be_offset, 2)\n'
        '        if gain >= sl_dist * BE_TRIGGER_RATIO and be_px < cur_sl and ask <= (be_px - safe_gap):\n'
        '            pos["sl"] = be_px\n'
        '            pos["be_moved"] = True\n'
        '            save_state(stats)\n'
        '            out_msgs.append(\n'
        '                f"🛡 *БЕЗУБЫТОК АКТИВИРОВАН (SHORT)*\\n"\n'
        '                f"Цена прошла `1.0×SL` (`+${gain:.2f}`).\\n"\n'
        '                f"SL перенесён в `${be_px:.2f}` (передвиньте SL в терминале!)."\n'
        '            )\n'
        '            return True',
        '            out_msgs.append(\n'
        '                f"🛡 *БЕЗУБЫТОК АКТИВИРОВАН (LONG)*\\n"\n'
        '                f"Цена прошла `1.0×SL` (`+${gain:.2f}`).\\n"\n'
        '                f"SL перенесён в `${be_px:.2f}` (передвиньте SL в терминале!)."\n'
        '            )\n'
        '            return True\n'
        '        if pos.get("be_moved") and not pos.get("trail_locked") and gain >= sl_dist * STEP_TRAILING_RATIO:\n'
        '            trail_px = round(entry_px + sl_dist * STEP_TRAILING_LOCK, 2)\n'
        '            if trail_px > cur_sl and bid >= (trail_px + safe_gap):\n'
        '                pos["sl"] = trail_px\n'
        '                pos["trail_locked"] = True\n'
        '                save_state(stats)\n'
        '                out_msgs.append(\n'
        '                    f"📈 *ТРЕЙЛИНГ-ФИКСАЦИЯ (LONG)*\\n"\n'
        '                    f"Цена прошла `{STEP_TRAILING_RATIO}×SL` (`+${gain:.2f}`).\\n"\n'
        '                    f"SL подтянут в `${trail_px:.2f}` (+{STEP_TRAILING_LOCK}×SL)."\n'
        '                )\n'
        '                return True\n'
        '    elif pos["side"] == "sell":\n'
        '        gain = entry_px - ask\n'
        '        be_px = round(entry_px - be_offset, 2)\n'
        '        if gain >= sl_dist * BE_TRIGGER_RATIO and be_px < cur_sl and ask <= (be_px - safe_gap):\n'
        '            pos["sl"] = be_px\n'
        '            pos["be_moved"] = True\n'
        '            save_state(stats)\n'
        '            out_msgs.append(\n'
        '                f"🛡 *БЕЗУБЫТОК АКТИВИРОВАН (SHORT)*\\n"\n'
        '                f"Цена прошла `1.0×SL` (`+${gain:.2f}`).\\n"\n'
        '                f"SL перенесён в `${be_px:.2f}` (передвиньте SL в терминале!)."\n'
        '            )\n'
        '            return True\n'
        '        if pos.get("be_moved") and not pos.get("trail_locked") and gain >= sl_dist * STEP_TRAILING_RATIO:\n'
        '            trail_px = round(entry_px - sl_dist * STEP_TRAILING_LOCK, 2)\n'
        '            if trail_px < cur_sl and ask <= (trail_px - safe_gap):\n'
        '                pos["sl"] = trail_px\n'
        '                pos["trail_locked"] = True\n'
        '                save_state(stats)\n'
        '                out_msgs.append(\n'
        '                    f"📈 *ТРЕЙЛИНГ-ФИКСАЦИЯ (SHORT)*\\n"\n'
        '                    f"Цена прошла `{STEP_TRAILING_RATIO}×SL` (`+${gain:.2f}`).\\n"\n'
        '                    f"SL подтянут в `${trail_px:.2f}` (+{STEP_TRAILING_LOCK}×SL)."\n'
        '                )\n'
        '                return True',
    ),
    # 7. Блок 9: фильтр наклона 1H для VWAP-ветки в evaluate_entry_signal()
    (
        '    if long_sig and trend_1h == "down":\n'
        '        filter_reason = "mtf_1h_down"\n'
        '        long_sig = False\n'
        '    if short_sig and trend_1h == "up":\n'
        '        filter_reason = "mtf_1h_up"\n'
        '        short_sig = False',
        '    if long_sig and trend_1h == "down":\n'
        '        filter_reason = "mtf_1h_down"\n'
        '        long_sig = False\n'
        '    if short_sig and trend_1h == "up":\n'
        '        filter_reason = "mtf_1h_up"\n'
        '        short_sig = False\n'
        '\n'
        '    sma20_1h = float(_MTF_1H_CACHE.get("sma20", 0.0))\n'
        '    close_1h = float(_MTF_1H_CACHE.get("close", 0.0))\n'
        '    if sma20_1h > 0:\n'
        '        if vwap_long and long_sig and close_1h < sma20_1h:\n'
        '            filter_reason = "slope_1h_bearish"\n'
        '            long_sig = False\n'
        '        if vwap_short and short_sig and close_1h > sma20_1h:\n'
        '            filter_reason = "slope_1h_bullish"\n'
        '            short_sig = False',
    ),
]

for idx, (old, new) in enumerate(replacements, 1):
    if old not in code:
        raise RuntimeError(f"Не найден фрагмент №{idx} для замены. Проверьте версию исходного файла.")
    code = code.replace(old, new, 1)

TARGET.write_text(code, encoding="utf-8")
py_compile.compile(str(TARGET), doraise=True)
print(f"OK: Патч v7.5.3-prop применён к {TARGET}. Резервная копия: {BACKUP}. Синтаксис проверен.")