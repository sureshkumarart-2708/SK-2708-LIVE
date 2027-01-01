"""Layer 1 — Sahi Core (Permanent / Never Touch once verified).

Handles:
  1. Sahi Direct API Authentication (Static IP 35.200.252.151) & Token Expiry
  2. Real Live Balance (`available_equity_fno` in INR)
  3. NIFTY & SENSEX Live Spot + 25-Strike Option Chain with Rate-Limit Cache Fallback
  4. Direct Sahi Live Market Order Placement & Rejection Reason Extraction (NO fake/virtual positions)
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

IST_TZ = timezone(timedelta(hours=5, minutes=30))
BASE_DIR = Path(__file__).resolve().parent
STORAGE_DIR = BASE_DIR / "storage"
TOKEN_CACHE_PATH = STORAGE_DIR / "sahi_token.json"

STATIC_IP = os.getenv("STATIC_IP", "35.200.252.151").strip() or "35.200.252.151"
DEFAULT_LOT_SIZES = {"NIFTY": 75, "SENSEX": 20}

_CLIENT_LOCK = threading.Lock()
_CACHED_CLIENT: Any = None
_TOKEN_EXPIRES_AT_TS: float = 0.0
_LAST_AUTH_ERROR: Optional[str] = None

_INDEX_ID_CACHE: Dict[str, int] = {}
_INSTRUMENT_CACHE: Dict[int, Dict[str, Any]] = {}
_PREV_OI_CACHE: Dict[str, Dict[str, int]] = {}
_CHAIN_CACHE: Dict[str, Dict[str, Any]] = {}
_FUNDS_CACHE: Dict[str, Any] = {}
_FUNDS_CACHE_TS: float = 0.0

_API_RATE_LOCK = threading.Lock()
_LAST_API_CALL_TS: float = 0.0
_RATE_LIMIT_UNTIL_TS: float = 0.0
_LAST_RATE_LIMIT_MSG: str = ""


def ist_now() -> datetime:
    return datetime.now(IST_TZ).replace(tzinfo=None)


def is_sahi_configured() -> bool:
    """Return True when Sahi API credentials are present in environment."""
    key_id = os.getenv("SAHI_KEY_ID", "").strip()
    secret = os.getenv("SAHI_API_SECRET", "").strip()
    return bool(
        key_id
        and secret
        and not key_id.startswith("your_")
        and not key_id.startswith("pk_your_")
        and not secret.startswith("your_")
        and not secret.startswith("sahi_sk_your_")
    )


def _get_sahi_client() -> Any:
    """Return an authenticated SahiAPI client, reusing the daily token until expiry."""
    global _CACHED_CLIENT, _TOKEN_EXPIRES_AT_TS, _LAST_AUTH_ERROR
    with _CLIENT_LOCK:
        now_ts = time.time()
        if _CACHED_CLIENT is not None and (
            _TOKEN_EXPIRES_AT_TS == 0.0 or now_ts < (_TOKEN_EXPIRES_AT_TS - 120)
        ):
            return _CACHED_CLIENT

        from sahiapi import SahiAPI

        # 1. Try cached token on disk
        try:
            if TOKEN_CACHE_PATH.exists():
                tdata = json.loads(TOKEN_CACHE_PATH.read_text(encoding="utf-8"))
                exp_ts = float(tdata.get("expires_at_ts") or 0.0)
                acc_tok = str(tdata.get("access_token") or "").strip()
                if acc_tok and exp_ts > (now_ts + 120):
                    client = SahiAPI({"access_token": acc_tok, "expires_at": tdata.get("expires_at")})
                    _CACHED_CLIENT = client
                    _TOKEN_EXPIRES_AT_TS = exp_ts
                    _LAST_AUTH_ERROR = None
                    return client
        except Exception:
            pass

        # 2. Authenticate fresh with Key ID + Secret + optional TOTP
        key_id = os.getenv("SAHI_KEY_ID", "").strip()
        secret = os.getenv("SAHI_API_SECRET", "").strip()
        totp_secret = os.getenv("SAHI_TOTP_SECRET", "").strip()
        totp_code = os.getenv("SAHI_TOTP_CODE", "").strip()
        if not key_id or not secret:
            _LAST_AUTH_ERROR = "SAHI_KEY_ID and SAHI_API_SECRET are required."
            raise RuntimeError(_LAST_AUTH_ERROR)

        kwargs: Dict[str, Any] = {"key_id": key_id, "secret": secret}
        if totp_secret and not totp_secret.startswith("your_"):
            import pyotp

            kwargs["totp"] = pyotp.TOTP(totp_secret.replace(" ", "")).now()
        elif totp_code and totp_code.isdigit() and len(totp_code) == 6:
            kwargs["totp"] = totp_code

        try:
            client = SahiAPI.from_credentials(**kwargs)
            _LAST_AUTH_ERROR = None
        except Exception as exc:
            _LAST_AUTH_ERROR = str(exc)
            raise

        _CACHED_CLIENT = client
        exp_raw = getattr(client, "token_expires_at", None)
        if isinstance(exp_raw, (int, float)) and exp_raw > 0:
            _TOKEN_EXPIRES_AT_TS = float(exp_raw)
        elif hasattr(exp_raw, "timestamp"):
            _TOKEN_EXPIRES_AT_TS = float(exp_raw.timestamp())
        else:
            # Sahi tokens expire at 06:00 IST; fallback to 12h cache
            _TOKEN_EXPIRES_AT_TS = now_ts + 12 * 3600

        try:
            acc_tok = getattr(client, "access_token", None) or getattr(
                getattr(client, "_token", None), "access_token", None
            )
            if acc_tok:
                STORAGE_DIR.mkdir(parents=True, exist_ok=True)
                exp_val = exp_raw.isoformat() if hasattr(exp_raw, "isoformat") else exp_raw
                TOKEN_CACHE_PATH.write_text(
                    json.dumps(
                        {
                            "access_token": str(acc_tok),
                            "expires_at": exp_val,
                            "expires_at_ts": _TOKEN_EXPIRES_AT_TS,
                        }
                    ),
                    encoding="utf-8",
                )
        except Exception:
            pass
        return client


def reset_sahi_client() -> None:
    """Force re-authentication on next Sahi API call."""
    global _CACHED_CLIENT, _TOKEN_EXPIRES_AT_TS
    with _CLIENT_LOCK:
        _CACHED_CLIENT = None
        _TOKEN_EXPIRES_AT_TS = 0.0
        try:
            if TOKEN_CACHE_PATH.exists():
                TOKEN_CACHE_PATH.unlink()
        except Exception:
            pass


def get_sahi_status() -> Dict[str, Any]:
    """Return current Sahi API connection, static IP, and token validity status."""
    configured = is_sahi_configured()
    now_ts = time.time()
    token_valid = _CACHED_CLIENT is not None and (
        _TOKEN_EXPIRES_AT_TS == 0.0 or now_ts < (_TOKEN_EXPIRES_AT_TS - 60)
    )
    exp_ist = "--"
    if _TOKEN_EXPIRES_AT_TS > 0:
        exp_dt = datetime.fromtimestamp(_TOKEN_EXPIRES_AT_TS, tz=IST_TZ)
        exp_ist = exp_dt.strftime("%d-%b %H:%M IST")

    if token_valid:
        state = "CONNECTED"
        label = "Sahi: CONNECTED"
    elif configured:
        state = "READY"
        label = "Sahi: KEY READY"
    else:
        state = "NOT_CONFIGURED"
        label = "Sahi: NOT CONFIGURED"

    return {
        "configured": configured,
        "connected": bool(token_valid or configured),
        "token_valid": bool(token_valid),
        "token_expires_at_ist": exp_ist,
        "static_ip": STATIC_IP,
        "state": state,
        "label": label,
        "has_totp": bool(os.getenv("SAHI_TOTP_SECRET", "").strip()),
        "last_error": _LAST_AUTH_ERROR,
        "rate_limit_active": time.time() < _RATE_LIMIT_UNTIL_TS,
        "rate_limit_msg": _LAST_RATE_LIMIT_MSG,
    }


def _rate_limit_wait() -> None:
    """Space Sahi API calls by >= 1.1s and respect backoff after SahiRateLimitException."""
    global _LAST_API_CALL_TS
    with _API_RATE_LOCK:
        now = time.time()
        if _RATE_LIMIT_UNTIL_TS > now:
            time.sleep(min(15.0, _RATE_LIMIT_UNTIL_TS - now))
            now = time.time()
        gap = now - _LAST_API_CALL_TS
        if gap < 1.1:
            time.sleep(1.1 - gap)
        _LAST_API_CALL_TS = time.time()


def _paise_to_inr(val: Any) -> float:
    try:
        num = float(val or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return round(num / 100.0, 2)


def _normalize_strike_inr(val: Any, sym_key: str) -> int:
    try:
        raw = float(val or 0.0)
    except (TypeError, ValueError):
        return 0
    if raw <= 0:
        return 0
    threshold = 500000 if sym_key == "NIFTY" else 1500000
    if raw >= threshold:
        return int(round(raw / 100.0))
    return int(round(raw))


def _extract_leg_price(leg: dict) -> float:
    for k in ("last_price", "last_trade_price", "ltp", "price"):
        if k in leg and leg[k] is not None:
            return _paise_to_inr(leg[k])
    return 0.0


def _extract_leg_oi(leg: dict) -> int:
    for k in ("open_interest", "oi", "cur_oi", "current_oi"):
        if k in leg and leg[k] is not None:
            try:
                return int(float(leg[k]))
            except (TypeError, ValueError):
                return 0
    return 0


def _extract_leg_oi_chg(
    leg: dict, cur_oi: int, cache_key: str, prev_cache: Dict[str, int]
) -> int:
    for k in ("oi_change", "change_in_oi", "oi_chg"):
        if k in leg and leg[k] is not None:
            try:
                return int(float(leg[k]))
            except (TypeError, ValueError):
                pass
    for k in ("prev_oi", "previous_oi", "prev_open_interest"):
        if k in leg and leg[k] is not None:
            try:
                return cur_oi - int(float(leg[k]))
            except (TypeError, ValueError):
                pass
    prev = prev_cache.get(cache_key)
    prev_cache[cache_key] = cur_oi
    return (cur_oi - prev) if prev is not None else 0


def _resolve_underlying_id(client: Any, symbol: str) -> Optional[int]:
    sym_key = "SENSEX" if "SENSEX" in symbol.upper() else "NIFTY"
    env_override = os.getenv(f"SAHI_{sym_key}_ID", "").strip()
    if env_override.isdigit():
        return int(env_override)
    if sym_key in _INDEX_ID_CACHE:
        return _INDEX_ID_CACHE[sym_key]

    instruments = client.get_instruments()
    target_names = (
        {"NIFTY 50", "NIFTY50", "NIFTY"}
        if sym_key == "NIFTY"
        else {"SENSEX", "BSE SENSEX", "S&P BSE SENSEX"}
    )
    target_seg = "NSE" if sym_key == "NIFTY" else "BSE"

    for row in instruments:
        itype = str(row.get("instrument_type") or "").upper()
        seg = str(row.get("segment") or "").upper()
        cname = str(row.get("company_name") or "").strip().upper()
        rsym = str(row.get("symbol") or "").strip().upper()
        if itype in ("INDEX", "IDX") and seg == target_seg and (cname in target_names or rsym in target_names):
            rid = int(row["id"])
            _INDEX_ID_CACHE[sym_key] = rid
            return rid

    for row in instruments:
        itype = str(row.get("instrument_type") or "").upper()
        cname = str(row.get("company_name") or "").strip().upper()
        if itype in ("INDEX", "IDX") and sym_key in cname and "BANK" not in cname and "NEXT" not in cname:
            rid = int(row["id"])
            _INDEX_ID_CACHE[sym_key] = rid
            return rid

    return None


def get_sahi_funds(ttl_sec: float = 15.0, force: bool = False) -> Dict[str, Any]:
    """Fetch live Sahi account balance (`available_equity_fno`) in INR with TTL cache."""
    global _FUNDS_CACHE, _FUNDS_CACHE_TS
    if not is_sahi_configured():
        return {
            "ok": False,
            "available_equity_fno": 0.0,
            "error": "Sahi API keys not configured in .env",
        }
    now_ts = time.time()
    if not force and _FUNDS_CACHE and (now_ts - _FUNDS_CACHE_TS) < ttl_sec:
        return dict(_FUNDS_CACHE)

    try:
        client = _get_sahi_client()
        raw = client.get_funds() or {}
        avail = raw.get("available") or {}
        opt_buy = avail.get("options_buying") or {}
        bal = raw.get("balance") or {}
        util = raw.get("utilised") or {}
        opt_prem = raw.get("option_premium") or {}

        res = {
            "ok": True,
            "available_equity_fno": round(float(opt_buy.get("equity_fno", 0.0) or 0.0) / 100.0, 2),
            "available_intraday": round(float(avail.get("intraday_and_fno_selling", 0.0) or 0.0) / 100.0, 2),
            "opening_balance": round(float(bal.get("opening_balance", 0.0) or 0.0) / 100.0, 2),
            "payin": round(float(bal.get("payin", 0.0) or 0.0) / 100.0, 2),
            "charges": round(float(util.get("charges", 0.0) or 0.0) / 100.0, 2),
            "option_premium_paid": round(float(opt_prem.get("paid", 0.0) or 0.0) / 100.0, 2),
            "updated_at": ist_now().strftime("%H:%M:%S"),
            "stale": False,
            "error": None,
        }
        _FUNDS_CACHE = res
        _FUNDS_CACHE_TS = now_ts
        return dict(res)
    except Exception as exc:
        if _FUNDS_CACHE and _FUNDS_CACHE.get("ok"):
            fallback = dict(_FUNDS_CACHE)
            fallback["stale"] = True
            fallback["error"] = f"Cached ({exc})"
            return fallback
        err_res = {
            "ok": False,
            "available_equity_fno": 0.0,
            "error": str(exc),
        }
        _FUNDS_CACHE_TS = now_ts
        return err_res


def fetch_option_chain(
    underlying: str = "NIFTY", expiry: Optional[str] = None, ltp_ttl_sec: float = 4.0
) -> Optional[Dict[str, Any]]:
    """Fetch 25-Strike Option Chain + Spot for NIFTY or SENSEX.

    Uses 60s full chain refresh + configurable batch `get_ltp` + rate-limit cache fallback
    so `SahiRateLimitException` NEVER blanks the chain.
    """
    global _RATE_LIMIT_UNTIL_TS, _LAST_RATE_LIMIT_MSG
    if not is_sahi_configured():
        return None

    sym_key = "SENSEX" if "SENSEX" in underlying.upper() else "NIFTY"
    cache_key = f"{sym_key}:{expiry or 'cur'}"
    now_ep = time.time()
    cached = _CHAIN_CACHE.get(cache_key)

    if cached:
        age = now_ep - float(cached.get("ts", 0.0))
        ltp_age = now_ep - float(cached.get("ltp_ts", 0.0))
        if age < 60.0:
            if ltp_age >= max(1.0, float(ltp_ttl_sec)):
                try:
                    client = _get_sahi_client()
                    uid = _resolve_underlying_id(client, sym_key)
                    data_copy = dict(cached["data"])
                    strikes_copy = [dict(r) for r in (data_copy.get("strikes") or [])]
                    ids = [uid] if uid else []
                    for r in strikes_copy:
                        if r.get("callInstrumentId"):
                            ids.append(int(r["callInstrumentId"]))
                        if r.get("putInstrumentId"):
                            ids.append(int(r["putInstrumentId"]))
                    if ids:
                        _rate_limit_wait()
                        ltp_resp = (client.get_ltp(ids[:100]) or {}).get("data") or {}
                        if uid and str(uid) in ltp_resp and isinstance(ltp_resp[str(uid)], dict):
                            sp = _paise_to_inr(ltp_resp[str(uid)].get("last_trade_price"))
                            if sp > 0:
                                data_copy["spotLtp"] = sp
                        for r in strikes_copy:
                            cid = r.get("callInstrumentId")
                            pid = r.get("putInstrumentId")
                            if cid and str(cid) in ltp_resp and isinstance(ltp_resp[str(cid)], dict):
                                cl = _paise_to_inr(ltp_resp[str(cid)].get("last_trade_price"))
                                if cl > 0:
                                    r["callLtp"] = cl
                            if pid and str(pid) in ltp_resp and isinstance(ltp_resp[str(pid)], dict):
                                pl = _paise_to_inr(ltp_resp[str(pid)].get("last_trade_price"))
                                if pl > 0:
                                    r["putLtp"] = pl
                        data_copy["strikes"] = strikes_copy
                        data_copy["updatedAt"] = ist_now().strftime("%H:%M:%S")
                        data_copy["cacheGuard"] = "LIVE_LTP"
                        cached["data"] = data_copy
                        cached["ltp_ts"] = time.time()
                except Exception as exc:
                    if "RateLimit" in type(exc).__name__ or "429" in str(exc):
                        _RATE_LIMIT_UNTIL_TS = time.time() + 15.0
                        _LAST_RATE_LIMIT_MSG = f"LTP rate-limit fallback ({ist_now().strftime('%H:%M:%S')})"
                    cached["ltp_ts"] = time.time()
                    cached["data"]["cacheGuard"] = "CACHE_FALLBACK"
            return dict(cached["data"])

    client = _get_sahi_client()
    uid = _resolve_underlying_id(client, sym_key)
    if not uid:
        if cached:
            out_fb = dict(cached["data"])
            out_fb["cacheGuard"] = "CACHE_FALLBACK"
            return out_fb
        raise RuntimeError(f"Could not resolve Sahi instrument_id for {sym_key}")

    try:
        _rate_limit_wait()
        resp = client.get_option_chain(uid, expiry=expiry)
    except Exception as exc:
        if "RateLimit" in type(exc).__name__ or "429" in str(exc):
            ra = getattr(exc, "retry_after", None)
            wait_s = float(ra) if ra else max(15.0, 62.0 - (time.time() % 60.0))
            _RATE_LIMIT_UNTIL_TS = time.time() + wait_s
            _LAST_RATE_LIMIT_MSG = f"Chain 429 guard active ({int(wait_s)}s)"
        if cached:
            out_fb = dict(cached["data"])
            out_fb["cacheGuard"] = "RATE_LIMIT_CACHE"
            return out_fb
        raise

    if not isinstance(resp, dict):
        return dict(cached["data"]) if cached else None

    raw_strikes = resp.get("strikes") or []
    if not raw_strikes:
        return dict(cached["data"]) if cached else None

    resolved_expiry = str(resp.get("expiry") or expiry or "--")
    spot_ltp = _paise_to_inr(resp.get("last_price") or resp.get("spot_price") or resp.get("ltp"))
    if spot_ltp <= 0:
        try:
            ltp_resp = client.get_ltp(uid)
            row = (ltp_resp.get("data") or {}).get(str(uid)) or {}
            spot_ltp = _paise_to_inr(row.get("last_trade_price") or row.get("ltp"))
        except Exception:
            pass

    prev_cache = _PREV_OI_CACHE.setdefault(f"{sym_key}:{resolved_expiry}", {})
    strike_map: Dict[int, Dict[str, Any]] = {}
    for row in raw_strikes:
        if not isinstance(row, dict):
            continue
        strike = _normalize_strike_inr(row.get("strike_price") or row.get("strike"), sym_key)
        if strike <= 0:
            continue
        ce = row.get("ce") or {}
        pe = row.get("pe") or {}
        ce_oi = _extract_leg_oi(ce) if isinstance(ce, dict) else 0
        pe_oi = _extract_leg_oi(pe) if isinstance(pe, dict) else 0
        ce_ltp = _extract_leg_price(ce) if isinstance(ce, dict) else 0.0
        pe_ltp = _extract_leg_price(pe) if isinstance(pe, dict) else 0.0
        ce_chg = _extract_leg_oi_chg(ce, ce_oi, f"{strike}:CE", prev_cache) if isinstance(ce, dict) else 0
        pe_chg = _extract_leg_oi_chg(pe, pe_oi, f"{strike}:PE", prev_cache) if isinstance(pe, dict) else 0

        strike_map[strike] = {
            "strike": strike,
            "callOi": ce_oi,
            "callOiChg": ce_chg,
            "callLtp": ce_ltp,
            "callInstrumentId": ce.get("instrument_id") if isinstance(ce, dict) else None,
            "putOi": pe_oi,
            "putOiChg": pe_chg,
            "putLtp": pe_ltp,
            "putInstrumentId": pe.get("instrument_id") if isinstance(pe, dict) else None,
        }

    strikes = [strike_map[k] for k in sorted(strike_map.keys())]
    if not strikes:
        return dict(cached["data"]) if cached else None

    total_ce_oi = sum(s["callOi"] for s in strikes)
    total_pe_oi = sum(s["putOi"] for s in strikes)
    pcr = round(total_pe_oi / total_ce_oi, 2) if total_ce_oi > 0 else 0.0
    max_ce_strike = max(strikes, key=lambda s: s["callOi"])["strike"]
    max_pe_strike = max(strikes, key=lambda s: s["putOi"])["strike"]

    best_pain_strike = strikes[0]["strike"]
    min_payout = None
    for cand in strikes:
        s_px = cand["strike"]
        payout = sum(
            max(0, s_px - x["strike"]) * x["callOi"] + max(0, x["strike"] - s_px) * x["putOi"]
            for x in strikes
        )
        if min_payout is None or payout < min_payout:
            min_payout = payout
            best_pain_strike = s_px

    if spot_ltp > 0 and len(strikes) > 25:
        nearest_idx = min(range(len(strikes)), key=lambda i: abs(strikes[i]["strike"] - spot_ltp))
        lo = max(0, nearest_idx - 12)
        hi = min(len(strikes), lo + 25)
        lo = max(0, hi - 25)
        visible_strikes = strikes[lo:hi]
    else:
        visible_strikes = strikes[:25]

    out_chain: Dict[str, Any] = {
        "symbol": sym_key,
        "expiry": resolved_expiry,
        "totalCallOi": total_ce_oi,
        "totalPutOi": total_pe_oi,
        "pcr": pcr,
        "maxCallOiStrike": max_ce_strike,
        "maxPutOiStrike": max_pe_strike,
        "maxPain": best_pain_strike,
        "spotLtp": spot_ltp,
        "updatedAt": ist_now().strftime("%H:%M:%S"),
        "strikes": visible_strikes,
        "strikeCount": len(visible_strikes),
        "cacheGuard": "LIVE_CHAIN",
        "broker": "SAHI",
    }
    now_done = time.time()
    _CHAIN_CACHE[cache_key] = {"ts": now_done, "ltp_ts": now_done, "data": out_chain}
    return out_chain


def get_cached_chain(underlying: str = "NIFTY") -> Optional[Dict[str, Any]]:
    sym_key = "SENSEX" if "SENSEX" in underlying.upper() else "NIFTY"
    cached = _CHAIN_CACHE.get(f"{sym_key}:cur")
    return dict(cached["data"]) if cached else None


def get_instrument_info(symbol_root: str, instrument_id: int) -> Dict[str, Any]:
    """Fetch and cache trading symbol, segment, and lot_size from Sahi."""
    sym_key = "SENSEX" if "SENSEX" in symbol_root.upper() else "NIFTY"
    default_seg = "BFO" if sym_key == "SENSEX" else "NFO"
    default_lot = DEFAULT_LOT_SIZES[sym_key]

    if not instrument_id or not is_sahi_configured():
        return {"symbol": "", "segment": default_seg, "lot_size": default_lot}

    iid = int(instrument_id)
    inst = _INSTRUMENT_CACHE.get(iid)
    if not inst:
        try:
            client = _get_sahi_client()
            inst = client.get_instrument_by_id(iid) or {}
            if inst.get("symbol"):
                _INSTRUMENT_CACHE[iid] = inst
        except Exception:
            inst = {}

    lot_raw = inst.get("lot_size") or inst.get("lotSize") or default_lot
    try:
        lot_size = max(1, int(float(lot_raw)))
    except (TypeError, ValueError):
        lot_size = default_lot

    return {
        "symbol": str(inst.get("symbol") or "").strip(),
        "segment": str(inst.get("segment") or default_seg).strip(),
        "lot_size": lot_size,
    }


def get_live_ltp(instrument_ids: List[int]) -> Dict[int, float]:
    """Fetch batch LTP (in INR) for a list of instrument IDs."""
    out: Dict[int, float] = {}
    clean_ids = [int(i) for i in instrument_ids if i]
    if not clean_ids or not is_sahi_configured():
        return out
    try:
        client = _get_sahi_client()
        resp = (client.get_ltp(clean_ids[:100]) or {}).get("data") or {}
        for iid in clean_ids:
            row = resp.get(str(iid))
            if isinstance(row, dict):
                px = _paise_to_inr(row.get("last_trade_price") or row.get("ltp"))
                if px > 0:
                    out[iid] = px
    except Exception:
        pass
    return out


def place_live_order(
    symbol_root: str,
    instrument_id: int,
    txn_type: str,
    qty: int,
    limit_price: float = 0.0,
    order_chaser: bool = False,
) -> Dict[str, Any]:
    """Place a direct Sahi LIVE Limit order (`LMT` at LTP) for BUY='B' or SELL='S'.

    When `order_chaser=True`, checks fill status up to ~800ms and attempts tick reprice if still OPEN.
    If Sahi rejects the order, returns `ok: False` with the EXACT Sahi rejection reason.
    NEVER opens a fake or virtual position.
    """
    if not is_sahi_configured():
        return {"ok": False, "error": "Sahi API keys not configured", "status": "NOT_CONFIGURED"}
    if not instrument_id:
        return {"ok": False, "error": "Missing Sahi instrument_id for strike", "status": "INVALID_INPUT"}
    if int(qty) <= 0:
        return {"ok": False, "error": f"Invalid order qty={qty}", "status": "INVALID_INPUT"}

    try:
        client = _get_sahi_client()
        iid = int(instrument_id)
        info = get_instrument_info(symbol_root, iid)
        tsym = info["symbol"]
        seg = info["segment"]
        if not tsym:
            return {
                "ok": False,
                "error": f"Trading symbol not found on Sahi for instrument_id={instrument_id}",
                "status": "SYMBOL_NOT_FOUND",
            }

        px_inr = float(limit_price or 0.0)
        if px_inr <= 0:
            px_inr = get_live_ltp([iid]).get(iid, 0.0)
        if px_inr <= 0:
            return {
                "ok": False,
                "error": f"Live LTP unavailable for {tsym} to place LMT order",
                "status": "NO_LTP",
            }
        # Align to 0.05 tick size and convert INR -> paise for Sahi LMT order
        tick_inr = max(0.05, round(round(px_inr / 0.05) * 0.05, 2))
        price_paise = max(5, int(round(tick_inr * 100)))

        order_kwargs: Dict[str, Any] = {
            "exchange_segment": seg,
            "symbol": tsym,
            "txn_type": str(txn_type).upper(),
            "qty": int(qty),
            "order_type": "LMT",
            "product": "M",
            "validity": "DAY",
            "price": price_paise,
        }
        try:
            resp = client.place_order(**order_kwargs) or {}
        except Exception as exc_first:
            if "variant AMO" in str(exc_first) or "AMO" in str(exc_first):
                order_kwargs["variant"] = "AMO"
                resp = client.place_order(**order_kwargs) or {}
            else:
                raise

        order_ids = list(resp.get("order_ids") or [])
        primary_oid = str(order_ids[0]) if order_ids else ""
        if not order_ids:
            msg = resp.get("message") or resp.get("error") or str(resp)
            return {
                "ok": False,
                "error": f"Sahi order rejected: {msg}",
                "symbol": tsym,
                "segment": seg,
                "status": "REJECTED",
            }

        # Verify order status on Sahi order book (and chase at ~800ms if order_chaser=True)
        order_status = "PLACED"
        avg_price = 0.0
        rejection_reason = ""

        def _poll_order_book() -> None:
            nonlocal order_status, avg_price, rejection_reason
            olist_raw = client.get_order_list() or {}
            for o in (olist_raw.get("orders") or [])[:15]:
                oid_match = str(o.get("order_id") or o.get("id") or "")
                if primary_oid and oid_match == primary_oid:
                    st = str(o.get("status") or o.get("order_status") or "").upper()
                    order_status = st or "PLACED"
                    avg_raw = o.get("average_price") or o.get("avg_price") or o.get("filled_price") or 0
                    if avg_raw:
                        avg_price = _paise_to_inr(avg_raw)
                    if st in ("REJECTED", "CANCELLED", "FAILED"):
                        rejection_reason = str(
                            o.get("rejection_reason")
                            or o.get("reason")
                            or o.get("status_message")
                            or o.get("message")
                            or f"Sahi {st}"
                        )
                    break

        try:
            time.sleep(0.35)
            _poll_order_book()
            if order_chaser and order_status in ("OPEN", "PENDING", "TRIGGER_PENDING", "PLACED") and not rejection_reason:
                time.sleep(0.45)  # ~800ms total wait
                _poll_order_book()
                if order_status in ("OPEN", "PENDING", "PLACED") and "variant" not in order_kwargs:
                    mod_fn = getattr(client, "modify_order", None)
                    fresh_px = get_live_ltp([iid]).get(iid, 0.0)
                    if callable(mod_fn) and fresh_px > 0:
                        chase_tick = max(0.05, round(round(fresh_px / 0.05) * 0.05, 2))
                        chase_paise = max(5, int(round(chase_tick * 100)))
                        if chase_paise != price_paise:
                            try:
                                mod_fn(order_id=primary_oid, price=chase_paise, qty=int(qty), order_type="LMT")
                                order_status = "CHASED_LMT"
                            except Exception:
                                pass
        except Exception:
            pass

        if rejection_reason:
            return {
                "ok": False,
                "error": rejection_reason,
                "order_id": primary_oid,
                "order_ids": order_ids,
                "symbol": tsym,
                "segment": seg,
                "status": order_status,
            }

        return {
            "ok": True,
            "order_id": primary_oid,
            "order_ids": order_ids,
            "symbol": tsym,
            "segment": seg,
            "qty": int(qty),
            "avg_price": avg_price,
            "status": order_status,
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc), "status": "ERROR"}


_POS_SYNC_CACHE: Dict[str, Any] = {}
_POS_SYNC_TS: float = 0.0


def check_contract_open_in_sahi(contract_symbol: str, ttl_sec: float = 8.0) -> Dict[str, Any]:
    """Check Sahi live positions & order book to see if `contract_symbol` is still open.

    Used to auto-reconcile when the user exits a trade directly inside the Sahi app.
    """
    global _POS_SYNC_CACHE, _POS_SYNC_TS
    if not contract_symbol or not is_sahi_configured():
        return {"checked": False, "is_open": True}

    now_ts = time.time()
    if _POS_SYNC_CACHE.get("symbol") == contract_symbol and (now_ts - _POS_SYNC_TS) < ttl_sec:
        return dict(_POS_SYNC_CACHE)

    try:
        client = _get_sahi_client()
        # 1. Check live positions endpoint if exposed by sahiapi
        pos_fn = getattr(client, "get_positions", None) or getattr(client, "get_position_list", None)
        if callable(pos_fn):
            raw_pos = pos_fn() or {}
            rows = raw_pos if isinstance(raw_pos, list) else (raw_pos.get("positions") or raw_pos.get("data") or [])
            for row in rows:
                if not isinstance(row, dict):
                    continue
                rsym = str(row.get("symbol") or row.get("trading_symbol") or "").strip()
                if rsym == contract_symbol:
                    net_qty = int(float(row.get("net_qty") or row.get("quantity") or row.get("qty") or 0))
                    if net_qty <= 0:
                        sell_avg = _paise_to_inr(row.get("sell_avg") or row.get("sell_price") or 0)
                        rpnl = row.get("realized_pnl") or row.get("pnl")
                        res = {
                            "checked": True,
                            "is_open": False,
                            "symbol": contract_symbol,
                            "exit_price": sell_avg,
                            "realized_pnl": round(float(rpnl) / 100.0, 2) if rpnl is not None else None,
                        }
                        _POS_SYNC_CACHE = res
                        _POS_SYNC_TS = now_ts
                        return dict(res)
                    res = {"checked": True, "is_open": True, "symbol": contract_symbol, "net_qty": net_qty}
                    _POS_SYNC_CACHE = res
                    _POS_SYNC_TS = now_ts
                    return dict(res)

        # 2. Fallback: check recent order list for a COMPLETED SELL order on this contract
        olist_raw = client.get_order_list() or {}
        for o in (olist_raw.get("orders") or [])[:20]:
            if not isinstance(o, dict):
                continue
            osym = str(o.get("symbol") or o.get("trading_symbol") or "").strip()
            txn = str(o.get("txn_type") or o.get("transaction_type") or "").upper()
            st = str(o.get("status") or o.get("order_status") or "").upper()
            if osym == contract_symbol and txn in ("S", "SELL") and st in ("COMPLETED", "TRADED", "FILLED", "EXECUTED"):
                avg_raw = o.get("average_price") or o.get("avg_price") or o.get("filled_price") or o.get("price") or 0
                res = {
                    "checked": True,
                    "is_open": False,
                    "symbol": contract_symbol,
                    "exit_price": _paise_to_inr(avg_raw) if avg_raw else 0.0,
                    "realized_pnl": None,
                }
                _POS_SYNC_CACHE = res
                _POS_SYNC_TS = now_ts
                return dict(res)
    except Exception:
        pass

    return {"checked": False, "is_open": True, "symbol": contract_symbol}

