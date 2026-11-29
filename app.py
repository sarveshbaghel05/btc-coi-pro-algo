import os
import time
import requests
import pandas as pd
import streamlit as st
from datetime import datetime, timedelta, timezone

st.set_page_config(page_title="BTC COI Algo, Option Chain & Backtest", layout="wide")

IST = timezone(timedelta(hours=5, minutes=30))

TRADES_FILE = "btc_trades_log.csv"
COI_FILE = "btc_coi_log.csv"

DERIBIT_BASE = "https://www.deribit.com" + "/api/v2/public/"
DELTA_BASE = "https://api.india.delta.exchange" + "/v2/"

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


if "baseline_oi" not in st.session_state:
    st.session_state.baseline_oi = {}
    st.session_state.cycle_key = None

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


def get_deribit_data(now_dt, cycle_key):
    if st.session_state.cycle_key != cycle_key:
        st.session_state.baseline_oi = {}
        st.session_state.cycle_key = cycle_key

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

    if not st.session_state.baseline_oi:
        st.session_state.baseline_oi = dict(zip(df_exp["instrument"], df_exp["oi"]))

    df_exp["prev_oi"] = df_exp["instrument"].map(st.session_state.baseline_oi).fillna(df_exp["oi"])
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
    start_ts = end_ts - (60 * 5 * 80)
    url = DELTA_BASE + f"history/candles?resolution=5m&symbol=BTCUSD&start={start_ts}&end={end_ts}"
    res = requests.get(url, timeout=10).json()
    raw = res.get("result", [])
    if not raw:
        return pd.DataFrame()
    candles = pd.DataFrame(raw).sort_values("time").reset_index(drop=True)
    candles["close"] = pd.to_numeric(candles["close"], errors="coerce")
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


def place_manual_trade(side, btc_price, delta_df, now_dt):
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
                "Side": f"MANUAL: {side} ({'PE Sell' if side == 'BULLISH' else 'CE Sell'})",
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
    return sym, entry_price


def build_center_strike_chain(calls_df, puts_df, center_col="Strike"):
    merged = pd.merge(calls_df, puts_df, on="strike", how="outer").sort_values("strike")
    merged = merged.rename(columns={"strike": center_col})
    call_cols = [c for c in calls_df.columns if c != "strike"]
    put_cols = [p for p in puts_df.columns if p != "strike"]
    return merged[call_cols + [center_col] + put_cols]


def list_saved_candle_dates():
    dates = set()
    for fname in os.listdir("."):
        if fname.startswith("daily_candles_") and fname.endswith(".csv"):
            dates.add(fname.replace("daily_candles_", "").replace(".csv", ""))
    if GITHUB_REPO:
        try:
            url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/data"
            res = requests.get(url, params={"ref": GITHUB_BRANCH}, timeout=10)
            if res.status_code == 200:
                for item in res.json():
                    name = item.get("name", "")
                    if name.startswith("daily_candles_") and name.endswith(".csv"):
                        dates.add(name.replace("daily_candles_", "").replace(".csv", ""))
        except Exception:
            pass
    return sorted(list(dates), reverse=True)


def load_saved_candles(date_str):
    local_file = f"daily_candles_{date_str}.csv"
    if os.path.exists(local_file):
        return pd.read_csv(local_file)
    if GITHUB_REPO:
        raw_url = f"https://raw.githubusercontent.com/{GITHUB_REPO}/{GITHUB_BRANCH}/data/daily_candles_{date_str}.csv"
        res = requests.get(raw_url, timeout=10)
        if res.status_code == 200:
            from io import StringIO

            return pd.read_csv(StringIO(res.text))
    return pd.DataFrame()


def run_backtest_on_candles(bt_df, trend_choice, sl_pts, decay_pct):
    if bt_df.empty or len(bt_df) < 18:
        return pd.DataFrame()

    df = bt_df.copy().sort_values("time").reset_index(drop=True)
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

        if open_pos is not None:
            curr_spot = float(row["close"])
            # Approximate OTM option premium movement for backtest simulation
            move_points = abs(curr_spot - open_pos["entry_spot"]) * 0.25
            opt_now = round(max(1.0, open_pos["entry_opt"] + (move_points if curr_spot != open_pos["entry_spot"] else 0.0) - (open_pos["entry_opt"] * 0.02 * (i - open_pos["entry_i"]))), 2)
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
                        "Side": open_pos["side"],
                        "Entry_Opt($)": open_pos["entry_opt"],
                        "Exit_Opt($)": opt_now,
                        "Reason": reason,
                        "PnL_Pts": pnl_pts,
                    }
                )
                open_pos = None
            continue

        if prev["low"] <= prev["ema16"] <= prev["high"]:
            touch_idx = i - 1
            touch_high = float(prev["high"])
            touch_low = float(prev["low"])

        if open_pos is None and touch_idx is not None:
            candles_gap = i - touch_idx
            if candles_gap > 5:
                touch_idx = None
            elif 1 <= candles_gap <= 5:
                if trend_choice == "BULLISH" and touch_high is not None and float(row["high"]) > touch_high:
                    entry_opt = 150.0
                    open_pos = {
                        "entry_i": i,
                        "entry_time": dt_ist.strftime("%Y-%m-%d %H:%M"),
                        "side": "BULLISH (PE Sell)",
                        "entry_spot": float(row["close"]),
                        "entry_opt": entry_opt,
                        "sl_opt": round(entry_opt + sl_pts, 2),
                        "tgt_opt": round(entry_opt * (1.0 - decay_pct / 100.0), 2),
                    }
                    touch_idx = None
                elif trend_choice == "BEARISH" and touch_low is not None and float(row["low"]) < touch_low:
                    entry_opt = 150.0
                    open_pos = {
                        "entry_i": i,
                        "entry_time": dt_ist.strftime("%Y-%m-%d %H:%M"),
                        "side": "BEARISH (CE Sell)",
                        "entry_spot": float(row["close"]),
                        "entry_opt": entry_opt,
                        "sl_opt": round(entry_opt + sl_pts, 2),
                        "tgt_opt": round(entry_opt * (1.0 - decay_pct / 100.0), 2),
                    }
                    touch_idx = None

    return pd.DataFrame(trades)


st.title("BTC Algo + Center-Strike Option Chain + Backtest")

now_dt = get_ist_now()
cycle_key = get_130pm_cycle_key(now_dt)
btc_price, trend, call_coi, put_coi, deribit_exp, deribit_df = get_deribit_data(now_dt, cycle_key)
candles = get_delta_candles()
delta_df = get_delta_tickers()

ema16_val = round(float(candles.iloc[-1]["ema16"]), 2) if len(candles) >= 1 else 0.0

tab1, tab2, tab3 = st.tabs(
    [
        "Algo & COI Indicator",
        "Option Chain (CALL | STRIKE | PUT)",
        "Backtest (Saved Data)",
    ]
)

with tab1:
    st.caption(
        f"IST: {now_dt.strftime('%H:%M:%S')} | 24h COI Cycle (1:30 PM Reset): {cycle_key} | Deribit Exp: {deribit_exp} | 5m 16 EMA: ${ema16_val:,.2f}"
    )

    m1, m2 = st.columns(2)
    m1.metric("BTC Spot Price", f"${btc_price:,.2f}")
    m2.metric("30% COI Trend", trend)

    m3, m4 = st.columns(2)
    m3.metric("Call COI (ATM +-1000)", f"{call_coi:,.2f} BTC")
    m4.metric("Put COI (ATM +-1000)", f"{put_coi:,.2f} BTC")

    st.subheader("1-Click Manual Trade (Spot +- 1000 Sell)")
    b1, b2, b3 = st.columns(3)
    if b1.button("Manual Sell PUT (Bullish)", use_container_width=True):
        sym, pr = place_manual_trade("BULLISH", btc_price, delta_df, now_dt)
        st.success(f"Placed: {sym} @ ${pr}")
    if b2.button("Manual Sell CALL (Bearish)", use_container_width=True):
        sym, pr = place_manual_trade("BEARISH", btc_price, delta_df, now_dt)
        st.success(f"Placed: {sym} @ ${pr}")
    if b3.button("Reset COI Baseline Now", use_container_width=True):
        st.session_state.baseline_oi = {}
        st.info("Baseline OI Reset!")

    if os.path.exists(COI_FILE):
        coi_hist = pd.read_csv(COI_FILE)
        st.subheader("24h Change in Open Interest (From 1:30 PM IST)")
        st.line_chart(coi_hist.tail(200).set_index("Time")[["Call_COI", "Put_COI"]])

    st.subheader("Trades & PnL Log")
    trades_df = pd.read_csv(TRADES_FILE)
    total_pnl = float(trades_df["PnL_Points"].sum()) if not trades_df.empty else 0.0
    st.metric("Total Net PnL (Points)", f"{total_pnl:,.2f} pts")
    st.dataframe(trades_df.iloc[::-1], use_container_width=True)

with tab2:
    st.subheader(f"Deribit Option Chain — CALL (Left) | STRIKE (Center) | PUT (Right) [Exp: {deribit_exp}]")
    if not deribit_df.empty:
        d_calls = deribit_df[deribit_df["type"] == "C"][["strike", "oi", "coi", "iv", "mark_usd"]].rename(
            columns={"oi": "CE_OI", "coi": "CE_COI", "iv": "CE_IV", "mark_usd": "CE_Price($)"}
        )
        d_puts = deribit_df[deribit_df["type"] == "P"][["strike", "mark_usd", "iv", "coi", "oi"]].rename(
            columns={"mark_usd": "PE_Price($)", "iv": "PE_IV", "coi": "PE_COI", "oi": "PE_OI"}
        )
        d_chain = build_center_strike_chain(d_calls, d_puts, center_col="Strike")
        show_all_d = st.checkbox("Deribit ki sabhi strikes dikhayein (Uncheck = ATM +- 3000)", value=False)
        if not show_all_d:
            d_chain = d_chain[(d_chain["Strike"] >= btc_price - 3000) & (d_chain["Strike"] <= btc_price + 3000)]
        st.dataframe(d_chain, use_container_width=True, hide_index=True)

    st.markdown("---")
    st.subheader("Delta Exchange India Option Chain — CALL (Left) | STRIKE (Center) | PUT (Right)")
    if not delta_df.empty:
        sel_exp = st.selectbox("Delta Expiry Chunein:", sorted(delta_df["expiry"].unique()), index=0)
        d_sub = delta_df[delta_df["expiry"] == sel_exp]
        del_c = d_sub[d_sub["type"] == "C"][["strike", "oi", "volume", "mark_price"]].rename(
            columns={"oi": "CE_OI", "volume": "CE_Vol", "mark_price": "CE_Price($)"}
        )
        del_p = d_sub[d_sub["type"] == "P"][["strike", "mark_price", "volume", "oi"]].rename(
            columns={"mark_price": "PE_Price($)", "volume": "PE_Vol", "oi": "PE_OI"}
        )
        del_chain = build_center_strike_chain(del_c, del_p, center_col="Strike")
        del_chain = del_chain[(del_chain["Strike"] >= btc_price - 3000) & (del_chain["Strike"] <= btc_price + 3000)]
        st.dataframe(del_chain, use_container_width=True, hide_index=True)

with tab3:
    st.subheader("Backtest on Saved Daily Data (16 EMA + 1-5 Candle Breakout)")
    saved_dates = list_saved_candle_dates()
    col_b1, col_b2, col_b3 = st.columns(3)
    with col_b1:
        bt_trend = st.selectbox("Trend Direction for Backtest:", ["BULLISH", "BEARISH"], index=0)
    with col_b2:
        sl_pts = st.number_input("Stop-Loss Points:", min_value=10.0, max_value=1000.0, value=100.0, step=10.0)
    with col_b3:
        decay_pct = st.number_input("Target Decay (%):", min_value=10.0, max_value=100.0, value=70.0, step=5.0)

    if saved_dates:
        sel_date = st.selectbox("Saved Date Chunein:", saved_dates, index=0)
        bt_candles = load_saved_candles(sel_date)
    else:
        st.info("Abhi saved daily candle file nahi mili hai; live 5m candles par test run kiya ja sakta hai.")
        bt_candles = candles

    if st.button("Run Backtest Now", use_container_width=True):
        res_df = run_backtest_on_candles(bt_candles, bt_trend, sl_pts, decay_pct)
        if res_df.empty:
            st.warning("Is data par koi 16 EMA (1-5 candle breakout) trade trigger nahi hua.")
        else:
            st.metric("Backtest Total PnL (Points)", f"{res_df['PnL_Pts'].sum():,.2f} pts")
            st.dataframe(res_df, use_container_width=True, hide_index=True)

time.sleep(20)
st.rerun()
