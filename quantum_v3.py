"""Layer 2 — Quantum Engine v3 (Black-Scholes Greeks, IV-Crush, Chop Regime & Conviction).

Pure Python stdlib. Upgradeable independently without touching Layer 1 (`sahi_core.py` / `server.py`).
"""

from __future__ import annotations

import math
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Deque, Dict, List, Optional

IST = timezone(timedelta(hours=5, minutes=30))
RISK_FREE_RATE = 0.068
SQRT_2PI = math.sqrt(2.0 * math.pi)
INV_SQRT_2 = 1.0 / math.sqrt(2.0)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x * INV_SQRT_2))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / SQRT_2PI


def estimate_time_to_expiry_years(expiry_str: str, now_dt: Optional[datetime] = None) -> float:
    cur = now_dt or datetime.now(IST)
    if cur.tzinfo is not None:
        cur = cur.astimezone(IST).replace(tzinfo=None)
    exp_dt = None
    raw = str(expiry_str or "").strip()
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y"):
        try:
            exp_dt = datetime.strptime(raw[:11], fmt).replace(hour=15, minute=30, second=0)
            break
        except Exception:
            continue
    if exp_dt is None:
        return 1.5 / 252.0
    rem_sec = (exp_dt - cur).total_seconds()
    min_sec = 12.0 * 60.0
    if rem_sec < min_sec:
        rem_sec = min_sec
    if rem_sec <= 24.0 * 3600.0:
        return max(min_sec / (252.0 * 6.25 * 3600.0), rem_sec / (252.0 * 6.25 * 3600.0))
    return max(0.001, rem_sec / (365.0 * 86400.0))


def bs_price(
    spot: float, strike: float, t_years: float, sigma: float, opt_type: str, r: float = RISK_FREE_RATE
) -> float:
    if spot <= 0 or strike <= 0 or t_years <= 0 or sigma <= 0:
        return max(0.0, (spot - strike) if opt_type == "CE" else (strike - spot))
    st = math.sqrt(t_years)
    d1 = (math.log(spot / strike) + (r + 0.5 * sigma * sigma) * t_years) / (sigma * st)
    d2 = d1 - sigma * st
    disc = math.exp(-r * t_years)
    if opt_type == "CE":
        return max(0.0, spot * _norm_cdf(d1) - strike * disc * _norm_cdf(d2))
    return max(0.0, strike * disc * _norm_cdf(-d2) - spot * _norm_cdf(-d1))


def solve_iv_bs(
    market_ltp: float,
    spot: float,
    strike: float,
    t_years: float,
    opt_type: str,
    r: float = RISK_FREE_RATE,
) -> Optional[float]:
    if market_ltp <= 0.1 or spot <= 0 or strike <= 0 or t_years <= 0:
        return None
    disc = math.exp(-r * t_years)
    intrinsic = max(0.0, spot - strike * disc) if opt_type == "CE" else max(0.0, strike * disc - spot)
    if market_ltp <= intrinsic + 0.05:
        return 0.02
    sigma = 0.18
    st = math.sqrt(t_years)
    for _ in range(18):
        p = bs_price(spot, strike, t_years, sigma, opt_type, r)
        diff = p - market_ltp
        if abs(diff) < 0.02:
            return max(0.02, min(2.50, sigma))
        d1 = (math.log(spot / strike) + (r + 0.5 * sigma * sigma) * t_years) / (sigma * st)
        vega = spot * _norm_pdf(d1) * st
        if vega < 1e-6:
            break
        step = diff / vega
        sigma = max(0.02, min(2.50, sigma - max(-0.5, min(0.5, step))))
    lo, hi = 0.02, 2.50
    p_lo = bs_price(spot, strike, t_years, lo, opt_type, r)
    p_hi = bs_price(spot, strike, t_years, hi, opt_type, r)
    if market_ltp < p_lo or market_ltp > p_hi:
        return None
    for _ in range(30):
        mid = 0.5 * (lo + hi)
        pm = bs_price(spot, strike, t_years, mid, opt_type, r)
        if abs(pm - market_ltp) < 0.03:
            return mid
        if pm < market_ltp:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def option_greeks(
    spot: float,
    strike: float,
    t_years: float,
    market_ltp: float,
    opt_type: str,
    fallback_iv: float = 0.14,
    r: float = RISK_FREE_RATE,
) -> Dict[str, Any]:
    ot = "CE" if str(opt_type).upper().startswith("C") else "PE"
    iv = solve_iv_bs(market_ltp, spot, strike, t_years, ot, r)
    iv_solved = iv is not None
    sigma = float(iv if iv is not None else max(0.05, min(1.50, fallback_iv)))
    st = math.sqrt(max(1e-7, t_years))
    d1 = (math.log(max(1e-6, spot / max(1e-6, strike))) + (r + 0.5 * sigma * sigma) * t_years) / (sigma * st)
    d2 = d1 - sigma * st
    pdf1 = _norm_pdf(d1)
    disc = math.exp(-r * t_years)

    delta = _norm_cdf(d1) if ot == "CE" else (_norm_cdf(d1) - 1.0)
    gamma = pdf1 / max(1e-6, spot * sigma * st)
    theta_yr = -(spot * pdf1 * sigma) / (2.0 * st)
    if ot == "CE":
        theta_yr -= r * strike * disc * _norm_cdf(d2)
    else:
        theta_yr += r * strike * disc * _norm_cdf(-d2)
    theta_day = theta_yr / 252.0
    theta_hr = theta_day / 6.25
    vega_1pct = (spot * pdf1 * st) / 100.0
    gt_ratio = abs(gamma * 10000.0) / max(0.25, abs(theta_hr)) if theta_hr != 0 else 0.0

    return {
        "iv_pct": round(sigma * 100.0, 2),
        "iv_solved": iv_solved,
        "delta": round(delta, 3),
        "gamma": round(gamma, 6),
        "theta_day": round(theta_day, 2),
        "theta_hr": round(theta_hr, 2),
        "vega_1pct": round(vega_1pct, 2),
        "gt_ratio": round(gt_ratio, 2),
    }


class IvRegimeTracker:
    """Tracks rolling ATM straddle price & IV to detect IV_CRUSH vs IV_EXPANDING."""

    def __init__(self, maxlen: int = 120) -> None:
        self._samples: Dict[str, Deque[Dict[str, float]]] = {}
        self._maxlen = maxlen

    def record(
        self, symbol: str, ts_epoch: float, spot: float, straddle_ltp: float, atm_iv_pct: float
    ) -> Dict[str, Any]:
        sym = "SENSEX" if "SENSEX" in str(symbol).upper() else "NIFTY"
        buf = self._samples.setdefault(sym, deque(maxlen=self._maxlen))
        if straddle_ltp > 0 and spot > 0:
            if not buf or (ts_epoch - buf[-1]["ts"]) >= 12.0:
                buf.append(
                    {
                        "ts": float(ts_epoch),
                        "spot": float(spot),
                        "straddle": float(straddle_ltp),
                        "iv": float(atm_iv_pct),
                    }
                )
        if len(buf) < 4:
            return {
                "iv_state": "IV_NEUTRAL",
                "iv_chg_pct_pts": 0.0,
                "straddle_chg_pct": 0.0,
                "straddle_open": round(straddle_ltp, 2),
                "samples": len(buf),
            }

        cur = buf[-1]
        ref_iv = sum(x["iv"] for x in list(buf)[:4]) / 4.0
        ref_strad = sum(x["straddle"] for x in list(buf)[:4]) / 4.0
        iv_chg = round(cur["iv"] - ref_iv, 2)
        strad_chg_pct = round(((cur["straddle"] - ref_strad) / max(1.0, ref_strad)) * 100.0, 2)

        if iv_chg <= -0.65 or strad_chg_pct <= -4.5:
            iv_state = "IV_CRUSH"
        elif iv_chg >= 0.65 or strad_chg_pct >= 4.0:
            iv_state = "IV_EXPANDING"
        else:
            iv_state = "IV_NEUTRAL"

        return {
            "iv_state": iv_state,
            "iv_chg_pct_pts": iv_chg,
            "straddle_chg_pct": strad_chg_pct,
            "straddle_open": round(ref_strad, 2),
            "samples": len(buf),
        }


def detect_market_regime(
    symbol: str, spot_history: List[dict], implied_iv_pct: float = 13.5, vwap_now: float = 0.0
) -> Dict[str, Any]:
    sym = "SENSEX" if "SENSEX" in str(symbol).upper() else "NIFTY"
    is_sx = sym == "SENSEX"
    hist = list(spot_history or [])
    if len(hist) < 6:
        return {
            "regime": "WARMUP",
            "efficiency_ratio": 0.0,
            "vwap_crosses": 0,
            "realized_vol_pct": 0.0,
            "rv_iv_ratio": 0.0,
            "coil_score": 0,
            "range_recent": 0.0,
            "trend_dir": "FLAT",
            "is_chop": False,
        }

    window = hist[-30:]
    spots = [float(x.get("spot") or 0.0) for x in window if float(x.get("spot") or 0.0) > 0]
    vwaps = [float(x.get("vwap") or vwap_now or 0.0) for x in window if float(x.get("spot") or 0.0) > 0]
    if len(spots) < 6:
        return {
            "regime": "WARMUP",
            "efficiency_ratio": 0.0,
            "vwap_crosses": 0,
            "realized_vol_pct": 0.0,
            "rv_iv_ratio": 0.0,
            "coil_score": 0,
            "range_recent": 0.0,
            "trend_dir": "FLAT",
            "is_chop": False,
        }

    er_slice = spots[-12:]
    net_move = abs(er_slice[-1] - er_slice[0])
    path_len = sum(abs(er_slice[i] - er_slice[i - 1]) for i in range(1, len(er_slice)))
    er = round(net_move / path_len, 3) if path_len > 1e-6 else 0.0
    diff_er = er_slice[-1] - er_slice[0]
    thresh_er = 15.0 if is_sx else 5.0
    trend_dir = "BULL" if diff_er > thresh_er else ("BEAR" if diff_er < -thresh_er else "FLAT")

    cross_buf = 10.0 if is_sx else 3.0
    sides: List[int] = []
    for sp, vw in zip(spots, vwaps):
        if vw <= 0:
            continue
        if sp > vw + cross_buf:
            sides.append(1)
        elif sp < vw - cross_buf:
            sides.append(-1)
    vwap_crosses = sum(1 for i in range(1, len(sides)) if sides[i] != sides[i - 1])

    ts_list = [float(x.get("ts") or 0.0) for x in window if float(x.get("spot") or 0.0) > 0]
    span_sec = (ts_list[-1] - ts_list[0]) if (len(ts_list) >= 2 and ts_list[-1] > ts_list[0]) else (len(spots) * 20.0)
    rets = [math.log(spots[i] / spots[i - 1]) for i in range(1, len(spots)) if spots[i] > 0 and spots[i - 1] > 0]
    if len(rets) >= 4 and span_sec > 5.0:
        avg_dt = max(1.0, span_sec / len(rets))
        mu = sum(rets) / len(rets)
        var_r = sum((x - mu) ** 2 for x in rets) / max(1, len(rets) - 1)
        ann_factor = (252.0 * 6.25 * 3600.0) / avg_dt
        rv_pct = round(math.sqrt(max(0.0, var_r) * ann_factor) * 100.0, 2)
    else:
        rv_pct = 0.0
    iv_ref = max(5.0, float(implied_iv_pct or 14.0))
    rv_iv = round(rv_pct / iv_ref, 2) if rv_pct > 0 else 0.0

    rng_recent = max(spots[-10:]) - min(spots[-10:])
    all_spots = [float(x.get("spot") or 0.0) for x in hist[-120:] if float(x.get("spot") or 0.0) > 0]
    rng_sess = max(all_spots) - min(all_spots) if all_spots else rng_recent
    base_tight = 120.0 if is_sx else 38.0
    if rng_sess > base_tight:
        ratio_c = rng_recent / max(1.0, rng_sess)
        coil_score = int(max(0, min(100, round((1.0 - ratio_c) * 125.0))))
    else:
        coil_score = int(max(0, min(100, round((1.0 - rng_recent / max(1.0, base_tight * 1.4)) * 100.0))))

    min_trend_rng = 85.0 if is_sx else 28.0
    vwap_dist = abs(spots[-1] - vwap_now) if vwap_now > 0 else 0.0
    away_from_vwap = vwap_dist >= (50.0 if is_sx else 15.0)

    if vwap_crosses >= 4 or (
        len(spots) >= 12
        and path_len > 1e-6
        and er < 0.25
        and rng_recent < (160.0 if is_sx else 50.0)
        and not away_from_vwap
    ):
        regime = "CHOP_RANGE"
        is_chop = True
    elif coil_score >= 65 and rng_recent <= (150.0 if is_sx else 45.0):
        regime = "GAMMA_COIL"
        is_chop = False
    elif (er >= 0.45 and rng_recent >= min_trend_rng and vwap_crosses <= 2) or (away_from_vwap and vwap_crosses <= 1):
        regime = "TREND_CLEAN"
        is_chop = False
    elif vwap_now > 0 and abs(spots[-1] - vwap_now) >= (spots[-1] * 0.0085):
        regime = "EXHAUSTION"
        is_chop = False
    else:
        regime = "MIXED_TRANSITION"
        is_chop = er < 0.30

    return {
        "regime": regime,
        "efficiency_ratio": er,
        "vwap_crosses": vwap_crosses,
        "realized_vol_pct": rv_pct,
        "rv_iv_ratio": rv_iv,
        "coil_score": coil_score,
        "range_recent": round(rng_recent, 1),
        "trend_dir": trend_dir,
        "is_chop": is_chop,
    }


def analyze_oi_structure(symbol: str, chain: Optional[dict], spot: float, vix_pct: float = 13.5) -> Dict[str, Any]:
    ch = chain or {}
    strikes = ch.get("strikes") or []
    if not strikes or spot <= 0:
        return {
            "oi_data_quality": "UNAVAILABLE",
            "call_wall": 0,
            "put_wall": 0,
            "pcr": 0.0,
            "oi_bias": "NEUTRAL",
            "ce_oi_chg_sum": 0,
            "pe_oi_chg_sum": 0,
            "wall_dist_up": 0.0,
            "wall_dist_dn": 0.0,
            "pin_risk": False,
        }
    cw = int(ch.get("maxCallOiStrike") or 0)
    pw = int(ch.get("maxPutOiStrike") or 0)
    pcr = float(ch.get("pcr") or 0.0)
    ce_chgs = [int(r.get("callOiChg") or 0) for r in strikes]
    pe_chgs = [int(r.get("putOiChg") or 0) for r in strikes]
    ce_sum = sum(ce_chgs)
    pe_sum = sum(pe_chgs)
    has_live_chg = any(x != 0 for x in ce_chgs) or any(x != 0 for x in pe_chgs)
    quality = "LIVE_CHG" if has_live_chg else "STATIC_OI"

    if has_live_chg and (pe_sum > ce_sum * 1.15 or ce_sum < -5000):
        oi_bias = "BULL"
    elif has_live_chg and (ce_sum > pe_sum * 1.15 or pe_sum < -5000):
        oi_bias = "BEAR"
    elif pcr >= 1.10:
        oi_bias = "BULL"
    elif 0 < pcr <= 0.85:
        oi_bias = "BEAR"
    else:
        oi_bias = "NEUTRAL"

    exp_1d = max(100.0 if "SENSEX" in symbol.upper() else 35.0, spot * (max(8.0, vix_pct) / 100.0) / math.sqrt(252.0))
    dist_up = round(cw - spot, 1) if cw > spot else 0.0
    dist_dn = round(spot - pw, 1) if (0 < pw < spot) else 0.0
    pin_band = exp_1d * 0.14
    pin_risk = bool(cw > 0 and pw > 0 and abs(cw - pw) <= (exp_1d * 0.55) and abs(spot - (cw + pw) / 2.0) <= pin_band)

    return {
        "oi_data_quality": quality,
        "call_wall": cw,
        "put_wall": pw,
        "pcr": round(pcr, 2),
        "oi_bias": oi_bias,
        "ce_oi_chg_sum": ce_sum,
        "pe_oi_chg_sum": pe_sum,
        "wall_dist_up": dist_up,
        "wall_dist_dn": dist_dn,
        "pin_risk": pin_risk,
    }


SHIELD_FILTER_KEYS = (
    "climax_overextended",
    "chop_zone",
    "traffic_wall",
    "cvd_zone_warn",
    "q3_iv_crush",
    "q3_skew_filter",
    "anti_chase",
    "midday_strict",
    "open_noise",
    "gap_open_shield",
)

SHIELD_FILTER_LABELS = {
    "climax_overextended": "CLIMAX_OVEREXTENDED",
    "chop_zone": "CHOP_ZONE",
    "traffic_wall": "TRAFFIC_WALL",
    "cvd_zone_warn": "CVD Zone Warn",
    "q3_iv_crush": "Q3 IV_CRUSH",
    "q3_skew_filter": "Q3 Skew Filter",
    "anti_chase": "Anti-Chase |Z|>1.40",
    "midday_strict": "Midday Strict",
    "open_noise": "Open Noise/Fakeout",
    "gap_open_shield": "Gap-Open Shield",
}


def evaluate_index_quantum(
    symbol: str,
    chain: Optional[dict],
    spot_history: List[dict],
    vix_shield: bool = False,
    iv_tracker: Optional[IvRegimeTracker] = None,
    now_dt: Optional[datetime] = None,
    shield_filters: Optional[Dict[str, bool]] = None,
    synthetic_lead: bool = False,
    oi_velocity: bool = False,
) -> Dict[str, Any]:
    """Evaluate Quantum v3 card metrics, triggers, zones, conviction, and VIX>14 Shield flags."""
    sym = "SENSEX" if "SENSEX" in str(symbol).upper() else "NIFTY"
    is_sx = sym == "SENSEX"
    ch = chain or {}
    spot = float(ch.get("spotLtp") or (spot_history[-1].get("spot") if spot_history else 0.0) or 0.0)
    step = 100 if is_sx else 50
    strikes = ch.get("strikes") or []
    cur_dt = now_dt or datetime.now(IST)
    if cur_dt.tzinfo is not None:
        cur_dt = cur_dt.astimezone(IST).replace(tzinfo=None)

    # Session VWAP proxy from rolling spot ticks
    recent_spots = [float(x.get("spot") or 0.0) for x in (spot_history or [])[-60:] if float(x.get("spot") or 0.0) > 0]
    vwap_now = round(sum(recent_spots) / len(recent_spots), 2) if recent_spots else spot

    # Z-score of spot vs rolling mean
    z_score = 0.0
    if len(recent_spots) >= 6:
        mu = sum(recent_spots) / len(recent_spots)
        var = sum((x - mu) ** 2 for x in recent_spots) / max(1, len(recent_spots) - 1)
        sd = math.sqrt(max(1e-6, var))
        z_score = round((spot - mu) / sd, 2) if sd > 0.5 else 0.0

    # Supply & Demand Zones (from OI walls + recent swing highs/lows)
    cw = int(ch.get("maxCallOiStrike") or 0)
    pw = int(ch.get("maxPutOiStrike") or 0)
    sw_hi = max(recent_spots) if recent_spots else spot
    sw_lo = min(recent_spots) if recent_spots else spot

    sup_base = float(cw) if cw > spot else max(sw_hi, spot + step)
    dem_base = float(pw) if (0 < pw < spot) else min(sw_lo, spot - step)
    zone_w = 60.0 if is_sx else 20.0
    supply_zone = {"low": round(sup_base - zone_w * 0.5, 1), "high": round(sup_base + zone_w * 0.5, 1)}
    demand_zone = {"low": round(dem_base - zone_w * 0.5, 1), "high": round(dem_base + zone_w * 0.5, 1)}

    # CE / PE Buy Triggers (Breakout levels above VWAP/recent micro-high or below VWAP/micro-low)
    trig_buf = 35.0 if is_sx else 12.0
    ce_trigger = round(max(vwap_now, spot) + trig_buf, 1) if spot > 0 else 0.0
    pe_trigger = round(min(vwap_now, spot) - trig_buf, 1) if spot > 0 else 0.0

    # Greeks & ATM Straddle
    t_years = estimate_time_to_expiry_years(str(ch.get("expiry") or ""), now_dt=cur_dt)
    atm_strike = int(round(spot / step) * step) if spot > 0 else 0
    atm_row = next((r for r in strikes if int(r.get("strike") or 0) == atm_strike), None) if atm_strike else None
    ce_ltp = float(atm_row.get("callLtp") or 0.0) if atm_row else 0.0
    pe_ltp = float(atm_row.get("putLtp") or 0.0) if atm_row else 0.0
    atm_straddle = round(ce_ltp + pe_ltp, 2) if (ce_ltp > 0 and pe_ltp > 0) else 0.0

    ce_g = option_greeks(spot, atm_strike, t_years, ce_ltp, "CE") if (spot > 0 and ce_ltp > 0) else {}
    pe_g = option_greeks(spot, atm_strike, t_years, pe_ltp, "PE") if (spot > 0 and pe_ltp > 0) else {}
    iv_vals = [float(g["iv_pct"]) for g in (ce_g, pe_g) if g.get("iv_solved")]
    atm_iv_pct = round(sum(iv_vals) / len(iv_vals), 2) if iv_vals else 13.5

    if iv_tracker is not None:
        iv_info = iv_tracker.record(sym, cur_dt.timestamp(), spot, atm_straddle, atm_iv_pct)
    else:
        iv_info = {"iv_state": "IV_NEUTRAL", "iv_chg_pct_pts": 0.0, "straddle_chg_pct": 0.0, "samples": 1}

    reg = detect_market_regime(sym, spot_history, implied_iv_pct=atm_iv_pct, vwap_now=vwap_now)
    oi = analyze_oi_structure(sym, ch, spot, vix_pct=atm_iv_pct)

    # Pro Alpha 1: Synthetic Futures Lead (Strike + CE - PE vs Spot)
    synth_spot = round(atm_strike + ce_ltp - pe_ltp, 2) if (atm_strike > 0 and ce_ltp > 0 and pe_ltp > 0) else spot
    synth_basis = round(synth_spot - spot, 2) if spot > 0 else 0.0
    synth_thresh = 10.0 if is_sx else 4.0
    synth_dir = "CE" if synth_basis >= synth_thresh else ("PE" if synth_basis <= -synth_thresh else "FLAT")

    # Pro Alpha 2: OI Short-Covering Velocity at ATM +- 1 strikes
    near_rows = [r for r in strikes if abs(int(r.get("strike") or 0) - atm_strike) <= step] if atm_strike else []
    ce_oi_vel = sum(int(r.get("callOiChg") or 0) for r in near_rows)
    pe_oi_vel = sum(int(r.get("putOiChg") or 0) for r in near_rows)
    if ce_oi_vel < -2000 and pe_oi_vel >= 0:
        oi_vel_dir = "CE"
    elif pe_oi_vel < -2000 and ce_oi_vel >= 0:
        oi_vel_dir = "PE"
    else:
        oi_vel_dir = "FLAT"

    # Direction & Base Momentum Score
    if spot > vwap_now + (15.0 if is_sx else 5.0) or reg["trend_dir"] == "BULL":
        direction = "CE"
        v2_dir = "BULL"
    elif spot < vwap_now - (15.0 if is_sx else 5.0) or reg["trend_dir"] == "BEAR":
        direction = "PE"
        v2_dir = "BEAR"
    else:
        direction = "WAIT"
        v2_dir = "BULL" if oi["oi_bias"] == "BULL" else ("BEAR" if oi["oi_bias"] == "BEAR" else "BULL")

    if synthetic_lead and direction == "WAIT" and synth_dir in ("CE", "PE"):
        direction = synth_dir
        v2_dir = "BULL" if synth_dir == "CE" else "BEAR"
    if oi_velocity and direction == "WAIT" and oi_vel_dir in ("CE", "PE"):
        direction = oi_vel_dir
        v2_dir = "BULL" if oi_vel_dir == "CE" else "BEAR"

    # Compute Conviction (0-100)
    mom_pts = 48 if direction != "WAIT" else 28
    if abs(z_score) >= 0.7:
        mom_pts += 12
    regime_pts = {
        "TREND_CLEAN": 22,
        "GAMMA_COIL": 18,
        "MIXED_TRANSITION": 8,
        "EXHAUSTION": -6,
        "CHOP_RANGE": -18 if vix_shield else -4,
        "WARMUP": 0,
    }.get(reg["regime"], 0)
    oi_pts = 10 if oi["oi_bias"] == v2_dir else 0
    iv_pts = 8 if iv_info["iv_state"] == "IV_EXPANDING" else ((-16 if vix_shield else -4) if iv_info["iv_state"] == "IV_CRUSH" else 0)
    alpha_pts = 0
    if synthetic_lead and synth_dir == direction:
        alpha_pts += 8
    if oi_velocity and oi_vel_dir == direction:
        alpha_pts += 10
    conviction = int(max(0, min(100, mom_pts + regime_pts + oi_pts + iv_pts + alpha_pts)))

    # 10 VIX>14 Shield Safeguards
    hhmm = cur_dt.strftime("%H:%M")
    ce_iv = float(ce_g.get("iv_pct") or atm_iv_pct)
    pe_iv = float(pe_g.get("iv_pct") or atm_iv_pct)
    skew_diff = abs(ce_iv - pe_iv)

    raw_checks = {
        "climax_overextended": abs(z_score) >= 2.2,
        "chop_zone": reg["regime"] == "CHOP_RANGE",
        "traffic_wall": bool(
            (direction == "CE" and 0 < oi["wall_dist_up"] < (80.0 if is_sx else 25.0))
            or (direction == "PE" and 0 < oi["wall_dist_dn"] < (80.0 if is_sx else 25.0))
        ),
        "cvd_zone_warn": bool(
            (direction == "CE" and supply_zone["low"] <= spot <= supply_zone["high"])
            or (direction == "PE" and demand_zone["low"] <= spot <= demand_zone["high"])
        ),
        "q3_iv_crush": iv_info["iv_state"] == "IV_CRUSH",
        "q3_skew_filter": skew_diff >= 4.5,
        "anti_chase": abs(z_score) > 1.40,
        "midday_strict": "11:45" <= hhmm <= "13:15" and conviction < 76,
        "open_noise": "09:15" <= hhmm <= "09:30",
        "gap_open_shield": "09:15" <= hhmm <= "09:40" and abs(z_score) >= 1.5,
    }

    if shield_filters is not None:
        enabled_map = {k: bool(shield_filters.get(k, False)) for k in SHIELD_FILTER_KEYS}
    else:
        enabled_map = {k: bool(vix_shield) for k in SHIELD_FILTER_KEYS}

    active_blocks = [SHIELD_FILTER_LABELS[k] for k, hit in raw_checks.items() if hit and enabled_map.get(k)]
    bypassed_blocks = [SHIELD_FILTER_LABELS[k] for k, hit in raw_checks.items() if hit and not enabled_map.get(k)]
    triggered_filters = [k for k, hit in raw_checks.items() if hit]

    if active_blocks:
        verdict = f"SHIELD_BLOCK ({active_blocks[0]})"
    elif conviction >= 68 and direction in ("CE", "PE"):
        verdict = f"QUANTUM_BUY_{direction}"
    else:
        verdict = "SCANNING"

    return {
        "symbol": sym,
        "spot": round(spot, 2),
        "vwap": round(vwap_now, 2),
        "ce_trigger": ce_trigger,
        "pe_trigger": pe_trigger,
        "supply_zone": supply_zone,
        "demand_zone": demand_zone,
        "conviction": conviction,
        "direction": direction,
        "verdict": verdict,
        "z_score": z_score,
        "pcr": round(float(ch.get("pcr") or 0.0), 2),
        "max_pain": int(ch.get("maxPain") or 0),
        "regime": reg["regime"],
        "coil_score": reg["coil_score"],
        "iv_state": iv_info["iv_state"],
        "atm_iv_pct": atm_iv_pct,
        "atm_straddle": atm_straddle,
        "oi_bias": oi["oi_bias"],
        "active_blocks": active_blocks,
        "bypassed_blocks": bypassed_blocks,
        "triggered_filters": triggered_filters,
        "synth_basis": synth_basis,
        "synth_dir": synth_dir,
        "oi_vel_dir": oi_vel_dir,
        "vix_shield": bool(vix_shield),
    }
