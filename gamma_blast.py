"""Layer 2 — Gamma Blast Engine (Squeeze Breakout, ±12-Step Strike Picker, Rocket Trail).

Pure Python stdlib. Upgradeable independently without touching Layer 1 (`sahi_core.py` / `server.py`).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple


MIN_STRIKE_LTP = 2.00
MAX_SCAN_STEPS = 12


def select_strike(
    symbol: str,
    chain: Dict[str, Any],
    opt_type: str,
    available_equity_fno: float,
    lot_mode: str = "1",
    strike_mode: str = "OTM",
    lot_size: Optional[int] = None,
    greeks_picker: bool = False,
) -> Optional[Dict[str, Any]]:
    """Select an option strike across ±12 steps (min LTP ₹2.00) matching ITM/ATM/OTM & Sahi Real Balance."""
    sym = "SENSEX" if "SENSEX" in str(symbol).upper() else "NIFTY"
    strikes = (chain or {}).get("strikes") or []
    spot = float((chain or {}).get("spotLtp") or 0.0)
    if not strikes or spot <= 0:
        return None

    step = 100 if sym == "SENSEX" else 50
    lsize = int(lot_size or (20 if sym == "SENSEX" else 75))
    ot = "CE" if str(opt_type).upper().startswith("C") else "PE"
    ltp_key = "callLtp" if ot == "CE" else "putLtp"
    id_key = "callInstrumentId" if ot == "CE" else "putInstrumentId"
    oi_chg_key = "callOiChg" if ot == "CE" else "putOiChg"

    smode = str(strike_mode or "OTM").upper()
    if smode not in ("ITM", "ATM", "OTM"):
        smode = "OTM"

    lmode = str(lot_mode or "1").upper()
    avail = max(0.0, float(available_equity_fno or 0.0))

    t_years = 0.006
    if greeks_picker:
        import quantum_v3
        t_years = quantum_v3.estimate_time_to_expiry_years(str((chain or {}).get("expiry") or ""))

    candidates: List[Tuple[float, Dict[str, Any]]] = []
    for row in strikes:
        st = int(row.get("strike") or 0)
        ltp = float(row.get(ltp_key) or 0.0)
        iid = row.get(id_key)
        if st <= 0 or not iid or ltp < MIN_STRIKE_LTP:
            continue

        # Signed steps from spot: positive = OTM, negative = ITM
        signed_steps = ((st - spot) / step) if ot == "CE" else ((spot - st) / step)
        if abs(signed_steps) > MAX_SCAN_STEPS:
            continue

        # Filter by ITM / ATM / OTM preference
        if smode == "ITM" and signed_steps > 0.3:
            continue
        if smode == "ATM" and abs(signed_steps) > 1.3:
            continue
        if smode == "OTM" and signed_steps < -0.3:
            continue

        # Determine lots
        if lmode in ("1", "2", "3", "4", "5"):
            req_lots = int(lmode)
        else:
            # AUTO = As per Capital (95% of real Sahi balance)
            req_lots = int((avail * 0.95) // (ltp * lsize)) if avail > 0 else 0

        if req_lots < 1:
            continue

        cost = ltp * lsize * req_lots
        if avail > 0 and cost > avail * 0.99:
            continue

        # Score candidate: Greeks efficiency when greeks_picker=True, else ideal moneyness
        oi_bonus = 12.0 if int(row.get(oi_chg_key) or 0) < 0 else 0.0
        if greeks_picker:
            import quantum_v3
            g = quantum_v3.option_greeks(spot, st, t_years, ltp, ot)
            eff = abs(float(g.get("delta") or 0.0)) * float(g.get("gt_ratio") or 0.0) * 25.0
            score = eff + oi_bonus - abs(signed_steps) * 2.0
        else:
            if smode == "ATM":
                ideal_dist = 0.0
            elif smode == "ITM":
                ideal_dist = -1.5
            else:
                ideal_dist = 2.0
            dist_pen = abs(signed_steps - ideal_dist) * 10.0
            score = oi_bonus - dist_pen
        candidates.append(
            (
                score,
                {
                    "symbol": sym,
                    "strike": st,
                    "opt_type": ot,
                    "instrument_id": int(iid),
                    "ltp": round(ltp, 2),
                    "lots": req_lots,
                    "qty": req_lots * lsize,
                    "lot_size": lsize,
                    "est_cost": round(cost, 2),
                    "steps_from_spot": round(signed_steps, 2),
                },
            )
        )

    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


def evaluate_gamma_blast(
    symbol: str,
    quantum_eval: Dict[str, Any],
    vix_shield: bool = False,
) -> Dict[str, Any]:
    """Evaluate coiled-spring Gamma Blast breakout signal from Quantum state."""
    q = quantum_eval or {}
    spot = float(q.get("spot") or 0.0)
    ce_trig = float(q.get("ce_trigger") or 0.0)
    pe_trig = float(q.get("pe_trigger") or 0.0)
    coil = int(q.get("coil_score") or 0)
    z = float(q.get("z_score") or 0.0)
    regime = str(q.get("regime") or "WARMUP")
    active_blocks = list(q.get("active_blocks") or [])

    if spot <= 0:
        return {
            "symbol": symbol,
            "ready": False,
            "signal": None,
            "coil_score": coil,
            "reason": "Waiting for live spot feed",
        }

    if active_blocks:
        return {
            "symbol": symbol,
            "ready": False,
            "signal": None,
            "coil_score": coil,
            "reason": f"Shield active: {active_blocks[0]}",
        }

    # Breakout / Coiled-Spring condition
    ce_break = spot >= ce_trig > 0 and z >= 0.75
    pe_break = spot <= pe_trig and pe_trig > 0 and z <= -0.75
    coil_break = (coil >= 60 or regime == "GAMMA_COIL") and abs(z) >= 0.65

    if ce_break or (coil_break and q.get("direction") == "CE"):
        return {
            "symbol": symbol,
            "ready": True,
            "signal": "CE",
            "coil_score": coil,
            "reason": f"Gamma CE Breakout (Coil {coil}%, Z={z:+.2f})",
        }
    if pe_break or (coil_break and q.get("direction") == "PE"):
        return {
            "symbol": symbol,
            "ready": True,
            "signal": "PE",
            "coil_score": coil,
            "reason": f"Gamma PE Breakout (Coil {coil}%, Z={z:+.2f})",
        }

    return {
        "symbol": symbol,
        "ready": False,
        "signal": None,
        "coil_score": coil,
        "reason": f"Coiling ({coil}% · Z={z:+.2f})",
    }


def compute_sl_targets(entry_ltp: float, source: str = "QUANTUM") -> Dict[str, float]:
    """Compute initial SL, T1, T2 for a live option buy."""
    ep = max(0.5, float(entry_ltp))
    if str(source).upper() == "GAMMA_BLAST":
        sl = round(max(0.5, ep * 0.70), 2)
        t1 = round(ep * 1.40, 2)
        t2 = round(ep * 2.10, 2)
    else:
        sl = round(max(0.5, ep * 0.74), 2)
        t1 = round(ep * 1.32, 2)
        t2 = round(ep * 1.75, 2)
    return {"sl": sl, "t1": t1, "t2": t2}


def update_trailing_sl(
    pos: Dict[str, Any],
    live_ltp: float,
    breakeven_lock: bool = False,
    time_stop_exit: bool = False,
    now_ts: Optional[float] = None,
    time_stop_sec: float = 600.0,
) -> Tuple[Dict[str, Any], Optional[str]]:
    """Update peak LTP, optional +15% Breakeven Lock, T1 Profit Lock, and Time-Stop Cost/+₹1 recovery exit."""
    import time as _time

    ltp = float(live_ltp or 0.0)
    if ltp <= 0:
        return pos, None

    entry = float(pos.get("entry_ltp") or ltp)
    peak = max(float(pos.get("peak_ltp") or entry), ltp)
    sl = float(pos.get("sl") or 0.0)
    t1 = float(pos.get("t1") or 0.0)
    t2 = float(pos.get("t2") or 0.0)

    # Track whether option dipped meaningfully below entry (₹0.50+) for Time-Stop recovery exit
    if entry > 0 and ltp <= round(entry - 0.50, 2):
        pos["went_below_entry"] = True

    # Optional Breakeven Lock: once +15% is reached, lock SL at Cost (+₹0.50)
    if breakeven_lock and entry > 0 and peak >= round(entry * 1.15, 2):
        be_sl = round(entry + 0.50, 2)
        if be_sl > sl:
            sl = be_sl
        pos["be_locked"] = True

    # T1 Profit Lock: once T1 is reached, lock SL at T1 minimum and trail upward toward T2
    if t1 > 0 and peak >= t1:
        rocket_sl = round(peak * 0.88, 2)
        sl = max(sl, round(t1, 2), rocket_sl)
        pos["t1_locked"] = True

    pos["live_ltp"] = round(ltp, 2)
    pos["peak_ltp"] = round(peak, 2)
    pos["sl"] = round(sl, 2)
    qty = int(pos.get("qty") or 0)
    pos["pnl"] = round((ltp - entry) * qty, 2)

    cur_ts = float(now_ts if now_ts is not None else _time.time())
    entry_ts = float(pos.get("entry_ts") or cur_ts)
    elapsed = max(0.0, cur_ts - entry_ts)
    armed = bool(
        time_stop_exit
        and pos.get("went_below_entry")
        and not pos.get("be_locked")
        and not pos.get("t1_locked")
    )
    pos["time_stop_armed"] = armed

    if sl > 0 and ltp <= sl:
        return pos, f"SL Hit (₹{ltp:.2f} <= ₹{sl:.2f})"
    if t2 > 0 and ltp >= t2 and str(pos.get("source") or "") != "GAMMA_BLAST":
        return pos, f"T2 Target Hit (₹{ltp:.2f} >= ₹{t2:.2f})"

    # Optional Time-Stop Cost / +₹1 Recovery Exit for stagnant trades that dipped below entry
    if armed:
        if elapsed >= 120.0 and ltp >= round(entry + 1.00, 2):
            return pos, f"Time-Stop Recovery +₹1 (₹{ltp:.2f} >= ₹{entry + 1.00:.2f})"
        if elapsed >= float(time_stop_sec) and ltp >= round(entry, 2):
            return pos, f"Time-Stop Cost Exit (₹{ltp:.2f} >= ₹{entry:.2f})"

    return pos, None
