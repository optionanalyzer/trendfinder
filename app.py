"""
Combined Market Intelligence Terminal (Upgraded Edition)
========================================================
Run with:
    streamlit run fno_market_terminal.py

Upgrades included:
- Tab 1 (FnO Positional Terminal):
  * Live OI Flow Signal Banner (Active Bullish / Bearish Shift / Active Bearish / Short Covering)
  * 4-Color MACD-Style Net OI Momentum Chart (catches Put unwinding immediately)
  * 3-Minute Incremental OI Delta Histogram (shows exact bar-by-bar flow)
  * Reset Data button (clears baseline + history + disk files and re-anchors live ATM)
  * Per-symbol/expiry isolated history with automatic CSV reload & explicit strike sorting
- Tab 2 (Momentum Scanner):
  * Strict NSE FnO-only equity universe (zero cash-only stocks)
  * 10-thread parallel historical caching & live scanning
  * Wilder's RSI(10) matching TradingView + non-repainting closed 5-minute bar evaluation
  * True Daily Chg % vs previous trading day's close + deduplicated Telegram breakout alerts
- Tab 3 (Sector Scope): Real-time sectoral heat map & constituent drill-down
- Tab 4 (Live Sheet): Live OI tracker with 3-min Delta & fixed Sideways strength logic
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import sqlite3
import threading
import time
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import pytz
import requests
from requests.adapters import HTTPAdapter
import streamlit as st
from streamlit_autorefresh import st_autorefresh

# ===================================================================
# 0. PAGE CONFIGURATION & GLOBAL VARIABLES
# ===================================================================
st.set_page_config(page_title="Market Terminal", layout="wide", page_icon="📈")

IST = pytz.timezone("Asia/Kolkata")
BASE_URL = "https://api.upstox.com/v2"
NSE_INSTRUMENTS_URL = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"

# Helper to read secrets safely (supports st.secrets, environment variables, or fallback string)
def _get_secret(key: str, default: str = "") -> str:
    try:
        if key in st.secrets:
            return str(st.secrets[key])
    except Exception:
        pass
    return os.getenv(key, default)


# ⚠️ Set these in .streamlit/secrets.toml, environment variables, or paste your rotated tokens below
ACCESS_TOKEN = _get_secret("UPSTOX_ACCESS_TOKEN", "eyJ0eXAiOiJKV1QiLCJrZXlfaWQiOiJza192MS4wIiwiYWxnIjoiSFMyNTYifQ.eyJzdWIiOiIzTUJDMzIiLCJqdGkiOiI2YTkwNDljOGZiZmVkMzMwYmI0ZGEwY2IiLCJpc011bHRpQ2xpZW50IjpmYWxzZSwiaXNQbHVzUGxhbiI6ZmFsc2UsImlzRXh0ZW5kZWQiOnRydWUsImlhdCI6MTc4Nzg0MDk2OCwiaXNzIjoidWRhcGktZ2F0ZXdheS1zZXJ2aWNlIiwiZXhwIjoxODE5NDA0MDAwfQ.q4pIS3RWrJeWDl3KvPosg0kO0vKRSIAKXXZ2Sx4j3jU")
TELEGRAM_BOT_TOKEN = _get_secret("TELEGRAM_BOT_TOKEN", "9186869052:AAEiURxQEZ1Ec_-jcOcpLdfWNtw-I9fTDZ0")
TELEGRAM_CHAT_ID = _get_secret("TELEGRAM_CHAT_ID", "783069669")

# Scanner concurrency settings
SCANNER_MAX_WORKERS = 10
SCANNER_REQUEST_TIMEOUT = 15
SCANNER_MAX_RETRIES = 2


# ===================================================================
# 1. DATABASE & SINGLE-SESSION AUTHENTICATION ENGINE
# ===================================================================
@st.cache_resource
def init_db():
    conn = sqlite3.connect("fno_users.db")
    c = conn.cursor()
    c.execute(
        """CREATE TABLE IF NOT EXISTS users
           (username TEXT PRIMARY KEY, password TEXT, active_session TEXT)"""
    )
    default_pw = hashlib.sha256("admin123".encode()).hexdigest()
    c.execute(
        "INSERT OR IGNORE INTO users (username, password, active_session) VALUES (?, ?, ?)",
        ("admin", default_pw, None),
    )
    conn.commit()
    conn.close()
    return True


init_db()

if "session_id" not in st.session_state:
    st.session_state.session_id = None
if "username" not in st.session_state:
    st.session_state.username = None


def verify_session() -> bool:
    if not st.session_state.session_id or not st.session_state.username:
        return False
    conn = sqlite3.connect("fno_users.db")
    c = conn.cursor()
    c.execute("SELECT active_session FROM users WHERE username=?", (st.session_state.username,))
    row = c.fetchone()
    conn.close()
    return bool(row and row[0] == st.session_state.session_id)


def logout() -> None:
    if st.session_state.username:
        conn = sqlite3.connect("fno_users.db")
        c = conn.cursor()
        c.execute("UPDATE users SET active_session = NULL WHERE username=?", (st.session_state.username,))
        conn.commit()
        conn.close()
    st.session_state.session_id = None
    st.session_state.username = None
    st.rerun()


# --- LOGIN SCREEN ---
if not verify_session():
    st.markdown("<h2 style='text-align: center;'>🔐 Market Intelligence Terminal</h2>", unsafe_allow_html=True)
    st.markdown("---")

    with st.form("login_form"):
        st.write("Please log in to access the dashboard.")
        input_user = st.text_input("Username")
        input_pass = st.text_input("Password", type="password")
        force_login = st.checkbox("Force terminate other active sessions")
        submit = st.form_submit_button("Login to Terminal")

        if submit:
            hashed_pass = hashlib.sha256(input_pass.encode()).hexdigest()
            conn = sqlite3.connect("fno_users.db")
            c = conn.cursor()
            c.execute("SELECT password, active_session FROM users WHERE username=?", (input_user,))
            user_data = c.fetchone()

            if user_data:
                db_pass, db_session = user_data
                if db_pass == hashed_pass:
                    if db_session is not None and not force_login:
                        st.error("⚠️ You are already logged in on another device/browser. Check the box above to terminate it.")
                    else:
                        new_session_id = str(uuid.uuid4())
                        c.execute("UPDATE users SET active_session=? WHERE username=?", (new_session_id, input_user))
                        conn.commit()
                        st.session_state.session_id = new_session_id
                        st.session_state.username = input_user
                        st.success("Login successful! Redirecting...")
                        st.rerun()
                else:
                    st.error("Invalid password.")
            else:
                st.error("Invalid username.")
            conn.close()
    st.stop()


# ===================================================================
# 2. GLOBAL APP REFRESH, DATA LOADING & TELEGRAM SETUP
# ===================================================================
st_autorefresh(interval=60000, limit=None, key="market_terminal_refresh")


def send_telegram_alert(message: str) -> None:
    if not TELEGRAM_BOT_TOKEN or TELEGRAM_BOT_TOKEN == "PASTE_YOUR_BOT_TOKEN_HERE" or not TELEGRAM_CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "Markdown"}
    try:
        requests.post(url, json=payload, timeout=3)
    except Exception:
        pass


@st.cache_resource
def notify_server_start():
    send_telegram_alert("🚀 *Market Terminal Started Successfully*")
    return True


notify_server_start()


@st.cache_data(show_spinner="Fetching Master Instrument List from Upstox...", ttl=86400)
def load_instruments_global():
    url = "https://assets.upstox.com/market-quote/instruments/exchange/complete.csv.gz"
    df = pd.read_csv(url)
    fno_df = df[
        df["instrument_key"].str.startswith("NSE_FO|")
        | df["instrument_key"].str.startswith("NSE_INDEX|")
        | df["instrument_key"].str.startswith("BSE_FO|")
        | df["instrument_key"].str.startswith("BSE_INDEX|")
    ]
    return df, fno_df


master_df, fno_df = load_instruments_global()

# Strictly extract FnO symbols ONLY from FO contracts (fixes non-FnO bloat)
fo_only_df = fno_df[
    fno_df["instrument_key"].str.startswith("NSE_FO|")
    | fno_df["instrument_key"].str.startswith("BSE_FO|")
]
raw_fno_symbols = [s for s in fo_only_df["name"].dropna().unique().tolist() if isinstance(s, str)]
MAJOR_INDICES = ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX"]
FNO_STOCKS = MAJOR_INDICES + sorted([s for s in raw_fno_symbols if s not in MAJOR_INDICES])

# Logout Button at Top Right
col_title, col_logout = st.columns([9, 1])
with col_title:
    st.markdown("## 📊 Combined Market Terminal")
with col_logout:
    if st.button("Logout 🚪"):
        logout()
st.markdown("---")


# ===================================================================
# HELPER FUNCTIONS FOR TAB 1 (OI FLOW SIGNAL & 4-COLOR MACD BARS)
# ===================================================================
def classify_oi_flow_signal(df_3min: pd.DataFrame) -> dict:
    """
    Analyze the latest 3-minute OI bars to produce an immediate actionable signal banner.
    Catches Bearish Shifts (shrinking green bars / Put unwinding) and Bullish Shifts
    (shrinking red bars / Call unwinding) BEFORE the cumulative line crosses zero.
    """
    if df_3min is None or len(df_3min) < 2:
        return {
            "title": "AWAITING FLOW DATA",
            "subtitle": "Need at least two 3-minute intervals to measure OI shift velocity.",
            "badge": "NEUTRAL",
            "bg": "rgba(127, 140, 141, 0.18)",
            "border": "#7f8c8d",
            "text": "#cbd5e1",
            "last_delta": 0.0,
            "shift_9m": 0.0,
            "put_slope": 0.0,
            "call_slope": 0.0,
        }

    latest = df_3min.iloc[-1]
    prev = df_3min.iloc[-2]
    lookback = df_3min.iloc[max(0, len(df_3min) - 4)]  # ~9 min lookback (3 intervals)

    net_now = float(latest["Net_OI_Chg"])
    last_delta = float(latest["Net_OI_Chg"] - prev["Net_OI_Chg"])
    shift_9m = float(latest["Net_OI_Chg"] - lookback["Net_OI_Chg"])
    put_slope = float(latest["Put_Chg_Lakhs"] - lookback["Put_Chg_Lakhs"])
    call_slope = float(latest["Call_Chg_Lakhs"] - lookback["Call_Chg_Lakhs"])

    # Count consecutive negative / positive deltas on the most recent 2-3 bars
    recent_deltas = df_3min["Net_OI_Delta"].tail(3).tolist()
    falling_bars = sum(1 for d in recent_deltas if d < 0)
    rising_bars = sum(1 for d in recent_deltas if d > 0)

    if net_now >= 0:
        if last_delta < 0 and (shift_9m < 0 or falling_bars >= 2):
            return {
                "title": "🟠 BEARISH SHIFT — PUT UNWINDING (LOOK FOR SHORTS)",
                "subtitle": (
                    f"Net OI is still positive (+{net_now:.1f}L), but falling fast "
                    f"(3m: {last_delta:+.1f}L | 9m: {shift_9m:+.1f}L). "
                    f"Put Chg: {put_slope:+.1f}L · Call Chg: {call_slope:+.1f}L."
                ),
                "badge": "BEARISH SHIFT",
                "bg": "rgba(245, 158, 11, 0.16)",
                "border": "#f59e0b",
                "text": "#fbbf24",
                "last_delta": last_delta,
                "shift_9m": shift_9m,
                "put_slope": put_slope,
                "call_slope": call_slope,
            }
        elif last_delta > 0 and (shift_9m >= 0 or rising_bars >= 2):
            return {
                "title": "🟢 ACTIVE BULLISH FLOW — PUT WRITING DOMINATING",
                "subtitle": (
                    f"Net OI expanding above zero (+{net_now:.1f}L | 3m: {last_delta:+.1f}L | 9m: {shift_9m:+.1f}L). "
                    f"Put Chg: {put_slope:+.1f}L · Call Chg: {call_slope:+.1f}L."
                ),
                "badge": "ACTIVE BULLISH",
                "bg": "rgba(29, 201, 115, 0.16)",
                "border": "#1dc973",
                "text": "#34d399",
                "last_delta": last_delta,
                "shift_9m": shift_9m,
                "put_slope": put_slope,
                "call_slope": call_slope,
            }
        else:
            return {
                "title": "🟡 BULLISH CUSHION — MOMENTUM PAUSING",
                "subtitle": (
                    f"Net OI at +{net_now:.1f}L with mixed 3m flow (3m: {last_delta:+.1f}L | 9m: {shift_9m:+.1f}L). "
                    f"Watch next 3m bar for direction."
                ),
                "badge": "CONSOLIDATING",
                "bg": "rgba(250, 202, 43, 0.14)",
                "border": "#faca2b",
                "text": "#fde047",
                "last_delta": last_delta,
                "shift_9m": shift_9m,
                "put_slope": put_slope,
                "call_slope": call_slope,
            }
    else:
        if last_delta > 0 and (shift_9m > 0 or rising_bars >= 2):
            return {
                "title": "🩵 BULLISH SHIFT — SHORT COVERING (LOOK FOR LONGS)",
                "subtitle": (
                    f"Net OI is still negative ({net_now:.1f}L), but recovering "
                    f"(3m: {last_delta:+.1f}L | 9m: {shift_9m:+.1f}L). "
                    f"Put Chg: {put_slope:+.1f}L · Call Chg: {call_slope:+.1f}L."
                ),
                "badge": "BULLISH SHIFT",
                "bg": "rgba(56, 189, 248, 0.16)",
                "border": "#38bdf8",
                "text": "#7dd3fc",
                "last_delta": last_delta,
                "shift_9m": shift_9m,
                "put_slope": put_slope,
                "call_slope": call_slope,
            }
        elif last_delta < 0 and (shift_9m <= 0 or falling_bars >= 2):
            return {
                "title": "🔴 ACTIVE BEARISH FLOW — CALL WRITING DOMINATING",
                "subtitle": (
                    f"Net OI expanding below zero ({net_now:.1f}L | 3m: {last_delta:+.1f}L | 9m: {shift_9m:+.1f}L). "
                    f"Put Chg: {put_slope:+.1f}L · Call Chg: {call_slope:+.1f}L."
                ),
                "badge": "ACTIVE BEARISH",
                "bg": "rgba(255, 75, 75, 0.16)",
                "border": "#ff4b4b",
                "text": "#f87171",
                "last_delta": last_delta,
                "shift_9m": shift_9m,
                "put_slope": put_slope,
                "call_slope": call_slope,
            }
        else:
            return {
                "title": "🟡 BEARISH CUSHION — MOMENTUM PAUSING",
                "subtitle": (
                    f"Net OI at {net_now:.1f}L with mixed 3m flow (3m: {last_delta:+.1f}L | 9m: {shift_9m:+.1f}L). "
                    f"Watch next 3m bar for direction."
                ),
                "badge": "CONSOLIDATING",
                "bg": "rgba(250, 202, 43, 0.14)",
                "border": "#faca2b",
                "text": "#fde047",
                "last_delta": last_delta,
                "shift_9m": shift_9m,
                "put_slope": put_slope,
                "call_slope": call_slope,
            }


def compute_macd_bar_styles(df_3min: pd.DataFrame) -> Tuple[List[str], List[str]]:
    """
    Assign 4-color MACD-style bar colors & phase labels:
      - Bright Green (#1dc973): Net OI >= 0 and Rising  (Active Bullish)
      - Amber/Orange (#f59e0b): Net OI >= 0 and Falling (Bearish Shift / Put Unwinding)
      - Bright Red   (#ff4b4b): Net OI <  0 and Falling (Active Bearish)
      - Cyan/Teal    (#38bdf8): Net OI <  0 and Rising  (Bullish Shift / Short Covering)
    """
    colors: List[str] = []
    phases: List[str] = []
    for _, row in df_3min.iterrows():
        val = float(row["Net_OI_Chg"])
        delta = float(row["Net_OI_Delta"])
        if val >= 0:
            if delta >= 0:
                colors.append("rgba(29, 201, 115, 0.92)")
                phases.append("Active Bullish (Expanding)")
            else:
                colors.append("rgba(245, 158, 11, 0.92)")
                phases.append("Bearish Shift (Put Unwinding)")
        else:
            if delta <= 0:
                colors.append("rgba(255, 75, 75, 0.92)")
                phases.append("Active Bearish (Expanding)")
            else:
                colors.append("rgba(56, 189, 248, 0.92)")
                phases.append("Bullish Shift (Short Covering)")
    return colors, phases


ALERTABLE_OI_SIGNALS = {"BEARISH SHIFT", "ACTIVE BEARISH", "BULLISH SHIFT", "ACTIVE BULLISH"}


def _format_oi_flow_tg_alert(
    symbol: str,
    expiry: str,
    sig: dict,
    prev_badge: Optional[str],
    spot: Optional[float],
    atm_strike: float,
    macro_pcr: Optional[float],
    micro_pcr: Optional[float],
    vix: str,
    res_strike: float,
    sup_strike: float,
    max_pain: float,
    net_oi_now: float,
    bar_time: str,
) -> str:
    flip_line = f"{prev_badge} → {sig['badge']}" if prev_badge else sig["badge"]
    spot_txt = f"₹{spot:,.2f}" if spot else "N/A"
    pcr_txt = f"{macro_pcr:.2f}" if macro_pcr is not None else "N/A"
    mpcr_txt = f"{micro_pcr:.2f}" if micro_pcr is not None else "N/A"
    return (
        f"*{sig['title']}*\n"
        f"• Instrument: *{symbol}* ({expiry})\n"
        f"• Signal Flip: `{flip_line}`\n"
        f"• Spot: {spot_txt} | ATM: {int(atm_strike) if atm_strike else 'N/A'}\n"
        f"• Net OI: {net_oi_now:+.1f}L | 3m Delta: {sig['last_delta']:+.1f}L | 9m Shift: {sig['shift_9m']:+.1f}L\n"
        f"• Slopes (9m): Put {sig['put_slope']:+.1f}L | Call {sig['call_slope']:+.1f}L\n"
        f"• PCR (±5 / ±2): {pcr_txt} / {mpcr_txt} | VIX: {vix}\n"
        f"• Levels: Sup {int(sup_strike) if sup_strike else 0} | Res {int(res_strike) if res_strike else 0} | Max Pain {int(max_pain) if max_pain else 0}\n"
        f"• Time: {bar_time} IST"
    )


# ===================================================================
# HELPER CLASSES & FUNCTIONS FOR TAB 2 (UPGRADED MOMENTUM SCANNER)
# ===================================================================
@dataclass
class ScannerRow:
    symbol: str
    ltp: float
    daily_chg_pct: float
    vol_today: float
    vwap_dist: float
    rvol: float
    rsi10: float
    added_at: str
    bar_time: str


class UpstoxScannerClient:
    def __init__(self, access_token: str, base_url: str = BASE_URL):
        self.access_token = access_token
        self.base_url = base_url.rstrip("/")
        self.headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
        }
        self._local = threading.local()

    def _session(self) -> requests.Session:
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            adapter = HTTPAdapter(
                pool_connections=SCANNER_MAX_WORKERS, pool_maxsize=SCANNER_MAX_WORKERS
            )
            sess.mount("https://", adapter)
            sess.headers.update(self.headers)
            self._local.session = sess
        return sess

    def _get_json(self, url: str, params: Optional[dict] = None) -> dict:
        sess = self._session()
        for attempt in range(SCANNER_MAX_RETRIES + 1):
            resp = sess.get(url, params=params, timeout=SCANNER_REQUEST_TIMEOUT)
            if resp.status_code == 429 and attempt < SCANNER_MAX_RETRIES:
                time.sleep(0.5 * (attempt + 1))
                continue
            resp.raise_for_status()
            return resp.json()
        return {}

    @staticmethod
    def _candles_to_df(candles: list) -> pd.DataFrame:
        if not candles:
            return pd.DataFrame(columns=["ts", "open", "high", "low", "close", "volume", "oi"])
        col_names = ["ts", "open", "high", "low", "close", "volume", "oi"][: len(candles[0])]
        df = pd.DataFrame(candles, columns=col_names)
        df["ts"] = pd.to_datetime(df["ts"], utc=True).dt.tz_convert(IST)
        for col in ("open", "high", "low", "close", "volume"):
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")
        return df.sort_values("ts").reset_index(drop=True)

    def get_historical(
        self, instrument_key: str, interval: str, to_date: str, from_date: str
    ) -> pd.DataFrame:
        safe_key = urllib.parse.quote(instrument_key)
        url = f"{self.base_url}/historical-candle/{safe_key}/{interval}/{to_date}/{from_date}"
        try:
            data = self._get_json(url)
            return self._candles_to_df(data.get("data", {}).get("candles", []))
        except Exception:
            return pd.DataFrame()

    def get_intraday(self, instrument_key: str, interval: str = "1minute") -> pd.DataFrame:
        safe_key = urllib.parse.quote(instrument_key)
        url = f"{self.base_url}/historical-candle/intraday/{safe_key}/{interval}"
        try:
            data = self._get_json(url)
            return self._candles_to_df(data.get("data", {}).get("candles", []))
        except Exception:
            return pd.DataFrame()


@st.cache_data(show_spinner="Loading active NSE FnO equity scripts...", ttl=86400)
def load_strict_fno_equities() -> Dict[str, str]:
    resp = requests.get(NSE_INSTRUMENTS_URL, timeout=60)
    resp.raise_for_status()
    data = json.loads(gzip.decompress(resp.content))

    active_fno_underlyings = {
        str(item.get("underlying_symbol") or item.get("name") or "").strip()
        for item in data
        if item.get("segment") == "NSE_FO"
        and item.get("underlying_type", "EQUITY") != "INDEX"
    }
    active_fno_underlyings.discard("")

    instrument_map: Dict[str, str] = {}
    for item in data:
        sym = str(item.get("trading_symbol", "")).strip()
        seg = str(item.get("segment", ""))
        itype = str(item.get("instrument_type", ""))
        key = str(item.get("instrument_key", ""))
        if sym in active_fno_underlyings and seg == "NSE_EQ" and itype == "EQ" and key:
            instrument_map[sym] = key

    if not instrument_map:
        raise RuntimeError("No active NSE FnO equity symbols matched in NSE.json.gz.")
    return dict(sorted(instrument_map.items()))


def calc_ema(series: pd.Series, span: int) -> pd.Series:
    return series.ewm(span=span, adjust=False).mean()


def calc_rsi_wilder(series: pd.Series, period: int = 10) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    rsi = rsi.where(avg_loss != 0.0, 100.0)
    rsi = rsi.where(~((avg_gain == 0.0) & (avg_loss == 0.0)), 50.0)
    return rsi.fillna(50.0)


def market_phase(now_ist: datetime) -> str:
    t = now_ist.time()
    if t < dtime(9, 15):
        return "Pre-Open"
    if t < dtime(9, 30):
        return "ORB Forming"
    if t <= dtime(15, 30):
        return "Scanning"
    return "Closed"


def build_historical_cache_parallel(
    client: UpstoxScannerClient,
    instrument_map: Dict[str, str],
    max_workers: int = SCANNER_MAX_WORKERS,
) -> Tuple[Dict[str, pd.DataFrame], Dict[str, float]]:
    now = datetime.now(IST)
    yesterday_str = (now - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    from_1m_str = (now - pd.Timedelta(days=6)).strftime("%Y-%m-%d")

    symbols = list(instrument_map.keys())
    hist_1m: Dict[str, pd.DataFrame] = {}
    prev_close_map: Dict[str, float] = {}

    bar = st.progress(0, text=f"Caching 6-day 1m history for {len(symbols)} FnO scripts...")

    def _fetch_one(sym: str) -> Tuple[str, pd.DataFrame]:
        return sym, client.get_historical(instrument_map[sym], "1minute", yesterday_str, from_1m_str)

    completed = 0
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(_fetch_one, sym): sym for sym in symbols}
        for future in as_completed(futures):
            sym, df_hist = future.result()
            hist_1m[sym] = df_hist
            if not df_hist.empty:
                prev_close_map[sym] = float(df_hist["close"].iloc[-1])
            completed += 1
            if completed % 5 == 0 or completed == len(symbols):
                bar.progress(
                    completed / len(symbols),
                    text=f"Cached {completed}/{len(symbols)} FnO scripts...",
                )
    bar.empty()
    return hist_1m, prev_close_map


def evaluate_symbol_data(
    sym: str,
    df_live: pd.DataFrame,
    df_hist: pd.DataFrame,
    prev_day_close: Optional[float],
    now_ist: datetime,
    rvol_threshold: float = 1.5,
) -> Optional[dict]:
    if df_live is None or df_live.empty:
        return None

    today_vol = float(df_live["volume"].sum())
    live_ltp = float(df_live["close"].iloc[-1])
    ref_close = (
        prev_day_close if (prev_day_close and prev_day_close > 0) else float(df_live["open"].iloc[0])
    )
    daily_chg_pct = ((live_ltp - ref_close) / ref_close * 100.0) if ref_close > 0 else 0.0

    if df_hist is not None and not df_hist.empty:
        df_all = pd.concat([df_hist, df_live], ignore_index=True)
    else:
        df_all = df_live.copy()

    df_all = df_all.drop_duplicates(subset="ts").sort_values("ts").set_index("ts")
    if df_all.empty:
        return None

    today_date = df_live["ts"].iloc[-1].date()
    today_data = df_all[df_all.index.date == today_date]
    morning_mask = (today_data.index.time >= dtime(9, 15)) & (today_data.index.time < dtime(9, 30))
    morning_df = today_data[morning_mask]
    if morning_df.empty:
        return None

    high15 = float(morning_df["high"].max())
    low15 = float(morning_df["low"].min())

    df_5m = (
        df_all.resample("5min", label="left", closed="left")
        .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
        .dropna()
    )
    if len(df_5m) < 22:
        return None

    # Closed 5-minute candles only (non-repainting)
    if now_ist.time() < dtime(15, 30):
        current_bar_start = now_ist.replace(
            minute=(now_ist.minute // 5) * 5, second=0, microsecond=0
        )
        closed_5m = df_5m[df_5m.index < current_bar_start].copy()
    else:
        closed_5m = df_5m.copy()

    if closed_5m.empty or closed_5m.index[-1].date() != today_date:
        return None

    closed_5m["ema5"] = calc_ema(closed_5m["close"], 5)
    closed_5m["ema21"] = calc_ema(closed_5m["close"], 21)
    closed_5m["rsi10"] = calc_rsi_wilder(closed_5m["close"], 10)

    bar_dates = closed_5m.index.date
    typical = (closed_5m["high"] + closed_5m["low"] + closed_5m["close"]) / 3.0
    cum_pv = (typical * closed_5m["volume"]).groupby(bar_dates).cumsum()
    cum_v = closed_5m["volume"].groupby(bar_dates).cumsum().replace(0.0, np.nan)
    closed_5m["vwap"] = cum_pv / cum_v

    closed_5m["vol_avg_20"] = closed_5m["volume"].rolling(window=20).mean().shift(1)
    closed_5m["rvol"] = closed_5m["volume"] / closed_5m["vol_avg_20"].replace(0.0, np.nan)

    bar = closed_5m.iloc[-1]
    bar_close = float(bar["close"])
    ema5 = float(bar["ema5"])
    ema21 = float(bar["ema21"])
    rsi10 = float(bar["rsi10"])
    vwap = float(bar["vwap"]) if pd.notna(bar["vwap"]) else bar_close
    rvol = float(bar["rvol"]) if pd.notna(bar["rvol"]) else 0.0

    vwap_dist = ((live_ltp - vwap) / vwap * 100.0) if vwap > 0 else 0.0
    bar_time_str = closed_5m.index[-1].strftime("%H:%M")

    is_bullish = (
        (bar_close > high15)
        and (ema5 > ema21)
        and (rsi10 > 50.0)
        and (bar_close > vwap)
        and (rvol >= rvol_threshold)
    )
    is_bearish = (
        (bar_close < low15)
        and (ema5 < ema21)
        and (rsi10 < 50.0)
        and (bar_close < vwap)
        and (rvol >= rvol_threshold)
    )
    is_bull_exit = (ema5 < ema21) or (bar_close < vwap) or (bar_close < low15)
    is_bear_exit = (ema5 > ema21) or (bar_close > vwap) or (bar_close > high15)

    return {
        "symbol": sym,
        "is_bullish": is_bullish,
        "is_bearish": is_bearish,
        "is_bull_exit": is_bull_exit,
        "is_bear_exit": is_bear_exit,
        "ltp": live_ltp,
        "daily_chg_pct": daily_chg_pct,
        "vol_today": today_vol,
        "vwap_dist": vwap_dist,
        "rvol": rvol,
        "rsi10": rsi10,
        "bar_time": bar_time_str,
        "high15": high15,
        "low15": low15,
    }


def _format_scanner_tg_alert(res: dict, direction: str) -> str:
    icon = "🟢" if direction == "BULL" else "🔴"
    label = "BULLISH BREAKOUT" if direction == "BULL" else "BEARISH BREAKDOWN"
    sign = "+" if res["daily_chg_pct"] >= 0 else ""
    vwap_sign = "+" if res["vwap_dist"] >= 0 else ""
    orb_level = res["high15"] if direction == "BULL" else res["low15"]
    orb_label = "ORB High" if direction == "BULL" else "ORB Low"
    tv_url = f"https://in.tradingview.com/chart/?symbol=NSE:{res['symbol']}"
    return (
        f"{icon} *{label}: {res['symbol']}*\n"
        f"• LTP: ₹{res['ltp']:.2f} ({sign}{res['daily_chg_pct']:.2f}%)\n"
        f"• RVOL: {res['rvol']:.2f}x | RSI(10): {res['rsi10']:.1f}\n"
        f"• VWAP Dist: {vwap_sign}{res['vwap_dist']:.2f}% | {orb_label}: ₹{orb_level:.2f}\n"
        f"• Closed 5m Bar: {res['bar_time']} IST\n"
        f"• [Open Chart]({tv_url})"
    )


def scanner_rows_to_df(rows: List[ScannerRow]) -> pd.DataFrame:
    cols = [
        "Symbol",
        "LTP",
        "Daily Chg %",
        "VWAP Dist",
        "RSI (10)",
        "Rel Vol (RVOL)",
        "Eq Volume",
        "Bar Time",
        "Time Found",
    ]
    if not rows:
        return pd.DataFrame(columns=cols)

    data = [
        {
            "Symbol": f"https://in.tradingview.com/chart/?symbol=NSE:{r.symbol}",
            "LTP": f"₹{r.ltp:.2f}",
            "Daily Chg %": f"{'+' if r.daily_chg_pct >= 0 else ''}{r.daily_chg_pct:.2f}%",
            "VWAP Dist": f"{'+' if r.vwap_dist >= 0 else ''}{r.vwap_dist:.2f}%",
            "RSI (10)": f"{r.rsi10:.1f}",
            "Rel Vol (RVOL)": f"{r.rvol:.2f}x",
            "Eq Volume": f"{int(r.vol_today):,}",
            "Bar Time": r.bar_time,
            "Time Found": r.added_at,
            "_raw_rvol": float(r.rvol),
        }
        for r in rows
    ]
    df = pd.DataFrame(data).sort_values(by="_raw_rvol", ascending=False).reset_index(drop=True)
    return df.drop(columns=["_raw_rvol"])


# ===================================================================
# 3. TABS INITIALIZATION
# ===================================================================
tab1, tab2, tab3, tab4 = st.tabs(
    ["🎯 FnO Positional Terminal", "📈 Momentum Scanner", "🏢 Sector Scope", "📊 Live Sheet"]
)


# ===================================================================
# TAB 1: FNO POSITIONAL TERMINAL (UPGRADED)
# ===================================================================
with tab1:
    t1_hdr_col, t1_tg_col = st.columns([8, 2])
    with t1_hdr_col:
        st.markdown("### 🎯 FnO Positional Intelligence Terminal")
    with t1_tg_col:
        tab1_tg_enabled = st.toggle(
            "📲 OI Flow Telegram Alerts",
            value=True,
            key="tab1_tg_alerts_toggle",
            help="Send a deduplicated Telegram alert whenever the Live Signal Banner flips into Bearish Shift, Active Bearish, Bullish Shift, or Active Bullish.",
        )
    st.markdown("---")

    def get_expiries_for_symbol(symbol, df):
        symbol_data = df[df["name"] == symbol]
        expiries = symbol_data["expiry"].dropna().unique().tolist()
        return sorted(expiries)

    def get_underlying_ltp(instrument_key, access_token):
        safe_key = urllib.parse.quote(instrument_key)
        url = f"https://api.upstox.com/v3/market-quote/ltp?instrument_key={safe_key}"
        headers = {"Accept": "application/json", "Authorization": f"Bearer {access_token}"}
        try:
            response = requests.get(url, headers=headers, timeout=5)
            if response.status_code == 200:
                data = response.json().get("data", {})
                if data:
                    return list(data.values())[0].get("last_price")
        except Exception:
            pass
        return None

    def fetch_live_vix(access_token):
        if not access_token:
            return "N/A"
        safe_key = urllib.parse.quote("NSE_INDEX|India VIX")
        url = f"https://api.upstox.com/v3/market-quote/ltp?instrument_key={safe_key}"
        headers = {"Accept": "application/json", "Authorization": f"Bearer {access_token}"}
        try:
            response = requests.get(url, headers=headers, timeout=5)
            if response.status_code == 200:
                data = response.json().get("data", {})
                if data:
                    ltp = list(data.values())[0].get("last_price")
                    if ltp is not None:
                        return str(ltp)
            return f"Err: {response.status_code}"
        except Exception:
            return "N/A"

    def get_option_chain_data(instrument_key, expiry_date, access_token, spot_price):
        if not access_token or not spot_price:
            return None, None
        safe_key = urllib.parse.quote(instrument_key)
        url = f"https://api.upstox.com/v2/option/chain?instrument_key={safe_key}&expiry_date={expiry_date}"
        headers = {"Accept": "application/json", "Authorization": f"Bearer {access_token}"}
        try:
            response = requests.get(url, headers=headers, timeout=6)
            if response.status_code != 200:
                return None, None
            data = response.json().get("data", [])
            if not data:
                return None, None
            chain_df = pd.json_normalize(data)
            chain_df.fillna(0, inplace=True)
            # Explicitly sort ascending by strike_price before slicing ATM ±5 / ±2
            chain_df = chain_df.sort_values("strike_price").reset_index(drop=True)
            chain_df["distance_from_spot"] = abs(chain_df["strike_price"] - spot_price)
            atm_index = chain_df["distance_from_spot"].idxmin()
            atm_strike = chain_df.loc[atm_index, "strike_price"]
            return chain_df, atm_strike
        except Exception:
            return None, None

    col1, col2, col3, col4, col5, col6 = st.columns([1.5, 1.5, 1, 1, 1, 0.9])

    with col1:
        selected_symbol = st.selectbox(
            "Select Instrument",
            options=FNO_STOCKS,
            index=None,
            placeholder="Search for an instrument...",
            label_visibility="collapsed",
        )
    with col2:
        available_expiries = get_expiries_for_symbol(selected_symbol, fno_df) if selected_symbol else []
        selected_expiry = st.selectbox(
            "Select Expiry",
            options=available_expiries if available_expiries else ["No Expiry Found"],
            label_visibility="collapsed",
        )

    INDEX_MAP = {
        "NIFTY": "NSE_INDEX|Nifty 50",
        "BANKNIFTY": "NSE_INDEX|Nifty Bank",
        "FINNIFTY": "NSE_INDEX|Nifty Fin Service",
        "MIDCPNIFTY": "NSE_INDEX|NIFTY MID SELECT",
        "SENSEX": "BSE_INDEX|SENSEX",
        "BANKEX": "BSE_INDEX|BANKEX",
    }

    if selected_symbol in INDEX_MAP:
        target_instrument_key = INDEX_MAP[selected_symbol]
    elif selected_symbol:
        eq_rows = master_df[
            (master_df["name"] == selected_symbol) & (master_df["instrument_key"].str.startswith("NSE_EQ|"))
        ]
        if eq_rows.empty and "tradingsymbol" in master_df.columns:
            eq_rows = master_df[
                (master_df["tradingsymbol"] == selected_symbol)
                & (master_df["instrument_key"].str.startswith("NSE_EQ|"))
            ]
        target_instrument_key = eq_rows["instrument_key"].iloc[0] if not eq_rows.empty else ""
    else:
        target_instrument_key = ""

    live_vix = fetch_live_vix(ACCESS_TOKEN)
    underlying_spot = get_underlying_ltp(target_instrument_key, ACCESS_TOKEN) if target_instrument_key else None
    chain_df, atm_strike = (
        get_option_chain_data(target_instrument_key, selected_expiry, ACCESS_TOKEN, underlying_spot)
        if available_expiries and target_instrument_key
        else (None, None)
    )

    live_pcr = None
    micro_pcr = None
    live_atm_strike = 0
    active_strikes_df = pd.DataFrame()

    if chain_df is not None:
        live_atm_idx = chain_df["distance_from_spot"].idxmin()
        live_atm_strike = chain_df.loc[live_atm_idx, "strike_price"]

        active_strikes_df = chain_df.iloc[
            max(0, live_atm_idx - 5) : min(len(chain_df) - 1, live_atm_idx + 5) + 1
        ].copy()

        total_call_oi = active_strikes_df.get("call_options.market_data.oi", pd.Series([0])).sum()
        total_put_oi = active_strikes_df.get("put_options.market_data.oi", pd.Series([0])).sum()
        live_pcr = round(total_put_oi / total_call_oi, 2) if total_call_oi > 0 else 99.9

        micro_strikes_df = chain_df.iloc[
            max(0, live_atm_idx - 2) : min(len(chain_df) - 1, live_atm_idx + 2) + 1
        ].copy()
        micro_call_oi = micro_strikes_df.get("call_options.market_data.oi", pd.Series([0])).sum()
        micro_put_oi = micro_strikes_df.get("put_options.market_data.oi", pd.Series([0])).sum()
        micro_pcr = round(micro_put_oi / micro_call_oi, 2) if micro_call_oi > 0 else 99.9

    with col3:
        if live_pcr is not None:
            pcr_color = "normal" if live_pcr >= 1 else "inverse"
            st.metric(
                label="MACRO PCR (±5)",
                value=live_pcr,
                delta=f"ATM: {int(live_atm_strike)}",
                delta_color=pcr_color,
            )
        else:
            st.metric(label="MACRO PCR (±5)", value="---", delta="No Data", delta_color="off")

    with col4:
        if micro_pcr is not None:
            mpcr_color = "normal" if micro_pcr >= 1 else "inverse"
            st.metric(
                label="MICRO PCR (±2)",
                value=micro_pcr,
                delta="Hyper-Local",
                delta_color=mpcr_color,
            )
        else:
            st.metric(label="MICRO PCR (±2)", value="---", delta="No Data", delta_color="off")

    with col5:
        st.metric(label="INDIA VIX", value=live_vix)

    with col6:
        st.write("")
        if st.button(
            "🔄 Reset Data",
            use_container_width=True,
            disabled=not target_instrument_key,
            key="tab1_reset_data_btn",
            help="Clear OI baseline, intraday history, and re-anchor to the current live ATM",
        ):
            current_date_str = datetime.now(IST).strftime("%Y-%m-%d")
            state_prefix = f"{target_instrument_key}_{selected_expiry}"
            safe_prefix = state_prefix.replace("|", "_").replace(" ", "_")
            baseline_file = f"oi_baseline_{safe_prefix}.json"
            save_filename = f"OI_Backtest_{safe_prefix}_{current_date_str}.csv"

            for path in (baseline_file, save_filename):
                if os.path.exists(path):
                    try:
                        os.remove(path)
                    except OSError:
                        pass

            st.session_state.daily_baseline = {}
            st.session_state.oi_instrument_tracker = None
            st.session_state.pop("baseline_recovered_msg", None)
            st.session_state.history_df = pd.DataFrame(
                columns=["Time_IST", "Spot", "PCR", "VIX", "Call_Chg_Lakhs", "Put_Chg_Lakhs"]
            )
            st.session_state.pop(f"prev_greeks_{target_instrument_key}_{selected_expiry}", None)
            if "tab1_last_alert_badge" in st.session_state:
                st.session_state.tab1_last_alert_badge.pop((current_date_str, state_prefix), None)

            st.toast("Data reset — re-anchoring to current ATM & fresh OI baseline.", icon="🔄")
            st.rerun()

    if not active_strikes_df.empty:
        state_prefix = f"{target_instrument_key}_{selected_expiry}"
        current_date_str = datetime.now(IST).strftime("%Y-%m-%d")
        safe_prefix = state_prefix.replace("|", "_").replace(" ", "_")
        baseline_file = f"oi_baseline_{safe_prefix}.json"
        save_filename = f"OI_Backtest_{safe_prefix}_{current_date_str}.csv"

        def load_local_baseline():
            if os.path.exists(baseline_file):
                try:
                    with open(baseline_file, "r") as f:
                        saved_data = json.load(f)
                        if saved_data.get("date") == current_date_str:
                            return {float(k): v for k, v in saved_data.get("baseline", {}).items()}
                except Exception:
                    pass
            return {}

        def save_local_baseline(baseline_data):
            try:
                payload = {"date": current_date_str, "baseline": baseline_data}
                with open(baseline_file, "w") as f:
                    json.dump(payload, f)
            except Exception:
                pass

        def load_local_history() -> pd.DataFrame:
            expected_cols = ["Time_IST", "Spot", "PCR", "VIX", "Call_Chg_Lakhs", "Put_Chg_Lakhs"]
            if os.path.exists(save_filename):
                try:
                    df_saved = pd.read_csv(save_filename)
                    if "Spot" not in df_saved.columns:
                        df_saved.insert(1, "Spot", np.nan)
                    if all(c in df_saved.columns for c in expected_cols):
                        return df_saved[expected_cols]
                except Exception:
                    pass
            return pd.DataFrame(columns=expected_cols)

        # Isolate baseline AND history_df per symbol + expiry, reloading today's CSV on switch/refresh
        if st.session_state.get("oi_instrument_tracker") != state_prefix:
            st.session_state.daily_baseline = load_local_baseline()
            st.session_state.history_df = load_local_history()
            st.session_state.oi_instrument_tracker = state_prefix
            st.session_state.active_symbol_label = f"{selected_symbol} ({selected_expiry})"
            st.session_state.pop("baseline_recovered_msg", None)

        if not st.session_state.daily_baseline:
            new_baseline = {}
            for _, row in chain_df.iterrows():
                strike = float(row["strike_price"])
                new_baseline[strike] = {
                    "call_oi": row.get("call_options.market_data.oi", 0),
                    "put_oi": row.get("put_options.market_data.oi", 0),
                }
            st.session_state.daily_baseline = new_baseline
            save_local_baseline(new_baseline)
            st.info("🎯 Full-Chain Daily Institutional Baseline Established & Saved to Disk.")
        elif "baseline_recovered_msg" not in st.session_state:
            st.success("✅ Recovered Today's Institutional Baseline from Disk.")
            st.session_state.baseline_recovered_msg = True

        call_chg_list, put_chg_list = [], []
        for _, row in active_strikes_df.iterrows():
            strike = float(row["strike_price"])
            curr_call_oi = row.get("call_options.market_data.oi", 0)
            curr_put_oi = row.get("put_options.market_data.oi", 0)
            base_call_oi = st.session_state.daily_baseline.get(strike, {}).get("call_oi", curr_call_oi)
            base_put_oi = st.session_state.daily_baseline.get(strike, {}).get("put_oi", curr_put_oi)
            call_chg_list.append(curr_call_oi - base_call_oi)
            put_chg_list.append(curr_put_oi - base_put_oi)

        active_strikes_df["call_chg_oi"] = call_chg_list
        active_strikes_df["put_chg_oi"] = put_chg_list

    greeks_display_df = pd.DataFrame()
    resistance_strike = 0
    support_strike = 0
    max_pain_strike = 0
    current_vix = 15.0

    if chain_df is not None and not active_strikes_df.empty:
        required_cols = {
            "call_options.option_greeks.iv": "Call IV",
            "call_options.option_greeks.delta": "Call Delta",
            "call_options.option_greeks.gamma": "Call Gamma",
            "call_options.option_greeks.theta": "Call Theta",
            "call_options.option_greeks.vega": "Call Vega",
            "strike_price": "STRIKE",
            "put_options.option_greeks.iv": "Put IV",
            "put_options.option_greeks.delta": "Put Delta",
            "put_options.option_greeks.gamma": "Put Gamma",
            "put_options.option_greeks.theta": "Put Theta",
            "put_options.option_greeks.vega": "Put Vega",
        }
        available_cols = [c for c in required_cols.keys() if c in active_strikes_df.columns]
        greeks_display_df = active_strikes_df[available_cols].rename(columns=required_cols).round(4)

        try:
            res_idx = active_strikes_df["call_options.market_data.oi"].idxmax()
            resistance_strike = active_strikes_df.loc[res_idx, "strike_price"]
            sup_idx = active_strikes_df["put_options.market_data.oi"].idxmax()
            support_strike = active_strikes_df.loc[sup_idx, "strike_price"]
        except Exception:
            resistance_strike, support_strike = 0, 0

        try:
            all_chain_strikes = chain_df["strike_price"].dropna().unique()
            c_oi_series = chain_df.get(
                "call_options.market_data.oi", pd.Series([0] * len(chain_df))
            ).fillna(0)
            p_oi_series = chain_df.get(
                "put_options.market_data.oi", pd.Series([0] * len(chain_df))
            ).fillna(0)

            min_loss = float("inf")
            calculated_max_pain = 0
            for test_k in all_chain_strikes:
                call_loss = np.maximum(0, test_k - chain_df["strike_price"]) * c_oi_series
                put_loss = np.maximum(0, chain_df["strike_price"] - test_k) * p_oi_series
                total_loss = (call_loss + put_loss).sum()
                if total_loss < min_loss:
                    min_loss = total_loss
                    calculated_max_pain = test_k
            max_pain_strike = calculated_max_pain
        except Exception:
            max_pain_strike = 0

        try:
            current_vix = float(live_vix)
        except Exception:
            current_vix = 15.0

        total_call_chg_lakhs = (
            active_strikes_df["call_chg_oi"].sum() / 100000
            if "call_chg_oi" in active_strikes_df.columns
            else 0.0
        )
        total_put_chg_lakhs = (
            active_strikes_df["put_chg_oi"].sum() / 100000
            if "put_chg_oi" in active_strikes_df.columns
            else 0.0
        )

        if "history_df" not in st.session_state or "Call_Chg_Lakhs" not in st.session_state.history_df.columns:
            st.session_state.history_df = pd.DataFrame(
                columns=["Time_IST", "Spot", "PCR", "VIX", "Call_Chg_Lakhs", "Put_Chg_Lakhs"]
            )

        current_dt = datetime.now(IST)
        current_time_str = current_dt.strftime("%H:%M")

        # Log immediately if empty (e.g., right after Reset Data) or on exact 3-minute intervals
        is_target_interval = (current_dt.minute % 3 == 0) or st.session_state.history_df.empty
        if is_target_interval and (
            st.session_state.history_df.empty
            or st.session_state.history_df.iloc[-1]["Time_IST"] != current_time_str
        ):
            new_data = pd.DataFrame(
                [
                    {
                        "Time_IST": current_time_str,
                        "Spot": float(underlying_spot) if underlying_spot else np.nan,
                        "PCR": live_pcr,
                        "VIX": current_vix,
                        "Call_Chg_Lakhs": total_call_chg_lakhs,
                        "Put_Chg_Lakhs": total_put_chg_lakhs,
                    }
                ]
            )
            st.session_state.history_df = pd.concat(
                [st.session_state.history_df, new_data], ignore_index=True
            )
            st.session_state.history_df.to_csv(save_filename, index=False)

    if not active_strikes_df.empty:
        # Prepare 3-minute resampled Net OI & 3-Min Incremental Delta upfront (used by banner + charts)
        df_hist = st.session_state.history_df.copy()
        df_hist["Net_OI_Chg"] = df_hist["Put_Chg_Lakhs"] - df_hist["Call_Chg_Lakhs"]

        if not df_hist.empty:
            df_hist["Time_Obj"] = pd.to_datetime(df_hist["Time_IST"], format="%H:%M")
            df_hist.set_index("Time_Obj", inplace=True)
            df_3min = df_hist.resample("3min").last().dropna(subset=["Net_OI_Chg"]).reset_index()
            df_3min["Time_IST"] = df_3min["Time_Obj"].dt.strftime("%H:%M")
            df_3min["Net_OI_Delta"] = df_3min["Net_OI_Chg"].diff().fillna(0.0)
        else:
            df_3min = pd.DataFrame(
                columns=["Time_IST", "Call_Chg_Lakhs", "Put_Chg_Lakhs", "Net_OI_Chg", "Net_OI_Delta"]
            )

        # -------------------------------------------------------------------
        # LIVE OI FLOW SIGNAL BANNER
        # -------------------------------------------------------------------
        sig = classify_oi_flow_signal(df_3min)

        # Deduplicated Telegram alert on state flip into actionable OI flow phases
        if "tab1_last_alert_badge" not in st.session_state:
            st.session_state.tab1_last_alert_badge = {}
        alert_track_key = (current_date_str, state_prefix)
        prev_alert_badge = st.session_state.tab1_last_alert_badge.get(alert_track_key)
        curr_badge = sig["badge"]

        if (
            tab1_tg_enabled
            and curr_badge in ALERTABLE_OI_SIGNALS
            and curr_badge != prev_alert_badge
            and not df_3min.empty
        ):
            net_oi_now = float(df_3min["Net_OI_Chg"].iloc[-1])
            latest_bar_time = str(df_3min["Time_IST"].iloc[-1])
            tg_msg = _format_oi_flow_tg_alert(
                symbol=str(selected_symbol),
                expiry=str(selected_expiry),
                sig=sig,
                prev_badge=prev_alert_badge,
                spot=underlying_spot,
                atm_strike=live_atm_strike,
                macro_pcr=live_pcr,
                micro_pcr=micro_pcr,
                vix=str(live_vix),
                res_strike=resistance_strike,
                sup_strike=support_strike,
                max_pain=max_pain_strike,
                net_oi_now=net_oi_now,
                bar_time=latest_bar_time,
            )
            send_telegram_alert(tg_msg)
            st.session_state.tab1_last_alert_badge[alert_track_key] = curr_badge

        spot_str = f"Spot: ₹{underlying_spot:,.2f}" if underlying_spot else ""
        st.markdown(
            f"""
            <div style="
                background-color: {sig['bg']};
                border-left: 6px solid {sig['border']};
                padding: 14px 18px;
                border-radius: 8px;
                margin: 10px 0 16px 0;
                display: flex;
                justify-content: space-between;
                align-items: center;
                flex-wrap: wrap;
                gap: 10px;
            ">
                <div>
                    <div style="color: {sig['text']}; font-weight: 800; font-size: 16px; letter-spacing: 0.3px;">
                        {sig['title']}
                    </div>
                    <div style="color: #e2e8f0; font-size: 13px; margin-top: 4px;">
                        {sig['subtitle']}
                    </div>
                </div>
                <div style="text-align: right; font-size: 13px; color: #cbd5e1; font-weight: 600;">
                    <div>{spot_str}</div>
                    <div style="color: {sig['text']};">3m Delta: {sig['last_delta']:+.2f}L</div>
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )

        color_call, color_put = "rgba(255, 75, 75, 1)", "rgba(29, 201, 115, 1)"
        chart_col1, chart_col2 = st.columns(2)

        with chart_col1:
            st.markdown("<h5 style='text-align: center;'>POSITION BUILDUP</h5>", unsafe_allow_html=True)
            fig_oi = go.Figure()
            fig_oi.add_trace(
                go.Bar(
                    x=active_strikes_df["strike_price"],
                    y=active_strikes_df.get("call_options.market_data.oi", pd.Series([0] * len(active_strikes_df))),
                    name="CALL",
                    marker_color=color_call,
                )
            )
            fig_oi.add_trace(
                go.Bar(
                    x=active_strikes_df["strike_price"],
                    y=active_strikes_df.get("put_options.market_data.oi", pd.Series([0] * len(active_strikes_df))),
                    name="PUT",
                    marker_color=color_put,
                )
            )
            fig_oi.update_layout(
                barmode="group",
                margin=dict(l=0, r=0, t=30, b=0),
                paper_bgcolor="rgba(0,0,0,0)",
                plot_bgcolor="rgba(0,0,0,0)",
                legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
                xaxis=dict(type="category", tickangle=-45),
            )
            st.plotly_chart(fig_oi, use_container_width=True, config={"displayModeBar": False}, key="chart_oi_buildup")

        with chart_col2:
            st.markdown(
                "<h5 style='text-align: center;'>POSITION SHIFT (CUMULATIVE DAILY)</h5>",
                unsafe_allow_html=True,
            )
            fig_chg = go.Figure()
            fig_chg.add_trace(
                go.Bar(
                    x=active_strikes_df["strike_price"],
                    y=active_strikes_df["call_chg_oi"],
                    name="CALL",
                    marker_color=color_call,
                )
            )
            fig_chg.add_trace(
                go.Bar(
                    x=active_strikes_df["strike_price"],
                    y=active_strikes_df["put_chg_oi"],
                    name="PUT",
                    marker_color=color_put,
                )
            )
            fig_chg.update_layout(
                barmode="group",
                margin=dict(l=0, r=0, t=30, b=0),
                paper_bgcolor="rgba(0,0,0,0)",
                plot_bgcolor="rgba(0,0,0,0)",
                legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
                xaxis=dict(type="category", tickangle=-45),
            )
            st.plotly_chart(fig_chg, use_container_width=True, config={"displayModeBar": False}, key="chart_oi_change")

        # TIME-SERIES LINE CHART FOR CUMULATIVE OI SHIFT IN LAKHS
        st.markdown(
            "<h5 style='text-align: center; margin-top: 15px;'>MARKET CONTROL OVER TIME</h5>",
            unsafe_allow_html=True,
        )
        fig_line_chg = go.Figure()
        fig_line_chg.add_trace(
            go.Scatter(
                x=st.session_state.history_df["Time_IST"],
                y=st.session_state.history_df["Call_Chg_Lakhs"],
                mode="lines+markers",
                name="Total CALL CHG (Lakhs)",
                line=dict(color=color_call, width=3),
            )
        )
        fig_line_chg.add_trace(
            go.Scatter(
                x=st.session_state.history_df["Time_IST"],
                y=st.session_state.history_df["Put_Chg_Lakhs"],
                mode="lines+markers",
                name="Total PUT CHG (Lakhs)",
                line=dict(color=color_put, width=3),
            )
        )
        fig_line_chg.update_layout(
            margin=dict(l=0, r=0, t=10, b=0),
            paper_bgcolor="rgba(0,0,0,0)",
            plot_bgcolor="rgba(0,0,0,0)",
            legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
            xaxis=dict(
                type="category",
                tickangle=-45,
                showgrid=True,
                gridcolor="#333",
                title="Time (IST)",
                rangeslider=dict(visible=True, thickness=0.05),
            ),
            yaxis=dict(showgrid=True, gridcolor="#333", title="Total Change (Lakhs)"),
            hovermode="x unified",
        )
        st.plotly_chart(
            fig_line_chg,
            use_container_width=True,
            config={
                "displayModeBar": True,
                "displaylogo": False,
                "modeBarButtonsToRemove": ["lasso2d", "zoomIn2d", "zoomOut2d", "autoScale2d", "resetScale2d"],
                "toImageButtonOptions": {
                    "format": "png",
                    "filename": f"OI_Shift_{target_instrument_key.replace('|', '_')}",
                },
            },
            key="chart_line_chg_fno_time",
        )

        csv_data = st.session_state.history_df.to_csv(index=False).encode("utf-8")
        st.download_button(
            label="📥 Download Historical Data (CSV)",
            data=csv_data,
            file_name=f"OI_History_{current_date_str}.csv",
            mime="text/csv",
        )

        # Full daily 3-minute category array (09:15 to 15:30)
        start_time = datetime.strptime("09:15", "%H:%M")
        end_time = datetime.strptime("15:30", "%H:%M")
        full_day_categories = []
        while start_time <= end_time:
            full_day_categories.append(start_time.strftime("%H:%M"))
            start_time += timedelta(minutes=3)

        # -------------------------------------------------------------------
        # 4-COLOR MACD-STYLE NET OI MOMENTUM (CUMULATIVE)
        # -------------------------------------------------------------------
        st.markdown(
            "<h5 style='text-align: center; margin-top: 15px;'>NET OI MOMENTUM (4-COLOR MACD STYLE) | 3-MIN INTERVALS</h5>",
            unsafe_allow_html=True,
        )
        st.markdown(
            "<div style='text-align:center; font-size:12px; color:#cbd5e1; margin-bottom:6px;'>"
            "<span style='color:#1dc973; font-weight:bold;'>■ Active Bullish</span> &nbsp;|&nbsp; "
            "<span style='color:#f59e0b; font-weight:bold;'>■ Bearish Shift (Put Unwinding)</span> &nbsp;|&nbsp; "
            "<span style='color:#ff4b4b; font-weight:bold;'>■ Active Bearish</span> &nbsp;|&nbsp; "
            "<span style='color:#38bdf8; font-weight:bold;'>■ Bullish Shift (Short Covering)</span>"
            "</div>",
            unsafe_allow_html=True,
        )

        bar_colors, bar_phases = compute_macd_bar_styles(df_3min)
        custom_hover = np.column_stack(
            [df_3min["Net_OI_Delta"].values, np.array(bar_phases, dtype=object)]
        ) if not df_3min.empty else []

        fig_net_bar = go.Figure()
        fig_net_bar.add_trace(
            go.Bar(
                x=df_3min["Time_IST"],
                y=df_3min["Net_OI_Chg"],
                customdata=custom_hover,
                marker_color=bar_colors,
                name="Net OI Shift",
                hovertemplate=(
                    "Time: %{x}<br>"
                    "Net OI: %{y:+.2f}L<br>"
                    "3m Delta: %{customdata[0]:+.2f}L<br>"
                    "Phase: %{customdata[1]}<extra></extra>"
                ),
            )
        )

        max_val = df_3min["Net_OI_Chg"].abs().max() if not df_3min.empty else 0
        if pd.isna(max_val) or max_val == 0:
            max_val = 50
        step_size = max(1, int(max_val / 5))
        if step_size > 100:
            step_size = round(step_size / 50) * 50
        elif step_size > 10:
            step_size = round(step_size / 10) * 10
        elif step_size > 5:
            step_size = 5
        y_limit = int((max_val // step_size + 2) * step_size)

        fig_net_bar.update_layout(
            margin=dict(l=0, r=0, t=10, b=0),
            paper_bgcolor="rgba(0,0,0,0)",
            plot_bgcolor="rgba(0,0,0,0)",
            xaxis=dict(
                type="category",
                categoryarray=full_day_categories,
                range=[-0.5, len(full_day_categories) - 0.5],
                tickangle=-45,
                showgrid=True,
                gridcolor="#333",
                title="Time (IST) - 3 Min Intervals",
                rangeslider=dict(visible=True, thickness=0.05),
            ),
            yaxis=dict(
                showgrid=True,
                gridcolor="#333",
                title="Cumulative Net OI (Lakhs)",
                zeroline=True,
                zerolinecolor="white",
                zerolinewidth=2,
                range=[-y_limit, y_limit],
            ),
            hovermode="x unified",
        )
        st.plotly_chart(
            fig_net_bar, use_container_width=True, config={"displayModeBar": False}, key="chart_net_oi_momentum"
        )

        # -------------------------------------------------------------------
        # NEW: 3-MINUTE INCREMENTAL OI DELTA HISTOGRAM
        # -------------------------------------------------------------------
        st.markdown(
            "<h5 style='text-align: center; margin-top: 15px;'>3-MINUTE INCREMENTAL OI DELTA (FRESH FLOW PER BAR)</h5>",
            unsafe_allow_html=True,
        )
        delta_colors = [
            "rgba(29, 201, 115, 0.92)" if d >= 0 else "rgba(255, 75, 75, 0.92)"
            for d in df_3min["Net_OI_Delta"]
        ]
        fig_delta_bar = go.Figure()
        fig_delta_bar.add_trace(
            go.Bar(
                x=df_3min["Time_IST"],
                y=df_3min["Net_OI_Delta"],
                marker_color=delta_colors,
                name="3-Min OI Delta",
                hovertemplate="Time: %{x}<br>3m Fresh Flow: %{y:+.2f}L<extra></extra>",
            )
        )
        max_delta = df_3min["Net_OI_Delta"].abs().max() if not df_3min.empty else 0
        if pd.isna(max_delta) or max_delta == 0:
            max_delta = 10
        delta_limit = float(max_delta * 1.25)

        fig_delta_bar.update_layout(
            height=260,
            margin=dict(l=0, r=0, t=10, b=0),
            paper_bgcolor="rgba(0,0,0,0)",
            plot_bgcolor="rgba(0,0,0,0)",
            xaxis=dict(
                type="category",
                categoryarray=full_day_categories,
                range=[-0.5, len(full_day_categories) - 0.5],
                tickangle=-45,
                showgrid=True,
                gridcolor="#333",
                title="Time (IST) - 3 Min Delta",
            ),
            yaxis=dict(
                showgrid=True,
                gridcolor="#333",
                title="3m Delta (Lakhs)",
                zeroline=True,
                zerolinecolor="white",
                zerolinewidth=2,
                range=[-delta_limit, delta_limit],
            ),
            hovermode="x unified",
        )
        st.plotly_chart(
            fig_delta_bar, use_container_width=True, config={"displayModeBar": False}, key="chart_3min_oi_delta"
        )

        st.write("")
        box_col1, box_col2, box_col3 = st.columns(3)
        with box_col1:
            st.markdown(
                f"""<div style="background-color:#1e1e1e; padding:15px; border-radius:10px; text-align:center;"><p style="color:#ff4b4b; margin:0; font-weight:bold; font-size:12px;">ACTIVE RES (OI)</p><h3 style="margin:0;">{int(resistance_strike) if resistance_strike else 0}</h3></div>""",
                unsafe_allow_html=True,
            )
        with box_col2:
            st.markdown(
                f"""<div style="background-color:#1e1e1e; padding:15px; border-radius:10px; text-align:center;"><p style="color:#1dc973; margin:0; font-weight:bold; font-size:12px;">ACTIVE SUP (OI)</p><h3 style="margin:0;">{int(support_strike) if support_strike else 0}</h3></div>""",
                unsafe_allow_html=True,
            )
        with box_col3:
            st.markdown(
                f"""<div style="background-color:#1e1e1e; padding:15px; border-radius:10px; text-align:center;"><p style="color:#faca2b; margin:0; font-weight:bold; font-size:12px;">MAX PAIN</p><h3 style="margin:0;">{int(max_pain_strike)}</h3></div>""",
                unsafe_allow_html=True,
            )

        st.markdown("---")
        row6_col1, row6_col2 = st.columns(2)
        with row6_col1:
            st.markdown("<h5 style='text-align: center;'>MARKET TREND (PCR)</h5>", unsafe_allow_html=True)
            fig_pcr = go.Figure()
            fig_pcr.add_trace(
                go.Scatter(
                    x=st.session_state.history_df["Time_IST"],
                    y=st.session_state.history_df["PCR"],
                    mode="lines+markers",
                    line=dict(color="#a855f7", width=3),
                )
            )
            fig_pcr.update_layout(
                margin=dict(l=0, r=0, t=10, b=0),
                paper_bgcolor="rgba(0,0,0,0)",
                plot_bgcolor="rgba(0,0,0,0)",
                xaxis=dict(showgrid=True, gridcolor="#333"),
                yaxis=dict(showgrid=True, gridcolor="#333"),
            )
            st.plotly_chart(fig_pcr, use_container_width=True, config={"displayModeBar": False}, key="chart_pcr_trend")
        with row6_col2:
            st.markdown("<h5 style='text-align: center;'>FEAR INDEX (VIX)</h5>", unsafe_allow_html=True)
            fig_vix = go.Figure()
            fig_vix.add_trace(
                go.Scatter(
                    x=st.session_state.history_df["Time_IST"],
                    y=st.session_state.history_df["VIX"],
                    mode="lines+markers",
                    line=dict(color="#1dc973", width=3),
                )
            )
            fig_vix.update_layout(
                margin=dict(l=0, r=0, t=10, b=0),
                paper_bgcolor="rgba(0,0,0,0)",
                plot_bgcolor="rgba(0,0,0,0)",
                xaxis=dict(showgrid=True, gridcolor="#333"),
                yaxis=dict(showgrid=True, gridcolor="#333"),
            )
            st.plotly_chart(fig_vix, use_container_width=True, config={"displayModeBar": False}, key="chart_vix_trend")

    if not active_strikes_df.empty:
        st.markdown("---")
        current_time_ist_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
        st.markdown(f"#### Option Greek | ⏱️ {current_time_ist_str}")

        greeks_cols = ["Call Delta", "Call Gamma", "Call Theta", "STRIKE", "Put Delta", "Put Gamma", "Put Theta"]
        base_greeks_df = greeks_display_df[greeks_cols].copy()

        ltp_df = active_strikes_df[
            ["strike_price", "call_options.market_data.ltp", "put_options.market_data.ltp"]
        ].copy()
        ltp_df.rename(
            columns={
                "strike_price": "STRIKE",
                "call_options.market_data.ltp": "Call LTP",
                "put_options.market_data.ltp": "Put LTP",
            },
            inplace=True,
        )

        base_greeks_df = pd.merge(base_greeks_df, ltp_df, on="STRIKE", how="left")
        display_cols = [
            "Call Delta",
            "Call Gamma",
            "Call Theta",
            "Call LTP",
            "STRIKE",
            "Put LTP",
            "Put Delta",
            "Put Gamma",
            "Put Theta",
        ]
        base_greeks_df = base_greeks_df[display_cols]

        state_key_greeks = f"prev_greeks_{target_instrument_key}_{selected_expiry}"
        if state_key_greeks not in st.session_state:
            st.session_state[state_key_greeks] = {}
        prev_greeks = st.session_state[state_key_greeks]
        new_greeks_state = {}

        visual_greeks_df = base_greeks_df.astype(object)
        visual_greeks_df["STRIKE"] = visual_greeks_df["STRIKE"].astype(int)
        metrics = [c for c in display_cols if c != "STRIKE"]

        for idx, row in base_greeks_df.iterrows():
            strike = int(row["STRIKE"])
            new_greeks_state[strike] = {}
            for col in metrics:
                curr_val = float(row[col])
                new_greeks_state[strike][col] = curr_val
                fmt = "{:.2f}" if "LTP" in col else "{:.4f}"
                if strike in prev_greeks and col in prev_greeks[strike]:
                    prev_val = prev_greeks[strike][col]
                    if curr_val > prev_val:
                        visual_greeks_df.at[idx, col] = f"▲ {fmt.format(curr_val)}"
                    elif curr_val < prev_val:
                        visual_greeks_df.at[idx, col] = f"▼ {fmt.format(curr_val)}"
                    else:
                        visual_greeks_df.at[idx, col] = fmt.format(curr_val)
                else:
                    visual_greeks_df.at[idx, col] = fmt.format(curr_val)
        st.session_state[state_key_greeks] = new_greeks_state

        def style_greeks(row):
            styles = []
            is_atm = row["STRIKE"] == int(live_atm_strike)
            base_style = "background-color: rgba(255, 255, 0, 0.2); " if is_atm else ""
            for col in row.index:
                if col == "STRIKE":
                    styles.append(base_style + "font-weight: bold;")
                    continue
                val = str(row[col])
                if val.startswith("▲"):
                    styles.append(base_style + "color: #1dc973; font-weight: 600;")
                elif val.startswith("▼"):
                    styles.append(base_style + "color: #ff4b4b; font-weight: 600;")
                else:
                    styles.append(base_style)
            return styles

        styled_greeks = visual_greeks_df.style.apply(style_greeks, axis=1)
        center_alignment = {col: st.column_config.Column(alignment="center") for col in visual_greeks_df.columns}
        st.dataframe(
            styled_greeks,
            use_container_width=True,
            hide_index=True,
            height=430,
            column_config=center_alignment,
        )


# ===================================================================
# TAB 2: MOMENTUM SCANNER (STRICT FnO + MULTITHREADED + CLOSED 5M)
# ===================================================================
with tab2:
    now_ist = datetime.now(IST)
    today_str = now_ist.strftime("%Y-%m-%d")

    if st.session_state.get("scanner_date") != today_str:
        st.session_state.scanner_date = today_str
        st.session_state.scanner_logs = []
        st.session_state.scanner_hist_1m = {}
        st.session_state.scanner_prev_close = {}
        st.session_state.scanner_active_bulls = {}
        st.session_state.scanner_active_bears = {}
        st.session_state.scanner_alerted = set()
        st.session_state.scanner_last_scan = None
        st.session_state.scanner_last_duration = 0.0
        st.session_state.scanner_scan_count = 0
        st.session_state.scanner_cache_built = False

    st.markdown("## 📈 Multi-Timeframe Momentum Scanner (FnO Only)")
    st.caption(
        "Closed 5-Min Bar: 15m ORB Breakout · EMA 5/21 · Wilder RSI(10) · VWAP · RVOL ≥ Threshold"
    )

    ctrl1, ctrl2, ctrl3, ctrl4 = st.columns([1.4, 1.4, 1.2, 1.0])
    with ctrl1:
        auto_scan = st.toggle("Auto-Scan on Refresh", value=True, key="scanner_auto_toggle")
    with ctrl2:
        enable_tg = st.toggle("Telegram Breakout Alerts", value=True, key="scanner_tg_toggle")
    with ctrl3:
        rvol_threshold = st.number_input(
            "Min RVOL", min_value=1.0, max_value=5.0, value=1.5, step=0.1, key="scanner_rvol_min"
        )
    with ctrl4:
        manual_trigger = st.button("🔄 Scan Now", use_container_width=True, key="scanner_manual_btn")

    try:
        scanner_instrument_map = load_strict_fno_equities()
    except Exception as exc:
        st.error(f"Failed to load NSE FnO instruments: {exc}")
        scanner_instrument_map = {}

    if scanner_instrument_map:
        scanner_client = UpstoxScannerClient(access_token=ACCESS_TOKEN, base_url=BASE_URL)

        if not st.session_state.scanner_cache_built:
            hist_1m, prev_close_map = build_historical_cache_parallel(
                scanner_client, scanner_instrument_map
            )
            st.session_state.scanner_hist_1m = hist_1m
            st.session_state.scanner_prev_close = prev_close_map
            st.session_state.scanner_cache_built = True

        def _run_parallel_scan() -> None:
            scan_start = time.perf_counter()
            scan_now = datetime.now(IST)

            if scan_now.time() < dtime(9, 30):
                st.session_state.scanner_logs = [
                    f"[{scan_now.strftime('%H:%M:%S')}] Waiting for 09:30 IST to lock 15-min Opening Range..."
                ]
                return

            hist_snapshot = st.session_state.scanner_hist_1m
            prev_close_snapshot = st.session_state.scanner_prev_close
            symbols = list(scanner_instrument_map.keys())

            def _worker(sym: str) -> Tuple[str, Optional[dict], Optional[str]]:
                try:
                    df_live = scanner_client.get_intraday(scanner_instrument_map[sym], "1minute")
                    result = evaluate_symbol_data(
                        sym=sym,
                        df_live=df_live,
                        df_hist=hist_snapshot.get(sym),
                        prev_day_close=prev_close_snapshot.get(sym),
                        now_ist=scan_now,
                        rvol_threshold=float(rvol_threshold),
                    )
                    return sym, result, None
                except Exception as err:
                    return sym, None, str(err)

            results: List[dict] = []
            errors: List[str] = []

            with ThreadPoolExecutor(max_workers=SCANNER_MAX_WORKERS) as executor:
                futures = [executor.submit(_worker, sym) for sym in symbols]
                for fut in as_completed(futures):
                    sym, res, err = fut.result()
                    if err:
                        errors.append(f"{sym}: {err}")
                    elif res is not None:
                        results.append(res)

            active_bulls: Dict[str, ScannerRow] = st.session_state.scanner_active_bulls
            active_bears: Dict[str, ScannerRow] = st.session_state.scanner_active_bears
            alerted: set = st.session_state.scanner_alerted
            scan_logs: List[str] = []

            for res in results:
                sym = res["symbol"]
                bar_time = res["bar_time"]

                if res["is_bullish"]:
                    is_new = sym not in active_bulls
                    added_at = bar_time if is_new else active_bulls[sym].added_at
                    active_bulls[sym] = ScannerRow(
                        symbol=sym,
                        ltp=res["ltp"],
                        daily_chg_pct=res["daily_chg_pct"],
                        vol_today=res["vol_today"],
                        vwap_dist=res["vwap_dist"],
                        rvol=res["rvol"],
                        rsi10=res["rsi10"],
                        added_at=added_at,
                        bar_time=bar_time,
                    )
                    active_bears.pop(sym, None)
                    alert_key = (today_str, sym, "BULL")
                    if is_new and alert_key not in alerted:
                        alerted.add(alert_key)
                        scan_logs.append(f"🟢 NEW BULL: {sym} @ ₹{res['ltp']:.2f} (RVOL {res['rvol']:.2f}x)")
                        if enable_tg:
                            send_telegram_alert(_format_scanner_tg_alert(res, "BULL"))

                elif res["is_bearish"]:
                    is_new = sym not in active_bears
                    added_at = bar_time if is_new else active_bears[sym].added_at
                    active_bears[sym] = ScannerRow(
                        symbol=sym,
                        ltp=res["ltp"],
                        daily_chg_pct=res["daily_chg_pct"],
                        vol_today=res["vol_today"],
                        vwap_dist=res["vwap_dist"],
                        rvol=res["rvol"],
                        rsi10=res["rsi10"],
                        added_at=added_at,
                        bar_time=bar_time,
                    )
                    active_bulls.pop(sym, None)
                    alert_key = (today_str, sym, "BEAR")
                    if is_new and alert_key not in alerted:
                        alerted.add(alert_key)
                        scan_logs.append(f"🔴 NEW BEAR: {sym} @ ₹{res['ltp']:.2f} (RVOL {res['rvol']:.2f}x)")
                        if enable_tg:
                            send_telegram_alert(_format_scanner_tg_alert(res, "BEAR"))

                else:
                    if sym in active_bulls:
                        if res["is_bull_exit"]:
                            active_bulls.pop(sym, None)
                            scan_logs.append(f"Evicted {sym} from Bulls (5m trend broken)")
                        else:
                            old = active_bulls[sym]
                            active_bulls[sym] = ScannerRow(
                                symbol=sym,
                                ltp=res["ltp"],
                                daily_chg_pct=res["daily_chg_pct"],
                                vol_today=res["vol_today"],
                                vwap_dist=res["vwap_dist"],
                                rvol=res["rvol"],
                                rsi10=res["rsi10"],
                                added_at=old.added_at,
                                bar_time=bar_time,
                            )
                    elif sym in active_bears:
                        if res["is_bear_exit"]:
                            active_bears.pop(sym, None)
                            scan_logs.append(f"Evicted {sym} from Bears (5m trend broken)")
                        else:
                            old = active_bears[sym]
                            active_bears[sym] = ScannerRow(
                                symbol=sym,
                                ltp=res["ltp"],
                                daily_chg_pct=res["daily_chg_pct"],
                                vol_today=res["vol_today"],
                                vwap_dist=res["vwap_dist"],
                                rvol=res["rvol"],
                                rsi10=res["rsi10"],
                                added_at=old.added_at,
                                bar_time=bar_time,
                            )

            elapsed = time.perf_counter() - scan_start
            if not results:
                scan_logs.append(
                    "⚠️ No valid intraday data returned. Check Upstox Access Token or market hours."
                )

            st.session_state.scanner_last_scan = scan_now.strftime("%H:%M:%S")
            st.session_state.scanner_last_duration = elapsed
            st.session_state.scanner_scan_count += 1
            header_log = (
                f"[{scan_now.strftime('%H:%M:%S')}] Scan #{st.session_state.scanner_scan_count} "
                f"({len(results)}/{len(symbols)} FnO scripts in {elapsed:.1f}s)"
            )
            st.session_state.scanner_logs = [header_log] + scan_logs + errors[:10]

        phase = market_phase(now_ist)
        if manual_trigger or (auto_scan and phase == "Scanning"):
            _run_parallel_scan()

        m1, m2, m3, m4, m5 = st.columns(5)
        with m1:
            st.metric("Market Phase", phase)
        with m2:
            st.metric("FnO Universe", f"{len(scanner_instrument_map)} Scripts")
        with m3:
            st.metric("IST Time", now_ist.strftime("%H:%M:%S"))
        with m4:
            st.metric("Scans Run", st.session_state.scanner_scan_count)
        with m5:
            dur = st.session_state.scanner_last_duration
            last_str = st.session_state.scanner_last_scan or "—"
            st.metric("Last Scan", last_str, delta=f"{dur:.1f}s" if dur else None, delta_color="off")

        bull_df = scanner_rows_to_df(list(st.session_state.scanner_active_bulls.values()))
        bear_df = scanner_rows_to_df(list(st.session_state.scanner_active_bears.values()))

        def _render_scanner_table(df: pd.DataFrame, title: str, is_bullish: bool) -> None:
            st.markdown(f"### {'🟢' if is_bullish else '🔴'} {title} ({len(df)})")
            if df.empty:
                st.info(f"No {title.lower()} setups active right now.")
            else:
                st.dataframe(
                    df,
                    use_container_width=True,
                    hide_index=True,
                    column_config={
                        "Symbol": st.column_config.LinkColumn(
                            "Symbol",
                            display_text=r"https://in\.tradingview\.com/chart/\?symbol=NSE:(.*)",
                        )
                    },
                )

        _render_scanner_table(bull_df, "Bullish Momentum Breakouts", True)
        st.markdown("---")
        _render_scanner_table(bear_df, "Bearish Momentum Breakdowns", False)

        with st.expander("📋 Scan Log", expanded=False):
            for line in st.session_state.scanner_logs[:30]:
                st.caption(line)

        if phase != "Scanning":
            st.warning(
                f"Market is **{phase}**. Auto-scan runs between 09:30 and 15:30 IST (use 'Scan Now' to test manually)."
            )


# ===================================================================
# TAB 3: SECTOR SCOPE (Heat Map & Drill-Down)
# ===================================================================
with tab3:
    st.markdown("## 🏢 Sector Scope Heat Map")
    st.caption("Real-time sector performance sorted by highest percentage gain.")

    SECTOR_INDICES = {
        "NIFTY 50": "NSE_INDEX|Nifty 50",
        "NIFTY BANK": "NSE_INDEX|Nifty Bank",
        "NIFTY AUTO": "NSE_INDEX|Nifty Auto",
        "NIFTY FMCG": "NSE_INDEX|Nifty FMCG",
        "NIFTY IT": "NSE_INDEX|Nifty IT",
        "NIFTY MEDIA": "NSE_INDEX|Nifty Media",
        "NIFTY METAL": "NSE_INDEX|Nifty Metal",
        "NIFTY PHARMA": "NSE_INDEX|Nifty Pharma",
        "NIFTY PSU BANK": "NSE_INDEX|Nifty PSU Bank",
        "NIFTY PVT BANK": "NSE_INDEX|Nifty Private Bank",
        "NIFTY REALTY": "NSE_INDEX|Nifty Realty",
        "NIFTY FIN SERVICE": "NSE_INDEX|Nifty Fin Service",
        "NIFTY ENERGY": "NSE_INDEX|Nifty Energy",
        "NIFTY INFRA": "NSE_INDEX|Nifty Infra",
        "NIFTY COMMODITIES": "NSE_INDEX|Nifty Commodities",
        "NIFTY CONSUMPTION": "NSE_INDEX|Nifty Consumption",
        "NIFTY PSE": "NSE_INDEX|Nifty PSE",
    }

    SECTOR_CONSTITUENTS = {
        "NIFTY METAL": ["SAIL", "WELCORP", "NATIONALUM", "HINDALCO", "NMDC", "JSWSTEEL", "TATASTEEL", "HINDZINC", "JINDALSTEL", "JSL", "APLAPOLLO", "HINDCOPPER", "LLOYDSME", "ADANIENT", "VEDL"],
        "NIFTY BANK": ["HDFCBANK", "ICICIBANK", "SBIN", "KOTAKBANK", "AXISBANK", "INDUSINDBK", "BANKBARODA", "AUBANK", "FEDERALBNK", "IDFCFIRSTB", "PNB", "BANDHANBNK"],
        "NIFTY IT": ["TCS", "INFY", "HCLTECH", "WIPRO", "TECHM", "LTIM", "PERSISTENT", "COFORGE", "MPHASIS", "LTTS"],
        "NIFTY AUTO": ["MARUTI", "TATAMOTORS", "M&M", "BAJAJ-AUTO", "EICHERMOT", "HEROMOTOCO", "TVSMOTOR", "ASHOKLEY", "BOSCHLTD", "MRF", "BALKRISIND", "MOTHERSON"],
        "NIFTY FMCG": ["ITC", "HINDUNILVR", "NESTLEIND", "BRITANNIA", "TATACONSUM", "GODREJCP", "DABUR", "MARICO", "COLPAL", "UNITDSPR", "UBL", "PGHH", "RADICO", "EMAMILTD", "BALRAMCHIN"],
        "NIFTY PHARMA": ["SUNPHARMA", "DRREDDY", "CIPLA", "DIVISLAB", "LUPIN", "AUROPHARMA", "BIOCON", "TORNTPHARM", "ALKEM", "GLENMARK", "LAURUSLABS", "SYNGENE", "GRANULES", "IPCALAB"],
        "NIFTY REALTY": ["DLF", "MACROTECH", "GODREJPROP", "OBEROIRLTY", "PRESTIGE", "PHOENIXLTD", "BRIGADE", "SOBHA", "MAHLIFE", "SUNTECK"],
        "NIFTY ENERGY": ["RELIANCE", "NTPC", "ONGC", "POWERGRID", "COALINDIA", "TATAPOWER", "IOC", "BPCL", "GAIL", "ADANIGREEN"],
        "NIFTY FIN SERVICE": ["HDFCBANK", "ICICIBANK", "SBIN", "BAJFINANCE", "BAJAJFINSV", "KOTAKBANK", "AXISBANK", "CHOLAFIN", "MUTHOOTFIN", "SHRIRAMFIN", "HDFCLIFE", "SBILIFE"],
        "NIFTY PSE": ["COALINDIA", "NTPC", "ONGC", "POWERGRID", "PFC", "RECLTD", "GAIL", "HAL", "BEL", "IRFC", "BHEL", "SAIL", "NMDC"],
        "NIFTY MEDIA": ["ZEEL", "SUNTV", "PVRINOX", "NETWORK18", "SAREGAMA", "HATHWAY", "NAVKARCORP"],
        "NIFTY INFRA": ["LT", "RELIANCE", "BHARTIARTL", "NTPC", "POWERGRID", "ULTRACEMCO", "GRASIM", "ONGC", "ADANIPORTS", "SHREECEM", "AMBUJACEM", "ACC"],
    }

    def fetch_bulk_quotes(access_token, keys_list):
        if not access_token or access_token == "PASTE_YOUR_UPSTOX_ACCESS_TOKEN_HERE" or not keys_list:
            return {}
        url = "https://api.upstox.com/v2/market-quote/quotes"
        params = {"instrument_key": ",".join(keys_list)}
        headers = {"Accept": "application/json", "Authorization": f"Bearer {access_token}"}
        try:
            response = requests.get(url, headers=headers, params=params, timeout=5)
            if response.status_code == 200:
                data = response.json().get("data")
                return data if data else {}
        except Exception:
            pass
        return {}

    def get_classic_heat_color(chg):
        if chg >= 1.0:
            return "#008b3e"
        elif chg > 0:
            return "#27ae60"
        elif chg < -1.0:
            return "#c0392b"
        elif chg < 0:
            return "#e74c3c"
        else:
            return "#7f8c8d"

    def render_heat_grid(data_list):
        cols = st.columns(5)
        for i, data in enumerate(data_list):
            col = cols[i % 5]
            bg_color = get_classic_heat_color(data["chg_pct"])
            chg_str = f"+{data['chg_pct']:.2f}%" if data["chg_pct"] > 0 else f"{data['chg_pct']:.2f}%"
            html_card = f"""
            <div style="background-color: {bg_color}; padding: 12px; border-radius: 6px; color: white; margin-bottom: 15px; box-shadow: 1px 1px 4px rgba(0,0,0,0.1);">
                <div style="font-size: 13px; font-weight: 600; margin-bottom: 10px; text-transform: uppercase; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;">
                    {data['name']}
                </div>
                <div style="display: flex; justify-content: space-between; font-size: 14px; font-weight: bold;">
                    <span>{data['ltp']:,.2f}</span>
                    <span>{chg_str}</span>
                </div>
            </div>
            """
            col.markdown(html_card, unsafe_allow_html=True)

    quotes_data = fetch_bulk_quotes(ACCESS_TOKEN, list(SECTOR_INDICES.values()))
    sector_data = []
    for name, key in SECTOR_INDICES.items():
        alt_key = key.replace("|", ":")
        q = quotes_data.get(key) or quotes_data.get(alt_key)
        if q:
            ltp = q.get("last_price", 0)
            net_change = q.get("net_change", 0)
            prev_close = ltp - net_change
            chg_pct = (net_change / prev_close * 100) if prev_close > 0 else 0.0
            sector_data.append({"name": name, "ltp": ltp, "chg_pct": chg_pct})

    if not sector_data:
        st.warning("Awaiting valid API token or market data to populate the Sector Scope.")
    else:
        sector_data.sort(key=lambda x: x["chg_pct"], reverse=True)
        render_heat_grid(sector_data)
        st.markdown("---")
        st.markdown("### 🔍 Sector Constituents Heat Map")

        drill_options = ["None"] + list(SECTOR_CONSTITUENTS.keys())
        selected_sector = st.selectbox(
            "Select a sector to view its underlying stocks:", options=drill_options, index=0
        )

        if selected_sector != "None":
            stock_symbols = SECTOR_CONSTITUENTS[selected_sector]
            stock_keys = []
            symbol_to_key = {}

            for sym in stock_symbols:
                if "tradingsymbol" in master_df.columns:
                    mask = (
                        (master_df["name"] == sym) | (master_df["tradingsymbol"] == sym)
                    ) & (master_df["instrument_key"].str.startswith("NSE_EQ|"))
                else:
                    mask = (master_df["name"] == sym) & (master_df["instrument_key"].str.startswith("NSE_EQ|"))
                row = master_df[mask]
                if not row.empty:
                    key = row.iloc[0]["instrument_key"]
                    stock_keys.append(key)
                    symbol_to_key[key] = sym

            if stock_keys:
                with st.spinner(f"Fetching live data for {selected_sector} components..."):
                    stock_quotes = fetch_bulk_quotes(ACCESS_TOKEN, stock_keys)

                stock_data = []
                for key, q in stock_quotes.items():
                    orig_key = key.replace(":", "|")
                    sym_name = symbol_to_key.get(orig_key, key)
                    ltp = q.get("last_price", 0)
                    net_change = q.get("net_change", 0)
                    prev_close = ltp - net_change
                    chg_pct = (net_change / prev_close * 100) if prev_close > 0 else 0.0
                    stock_data.append({"name": sym_name, "ltp": ltp, "chg_pct": chg_pct})

                if stock_data:
                    stock_data.sort(key=lambda x: x["chg_pct"], reverse=True)
                    render_heat_grid(stock_data)
                else:
                    st.error("Failed to retrieve live data for the selected components.")
            else:
                st.error("Could not match the stock symbols to Upstox instrument keys.")


# ===================================================================
# TAB 4: LIVE SHEET (Excel-style Data Tracker — Upgraded)
# ===================================================================
with tab4:
    active_lbl = st.session_state.get("active_symbol_label", "")
    st.markdown(f"## 📊 Live Market Data Sheet {f'— {active_lbl}' if active_lbl else ''}")
    st.caption(
        "Real-time option chain data tracked at 3-minute intervals with 3m OI Delta, Trend, and Momentum Strength."
    )

    if "history_df" not in st.session_state or st.session_state.history_df.empty:
        st.info(
            "No live data available yet. Please select an instrument in the 'FnO Positional Terminal' tab and let it run."
        )
    else:
        live_df = st.session_state.history_df.copy()
        live_df["OI Diff"] = live_df["Put_Chg_Lakhs"] - live_df["Call_Chg_Lakhs"]
        live_df["3m Delta"] = live_df["OI Diff"].diff().fillna(0.0)

        def calculate_trend(oi_diff):
            if oi_diff > 10:
                return "Bullish"
            elif oi_diff < -10:
                return "Bearish"
            return "Sideways"

        live_df["Trend"] = live_df["OI Diff"].apply(calculate_trend)
        live_df["Prev_OI_Diff"] = live_df["OI Diff"].shift(1)

        def calculate_strength(row):
            if pd.isna(row["Prev_OI_Diff"]):
                return ""
            if row["Trend"] == "Sideways":
                return "Neutral"
            if row["Trend"] == "Bullish":
                return "Strong" if row["OI Diff"] > row["Prev_OI_Diff"] else "Weak (Unwinding)"
            return "Strong" if row["OI Diff"] < row["Prev_OI_Diff"] else "Weak (Covering)"

        live_df["Strength"] = live_df.apply(calculate_strength, axis=1)

        if (
            not live_df.empty
            and live_df["Call_Chg_Lakhs"].iloc[0] == 0
            and live_df["Put_Chg_Lakhs"].iloc[0] == 0
        ):
            live_df.loc[live_df.index[0], "Trend"] = ""
            live_df.loc[live_df.index[0], "Strength"] = ""

        live_df = live_df.drop(columns=["Prev_OI_Diff"])
        live_df = live_df.iloc[::-1].reset_index(drop=True)

        def style_live_sheet(row):
            styles = [""] * len(row)
            trend_idx = live_df.columns.get_loc("Trend")
            strength_idx = live_df.columns.get_loc("Strength")
            delta_idx = live_df.columns.get_loc("3m Delta")

            trend_val = row["Trend"]
            strength_val = row["Strength"]
            delta_val = float(row["3m Delta"])

            if delta_val > 0:
                styles[delta_idx] = "color: #1dc973; font-weight: bold;"
            elif delta_val < 0:
                styles[delta_idx] = "color: #ff4b4b; font-weight: bold;"

            if trend_val == "Bullish":
                styles[trend_idx] = "color: #1dc973; font-weight: bold;"
            elif trend_val == "Bearish":
                styles[trend_idx] = "color: #ff4b4b; font-weight: bold;"
            elif trend_val == "Sideways":
                styles[trend_idx] = "color: #faca2b; font-weight: bold;"

            if strength_val == "Strong":
                styles[strength_idx] = (
                    "color: #1dc973; font-weight: bold;"
                    if trend_val == "Bullish"
                    else "color: #ff4b4b; font-weight: bold;"
                )
            elif strength_val == "Weak (Unwinding)":
                styles[strength_idx] = "color: #f59e0b; font-weight: bold;"
            elif strength_val == "Weak (Covering)":
                styles[strength_idx] = "color: #38bdf8; font-weight: bold;"
            elif strength_val == "Neutral":
                styles[strength_idx] = "color: #888888;"

            return styles

        fmt_map = {
            "PCR": "{:.2f}",
            "VIX": "{:.2f}",
            "Call_Chg_Lakhs": "{:.2f}",
            "Put_Chg_Lakhs": "{:.2f}",
            "OI Diff": "{:+.2f}",
            "3m Delta": "{:+.2f}",
        }
        if "Spot" in live_df.columns:
            fmt_map["Spot"] = "{:,.2f}"

        styled_df = live_df.style.apply(style_live_sheet, axis=1).format(fmt_map, na_rep="—")
        st.dataframe(styled_df, use_container_width=True, hide_index=True, height=600)

        csv = live_df.to_csv(index=False).encode("utf-8")
        st.download_button(
            label="📥 Export Live Sheet to CSV",
            data=csv,
            file_name=f"Live_Sheet_{datetime.now(IST).strftime('%Y-%m-%d')}.csv",
            mime="text/csv",
        )
