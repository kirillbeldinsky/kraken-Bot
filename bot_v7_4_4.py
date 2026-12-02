import asyncio
import json
import logging
import os
import time
import uuid
from datetime import date, datetime, timezone
import requests
from dotenv import load_dotenv
from telegram import Bot, Update
from telegram.ext import Application, CommandHandler

# --- CONFIG ---
load_dotenv()
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
CHAT_ID = int(os.getenv("TELEGRAM_CHAT_ID", 0))
STATE_FILE = "bot_state.json"
TRADES_HISTORY_FILE = "trades_history.jsonl"

# --- НАСТРОЙКИ СИСТЕМЫ (v7.4.3-ANTI-IMPULSE) ---
VERSION = "v7.4.3-ANTI-IMPULSE"
SYMBOL = "BTC/USD"
KRAKEN_SYMBOL = "XXBTZUSD"
TIMEFRAME = 15                  # 15 минут
LIMIT = 100
PAPER_BALANCE_START = 1000.0

# --- РИСК И ПАРАМЕТРЫ СТРАТЕГИИ ---
RISK_PCT = 0.01                 # 1% риска на сделку
MAX_LEVERAGE = 1.0              # ограничение плеча
BB_PERIOD = 20
BB_STD = 2.2
ATR_PERIOD = 14
ATR_MULTIPLIER = 1.8            # адаптивный стоп = 1.8 * ATR
TAKE_PROFIT_PCT = 0.015         # 1.5% тейк-профит

# --- КОМИССИИ И ЛИМИТНЫЕ ОРДЕРА ---
FEE_MAKER = 0.0016              # 0.16% Maker
FEE_TAKER = 0.0026              # 0.26% Taker
FEE_PCT = 0.0016                # базовая ставка комиссии при расчётах
LIMIT_ORDER_TTL_SEC = 300       # TTL неисполненного лимитного ордера (сек)
LIMIT_PRICE_OFFSET = 0.0

# --- ФИЛЬТРЫ И ЗАЩИТА (DAILY + CROSS-DAY CIRCUIT BREAKER) ---
MIN_ATR_PCT = 0.00045
TREND_FILTER = True
HTF_TREND_FILTER = True
HTF_TIMEFRAME = 60
HTF_CACHE_TTL_SEC = 300
_htf_cache = {"ts": 0.0, "trend": "range"}
COOLDOWN_HOURS = 4
TP_COOLDOWN_HOURS = 2.0            # пауза 2 часа после удачного тейк-профита
RANGE_24H_EDGE_PCT = 0.18         # запрет входов в крайних 18% диапазона 24h Low/High
EOD_NO_NEW_START_MIN = 22 * 60 + 30  # 22:30 UTC — запрет новых входов перед сменой суток
EOD_NO_NEW_END_MIN = 15              # 00:15 UTC — возобновление после пересчёта суток

# --- AUTOMATIC TRAILING STOP ---
AUTO_TRAILING_ENABLED = True
TRAILING_TRIGGER_RATIO = 0.65     # активация после прохождения >= 65% пути до TP
TRAILING_ATR_MULT = 1.4           # дистанция подтягивания от экстремума = 1.4 * ATR
MAX_TRADES_PER_DAY = 3
MAX_CONSECUTIVE_STOPS = 2       # дневной лимит стопов подряд
MAX_CROSS_DAY_STOPS = 3         # сквозной лимит стопов подряд через границу дней
CROSS_DAY_CB_HOURS = 12         # автосброс сквозного стоп-крана через 12 часов
MAX_DAILY_LOSS_PCT = 0.02

# --- ФИЛЬТР РАСШИРЕНИЯ ВОЛАТИЛЬНОСТИ (АНТИ-ИМПУЛЬС) ---
BB_EXPANSION_MAX = 1.35
IMPULSE_BAR_ATR_MAX = 2.2

# --- ДЕРИВАТИВНЫЕ ФИЛЬТРЫ (BINANCE FUTURES) ---
MAX_FUNDING_LONG = 0.0003
MIN_FUNDING_SHORT = -0.0003

bot = Bot(token=TELEGRAM_TOKEN) if TELEGRAM_TOKEN else None
shutdown_event = None

logging.root.handlers.clear()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)
logging.getLogger("httpx").setLevel(logging.WARNING)s | %(levelname)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("bot.log", encoding="utf-8"),
    ],
)


# --- СТЕЙТ И ИСТОРИЯ СДЕЛОК ---
def default_state() -> dict:
    return {
        "paper_balance": PAPER_BALANCE_START,
        "total_trades": 0,
        "total_wins": 0,
        "total_pnl": 0.0,
        "open_position": None,
        "pending_order": None,
        "last_stop_time": 0,
        "last_tp_time": 0,
        "last_exit_price": None,
        "last_exit_time": 0,
        "daily_trades": 0,
        "daily_pnl": 0.0,
        "daily_stop_streak": 0,
        "consecutive_stops": 0,
        "missed_limit_orders": 0,
        "blocked_impulse_signals": 0,
        "last_loop_ts": 0.0,
        "last_skip_reason": None,
        "skip_counts": {
            "low_vol_or_atr": 0,
            "no_signal": 0,
            "funding_filter": 0,
            "trend_filter": 0,
            "impulse_or_vol_exp": 0,
            "tp_cooldown": 0,
            "eod_no_new_entry_utc": 0,
            "near_24h_edge": 0,
        },
        "last_day": str(date.today()),
    }


def load_state(state_path: str = STATE_FILE) -> dict:
    state = default_state()
    if os.path.exists(state_path):
        try:
            with open(state_path, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                state.update(saved)
        except Exception as e:
            logging.error(f"Error reading state file {state_path}: {e}")
    return state


def save_state(state: dict, state_path: str = STATE_FILE) -> None:
    tmp_file = f"{state_path}.tmp"
    try:
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_file, state_path)
    except Exception as e:
        logging.error(f"Error saving state to {state_path}: {e}", exc_info=True)
        try:
            if os.path.exists(tmp_file):
                os.remove(tmp_file)
        except Exception:
            pass


def append_trade_history(
    stats: dict,
    pos: dict,
    exit_price: float,
    exit_reason: str,
    gross_pnl: float,
    fee_cost: float,
    net_pnl: float,
    exit_ts: float,
    history_path: str = TRADES_HISTORY_FILE,
) -> None:
    record = {
        "closed_at_ts": exit_ts,
        "closed_at_iso": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(exit_ts)),
        "day": stats.get("last_day"),
        "side": pos.get("side"),
        "entry": pos.get("entry"),
        "exit": float(exit_price),
        "sl": pos.get("sl"),
        "tp": pos.get("tp"),
        "volume": pos.get("volume"),
        "reason": exit_reason,
        "gross_pnl": round(float(gross_pnl), 6),
        "fee_cost": round(float(fee_cost), 6),
        "net_pnl": round(float(net_pnl), 6),
        "balance_after": round(float(stats.get("paper_balance", PAPER_BALANCE_START)), 6),
        "daily_trades": stats.get("daily_trades", 0),
        "daily_pnl": round(float(stats.get("daily_pnl", 0.0)), 6),
        "daily_stop_streak": stats.get("daily_stop_streak", 0),
        "consecutive_stops": stats.get("consecutive_stops", 0),
    }
    try:
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with open(history_path, "a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())
    except Exception as e:
        logging.error(f"Error appending trade history to {history_path}: {e}", exc_info=True)


def finalize_trade_close(
    stats: dict,
    pos: dict,
    exit_price: float,
    exit_reason: str,
    fee_rate: float = FEE_PCT,
    is_stop: bool = False,
) -> float:
    now_ts = time.time()
    today = str(date.today())
    if stats.get("last_day") != today:
        stats["last_day"] = today
        stats["daily_trades"] = 0
        stats["daily_pnl"] = 0.0
        stats["daily_stop_streak"] = 0

    qty = float(pos["volume"])
    entry = float(pos["entry"])
    side = pos["side"]
    gross_pnl = (float(exit_price) - entry) * qty if side == "buy" else (entry - float(exit_price)) * qty
    fee_cost = (entry + float(exit_price)) * qty * float(fee_rate)
    net_pnl = gross_pnl - fee_cost

    stats["paper_balance"] = float(stats.get("paper_balance", PAPER_BALANCE_START)) + net_pnl
    stats["total_trades"] = int(stats.get("total_trades", 0)) + 1
    stats["total_wins"] = int(stats.get("total_wins", 0)) + (1 if net_pnl > 0 else 0)
    stats["total_pnl"] = float(stats.get("total_pnl", 0.0)) + net_pnl
    stats["daily_pnl"] = float(stats.get("daily_pnl", 0.0)) + net_pnl
    stats["last_exit_price"] = float(exit_price)
    stats["last_exit_time"] = now_ts
    if net_pnl > 0:
        stats["last_tp_time"] = now_ts
    stats["open_position"] = None

    if is_stop:
        stats["last_stop_time"] = now_ts
        stats["daily_stop_streak"] = int(stats.get("daily_stop_streak", 0)) + 1
        stats["consecutive_stops"] = int(stats.get("consecutive_stops", 0)) + 1
    elif net_pnl > 0:
        stats["daily_stop_streak"] = 0
        stats["consecutive_stops"] = 0

    save_state(stats)
    append_trade_history(
        stats=stats,
        pos=pos,
        exit_price=float(exit_price),
        exit_reason=exit_reason,
        gross_pnl=gross_pnl,
        fee_cost=fee_cost,
        net_pnl=net_pnl,
        exit_ts=now_ts,
    )
    return net_pnl


# --- TELEGRAM ---
async def send_telegram_async(text: str) -> None:
    if not bot or not CHAT_ID:
        return
    try:
        await bot.send_message(chat_id=CHAT_ID, text=text, parse_mode="Markdown")
    except Exception as e:
        logging.error(f"Telegram send error: {e}")


def send_telegram(text: str) -> None:
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(send_telegram_async(text))
    except RuntimeError:
        try:
            asyncio.run(send_telegram_async(text))
        except Exception as e:
            logging.error(f"send_telegram wrapper error: {e}")


async def stats_command(update: Update, context) -> None:
    stats = load_state()
    wr = (stats["total_wins"] / stats["total_trades"] * 100.0) if stats["total_trades"] > 0 else 0.0
    msg = (
        f"📊 *{VERSION} Stats*\n"
        f"Balance: `${stats['paper_balance']:.2f}`\n"
        f"Total PnL: `${stats['total_pnl']:+.2f}`\n"
        f"Trades: `{stats['total_trades']}` | Wins: `{stats['total_wins']}` ({wr:.1f}%)\n"
        f"Daily Trades: `{stats['daily_trades']}/{MAX_TRADES_PER_DAY}` | Daily PnL: `${stats['daily_pnl']:+.2f}`\n"
        f"Stop Streaks: day=`{stats['daily_stop_streak']}`, cross=`{stats['consecutive_stops']}`"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")


async def pos_command(update: Update, context) -> None:
    stats = load_state()
    pos = stats.get("open_position")
    pending = stats.get("pending_order")
    if not pos and not pending:
        await update.message.reply_text("ℹ️ No open position or pending order")
        return
    parts = []
    if pos:
        parts.append(
            f"📌 *OPEN POSITION*\n"
            f"Side: `{pos['side'].upper()}` | Entry: `${pos['entry']:.2f}`\n"
            f"Vol: `{pos['volume']:.5f}` | SL: `${pos['sl']:.2f}` | TP: `${pos['tp']:.2f}`"
        )
    if pending:
        parts.append(
            f"⏳ *PENDING ORDER*\n"
            f"Side: `{pending['side'].upper()}` | Limit: `${pending['limit_price']:.2f}` | Vol: `{pending['volume']:.5f}`"
        )
    await update.message.reply_text("\n\n".join(parts), parse_mode="Markdown")


async def close_command(update: Update, context) -> None:
    try:
        logging.info("[CMD] /close received")
        stats = load_state()
        pos = stats.get("open_position")
        if not pos:
            await update.message.reply_text("❌ No open position")
            return
        ticker = get_ticker()
        if not ticker:
            await update.message.reply_text("❌ Error fetching price from Kraken API")
            return
        exit_price = float(ticker["bid"] if pos["side"] == "buy" else ticker["ask"])
        pnl = finalize_trade_close(
            stats=stats,
            pos=pos,
            exit_price=exit_price,
            exit_reason="MANUAL CLOSE",
            fee_rate=FEE_PCT,
            is_stop=False,
        )
        msg = (
            f"🔴 *MANUAL CLOSE*\n"
            f"Price: `${exit_price:.2f}`\n"
            f"PnL: `${pnl:+.2f}`\n"
            f"Balance: `${stats['paper_balance']:.2f}`\n"
            f"Trades: `{stats['total_trades']}`"
        )
        await update.message.reply_text(msg, parse_mode="Markdown")
        logging.info(f"[CMD] /close executed at {exit_price:.2f}, pnl={pnl:+.2f}")
    except Exception as e:
        logging.error(f"[ERROR] /close: {e}", exc_info=True)
        try:
            await update.message.reply_text(f"❌ Error: {str(e)[:100]}")
        except Exception:
            pass


def record_skip(stats: dict, reason: str, log_msg: str | None = None) -> None:
    stats["last_skip_reason"] = reason
    sc = stats.setdefault("skip_counts", {})
    sc[reason] = int(sc.get(reason, 0)) + 1
    save_state(stats)
    if log_msg:
        logging.info(log_msg)


async def diag_command(update: Update, context) -> None:
    stats = load_state()
    last_ts = float(stats.get("last_loop_ts", 0.0) or 0.0)
    age_sec = int(time.time() - last_ts) if last_ts > 0 else -1
    sc = stats.get("skip_counts", {})
    msg = (
        f"🩺 *{VERSION} Diag*\n"
        f"Loop age: `{age_sec}s` | Last skip: `{stats.get('last_skip_reason')}`\n"
        f"Impulse blocked: `{stats.get('blocked_impulse_signals', 0)}` | Missed limits: `{stats.get('missed_limit_orders', 0)}`\n"
        f"Skips: low_va=`{sc.get('low_vol_or_atr', 0)}`, no_sig=`{sc.get('no_signal', 0)}`, "
        f"fund=`{sc.get('funding_filter', 0)}`, trend=`{sc.get('trend_filter', 0)}`, imp=`{sc.get('impulse_or_vol_exp', 0)}`"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")


async def reset_cb_command(update: Update, context) -> None:
    stats = load_state()
    if stats.get("open_position"):
        await update.message.reply_text(
            "⚠️ Нельзя сбросить стоп-кран при открытой позиции (`open_position` активна).",
            parse_mode="Markdown",
        )
        return
    stats["daily_stop_streak"] = 0
    stats["consecutive_stops"] = 0
    stats["last_stop_time"] = 0
    save_state(stats)
    logging.info("[RESET_CB] Stop counters reset via /reset_cb")
    await update.message.reply_text(
        "✅ *Circuit Breaker сброшен*\n`daily_stop_streak=0` | `consecutive_stops=0` | `last_stop_time=0`",
        parse_mode="Markdown",
    )


async def shutdown_command(update: Update, context) -> None:
    try:
        logging.info("[CMD] /shutd received - initiating shutdown")
        await update.message.reply_text(
            "🛑 *Bot Shutdown Initiated*\nThe bot will stop in a few seconds...",
            parse_mode="Markdown",
        )
        global shutdown_event
        if shutdown_event:
            shutdown_event.set()
    except Exception as e:
        logging.error(f"[ERROR] /shutd: {e}", exc_info=True)


# --- KRAKEN & BINANCE PUBLIC API ---
def get_ohlc(symbol: str = KRAKEN_SYMBOL, interval: int = TIMEFRAME, limit: int = LIMIT) -> dict | None:
    """Получение свечей BTC-USDT-SWAP через публичный REST API OKX (с резервом на Kraken)."""
    bar_map = {15: "15m", 60: "1H", 240: "4H"}
    bar_str = bar_map.get(interval, "15m")
    try:
        url = f"https://www.okx.com/api/v5/market/candles?instId=BTC-USDT-SWAP&bar={bar_str}&limit={limit}"
        r = requests.get(url, timeout=10)
        r.raise_for_status()
        payload = r.json()
        rows = payload.get("data", []) if isinstance(payload, dict) else []
        if rows:
            rows = list(reversed(rows))
            return {
                "times": [int(c[0]) // 1000 for c in rows],
                "opens": [float(c[1]) for c in rows],
                "highs": [float(c[2]) for c in rows],
                "lows": [float(c[3]) for c in rows],
                "closes": [float(c[4]) for c in rows],
                "volumes": [float(c[5]) for c in rows],
            }
    except Exception as e:
        logging.warning(f"OKX OHLC fallback to Kraken: {e}")

    try:
        url = f"https://api.kraken.com/0/public/OHLC?pair={symbol}&interval={interval}"
        r = requests.get(url, timeout=10)
        r.raise_for_status()
        data = r.json()
        if data.get("error"):
            logging.error(f"Kraken API error: {data['error']}")
            return None
        result = data.get("result", {})
        pair_key = next((k for k in result.keys() if k != "last"), None)
        if not pair_key or not result.get(pair_key):
            return None
        ohlc_data = result[pair_key][-limit:]
        return {
            "times": [int(c[0]) for c in ohlc_data],
            "opens": [float(c[1]) for c in ohlc_data],
            "highs": [float(c[2]) for c in ohlc_data],
            "lows": [float(c[3]) for c in ohlc_data],
            "closes": [float(c[4]) for c in ohlc_data],
            "volumes": [float(c[6]) for c in ohlc_data],
        }
    except Exception as e:
        logging.error(f"Error fetching OHLC data: {e}")
        return None


def get_ticker(symbol: str = KRAKEN_SYMBOL) -> dict | None:
    """Получение лучшего bid/ask/last для BTC-USDT-SWAP с OKX (с резервом на Kraken)."""
    try:
        resp = requests.get("https://www.okx.com/api/v5/market/ticker?instId=BTC-USDT-SWAP", timeout=8)
        resp.raise_for_status()
        rows = resp.json().get("data", []) if isinstance(resp.json(), dict) else []
        if rows:
            t = rows[0]
            return {
                "bid": float(t["bidPx"]),
                "ask": float(t["askPx"]),
                "last": float(t["last"]),
            }
    except Exception as e:
        logging.warning(f"OKX ticker fallback to Kraken: {e}")

    try:
        resp = requests.get(f"https://api.kraken.com/0/public/Ticker?pair={symbol}", timeout=10)
        resp.raise_for_status()
        result = resp.json().get("result", {})
        pair_key = next((k for k in result.keys()), None)
        if not pair_key:
            return None
        ticker = result[pair_key]
        return {
            "bid": float(ticker["b"][0]),
            "ask": float(ticker["a"][0]),
            "last": float(ticker["c"][0]),
        }
    except Exception as e:
        logging.error(f"get_ticker error: {e}")
        return None


def get_derivatives_data(symbol: str = "BTCUSDT") -> dict:
    """
    Получение Funding Rate и Open Interest с резервированием источников:
    OKX (BTC-USDT-SWAP) -> Bybit -> Binance Futures.
    """
    data = {
        "funding_rate": 0.0,
        "funding_rate_pct": 0.0,
        "open_interest": 0.0,
        "status": "error",
        "source": "none",
    }

    # 1. OKX SWAP
    try:
        f_res = requests.get(
            "https://www.okx.com/api/v5/public/funding-rate?instId=BTC-USDT-SWAP",
            timeout=5,
        )
        if f_res.status_code == 200:
            rows = f_res.json().get("data", []) if isinstance(f_res.json(), dict) else []
            if rows and rows[0].get("fundingRate") not in (None, ""):
                rate = float(rows[0]["fundingRate"])
                data["funding_rate"] = rate
                data["funding_rate_pct"] = rate * 100.0
                data["status"] = "ok"
                data["source"] = "okx"

        oi_res = requests.get(
            "https://www.okx.com/api/v5/public/open-interest?instId=BTC-USDT-SWAP",
            timeout=5,
        )
        if oi_res.status_code == 200:
            oi_rows = oi_res.json().get("data", []) if isinstance(oi_res.json(), dict) else []
            if oi_rows and oi_rows[0].get("oiCcy") not in (None, ""):
                data["open_interest"] = float(oi_rows[0]["oiCcy"])

        if data["status"] == "ok":
            return data
    except Exception as e:
        logging.warning(f"OKX derivatives warning: {e}")

    # 2. Bybit Linear
    try:
        bb_res = requests.get(
            f"https://api.bybit.com/v5/market/tickers?category=linear&symbol={symbol}",
            timeout=5,
        )
        if bb_res.status_code == 200:
            items = bb_res.json().get("result", {}).get("list", []) if isinstance(bb_res.json(), dict) else []
            if items:
                item = items[0]
                if item.get("fundingRate") not in (None, ""):
                    rate = float(item["fundingRate"])
                    data["funding_rate"] = rate
                    data["funding_rate_pct"] = rate * 100.0
                    data["status"] = "fallback"
                    data["source"] = "bybit"
                if item.get("openInterest") not in (None, ""):
                    data["open_interest"] = float(item["openInterest"])

        if data["status"] in ("ok", "fallback"):
            return data
    except Exception as e:
        logging.warning(f"Bybit derivatives warning: {e}")

    # 3. Binance Futures
    try:
        f_res = requests.get(
            f"https://fapi.binance.com/fapi/v1/fundingRate?symbol={symbol}&limit=1",
            timeout=5,
        )
        if f_res.status_code == 200:
            f_json = f_res.json()
            if f_json and isinstance(f_json, list):
                rate = float(f_json[0].get("fundingRate", 0.0))
                data["funding_rate"] = rate
                data["funding_rate_pct"] = rate * 100.0
                data["status"] = "fallback"
                data["source"] = "binance"

        oi_res = requests.get(
            f"https://fapi.binance.com/fapi/v1/openInterest?symbol={symbol}",
            timeout=5,
        )
        if oi_res.status_code == 200:
            data["open_interest"] = float(oi_res.json().get("openInterest", 0.0))

        return data
    except Exception as e:
        logging.warning(f"Binance derivatives warning: {e}")
        data["status"] = "error"
        return data


# --- ИНДИКАТОРЫ ---
def calc_sma(values: list[float], period: int) -> float | None:
    if len(values) < period:
        return None
    return sum(values[-period:]) / period


def get_bb(ohlc: dict, period: int = BB_PERIOD, num_std: float = BB_STD):
    closes = ohlc["closes"]
    vols = ohlc["volumes"]
    if len(closes) < period or len(vols) < period:
        return None
    window = closes[-period:]
    ma = sum(window) / period
    var = sum((x - ma) ** 2 for x in window) / period
    std = var ** 0.5
    upper = ma + num_std * std
    lower = ma - num_std * std
    avg_vol = sum(vols[-period:]) / period
    last_vol = vols[-1]
    return upper, ma, lower, avg_vol, last_vol


def get_vwap(ohlc: dict, period: int = BB_PERIOD) -> float | None:
    highs, lows, closes, vols = ohlc["highs"], ohlc["lows"], ohlc["closes"], ohlc["volumes"]
    if len(closes) < period:
        return None
    num = 0.0
    den = 0.0
    for h, l, c, v in zip(highs[-period:], lows[-period:], closes[-period:], vols[-period:]):
        tp = (h + l + c) / 3.0
        num += tp * v
        den += v
    return (num / den) if den > 0 else None


def get_atr(ohlc: dict, period: int = ATR_PERIOD) -> float | None:
    highs, lows, closes = ohlc["highs"], ohlc["lows"], ohlc["closes"]
    if len(closes) < period + 1:
        return None
    trs = []
    for i in range(1, len(closes)):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        trs.append(tr)
    if len(trs) < period:
        return None
    return sum(trs[-period:]) / period


def get_htf_trend(symbol: str = KRAKEN_SYMBOL, interval: int = HTF_TIMEFRAME) -> str:
    now = time.time()
    if (now - float(_htf_cache.get("ts", 0.0))) < HTF_CACHE_TTL_SEC:
        return str(_htf_cache.get("trend", "range"))
    raw_htf = get_ohlc(symbol, interval, limit=60)
    if not raw_htf or len(raw_htf.get("closes", [])) < 52:
        return str(_htf_cache.get("trend", "range"))
    closed_htf = {k: v[:-1] for k, v in raw_htf.items()}
    htf_trend = get_trend(closed_htf)
    _htf_cache["ts"] = now
    _htf_cache["trend"] = htf_trend
    return htf_trend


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


def is_eod_no_entry_window() -> bool:
    now_utc = datetime.now(timezone.utc)
    cur_min = now_utc.hour * 60 + now_utc.minute
    return cur_min >= EOD_NO_NEW_START_MIN or cur_min < EOD_NO_NEW_END_MIN


def update_auto_trailing_stop(stats: dict, pos: dict, bid: float, ask: float, atr_val: float | None) -> bool:
    if not AUTO_TRAILING_ENABLED or not atr_val or atr_val <= 0:
        return False

    entry = float(pos["entry"])
    tp = float(pos["tp"])
    cur_sl = float(pos["sl"])
    side = pos["side"]
    tp_dist = abs(tp - entry)
    if tp_dist <= 0:
        return False

    fee_buffer = FEE_MAKER + FEE_TAKER + 0.0010
    trail_dist = atr_val * TRAILING_ATR_MULT

    if side == "buy":
        best_px = max(float(pos.get("best_price", entry)), bid)
        pos["best_price"] = best_px
        gain = best_px - entry
        if gain < tp_dist * TRAILING_TRIGGER_RATIO:
            return False
        be_floor = entry * (1.0 + fee_buffer)
        new_sl = round(max(be_floor, best_px - trail_dist), 2)
        if new_sl > cur_sl and new_sl < bid:
            pos["sl"] = new_sl
            pos["trailing_active"] = True
            save_state(stats)
            logging.info(f"[AUTO TRAIL LONG] best={best_px:.2f} | SL: {cur_sl:.2f} -> {new_sl:.2f}")
            send_telegram(
                f"📐 *AUTO TRAILING SL (LONG)*\n"
                f"Пик: `${best_px:.2f}` | Новый SL: `${new_sl:.2f}` (был `${cur_sl:.2f}`)"
            )
            return True

    elif side == "sell":
        best_px = min(float(pos.get("best_price", entry)), ask)
        pos["best_price"] = best_px
        gain = entry - best_px
        if gain < tp_dist * TRAILING_TRIGGER_RATIO:
            return False
        be_ceil = entry * (1.0 - fee_buffer)
        new_sl = round(min(be_ceil, best_px + trail_dist), 2)
        if new_sl < cur_sl and new_sl > ask:
            pos["sl"] = new_sl
            pos["trailing_active"] = True
            save_state(stats)
            logging.info(f"[AUTO TRAIL SHORT] best={best_px:.2f} | SL: {cur_sl:.2f} -> {new_sl:.2f}")
            send_telegram(
                f"📐 *AUTO TRAILING SL (SHORT)*\n"
                f"Минимум: `${best_px:.2f}` | Новый SL: `${new_sl:.2f}` (был `${cur_sl:.2f}`)"
            )
            return True

    return False


def get_trend(ohlc: dict) -> str:
    closes = ohlc["closes"]
    sma20 = calc_sma(closes, 20)
    sma50 = calc_sma(closes, 50)
    if not sma20 or not sma50:
        return "range"
    if sma20 < sma50 * 0.997:
        return "down"
    if sma20 > sma50 * 1.003:
        return "up"
    return "range"


def is_volatility_expanding(closed_ohlc: dict, atr: float) -> bool:
    closes = closed_ohlc["closes"]
    highs = closed_ohlc["highs"]
    lows = closed_ohlc["lows"]
    if len(closes) < BB_PERIOD + 10 or atr <= 0:
        return False

    last_range = highs[-1] - lows[-1]
    if last_range > IMPULSE_BAR_ATR_MAX * atr:
        return True

    widths = []
    for idx in range(len(closes) - 10, len(closes)):
        win = closes[idx - BB_PERIOD + 1 : idx + 1]
        if len(win) < BB_PERIOD:
            continue
        ma = sum(win) / BB_PERIOD
        std = (sum((x - ma) ** 2 for x in win) / BB_PERIOD) ** 0.5
        if ma > 0:
            widths.append((2.0 * BB_STD * std) / ma)

    if len(widths) < 2:
        return False
    avg_width = sum(widths[:-1]) / len(widths[:-1])
    return avg_width > 0 and (widths[-1] / avg_width) > BB_EXPANSION_MAX


# --- ОСНОВНОЙ ЦИКЛ ---
async def trading_loop() -> None:
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("stats", stats_command))
    app.add_handler(CommandHandler("pos", pos_command))
    app.add_handler(CommandHandler("close", close_command))
    app.add_handler(CommandHandler("diag", diag_command))
    app.add_handler(CommandHandler("reset_cb", reset_cb_command))
    app.add_handler(CommandHandler("shutd", shutdown_command))

    async with app:
        await app.initialize()
        await app.start()
        logging.info("Bot updater polling started ✓")
        await app.updater.start_polling(allowed_updates=Update.ALL_TYPES)
        send_telegram(f"🚀 *Bot started {VERSION}* | Pair: {SYMBOL}")

        try:
            while not shutdown_event.is_set():
                try:
                    stats = load_state()
                    now_ts = time.time()
                    stats["last_loop_ts"] = now_ts
                    today = str(date.today())

                    # 1. Сброс дневных счётчиков при смене календарного дня
                    if stats.get("last_day") != today:
                        stats["last_day"] = today
                        stats["daily_trades"] = 0
                        stats["daily_pnl"] = 0.0
                        stats["daily_stop_streak"] = 0
                        save_state(stats)

                    # 2. Проверка открытой позиции
                    if stats.get("open_position"):
                        pos = stats["open_position"]
                        ticker = get_ticker()
                        if not ticker:
                            await asyncio.sleep(5)
                            continue
                        bid, ask = float(ticker["bid"]), float(ticker["ask"])

                        if pos["side"] == "buy" and bid <= float(pos["sl"]):
                            pnl = finalize_trade_close(stats, pos, float(pos["sl"]), "SL CLOSE (LONG)", FEE_TAKER, True)
                            send_telegram(f"🔴 *SL CLOSE (LONG)*\nPrice: `${pos['sl']:.2f}` | PnL: `${pnl:+.2f}`\nBalance: `${stats['paper_balance']:.2f}`")
                            continue
                        if pos["side"] == "buy" and ask >= float(pos["tp"]):
                            pnl = finalize_trade_close(stats, pos, float(pos["tp"]), "TP CLOSE (LONG)", FEE_PCT, False)
                            send_telegram(f"🟢 *TP CLOSE (LONG)*\nPrice: `${pos['tp']:.2f}` | PnL: `${pnl:+.2f}`\nBalance: `${stats['paper_balance']:.2f}`")
                            continue
                        if pos["side"] == "sell" and ask >= float(pos["sl"]):
                            pnl = finalize_trade_close(stats, pos, float(pos["sl"]), "SL CLOSE (SHORT)", FEE_TAKER, True)
                            send_telegram(f"🔴 *SL CLOSE (SHORT)*\nPrice: `${pos['sl']:.2f}` | PnL: `${pnl:+.2f}`\nBalance: `${stats['paper_balance']:.2f}`")
                            continue
                        if pos["side"] == "sell" and bid <= float(pos["tp"]):
                            pnl = finalize_trade_close(stats, pos, float(pos["tp"]), "TP CLOSE (SHORT)", FEE_PCT, False)
                            send_telegram(f"🟢 *TP CLOSE (SHORT)*\nPrice: `${pos['tp']:.2f}` | PnL: `${pnl:+.2f}`\nBalance: `${stats['paper_balance']:.2f}`")
                            continue

                        await asyncio.sleep(15)
                        continue

                    # 3. Проверка отложенного лимитного ордера (если используется)
                    pending = stats.get("pending_order")
                    if pending:
                        if (now_ts - float(pending.get("created_at", now_ts))) >= LIMIT_ORDER_TTL_SEC:
                            stats["pending_order"] = None
                            stats["missed_limit_orders"] = int(stats.get("missed_limit_orders", 0)) + 1
                            save_state(stats)
                            logging.info("LIMIT EXPIRED: order canceled after TTL")
                            await asyncio.sleep(30)
                            continue
                        ticker = get_ticker()
                        if ticker:
                            bid, ask = float(ticker["bid"]), float(ticker["ask"])
                            lp = float(pending["limit_price"])
                            filled = (pending["side"] == "buy" and ask <= lp) or (pending["side"] == "sell" and bid >= lp)
                            if filled:
                                stats["open_position"] = {
                                    "side": pending["side"],
                                    "entry": lp,
                                    "volume": float(pending["volume"]),
                                    "sl": float(pending["sl"]),
                                    "tp": float(pending["tp"]),
                                }
                                stats["pending_order"] = None
                                stats["daily_trades"] = int(stats.get("daily_trades", 0)) + 1
                                save_state(stats)
                                logging.info(f"[FILL] side={pending['side']} price={lp:.2f}")
                                send_telegram(f"✅ *LIMIT FILLED ({pending['side'].upper()})*\nEntry: `${lp:.2f}`")
                                continue
                        await asyncio.sleep(10)
                        continue

                    # 4. Предохранители и лимиты
                    if stats.get("consecutive_stops", 0) >= MAX_CROSS_DAY_STOPS:
                        elapsed = now_ts - float(stats.get("last_stop_time", 0))
                        if elapsed < CROSS_DAY_CB_HOURS * 3600:
                            rem_min = int((CROSS_DAY_CB_HOURS * 3600 - elapsed) / 60)
                            logging.info(f"CIRCUIT BREAKER (3 stops streak): waiting {rem_min}m before auto-reset")
                            await asyncio.sleep(60)
                            continue
                        stats["consecutive_stops"] = 0
                        save_state(stats)
                        logging.info("CIRCUIT BREAKER (3 stops streak): cooldown expired, counter reset to 0")

                    if stats.get("daily_stop_streak", 0) >= MAX_CONSECUTIVE_STOPS:
                        logging.info("CIRCUIT BREAKER: max consecutive stops reached today")
                        await asyncio.sleep(60)
                        continue

                    if abs(float(stats.get("daily_pnl", 0.0))) >= float(stats.get("paper_balance", PAPER_BALANCE_START)) * MAX_DAILY_LOSS_PCT and float(stats.get("daily_pnl", 0.0)) < 0:
                        logging.info("CIRCUIT BREAKER: max daily loss reached")
                        await asyncio.sleep(60)
                        continue

                    if int(stats.get("daily_trades", 0)) >= MAX_TRADES_PER_DAY:
                        await asyncio.sleep(60)
                        continue

                    if (now_ts - float(stats.get("last_stop_time", 0))) < COOLDOWN_HOURS * 3600:
                        await asyncio.sleep(60)
                        continue

                    # 5. Рыночные данные и сигналы по закрытой свече
                    ohlc = get_ohlc(KRAKEN_SYMBOL, TIMEFRAME, LIMIT)
                    ticker = get_ticker(KRAKEN_SYMBOL)
                    if not ohlc or not ticker or len(ohlc["closes"]) < BB_PERIOD + 12:
                        await asyncio.sleep(30)
                        continue

                    closed_ohlc = {k: v[:-1] for k, v in ohlc.items()}
                    bb = get_bb(closed_ohlc)
                    vwap = get_vwap(closed_ohlc)
                    atr = get_atr(closed_ohlc)
                    trend = get_trend(closed_ohlc)
                    deriv = get_derivatives_data("BTCUSDT")
                    funding_rate = float(deriv.get("funding_rate", 0.0))

                    if not bb or vwap is None or atr is None or atr <= 0:
                        await asyncio.sleep(60)
                        continue

                    upper, ma, lower, avg_vol, last_vol = bb
                    prev_close = closed_ohlc["closes"][-1]
                    prev_open = closed_ohlc["opens"][-1]

                    if last_vol < avg_vol * 0.55 or (atr / prev_close) < MIN_ATR_PCT:
                        record_skip(stats, "low_vol_or_atr")
                        await asyncio.sleep(60)
                        continue

                    vol_expanding = is_volatility_expanding(closed_ohlc, atr)
                    vol_spike = last_vol > avg_vol
                    bullish_bar = prev_close > prev_open
                    bearish_bar = prev_close < prev_open

                    bb_long_raw = (
                        (prev_close <= lower)
                        and bullish_bar
                        and (trend != "down")
                        and not (trend == "range" and prev_close < lower * 0.996)
                    )
                    vwap_long_raw = (
                        (prev_close > vwap)
                        and bullish_bar
                        and vol_spike
                        and (trend == "up")
                        and (prev_close < upper)
                    )
                    raw_long = bb_long_raw or vwap_long_raw

                    bb_short_raw = (
                        (prev_close >= upper)
                        and bearish_bar
                        and (trend != "up")
                        and not (trend == "range" and prev_close > upper * 1.004)
                    )
                    vwap_short_raw = (
                        (prev_close < vwap)
                        and bearish_bar
                        and vol_spike
                        and (trend == "down")
                        and (prev_close > lower)
                    )
                    raw_short = bb_short_raw or vwap_short_raw

                    long_signal = raw_long and (funding_rate <= MAX_FUNDING_LONG)
                    short_signal = raw_short and (funding_rate >= MIN_FUNDING_SHORT)

                    if TREND_FILTER and trend == "down":
                        if long_signal:
                            record_skip(stats, "trend_filter")
                        long_signal = False
                    if TREND_FILTER and trend == "up":
                        if short_signal:
                            record_skip(stats, "trend_filter")
                        short_signal = False

                    high_24h, low_24h, pos_24h = get_24h_range_metrics(closed_ohlc, prev_close, bars_24h=96)
                    if short_signal and pos_24h <= RANGE_24H_EDGE_PCT:
                        record_skip(
                            stats,
                            "near_24h_edge",
                            f"SKIP Short near 24h Low: px={prev_close:.1f} range=[{low_24h:.1f}..{high_24h:.1f}] pos={pos_24h*100:.1f}%",
                        )
                        short_signal = False
                    if long_signal and pos_24h >= (1.0 - RANGE_24H_EDGE_PCT):
                        record_skip(
                            stats,
                            "near_24h_edge",
                            f"SKIP Long near 24h High: px={prev_close:.1f} range=[{low_24h:.1f}..{high_24h:.1f}] pos={pos_24h*100:.1f}%",
                        )
                        long_signal = False

                    if raw_long and not long_signal and not (TREND_FILTER and trend == "down"):
                        record_skip(stats, "funding_filter")
                    if raw_short and not short_signal and not (TREND_FILTER and trend == "up"):
                        record_skip(stats, "funding_filter")

                    if (long_signal or short_signal) and vol_expanding:
                        stats["blocked_impulse_signals"] = int(stats.get("blocked_impulse_signals", 0)) + 1
                        record_skip(
                            stats,
                            "impulse_or_vol_exp",
                            "SKIP BB bounce: volatility expansion / impulse detected",
                        )
                        await asyncio.sleep(60)
                        continue

                    if not long_signal and not short_signal:
                        record_skip(stats, "no_signal")
                        await asyncio.sleep(60)
                        continue

                    entry_price = float(ticker["ask"] if long_signal else ticker["bid"])
                    sl_dist = atr * ATR_MULTIPLIER
                    if sl_dist <= 0 or entry_price <= 0:
                        await asyncio.sleep(60)
                        continue

                    max_qty_by_lev = (float(stats["paper_balance"]) * MAX_LEVERAGE) / entry_price
                    risk_qty = (float(stats["paper_balance"]) * RISK_PCT) / sl_dist
                    volume = min(risk_qty, max_qty_by_lev)
                    if volume <= 0:
                        await asyncio.sleep(60)
                        continue

                    if long_signal:
                        sl = entry_price - sl_dist
                        tp = entry_price * (1.0 + TAKE_PROFIT_PCT)
                        stats["open_position"] = {
                            "id": str(uuid.uuid4())[:8],
                            "side": "buy",
                            "entry": entry_price,
                            "volume": volume,
                            "sl": sl,
                            "tp": tp,
                            "opened_at": now_ts,
                            "entry_atr": float(atr),
                            "entry_atr": float(atr),
                        }
                        stats["daily_trades"] = int(stats.get("daily_trades", 0)) + 1
                        save_state(stats)
                        logging.info(f"[TRADE] OPEN LONG at {entry_price:.2f} sl={sl:.2f} tp={tp:.2f}")
                        send_telegram(
                            f"🟢 *OPEN LONG*\nEntry: `${entry_price:.2f}`\nSL: `${sl:.2f}` | TP: `${tp:.2f}`\n"
                            f"Vol: `{volume:.5f}` | Trend: `{trend}`"
                        )
                    elif short_signal:
                        sl = entry_price + sl_dist
                        tp = entry_price * (1.0 - TAKE_PROFIT_PCT)
                        stats["open_position"] = {
                            "id": str(uuid.uuid4())[:8],
                            "side": "sell",
                            "entry": entry_price,
                            "volume": volume,
                            "sl": sl,
                            "tp": tp,
                            "opened_at": now_ts,
                            "entry_atr": float(atr),
                            "entry_atr": float(atr),
                        }
                        stats["daily_trades"] = int(stats.get("daily_trades", 0)) + 1
                        save_state(stats)
                        logging.info(f"[TRADE] OPEN SHORT at {entry_price:.2f} sl={sl:.2f} tp={tp:.2f}")
                        send_telegram(
                            f"🔴 *OPEN SHORT*\nEntry: `${entry_price:.2f}`\nSL: `${sl:.2f}` | TP: `${tp:.2f}`\n"
                            f"Vol: `{volume:.5f}` | Trend: `{trend}`"
                        )

                    await asyncio.sleep(60)

                except Exception as e:
                    logging.error(f"[ERROR] Loop iteration: {e}", exc_info=True)
                    await asyncio.sleep(60)
        except asyncio.CancelledError:
            logging.info("Trading loop cancelled")
        finally:
            try:
                if app.updater.running:
                    await app.updater.stop_polling()
                    await app.updater.stop()
            except Exception as e:
                logging.warning(f"Updater stop warning: {e}")
            try:
                if app.running:
                    await app.stop()
            except Exception as e:
                logging.warning(f"Application stop warning: {e}")
            logging.info("Bot stopped cleanly ✓")


def run_bot() -> None:
    global shutdown_event
    shutdown_event = asyncio.Event()
    try:
        asyncio.run(trading_loop())
    except KeyboardInterrupt:
        logging.info("Bot interrupted by user")


if __name__ == "__main__":
    run_bot()
