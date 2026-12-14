import py_compile
import re
import shutil
from datetime import datetime
from pathlib import Path

TARGET = Path("bot_v7_5_1_prop.py")
if not TARGET.exists():
    raise FileNotFoundError(f"Файл {TARGET} не найден в текущей директории.")

ts = datetime.now().strftime("%Y%m%d_%H%M%S")
BACKUP = Path(f"bot_v7_5_1_prop.py.bak_v7_5_6_{ts}")
shutil.copy2(TARGET, BACKUP)
code = TARGET.read_text(encoding="utf-8")

# 1. Блок 3: возврат BB_STD = 2.2
code, n_bb = re.subn(r"BB_STD\s*=\s*[\d.]+", "BB_STD = 2.2", code, count=1)
assert n_bb == 1, "Не найден параметр BB_STD в Блоке 3"

# 2. Блок 5: калибровка раздельного объёма (0.45 / 1.0), RANGE_24H_EDGE_PCT = 0.16 и добавление VWAP_TREND_GAP_PCT = 0.005
code, n_vbb = re.subn(r"MIN_VOL_RATIO_BB\s*=\s*[\d.]+", "MIN_VOL_RATIO_BB = 0.45", code, count=1)
code, n_vvw = re.subn(r"MIN_VOL_RATIO_VWAP\s*=\s*[\d.]+", "MIN_VOL_RATIO_VWAP = 1.0", code, count=1)
code, n_rng = re.subn(r"RANGE_24H_EDGE_PCT\s*=\s*[\d.]+", "RANGE_24H_EDGE_PCT = 0.16", code, count=1)
assert n_vbb == 1 and n_vvw == 1 and n_rng == 1, "Не найдены пороги в Блоке 5 (MIN_VOL_RATIO_* / RANGE_24H_EDGE_PCT)"

if "VWAP_TREND_GAP_PCT" not in code:
    code = code.replace(
        "MIN_VOL_RATIO_VWAP = 1.0",
        "MIN_VOL_RATIO_VWAP = 1.0\nVWAP_TREND_GAP_PCT = 0.005          # строгий порог тренда ±0.5% для входов по VWAP",
        1,
    )

# 3. Блок 9: усиление веток vwap_long_price / vwap_short_price (тренд ±0.5%, строгий 1H тренд и Band Cap 0.45)
old_vwap_block = (
    '    vwap_long_price = (\n'
    '        trend == "up"\n'
    '        and trend_1h != "down"\n'
    '        and prev_close > vwap\n'
    '        and bullish_bar\n'
    '        and prev_c <= ma20 + (upper - ma20) * 0.55\n'
    '    )'
)
# Поддержка обоих вариантов имени переменной (prev_close / prev_c)
old_vwap_long = (
    '    vwap_long_price = (\n'
    '        trend == "up"\n'
    '        and trend_1h != "down"\n'
    '        and prev_close > vwap\n'
    '        and bullish_bar\n'
    '        and prev_close <= ma20 + (upper - ma20) * 0.55\n'
    '    )'
)
old_vwap_short = (
    '    vwap_short_price = (\n'
    '        trend == "down"\n'
    '        and trend_1h != "up"\n'
    '        and prev_close < vwap\n'
    '        and bearish_bar\n'
    '        and prev_close >= ma20 - (ma20 - lower) * 0.55\n'
    '    )'
)

new_vwap_long = (
    '    closes_15m = closed_ohlc["closes"]\n'
    '    sma20_15m = sum(closes_15m[-20:]) / 20.0\n'
    '    sma50_15m = sum(closes_15m[-50:]) / 50.0\n'
    '    strict_up_15m = sma20_15m > sma50_15m * (1.0 + VWAP_TREND_GAP_PCT)\n'
    '    strict_down_15m = sma20_15m < sma50_15m * (1.0 - VWAP_TREND_GAP_PCT)\n'
    '\n'
    '    vwap_long_price = (\n'
    '        strict_up_15m\n'
    '        and trend_1h == "up"\n'
    '        and prev_close > vwap\n'
    '        and bullish_bar\n'
    '        and prev_close <= ma20 + (upper - ma20) * 0.45\n'
    '    )'
)
new_vwap_short = (
    '    vwap_short_price = (\n'
    '        strict_down_15m\n'
    '        and trend_1h == "down"\n'
    '        and prev_close < vwap\n'
    '        and bearish_bar\n'
    '        and prev_close >= ma20 - (ma20 - lower) * 0.45\n'
    '    )'
)

assert old_vwap_long in code and old_vwap_short in code, (
    "Не найден блок vwap_long_price / vwap_short_price. Проверьте строки в evaluate_entry_signal()."
)
code = code.replace(old_vwap_long, new_vwap_long, 1).replace(old_vwap_short, new_vwap_short, 1)

TARGET.write_text(code, encoding="utf-8")
py_compile.compile(str(TARGET), doraise=True)
print(f"OK: Финальный гибридный патч v7.5.6 применён к {TARGET}. Бэкап: {BACKUP}. Синтаксис проверен.")