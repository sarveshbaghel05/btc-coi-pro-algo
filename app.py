import os
import json
import time
from io import StringIO
from datetime import datetime, timedelta, timezone
import pandas as pd
import requests
import streamlit as st
import plotly.graph_objects as go

st.set_page_config(page_title="BTC 16 EMA Window Terminal", layout="wide")

IST = timezone(timedelta(hours=5, minutes=30))

TRADES_FILE = "btc_trades_log.csv"
COI_FILE = "btc_coi_log.csv"
BASELINE_FILE = "btc_130pm_baseline.json"
SETTINGS_FILE = "btc_algo_settings.json"

DERIBIT_BASE = "https://www.deribit.com" + "/api/v2/public/"
DELTA_BASE = "https://api.india.delta.exchange" + "/v2/"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/126.0.0.0 Mobile Safari/537.36",
    "Accept": "application/json",
}

GITHUB_REPO = os.environ.get("GITHUB_REPO", "").strip()
GITHUB_BRANCH = os.environ.get("GITHUB_BRANCH", "main").strip()


def get_ist_now():
    return datetime.now(IST)


def get_130pm_cycle_key(now_dt):
    reset_today = now_dt.replace(hour=13, minute=30, second=0, microsecond=0)
    if now_dt >= reset_today:
        return now_dt.strftime("%Y-%m-%d") + "_1330"
    prev_day = now_dt - timedelta(days=1)
    return prev_day.strftime("%Y-%m-%d") + "_1330"


def load_window_settings():
    default_cfg = {"win_6_7_enabled": True, "win_9_1020_enabled": True}
    if os.path.exists(SETTINGS_FILE):
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return {
                        "win_6_7_enabled": bool(data.get("win_6_7_enabled", True)),
                        "win_9_1020_enabled": bool(data.get("win_9_1020_enabled", True)),
                    }
        except Exception:
            pass
    return default_cfg


def save_window_settings(cfg):
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
    except Exception:
        pass


def load_saved_baseline():
    if os.path.exists(BASELINE_FILE):
        try:
            with open(BASELINE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
    return {"cycle_key": None, "saved_at": None, "source": "None", "oi_map": {}}


def save_baseline_to_disk(cycle_key, oi_map, now_dt, source="Live Snapshot"):
    payload = {
        "cycle_key": cycle_key,
        "saved_at": now_dt.strftime("%Y-%m-%d %H:%M:%S IST"),
        "source": source,
        "oi_map": {str(k): float(v) for k, v in oi_map.items()},
    }
    try:
        with open(BASELINE_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f)
    except Exception:
        pass
    return payload


def load_earliest_cycle_oi_from_github(cycle_key):
    if not GITHUB_REPO:
        return None
    cycle_date = cycle_key.split("_")[0]
    try:
        raw_url = f"https://raw.githubusercontent.com/{GITHUB_REPO}/{GITHUB_BRANCH}/data/daily_oi_{cycle_date}.csv"
        r = requests.get(raw_url, headers=HEADERS, timeout=10)
        if r.status_code == 200:
            d_df = pd.read_csv(StringIO(r.text), on_bad_lines="skip")
            if {"instrument", "oi"}.issubset(d_df.columns) and not d_df.empty:
                return dict(
                    zip(
                        d_df["instrument"].astype(str),
                        pd.to_numeric(d_df["oi"], errors="coerce").fillna(0.0),
                    )
                )
    except Exception:
        pass
    return None


def safe_get_json(url, params=None, timeout=12):
    try:
        r = requests.get(url, params=params, headers=HEADERS, timeout=timeout)
        r.raise_for_status()
        return r.json()
    except Exception:
        return {}


TRADE_COLS = [
    "Date",
    "Window",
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

TRADE_STR_COLS = ["Date", "Window", "Side", "Symbol", "Entry_Time", "Exit_Time", "Exit_Reason", "Status"]
TRADE_NUM_COLS = ["Entry_Price", "SL_Price", "Target_Price", "Exit_Price", "PnL_Points"]

COI_COLS = ["Time", "Cycle", "BTC_Price", "Call_COI", "Put_COI", "Trend"]


def safe_read_csv(path, columns=None):
    if not os.path.exists(path):
        return pd.DataFrame(columns=columns or [])
    try:
        df = pd.read_csv(path, on_bad_lines="skip")
        if columns:
            for c in columns:
                if c not in df.columns:
                    df[c] = ""
            df = df[columns]
        if path == TRADES_FILE and not df.empty:
            for sc in TRADE_STR_COLS:
                if sc in df.columns:
                    df[sc] = df[sc].fillna("").astype(str).replace("nan", "")
            for nc in TRADE_NUM_COLS:
                if nc in df.columns:
                    df[nc] = pd.to_numeric(df[nc], errors="coerce").fillna(0.0).astype(float)
        return df
    except Exception:
        return pd.DataFrame(columns=columns or [])


if not os.path.exists(TRADES_FILE):
    pd.DataFrame(columns=TRADE_COLS).to_csv(TRADES_FILE, index=False)


def get_active_window_name(now_dt, cfg):
    mins = now_dt.hour * 60 + now_dt.minute
    # 6:00 PM (18:00 = 1080 min) se 7:00 PM (19:00 = 1140 min) tak
    if 1080 <= mins < 1140:
        return "6PM_7PM" if cfg.get("win_6_7_enabled", True) else None
    # 9:00 PM (21:00 = 1260 min) se 10:20 PM (22:20 = 1340 min) tak
    if 1260 <= mins <= 1340:
        return "9PM_1020PM" if cfg.get("win_9_1020_enabled", True) else None
    return None


def get_deribit_data(now_dt, cycle_key, force_reset=False):
    saved = load_saved_baseline()

    idx_res = safe_get_json(DERIBIT_BASE + "get_index_price", {"index_name": "btc_usd"})
    btc_price = float((idx_res.get("result") or {}).get("index_price") or 0.0)

    book_res = safe_get_json(
        DERIBIT_BASE + "get_book_summary_by_currency",
        {"currency": "BTC", "kind": "option"},
    )
    items = book_res.get("result") or []

    rows = []
    for item in items:
        name = str(item.get("instrument_name") or "")
        parts = name.split("-")
        if len(parts) == 4:
            try:
                strike_val = float(parts[2])
            except ValueError:
                continue
            mark_raw = float(item.get("mark_price") or 0.0)
            rows.append(
                {
                    "instrument": name,
                    "expiry": parts[1],
                    "strike": strike_val,
                    "type": parts[3],
                    "oi": float(item.get("open_interest") or 0.0),
                    "mark_usd": round(mark_raw * btc_price, 2) if btc_price > 0 else 0.0,
                    "iv": round(float(item.get("mark_iv") or 0.0), 1),
                }
            )

    df = pd.DataFrame(rows)
    if df.empty or btc_price <= 0:
        return (
            btc_price,
            "NEUTRAL",
            0.0,
            0.0,
            "N/A",
            df,
            saved.get("saved_at") or "Not Set",
            saved.get("source") or "None",
        )

    try:
        expiries = sorted(df["expiry"].unique(), key=lambda x: datetime.strptime(x, "%d%b%y"))
    except Exception:
        expiries = sorted(df["expiry"].unique())

    after_130 = (now_dt.hour == 13 and now_dt.minute >= 30) or now_dt.hour > 13
    target_exp = expiries[1] if after_130 and len(expiries) > 1 else expiries[0]
    df_exp = df[df["expiry"] == target_exp].copy()

    need_new_baseline = (
        force_reset
        or saved.get("cycle_key") != cycle_key
        or not isinstance(saved.get("oi_map"), dict)
        or len(saved.get("oi_map") or {}) == 0
    )

    if need_new_baseline:
        gh_map = None if force_reset else load_earliest_cycle_oi_from_github(cycle_key)
        if gh_map:
            saved = save_baseline_to_disk(cycle_key, gh_map, now_dt, source="GitHub Daily OI")
        else:
            oi_map = dict(zip(df_exp["instrument"], df_exp["oi"]))
            saved = save_baseline_to_disk(cycle_key, oi_map, now_dt, source="Live Snapshot")

    oi_lookup = saved.get("oi_map") or {}
    df_exp["prev_oi"] = df_exp["instrument"].map(oi_lookup).fillna(df_exp["oi"])
    df_exp["coi"] = (df_exp["oi"] - df_exp["prev_oi"]).round(2)

    df_range = df_exp[(df_exp["strike"] >= btc_price - 1000) & (df_exp["strike"] <= btc_price + 1000)]
    call_coi = float(df_range[df_range["type"] == "C"]["coi"].sum())
    put_coi = float(df_range[df_range["type"] == "P"]["coi"].sum())

    trend = "NEUTRAL"
    if call_coi > 0 and (
        (put_coi <= 0 and call_coi > 5)
        or (put_coi > 0 and ((call_coi - put_coi) / put_coi) * 100 >= 30)
    ):
        trend = "BEARISH"
    elif put_coi > 0 and (
        (call_coi <= 0 and put_coi > 5)
        or (call_coi > 0 and ((put_coi - call_coi) / call_coi) * 100 >= 30)
    ):
        trend = "BULLISH"

    return (
        btc_price,
        trend,
        call_coi,
        put_coi,
        target_exp,
        df_exp,
        saved.get("saved_at") or "Active",
        saved.get("source") or "Live Snapshot",
    )


def fetch_delta_candles_range(start_ts, end_ts, resolution="5m", symbol="BTCUSD"):
    res = safe_get_json(
        DELTA_BASE + "history/candles",
        {
            "resolution": resolution,
            "symbol": symbol,
            "start": int(start_ts),
            "end": int(end_ts),
        },
    )
    raw = res.get("result") or []
    if not raw:
        return pd.DataFrame()
    candles = pd.DataFrame(raw).sort_values("time").reset_index(drop=True)
    for col in ["open", "high", "low", "close", "volume"]:
        if col in candles.columns:
            candles[col] = pd.to_numeric(candles[col], errors="coerce")
    candles["ema16"] = candles["close"].ewm(span=16, adjust=False).mean()
    return candles


def analyze_16ema_setup(candles_df):
    if candles_df.empty or len(candles_df) < 2:
        return 0.0, "Waiting for 5m candles", None, None

    last_closed = candles_df.iloc[-2]
    current_live = candles_df.iloc[-1]
    ema_now = round(float(current_live["ema16"]), 2)

    touched = bool(float(last_closed["low"]) <= float(last_closed["ema16"]) <= float(last_closed["high"]))
    touch_high = float(last_closed["high"]) if touched else None
    touch_low = float(last_closed["low"]) if touched else None

    if touched:
        msg = (
            f"16 EMA Touch Candle | High: ${touch_high:,.2f} (Bullish > High in 1-5 candles) "
            f"| Low: ${touch_low:,.2f} (Bearish < Low in 1-5 candles)"
        )
    else:
        msg = "Waiting for 5m 16 EMA touch + breakout within 1-5 candles"

    return ema_now, msg, touch_high, touch_low


def build_candlestick_ema_figure(candles_df, touch_high=None, touch_low=None, title="BTC 5m Candlestick + 16 EMA"):
    sub = candles_df.tail(70).copy().reset_index(drop=True)
    x_labels = [
        datetime.fromtimestamp(int(t), tz=IST).strftime("%d %b %H:%M")
        for t in pd.to_numeric(sub["time"], errors="coerce").fillna(0)
    ]

    fig = go.Figure()
    fig.add_trace(
        go.Candlestick(
            x=x_labels,
            open=sub["open"],
            high=sub["high"],
            low=sub["low"],
            close=sub["close"],
            name="5m Candle",
        )
    )
    fig.add_trace(
        go.Scatter(
            x=x_labels,
            y=sub["ema16"],
            mode="lines",
            name="16 EMA",
            line=dict(color="#f59e0b", width=2),
        )
    )

    if touch_high is not None:
        fig.add_hline(y=touch_high, line_dash="dot", line_color="#16a34a", annotation_text=f"High: {touch_high:,.1f}")
    if touch_low is not None:
        fig.add_hline(y=touch_low, line_dash="dot", line_color="#dc2626", annotation_text=f"Low: {touch_low:,.1f}")

    fig.update_layout(
        title=title,
        xaxis_title="Time (IST)",
        yaxis_title="Price ($)",
        xaxis_rangeslider_visible=False,
        height=430,
        margin=dict(l=10, r=10, t=40, b=10),
    )
    return fig


def get_delta_tickers():
    res = safe_get_json(DELTA_BASE + "tickers")
    tickers = res.get("result") or []
    opt_rows = []
    for t in tickers:
        sym = str(t.get("symbol") or "")
        if sym.startswith("C-BTC-") or sym.startswith("P-BTC-"):
            parts = sym.split("-")
            if len(parts) == 4:
                try:
                    strike_val = float(parts[2])
                except ValueError:
                    continue
                opt_rows.append(
                    {
                        "symbol": sym,
                        "type": parts[0],
                        "strike": strike_val,
                        "expiry": parts[3],
                        "mark_price": round(float(t.get("mark_price") or 0.0), 2),
                        "oi": float(t.get("oi") or 0.0),
                        "volume": float(t.get("volume") or 0.0),
                    }
                )
    return pd.DataFrame(opt_rows)


def find_atm_strike(strikes_series, spot_price):
    if spot_price <= 0 or strikes_series is None or len(strikes_series) == 0:
        return 0.0
    s_list = sorted(set(float(x) for x in strikes_series if pd.notna(x)))
    if not s_list:
        return 0.0
    return min(s_list, key=lambda x: abs(x - spot_price))


def build_center_strike_chain(calls_df, puts_df, spot_price, center_col="Strike"):
    merged = pd.merge(calls_df, puts_df, on="strike", how="outer").sort_values("strike").reset_index(drop=True)
    atm_val = find_atm_strike(merged["strike"], spot_price)
    merged["ATM"] = merged["strike"].apply(lambda x: ">>> ATM <<<" if x == atm_val and atm_val > 0 else "")
    merged = merged.rename(columns={"strike": center_col})
    call_cols = [c for c in calls_df.columns if c != "strike"]
    put_cols = [p for p in puts_df.columns if p != "strike"]
    return merged[call_cols + ["ATM", center_col] + put_cols], atm_val


def place_manual_trade(window_label, side, btc_price, delta_df, now_dt):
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

    trades_df = safe_read_csv(TRADES_FILE, TRADE_COLS)
    new_row = pd.DataFrame(
        [
            {
                "Date": str(today_str),
                "Window": str(window_label),
                "Side": str(f"{side} ({'PE Sell' if side == 'BULLISH' else 'CE Sell'})"),
                "Symbol": str(sym),
                "Entry_Time": str(now_dt.strftime("%H:%M:%S")),
                "Entry_Price": float(entry_price),
                "SL_Price": float(sl_price),
                "Target_Price": float(target_price),
                "Exit_Time": "",
                "Exit_Price": 0.0,
                "Exit_Reason": "",
                "PnL_Points": 0.0,
                "Status": "OPEN",
            }
        ]
    )
    trades_df = pd.concat([trades_df, new_row], ignore_index=True)
    trades_df.to_csv(TRADES_FILE, index=False)
    return sym, entry_price


def exit_all_open_trades_now(delta_df, now_dt):
    trades_df = safe_read_csv(TRADES_FILE, TRADE_COLS)
    if trades_df.empty or "Status" not in trades_df.columns:
        return 0
    closed_count = 0
    exit_t_str = str(now_dt.strftime("%H:%M:%S"))
    reason_str = "1-CLICK MANUAL EXIT"
    closed_str = "CLOSED"

    for idx in trades_df.index[trades_df["Status"] == "OPEN"].tolist():
        sym = str(trades_df.at[idx, "Symbol"])
        entry_p = float(trades_df.at[idx, "Entry_Price"] or 150.0)
        curr_p = entry_p
        if not delta_df.empty:
            match_t = delta_df[delta_df["symbol"] == sym]
            if not match_t.empty:
                mp = float(match_t.iloc[0]["mark_price"])
                if mp > 0:
                    curr_p = mp
        pnl_pts = float(round(entry_p - curr_p, 2))
        trades_df.at[idx, "Exit_Time"] = exit_t_str
        trades_df.at[idx, "Exit_Price"] = float(curr_p)
        trades_df.at[idx, "Exit_Reason"] = reason_str
        trades_df.at[idx, "PnL_Points"] = pnl_pts
        trades_df.at[idx, "Status"] = closed_str
        closed_count += 1

    if closed_count > 0:
        trades_df.to_csv(TRADES_FILE, index=False)
    return closed_count


def load_saved_coi_history():
    frames = []
    if os.path.exists(COI_FILE):
        df_local = safe_read_csv(COI_FILE)
        if not df_local.empty:
            frames.append(df_local)
    if GITHUB_REPO:
        try:
            url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/data"
            res = safe_get_json(url, {"ref": GITHUB_BRANCH})
            if isinstance(res, list):
                for item in res:
                    name = str(item.get("name") or "")
                    if name.startswith("daily_oi_") and name.endswith(".csv"):
                        raw_url = f"https://raw.githubusercontent.com/{GITHUB_REPO}/{GITHUB_BRANCH}/data/{name}"
                        r = requests.get(raw_url, headers=HEADERS, timeout=10)
                        if r.status_code == 200:
                            d_df = pd.read_csv(StringIO(r.text), on_bad_lines="skip")
                            if "strike" in d_df.columns and "coi" in d_df.columns and "type" in d_df.columns:
                                frames.append(d_df)
        except Exception:
            pass
    return frames


def get_coi_trend_for_timestamp(dt_ist, coi_df, fallback_trend):
    if coi_df is None or coi_df.empty or "Time" not in coi_df.columns or "Trend" not in coi_df.columns:
        return fallback_trend
    temp = coi_df.copy()
    temp["dt"] = pd.to_datetime(temp["Time"], errors="coerce")
    temp = temp.dropna(subset=["dt"])
    if temp.empty:
        return fallback_trend
    target_naive = dt_ist.replace(tzinfo=None)
    temp["diff_sec"] = (temp["dt"] - target_naive).abs().dt.total_seconds()
    nearest = temp.sort_values("diff_sec").iloc[0]
    if float(nearest["diff_sec"]) <= 3600:
        t_val = str(nearest["Trend"]).strip()
        if t_val in ["BULLISH", "BEARISH", "NEUTRAL"]:
            return t_val
    return fallback_trend


def run_backtest(bt_candles, coi_df, use_saved_coi, manual_trend, sl_pts, decay_pct):
    if bt_candles.empty or len(bt_candles) < 18:
        return pd.DataFrame()

    df = bt_candles.copy().sort_values("time").reset_index(drop=True)
    for col in ["open", "high", "low", "close"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df["ema16"] = df["close"].ewm(span=16, adjust=False).mean()

    trades = []
    touch_idx = None
    touch_high = None
    touch_low = None
    open_pos = None

    for i in range(1, len(df)):
        row = df.iloc[i]
        prev = df.iloc[i - 1]
        dt_ist = datetime.fromtimestamp(int(row["time"]), tz=IST)

        active_trend = (
            get_coi_trend_for_timestamp(dt_ist, coi_df, manual_trend) if use_saved_coi else manual_trend
        )

        if open_pos is not None:
            curr_spot = float(row["close"])
            move_pts = abs(curr_spot - open_pos["entry_spot"]) * 0.25
            opt_now = round(
                max(
                    1.0,
                    open_pos["entry_opt"]
                    + move_pts
                    - (open_pos["entry_opt"] * 0.02 * (i - open_pos["entry_i"])),
                ),
                2,
            )
            reason = None
            if opt_now >= open_pos["sl_opt"]:
                reason = f"SL_HIT (+{sl_pts} pts)"
            elif opt_now <= open_pos["tgt_opt"]:
                reason = f"TARGET_HIT ({decay_pct}% Decay)"
            elif dt_ist.hour == 1 and dt_ist.minute >= 0:
                reason = "TIME_EXIT (1:00 AM IST)"

            if reason:
                pnl_pts = round(open_pos["entry_opt"] - opt_now, 2)
                trades.append(
                    {
                        "Entry_Time": open_pos["entry_time"],
                        "Exit_Time": dt_ist.strftime("%Y-%m-%d %H:%M"),
                        "COI_Trend": open_pos["trend"],
                        "Side": open_pos["side"],
                        "Entry_Opt($)": open_pos["entry_opt"],
                        "Exit_Opt($)": opt_now,
                        "Reason": reason,
                        "PnL_Pts": pnl_pts,
                    }
                )
                open_pos = None
            continue

        if active_trend in ["BULLISH", "BEARISH"] and (prev["low"] <= prev["ema16"] <= prev["high"]):
            touch_idx = i - 1
            touch_high = float(prev["high"])
            touch_low = float(prev["low"])

        if open_pos is None and touch_idx is not None and active_trend in ["BULLISH", "BEARISH"]:
            gap = i - touch_idx
            if gap > 5:
                touch_idx = None
            elif 1 <= gap <= 5:
                if active_trend == "BULLISH" and touch_high is not None and float(row["high"]) > touch_high:
                    entry_opt = 150.0
                    open_pos = {
                        "entry_i": i,
                        "entry_time": dt_ist.strftime("%Y-%m-%d %H:%M"),
                        "trend": active_trend,
                        "side": "BULLISH (PE Sell)",
                        "entry_spot": float(row["close"]),
                        "entry_opt": entry_opt,
                        "sl_opt": round(entry_opt + sl_pts, 2),
                        "tgt_opt": round(entry_opt * (1.0 - decay_pct / 100.0), 2),
                    }
                    touch_idx = None
                elif active_trend == "BEARISH" and touch_low is not None and float(row["low"]) < touch_low:
                    entry_opt = 150.0
                    open_pos = {
                        "entry_i": i,
                        "entry_time": dt_ist.strftime("%Y-%m-%d %H:%M"),
                        "trend": active_trend,
                        "side": "BEARISH (CE Sell)",
                        "entry_spot": float(row["close"]),
                        "entry_opt": entry_opt,
                        "sl_opt": round(entry_opt + sl_pts, 2),
                        "tgt_opt": round(entry_opt * (1.0 - decay_pct / 100.0), 2),
                    }
                    touch_idx = None

    return pd.DataFrame(trades)


st.title("BTC 16 EMA Window Terminal + ATM Chain + Backtest")

win_cfg = load_window_settings()

top_c1, top_c2, top_c3 = st.columns([1, 1, 1])
with top_c1:
    if st.button("Refresh Live Data Now", use_container_width=True):
        st.rerun()
with top_c2:
    force_base_reset = st.button("Reset COI Baseline (1:30 PM Cycle)", use_container_width=True)
with top_c3:
    auto_refresh = st.checkbox("Auto-refresh every 30s", value=False)

now_dt = get_ist_now()
cycle_key = get_130pm_cycle_key(now_dt)
btc_price, trend, call_coi, put_coi, deribit_exp, deribit_df, base_saved_at, base_source = get_deribit_data(
    now_dt, cycle_key, force_reset=force_base_reset
)

now_ts = int(time.time())
candles = fetch_delta_candles_range(now_ts - (60 * 5 * 100), now_ts, resolution="5m", symbol="BTCUSD")
delta_df = get_delta_tickers()

ema16_val, ema_status_msg, touch_high_val, touch_low_val = analyze_16ema_setup(candles)
active_win_now = get_active_window_name(now_dt, win_cfg)

if btc_price > 0:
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

trades_df = safe_read_csv(TRADES_FILE, TRADE_COLS)
open_trades_cnt = (
    len(trades_df[trades_df["Status"] == "OPEN"]) if not trades_df.empty and "Status" in trades_df.columns else 0
)

tab1, tab2, tab3 = st.tabs(
    [
        "Trading Terminal (Windows + Candles + 16 EMA)",
        "Option Chain (CALL | ATM STRIKE | PUT)",
        "Backtest (Delta + COI Data)",
    ]
)

with tab1:
    st.caption(
        f"IST: {now_dt.strftime('%H:%M:%S')} | 24h COI Cycle (1:30 PM Reset): {cycle_key} | Baseline: {base_saved_at} ({base_source}) | Active Window: {active_win_now or 'OFF / Outside Window'}"
    )

    st.subheader("Auto Entry Time-Windows (ON / OFF)")
    w1, w2 = st.columns(2)
    with w1:
        s1 = st.toggle("Window 1: 6:00 PM – 7:00 PM IST (Max 1 Trade)", value=win_cfg["win_6_7_enabled"])
    with w2:
        s2 = st.toggle("Window 2: 9:00 PM – 10:20 PM IST", value=win_cfg["win_9_1020_enabled"])

    if s1 != win_cfg["win_6_7_enabled"] or s2 != win_cfg["win_9_1020_enabled"]:
        win_cfg = {"win_6_7_enabled": bool(s1), "win_9_1020_enabled": bool(s2)}
        save_window_settings(win_cfg)
        st.success("Window ON/OFF settings saved.")

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("BTC Spot Price", f"${btc_price:,.2f}" if btc_price > 0 else "No API Data")
    m2.metric("5m 16 EMA", f"${ema16_val:,.2f}" if ema16_val > 0 else "0.00")
    m3.metric("30% COI Trend", trend)
    m4.metric("Open Trades", str(open_trades_cnt))

    st.info(f"**16 EMA Status:** {ema_status_msg}")

    st.subheader("1-Click Manual Trade & 1-Click Exit")
    act1, act2, act3 = st.columns(3)
    with act1:
        if st.button("1-Click SELL PUT (Bullish)", use_container_width=True):
            sym, pr = place_manual_trade("MANUAL", "BULLISH", btc_price, delta_df, now_dt)
            st.success(f"Entered SELL PUT: {sym} @ ${pr}")
            st.rerun()
    with act2:
        if st.button("1-Click SELL CALL (Bearish)", use_container_width=True):
            sym, pr = place_manual_trade("MANUAL", "BEARISH", btc_price, delta_df, now_dt)
            st.success(f"Entered SELL CALL: {sym} @ ${pr}")
            st.rerun()
    with act3:
        if st.button("1-Click EXIT ALL OPEN TRADES", use_container_width=True):
            ex_cnt = exit_all_open_trades_now(delta_df, now_dt)
            if ex_cnt > 0:
                st.warning(f"Closed {ex_cnt} open trade(s) via 1-Click Exit.")
            else:
                st.info("Koi OPEN trade nahi hai.")
            st.rerun()

    st.subheader("5m Candlestick + 16 EMA Chart")
    if not candles.empty and {"time", "open", "high", "low", "close", "ema16"}.issubset(candles.columns):
        candle_fig = build_candlestick_ema_figure(
            candles,
            touch_high=touch_high_val,
            touch_low=touch_low_val,
            title="BTCUSD 5m Candlestick Chart + 16 EMA",
        )
        st.plotly_chart(candle_fig, use_container_width=True)
    else:
        st.warning("5m candle chart abhi load nahi hua hai.")

    coi_hist = safe_read_csv(COI_FILE, COI_COLS)
    if not coi_hist.empty and {"Time", "Call_COI", "Put_COI"}.issubset(coi_hist.columns):
        coi_hist["Call_COI"] = pd.to_numeric(coi_hist["Call_COI"], errors="coerce")
        coi_hist["Put_COI"] = pd.to_numeric(coi_hist["Put_COI"], errors="coerce")
        coi_plot = coi_hist.dropna(subset=["Call_COI", "Put_COI"]).tail(150)
        if not coi_plot.empty:
            st.subheader("24h Change in Open Interest (From 1:30 PM IST)")
            st.line_chart(coi_plot.set_index("Time")[["Call_COI", "Put_COI"]])

    st.subheader("Trades & PnL Log")
    trades_df = safe_read_csv(TRADES_FILE, TRADE_COLS)
    if not trades_df.empty and "PnL_Points" in trades_df.columns:
        total_pnl = float(trades_df["PnL_Points"].sum())
    else:
        total_pnl = 0.0
    st.metric("Total Net PnL (Points)", f"{total_pnl:,.2f} pts")
    st.dataframe(trades_df.iloc[::-1], use_container_width=True)

with tab2:
    st.subheader(f"Deribit Option Chain — CALL (Left) | ATM STRIKE (Center) | PUT (Right) [Exp: {deribit_exp}]")
    if not deribit_df.empty and btc_price > 0:
        d_calls = deribit_df[deribit_df["type"] == "C"][["strike", "oi", "coi", "iv", "mark_usd"]].rename(
            columns={"oi": "CE_OI", "coi": "CE_COI", "iv": "CE_IV", "mark_usd": "CE_Price($)"}
        )
        d_puts = deribit_df[deribit_df["type"] == "P"][["strike", "mark_usd", "iv", "coi", "oi"]].rename(
            columns={"mark_usd": "PE_Price($)", "iv": "PE_IV", "coi": "PE_COI", "oi": "PE_OI"}
        )
        d_chain, d_atm = build_center_strike_chain(d_calls, d_puts, btc_price, center_col="Strike")
        st.metric("Deribit ATM Strike", f"${d_atm:,.0f}")
        show_all_d = st.checkbox("Deribit ki sabhi strikes dikhayein (Uncheck = ATM +- 3000)", value=False)
        if not show_all_d:
            d_chain = d_chain[(d_chain["Strike"] >= btc_price - 3000) & (d_chain["Strike"] <= btc_price + 3000)]
        st.dataframe(d_chain, use_container_width=True, hide_index=True)
    else:
        st.warning("Deribit option chain abhi connect/load nahi ho pa rahi hai.")

    st.markdown("---")
    st.subheader("Delta Exchange India Option Chain — CALL (Left) | ATM STRIKE (Center) | PUT (Right)")
    if not delta_df.empty and btc_price > 0:
        sel_exp = st.selectbox("Delta Expiry Chunein:", sorted(delta_df["expiry"].unique()), index=0)
        d_sub = delta_df[delta_df["expiry"] == sel_exp]
        del_c = d_sub[d_sub["type"] == "C"][["strike", "oi", "volume", "mark_price"]].rename(
            columns={"oi": "CE_OI", "volume": "CE_Vol", "mark_price": "CE_Price($)"}
        )
        del_p = d_sub[d_sub["type"] == "P"][["strike", "mark_price", "volume", "oi"]].rename(
            columns={"mark_price": "PE_Price($)", "volume": "PE_Vol", "oi": "PE_OI"}
        )
        del_chain, del_atm = build_center_strike_chain(del_c, del_p, btc_price, center_col="Strike")
        st.metric("Delta ATM Strike", f"${del_atm:,.0f}")
        del_chain = del_chain[(del_chain["Strike"] >= btc_price - 3000) & (del_chain["Strike"] <= btc_price + 3000)]
        st.dataframe(del_chain, use_container_width=True, hide_index=True)
    else:
        st.warning("Delta Exchange option chain abhi connect/load nahi ho pa rahi hai.")

with tab3:
    st.subheader("Historical Backtest (Delta Exchange Candles + Change in OI Data)")
    b_col1, b_col2 = st.columns(2)
    with b_col1:
        days_back = st.slider("Kitne din ka Delta historical data lein?", min_value=1, max_value=15, value=3)
    with b_col2:
        use_coi_hist = st.checkbox("Saved Change in OI (COI) data se trend match karein", value=True)

    p_col1, p_col2, p_col3 = st.columns(3)
    with p_col1:
        fallback_trend = st.selectbox("Fallback / Manual COI Trend:", ["BULLISH", "BEARISH"], index=0)
    with p_col2:
        sl_pts = st.number_input("Stop-Loss Points:", min_value=10.0, max_value=1000.0, value=100.0, step=10.0)
    with p_col3:
        decay_pct = st.number_input("Target Decay (%):", min_value=10.0, max_value=100.0, value=70.0, step=5.0)

    coi_frames = load_saved_coi_history()
    coi_combined = pd.concat(coi_frames, ignore_index=True) if coi_frames else pd.DataFrame()
    if (
        not coi_combined.empty
        and "Trend" not in coi_combined.columns
        and {"type", "coi"}.issubset(coi_combined.columns)
    ):
        c_sum = coi_combined[coi_combined["type"] == "C"]["coi"].sum()
        p_sum = coi_combined[coi_combined["type"] == "P"]["coi"].sum()
        derived_trend = "BULLISH" if p_sum > c_sum else ("BEARISH" if c_sum > p_sum else "NEUTRAL")
        coi_combined["Trend"] = derived_trend

    if st.button("Fetch Historical Data & Run Backtest", use_container_width=True):
        end_hist_ts = int(time.time())
        start_hist_ts = end_hist_ts - int(days_back * 86400)
        hist_candles = fetch_delta_candles_range(start_hist_ts, end_hist_ts, resolution="5m", symbol="BTCUSD")
        if hist_candles.empty:
            st.error("Delta Exchange historical candle data nahi mil saka.")
        else:
            bt_res = run_backtest(hist_candles, coi_combined, use_coi_hist, fallback_trend, sl_pts, decay_pct)
            if bt_res.empty:
                st.warning("Chune gaye historical data par 16 EMA (1-5 candle breakout) koi trade nahi mila.")
            else:
                st.metric("Historical Backtest Net PnL (Points)", f"{bt_res['PnL_Pts'].sum():,.2f} pts")
                st.dataframe(bt_res, use_container_width=True, hide_index=True)

if auto_refresh:
    time.sleep(30)
    st.rerun()
