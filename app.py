import streamlit as st
import requests
import pandas as pd
import time
import os
from datetime import datetime, timedelta, timezone

st.set_page_config(page_title="BTC COI Algo & Option Chain", layout="wide")

IST = timezone(timedelta(hours=5, minutes=30))


def get_ist_now():
    return datetime.now(IST)


TRADES_FILE = "btc_trades_log.csv"
COI_FILE = "btc_coi_log.csv"

DERIBIT_BASE = "https://www.deribit.com" + "/api/v2/public/"
DELTA_BASE = "https://api.india.delta.exchange" + "/v2/"

if "baseline_oi" not in st.session_state:
    st.session_state.baseline_oi = {}
    st.session_state.last_reset_date = None
    st.session_state.touch_high = None
    st.session_state.touch_low = None
    st.session_state.touch_dir = None

if not os.path.exists(TRADES_FILE):
    pd.DataFrame(
        columns=[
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
    ).to_csv(TRADES_FILE, index=False)


def get_deribit_full_data():
    now = get_ist_now()
    today_str = now.strftime("%Y-%m-%d")

    if now.hour == 17 and now.minute >= 35 and st.session_state.last_reset_date != today_str:
        st.session_state.baseline_oi = {}
        st.session_state.last_reset_date = today_str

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
    after_130 = (now.hour == 13 and now.minute >= 30) or now.hour > 13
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


def place_paper_trade(window_name, side, btc_price, delta_df):
    now = get_ist_now()
    today_str = now.strftime("%Y-%m-%d")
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
    new_trade = pd.DataFrame(
        [
            {
                "Date": today_str,
                "Window": window_name,
                "Side": f"{side} ({'PE Sell' if side == 'BULLISH' else 'CE Sell'})",
                "Symbol": sym,
                "Entry_Time": now.strftime("%H:%M:%S"),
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
    trades_df = pd.concat([trades_df, new_trade], ignore_index=True)
    trades_df.to_csv(TRADES_FILE, index=False)
    return sym, entry_price


st.title("BTC Algo + COI Indicator + Option Chain")

now = get_ist_now()
today_str = now.strftime("%Y-%m-%d")
btc_price, trend, call_coi, put_coi, deribit_exp, deribit_df = get_deribit_full_data()
candles = get_delta_candles()
delta_df = get_delta_tickers()

ema16_val = 0.0
if len(candles) >= 2:
    last_closed = candles.iloc[-2]
    current_live = candles.iloc[-1]
    ema16_val = round(float(current_live["ema16"]), 2)
else:
    last_closed = None
    current_live = None

pd.DataFrame(
    [
        {
            "Time": now.strftime("%H:%M:%S"),
            "BTC_Price": round(btc_price, 2),
            "Call_COI": round(call_coi, 2),
            "Put_COI": round(put_coi, 2),
            "Trend": trend,
        }
    ]
).to_csv(COI_FILE, mode="a", header=not os.path.exists(COI_FILE), index=False)

trades_df = pd.read_csv(TRADES_FILE)
for idx, row in trades_df[trades_df["Status"] == "OPEN"].iterrows():
    sym = row["Symbol"]
    curr_opt_price = float(row["Entry_Price"])
    if not delta_df.empty:
        match_t = delta_df[delta_df["symbol"] == sym]
        if not match_t.empty and float(match_t.iloc[0]["mark_price"]) > 0:
            curr_opt_price = float(match_t.iloc[0]["mark_price"])

    exit_reason = None
    if curr_opt_price >= float(row["SL_Price"]):
        exit_reason = "SL_HIT (+100 pts)"
    elif curr_opt_price <= float(row["Target_Price"]):
        exit_reason = "TARGET_HIT (70% Decay)"
    elif now.hour == 1 and now.minute >= 0:
        exit_reason = "TIME_EXIT (1:00 AM IST)"

    if exit_reason:
        pnl = round(float(row["Entry_Price"]) - curr_opt_price, 2)
        trades_df.loc[idx, ["Exit_Time", "Exit_Price", "Exit_Reason", "PnL_Points", "Status"]] = [
            now.strftime("%H:%M:%S"),
            curr_opt_price,
            exit_reason,
            pnl,
            "CLOSED",
        ]
        trades_df.to_csv(TRADES_FILE, index=False)

active_window = "6PM_to_7PM" if now.hour == 18 else ("9PM_to_10PM" if now.hour == 21 else None)
if active_window and trend in ["BULLISH", "BEARISH"] and last_closed is not None and current_live is not None:
    already_traded = not trades_df[(trades_df["Date"] == today_str) & (trades_df["Window"] == active_window)].empty
    if not already_traded:
        if trend == "BULLISH" and last_closed["low"] <= last_closed["ema16"] <= last_closed["high"]:
            st.session_state.touch_high = float(last_closed["high"])
            st.session_state.touch_dir = "BULLISH"
        elif trend == "BEARISH" and last_closed["low"] <= last_closed["ema16"] <= last_closed["high"]:
            st.session_state.touch_low = float(last_closed["low"])
            st.session_state.touch_dir = "BEARISH"

        entry_triggered = False
        if (
            trend == "BULLISH"
            and st.session_state.touch_dir == "BULLISH"
            and st.session_state.touch_high is not None
            and float(current_live["high"]) > st.session_state.touch_high
        ):
            entry_triggered = True
        elif (
            trend == "BEARISH"
            and st.session_state.touch_dir == "BEARISH"
            and st.session_state.touch_low is not None
            and float(current_live["low"]) < st.session_state.touch_low
        ):
            entry_triggered = True

        if entry_triggered:
            place_paper_trade(active_window, trend, btc_price, delta_df)
            st.session_state.touch_high = None
            st.session_state.touch_low = None

tab1, tab2 = st.tabs(["Algo & COI Indicator", "Live Option Chain (Deribit + Delta)"])

with tab1:
    st.caption(f"IST: {now.strftime('%H:%M:%S')} | Deribit Exp: {deribit_exp} | 5m 16 EMA: ${ema16_val:,.2f}")

    m1, m2 = st.columns(2)
    m1.metric("BTC Spot Price", f"${btc_price:,.2f}")
    m2.metric("30% COI Trend", trend)

    m3, m4 = st.columns(2)
    m3.metric("Call COI (ATM +-1000)", f"{call_coi:,.2f} BTC")
    m4.metric("Put COI (ATM +-1000)", f"{put_coi:,.2f} BTC")

    st.subheader("1-Click Manual Trade (Spot +- 1000 Sell)")
    b1, b2, b3 = st.columns(3)
    if b1.button("Manual Sell PUT (Bullish)", use_container_width=True):
        sym, pr = place_paper_trade("MANUAL_TRADE", "BULLISH", btc_price, delta_df)
        st.success(f"Order Placed: {sym} @ ${pr}")
    if b2.button("Manual Sell CALL (Bearish)", use_container_width=True):
        sym, pr = place_paper_trade("MANUAL_TRADE", "BEARISH", btc_price, delta_df)
        st.success(f"Order Placed: {sym} @ ${pr}")
    if b3.button("Reset COI Baseline", use_container_width=True):
        st.session_state.baseline_oi = {}
        st.info("Baseline OI Reset!")

    if os.path.exists(COI_FILE):
        coi_hist = pd.read_csv(COI_FILE)
        st.subheader("Live Change in Open Interest Graph")
        st.line_chart(coi_hist.tail(150).set_index("Time")[["Call_COI", "Put_COI"]])

    st.subheader("Results: 6-7 PM vs 9-10 PM vs Manual")
    trades_df = pd.read_csv(TRADES_FILE)
    p1, p2, p3 = st.columns(3)
    p1.metric("6-7 PM PnL", f"{trades_df[trades_df['Window']=='6PM_to_7PM']['PnL_Points'].sum():,.2f} pts")
    p2.metric("9-10 PM PnL", f"{trades_df[trades_df['Window']=='9PM_to_10PM']['PnL_Points'].sum():,.2f} pts")
    p3.metric("Manual PnL", f"{trades_df[trades_df['Window']=='MANUAL_TRADE']['PnL_Points'].sum():,.2f} pts")
    st.dataframe(trades_df.iloc[::-1], use_container_width=True)

with tab2:
    st.subheader(f"Deribit Live Option Chain (Expiry: {deribit_exp})")
    if not deribit_df.empty:
        d_calls = deribit_df[deribit_df["type"] == "C"][["strike", "oi", "coi", "mark_usd", "iv"]].rename(
            columns={"oi": "Call_OI", "coi": "Call_COI", "mark_usd": "Call_Price($)", "iv": "Call_IV"}
        )
        d_puts = deribit_df[deribit_df["type"] == "P"][["strike", "oi", "coi", "mark_usd", "iv"]].rename(
            columns={"oi": "Put_OI", "coi": "Put_COI", "mark_usd": "Put_Price($)", "iv": "Put_IV"}
        )
        deribit_chain = pd.merge(d_calls, d_puts, on="strike", how="outer").sort_values("strike")
        show_all_d = st.checkbox("Deribit ki sabhi strikes dikhayein (Uncheck = ATM +- 3000)", value=False)
        if not show_all_d:
            deribit_chain = deribit_chain[
                (deribit_chain["strike"] >= btc_price - 3000) & (deribit_chain["strike"] <= btc_price + 3000)
            ]
        st.dataframe(deribit_chain, use_container_width=True, hide_index=True)

    st.markdown("---")
    st.subheader("Delta Exchange India Live Option Chain")
    if not delta_df.empty:
        sel_exp = st.selectbox("Delta Expiry Chunein:", sorted(delta_df["expiry"].unique()), index=0)
        d_sub = delta_df[delta_df["expiry"] == sel_exp]
        del_c = d_sub[d_sub["type"] == "C"][["strike", "oi", "volume", "mark_price"]].rename(
            columns={"oi": "Call_OI", "volume": "Call_Vol", "mark_price": "Call_Price($)"}
        )
        del_p = d_sub[d_sub["type"] == "P"][["strike", "oi", "volume", "mark_price"]].rename(
            columns={"oi": "Put_OI", "volume": "Put_Vol", "mark_price": "Put_Price($)"}
        )
        delta_chain = pd.merge(del_c, del_p, on="strike", how="outer").sort_values("strike")
        delta_chain = delta_chain[
            (delta_chain["strike"] >= btc_price - 3000) & (delta_chain["strike"] <= btc_price + 3000)
        ]
        st.dataframe(delta_chain, use_container_width=True, hide_index=True)

time.sleep(20)
st.rerun()
