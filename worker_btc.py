import time
import os
import requests
import pandas as pd
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))

TRADES_FILE = "btc_trades_log.csv"
COI_FILE = "btc_coi_log.csv"

DERIBIT_BASE = "https://www.deribit.com" + "/api/v2/public/"
DELTA_BASE = "https://api.india.delta.exchange" + "/v2/"


def get_ist_now():
    return datetime.now(IST)


def get_130pm_cycle_key(now_dt):
    reset_today = now_dt.replace(hour=13, minute=30, second=0, microsecond=0)
    if now_dt >= reset_today:
        return now_dt.strftime("%Y-%m-%d") + "_1330"
    prev_day = now_dt - timedelta(days=1)
    return prev_day.strftime("%Y-%m-%d") + "_1330"


def ensure_trades_file():
    if not os.path.exists(TRADES_FILE):
        pd.DataFrame(
            columns=[
                "Date",
                "Side",
                "Symbol",
                "Entry_Time",
                "Entry_Price",
                "SL_Price",
                "Target_Price",
                "Exit_Time",
                "Exit_Price",
                "Exit_Reason",
                "PnL_Points",
                "Status",
            ]
        ).to_csv(TRADES_FILE, index=False)


def get_deribit_data(now_dt, cycle_key, state):
    if state["cycle_key"] != cycle_key:
        state["baseline_oi"] = {}
        state["cycle_key"] = cycle_key

    idx_url = DERIBIT_BASE + "get_index_price?index_name=btc_usd"
    idx_res = requests.get(idx_url, timeout=10).json()
    btc_price = float(idx_res["result"]["index_price"])

    book_url = DERIBIT_BASE + "get_book_summary_by_currency?currency=BTC&kind=option"
    book_res = requests.get(book_url, timeout=10).json()

    rows = []
    for item in book_res.get("result", []):
        parts = item.get("instrument_name", "").split("-")
        if len(parts) == 4:
            rows.append(
                {
                    "instrument": item["instrument_name"],
                    "expiry": parts[1],
                    "strike": float(parts[2]),
                    "type": parts[3],
                    "oi": float(item.get("open_interest", 0) or 0),
                    "mark_usd": round(float(item.get("mark_price", 0) or 0) * btc_price, 2),
                    "iv": round(float(item.get("mark_iv", 0) or 0), 1),
                }
            )

    df = pd.DataFrame(rows)
    if df.empty:
        return btc_price, "NEUTRAL", 0.0, 0.0, "N/A", df

    expiries = sorted(df["expiry"].unique(), key=lambda x: datetime.strptime(x, "%d%b%y"))
    after_130 = (now_dt.hour == 13 and now_dt.minute >= 30) or now_dt.hour > 13
    target_exp = expiries[1] if after_130 and len(expiries) > 1 else expiries[0]
    df_exp = df[df["expiry"] == target_exp].copy()

    if not state["baseline_oi"]:
        state["baseline_oi"] = dict(zip(df_exp["instrument"], df_exp["oi"]))

    df_exp["prev_oi"] = df_exp["instrument"].map(state["baseline_oi"]).fillna(df_exp["oi"])
    df_exp["coi"] = (df_exp["oi"] - df_exp["prev_oi"]).round(2)

    df_range = df_exp[(df_exp["strike"] >= btc_price - 1000) & (df_exp["strike"] <= btc_price + 1000)]
    call_coi = float(df_range[df_range["type"] == "C"]["coi"].sum())
    put_coi = float(df_range[df_range["type"] == "P"]["coi"].sum())

    trend = "NEUTRAL"
    if call_coi > 0 and ((put_coi <= 0 and call_coi > 5) or (put_coi > 0 and ((call_coi - put_coi) / put_coi) * 100 >= 30)):
        trend = "BEARISH"
    elif put_coi > 0 and ((call_coi <= 0 and put_coi > 5) or (call_coi > 0 and ((put_coi - call_coi) / call_coi) * 100 >= 30)):
        trend = "BULLISH"

    return btc_price, trend, call_coi, put_coi, target_exp, df_exp


def get_delta_candles():
    end_ts = int(time.time())
    start_ts = end_ts - (60 * 5 * 60)
    url = DELTA_BASE + f"history/candles?resolution=5m&symbol=BTCUSD&start={start_ts}&end={end_ts}"
    res = requests.get(url, timeout=10).json()
    raw = res.get("result", [])
    if not raw:
        return pd.DataFrame()
    candles = pd.DataFrame(raw).sort_values("time").reset_index(drop=True)
    for col in ["open", "high", "low", "close"]:
        candles[col] = pd.to_numeric(candles[col], errors="coerce")
    candles["ema16"] = candles["close"].ewm(span=16, adjust=False).mean()
    return candles


def get_delta_tickers():
    res = requests.get(DELTA_BASE + "tickers", timeout=10).json()
    tickers = res.get("result", [])
    opt_rows = []
    for t in tickers:
        sym = t.get("symbol", "")
        if sym.startswith("C-BTC-") or sym.startswith("P-BTC-"):
            parts = sym.split("-")
            if len(parts) == 4:
                opt_rows.append(
                    {
                        "symbol": sym,
                        "type": parts[0],
                        "strike": float(parts[2]),
                        "expiry": parts[3],
                        "mark_price": round(float(t.get("mark_price", 0) or 0), 2),
                        "oi": float(t.get("oi", 0) or 0),
                        "volume": float(t.get("volume", 0) or 0),
                    }
                )
    return pd.DataFrame(opt_rows)


def record_trade(mode_name, side, btc_price, delta_df, now_dt):
    today_str = now_dt.strftime("%Y-%m-%d")
    raw_strike = btc_price - 1000 if side == "BULLISH" else btc_price + 1000
    strike = round(raw_strike / 200) * 200
    opt_type = "P" if side == "BULLISH" else "C"

    sym = f"{opt_type}-BTC-{int(strike)}-DAILY"
    entry_price = 150.0
    if not delta_df.empty:
        matches = delta_df[(delta_df["type"] == opt_type) & (delta_df["strike"] == strike)].sort_values("expiry")
        if not matches.empty:
            sym = str(matches.iloc[0]["symbol"])
            mp = float(matches.iloc[0]["mark_price"])
            if mp > 0:
                entry_price = mp

    sl_price = round(entry_price + 100.0, 2)
    target_price = round(entry_price * 0.30, 2)

    trades_df = pd.read_csv(TRADES_FILE)
    new_row = pd.DataFrame(
        [
            {
                "Date": today_str,
                "Side": f"{mode_name}: {side} ({'PE Sell' if side == 'BULLISH' else 'CE Sell'})",
                "Symbol": sym,
                "Entry_Time": now_dt.strftime("%H:%M:%S"),
                "Entry_Price": entry_price,
                "SL_Price": sl_price,
                "Target_Price": target_price,
                "Exit_Time": "",
                "Exit_Price": "",
                "Exit_Reason": "",
                "PnL_Points": 0.0,
                "Status": "OPEN",
            }
        ]
    )
    trades_df = pd.concat([trades_df, new_row], ignore_index=True)
    trades_df.to_csv(TRADES_FILE, index=False)
    print(f"[{now_dt.strftime('%H:%M:%S')}] ENTRY {mode_name}: {sym} @ {entry_price} | SL {sl_price} | TGT {target_price}")


def manage_open_trades(trades_df, delta_df, now_dt):
    changed = False
    for idx, row in trades_df[trades_df["Status"] == "OPEN"].iterrows():
        sym = row["Symbol"]
        curr_price = float(row["Entry_Price"])
        if not delta_df.empty:
            match_t = delta_df[delta_df["symbol"] == sym]
            if not match_t.empty and float(match_t.iloc[0]["mark_price"]) > 0:
                curr_price = float(match_t.iloc[0]["mark_price"])

        exit_reason = None
        if curr_price >= float(row["SL_Price"]):
            exit_reason = "SL_HIT (+100 pts)"
        elif curr_price <= float(row["Target_Price"]):
            exit_reason = "TARGET_HIT (70% Decay)"
        elif now_dt.hour == 1 and now_dt.minute >= 0:
            exit_reason = "TIME_EXIT (1:00 AM IST)"

        if exit_reason:
            pnl = round(float(row["Entry_Price"]) - curr_price, 2)
            trades_df.loc[idx, ["Exit_Time", "Exit_Price", "Exit_Reason", "PnL_Points", "Status"]] = [
                now_dt.strftime("%H:%M:%S"),
                curr_price,
                exit_reason,
                pnl,
                "CLOSED",
            ]
            changed = True
            print(f"[{now_dt.strftime('%H:%M:%S')}] EXIT {sym}: {exit_reason} | PnL {pnl}")

    if changed:
        trades_df.to_csv(TRADES_FILE, index=False)


def main():
    ensure_trades_file()
    state = {
        "cycle_key": None,
        "baseline_oi": {},
        "setup_dir": None,
        "touch_candle_time": None,
        "touch_high": None,
        "touch_low": None,
    }

    print("BTC 24/7 Worker Started...")
    while True:
        try:
            now_dt = get_ist_now()
            cycle_key = get_130pm_cycle_key(now_dt)
            btc_price, trend, call_coi, put_coi, _, _ = get_deribit_data(now_dt, cycle_key, state)
            candles = get_delta_candles()
            delta_df = get_delta_tickers()

            pd.DataFrame(
                [
                    {
                        "Time": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                        "Cycle": cycle_key,
                        "BTC_Price": round(btc_price, 2),
                        "Call_COI": round(call_coi, 2),
                        "Put_COI": round(put_coi, 2),
                        "Trend": trend,
                    }
                ]
            ).to_csv(COI_FILE, mode="a", header=not os.path.exists(COI_FILE), index=False)

            trades_df = pd.read_csv(TRADES_FILE)
            manage_open_trades(trades_df, delta_df, now_dt)

            if len(candles) >= 2 and trend in ["BULLISH", "BEARISH"]:
                last_closed = candles.iloc[-2]
                current_live = candles.iloc[-1]
                touch_candle_ts = int(last_closed["time"])

                # Naya 16 EMA touch check
                if last_closed["low"] <= last_closed["ema16"] <= last_closed["high"]:
                    state["setup_dir"] = trend
                    state["touch_candle_time"] = touch_candle_ts
                    state["touch_high"] = float(last_closed["high"])
                    state["touch_low"] = float(last_closed["low"])

                # Touch ke baad kitni 5-min candles beeti hain (1 se 5 tak hi valid)
                if state["touch_candle_time"] is not None and state["setup_dir"] == trend:
                    candles_since_touch = int((int(current_live["time"]) - state["touch_candle_time"]) // 300)
                    if candles_since_touch > 5:
                        # 5 candle ke baad setup expire
                        state["setup_dir"] = None
                        state["touch_candle_time"] = None
                        state["touch_high"] = None
                        state["touch_low"] = None
                    elif 1 <= candles_since_touch <= 5:
                        already_in_cycle = not trades_df[
                            (trades_df["Date"] == now_dt.strftime("%Y-%m-%d"))
                            & (trades_df["Side"].str.startswith("AUTO:"))
                        ].empty

                        if not already_in_cycle:
                            triggered = False
                            if trend == "BULLISH" and state["touch_high"] is not None:
                                if float(current_live["high"]) > state["touch_high"]:
                                    triggered = True
                            elif trend == "BEARISH" and state["touch_low"] is not None:
                                if float(current_live["low"]) < state["touch_low"]:
                                    triggered = True

                            if triggered:
                                record_trade("AUTO", trend, btc_price, delta_df, now_dt)
                                state["setup_dir"] = None
                                state["touch_candle_time"] = None
                                state["touch_high"] = None
                                state["touch_low"] = None

        except Exception as exc:
            print(f"Worker loop notice: {exc}")

        time.sleep(20)


if __name__ == "__main__":
    main()
