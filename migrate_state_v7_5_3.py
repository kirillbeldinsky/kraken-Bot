import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

STATE_PATH = Path("bot_state_prop.json")
HISTORY_PATH = Path("trades_history.jsonl")
BACKUP_DIR = Path("archive_old_runs")
BACKUP_DIR.mkdir(exist_ok=True)

# 1. Резервная копия исходных файлов сервера
ts_tag = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
if STATE_PATH.exists():
    shutil.copy2(STATE_PATH, BACKUP_DIR / f"bot_state_prop_{ts_tag}.json")
if HISTORY_PATH.exists():
    shutil.copy2(HISTORY_PATH, BACKUP_DIR / f"trades_history_{ts_tag}.jsonl")

old = {}
if STATE_PATH.exists():
    old = json.loads(STATE_PATH.read_text(encoding="utf-8"))

# 2. Перенос реальных метрик в схему v7.5.3-prop
today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
is_same_day = (old.get("last_day") == today_utc)

cur_balance = float(old.get("paper_balance", old.get("balance", 5000.0)))
day_start = float(old.get("day_start_equity", old.get("day_start_balance", cur_balance))) if is_same_day else cur_balance
peak_bal = max(float(old.get("peak_equity", old.get("peak_balance", cur_balance))), cur_balance)

migrated_state = {
    "balance": round(cur_balance, 4),
    "day_start_balance": round(day_start, 4),
    "peak_balance": round(peak_bal, 4),
    "total_trades": int(old.get("total_trades", 0)),
    "total_wins": int(old.get("total_wins", 0)),
    "total_pnl": round(float(old.get("total_pnl", cur_balance - 5000.0)), 4),
    "daily_trades": int(old.get("daily_trades", 0)) if is_same_day else 0,
    "daily_pnl": round(float(old.get("daily_pnl", 0.0)), 4) if is_same_day else 0.0,
    "daily_stop_streak": int(old.get("daily_stop_streak", 0)) if is_same_day else 0,
    "consecutive_stops": int(old.get("consecutive_stops", 0)),
    "last_day": today_utc,
    "last_stop_time": float(old.get("last_stop_time", 0.0)),
    "last_tp_time": float(old.get("last_tp_time", 0.0)),
    "last_exit_price": float(old.get("last_exit_price", 0.0)),
    "last_exit_time": float(old.get("last_exit_time", 0.0)),
    "last_loop_ts": 0.0,
    "last_skip_reason": "migrated_from_v7_5_0",
    "skip_counts": {},
    "pending_order": None,
    "open_position": None,
}

# Атомарная запись обновлённого стейта
tmp_path = Path("bot_state_prop.json.tmp")
with open(tmp_path, "w", encoding="utf-8") as f:
    json.dump(migrated_state, f, indent=2, ensure_ascii=False)
    f.flush()
    os.fsync(f.fileno())
os.replace(tmp_path, STATE_PATH)

print("OK: Реальная статистика перенесена в схему v7.5.3-prop:")
print(json.dumps(migrated_state, indent=2, ensure_ascii=False))