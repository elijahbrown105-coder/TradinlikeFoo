"""
Options Signal Generator: daily engine for the GitHub Pages dashboard.

Run:  python run_signals.py
Reads config.yaml, downloads data with yfinance, runs the trend/vol model, the
walk-forward backtest and today's option-chain scan, then writes
docs/data/latest.json (+ history.json) for the website.

Same logic as the Colab notebook. Generated from it, section for section.
"""


import os, json, math, time, warnings, datetime as dt
import numpy as np
import pandas as pd
from scipy.stats import norm, skew as sp_skew, kurtosis as sp_kurt
from scipy.optimize import brentq
import yfinance as yf

try:
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots
    HAS_PLOTLY = True
except ImportError:
    HAS_PLOTLY = False

warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", category=UserWarning)
warnings.filterwarnings("ignore", category=RuntimeWarning)
pd.set_option("display.width", 220)
pd.set_option("display.max_columns", 40)
pd.set_option("display.float_format", lambda x: f"{x:,.4f}")
print("pandas", pd.__version__, "| numpy", np.__version__, "| yfinance", yf.__version__)


# ============================ Settings (config.yaml) ============================
import yaml, pathlib
ROOT = pathlib.Path(__file__).resolve().parent
with open(os.environ.get("SIGNAL_CONFIG", ROOT / "config.yaml")) as fh:
    _cfg = yaml.safe_load(fh)
# defaults for settings added after the first release, so an older config.yaml keeps working
_defaults = {"strategy": "spread", "short_delta": 0.20, "short_delta_min": 0.10, "short_delta_max": 0.30,
             "combo_fill": 0.5, "bt_trade_all_signals": False, "bt_max_spread": 0.15}
globals().update({k.upper(): v for k, v in {**_defaults, **(_cfg or {})}.items()})

def display(x):
    print(x.to_string() if hasattr(x, "to_string") else x)

TICKER_LIST = [str(t).strip().upper() for t in TICKERS if str(t).strip()]
END = str(END_DATE or "").strip() or dt.date.today().isoformat()
START_DATE = str(START_DATE)
THRESHOLD_GRID = sorted(float(x) for x in SCORE_THRESHOLDS)
H = int(HOLD_MAX_DAYS)
HALF_SPREAD = BT_SPREAD_PCT / 200.0
SLIP = SLIPPAGE_PCT / 100.0
assert DTE_MIN <= TARGET_DTE <= DTE_MAX, "TARGET_DTE must be between DTE_MIN and DTE_MAX"
assert HOLD_MIN_DAYS <= HOLD_MAX_DAYS, "HOLD_MIN_DAYS must be <= HOLD_MAX_DAYS"
assert HOLD_MAX_DAYS * 1.45 < TARGET_DTE, "Holding period should end well before expiry"
DATA_DIR = ROOT / "docs" / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
print(f"Universe: {TICKER_LIST} | {START_DATE} → {END}")


# ============================ Data ============================
VOL_INDEX_MAP = {"SPY": "^VIX", "QQQ": "^VXN", "IWM": "^RVX", "DIA": "^VXD",
                 "AAPL": "^VXAPL", "AMZN": "^VXAZN", "GOOGL": "^VXGOG", "GOOG": "^VXGOG",
                 "GS": "^VXGS", "IBM": "^VXIBM", "GLD": "^GVZ", "USO": "^OVX"}

def _flatten(df):
    """Newer yfinance versions return MultiIndex columns (field, ticker). Keep the field level only."""
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    return df

def download_ohlcv(ticker, start=START_DATE, end=END, retries=3):
    end_excl = (pd.Timestamp(end) + pd.Timedelta(days=1)).date().isoformat()  # yfinance end is exclusive
    for k in range(retries):
        try:
            df = yf.download(ticker, start=start, end=end_excl, auto_adjust=False,
                             progress=False, threads=False)
            df = _flatten(df)
            if len(df):
                if "Adj Close" not in df.columns:
                    df["Adj Close"] = df["Close"]
                df = df[["Open", "High", "Low", "Close", "Adj Close", "Volume"]].dropna(subset=["Close"])
                df.index = pd.to_datetime(df.index).tz_localize(None)
                return df[~df.index.duplicated()].sort_index()
        except Exception as e:
            print(f"  {ticker}: attempt {k+1} failed ({e})")
        time.sleep(1.5)
    return pd.DataFrame()

def realized_vol(close, n):
    return np.log(close).diff().rolling(n).std() * np.sqrt(252)

prices = {}
for t in TICKER_LIST:
    df = download_ohlcv(t)
    if len(df) < 600:
        print(f"⚠️  {t}: only {len(df)} rows, skipping (need ~600+ for indicators and walk-forward)")
        continue
    prices[t] = df
    print(f"{t}: {len(df)} rows {df.index[0].date()} → {df.index[-1].date()}")
TICKER_LIST = list(prices)
assert TICKER_LIST, "No price data downloaded. Check tickers and your connection."

# Market vol data (term structure + fallback IV scaling)
vix = download_ohlcv("^VIX").get("Close", pd.Series(dtype=float)) / 100
vix3m = download_ohlcv("^VIX3M").get("Close", pd.Series(dtype=float)) / 100
spy_close = prices["SPY"]["Close"] if "SPY" in prices else download_ohlcv("SPY").get("Close", pd.Series(dtype=float))
if len(vix) and len(spy_close):
    vrp_ratio = (vix / realized_vol(spy_close, 21)).clip(0.7, 2.5).rolling(60, min_periods=20).median()
    print("Market IV/RV ratio (latest):", round(float(vrp_ratio.dropna().iloc[-1]), 2))
else:
    vrp_ratio = None
    print("⚠️  VIX unavailable: fallback IV proxy = realized vol × 1.15")

vol_index = {}
for t in TICKER_LIST:
    sym = VOL_INDEX_MAP.get(t)
    if sym:
        s = download_ohlcv(sym).get("Close", pd.Series(dtype=float))
        if len(s) > 250:
            vol_index[t] = s / 100
print("Tickers with a real CBOE vol index:", list(vol_index) or "none")

def build_iv_proxy(t, df):
    rv21 = realized_vol(df["Close"], 21)
    ratio = vrp_ratio.reindex(df.index).ffill() if vrp_ratio is not None else 1.15
    fallback = rv21 * ratio
    if t in vol_index:
        iv = vol_index[t].reindex(df.index).ffill(limit=5)
        return iv.combine_first(fallback), "CBOE vol index"
    return fallback, "RV × market IV/RV"

# ============================ Features ============================
def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()

def wilder_adx(df, n=14):
    h, l, c = df["High"], df["Low"], df["Close"]
    up, dn = h.diff(), -l.diff()
    plus_dm = pd.Series(np.where((up > dn) & (up > 0), up, 0.0), index=df.index)
    minus_dm = pd.Series(np.where((dn > up) & (dn > 0), dn, 0.0), index=df.index)
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1 / n, adjust=False).mean()
    pdi = 100 * plus_dm.ewm(alpha=1 / n, adjust=False).mean() / atr
    mdi = 100 * minus_dm.ewm(alpha=1 / n, adjust=False).mean() / atr
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    return dx.ewm(alpha=1 / n, adjust=False).mean(), pdi, mdi, atr

def rolling_regression(logp, n):
    """Slope (annualized log-return per year) and R² of log price vs time over a trailing window."""
    x = pd.Series(np.arange(len(logp), dtype=float), index=logp.index)
    slope = logp.rolling(n).cov(x) / x.rolling(n).var()
    r2 = logp.rolling(n).corr(x) ** 2
    return slope * 252, r2

def rolling_z(s, n=252, minp=126):
    m = s.rolling(n, min_periods=minp).mean()
    sd = s.rolling(n, min_periods=minp).std()
    return ((s - m) / sd.replace(0, np.nan)).clip(-3, 3)

def pct_rank_last(a):
    return (a[:-1] < a[-1]).mean() * 100

def build_features(t, df):
    f = df.copy()
    c = f["Close"]
    f["ema20"], f["ema50"], f["ema200"] = ema(c, 20), ema(c, 50), ema(c, 200)
    f["ema20_slope"] = np.log(f["ema20"]).diff(5) / 5 * 252
    f["ema50_slope"] = np.log(f["ema50"]).diff(5) / 5 * 252
    f["x20_50"] = np.sign(f["ema20"] - f["ema50"])
    f["x50_200"] = np.sign(f["ema50"] - f["ema200"])
    f["cross20_50"] = f["x20_50"].diff() / 2          # +1 bullish cross, -1 bearish cross
    f["cross50_200"] = f["x50_200"].diff() / 2        # golden / death cross
    f["adx"], f["pdi"], f["mdi"], f["atr"] = wilder_adx(f)
    f["reg_slope"], f["reg_r2"] = rolling_regression(np.log(c), REG_WINDOW)

    f["logret"] = np.log(c).diff()
    f["rv21"], f["rv63"] = realized_vol(c, 21), realized_vol(c, 63)
    f["ewma_vol"] = np.sqrt((f["logret"] ** 2).ewm(alpha=0.06, adjust=False).mean() * 252)
    f["iv"], src = build_iv_proxy(t, f)
    lo, hi = f["iv"].rolling(252, min_periods=126).min(), f["iv"].rolling(252, min_periods=126).max()
    f["iv_rank"] = (f["iv"] - lo) / (hi - lo).replace(0, np.nan) * 100
    f["iv_pct"] = f["iv"].rolling(252, min_periods=126).apply(pct_rank_last, raw=True)
    f["iv_rv"] = f["iv"] - f["rv21"]
    f["term"] = (vix / vix3m).reindex(f.index).ffill(limit=5) if len(vix) and len(vix3m) else np.nan

    comps = pd.concat([
        rolling_z(f["ema20_slope"]),
        rolling_z(f["reg_slope"] * f["reg_r2"]),
        rolling_z(np.log(c / f["ema200"])),
        rolling_z(f["pdi"] - f["mdi"]),
        (f["x20_50"] + f["x50_200"]) / 2,
    ], axis=1)
    f["score_raw"] = comps.mean(axis=1, skipna=False)
    f["score"] = rolling_z(f["score_raw"])
    f.loc[f.index[:200], "score"] = np.nan             # let EMA200 warm up
    f["trending"] = (f["adx"] >= ADX_TREND) & (f["reg_r2"] >= R2_TREND)

    # --- labels for calibration/evaluation ONLY (look forward by construction) ---
    f["fwd_logret"] = np.log(c.shift(-H) / c)
    f["fwd_date"] = pd.Series(f.index, index=f.index).shift(-H)
    f.attrs["iv_source"] = src
    return f

def signal_series(f, thr):
    """+1 = buy call, -1 = buy put, 0 = no trade. Uses only same-day-or-earlier columns."""
    ok = f["trending"] & (f["iv_rank"] <= IV_RANK_MAX) & f["score"].notna()
    bull = ok & (f["score"] >= thr)
    bear = ok & (f["score"] <= -thr)
    if AVOID_CALLS_IN_BACKWARDATION:
        bull &= ~(f["term"] > 1.0)
    return pd.Series(np.where(bull, 1, np.where(bear, -1, 0)), index=f.index)

feats = {t: build_features(t, prices[t]) for t in TICKER_LIST}
summary = pd.DataFrame({t: {
    "IV source": f.attrs["iv_source"],
    "last close": f["Close"].iloc[-1],
    "score": f["score"].iloc[-1],
    "trending": bool(f["trending"].iloc[-1]),
    "ADX": f["adx"].iloc[-1],
    "R²": f["reg_r2"].iloc[-1],
    "IV proxy": f["iv"].iloc[-1],
    "IV rank": f["iv_rank"].iloc[-1],
    "IV−RV": f["iv_rv"].iloc[-1],
    "% days trending": f["trending"].mean() * 100,
} for t, f in feats.items()}).T
display(summary)

# ============================ Math ============================
def bs_d1d2(S, K, T, r, sigma):
    T = np.maximum(T, 1e-8); sigma = np.maximum(sigma, 1e-6)
    d1 = (np.log(S / K) + (r + 0.5 * sigma ** 2) * T) / (sigma * np.sqrt(T))
    return d1, d1 - sigma * np.sqrt(T)

def bs_price(S, K, T, r, sigma, cp):
    """cp = +1 call, -1 put. Works on scalars or numpy arrays."""
    S, K, T, sigma = (np.asarray(x, dtype=float) for x in (S, K, T, sigma))
    d1, d2 = bs_d1d2(S, K, T, r, sigma)
    px = cp * (S * norm.cdf(cp * d1) - K * np.exp(-r * np.maximum(T, 0)) * norm.cdf(cp * d2))
    return np.where(T <= 1e-8, np.maximum(cp * (S - K), 0.0), px)

def bs_greeks(S, K, T, r, sigma, cp):
    d1, d2 = bs_d1d2(S, K, T, r, sigma)
    sqT = np.sqrt(np.maximum(T, 1e-8))
    return {
        "delta": cp * norm.cdf(cp * d1),
        "gamma": norm.pdf(d1) / (S * sigma * sqT),
        "vega": S * norm.pdf(d1) * sqT / 100,                       # per 1 vol point
        "theta": (-S * norm.pdf(d1) * sigma / (2 * sqT)
                  - cp * r * K * np.exp(-r * T) * norm.cdf(cp * d2)) / 365,  # per calendar day
    }

def implied_vol(price, S, K, T, r, cp):
    if not (np.isfinite(price) and price > 0 and T > 0):
        return np.nan
    intrinsic = max(cp * (S - K * np.exp(-r * T)), 0.0)
    upper = S if cp == 1 else K * np.exp(-r * T)
    if price <= intrinsic + 1e-6 or price >= upper:
        return np.nan
    try:
        return brentq(lambda s: float(bs_price(S, K, T, r, s, cp)) - price, 1e-4, 5.0, xtol=1e-6)
    except ValueError:
        return np.nan

def strike_for_delta(S, T, sigma, cp, abs_delta, r=RISK_FREE):
    """Closed-form strike whose Black-Scholes delta equals ±abs_delta."""
    d1 = norm.ppf(abs_delta) if cp == 1 else norm.ppf(1 - abs_delta)
    return S * np.exp(-(d1 * sigma * np.sqrt(T) - (r + 0.5 * sigma ** 2) * T))

def strike_inc(S):
    return 0.5 if S < 25 else (1.0 if S < 1000 else 5.0)

def round_strike(K, S):
    inc = strike_inc(S)
    return round(K / inc) * inc

SLIP_CAP = 0.02   # $ per share: slippage is a % of mid but at most 2 cents per leg

def _friction(mid, half_spread):
    """Half the bid-ask spread + slippage, per share.
    half_spread=None → MODELED (backtest/stale quotes): BT_SPREAD_PCT of mid, between MIN_SPREAD and
    BT_MAX_SPREAD in dollars. A number → REAL quote (fraction of mid), not capped."""
    if half_spread is None:
        hs = np.clip(HALF_SPREAD * mid, MIN_SPREAD / 2, BT_MAX_SPREAD / 2)
    else:
        hs = np.maximum(half_spread * mid, MIN_SPREAD / 2)
    return hs + np.minimum(SLIP * mid, SLIP_CAP)

def exit_fill(mid, half_spread=None):
    """What you'd receive selling at the bid (minus slippage)."""
    return np.maximum(mid - _friction(mid, half_spread), 0.0)

def entry_fill(mid, half_spread=None):
    """What you'd pay buying at the ask (plus slippage)."""
    return mid + _friction(mid, half_spread)

# Integration grid: standard-normal shocks z with probability weights W
Z = np.linspace(-6, 6, 1201)
W = norm.pdf(Z); W /= W.sum()
F_GRID = np.linspace(0.005, 1.0, 200)

def expected_logret(sigma_fc, h_days, score, beta):
    """Risk-free drift + shrunk, calibrated trend tilt (in units of horizon vol)."""
    h = h_days / 252
    tilt = DRIFT_SHRINK * beta * np.nan_to_num(score) * sigma_fc * np.sqrt(h)
    return (RISK_FREE - 0.5 * sigma_fc ** 2) * h + tilt

# A position is a list of legs: dict(K=strike, cp=+1 call/-1 put, qty=+1 bought/-1 sold, iv=..., hs=half-spread)
def legs_mid(S, legs, T):
    return sum(l["qty"] * bs_price(S, l["K"], T, RISK_FREE, l["iv"], l["cp"]) for l in legs)

def _combo(mid_total, natural_total, n_legs):
    """Multi-leg orders go in as one combo order and usually fill between the mid and the 'natural' price
    (paying every leg's full bid-ask). COMBO_FILL = share of that natural cost you actually pay."""
    return natural_total if n_legs == 1 else mid_total + COMBO_FILL * (natural_total - mid_total)

def legs_entry_cost(S, legs, T):
    """Net debit to open: pay the ask on bought legs, receive the bid on sold legs (combo-adjusted)."""
    nat = mid_tot = 0.0
    for l in legs:
        mid = bs_price(S, l["K"], T, RISK_FREE, l["iv"], l["cp"])
        hs = l.get("hs")
        nat = nat + (entry_fill(mid, hs) if l["qty"] > 0 else -exit_fill(mid, hs))
        mid_tot = mid_tot + l["qty"] * mid
    return _combo(mid_tot, nat, len(legs))

def legs_exit_value(S, legs, T):
    """Net credit to close: sell bought legs at the bid, buy back sold legs at the ask (never below 0:
    a worthless spread is simply left to expire)."""
    nat = mid_tot = 0.0
    for l in legs:
        mid = bs_price(S, l["K"], T, RISK_FREE, l["iv"], l["cp"])
        hs = l.get("hs")
        nat = nat + (exit_fill(mid, hs) if l["qty"] > 0 else -entry_fill(mid, hs))
        mid_tot = mid_tot + l["qty"] * mid
    return np.maximum(_combo(mid_tot, nat, len(legs)), 0.0)

def with_iv(legs, iv):
    return [{**l, "iv": iv} for l in legs]

def build_legs(S, T, iv, d):
    """Backtest contract choice: long leg at TARGET_DELTA, short leg (spreads) at SHORT_DELTA."""
    K1 = round_strike(strike_for_delta(S, T, iv, d, TARGET_DELTA), S)
    legs = [dict(K=K1, cp=d, qty=1, iv=iv)]
    if STRATEGY == "spread":
        inc = strike_inc(S)
        K2 = round_strike(strike_for_delta(S, T, iv, d, SHORT_DELTA), S)
        if d * (K2 - K1) < inc:
            K2 = K1 + d * inc
        # widest spread (up to the SHORT_DELTA strike) whose cost fits the per-trade risk budget,
        # narrowing to one strike apart if needed. Vectorized over all candidate short strikes.
        budget = ACCOUNT_SIZE * MAX_RISK_PCT / 100
        n = max(int(round(abs(K2 - K1) / inc)), 1)
        Ks = K1 + d * inc * np.arange(1, n + 1)
        mid_l = float(bs_price(S, K1, T, RISK_FREE, iv, d)); mid_s = bs_price(S, Ks, T, RISK_FREE, iv, d)
        cost = _combo(mid_l - mid_s, float(entry_fill(mid_l)) - exit_fill(mid_s), 2) * 100 + 4 * COMMISSION
        fits = np.where(cost <= budget)[0]
        K2 = float(Ks[fits[-1]] if len(fits) else Ks[0])
        legs.append(dict(K=K2, cp=d, qty=-1, iv=iv))
    return legs

def evaluate_position(S, legs, T, sigma_fc, mu_log, entry_cost, h_days=H):
    """Per-share P&L distribution of opening the position now and closing after h_days.
    Returns EV, probability of profit, max loss, best-case profit, Kelly fraction."""
    h = h_days / 252
    ST = S * np.exp(mu_log + sigma_fc * np.sqrt(h) * Z)
    V = legs_exit_value(ST, legs, max(T - h, 1 / 365))                # each leg's IV assumed unchanged
    comm = 2 * len(legs) * COMMISSION / 100                           # every leg, opened and closed
    pnl = V - entry_cost - comm
    max_loss = entry_cost + comm
    R = pnl / max_loss
    ev = float(W @ pnl)
    kelly = 0.0
    if ev > 0:
        growth = np.log1p(np.clip(np.outer(F_GRID, R), -0.999999, None)) @ W
        kelly = float(F_GRID[np.argmax(growth)]) if growth.max() > 0 else 0.0
    return {"ev": ev, "pop": float(W[pnl > 0].sum()), "max_loss": max_loss,
            "ev_pct": ev / max_loss, "kelly": kelly}

def evaluate_long_option(S, K, T, cp, iv, sigma_fc, mu_log, entry_cost, h_days=H, half_spread=None):
    return evaluate_position(S, [dict(K=K, cp=cp, qty=1, iv=iv, hs=half_spread)], T, sigma_fc, mu_log, entry_cost, h_days)

# ---- sanity checks: these should all pass before trusting anything downstream ----
_S, _K, _T, _v = 100.0, 105.0, 0.25, 0.30
_c, _p = float(bs_price(_S, _K, _T, RISK_FREE, _v, 1)), float(bs_price(_S, _K, _T, RISK_FREE, _v, -1))
assert abs((_c - _p) - (_S - _K * np.exp(-RISK_FREE * _T))) < 1e-8, "put-call parity failed"
assert abs(implied_vol(_c, _S, _K, _T, RISK_FREE, 1) - _v) < 1e-5, "IV round-trip failed"
_Kd = strike_for_delta(_S, _T, _v, -1, 0.30)
assert abs(bs_greeks(_S, _Kd, _T, RISK_FREE, _v, -1)["delta"] + 0.30) < 1e-8, "delta-strike failed"
_e = evaluate_long_option(_S, 100.0, 45 / 365, 1, 0.20, 0.20, (RISK_FREE - 0.02) * 20 / 252,
                          float(bs_price(_S, 100.0, 45 / 365, RISK_FREE, 0.20, 1)), half_spread=0.0)
_sp = [dict(K=100.0, cp=1, qty=1, iv=0.25), dict(K=105.0, cp=1, qty=-1, iv=0.25)]
_sc = float(legs_entry_cost(100.0, _sp, 45 / 365)); _lc = float(entry_fill(bs_price(100.0, 100.0, 45 / 365, RISK_FREE, 0.25, 1)))
assert 0 < _sc < _lc and _sc < 5.0, "spread should cost less than the long call and less than its width"
assert float(legs_exit_value(200.0, _sp, 1e-9)) <= 5.0 + 1e-9, "spread value must be capped at its width"
_exit_costs = 2 * COMMISSION / 100 + MIN_SPREAD / 2 + SLIP * _e["max_loss"]
print(f"✓ Black-Scholes, IV solver, delta→strike and spread checks passed. 100/105 call spread costs ${_sc*100:.0f} vs ${_lc*100:.0f} for the call alone.\n"
      f"  Fair-priced ATM call bought at mid with no edge: EV = {_e['ev']:+.3f}/share, "
      f"≈ −(commissions + exit spread + slippage) ≈ {-_exit_costs:+.3f}. Without an edge, costs are all you get.")

# ============================ Calibration & simulator ============================
def calibrate_beta(feats, start, end):
    xs, ys = [], []
    for f in feats.values():
        sel = (f["trending"] & f["score"].notna() & f["fwd_logret"].notna() & f["ewma_vol"].gt(0)
               & (f.index >= start) & (f["fwd_date"] < end))
        if sel.sum() == 0:
            continue
        xs.append(f.loc[sel, "score"].values)
        ys.append((f.loc[sel, "fwd_logret"] / (f.loc[sel, "ewma_vol"] * np.sqrt(H / 252))).values)
    if not xs:
        return 0.0, 0, 0.0
    x, y = np.concatenate(xs), np.concatenate(ys)
    if len(x) < 50 or x.var() == 0:
        return 0.0, len(x), 0.0
    beta = np.cov(x, y)[0, 1] / x.var(ddof=1)
    resid = y - y.mean() - beta * (x - x.mean())
    se = np.sqrt(resid.var(ddof=2) / ((len(x) - 1) * x.var(ddof=1)))
    return float(beta), len(x), float(beta / se / np.sqrt(H))   # overlap-adjusted t

def simulate_ticker(t, f, thr, beta, start, end, rng=None):
    """Event loop over one ticker inside [start, end). rng != None → random-direction placebo."""
    idx = f.index
    win = np.where((idx >= start) & (idx < end))[0]
    if len(win) < 3:
        return []
    i0, i1 = win[0], win[-1]
    close, iv, vol, sc = (f[c].values for c in ("Close", "iv", "ewma_vol", "score"))
    sig = signal_series(f, thr).values
    trades, pos, pending_entry, pending_exit = [], None, None, None

    for i in range(i0, i1 + 1):
        if pending_entry is not None:                          # --- fill entry at today's close
            d, legs, expiry, info = pending_entry
            T = (expiry - idx[i]).days / 365
            lg = with_iv(legs, iv[i])
            mid = float(legs_mid(close[i], lg, T))
            cost = float(legs_entry_cost(close[i], lg, T))
            pos = dict(ticker=t, dir=d, legs=legs, K=legs[0]["K"],
                       K2=legs[1]["K"] if len(legs) > 1 else np.nan, n_legs=len(legs),
                       structure="spread" if len(legs) > 1 else "single", expiry=expiry, entry_i=i,
                       entry_date=idx[i], S_entry=close[i], iv_entry=iv[i], entry_mid=mid, entry_cost=cost,
                       path=[(idx[i], float(legs_exit_value(close[i], lg, T)))], **info)
            pending_entry = None
            continue

        if pos is not None:                                    # --- mark the open position
            T = (pos["expiry"] - idx[i]).days / 365
            liq = float(legs_exit_value(close[i], with_iv(pos["legs"], iv[i]), T))
            pos["path"].append((idx[i], liq))
            reason = pending_exit
            if reason is None:
                held = i - pos["entry_i"]
                ret = (liq - pos["entry_cost"]) / pos["entry_cost"]
                if ret <= -STOP_LOSS_PCT / 100:              reason = "stop"
                elif ret >= TAKE_PROFIT_PCT / 100:           reason = "target"
                elif held >= HOLD_MAX_DAYS:                  reason = "time"
                elif held >= HOLD_MIN_DAYS and pos["dir"] * np.nan_to_num(sc[i]) < 0: reason = "flip"
                elif T * 365 < 7:                            reason = "dte"
                if reason and i < i1:                         # decided at close → fill tomorrow
                    pending_exit = reason
                    continue
                if i == i1 and reason is None:
                    reason = "window_end"
            if reason:                                         # --- close the trade at today's mark
                n = pos["n_legs"]
                pnl_sh = liq - pos["entry_cost"] - 2 * n * COMMISSION / 100
                path = pd.Series(dict(pos.pop("path")))
                pos.pop("legs")
                cum = path * 100 - pos["entry_cost"] * 100 - n * COMMISSION    # $ P&L per contract/spread
                cum.iloc[-1] -= n * COMMISSION
                trades.append({**pos, "exit_date": idx[i], "exit_value": liq, "reason": reason,
                               "days": i - pos["entry_i"], "pnl_per_contract": pnl_sh * 100,
                               "ret": pnl_sh / (pos["entry_cost"] + 2 * n * COMMISSION / 100),
                               "cum_pnl": cum})
                pos, pending_exit = None, None
            continue

        # --- flat: decide at today's close (data up to i only)
        d = int(sig[i])
        if d == 0 or i >= i1 - 1 or not (np.isfinite(iv[i]) and np.isfinite(vol[i]) and iv[i] > 0):
            continue
        if rng is not None:
            d = int(rng.choice([-1, 1]))
        T = TARGET_DTE / 365
        legs = build_legs(close[i], T, iv[i], d)
        mid = float(legs_mid(close[i], legs, T))
        if mid < 0.05:
            continue
        mu = expected_logret(vol[i], H, sc[i], beta)
        ev = evaluate_position(close[i], legs, T, vol[i], mu, float(legs_entry_cost(close[i], legs, T)))
        if rng is None and ev["ev"] <= 0 and not BT_TRADE_ALL_SIGNALS:
            continue
        pending_entry = (d, legs, idx[i] + pd.Timedelta(days=TARGET_DTE),
                         {"signal_date": idx[i], "score": sc[i], "model_ev_pct": ev["ev_pct"],
                          "model_pop": ev["pop"],
                          "kelly": max(ev["kelly"], 0.05 if rng is not None else 0) if not BT_TRADE_ALL_SIGNALS
                                   else 1 / KELLY_FRACTION})          # trade-all mode: size by risk budget only
    return trades

def simulate_all(thr, beta, start, end, rng=None):
    out = []
    for t, f in feats.items():
        out += simulate_ticker(t, f, thr, beta, start, end, rng)
    return out

def trade_sharpe(trades):
    r = np.array([x["ret"] for x in trades])
    return float(r.mean() / r.std(ddof=1)) if len(r) > 2 and r.std() > 0 else -np.inf   # per-trade Sharpe

b, n, tstat = calibrate_beta(feats, pd.Timestamp(START_DATE), pd.Timestamp(END))
print(f"Full-sample β = {b:+.3f} horizon-σ per score unit (n={n}, overlap-adj t≈{tstat:+.2f})  "
      "[for information only: the backtest below uses only training-window β]")

# ============================ Walk-forward ============================
first_valid = min(f["score"].first_valid_index() for f in feats.values())
last_date = max(f.index[-1] for f in feats.values())
test_start = first_valid + pd.DateOffset(years=WF_TRAIN_YEARS)
folds, oos_trades = [], []
rng = np.random.default_rng(7)
placebo_means = []

t0 = time.time()
while test_start < last_date - pd.Timedelta(days=60):
    train_start = test_start - pd.DateOffset(years=WF_TRAIN_YEARS)
    test_end = min(test_start + pd.DateOffset(years=WF_TEST_YEARS), last_date + pd.Timedelta(days=1))
    beta, nb, tb = calibrate_beta(feats, train_start, test_start)
    best = None
    for thr in THRESHOLD_GRID:
        tr = simulate_all(thr, beta, train_start, test_start)
        s = trade_sharpe(tr) if len(tr) >= MIN_TRAIN_TRADES else -np.inf
        if best is None or s > best[1]:
            best = (thr, s, len(tr))
    thr = best[0] if np.isfinite(best[1]) else THRESHOLD_GRID[len(THRESHOLD_GRID) // 2]
    te = simulate_all(thr, beta, test_start, test_end)
    oos_trades += te
    folds.append({"train": f"{train_start.date()}→{test_start.date()}",
                  "test": f"{test_start.date()}→{(test_end - pd.Timedelta(days=1)).date()}",
                  "beta": beta, "beta_t": tb, "thr": thr, "IS_sharpe": best[1], "IS_trades": best[2],
                  "OOS_sharpe": trade_sharpe(te), "OOS_trades": len(te),
                  "OOS_mean_ret": np.mean([x["ret"] for x in te]) if te else np.nan})
    test_start = test_end

fold_df = pd.DataFrame(folds)
display(fold_df)

# Random-direction placebo over the same test windows
for k in range(N_PLACEBO):
    pt = []
    for fr in folds:
        a, b_ = (pd.Timestamp(x) for x in fr["test"].split("→"))
        pt += simulate_all(fr["thr"], fr["beta"], a, b_ + pd.Timedelta(days=1), rng=rng)
    placebo_means.append(np.mean([x["ret"] for x in pt]) if pt else np.nan)
print(f"Walk-forward done in {time.time() - t0:.0f}s | {len(folds)} folds | {len(oos_trades)} OOS trades")

# ============================ Portfolio & metrics ============================
def run_portfolio(trades, fractional=ALLOW_FRACTIONAL_CONTRACTS):
    if not trades:
        return pd.Series(dtype=float), pd.DataFrame()
    cal = sorted(set().union(*[f.index for f in feats.values()]))
    start = min(t["entry_date"] for t in trades); end = max(t["exit_date"] for t in trades)
    cal = [d for d in cal if start <= d <= end]
    by_entry = {}
    for tr in trades:
        by_entry.setdefault(tr["entry_date"], []).append(tr)
    equity, eq, open_pos, log = float(ACCOUNT_SIZE), {}, [], []
    for d in cal:
        day_pnl = 0.0
        for p in open_pos:
            v = p["tr"]["cum_pnl"].get(d)
            if v is not None:
                day_pnl += p["n"] * (v - p["last"]); p["last"] = v
        open_pos = [p for p in open_pos if p["tr"]["exit_date"] > d]
        day_pnl += (equity - sum(p["n"] * p["cost_c"] for p in open_pos)) * RISK_FREE / 252  # idle cash earns T-bill rate
        for tr in by_entry.get(d, []):
            cost_c = tr["entry_cost"] * 100 + 2 * tr["n_legs"] * COMMISSION
            risk_budget = equity * MAX_RISK_PCT / 100
            kelly_budget = KELLY_FRACTION * tr["kelly"] * equity
            room = equity * MAX_PORTFOLIO_RISK_PCT / 100 - sum(p["n"] * p["cost_c"] for p in open_pos)
            dollars = max(0.0, min(risk_budget, kelly_budget, room))
            n = dollars / cost_c if fractional else math.floor(dollars / cost_c)
            log.append({"entry_date": d, "ticker": tr["ticker"], "contracts": n,
                        "whole_contracts_affordable": math.floor(min(risk_budget, kelly_budget) / cost_c),
                        "cost_per_contract": cost_c})
            if n > 0:
                first = tr["cum_pnl"].iloc[0]
                day_pnl += n * first
                if tr["exit_date"] > d:
                    open_pos.append({"tr": tr, "n": n, "last": first, "cost_c": cost_c})
        equity += day_pnl
        eq[d] = equity
    return pd.Series(eq), pd.DataFrame(log)

def perf_stats(eq):
    r = eq.pct_change().dropna()
    if len(r) < 20:
        return {}
    yrs = len(r) / 252
    ex = r - RISK_FREE / 252
    dd = eq / eq.cummax() - 1
    return {"total_return": eq.iloc[-1] / eq.iloc[0] - 1,
            "CAGR": (eq.iloc[-1] / eq.iloc[0]) ** (1 / yrs) - 1,
            "ann_vol": r.std() * np.sqrt(252),
            "sharpe": ex.mean() / ex.std() * np.sqrt(252) if r.std() * np.sqrt(252) > 1e-4 else np.nan,
            "max_drawdown": dd.min()}

def psr(r, sr_bench=0.0):
    """Probabilistic Sharpe Ratio on per-period returns (Bailey & López de Prado)."""
    r = np.asarray(r); n = len(r)
    if n < 30 or r.std() == 0:
        return np.nan
    sr = r.mean() / r.std(ddof=1)
    g3, g4 = sp_skew(r), sp_kurt(r, fisher=False)
    return float(norm.cdf((sr - sr_bench) * np.sqrt(n - 1) / np.sqrt(1 - g3 * sr + (g4 - 1) / 4 * sr ** 2)))

flags = []
equity, size_log = run_portfolio(oos_trades)
trades_df = pd.DataFrame([{k: v for k, v in t.items() if k != "cum_pnl"} for t in oos_trades])

if len(equity) > 20:
    oos_idx = equity.index
    adj = pd.DataFrame({t: prices[t]["Adj Close"] for t in TICKER_LIST}).reindex(oos_idx).ffill()
    bh = ACCOUNT_SIZE * (1 + adj.pct_change().mean(axis=1).fillna(0)).cumprod()
    cash = pd.Series(ACCOUNT_SIZE * (1 + RISK_FREE / 252) ** np.arange(len(oos_idx)), index=oos_idx)
    rets = trades_df["ret"]
    gains, losses = rets[rets > 0].sum(), -rets[rets < 0].sum()
    daily = equity.pct_change().dropna() - RISK_FREE / 252
    n_trials = len(THRESHOLD_GRID)
    sr0 = np.sqrt(1 / len(daily)) * ((1 - 0.5772) * norm.ppf(1 - 1 / n_trials) +
                                    0.5772 * norm.ppf(1 - 1 / (n_trials * np.e))) if n_trials > 1 else 0.0
    metrics = {
        "strategy": {**perf_stats(equity), "trades": len(trades_df),
                     "win_rate": (rets > 0).mean(), "profit_factor": gains / losses if losses > 0 else np.inf,
                     "avg_trade_ret": rets.mean(), "median_trade_ret": rets.median(),
                     "avg_days_held": trades_df["days"].mean(),
                     "PSR(SR>0)": psr(daily), "DSR": psr(daily, sr0)},
        "buy_and_hold_EW": perf_stats(bh),
        "cash_only (T-bills)": perf_stats(cash),
    }
    metrics["strategy"]["P&L_from_trading_$"] = equity.iloc[-1] - cash.iloc[-1]
    metrics_df = pd.DataFrame(metrics)
    display(metrics_df)
    print("\nExit reasons:", trades_df["reason"].value_counts().to_dict())
    print("Calls vs puts:", trades_df["dir"].map({1: "call", -1: "put"}).value_counts().to_dict())
    display(trades_df.groupby("ticker")["ret"].agg(["count", "mean", "median", lambda s: (s > 0).mean()])
            .rename(columns={"<lambda_0>": "win_rate"}))

    # ---------------- Overfitting / honesty flags ----------------
    flags = []
    if len(trades_df) < 30:
        flags.append(f"Only {len(trades_df)} OOS trades: too few to separate skill from luck.")
    is_s = fold_df["IS_sharpe"].replace(-np.inf, np.nan).mean()
    oos_s = trade_sharpe(oos_trades)
    print(f"Per-trade Sharpe: in-sample (avg of folds) {is_s:.2f} vs pooled out-of-sample {oos_s:.2f}")
    if is_s > 0 and oos_s < 0.5 * is_s:
        flags.append(f"OOS per-trade Sharpe ({oos_s:.2f}) is less than half of in-sample ({is_s:.2f}): likely overfit.")
    if fold_df["thr"].nunique() > 1 and fold_df["thr"].diff().abs().gt(0).mean() > 0.5:
        flags.append("Chosen threshold changes in most folds: the parameter choice is unstable.")
    pm = np.array([p for p in placebo_means if np.isfinite(p)])
    if len(pm):
        pct = (pm < rets.mean()).mean() * 100
        print(f"\nPlacebo: strategy mean trade return {rets.mean():+.2%} beats {pct:.0f}% of "
              f"{len(pm)} random-direction runs (placebo mean {pm.mean():+.2%})")
        if pct < 90:
            flags.append(f"Beats only {pct:.0f}% of random-direction placebos: the trend signal isn't clearly adding value.")
    if metrics["strategy"].get("DSR", 0) < 0.95:
        flags.append(f"Deflated Sharpe = {metrics['strategy'].get('DSR', np.nan):.2f} (< 0.95): not statistically convincing.")
    if metrics["strategy"].get("sharpe", -9) < metrics["buy_and_hold_EW"].get("sharpe", 0):
        flags.append("Lower Sharpe than simply holding the universe.")
    if len(size_log) and (size_log["whole_contracts_affordable"] == 0).mean() > 0.5:
        flags.append(f"{(size_log['whole_contracts_affordable'] == 0).mean():.0%} of trades were unaffordable as whole "
                     f"contracts under your ${ACCOUNT_SIZE * MAX_RISK_PCT / 100:,.0f} risk limit. Results assume fractional sizing.")
    flags.append("Options were priced SYNTHETICALLY from an IV proxy (no skew, no earnings IV crush). Real results will differ.")
    print("\n⚠️  HONESTY FLAGS")
    for fl in flags:
        print(" •", fl)
else:
    metrics_df, bh, cash = pd.DataFrame(), pd.Series(dtype=float), pd.Series(dtype=float)
    flags.append("Zero out-of-sample trades: the EV filter rejected every signal, because the measured trend edge was "
                 "too small to beat spread costs. That's a real result, not an error. To see how the raw signal would "
                 "have done anyway, set bt_trade_all_signals: true (BT_TRADE_ALL_SIGNALS in Colab).")
    print("No OOS trades were generated. The model found no trades with positive EV after costs. That's a real result: "
          "the measured trend edge is too small for these costs. To test the raw signal anyway, set "
          "BT_TRADE_ALL_SIGNALS = True. Or try lower SCORE_THRESHOLDS or a lower ADX_TREND/R2_TREND.")

# ============================ Live signals ============================
# Re-estimate β and threshold on the most recent training window, using the same procedure as each fold
live_train_start = last_date - pd.DateOffset(years=WF_TRAIN_YEARS)
live_beta, _, live_beta_t = calibrate_beta(feats, live_train_start, last_date + pd.Timedelta(days=1))
_best = None
for thr in THRESHOLD_GRID:
    tr = simulate_all(thr, live_beta, live_train_start, last_date + pd.Timedelta(days=1))
    s = trade_sharpe(tr) if len(tr) >= MIN_TRAIN_TRADES else -np.inf
    if _best is None or s > _best[1]:
        _best = (thr, s)
LIVE_THR = _best[0] if np.isfinite(_best[1]) else THRESHOLD_GRID[len(THRESHOLD_GRID) // 2]
print(f"Live model: threshold={LIVE_THR}, β={live_beta:+.3f} (t≈{live_beta_t:+.2f})")

TODAY = pd.Timestamp(dt.date.today())

def fetch_chains(t):
    tk = yf.Ticker(t)
    try:
        exps = list(tk.options)
    except Exception as e:
        print(f"  {t}: no options list ({e})"); return pd.DataFrame()
    dtes = {e: (pd.Timestamp(e) - TODAY).days for e in exps}
    in_range = [e for e in exps if DTE_MIN <= dtes[e] <= DTE_MAX]
    if len(in_range) > 4:                                         # keep requests light
        in_range = [in_range[i] for i in np.linspace(0, len(in_range) - 1, 4).round().astype(int)]
    near = [e for e in exps if 7 <= dtes[e] <= 21][:1]
    far = sorted([e for e in exps if dtes[e] >= 60], key=lambda e: abs(dtes[e] - 90))[:1]
    frames = []
    for e in dict.fromkeys(near + in_range + far):
        try:
            oc = tk.option_chain(e)
            for cp, df in ((1, oc.calls), (-1, oc.puts)):
                df = df.copy(); df["cp"] = cp; df["expiry"] = e; df["dte"] = dtes[e]
                frames.append(df)
            time.sleep(0.3)
        except Exception as ex:
            print(f"  {t} {e}: chain failed ({ex})")
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

def enrich_chain(ch, S):
    ch = ch.copy()
    for c in ("bid", "ask", "lastPrice", "volume", "openInterest", "impliedVolatility"):
        ch[c] = pd.to_numeric(ch.get(c), errors="coerce")
    ch[["volume", "openInterest"]] = ch[["volume", "openInterest"]].fillna(0)
    live = (ch["bid"] > 0) & (ch["ask"] >= ch["bid"])
    ch["quote"] = np.where(live, "live", "stale")
    ch["mid"] = np.where(live, (ch["bid"] + ch["ask"]) / 2, ch["lastPrice"])
    ch["spread_pct"] = np.where(live, (ch["ask"] - ch["bid"]) / ch["mid"] * 100, np.nan)
    ch["T"] = np.maximum(ch["dte"], 0.5) / 365
    ch["iv_calc"] = [implied_vol(m, S, k, T, RISK_FREE, cp) for m, k, T, cp in
                     zip(ch["mid"], ch["strike"], ch["T"], ch["cp"])]
    ch["iv_used"] = ch["iv_calc"].fillna(ch["impliedVolatility"])
    g = bs_greeks(S, ch["strike"].values, ch["T"].values, RISK_FREE, ch["iv_used"].values, ch["cp"].values)
    for k, v in g.items():
        ch[k] = v
    return ch

def chain_stats(ch, S):
    out = {"skew25": np.nan, "atm_iv": np.nan, "term_ratio": np.nan, "pc_vol_ratio": np.nan,
           "unusual_n": 0, "unusual_top": ""}
    ok = ch[ch["iv_used"].between(0.01, 3)]
    if ok.empty:
        return out
    tgt = ok.iloc[(ok["dte"] - 30).abs().argsort()]["expiry"].iloc[0]
    e = ok[ok["expiry"] == tgt]
    puts, calls = e[e["cp"] == -1], e[e["cp"] == 1]
    if len(puts) and len(calls):
        p25 = puts.iloc[(puts["delta"] + 0.25).abs().argsort()].iloc[0]["iv_used"]
        c25 = calls.iloc[(calls["delta"] - 0.25).abs().argsort()].iloc[0]["iv_used"]
        out["skew25"] = (p25 - c25) * 100
    def atm(sub):
        sub = sub.iloc[(sub["strike"] - S).abs().argsort()].head(2)
        return sub["iv_used"].mean()
    out["atm_iv"] = atm(e)
    exps = sorted(ok["expiry"].unique(), key=lambda x: pd.Timestamp(x))
    if len(exps) >= 2:
        out["term_ratio"] = atm(ok[ok["expiry"] == exps[0]]) / atm(ok[ok["expiry"] == exps[-1]])
    cv, pv = ch.loc[ch["cp"] == 1, "volume"].sum(), ch.loc[ch["cp"] == -1, "volume"].sum()
    out["pc_vol_ratio"] = pv / cv if cv > 0 else np.nan
    un = ch[(ch["volume"] >= UNUSUAL_MIN_VOLUME) & (ch["volume"] >= UNUSUAL_VOL_OI * ch["openInterest"].clip(lower=1))]
    out["unusual_n"] = len(un)
    if len(un):
        top = un.sort_values("volume", ascending=False).iloc[0]
        out["unusual_top"] = f"{'C' if top['cp'] == 1 else 'P'} {top['strike']:g} {top['expiry']} vol={int(top['volume'])} OI={int(top['openInterest'])}"
    return out

rows, all_candidates = [], []
for t in TICKER_LIST:
    f = feats[t]; last = f.iloc[-1]; S = float(last["Close"])
    d = int(signal_series(f, LIVE_THR).iloc[-1])
    base = {"ticker": t, "date": f.index[-1].date(), "spot": S, "score": last["score"],
            "regime": "TRENDING" if last["trending"] else "RANGING", "adx": last["adx"], "r2": last["reg_r2"],
            "iv_rank_proxy": last["iv_rank"], "iv_pct_proxy": last["iv_pct"], "iv_minus_rv": last["iv_rv"],
            "vix_term": last["term"]}
    ch = fetch_chains(t)
    if ch.empty:
        rows.append({**base, "signal": "NO DATA", "reason": "no option chain"}); continue
    ch = enrich_chain(ch, S)
    base.update(chain_stats(ch, S))

    if d == 0:
        why = []
        if not last["trending"]: why.append("ranging regime")
        if abs(np.nan_to_num(last["score"])) < LIVE_THR: why.append(f"|score|<{LIVE_THR}")
        if last["iv_rank"] > IV_RANK_MAX: why.append(f"IV rank>{IV_RANK_MAX}")
        if AVOID_CALLS_IN_BACKWARDATION and last["term"] > 1 and last["score"] >= LIVE_THR: why.append("VIX backwardation")
        rows.append({**base, "signal": "NO TRADE", "reason": ", ".join(why) or "filters"}); continue

    c = ch[(ch["cp"] == d) & ch["dte"].between(DTE_MIN, DTE_MAX)
           & ch["delta"].abs().between(DELTA_MIN, DELTA_MAX) & ch["iv_used"].between(0.01, 3)
           & (ch["openInterest"] >= MIN_OPEN_INTEREST) & (ch["volume"] >= MIN_VOLUME)].copy()
    c = c[(c["quote"] == "live") & (c["spread_pct"] <= MAX_SPREAD_PCT)] if not ALLOW_STALE_QUOTES else \
        c[(c["quote"] == "stale") | (c["spread_pct"] <= MAX_SPREAD_PCT)]
    if c.empty:
        rows.append({**base, "signal": "CALL" if d == 1 else "PUT",
                     "reason": "no contract passed liquidity/delta/quote filters"}); continue

    sig_fc = float(last["ewma_vol"])
    mu = expected_logret(sig_fc, H, last["score"], live_beta)
    mu0 = expected_logret(sig_fc, H, 0.0, 0.0)                     # same model with NO directional edge

    def _leg(r, qty):
        live = r["quote"] == "live"
        hs = (r["ask"] - r["bid"]) / 2 / r["mid"] if live else None
        slip = min(SLIP * r["mid"], SLIP_CAP)
        buy = (r["ask"] + slip) if live else float(entry_fill(r["mid"]))     # what you pay
        sell = (r["bid"] - slip) if live else float(exit_fill(r["mid"]))     # what you receive
        return dict(K=r["strike"], cp=d, qty=qty, iv=r["iv_used"], hs=hs), (buy if qty > 0 else -sell)

    # short-leg pool for spreads: same side, further OTM, a bit looser on % spread (cheap options)
    shorts = ch[(ch["cp"] == d) & ch["dte"].between(DTE_MIN, DTE_MAX)
                & ch["delta"].abs().between(SHORT_DELTA_MIN, DELTA_MAX) & ch["iv_used"].between(0.01, 3)
                & (ch["openInterest"] >= MIN_OPEN_INTEREST)]
    shorts = shorts[(shorts["quote"] == "live") & (shorts["spread_pct"] <= 2 * MAX_SPREAD_PCT)] if not ALLOW_STALE_QUOTES else shorts
    longs = c.iloc[(c["delta"].abs() - TARGET_DELTA).abs().argsort()].groupby("expiry").head(10)
    evs = []
    for _, r in longs.iterrows():
        L, costL = _leg(r, +1)
        combos = [(None, 0.0)]
        if STRATEGY == "spread":
            sh = shorts[(shorts["expiry"] == r["expiry"]) & (d * (shorts["strike"] - r["strike"]) > 0)]
            sh = sh[sh["delta"].abs() < abs(r["delta"])]
            near = sh.iloc[(sh["strike"] - r["strike"]).abs().argsort()].head(5)           # narrow = cheap
            target = sh.iloc[(sh["delta"].abs() - SHORT_DELTA).abs().argsort()].head(3)   # near SHORT_DELTA
            sh = pd.concat([near, target])
            sh = sh[~sh.index.duplicated()]
            combos = [(s_, _leg(s_, -1)) for _, s_ in sh.iterrows()]
        for s_, sleg in combos:
            legs = [L] + ([sleg[0]] if s_ is not None else [])
            cost = costL + (sleg[1] if s_ is not None else 0.0)
            if s_ is not None:                                     # one combo order, not two separate fills
                cost = _combo(r["mid"] - s_["mid"], cost, 2)
            width = abs(s_["strike"] - r["strike"]) if s_ is not None else np.nan
            if cost <= 0.02 or (s_ is not None and cost >= width):
                continue                                           # bad/stale quotes
            e = evaluate_position(S, legs, r["T"], sig_fc, mu, cost)
            e0 = evaluate_position(S, legs, r["T"], sig_fc, mu0, cost)
            n = len(legs)
            g = {k: r[k] - (s_[k] if s_ is not None else 0.0) for k in ("delta", "gamma", "theta", "vega")}
            evs.append({**e, **g, "ev_no_edge": e0["ev"], "entry_cost": cost, "structure": "spread" if n > 1 else "single",
                        "contractSymbol": r["contractSymbol"], "expiry": r["expiry"], "dte": r["dte"], "T": r["T"],
                        "strike": r["strike"], "bid": r["bid"], "ask": r["ask"], "quote": r["quote"], "cp": d,
                        "spread_pct": r["spread_pct"], "volume": r["volume"], "openInterest": r["openInterest"],
                        "iv_used": r["iv_used"], "mid": r["mid"],
                        "short_contract": s_["contractSymbol"] if s_ is not None else None,
                        "short_strike": s_["strike"] if s_ is not None else np.nan,
                        "short_bid": s_["bid"] if s_ is not None else np.nan,
                        "short_ask": s_["ask"] if s_ is not None else np.nan,
                        "max_profit_contract": ((width - cost) * 100 - 2 * n * COMMISSION) if s_ is not None else np.nan,
                        "breakeven": r["strike"] + d * cost})
    if not evs:
        rows.append({**base, "signal": "CALL" if d == 1 else "PUT",
                     "reason": "no spread passed the filters (short leg liquidity/quotes)"}); continue
    c = pd.DataFrame(evs)
    risk_budget = ACCOUNT_SIZE * MAX_RISK_PCT / 100
    c["max_loss_contract"] = c["max_loss"] * 100
    c["ev_contract"] = c["ev"] * 100
    c["contracts"] = np.floor(np.minimum(risk_budget, KELLY_FRACTION * c["kelly"] * ACCOUNT_SIZE)
                              / c["max_loss_contract"]).astype(int)
    c["ticker"] = t
    all_candidates.append(c)
    affordable = c[(c["contracts"] >= 1) & (c["ev"] > 0)]       # prefer contracts that fit your risk budget
    positive = c[c["ev"] > 0]
    if len(affordable):
        best = affordable.sort_values("ev_pct", ascending=False).iloc[0]
    elif len(positive):                                         # nothing fits: show the cheapest positive-EV one
        best = positive.sort_values("max_loss").iloc[0]
    else:
        best = c.sort_values("ev_pct", ascending=False).iloc[0]
    note = ""
    vol_ratio = sig_fc / best["iv_used"]
    if best["ev"] > 0 and best["ev_no_edge"] > 0:
        note = "EV is positive even with no edge (vol forecast > IV). "
    if not 0.5 <= vol_ratio <= 1.5:
        note += f"⚠ forecast vol {sig_fc:.0%} vs IV {best['iv_used']:.0%}: big mismatch, check data/events. "
    if best["ev"] <= 0:
        note += "best contract still has negative model EV, so skip"
    elif best["contracts"] == 0:
        note += (f"cost ${best['max_loss_contract']:,.0f} > risk budget ${risk_budget:,.0f}"
                if best["max_loss_contract"] > risk_budget else "Kelly size too small for 1 contract")
    rows.append({**base, "signal": "CALL" if d == 1 else "PUT", "reason": note,
                 "structure": best["structure"], "short_contract": best["short_contract"],
                 "short_strike": best["short_strike"], "short_bid": best["short_bid"], "short_ask": best["short_ask"],
                 "net_cost": best["entry_cost"], "max_profit_per_contract": best["max_profit_contract"],
                 "breakeven": best["breakeven"],
                 "contract": best["contractSymbol"], "expiry": best["expiry"], "dte": best["dte"],
                 "strike": best["strike"], "bid": best["bid"], "ask": best["ask"], "quote": best["quote"],
                 "iv": best["iv_used"], "delta": best["delta"], "gamma": best["gamma"],
                 "theta": best["theta"], "vega": best["vega"],
                 "ev_per_contract": best["ev_contract"], "ev_no_edge_per_contract": best["ev_no_edge"] * 100,
                 "fc_vol": sig_fc, "max_loss_per_contract": best["max_loss_contract"],
                 "ev_pct_of_risk": best["ev_pct"], "prob_profit": best["pop"], "kelly_f": best["kelly"],
                 "contracts": best["contracts"]})

signals = pd.DataFrame(rows)
signals["rank_key"] = signals.get("ev_pct_of_risk", pd.Series(np.nan, index=signals.index)).fillna(-9)
signals = signals.sort_values(["rank_key", "score"], ascending=[False, False]).drop(columns="rank_key").reset_index(drop=True)
signals.index += 1
cols_first = ["ticker", "signal", "contract", "score", "ev_per_contract", "max_loss_per_contract",
              "prob_profit", "contracts", "delta", "gamma", "theta", "vega", "iv", "reason"]
signals = signals[[c for c in cols_first if c in signals] + [c for c in signals if c not in cols_first]]
print(f"\n📋 Ranked signals for {last_date.date()} (ranked by EV per $ of max loss)")
display(signals)


# ============================ Export for the website ============================
def _clean(o):
    if isinstance(o, dict):
        return {str(k): _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple, np.ndarray, pd.Series, pd.Index)):
        return [_clean(v) for v in list(o)]
    if isinstance(o, pd.Timestamp):
        return o.strftime("%Y-%m-%d")
    if isinstance(o, (dt.datetime, dt.date)):
        return o.isoformat()[:10]
    if isinstance(o, (bool, np.bool_)):
        return bool(o)
    if isinstance(o, (int, np.integer)):
        return int(o)
    if isinstance(o, (float, np.floating)):
        return None if not np.isfinite(o) else round(float(o), 4)
    return o

def _records(df, cols=None):
    if df is None or len(df) == 0:
        return []
    if cols:
        df = df[[c for c in cols if c in df.columns]]
    return _clean(df.reset_index(drop=True).to_dict(orient="records"))

def _atomic_write(path, obj):
    tmp = str(path) + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(obj, fh, separators=(",", ":"), allow_nan=False)
    os.replace(tmp, path)

generated = dt.datetime.now(dt.timezone.utc)
_metrics = globals().get("metrics", {})
_flags = globals().get("flags", [])

charts = {}
for t, f in feats.items():
    g = f[f.index >= f.index[-1] - pd.DateOffset(years=CHART_YEARS)]
    charts[t] = {"dates": g.index, **{k: g[c] for k, c in [
        ("open", "Open"), ("high", "High"), ("low", "Low"), ("close", "Close"),
        ("ema20", "ema20"), ("ema50", "ema50"), ("ema200", "ema200"), ("adx", "adx"),
        ("r2", "reg_r2"), ("score", "score"), ("iv_rank", "iv_rank")]},
        "trending": g["trending"].astype(int)}

eq = {}
if len(equity) > 20:
    eq = {"dates": equity.index, "strategy": equity.round(2), "buy_hold": bh.round(2), "cash": cash.round(2)}

cands = []
if all_candidates:
    cc = pd.concat(all_candidates)
    cc = cc.sort_values("ev_pct", ascending=False).groupby("ticker").head(8)
    cands = _records(cc, ["ticker", "structure", "contractSymbol", "short_contract", "short_strike", "max_profit_contract",
                          "breakeven", "entry_cost", "cp", "expiry", "dte", "strike", "bid", "ask", "quote",
                          "spread_pct", "volume", "openInterest", "iv_used", "delta", "theta", "vega",
                          "ev_contract", "ev_no_edge", "max_loss_contract", "ev_pct", "pop", "contracts"])

out = {
    "meta": {
        "generated_utc": generated.isoformat(timespec="minutes"),
        "data_through": last_date.strftime("%Y-%m-%d"),
        "demo": bool(os.environ.get("SIGNAL_DEMO")),
        "universe": TICKER_LIST,
        "live_threshold": LIVE_THR, "live_beta": live_beta, "live_beta_t": live_beta_t,
        "iv_source": {t: f.attrs["iv_source"] for t, f in feats.items()},
        "settings": {k: globals()[k] for k in [
            "ACCOUNT_SIZE", "MAX_RISK_PCT", "KELLY_FRACTION", "HOLD_MIN_DAYS", "HOLD_MAX_DAYS", "DTE_MIN",
            "DTE_MAX", "TARGET_DTE", "TARGET_DELTA", "STRATEGY", "SHORT_DELTA", "STOP_LOSS_PCT", "TAKE_PROFIT_PCT", "ADX_TREND",
            "R2_TREND", "IV_RANK_MAX", "DRIFT_SHRINK", "BT_SPREAD_PCT", "COMMISSION", "WF_TRAIN_YEARS",
            "WF_TEST_YEARS", "COMBO_FILL", "BT_TRADE_ALL_SIGNALS"]},
    },
    "signals": _records(signals),
    "candidates": cands,
    "backtest": {
        "metrics": _metrics,
        "flags": _flags,
        "folds": _records(fold_df),
        "placebo": {"strategy_mean": trades_df["ret"].mean() if len(trades_df) else None,
                    "placebo_means": [p for p in placebo_means if np.isfinite(p)]},
        "equity": eq,
        "trades": _records(trades_df, ["ticker", "dir", "structure", "signal_date", "entry_date", "exit_date", "K", "K2", "S_entry",
                                       "entry_cost", "exit_value", "ret", "pnl_per_contract", "days", "reason",
                                       "score"]),
    },
    "charts": charts,
}
out = _clean(out)
_atomic_write(DATA_DIR / "latest.json", out)

# Rolling history of daily signals (one entry per data date, newest last)
hist_path = DATA_DIR / "history.json"
try:
    history = json.load(open(hist_path))
except Exception:
    history = []
history = [h for h in history if h.get("date") != out["meta"]["data_through"]]
history.append({"date": out["meta"]["data_through"], "generated_utc": out["meta"]["generated_utc"],
                "demo": out["meta"]["demo"],
                "signals": [{k: r.get(k) for k in ("ticker", "signal", "structure", "contract", "short_strike", "net_cost",
                                                    "spot", "score", "strike",
                                                    "expiry", "ask", "ev_per_contract", "prob_profit",
                                                    "contracts", "reason")} for r in out["signals"]]})
_atomic_write(hist_path, history[-int(HISTORY_RUNS):])
print(f"✓ Wrote {DATA_DIR / 'latest.json'} ({os.path.getsize(DATA_DIR / 'latest.json') / 1e3:,.0f} KB) and history.json")
