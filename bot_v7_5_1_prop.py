import asyncio
import json
import logging
import os
import time
import uuid
from datetime import datetime, date, timezone
import requests
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

load_dotenv()

### --- CONFIG & PATHS ---
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = str(os.getenv("TELEGRAM_CHAT_ID", ""))
STATE_FILE = "bot_state_prop.json"
TRADES_HISTORY_FILE = "trades_history.jsonl"
LOG_FILE = "bot.log"

VERSION = "v7.5.1-prop"
SYMBOL = "BTC/USDT"
EXCHANGE_SYMBOL = "BTC-USDT-SWAP"
TIMEFRAME = 15
LIMIT = 120

PROP_START_BALANCE = float(os.getenv("PROP_START_BALANCE", "5000.0"))
HYRO_PAT_TOKEN = os.getenv("HYRO_PAT_TOKEN", "")

### --- RISK & STRATEGY PARAMETERS ---
START_BALANCE = PROP_START_BALANCE
RISK_PCT = 0.006                    # снижено с 0.008 до 0.006 (~$30 риск при $5,000)
RISK_PCT_PROFIT_LOCK = 0.004        # снижение риска после +7.5% профита
MAX_LEVERAGE = 1.90                 # запас под лимит номинала <= 2.0x Allocation

BB_PERIOD = 20
BB_STD = 2.2
VWAP_PERIOD = 20
ATR_PERIOD = 14
ATR_MULTIPLIER = 1.8

TAKE_PROFIT_PCT = 0.015             # потолок TP +1.5%
TP_SL_MULT = 2.0                    # адаптивный TP = min(1.5%, 2.0 * sl_dist)
BE_TRIGGER_RATIO = 1.0              # перевод SL в безубыток+ при прохождении 1.0 * sl_dist
BE_FEE_BUFFER_PCT = 0.00175         # буфер комиссий +0.175% для уровня безубытка
TRAILING_STEP_ATR = 0.5

### --- EXECUTION & FEES ---
EXECUTION_MODE = os.getenv("TRADE_MODE", "manual").lower()
FEE_MAKER = 0.0002
FEE_TAKER = 0.00055
FEE_PCT = FEE_TAKER
SL_SLIPPAGE_BUFFER = 0.0010
LIMIT_ORDER_TTL_SEC = 900           # 15 минут на подтверждение / исполнение карточки
LIMIT_PRICE_OFFSET = 0.0
MANUAL_ENTRY_MAX_DEV_PCT = 0.0008   # макс. отклонение ручного входа от сигнальной цены (0.08% / ~$38)

### --- FILTERS & CIRCUIT BREAKERS ---
MIN_ATR_PCT = 0.00045
TREND_FILTER = True
RANGE_24H_EDGE_PCT = 0.18
EOD_NO_NEW_START_MIN = 22 * 60 + 30  # 22:30 UTC
EOD_NO_NEW_END_MIN = 15              # 00:15 UTC

COOLDOWN_HOURS = 4
TP_COOLDOWN_HOURS = 2.0
MAX_TRADES_PER_DAY = 3

MAX_CONSECUTIVE_STOPS = 2
MAX_CROSS_DAY_STOPS = 2             # стоп-кран после 2 стопов подряд даже на стыке суток
CROSS_DAY_CB_HOURS = 12

PROP_MAX_DAILY_LOSS_PCT = 0.03
PROP_SAFE_DAILY_STOP_PCT = 0.022
PROP_MAX_TOTAL_LOSS_PCT = 0.05
PROP_SAFE_TOTAL_STOP_PCT = 0.041
PROP_CONSISTENCY_DAY_CAP_PCT = 0.0375

BB_EXPANSION_MAX = 1.35
IMPULSE_BAR_ATR_MAX = 2.2
MAX_FUNDING_LONG = 0.0003
MIN_FUNDING_SHORT = -0.0003

### --- LOGGING & TELEGRAM INIT ---
logging.root.handlers.clear()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
    ],
)
logging.getLogger("httpx").setLevel(logging.WARNING)

STOP_EVENT = asyncio.Event()
_MTF_1H_CACHE = {"ts": 0.0, "trend": "range"}


def send_telegram(text: str) -> None:
    if not TELEGRAM_TOKEN or not CHAT_ID:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={"chat_id": CHAT_ID, "text": text, "parse_mode": "Markdown"},
            timeout=8,
        )
    except Exception as e:
        logging.error(f"Telegram send error: {e}")


### --- STATE & TRADE HISTORY ---
def default_state() -> dict:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return {
        "balance": START_BALANCE,
        "day_start_balance": START_BALANCE,
        "peak_balance": START_BALANCE,
        "total_trades": 0,
        "total_wins": 0,
        "total_pnl": 0.0,
        "daily_trades": 0,
        "daily_pnl": 0.0,
        "daily_stop_streak": 0,
        "consecutive_stops": 0,
        "last_day": today,
        "last_stop_time": 0.0,
        "last_tp_time": 0.0,
        "last_exit_price": 0.0,
        "last_exit_time": 0.0,
        "last_loop_ts": 0.0,
        "last_skip_reason": "",
        "skip_counts": {},
        "pending_order": None,
        "open_position": None,
    }


def load_state() -> dict:
    base = default_state()
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            base.update(data)
        except Exception as e:
            logging.error(f"Error loading state: {e}")
    return base


def save_state(state: dict, state_path: str = STATE_FILE) -> None:
    tmp_path = f"{state_path}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, state_path)
    except Exception as e:
        logging.error(f"Error saving state: {e}")
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def append_trade_history(record: dict) -> None:
    try:
        with open(TRADES_HISTORY_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
    except Exception as e:
        logging.error(f"Error appending trade history: {e}")


def record_skip(stats: dict, reason: str) -> None:
    stats["last_skip_reason"] = reason
    counts = stats.setdefault("skip_counts", {})
    counts[reason] = int(counts.get(reason, 0)) + 1


def finalize_trade_close(stats: dict, exit_price: float, reason: str, fee_rate: float = FEE_TAKER) -> float:
    pos = stats.get("open_position")
    if not pos:
        return 0.0

    side = pos["side"]
    entry = float(pos["entry"])
    qty = float(pos["qty"])
    now_ts = time.time()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    if stats.get("last_day") != today:
        stats["last_day"] = today
        stats["day_start_balance"] = float(stats["balance"])
        stats["daily_trades"] = 0
        stats["daily_pnl"] = 0.0
        stats["daily_stop_streak"] = 0

    gross_pnl = (exit_price - entry) * qty if side == "buy" else (entry - exit_price) * qty
    fee_cost = (entry * qty * FEE_MAKER) + (exit_price * qty * fee_rate)
    net_pnl = gross_pnl - fee_cost

    stats["balance"] = round(float(stats["balance"]) + net_pnl, 4)
    stats["peak_balance"] = max(float(stats.get("peak_balance", START_BALANCE)), stats["balance"])
    stats["total_trades"] = int(stats.get("total_trades", 0)) + 1
    stats["total_wins"] = int(stats.get("total_wins", 0)) + (1 if net_pnl > 0 else 0)
    stats["total_pnl"] = round(float(stats.get("total_pnl", 0.0)) + net_pnl, 4)
    stats["daily_pnl"] = round(float(stats.get("daily_pnl", 0.0)) + net_pnl, 4)
    stats["last_exit_price"] = float(exit_price)
    stats["last_exit_time"] = now_ts
    stats["open_position"] = None

    is_stop = reason == "SL" or net_pnl < 0
    if is_stop:
        stats["last_stop_time"] = now_ts
        stats["daily_stop_streak"] = int(stats.get("daily_stop_streak", 0)) + 1
        stats["consecutive_stops"] = int(stats.get("consecutive_stops", 0)) + 1
    else:
        stats["last_tp_time"] = now_ts
        stats["daily_stop_streak"] = 0
        stats["consecutive_stops"] = 0

    save_state(stats)
    append_trade_history({
        "ts": now_ts,
        "utc": datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat(),
        "version": VERSION,
        "symbol": SYMBOL,
        "branch": pos.get("branch", "unknown"),
        "side": side,
        "entry": entry,
        "exit": exit_price,
        "qty": qty,
        "sl": pos.get("sl"),
        "tp": pos.get("tp"),
        "gross_pnl": round(gross_pnl, 4),
        "fee_cost": round(fee_cost, 4),
        "net_pnl": round(net_pnl, 4),
        "balance_after": stats["balance"],
        "reason": reason,
        "consecutive_stops": stats["consecutive_stops"],
    })

    icon = "✅" if net_pnl >= 0 else "🛑"
    logging.info(f"CLOSED {side.upper()} ({reason}) | exit={exit_price:.2f} | net={net_pnl:+.2f} | bal={stats['balance']:.2f}")
    send_telegram(
        f"{icon} *ПОЗИЦИЯ ЗАКРЫТА ({reason})*\n"
        f"Сторона: `{side.upper()}` | Объём: `{qty}` BTC\n"
        f"Вход: `${entry:.2f}` → Выход: `${exit_price:.2f}`\n"
        f"Чистый PnL: `${net_pnl:+.2f}` | Баланс: `${stats['balance']:.2f}`\n"
        f"Серия стопов: `{stats['consecutive_stops']}/{MAX_CROSS_DAY_STOPS}`"
    )
    return net_pnl


### --- MARKET DATA & INDICATORS ---
def get_ohlc(symbol: str = EXCHANGE_SYMBOL, interval: int = TIMEFRAME, limit: int = LIMIT) -> dict:
    bar_map = {15: "15m", 60: "1H", 240: "4H"}
    bar = bar_map.get(interval, "15m")
    try:
        r = requests.get(
            "https://www.okx.com/api/v5/market/candles",
            params={"instId": symbol, "bar": bar, "limit": str(limit)},
            timeout=8,
        )
        data = r.json().get("data", [])
        if data:
            rows = list(reversed(data))
            return {
                "ts": [int(x[0]) / 1000.0 for x in rows],
                "opens": [float(x[1]) for x in rows],
                "highs": [float(x[2]) for x in rows],
                "lows": [float(x[3]) for x in rows],
                "closes": [float(x[4]) for x in rows],
                "volumes": [float(x[5]) for x in rows],
            }
    except Exception as e:
        logging.warning(f"OKX OHLC error ({bar}): {e}")
    return {}


def get_ticker(symbol: str = EXCHANGE_SYMBOL) -> dict:
    try:
        r = requests.get(
            "https://www.okx.com/api/v5/market/ticker",
            params={"instId": symbol},
            timeout=6,
        )
        data = r.json().get("data", [])
        if data:
            d = data[0]
            return {"bid": float(d["bidPx"]), "ask": float(d["askPx"]), "last": float(d["last"])}
    except Exception as e:
        logging.warning(f"OKX ticker error: {e}")
    return {}


def get_derivatives_data(symbol: str = EXCHANGE_SYMBOL) -> float:
    try:
        r = requests.get(
            "https://www.okx.com/api/v5/public/funding-rate",
            params={"instId": symbol},
            timeout=6,
        )
        data = r.json().get("data", [])
        if data:
            return float(data[0]["fundingRate"])
    except Exception:
        pass
    try:
        r = requests.get(
            "https://api.bybit.com/v5/market/tickers",
            params={"category": "linear", "symbol": "BTCUSDT"},
            timeout=6,
        )
        lst = r.json().get("result", {}).get("list", [])
        if lst:
            return float(lst[0]["fundingRate"])
    except Exception:
        pass
    return 0.0


def get_bb(closed_ohlc: dict, period: int = BB_PERIOD, std_mult: float = BB_STD):
    closes = closed_ohlc["closes"]
    window = closes[-period:]
    ma20 = sum(window) / period
    var = sum((x - ma20) ** 2 for x in window) / period
    std = var ** 0.5
    return ma20, ma20 + std_mult * std, ma20 - std_mult * std


def get_vwap(closed_ohlc: dict, period: int = VWAP_PERIOD) -> float:
    highs = closed_ohlc["highs"][-period:]
    lows = closed_ohlc["lows"][-period:]
    closes = closed_ohlc["closes"][-period:]
    vols = closed_ohlc["volumes"][-period:]
    tot_vol = sum(vols)
    if tot_vol <= 0:
        return closes[-1]
    pv = sum(((h + l + c) / 3.0) * v for h, l, c, v in zip(highs, lows, closes, vols))
    return pv / tot_vol


def get_atr(closed_ohlc: dict, period: int = ATR_PERIOD) -> float:
    highs = closed_ohlc["highs"]
    lows = closed_ohlc["lows"]
    closes = closed_ohlc["closes"]
    trs = []
    for i in range(1, len(closes)):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        trs.append(tr)
    if len(trs) < period:
        return 0.0
    return sum(trs[-period:]) / period


def get_trend(closed_ohlc: dict) -> str:
    closes = closed_ohlc["closes"]
    if len(closes) < 50:
        return "range"
    sma20 = sum(closes[-20:]) / 20.0
    sma50 = sum(closes[-50:]) / 50.0
    if sma20 > sma50 * 1.003:
        return "up"
    if sma20 < sma50 * 0.997:
        return "down"
    return "range"


def get_trend_1h() -> str:
    now = time.time()
    if now - _MTF_1H_CACHE["ts"] < 300:
        return _MTF_1H_CACHE["trend"]
    raw_1h = get_ohlc(interval=60, limit=65)
    if not raw_1h or len(raw_1h.get("closes", [])) < 52:
        return _MTF_1H_CACHE["trend"]
    closed_closes = raw_1h["closes"][:-1]
    sma20_1h = sum(closed_closes[-20:]) / 20.0
    sma50_1h = sum(closed_closes[-50:]) / 50.0
    if sma20_1h < sma50_1h * 0.997:
        tr = "down"
    elif sma20_1h > sma50_1h * 1.003:
        tr = "up"
    else:
        tr = "range"
    _MTF_1H_CACHE["ts"] = now
    _MTF_1H_CACHE["trend"] = tr
    return tr


def get_24h_range_metrics(closed_ohlc: dict, price: float, bars_24h: int = 96):
    highs = closed_ohlc.get("highs", [])
    lows = closed_ohlc.get("lows", [])
    if len(highs) < 20 or len(lows) < 20:
        return None, None, 0.5
    high_24h = max(highs[-bars_24h:])
    low_24h = min(lows[-bars_24h:])
    rng = high_24h - low_24h
    if rng <= 0:
        return high_24h, low_24h, 0.5
    return high_24h, low_24h, (price - low_24h) / rng


def is_volatility_expanding(closed_ohlc: dict, atr: float) -> bool:
    highs = closed_ohlc["highs"]
    lows = closed_ohlc["lows"]
    closes = closed_ohlc["closes"]
    if len(closes) < 35 or atr <= 0:
        return False
    if (highs[-1] - lows[-1]) > atr * IMPULSE_BAR_ATR_MAX:
        return True
    widths = []
    for k in range(10):
        idx = len(closes) - k
        w_slice = closes[idx - BB_PERIOD : idx]
        m = sum(w_slice) / BB_PERIOD
        s = (sum((x - m) ** 2 for x in w_slice) / BB_PERIOD) ** 0.5
        widths.append(2.0 * BB_STD * s)
    avg_w = sum(widths[1:]) / len(widths[1:])
    return avg_w > 0 and (widths[0] / avg_w) > BB_EXPANSION_MAX


def is_eod_no_entry_window() -> bool:
    now_utc = datetime.now(timezone.utc)
    cur_min = now_utc.hour * 60 + now_utc.minute
    return cur_min >= EOD_NO_NEW_START_MIN or cur_min < EOD_NO_NEW_END_MIN


### --- POSITION MANAGEMENT & SIGNALS ---
def update_breakeven_and_trailing(stats: dict, pos: dict, bid: float, ask: float) -> bool:
    entry_px = float(pos["entry"])
    cur_sl = float(pos["sl"])
    sl_dist = float(pos.get("initial_sl_dist", abs(entry_px - cur_sl)))
    if sl_dist <= 0:
        return False

    if pos["side"] == "buy":
        gain = bid - entry_px
        be_px = round(entry_px * (1.0 + BE_FEE_BUFFER_PCT), 2)
        if gain >= sl_dist * BE_TRIGGER_RATIO and be_px > cur_sl:
            pos["sl"] = be_px
            pos["be_moved"] = True
            save_state(stats)
            send_telegram(
                f"🛡 *БЕЗУБЫТОК АКТИВИРОВАН (LONG)*\n"
                f"Цена прошла `1.0×SL` (`+${gain:.2f}`).\n"
                f"SL перенесён в `${be_px:.2f}` (передвиньте SL в терминале!)."
            )
            return True
    elif pos["side"] == "sell":
        gain = entry_px - ask
        be_px = round(entry_px * (1.0 - BE_FEE_BUFFER_PCT), 2)
        if gain >= sl_dist * BE_TRIGGER_RATIO and be_px < cur_sl:
            pos["sl"] = be_px
            pos["be_moved"] = True
            save_state(stats)
            send_telegram(
                f"🛡 *БЕЗУБЫТОК АКТИВИРОВАН (SHORT)*\n"
                f"Цена прошла `1.0×SL` (`+${gain:.2f}`).\n"
                f"SL перенесён в `${be_px:.2f}` (передвиньте SL в терминале!)."
            )
            return True
    return False


def manage_open_position(stats: dict, ticker: dict) -> bool:
    pos = stats.get("open_position")
    if not pos:
        return False

    bid = float(ticker["bid"])
    ask = float(ticker["ask"])
    sl = float(pos["sl"])
    tp = float(pos["tp"])

    # Контроль дневной и общей просадки проп-счёта по плавающему эквити
    unrealized = (bid - float(pos["entry"])) * float(pos["qty"]) if pos["side"] == "buy" else (float(pos["entry"]) - ask) * float(pos["qty"])
    cur_equity = float(stats["balance"]) + unrealized
    day_dd = (float(stats["day_start_balance"]) - cur_equity) / float(stats["day_start_balance"])
    tot_dd = (START_BALANCE - cur_equity) / START_BALANCE

    if day_dd >= PROP_SAFE_DAILY_STOP_PCT or tot_dd >= PROP_SAFE_TOTAL_STOP_PCT:
        exit_px = bid if pos["side"] == "buy" else ask
        finalize_trade_close(stats, exit_px, "PROP_DD_GUARD", FEE_TAKER)
        return True

    update_breakeven_and_trailing(stats, pos, bid, ask)
    sl = float(pos["sl"])

    if pos["side"] == "buy":
        if bid <= sl:
            finalize_trade_close(stats, bid, "SL", FEE_TAKER)
            return True
        if bid >= tp:
            finalize_trade_close(stats, tp, "TP", FEE_MAKER)
            return True
    else:
        if ask >= sl:
            finalize_trade_close(stats, ask, "SL", FEE_TAKER)
            return True
        if ask <= tp:
            finalize_trade_close(stats, tp, "TP", FEE_MAKER)
            return True
    return False


def manage_pending_order(stats: dict, ticker: dict) -> None:
    pending = stats.get("pending_order")
    if not pending:
        return
    if time.time() - float(pending["created_ts"]) > LIMIT_ORDER_TTL_SEC:
        stats["pending_order"] = None
        save_state(stats)
        send_telegram("⌛ Карточка входа истекла (15 мин) и была снята.")


def evaluate_entry_signal(stats: dict, closed_ohlc: dict, ticker: dict) -> None:
    if stats.get("open_position") or stats.get("pending_order"):
        return

    now_ts = time.time()
    # Серийный стоп-кран (2 стопа подряд)
    if int(stats.get("consecutive_stops", 0)) >= MAX_CROSS_DAY_STOPS:
        if now_ts - float(stats.get("last_stop_time", 0.0)) < CROSS_DAY_CB_HOURS * 3600:
            record_skip(stats, "cross_day_cb")
            return
        stats["consecutive_stops"] = 0
        save_state(stats)

    if int(stats.get("daily_trades", 0)) >= MAX_TRADES_PER_DAY:
        record_skip(stats, "max_daily_trades")
        return

    if is_eod_no_entry_window():
        record_skip(stats, "eod_no_new_entry_utc")
        return

    if now_ts - float(stats.get("last_stop_time", 0.0)) < COOLDOWN_HOURS * 3600:
        record_skip(stats, "stop_cooldown")
        return

    if now_ts - float(stats.get("last_tp_time", 0.0)) < TP_COOLDOWN_HOURS * 3600:
        record_skip(stats, "tp_cooldown")
        return

    closes = closed_ohlc["closes"]
    opens = closed_ohlc["opens"]
    vols = closed_ohlc["volumes"]
    prev_close = closes[-1]
    prev_open = opens[-1]
    last_vol = vols[-1]
    avg_vol = sum(vols[-20:]) / 20.0

    atr = get_atr(closed_ohlc, ATR_PERIOD)
    if atr <= 0 or (atr / prev_close) < MIN_ATR_PCT:
        record_skip(stats, "low_atr")
        return

    if last_vol < avg_vol * 0.55:
        record_skip(stats, "low_vol")
        return

    ma20, upper, lower = get_bb(closed_ohlc, BB_PERIOD, BB_STD)
    vwap = get_vwap(closed_ohlc, VWAP_PERIOD)
    trend = get_trend(closed_ohlc)
    trend_1h = get_trend_1h()
    vol_exp = is_volatility_expanding(closed_ohlc, atr)
    funding = get_derivatives_data()

    bullish_bar = prev_close > prev_open
    bearish_bar = prev_close < prev_open

    bb_long = (prev_close <= lower) and bullish_bar and not (trend == "range" and prev_close < lower * 0.996)
    bb_short = (prev_close >= upper) and bearish_bar and not (trend == "range" and prev_close > upper * 1.004)

    vwap_long = (
        (trend == "up")
        and (prev_close > vwap)
        and bullish_bar
        and (last_vol > avg_vol)
        and (prev_close <= ma20 + (upper - ma20) * 0.45)
    )
    vwap_short = (
        (trend == "down")
        and (prev_close < vwap)
        and bearish_bar
        and (last_vol > avg_vol)
        and (prev_close >= ma20 - (ma20 - lower) * 0.45)
    )

    long_sig = ((bb_long and not vol_exp) or vwap_long) and (trend_1h != "down")
    short_sig = ((bb_short and not vol_exp) or vwap_short) and (trend_1h != "up")

    if TREND_FILTER and trend == "up":
        short_sig = False
    if TREND_FILTER and trend == "down":
        long_sig = False

    high_24h, low_24h, pos_24h = get_24h_range_metrics(closed_ohlc, prev_close, bars_24h=96)
    if short_sig and pos_24h <= RANGE_24H_EDGE_PCT:
        record_skip(stats, "near_24h_low")
        short_sig = False
    if long_sig and pos_24h >= (1.0 - RANGE_24H_EDGE_PCT):
        record_skip(stats, "near_24h_high")
        long_sig = False

    if long_sig and funding > MAX_FUNDING_LONG:
        record_skip(stats, "high_funding_long")
        long_sig = False
    if short_sig and funding < MIN_FUNDING_SHORT:
        record_skip(stats, "low_funding_short")
        short_sig = False

    if not long_sig and not short_sig:
        record_skip(stats, "no_signal")
        return

    side = "buy" if long_sig else "sell"
    branch = ("vwap_long" if vwap_long else "bb_long") if side == "buy" else ("vwap_short" if vwap_short else "bb_short")
    entry_px = float(ticker["bid"]) if side == "buy" else float(ticker["ask"])

    if side == "buy":
        sl_dist = atr * (ATR_MULTIPLIER + 0.15)
        sl_px = round(entry_px - sl_dist, 2)
        tp_dist = min(entry_px * TAKE_PROFIT_PCT, sl_dist * TP_SL_MULT)
        tp_px = round(entry_px + tp_dist, 2)
    else:
        sl_dist = atr * (ATR_MULTIPLIER + 0.25)
        sl_px = round(entry_px + sl_dist, 2)
        tp_dist = min(entry_px * TAKE_PROFIT_PCT, sl_dist * TP_SL_MULT)
        tp_px = round(entry_px - tp_dist, 2)

    bal = float(stats["balance"])
    profit_pct = (bal - START_BALANCE) / START_BALANCE
    cur_risk_pct = RISK_PCT_PROFIT_LOCK if profit_pct >= 0.075 else RISK_PCT
    risk_usd = bal * cur_risk_pct
    eff_sl_dist = sl_dist + entry_px * (FEE_MAKER + FEE_TAKER + SL_SLIPPAGE_BUFFER)

    qty_by_risk = risk_usd / eff_sl_dist
    qty_by_lev = (bal * MAX_LEVERAGE) / entry_px
    qty = round(min(qty_by_risk, qty_by_lev), 3)
    if qty <= 0:
        record_skip(stats, "zero_qty")
        return

    est_loss = round(qty * eff_sl_dist, 2)
    est_profit = round(qty * (tp_dist - entry_px * (FEE_MAKER * 2)), 2)

    stats["pending_order"] = {
        "id": str(uuid.uuid4())[:8],
        "side": side,
        "branch": branch,
        "signal_price": entry_px,
        "qty": qty,
        "sl": sl_px,
        "tp": tp_px,
        "initial_sl_dist": round(sl_dist, 2),
        "created_ts": now_ts,
    }
    save_state(stats)

    dir_label = "LONG 🟢" if side == "buy" else "SHORT 🔴"
    send_telegram(
        f"🎯 *СИГНАЛ {dir_label} ({branch})* [{VERSION}]\n"
        f"Цена карточки: `${entry_px:.2f}` (допуск `/confirm` ≤ `±${entry_px * MANUAL_ENTRY_MAX_DEV_PCT:.1f}`)\n"
        f"Объём: `{qty}` BTC | Номинал: `${qty * entry_px:.0f}`\n"
        f"SL: `${sl_px:.2f}` (`-${est_loss:.2f}`) | TP: `${tp_px:.2f}` (`+${est_profit:.2f}`)\n"
        f"Безубыток+ при прохождении `1×SL` (`${sl_dist:.1f}`).\n"
        f"Отправьте `/confirm` после открытия ордера (или `/confirm <цена>`)."
    )


### --- TELEGRAM COMMANDS & MAIN LOOP ---
async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    stats = load_state()
    wr = (stats["total_wins"] / stats["total_trades"] * 100.0) if stats["total_trades"] > 0 else 0.0
    await update.message.reply_text(
        f"📊 *Stats {SYMBOL} {VERSION}*\n"
        f"Баланс: `${stats['balance']:.2f}` (PnL: `${stats['total_pnl']:+.2f}`)\n"
        f"Сделок: `{stats['total_trades']}` | WinRate: `{wr:.1f}%`\n"
        f"Сегодня: `{stats['daily_trades']}/{MAX_TRADES_PER_DAY}` | Дневной PnL: `${stats['daily_pnl']:+.2f}`\n"
        f"Серия стопов: `{stats['consecutive_stops']}/{MAX_CROSS_DAY_STOPS}`",
        parse_mode="Markdown",
    )


async def cmd_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    stats = load_state()
    pending = stats.get("pending_order")
    if not pending:
        await update.message.reply_text("Нет активной карточки сигнала для подтверждения.")
        return

    ticker = get_ticker()
    mkt_px = float(ticker.get("bid" if pending["side"] == "buy" else "ask", pending["signal_price"]))
    force = False
    actual_entry = mkt_px

    if context.args:
        if context.args[0].lower() == "force":
            force = True
        else:
            try:
                actual_entry = float(context.args[0])
            except ValueError:
                await update.message.reply_text("Использование: `/confirm` или `/confirm 47450.0` или `/confirm force`", parse_mode="Markdown")
                return

    sig_px = float(pending["signal_price"])
    dev_pct = (actual_entry - sig_px) / sig_px if pending["side"] == "buy" else (sig_px - actual_entry) / sig_px

    if not force and dev_pct > MANUAL_ENTRY_MAX_DEV_PCT:
        await update.message.reply_text(
            f"⚠️ *ОТКЛОНЕНИЕ ЦЕНЫ ВХОДА СЛИШКОМ ВЕЛИКО*\n"
            f"Сигнал: `${sig_px:.2f}` | Факт/рынок: `${actual_entry:.2f}` (`+{dev_pct * 100:.2f}%`).\n"
            f"Это съедает >25% стоп-лосса. Дождитесь отката к `${sig_px:.2f}` или введите `/confirm force`.",
            parse_mode="Markdown",
        )
        return

    stats["open_position"] = {
        "side": pending["side"],
        "branch": pending["branch"],
        "entry": actual_entry,
        "qty": pending["qty"],
        "sl": pending["sl"],
        "tp": pending["tp"],
        "initial_sl_dist": pending["initial_sl_dist"],
        "opened_ts": time.time(),
        "be_moved": False,
    }
    stats["pending_order"] = None
    stats["daily_trades"] = int(stats.get("daily_trades", 0)) + 1
    save_state(stats)

    await update.message.reply_text(
        f"✅ Позиция `{pending['side'].upper()}` подтверждена по `${actual_entry:.2f}` (`{pending['qty']}` BTC).\n"
        f"SL: `${pending['sl']:.2f}` | TP: `${pending['tp']:.2f}`",
        parse_mode="Markdown",
    )


async def cmd_close(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    stats = load_state()
    pos = stats.get("open_position")
    if not pos:
        await update.message.reply_text("Открытой позиции нет.")
        return
    ticker = get_ticker()
    exit_px = float(ticker.get("bid" if pos["side"] == "buy" else "ask", pos["entry"]))
    if context.args:
        try:
            exit_px = float(context.args[0])
        except ValueError:
            pass
    finalize_trade_close(stats, exit_px, "MANUAL_CLOSE", FEE_TAKER)


async def cmd_sync(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("Укажите баланс: `/sync 5000`", parse_mode="Markdown")
        return
    stats = load_state()
    new_bal = float(context.args[0])
    stats["balance"] = new_bal
    stats["day_start_balance"] = new_bal
    save_state(stats)
    await update.message.reply_text(f"Баланс синхронизирован: `${new_bal:.2f}`", parse_mode="Markdown")


async def cmd_reset_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    stats = load_state()
    stats["consecutive_stops"] = 0
    stats["daily_stop_streak"] = 0
    stats["last_stop_time"] = 0.0
    save_state(stats)
    await update.message.reply_text("Счётчики стопов и предохранители сброшены.")


async def cmd_diag(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    stats = load_state()
    lag = int(time.time() - float(stats.get("last_loop_ts", 0)))
    await update.message.reply_text(
        f"🩺 *Diag {VERSION}*\n"
        f"Lag цикла: `{lag}s` | Причина пропуска: `{stats.get('last_skip_reason')}`\n"
        f"Счётчики: `{json.dumps(stats.get('skip_counts', {}))}`",
        parse_mode="Markdown",
    )


async def cmd_shutd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text("Остановка бота...")
    STOP_EVENT.set()


async def trading_loop() -> None:
    send_telegram(f"🚀 *Bot started {VERSION}* | Pair: `{SYMBOL}` | Risk: `{RISK_PCT*100:.1f}%`")
    while not STOP_EVENT.is_set():
        try:
            stats = load_state()
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            if stats.get("last_day") != today:
                stats["last_day"] = today
                stats["day_start_balance"] = float(stats["balance"])
                stats["daily_trades"] = 0
                stats["daily_pnl"] = 0.0
                stats["daily_stop_streak"] = 0

            stats["last_loop_ts"] = time.time()
            ticker = get_ticker()
            ohlc = get_ohlc(EXCHANGE_SYMBOL, TIMEFRAME, LIMIT)

            if ticker and ohlc and len(ohlc.get("closes", [])) > 55:
                closed_ohlc = {k: v[:-1] for k, v in ohlc.items()}
                if stats.get("open_position"):
                    manage_open_position(stats, ticker)
                else:
                    manage_pending_order(stats, ticker)
                    evaluate_entry_signal(stats, closed_ohlc, ticker)
            save_state(stats)
        except Exception as e:
            logging.exception(f"Loop error: {e}")

        await asyncio.sleep(10)


async def main() -> None:
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("confirm", cmd_confirm))
    app.add_handler(CommandHandler("close", cmd_close))
    app.add_handler(CommandHandler("sync", cmd_sync))
    app.add_handler(CommandHandler("reset_cb", cmd_reset_cb))
    app.add_handler(CommandHandler("diag", cmd_diag))
    app.add_handler(CommandHandler("shutd", cmd_shutd))

    async with app:
        await app.start()
        await app.updater.start_polling(drop_pending_updates=True)
        await trading_loop()
        await app.updater.stop()
        await app.stop()


if __name__ == "__main__":
    asyncio.run(main())