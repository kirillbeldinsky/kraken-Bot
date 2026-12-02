import os
import re
import json
import time
import hmac
import hashlib
import logging
import asyncio
import requests
from datetime import datetime, date, timezone
from logging.handlers import RotatingFileHandler
from dotenv import load_dotenv
from telegram import Bot, Update
from telegram.ext import Application, CommandHandler, ContextTypes

load_dotenv()

# --- ЛОГИРОВАНИЕ ---
logger = logging.getLogger()
logger.setLevel(logging.INFO)
fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

fh = RotatingFileHandler("bot.log", maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
fh.setFormatter(fmt)
sh = logging.StreamHandler()
sh.setFormatter(fmt)
logger.addHandler(fh)
logger.addHandler(sh)

# --- КОНФИГУРАЦИЯ РЕЖИМА И БИРЖИ (HYROTRADER / OKX / BYBIT) ---
EXECUTION_MODE = os.getenv("EXECUTION_MODE", "PAPER").upper()   # PAPER | OKX_LIVE
EXCHANGE_NAME = os.getenv("EXCHANGE_NAME", "OKX").upper()        # OKX | BYBIT
OKX_INST_ID = os.getenv("OKX_INST_ID", "BTC-USDT-SWAP")
BYBIT_SYMBOL = os.getenv("BYBIT_SYMBOL", "BTCUSDT")
TIMEFRAME = 15
LIMIT = 120

# API-ключи (для EXECUTION_MODE = OKX_LIVE в HyroTrader)
OKX_API_KEY = os.getenv("OKX_API_KEY", "")
OKX_SECRET_KEY = os.getenv("OKX_SECRET_KEY", "")
OKX_PASSPHRASE = os.getenv("OKX_PASSPHRASE", "")
OKX_SIMULATED = os.getenv("OKX_SIMULATED", "0")  # "1" для демо-счёта OKX

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

# --- ПАРАМЕТРЫ ПРОП-ЧЕЛЛЕНДЖА (HYROTRADER ONE-STEP: ЦЕЛЬ +10%, DD 4% / 8%) ---
PROP_START_BALANCE = float(os.getenv("PROP_START_BALANCE", "10000.0"))
PROP_PROFIT_TARGET_PCT = 0.10     # +10.0% цель челленджа
PROP_DAILY_DD_LIMIT_PCT = 0.04    # 4.0% дневной лимит HyroTrader
PROP_MAX_DD_LIMIT_PCT = 0.08      # 8.0% общий лимит HyroTrader
BOT_DAILY_STOP_BUFFER = 0.025     # Внутренний стоп-кран бота на 2.5% дневной просадки по эквити
BOT_MAX_DD_BUFFER = 0.065         # Внутренний стоп-кран бота на 6.5% общей просадки от старта

# --- ПАРАМЕТРЫ СТРАТЕГИИ v7.5.0-PROP ---
BB_PERIOD = 20
BB_STD = 2.2
ATR_PERIOD = 14
ATR_MULTIPLIER = 1.8
TAKE_PROFIT_PCT = 0.015           # 1.5% TP
RISK_PCT = 0.013                  # 1.3% риска на сделку (ускоренный набор +10% при запасе 4%/8%)
MAX_LEVERAGE = 2.5                # До 2.5x для удержания расчётного объёма при узком ATR
MIN_ATR_PCT = 0.00045

# Комиссии крипто-деривативов (OKX / Bybit Perp в HyroTrader)
FEE_MAKER = 0.0002                # 0.02% Maker (лимитный вход и TP)
FEE_TAKER = 0.00055               # 0.055% Taker (рыночный SL / аварийный выход)

LIMIT_ORDER_TTL_SEC = 300
LIMIT_PRICE_OFFSET = 0.0

COOLDOWN_HOURS = 4
TP_COOLDOWN_HOURS = 2.0        # пауза 2 часа после удачного тейк-профита
RANGE_24H_EDGE_PCT = 0.18     # не шортить в нижних 18% 24h диапазона и не лонговать в верхних 18%
MAX_TRADES_PER_DAY = 3
MAX_CONSECUTIVE_STOPS = 2
MAX_CROSS_DAY_STOPS = 3
CROSS_DAY_CB_HOURS = 12

BB_EXPANSION_MAX = 1.35
IMPULSE_BAR_ATR_MAX = 2.2
MAX_FUNDING_LONG = 0.0003         # +0.03%
MIN_FUNDING_SHORT = -0.0003       # -0.03%

STATE_FILE = "bot_state_prop.json"
HISTORY_FILE = "trades_history_prop.jsonl"

bot = Bot(token=TELEGRAM_BOT_TOKEN) if TELEGRAM_BOT_TOKEN else None
stop_event = asyncio.Event()


# --- СТЕЙТ И ЖУРНАЛ ---
def default_state() -> dict:
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return {
        "mode": EXECUTION_MODE,
        "start_balance": PROP_START_BALANCE,
        "paper_balance": PROP_START_BALANCE,
        "day_start_equity": PROP_START_BALANCE,
        "peak_equity": PROP_START_BALANCE,
        "total_trades": 0,
        "total_wins": 0,
        "total_pnl": 0.0,
        "open_position": None,
        "pending_order": None,
        "last_stop_time": 0,
        "last_exit_price": None,
        "last_exit_time": 0,
        "daily_trades": 0,
        "daily_pnl": 0.0,
        "daily_stop_streak": 0,
        "consecutive_stops": 0,
        "missed_limit_orders": 0,
        "blocked_impulse_signals": 0,
        "prop_locked_reason": None,
        "last_loop_ts": 0,
        "last_skip_reason": "init",
        "last_day": today_str,
    }


def load_state() -> dict:
    state = default_state()
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                state.update(saved)
        except Exception as e:
            logging.error(f"Error reading {STATE_FILE}: {e}")
    return state


def save_state(state: dict) -> None:
    tmp_file = f"{STATE_FILE}.tmp"
    try:
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_file, STATE_FILE)
    except Exception as e:
        logging.error(f"Error saving {STATE_FILE}: {e}")
        if os.path.exists(tmp_file):
            try:
                os.remove(tmp_file)
            except OSError:
                pass


def append_trade_history(record: dict) -> None:
    try:
        with open(HISTORY_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
    except Exception as e:
        logging.error(f"Error appending {HISTORY_FILE}: {e}")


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
        loop = asyncio.get_event_loop()
        if loop.is_running():
            loop.create_task(send_telegram_async(text))
        else:
            asyncio.run(send_telegram_async(text))
    except Exception as e:
        logging.error(f"send_telegram wrapper error: {e}")


# --- РЫНОЧНЫЕ ДАННЫЕ (OKX SWAP + РЕЗЕРВ KRAKEN) ---
def get_ohlc(inst_id: str = OKX_INST_ID, interval: int = TIMEFRAME, limit: int = LIMIT) -> dict | None:
    bar_map = {15: "15m", 60: "1H", 240: "4H"}
    bar_str = bar_map.get(interval, "15m")
    try:
        url = f"https://www.okx.com/api/v5/market/candles?instId={inst_id}&bar={bar_str}&limit={limit}"
        r = requests.get(url, timeout=10)
        r.raise_for_status()
        payload = r.json()
        rows = payload.get("data", []) if isinstance(payload, dict) else []
        if rows:
            rows = list(reversed(rows))  # OKX отдаёт от новых к старым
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
        r = requests.get(f"https://api.kraken.com/0/public/OHLC?pair=XXBTZUSD&interval={interval}", timeout=10)
        data = r.json()
        result = data.get("result", {})
        pair_key = next((k for k in result.keys() if k != "last"), None)
        if not pair_key:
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
        logging.error(f"OHLC fetch error: {e}")
        return None


def get_ticker(inst_id: str = OKX_INST_ID) -> dict | None:
    try:
        r = requests.get(f"https://www.okx.com/api/v5/market/ticker?instId={inst_id}", timeout=8)
        r.raise_for_status()
        rows = r.json().get("data", [])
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
        r = requests.get("https://api.kraken.com/0/public/Ticker?pair=XXBTZUSD", timeout=8)
        result = r.json().get("result", {})
        pair_key = next((k for k in result.keys()), None)
        if not pair_key:
            return None
        t = result[pair_key]
        return {"bid": float(t["b"][0]), "ask": float(t["a"][0]), "last": float(t["c"][0])}
    except Exception as e:
        logging.error(f"Ticker fetch error: {e}")
        return None


def get_derivatives_data(inst_id: str = OKX_INST_ID) -> dict:
    data = {"funding_rate": 0.0, "funding_rate_pct": 0.0, "open_interest": 0.0, "status": "error", "source": "none"}
    try:
        f_res = requests.get(f"https://www.okx.com/api/v5/public/funding-rate?instId={inst_id}", timeout=5)
        if f_res.status_code == 200:
            rows = f_res.json().get("data", [])
            if rows and rows[0].get("fundingRate") not in (None, ""):
                rate = float(rows[0]["fundingRate"])
                data["funding_rate"] = rate
                data["funding_rate_pct"] = rate * 100.0
                data["status"] = "ok"
                data["source"] = "okx"
        oi_res = requests.get(f"https://www.okx.com/api/v5/public/open-interest?instId={inst_id}", timeout=5)
        if oi_res.status_code == 200:
            oi_rows = oi_res.json().get("data", [])
            if oi_rows and oi_rows[0].get("oiCcy") not in (None, ""):
                data["open_interest"] = float(oi_rows[0]["oiCcy"])
    except Exception as e:
        logging.warning(f"Derivatives API warning: {e}")
    return data


# --- ИНДИКАТОРЫ ---
def get_vwap(highs, lows, closes, volumes, periods=20) -> float:
    h_s, l_s, c_s, v_s = highs[-periods:], lows[-periods:], closes[-periods:], volumes[-periods:]
    tp_vol = [((h + l + c) / 3.0) * v for h, l, c, v in zip(h_s, l_s, c_s, v_s)]
    tot_v = sum(v_s)
    return sum(tp_vol) / tot_v if tot_v > 0 else 0.0


def get_atr(data: dict, periods: int = ATR_PERIOD) -> float:
    if not data or len(data["closes"]) < periods + 1:
        return 0.0
    h, l, c = data["highs"], data["lows"], data["closes"]
    trs = [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(-periods, 0)]
    return sum(trs) / len(trs)


def get_24h_range_metrics(closed_ohlc: dict, price: float, bars_24h: int = 96):
    highs = closed_ohlc.get("highs", [])
    lows = closed_ohlc.get("lows", [])
    if len(highs) < 20 or len(lows) < 20:
        return None, None, 0.5
    h_slice = highs[-bars_24h:]
    l_slice = lows[-bars_24h:]
    high_24h = max(h_slice)
    low_24h = min(l_slice)
    rng = high_24h - low_24h
    if rng <= 0:
        return high_24h, low_24h, 0.5
    pos = (price - low_24h) / rng
    return high_24h, low_24h, pos


def get_trend(data: dict) -> str:
    if not data or len(data["closes"]) < 50:
        return "range"
    c = data["closes"]
    ema20 = sum(c[-20:]) / 20.0
    ema50 = sum(c[-50:]) / 50.0
    if ema20 < ema50 * 0.997:
        return "down"
    if ema20 > ema50 * 1.003:
        return "up"
    return "range"


def get_bb(data: dict, num_std: float = BB_STD):
    if not data or len(data["closes"]) < BB_PERIOD:
        return 0.0, 0.0, 0.0, 0.0, 0.0
    c = data["closes"]
    v = data["volumes"]
    ma20 = sum(c[-BB_PERIOD:]) / BB_PERIOD
    std = (sum((x - ma20) ** 2 for x in c[-BB_PERIOD:]) / BB_PERIOD) ** 0.5
    upper = ma20 + num_std * std
    lower = ma20 - num_std * std
    avg_vol = sum(v[-BB_PERIOD:]) / BB_PERIOD
    last_vol = v[-1]
    return upper, ma20, lower, avg_vol, last_vol


def is_volatility_expanding(data: dict, atr: float) -> bool:
    if not data or len(data["closes"]) < 30 or atr <= 0:
        return False
    c, h, l = data["closes"], data["highs"], data["lows"]
    stds = []
    for idx in range(len(c) - 10, len(c)):
        window = c[idx - 19 : idx + 1]
        m = sum(window) / 20.0
        s = (sum((x - m) ** 2 for x in window) / 20.0) ** 0.5
        stds.append(s)
    avg_std10 = sum(stds) / len(stds)
    cur_std = stds[-1]
    bb_exp = avg_std10 > 0 and cur_std > avg_std10 * BB_EXPANSION_MAX
    impulse_bar = (h[-1] - l[-1]) > atr * IMPULSE_BAR_ATR_MAX
    return bb_exp or impulse_bar


# --- OKX LIVE АДАПТЕР ДЛЯ HYROTRADER ---
class OkxPropExecutionAdapter:
    """Адаптер исполнения ордеров на OKX USDT-SWAP (для счёта HyroTrader)."""

    def __init__(self, api_key: str, secret_key: str, passphrase: str, simulated: str = "0"):
        self.api_key = api_key
        self.secret_key = secret_key
        self.passphrase = passphrase
        self.simulated = simulated
        self.base_url = "https://www.okx.com"

    def _sign(self, timestamp: str, method: str, request_path: str, body: str = "") -> str:
        msg = f"{timestamp}{method.upper()}{request_path}{body}"
        mac = hmac.new(self.secret_key.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256)
        import base64
        return base64.b64encode(mac.digest()).decode("utf-8")

    def _request(self, method: str, path: str, body_dict: dict | None = None) -> dict:
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        body_str = json.dumps(body_dict) if body_dict else ""
        headers = {
            "OK-ACCESS-KEY": self.api_key,
            "OK-ACCESS-SIGN": self._sign(ts, method, path, body_str),
            "OK-ACCESS-TIMESTAMP": ts,
            "OK-ACCESS-PASSPHRASE": self.passphrase,
            "Content-Type": "application/json",
        }
        if self.simulated == "1":
            headers["x-simulated-trading"] = "1"
        url = self.base_url + path
        r = requests.request(method, url, headers=headers, data=body_str if body_dict else None, timeout=10)
        r.raise_for_status()
        return r.json()

    def get_account_equity(self) -> float | None:
        res = self._request("GET", "/api/v5/account/balance?ccy=USDT")
        rows = res.get("data", [])
        if rows and rows[0].get("totalEq"):
            return float(rows[0]["totalEq"])
        return None

    def place_post_only_order_with_brackets(
        self, inst_id: str, side: str, sz_contracts: float, price: float, sl_price: float, tp_price: float
    ) -> dict:
        body = {
            "instId": inst_id,
            "tdMode": "cross",
            "side": side,
            "ordType": "post_only",
            "px": f"{price:.1f}",
            "sz": f"{sz_contracts:.2f}",
            "attachAlgoOrds": [
                {
                    "tpTriggerPx": f"{tp_price:.1f}",
                    "tpOrdPx": f"{tp_price:.1f}",
                    "slTriggerPx": f"{sl_price:.1f}",
                    "slOrdPx": "-1",
                }
            ],
        }
        return self._request("POST", "/api/v5/trade/order", body)

    def close_all_market(self, inst_id: str) -> dict:
        return self._request("POST", "/api/v5/trade/close-position", {"instId": inst_id, "mgnMode": "cross"})


okx_client = (
    OkxPropExecutionAdapter(OKX_API_KEY, OKX_SECRET_KEY, OKX_PASSPHRASE, OKX_SIMULATED)
    if EXECUTION_MODE == "OKX_LIVE" and OKX_API_KEY
    else None
)


# --- КОНТРОЛЬ ЭКВИТИ И РИСК-ЛИМИТОВ HYROTRADER ---
def compute_live_equity(state: dict, ticker: dict | None) -> float:
    if EXECUTION_MODE == "OKX_LIVE" and okx_client:
        eq = okx_client.get_account_equity()
        if eq is not None:
            return eq

    bal = float(state.get("paper_balance", PROP_START_BALANCE))
    pos = state.get("open_position")
    if not pos or not ticker:
        return bal

    mark_price = ticker["bid"] if pos["side"] == "buy" else ticker["ask"]
    unrealized = (
        (mark_price - pos["entry"]) * pos["qty"]
        if pos["side"] == "buy"
        else (pos["entry"] - mark_price) * pos["qty"]
    )
    est_exit_fee = mark_price * pos["qty"] * FEE_TAKER
    return bal + unrealized - est_exit_fee


def finalize_trade_close(state: dict, exit_price: float, reason: str, is_stop: bool) -> float:
    pos = state.get("open_position")
    if not pos:
        return 0.0

    qty = float(pos["qty"])
    entry = float(pos["entry"])
    gross_pnl = (exit_price - entry) * qty if pos["side"] == "buy" else (entry - exit_price) * qty
    entry_fee = float(pos.get("entry_fee", entry * qty * FEE_MAKER))
    exit_fee_rate = FEE_TAKER if is_stop else FEE_MAKER
    exit_fee = exit_price * qty * exit_fee_rate
    net_pnl = gross_pnl - entry_fee - exit_fee

    state["paper_balance"] = float(state["paper_balance"]) + net_pnl
    state["total_trades"] = int(state.get("total_trades", 0)) + 1
    state["total_pnl"] = float(state.get("total_pnl", 0.0)) + net_pnl
    state["daily_pnl"] = float(state.get("daily_pnl", 0.0)) + net_pnl
    state["last_exit_price"] = exit_price
    state["last_exit_time"] = int(time.time())

    if net_pnl > 0:
        state["total_wins"] = int(state.get("total_wins", 0)) + 1
        state["daily_stop_streak"] = 0
        state["consecutive_stops"] = 0
    else:
        state["last_stop_time"] = int(time.time())
        state["daily_stop_streak"] = int(state.get("daily_stop_streak", 0)) + 1
        state["consecutive_stops"] = int(state.get("consecutive_stops", 0)) + 1

    state["open_position"] = None
    save_state(state)

    append_trade_history({
        "ts": datetime.now(timezone.utc).isoformat(),
        "side": pos["side"],
        "entry": entry,
        "exit": exit_price,
        "qty": qty,
        "reason": reason,
        "net_pnl": round(net_pnl, 4),
        "balance": round(state["paper_balance"], 2),
    })

    progress_pct = ((state["paper_balance"] - state["start_balance"]) / state["start_balance"]) * 100.0
    send_telegram(
        f"🔔 *Закрытие позиции ({reason})*\n"
        f"Сторона: `{pos['side'].upper()}` | Вход: `${entry:.2f}` -> Выход: `${exit_price:.2f}`\n"
        f"Чистый PnL: `${net_pnl:+.2f}` | Баланс: `${state['paper_balance']:.2f}` ({progress_pct:+.2f}% к цели +10%)"
    )
    return net_pnl


# --- TELEGRAM КОМАНДЫ ---
async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    st = load_state()
    ticker = get_ticker()
    eq = compute_live_equity(st, ticker)
    start_b = float(st["start_balance"])
    day_b = float(st["day_start_equity"])
    tot_ret = ((eq - start_b) / start_b) * 100.0
    day_ret = ((eq - day_b) / day_b) * 100.0
    wr = (st["total_wins"] / st["total_trades"] * 100.0) if st["total_trades"] > 0 else 0.0
    msg = (
        f"📊 *HyroTrader Bot v7.5.0-PROP* (`{EXECUTION_MODE}`)\n"
        f"Эквити: `${eq:.2f}` | Баланс: `${st['paper_balance']:.2f}`\n"
        f"Прогресс к +10%: `{tot_ret:+.2f}%` (лимит DD: `-8.0%`, буфер `-6.5%`)\n"
        f"Дневной PnL (эквити): `{day_ret:+.2f}%` (лимит DD: `-4.0%`, буфер `-2.5%`)\n"
        f"Сделок: `{st['total_trades']}` | WinRate: `{wr:.1f}%`\n"
        f"Последний тик: `{st.get('last_skip_reason')}`"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")


async def cmd_close(update: Update, context: ContextTypes.DEFAULT_TYPE):
    st = load_state()
    if not st.get("open_position"):
        await update.message.reply_text("Нет открытой позиции.")
        return
    ticker = get_ticker()
    if not ticker:
        await update.message.reply_text("Ошибка получения котировки для закрытия.")
        return
    if EXECUTION_MODE == "OKX_LIVE" and okx_client:
        okx_client.close_all_market(OKX_INST_ID)
    px = ticker["bid"] if st["open_position"]["side"] == "buy" else ticker["ask"]
    pnl = finalize_trade_close(st, px, "MANUAL_CLOSE", is_stop=True)
    await update.message.reply_text(f"Позиция закрыта вручную. PnL: `${pnl:+.2f}`")


async def cmd_reset_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    st = load_state()
    st["daily_stop_streak"] = 0
    st["consecutive_stops"] = 0
    st["prop_locked_reason"] = None
    save_state(st)
    await update.message.reply_text("✅ Предохранители стопов и блокировки сброшены.")


async def cmd_sync(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Использование: `/sync 10245.50`", parse_mode="Markdown")
        return
    try:
        new_bal = float(context.args[0].replace(",", ".").replace("$", ""))
        if new_bal <= 0:
            raise ValueError("Balance must be positive")
    except ValueError:
        await update.message.reply_text("❌ Некорректная сумма. Пример: `/sync 10245.50`", parse_mode="Markdown")
        return

    st = load_state()
    old_bal = float(st.get("paper_balance", PROP_START_BALANCE))
    start_b = float(st.get("start_balance", PROP_START_BALANCE))
    st["paper_balance"] = round(new_bal, 4)
    st["total_pnl"] = round(new_bal - start_b, 4)
    st["peak_equity"] = max(float(st.get("peak_equity", start_b)), new_bal)
    if not st.get("open_position"):
        st["day_start_equity"] = round(new_bal, 4)
        st["daily_pnl"] = 0.0
    save_state(st)

    prog_pct = ((new_bal - start_b) / start_b) * 100.0
    await update.message.reply_text(
        f"🔄 *Баланс синхронизирован с биржей*\n"
        f"Было: `${old_bal:.2f}` → Стало: `${new_bal:.2f}`\n"
        f"Прогресс к +10%: `{prog_pct:+.2f}%` | Общий DD лимит: `-8.0%`",
        parse_mode="Markdown",
    )


async def cmd_closed(update: Update, context: ContextTypes.DEFAULT_TYPE):
    st = load_state()
    pos = st.get("open_position")
    pending = st.get("pending_order")

    if not pos:
        if pending:
            st["pending_order"] = None
            save_state(st)
            await update.message.reply_text("🗑️ Ожидающий сигнал отменён (`pending_order` очищен).", parse_mode="Markdown")
        else:
            await update.message.reply_text("❌ Нет открытой позиции для закрытия.")
        return

    exit_px = None
    if context.args:
        try:
            val = float(context.args[0].replace(",", ".").replace("$", ""))
            if val > 0:
                exit_px = val
        except ValueError:
            pass

    if exit_px is None:
        t = get_ticker()
        if not t:
            await update.message.reply_text("❌ Укажите цену выхода: `/closed 60150.0`", parse_mode="Markdown")
            return
        exit_px = float(t["bid"] if pos["side"] == "buy" else t["ask"])

    is_stop = (exit_px <= float(pos["sl"])) if pos["side"] == "buy" else (exit_px >= float(pos["sl"]))
    reason = "MANUAL_SL_CONFIRMED" if is_stop else "MANUAL_CLOSE_CONFIRMED"

    pnl = finalize_trade_close(st, exit_px, reason, is_stop=is_stop)
    await update.message.reply_text(
        f"✅ *Закрытие позиции подтверждено*\n"
        f"Цена выхода: `${exit_px:.2f}` | Net PnL: `${pnl:+.2f}`\n"
        f"Баланс: `${st['paper_balance']:.2f}`\n"
        f"_Если баланс в HyroTrader отличается из-за комиссии, выровняйте через `/sync <сумма>`_.",
        parse_mode="Markdown",
    )


async def cmd_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    st = load_state()
    if st.get("open_position"):
        await update.message.reply_text("⚠️ Позиция уже активна в стейте.")
        return
    pending = st.get("pending_order")
    if not pending:
        await update.message.reply_text("❌ Нет активного сигнала для подтверждения.")
        return

    entry_px = float(pending["limit_px"])
    if context.args:
        try:
            custom_px = float(context.args[0].replace(",", ".").replace("$", ""))
            if custom_px > 0:
                entry_px = custom_px
        except ValueError:
            pass

    qty = float(pending["qty"])
    now_ts = int(time.time())
    st["open_position"] = {
        "side": pending["side"],
        "entry": entry_px,
        "qty": qty,
        "sl": float(pending["sl"]),
        "tp": float(pending["tp"]),
        "entry_fee": entry_px * qty * FEE_MAKER,
        "opened_ts": now_ts,
    }
    st["pending_order"] = None
    st["daily_trades"] = int(st.get("daily_trades", 0)) + 1
    save_state(st)

    await update.message.reply_text(
        f"✅ *Ручной вход подтверждён ({st['open_position']['side'].upper()})*\n"
        f"Цена: `${entry_px:.2f}` | Объём: `{qty:.4f} BTC`\n"
        f"SL: `${st['open_position']['sl']:.2f}` | TP: `${st['open_position']['tp']:.2f}`",
        parse_mode="Markdown",
    )


async def cmd_test_card(update: Update, context: ContextTypes.DEFAULT_TYPE):
    st = load_state()
    ticker = get_ticker()
    ohlc = get_ohlc(limit=60)
    eq = compute_live_equity(st, ticker)

    if ticker and ohlc and len(ohlc["closes"]) >= 20:
        closed = {k: ohlc[k][:-1] for k in ohlc}
        atr = get_atr(closed) or 250.0
        px = float(ticker["bid"])
    else:
        atr = 250.0
        px = 60000.0

    sl_dist = atr * ATR_MULTIPLIER
    risk_usd = eq * RISK_PCT
    qty = min(risk_usd / sl_dist, (eq * MAX_LEVERAGE) / px)
    sl_px = px - sl_dist
    tp_px = px * (1.0 + TAKE_PROFIT_PCT)

    msg = (
        f"🧪 *[TEST] СИГНАЛ LONG (образец карточки)*\n"
        f"Инструмент: `{OKX_INST_ID}` | Цена входа: `${px:.2f}`\n"
        f"Объём: `{qty:.4f} BTC` (риск `${risk_usd:.2f}`)\n"
        f"🛑 SL: `${sl_px:.2f}` | 🎯 TP: `${tp_px:.2f}`\n"
        f"_Тестовое сообщение: стейт и баланс не изменены._"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")


async def cmd_pos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    st = load_state()
    pending = st.get("pending_order")
    if pending:
        rem = max(0, int(pending.get("expires_at", 0) - time.time()))
        msg = (
            f"⏳ *ОТЛОЖЕННЫЙ ОРДЕР ({pending['side'].upper()})*\n"
            f"Цена входа: `${pending['limit_price']:.2f}` | Объём: `{(pending.get('qty') or pending.get('volume') or 0.0):.4f} BTC`\n"
            f"🛑 SL: `${pending['sl']:.2f}` | 🎯 TP: `${pending['tp']:.2f}`\n"
            f"Автоотмена через: `{rem} сек`"
        )
        await update.message.reply_text(msg, parse_mode="Markdown")
        return

    pos = st.get("open_position")
    if not pos:
        await update.message.reply_text("❌ Открытых позиций и активных ордеров нет.")
        return

    ticker = get_ticker()
    if not ticker:
        await update.message.reply_text("⚠️ Не удалось получить текущую котировку.")
        return

    cur_px = float(ticker["bid"]) if pos["side"] == "buy" else float(ticker["ask"])
    entry = float(pos["entry"])
    vol = float(pos.get("qty") or pos.get("volume") or 0.0)
    sl = float(pos["sl"])
    tp = float(pos["tp"])

    if pos["side"] == "buy":
        gross_pnl = (cur_px - entry) * vol
        pnl_pct = ((cur_px - entry) / entry) * 100.0
        dist_sl = ((entry - sl) / entry) * 100.0
        dist_tp = ((tp - entry) / entry) * 100.0
        side_str = "🟢 LONG"
    else:
        gross_pnl = (entry - cur_px) * vol
        pnl_pct = ((entry - cur_px) / entry) * 100.0
        dist_sl = ((sl - entry) / entry) * 100.0
        dist_tp = ((entry - tp) / entry) * 100.0
        side_str = "🔴 SHORT"

    pnl_emoji = "📈" if gross_pnl >= 0 else "📉"
    msg = (
        f"{side_str} *Активная позиция*\n"
        f"💵 Вход: `${entry:.2f}` | Текущая: `${cur_px:.2f}`\n"
        f"📊 Объём: `{vol:.4f} BTC`\n"
        f"{pnl_emoji} Плавающий PnL: `${gross_pnl:+.2f}` (`{pnl_pct:+.2f}%`)\n"
        f"🛑 SL: `${sl:.2f}` (`-{dist_sl:.2f}%`) | 🎯 TP: `${tp:.2f}` (`+{dist_tp:.2f}%`)"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")


async def cmd_sl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    st = load_state()
    pos = st.get("open_position")
    if not pos:
        await update.message.reply_text("❌ Нет открытой позиции для изменения SL.")
        return

    old_sl = float(pos["sl"])
    entry_px = float(pos["entry"])
    side = pos["side"]
    new_sl = None

    if context.args:
        try:
            val = float(context.args[0].replace(",", ".").replace("$", ""))
            if val > 0:
                new_sl = round(val, 2)
        except ValueError:
            await update.message.reply_text("❌ Некорректная цена. Пример: `/sl 60386.34` или просто `/sl`", parse_mode="Markdown")
            return
    else:
        rec = pos.get("recommended_sl")
        if rec is None:
            buf = globals().get("BE_FEE_BUFFER_PCT", 0.0015)
            rec = round(entry_px * (1.0 + buf if side == "buy" else 1.0 - buf), 2)
        new_sl = float(rec)

    t = get_ticker()
    if t:
        cur_px = float(t["bid"] if side == "buy" else t["ask"])
        if side == "buy" and new_sl >= cur_px:
            await update.message.reply_text(
                f"⚠️ Для LONG новый SL (`${new_sl:.2f}`) должен быть ниже текущей цены (`${cur_px:.2f}`).",
                parse_mode="Markdown",
            )
            return
        if side == "sell" and new_sl <= cur_px:
            await update.message.reply_text(
                f"⚠️ Для SHORT новый SL (`${new_sl:.2f}`) должен быть выше текущей цены (`${cur_px:.2f}`).",
                parse_mode="Markdown",
            )
            return

    pos["sl"] = new_sl
    pos["sl_moved_confirmed"] = True
    pos["level_alert_sent"] = False
    st["open_position"] = pos
    save_state(st)

    logging.info(f"[SL UPDATED] {side.upper()} SL: {old_sl:.2f} -> {new_sl:.2f} via /sl")
    await update.message.reply_text(
        f"✅ *Stop-Loss обновлён в боте ({side.upper()})*\n"
        f"Было: `${old_sl:.2f}` → Стало: `${new_sl:.2f}`\n"
        f"Вход: `${entry_px:.2f}` | TP: `${float(pos['tp']):.2f}`",
        parse_mode="Markdown",
    )


async def cmd_shutd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("🛑 Остановка торгового цикла...")
    stop_event.set()


# --- ОСНОВНОЙ ТОРГОВЫЙ ЦИКЛ ---
async def trading_loop():
    send_telegram(f"🚀 *Бот v7.5.0-PROP запущен* | Режим: `{EXECUTION_MODE}` | Депозит: `${PROP_START_BALANCE:.2f}`")
    while not stop_event.is_set():
        try:
            state = load_state()
            now_utc = datetime.now(timezone.utc)
            today_str = now_utc.strftime("%Y-%m-%d")
            now_ts = int(time.time())
            state["last_loop_ts"] = now_ts

            ticker = get_ticker()
            live_equity = compute_live_equity(state, ticker)

            # Сброс дневных метрик в 00:00 UTC (по правилам HyroTrader)
            if state.get("last_day") != today_str:
                state["last_day"] = today_str
                state["daily_trades"] = 0
                state["daily_pnl"] = 0.0
                state["daily_stop_streak"] = 0
                state["day_start_equity"] = live_equity

            state["peak_equity"] = max(float(state.get("peak_equity", live_equity)), live_equity)

            # 1. ЖЁСТКИЙ КОНТРОЛЬ ПРАВИЛ HYROTRADER ПО РЕАЛЬНОМУ ЭКВИТИ
            start_bal = float(state["start_balance"])
            day_start_eq = float(state["day_start_equity"])
            total_dd_pct = (live_equity - start_bal) / start_bal
            daily_dd_pct = (live_equity - day_start_eq) / day_start_eq
            total_gain_pct = total_dd_pct

            # Достигнута цель +10%
            if total_gain_pct >= PROP_PROFIT_TARGET_PCT:
                if state.get("open_position") and ticker:
                    if EXECUTION_MODE == "OKX_LIVE" and okx_client:
                        okx_client.close_all_market(OKX_INST_ID)
                    px = ticker["bid"] if state["open_position"]["side"] == "buy" else ticker["ask"]
                    finalize_trade_close(state, px, "PROP_TARGET_10PCT_REACHED", is_stop=False)
                state["prop_locked_reason"] = "TARGET_10PCT_REACHED"
                state["last_skip_reason"] = "target_10pct_reached"
                save_state(state)
                await asyncio.sleep(30)
                continue

            # Защита общего лимита просадки (буфер -6.5% до порога HyroTrader -8.0%)
            if total_dd_pct <= -BOT_MAX_DD_BUFFER:
                if state.get("open_position") and ticker:
                    if EXECUTION_MODE == "OKX_LIVE" and okx_client:
                        okx_client.close_all_market(OKX_INST_ID)
                    px = ticker["bid"] if state["open_position"]["side"] == "buy" else ticker["ask"]
                    finalize_trade_close(state, px, "EMERGENCY_MAX_DD_GUARD", is_stop=True)
                state["prop_locked_reason"] = f"MAX_DD_GUARD ({total_dd_pct*100:.2f}%)"
                state["last_skip_reason"] = "max_dd_guard"
                save_state(state)
                await asyncio.sleep(30)
                continue

            # Защита дневного лимита просадки (буфер -2.5% до порога HyroTrader -4.0%)
            if daily_dd_pct <= -BOT_DAILY_STOP_BUFFER:
                if state.get("open_position") and ticker:
                    if EXECUTION_MODE == "OKX_LIVE" and okx_client:
                        okx_client.close_all_market(OKX_INST_ID)
                    px = ticker["bid"] if state["open_position"]["side"] == "buy" else ticker["ask"]
                    finalize_trade_close(state, px, "EMERGENCY_DAILY_DD_GUARD", is_stop=True)
                state["last_skip_reason"] = "daily_dd_guard"
                save_state(state)
                await asyncio.sleep(20)
                continue

            if state.get("prop_locked_reason"):
                state["last_skip_reason"] = f"locked:{state['prop_locked_reason']}"
                save_state(state)
                await asyncio.sleep(30)
                continue

            # 2. СОПРОВОЖДЕНИЕ ОТКРЫТОЙ ПОЗИЦИИ (без автозакрытия — ждём /closed)
            pos = state.get("open_position")
            if pos and ticker:
                hit_label = None
                hit_px = None
                if pos["side"] == "buy":
                    if ticker["bid"] <= pos["sl"]:
                        hit_label, hit_px = "STOP-LOSS", pos["sl"]
                    elif ticker["bid"] >= pos["tp"]:
                        hit_label, hit_px = "TAKE-PROFIT", pos["tp"]
                else:
                    if ticker["ask"] >= pos["sl"]:
                        hit_label, hit_px = "STOP-LOSS", pos["sl"]
                    elif ticker["ask"] <= pos["tp"]:
                        hit_label, hit_px = "TAKE-PROFIT", pos["tp"]

                if hit_label and not pos.get("level_alert_sent"):
                    pos["level_alert_sent"] = True
                    state["open_position"] = pos
                    save_state(state)
                    send_telegram(
                        f"🔔 *Достигнут уровень {hit_label}* (`${hit_px:.2f}`)\n"
                        f"Автозакрытие отключено. После закрытия в HyroTrader отправьте `/closed` (или `/closed <цена>`) и `/sync <баланс>`."
                    )
                await asyncio.sleep(10)
                continue

            # 3. ПРОВЕРКА ОЖИДАЮЩЕГО ЛИМИТНОГО ОРДЕРА (ТОЛЬКО ПО /confirm)
            pending = state.get("pending_order")
            if pending:
                if now_ts - pending["created_ts"] > LIMIT_ORDER_TTL_SEC:
                    state["pending_order"] = None
                    state["missed_limit_orders"] = int(state.get("missed_limit_orders", 0)) + 1
                    state["last_skip_reason"] = "limit_ttl_expired"
                    save_state(state)
                    send_telegram("⌛ Сигнал истёк (5 мин без `/confirm`). Поиск новых сигналов возобновлён.")
                else:
                    state["last_skip_reason"] = "waiting_manual_confirm"
                    save_state(state)
                await asyncio.sleep(10)
                continue

            # 4. ПРЕДОХРАНИТЕЛИ СЕРИЙНЫХ СТОПОВ И КУЛДАУНА
            if state.get("consecutive_stops", 0) >= MAX_CROSS_DAY_STOPS:
                if (now_ts - state.get("last_stop_time", 0)) < CROSS_DAY_CB_HOURS * 3600:
                    state["last_skip_reason"] = "cross_day_circuit_breaker"
                    save_state(state)
                    await asyncio.sleep(20)
                    continue
                state["consecutive_stops"] = 0

            if state.get("daily_stop_streak", 0) >= MAX_CONSECUTIVE_STOPS:
                state["last_skip_reason"] = "daily_stop_streak_limit"
                save_state(state)
                await asyncio.sleep(20)
                continue

            if state.get("daily_trades", 0) >= MAX_TRADES_PER_DAY:
                state["last_skip_reason"] = "max_daily_trades"
                save_state(state)
                await asyncio.sleep(20)
                continue

            if (now_ts - state.get("last_stop_time", 0)) < COOLDOWN_HOURS * 3600:
                state["last_skip_reason"] = "cooldown_after_stop"
                save_state(state)
                await asyncio.sleep(20)
                continue

            # 5. ПОЛУЧЕНИЕ ЗАКРЫТЫХ СВЕЧЕЙ И СИГНАЛОВ
            raw_ohlc = get_ohlc()
            if not raw_ohlc or len(raw_ohlc["closes"]) < 55 or not ticker:
                state["last_skip_reason"] = "insufficient_market_data"
                save_state(state)
                await asyncio.sleep(15)
                continue

            # Работаем строго по закрытым свечам (отбрасываем текущую незакрытую)
            closed_ohlc = {k: v[:-1] for k, v in raw_ohlc.items()}
            atr = get_atr(closed_ohlc)
            prev_close = closed_ohlc["closes"][-1]
            if atr <= 0 or (atr / prev_close) < MIN_ATR_PCT:
                state["last_skip_reason"] = "low_atr_flat"
                save_state(state)
                await asyncio.sleep(15)
                continue

            upper, ma20, lower, avg_vol, last_vol = get_bb(closed_ohlc, BB_STD)
            if last_vol < avg_vol * 0.55:
                state["last_skip_reason"] = "low_volume"
                save_state(state)
                await asyncio.sleep(15)
                continue

            vwap = get_vwap(closed_ohlc["highs"], closed_ohlc["lows"], closed_ohlc["closes"], closed_ohlc["volumes"])
            trend = get_trend(closed_ohlc)
            vol_exp = is_volatility_expanding(closed_ohlc, atr)
            vol_spike = last_vol > avg_vol

            bb_long = (prev_close <= lower) and not (trend == "range" and prev_close < lower * 0.996)
            bb_short = (prev_close >= upper) and not (trend == "range" and prev_close > upper * 1.004)
            vwap_long = prev_close > vwap and vol_spike and trend == "up" and prev_close < upper
            vwap_short = prev_close < vwap and vol_spike and trend == "down" and prev_close > lower

            if vol_exp and (bb_long or bb_short) and not (vwap_long or vwap_short):
                state["blocked_impulse_signals"] = int(state.get("blocked_impulse_signals", 0)) + 1
                state["last_skip_reason"] = "anti_impulse_blocked"
                save_state(state)
                await asyncio.sleep(15)
                continue

            long_sig = (bb_long and not vol_exp) or vwap_long
            short_sig = (bb_short and not vol_exp) or vwap_short

            derivs = get_derivatives_data()
            if derivs["status"] == "ok":
                if long_sig and derivs["funding_rate"] > MAX_FUNDING_LONG:
                    long_sig = False
                    state["last_skip_reason"] = "funding_overheated_long"
                if short_sig and derivs["funding_rate"] < MIN_FUNDING_SHORT:
                    short_sig = False
                    state["last_skip_reason"] = "funding_overheated_short"

            sl_dist = atr * ATR_MULTIPLIER
            # Динамическое снижение риска на финишной прямой (+7.5% и выше)
            active_risk_pct = 0.008 if total_gain_pct >= 0.075 else RISK_PCT
            risk_usd = live_equity * active_risk_pct

            if long_sig and trend != "down":
                limit_px = ticker["bid"] - LIMIT_PRICE_OFFSET
                qty = min(risk_usd / sl_dist, (live_equity * MAX_LEVERAGE) / limit_px)
                sl_px = limit_px - sl_dist
                tp_px = limit_px * (1.0 + TAKE_PROFIT_PCT)
                state["pending_order"] = {
                    "side": "buy",
                    "limit_px": limit_px,
                    "qty": qty,
                    "sl": sl_px,
                    "tp": tp_px,
                    "created_ts": now_ts,
                }
                state["last_skip_reason"] = "pending_long_placed"
                save_state(state)
                send_telegram(
                    f"🟢 *СИГНАЛ LONG (ручной ввод на бирже)*\n"
                    f"Инструмент: `{OKX_INST_ID}` | Цена входа: `${limit_px:.2f}`\n"
                    f"Объём: `{qty:.4f} BTC` (риск `${risk_usd:.2f}`)\n"
                    f"🛑 SL: `${sl_px:.2f}` | 🎯 TP: `${tp_px:.2f}`\n"
                    f"После открытия на бирже отправьте `/confirm` (или `/confirm <цена>`)"
                )
                if EXECUTION_MODE == "OKX_LIVE" and okx_client:
                    okx_client.place_post_only_order_with_brackets(
                        OKX_INST_ID, "buy", qty / 0.01, limit_px, sl_px, tp_px
                    )
            elif short_sig and trend != "up":
                limit_px = ticker["ask"] + LIMIT_PRICE_OFFSET
                qty = min(risk_usd / sl_dist, (live_equity * MAX_LEVERAGE) / limit_px)
                sl_px = limit_px + sl_dist
                tp_px = limit_px * (1.0 - TAKE_PROFIT_PCT)
                state["pending_order"] = {
                    "side": "sell",
                    "limit_px": limit_px,
                    "qty": qty,
                    "sl": sl_px,
                    "tp": tp_px,
                    "created_ts": now_ts,
                }
                state["last_skip_reason"] = "pending_short_placed"
                save_state(state)
                send_telegram(
                    f"🔴 *СИГНАЛ SHORT (ручной ввод на бирже)*\n"
                    f"Инструмент: `{OKX_INST_ID}` | Цена входа: `${limit_px:.2f}`\n"
                    f"Объём: `{qty:.4f} BTC` (риск `${risk_usd:.2f}`)\n"
                    f"🛑 SL: `${sl_px:.2f}` | 🎯 TP: `${tp_px:.2f}`\n"
                    f"После открытия на бирже отправьте `/confirm` (или `/confirm <цена>`)"
                )
                if EXECUTION_MODE == "OKX_LIVE" and okx_client:
                    okx_client.place_post_only_order_with_brackets(
                        OKX_INST_ID, "sell", qty / 0.01, limit_px, sl_px, tp_px
                    )
            else:
                state["last_skip_reason"] = f"no_signal (trend={trend})"
                save_state(state)

        except Exception as e:
            logging.exception(f"Error in trading_loop: {e}")

        await asyncio.sleep(15)


async def main():
    if TELEGRAM_BOT_TOKEN:
        app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
        app.add_handler(CommandHandler("stats", cmd_stats))
        app.add_handler(CommandHandler("close", cmd_close))
        app.add_handler(CommandHandler("reset_cb", cmd_reset_cb))
        app.add_handler(CommandHandler("sync", cmd_sync))
        app.add_handler(CommandHandler("confirm", cmd_confirm))
        app.add_handler(CommandHandler("closed", cmd_closed))
        app.add_handler(CommandHandler("test_card", cmd_test_card))
        app.add_handler(CommandHandler("pos", cmd_pos))
        app.add_handler(CommandHandler("sl", cmd_sl))
        app.add_handler(CommandHandler("shutd", cmd_shutd))
        await app.initialize()
        await app.start()
        await app.updater.start_polling()
        await trading_loop()
        await app.updater.stop()
        await app.stop()
        await app.shutdown()
    else:
        await trading_loop()


if __name__ == "__main__":
    asyncio.run(main())
