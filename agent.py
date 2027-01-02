"""Layer 2 — Live Agent Orchestrator (Quantum Engine + Gamma Blast + Direct Sahi Live Execution).

Strict Rules:
  - LIVE ONLY (NO Paper Trade, NO virtual ₹10,000 ledger).
  - Sizing Capital strictly uses Sahi Real Balance (`available_equity_fno`).
  - Default Lot Size: 1 Lot (`1 | 2 | 3 | 4 | AUTO` As per Capital).
  - Default Strike Selection: OTM (`ITM | ATM | OTM`, ±12 steps, min LTP ₹2.00).
  - VIX>14 Shield Toggle: Default OFF (bypasses 10 safeguards when OFF; enables all when ON).
  - daily_profit_goal = 0, max_daily_loss = 0 (no pre-fixed target/loss lock).
  - If Sahi rejects an order, surface exact Sahi rejection reason — NEVER open a fake/virtual position.
"""

from __future__ import annotations

import os
import subprocess
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Deque, Dict, Optional

import gamma_blast
import quantum_v3
import sahi_core

BASE_DIR = Path(__file__).resolve().parent


class LiveAgent:
    """Thread-safe Live Trading Agent orchestrating Sahi Core + Quantum + Gamma Blast."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.start_ts = time.time()

        # Strict Live Defaults
        self.config: Dict[str, Any] = {
            "execution_mode": "LIVE_ONLY",
            "agent_enabled": False,
            "quantum_enabled": True,
            "gamma_enabled": True,
            "lot_mode": "1",       # "1", "2", "3", "4", "AUTO"
            "strike_mode": "OTM",  # "ITM", "ATM", "OTM"
            "vix_shield": False,   # Default OFF
            "shield_filters": {k: False for k in quantum_v3.SHIELD_FILTER_KEYS},
            "active_symbol": "SENSEX",
            "auto_symbol_mode": "SENSEX",  # "SENSEX", "NIFTY", "BOTH"
            "pullback_entry": False,       # Default OFF: -3% LMT pullback entry
            "breakeven_lock": False,       # Default OFF: +15% -> Cost SL lock
            "time_stop_exit": False,       # Default OFF: Dip recovery -> Cost/+₹1 exit
            "order_chaser": False,         # Default OFF: 800ms Speed Order Chaser
            "alpha_enabled": False,        # Default OFF: Master toggle for Pro Alpha
            "synthetic_lead": False,       # Default OFF: Synthetic Futures Lead
            "oi_velocity": False,          # Default OFF: OI Short-Covering Velocity
            "greeks_picker": False,        # Default OFF: Greeks Efficiency Strike Picker
            "daily_profit_goal": 0,
            "max_daily_loss": 0,
        }

        self.spot_history: Dict[str, Deque[Dict[str, float]]] = {
            "NIFTY": deque(maxlen=240),
            "SENSEX": deque(maxlen=240),
        }
        self.iv_tracker = quantum_v3.IvRegimeTracker()

        self.chains: Dict[str, Optional[Dict[str, Any]]] = {"NIFTY": None, "SENSEX": None}
        self.quantum_cards: Dict[str, Dict[str, Any]] = {
            "NIFTY": quantum_v3.evaluate_index_quantum("NIFTY", None, [], vix_shield=False),
            "SENSEX": quantum_v3.evaluate_index_quantum("SENSEX", None, [], vix_shield=False),
        }
        self.gamma_status: Dict[str, Dict[str, Any]] = {
            "NIFTY": {"symbol": "NIFTY", "ready": False, "signal": None, "coil_score": 0, "reason": "Initializing"},
            "SENSEX": {"symbol": "SENSEX", "ready": False, "signal": None, "coil_score": 0, "reason": "Initializing"},
        }

        self.funds: Dict[str, Any] = {"ok": False, "available_equity_fno": 0.0, "error": "Connecting..."}
        self.active_position: Optional[Dict[str, Any]] = None
        self.realized_pnl: float = 0.0
        self.last_trade_date: str = sahi_core.ist_now().strftime("%Y-%m-%d")

        self.last_order_info: Dict[str, Any] = {
            "order_id": "--",
            "status": "IDLE",
            "symbol": "--",
            "error": None,
            "time": "--",
        }
        self._last_auto_entry_ts: float = 0.0
        self._last_exit_ts: float = 0.0
        self._git_meta: Optional[Dict[str, str]] = None

    def _reset_if_new_day_locked(self) -> None:
        today = sahi_core.ist_now().strftime("%Y-%m-%d")
        if today != self.last_trade_date:
            self.last_trade_date = today
            self.realized_pnl = 0.0

    def update_config(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            if "agent_enabled" in updates:
                self.config["agent_enabled"] = bool(updates["agent_enabled"])
            if "quantum_enabled" in updates:
                self.config["quantum_enabled"] = bool(updates["quantum_enabled"])
            if "gamma_enabled" in updates:
                self.config["gamma_enabled"] = bool(updates["gamma_enabled"])
            if "vix_shield" in updates:
                val = bool(updates["vix_shield"])
                self.config["vix_shield"] = val
                self.config["shield_filters"] = {k: val for k in quantum_v3.SHIELD_FILTER_KEYS}
            if "shield_filter_toggle" in updates and isinstance(updates["shield_filter_toggle"], dict):
                ft = updates["shield_filter_toggle"]
                fk = str(ft.get("key") or "")
                if fk in quantum_v3.SHIELD_FILTER_KEYS:
                    cur = bool(self.config["shield_filters"].get(fk, False))
                    self.config["shield_filters"][fk] = bool(ft["enabled"]) if "enabled" in ft else (not cur)
                    self.config["vix_shield"] = all(self.config["shield_filters"].values())
            if "shield_filters" in updates and isinstance(updates["shield_filters"], dict):
                for fk, fv in updates["shield_filters"].items():
                    if fk in quantum_v3.SHIELD_FILTER_KEYS:
                        self.config["shield_filters"][fk] = bool(fv)
                self.config["vix_shield"] = all(self.config["shield_filters"].values())
            if "lot_mode" in updates:
                lm = str(updates["lot_mode"]).upper()
                if lm in ("1", "2", "3", "4", "5", "AUTO"):
                    self.config["lot_mode"] = lm
            if "strike_mode" in updates:
                sm = str(updates["strike_mode"]).upper()
                if sm in ("ITM", "ATM", "OTM"):
                    self.config["strike_mode"] = sm
            if "active_symbol" in updates:
                asym = "SENSEX" if "SENSEX" in str(updates["active_symbol"]).upper() else "NIFTY"
                self.config["active_symbol"] = asym
            if "auto_symbol_mode" in updates:
                am = str(updates["auto_symbol_mode"]).upper()
                if am in ("SENSEX", "NIFTY", "BOTH"):
                    self.config["auto_symbol_mode"] = am
            if "pullback_entry" in updates:
                self.config["pullback_entry"] = bool(updates["pullback_entry"])
            if "breakeven_lock" in updates:
                self.config["breakeven_lock"] = bool(updates["breakeven_lock"])
            if "time_stop_exit" in updates:
                self.config["time_stop_exit"] = bool(updates["time_stop_exit"])
            if "order_chaser" in updates:
                self.config["order_chaser"] = bool(updates["order_chaser"])
            if "alpha_enabled" in updates:
                av = bool(updates["alpha_enabled"])
                self.config["alpha_enabled"] = av
                self.config["synthetic_lead"] = av
                self.config["oi_velocity"] = av
                self.config["greeks_picker"] = av
            for ak in ("synthetic_lead", "oi_velocity", "greeks_picker"):
                if ak in updates:
                    self.config[ak] = bool(updates[ak])
                    self.config["alpha_enabled"] = all(
                        self.config[x] for x in ("synthetic_lead", "oi_velocity", "greeks_picker")
                    )
            out = dict(self.config)
            out["shield_filters"] = dict(self.config["shield_filters"])
            return out

    def refresh_market_tick(self) -> None:
        """Called periodically by background poller to update Funds, Chains, Quantum, Gamma & Live Position."""
        funds = sahi_core.get_sahi_funds(ttl_sec=15.0)
        with self._lock:
            self._reset_if_new_day_locked()
            self.funds = funds

        for sym in ("NIFTY", "SENSEX"):
            try:
                ltp_ttl = 1.5 if sym == self.config["active_symbol"] else 6.0
                ch = sahi_core.fetch_option_chain(sym, ltp_ttl_sec=ltp_ttl)
            except Exception as exc:
                ch = sahi_core.get_cached_chain(sym)
                if ch:
                    ch["cacheGuard"] = f"FALLBACK ({type(exc).__name__})"
            if ch:
                spot = float(ch.get("spotLtp") or 0.0)
                with self._lock:
                    self.chains[sym] = ch
                    if spot > 0:
                        self.spot_history[sym].append(
                            {"ts": time.time(), "spot": spot, "vwap": self.quantum_cards[sym].get("vwap", spot)}
                        )
                    vix_sh = bool(self.config["vix_shield"])
                    sh_filters = dict(self.config["shield_filters"])
                    q_card = quantum_v3.evaluate_index_quantum(
                        sym,
                        ch,
                        list(self.spot_history[sym]),
                        vix_shield=vix_sh,
                        iv_tracker=self.iv_tracker,
                        shield_filters=sh_filters,
                        synthetic_lead=bool(self.config.get("synthetic_lead", False)),
                        oi_velocity=bool(self.config.get("oi_velocity", False)),
                    )
                    self.quantum_cards[sym] = q_card
                    self.gamma_status[sym] = gamma_blast.evaluate_gamma_blast(
                        sym, q_card, vix_shield=vix_sh
                    )

        # Update active position LTP & trailing SL, and evaluate auto-entry if Agent is ON
        self._tick_position_and_auto_entry()

    def _tick_position_and_auto_entry(self) -> None:
        with self._lock:
            pos = dict(self.active_position) if self.active_position else None

        if pos:
            # Auto-reconcile if position was manually exited directly in the Sahi app
            sync = sahi_core.check_contract_open_in_sahi(pos["contract"], ttl_sec=8.0)
            if sync.get("checked") and not sync.get("is_open"):
                with self._lock:
                    if self.active_position and self.active_position["contract"] == pos["contract"]:
                        self._close_synced_position_locked(pos, sync)
                return

            iid = int(pos.get("instrument_id") or 0)
            ltp_map = sahi_core.get_live_ltp([iid]) if iid else {}
            live_ltp = ltp_map.get(iid, 0.0)
            if live_ltp <= 0:
                # Fallback from active chain
                ch = self.chains.get(pos["symbol"])
                if ch:
                    lkey = "callLtp" if pos["opt_type"] == "CE" else "putLtp"
                    row = next((r for r in (ch.get("strikes") or []) if int(r["strike"]) == int(pos["strike"])), None)
                    if row:
                        live_ltp = float(row.get(lkey) or 0.0)
            if live_ltp > 0:
                with self._lock:
                    if self.active_position:
                        be_on = bool(self.config.get("breakeven_lock", False))
                        ts_on = bool(self.config.get("time_stop_exit", False))
                        updated, exit_reason = gamma_blast.update_trailing_sl(
                            self.active_position,
                            live_ltp,
                            breakeven_lock=be_on,
                            time_stop_exit=ts_on,
                        )
                        self.active_position = updated
                if exit_reason and self.config.get("agent_enabled"):
                    self.exit_position(reason=exit_reason)
            return

        # No active position: check Auto Agent entry
        with self._lock:
            if not self.config["agent_enabled"]:
                return
            now_ep = time.time()
            if (now_ep - self._last_auto_entry_ts) < 20.0:
                return
            if self._last_exit_ts > 0 and (now_ep - self._last_exit_ts) < 60.0:
                return
            avail = float(self.funds.get("available_equity_fno") or 0.0)
            if not self.funds.get("ok") or avail < 200.0:
                return

            # Auto-entry index selection (SENSEX Only, NIFTY Only, or Both)
            amode = str(self.config.get("auto_symbol_mode") or "SENSEX").upper()
            if amode == "SENSEX":
                order_syms = ["SENSEX"]
            elif amode == "NIFTY":
                order_syms = ["NIFTY"]
            else:
                order_syms = [self.config["active_symbol"], "SENSEX" if self.config["active_symbol"] == "NIFTY" else "NIFTY"]
            chosen = None
            for sym in order_syms:
                q = self.quantum_cards.get(sym) or {}
                g = self.gamma_status.get(sym) or {}
                ch = self.chains.get(sym)
                if not ch:
                    continue

                # Step 1: Quantum Engine (Market Category, Regime & Conviction)
                sig_dir = None
                sig_src = None
                if self.config["quantum_enabled"] and str(q.get("verdict", "")).startswith("QUANTUM_BUY_"):
                    sig_dir = q.get("direction")
                    sig_src = "QUANTUM"

                # Step 2: Gamma Blast (Coiled-Spring Breakout confirmation / trigger)
                if self.config["gamma_enabled"] and g.get("ready") and g.get("signal") in ("CE", "PE"):
                    if sig_dir is None or sig_dir == g.get("signal"):
                        sig_dir = g["signal"]
                        sig_src = "GAMMA_BLAST"

                if not sig_dir:
                    continue

                # Step 3a: Alpha Alignment Check (if both Synth Lead & OI Velocity are ON and both oppose, skip)
                if self.config.get("synthetic_lead") and self.config.get("oi_velocity"):
                    opp = "PE" if sig_dir == "CE" else "CE"
                    if q.get("synth_dir") == opp and q.get("oi_vel_dir") == opp:
                        continue

                # Step 5: Final VIX Shield Gate (must have zero active shield blocks before passing entry)
                if q.get("active_blocks"):
                    continue

                chosen = (sym, ch, sig_dir, sig_src)
                break

        if chosen:
            sym, ch, sig_dir, sig_src = chosen
            # Step 3b: Strike Selection (APC / Strike Mode / Greeks Strike Picker)
            inst_sample = next((r for r in (ch.get("strikes") or []) if r.get("callInstrumentId")), None)
            sample_iid = int(inst_sample["callInstrumentId"]) if inst_sample else 0
            lsize = sahi_core.get_instrument_info(sym, sample_iid)["lot_size"] if sample_iid else None
            pick = gamma_blast.select_strike(
                symbol=sym,
                chain=ch,
                opt_type=sig_dir,
                available_equity_fno=avail,
                lot_mode=self.config["lot_mode"],
                strike_mode=self.config["strike_mode"],
                lot_size=lsize,
                greeks_picker=bool(self.config.get("greeks_picker", False)),
            )
            # Step 4: Execution (Pullback / Speed Chaser + BE Lock / T1 P&L Lock)
            if pick:
                self._execute_live_buy(
                    symbol=sym,
                    strike=pick["strike"],
                    opt_type=sig_dir,
                    instrument_id=pick["instrument_id"],
                    ltp=pick["ltp"],
                    lots=pick["lots"],
                    qty=pick["qty"],
                    source=sig_src,
                )

    def _compute_order_qty(self, symbol: str, instrument_id: int, ltp: float) -> Dict[str, Any]:
        info = sahi_core.get_instrument_info(symbol, instrument_id)
        lot_size = int(info["lot_size"])
        lmode = str(self.config.get("lot_mode", "1")).upper()
        avail = float(self.funds.get("available_equity_fno") or 0.0)
        if lmode in ("1", "2", "3", "4", "5"):
            lots = int(lmode)
        else:
            # AUTO = As per Capital
            if avail <= 0 or ltp <= 0:
                lots = 1
            else:
                lots = max(1, int((avail * 0.95) // (ltp * lot_size)))
        return {"lots": lots, "lot_size": lot_size, "qty": lots * lot_size, "trading_symbol": info["symbol"]}

    def manual_buy(
        self, symbol: str, strike: int, opt_type: str, instrument_id: int, ltp: float
    ) -> Dict[str, Any]:
        """Direct Sahi Live Manual Buy. Never opens a fake position on Sahi rejection."""
        with self._lock:
            if self.active_position is not None:
                return {
                    "ok": False,
                    "error": f"Active position already open ({self.active_position['contract']}). Exit first.",
                }
            # Refresh live funds before placing manual order
            self.funds = sahi_core.get_sahi_funds(ttl_sec=5.0)
            qinfo = self._compute_order_qty(symbol, instrument_id, ltp)

        return self._execute_live_buy(
            symbol=symbol,
            strike=int(strike),
            opt_type=str(opt_type).upper(),
            instrument_id=int(instrument_id),
            ltp=float(ltp),
            lots=qinfo["lots"],
            qty=qinfo["qty"],
            source="MANUAL",
        )

    def _execute_live_buy(
        self,
        symbol: str,
        strike: int,
        opt_type: str,
        instrument_id: int,
        ltp: float,
        lots: int,
        qty: int,
        source: str,
    ) -> Dict[str, Any]:
        order_limit_px = float(ltp)
        if self.config.get("pullback_entry") and order_limit_px > 0:
            order_limit_px = round(max(0.05, order_limit_px * 0.97), 2)

        res = sahi_core.place_live_order(
            symbol_root=symbol,
            instrument_id=instrument_id,
            txn_type="B",
            qty=qty,
            limit_price=order_limit_px,
            order_chaser=bool(self.config.get("order_chaser", False)),
        )
        now_str = sahi_core.ist_now().strftime("%H:%M:%S")
        with self._lock:
            self._last_auto_entry_ts = time.time()
            if not res.get("ok"):
                err_msg = str(res.get("error") or "Sahi rejected order")
                self.last_order_info = {
                    "order_id": res.get("order_id") or "--",
                    "status": res.get("status") or "REJECTED",
                    "symbol": res.get("symbol") or f"{symbol} {strike} {opt_type}",
                    "error": err_msg,
                    "time": now_str,
                }
                return {"ok": False, "error": err_msg, "order": self.last_order_info}

            fill_px = float(res.get("avg_price") or 0.0) or float(ltp)
            targets = gamma_blast.compute_sl_targets(fill_px, source=source)
            contract = res.get("symbol") or f"{symbol} {strike} {opt_type}"
            self.active_position = {
                "symbol": symbol,
                "contract": contract,
                "strike": int(strike),
                "opt_type": opt_type,
                "instrument_id": int(instrument_id),
                "lots": int(lots),
                "qty": int(qty),
                "entry_ltp": round(fill_px, 2),
                "live_ltp": round(fill_px, 2),
                "peak_ltp": round(fill_px, 2),
                "sl": targets["sl"],
                "t1": targets["t1"],
                "t2": targets["t2"],
                "pnl": 0.0,
                "source": source,
                "order_id": res.get("order_id") or "--",
                "entry_time": now_str,
                "entry_ts": time.time(),
            }
            self.last_order_info = {
                "order_id": res.get("order_id") or "--",
                "status": res.get("status") or "PLACED",
                "symbol": contract,
                "error": None,
                "time": now_str,
            }
            # Refresh funds after trade
            self.funds = sahi_core.get_sahi_funds(ttl_sec=0.0, force=True)
            return {"ok": True, "position": dict(self.active_position), "order": self.last_order_info}

    def _close_synced_position_locked(self, pos: Dict[str, Any], sync: Dict[str, Any]) -> Dict[str, Any]:
        now_str = sahi_core.ist_now().strftime("%H:%M:%S")
        exit_px = float(sync.get("exit_price") or 0.0) or float(pos.get("live_ltp") or pos["entry_ltp"])
        if sync.get("realized_pnl") is not None:
            trade_pnl = round(float(sync["realized_pnl"]), 2)
        else:
            trade_pnl = round((exit_px - float(pos["entry_ltp"])) * int(pos["qty"]), 2)
        self.realized_pnl = round(self.realized_pnl + trade_pnl, 2)
        self.active_position = None
        self._last_exit_ts = time.time()
        self.last_order_info = {
            "order_id": pos.get("order_id") or "--",
            "status": "EXITED (Sahi App Sync)",
            "symbol": pos["contract"],
            "error": None,
            "time": now_str,
        }
        self.funds = sahi_core.get_sahi_funds(ttl_sec=0.0, force=True)
        return {"ok": True, "exit_price": exit_px, "trade_pnl": trade_pnl, "today_pnl": self.realized_pnl, "synced": True}

    def exit_position(self, reason: str = "MANUAL_EXIT") -> Dict[str, Any]:
        """Direct Sahi Live Exit of the active live position."""
        with self._lock:
            pos = dict(self.active_position) if self.active_position else None
        if not pos:
            return {"ok": False, "error": "No active live position to exit."}

        res = sahi_core.place_live_order(
            symbol_root=pos["symbol"],
            instrument_id=int(pos["instrument_id"]),
            txn_type="S",
            qty=int(pos["qty"]),
            limit_price=float(pos.get("live_ltp") or pos.get("entry_ltp") or 0.0),
            order_chaser=bool(self.config.get("order_chaser", False)),
        )
        now_str = sahi_core.ist_now().strftime("%H:%M:%S")
        if not res.get("ok"):
            # Check if user already exited directly in the Sahi app
            sync = sahi_core.check_contract_open_in_sahi(pos["contract"], ttl_sec=0.0)
            if sync.get("checked") and not sync.get("is_open"):
                with self._lock:
                    if self.active_position:
                        return self._close_synced_position_locked(pos, sync)

        with self._lock:
            if not res.get("ok"):
                err_msg = str(res.get("error") or "Sahi exit order rejected")
                self.last_order_info = {
                    "order_id": res.get("order_id") or "--",
                    "status": res.get("status") or "EXIT_REJECTED",
                    "symbol": pos["contract"],
                    "error": err_msg,
                    "time": now_str,
                }
                return {"ok": False, "error": err_msg, "order": self.last_order_info}

            exit_px = float(res.get("avg_price") or 0.0) or float(pos.get("live_ltp") or pos["entry_ltp"])
            trade_pnl = round((exit_px - float(pos["entry_ltp"])) * int(pos["qty"]), 2)
            self.realized_pnl = round(self.realized_pnl + trade_pnl, 2)
            self.active_position = None
            self._last_exit_ts = time.time()
            self.last_order_info = {
                "order_id": res.get("order_id") or "--",
                "status": f"EXITED ({reason})",
                "symbol": pos["contract"],
                "error": None,
                "time": now_str,
            }
            self.funds = sahi_core.get_sahi_funds(ttl_sec=0.0, force=True)
            return {"ok": True, "exit_price": exit_px, "trade_pnl": trade_pnl, "today_pnl": self.realized_pnl}

    def _get_git_pipeline_info(self) -> Dict[str, str]:
        if self._git_meta is not None:
            return self._git_meta
        branch = "main"
        commit = "--"
        last_pull = "--"
        try:
            branch = (
                subprocess.check_output(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=BASE_DIR, stderr=subprocess.DEVNULL)
                .decode()
                .strip()
            )
            commit = (
                subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=BASE_DIR, stderr=subprocess.DEVNULL)
                .decode()
                .strip()
            )
            last_pull = (
                subprocess.check_output(["git", "log", "-1", "--format=%cd", "--date=short"], cwd=BASE_DIR, stderr=subprocess.DEVNULL)
                .decode()
                .strip()
            )
        except Exception:
            pass
        self._git_meta = {"branch": branch, "commit": commit, "last_pull": last_pull}
        return self._git_meta

    def get_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            active_sym = self.config["active_symbol"]
            unrealized = float(self.active_position.get("pnl") or 0.0) if self.active_position else 0.0
            today_pnl = round(self.realized_pnl + unrealized, 2)
            sahi_st = sahi_core.get_sahi_status()
            active_chain = self.chains.get(active_sym)
            git_info = self._get_git_pipeline_info()

            uptime_sec = int(time.time() - self.start_ts)
            h, rem = divmod(uptime_sec, 3600)
            m, s = divmod(rem, 60)

            nifty_ok = bool(self.chains.get("NIFTY"))
            sensex_ok = bool(self.chains.get("SENSEX"))
            feed_ok = nifty_ok or sensex_ok

            pipeline = {
                "connected_count": sum([
                    1,  # GitHub Repo
                    1,  # Cloud VM
                    1 if sahi_st.get("connected") else 0,
                    1 if feed_ok else 0,
                    1 if self.config["quantum_enabled"] else 0,
                    1 if self.config["gamma_enabled"] else 0,
                    1 if sahi_st.get("connected") else 0,
                ]),
                "total": 7,
                "github": git_info,
                "vm": {
                    "ip": sahi_st.get("static_ip", "35.200.252.151"),
                    "nginx": "OK",
                    "backend": "RUNNING",
                    "uptime": f"{h:02d}:{m:02d}:{s:02d}",
                },
                "sahi": sahi_st,
                "feed": {
                    "ok": feed_ok,
                    "nifty_strikes": len((self.chains.get("NIFTY") or {}).get("strikes") or []),
                    "sensex_strikes": len((self.chains.get("SENSEX") or {}).get("strikes") or []),
                    "last_tick": (active_chain or {}).get("updatedAt", "--"),
                    "cache_guard": (active_chain or {}).get("cacheGuard", "STANDBY"),
                },
                "quantum": {
                    "enabled": self.config["quantum_enabled"],
                    "status": "ACTIVE" if self.config["quantum_enabled"] else "PAUSED",
                    "nifty_regime": self.quantum_cards["NIFTY"].get("regime", "--"),
                    "sensex_regime": self.quantum_cards["SENSEX"].get("regime", "--"),
                },
                "gamma": {
                    "enabled": self.config["gamma_enabled"],
                    "status": "ACTIVE" if self.config["gamma_enabled"] else "PAUSED",
                    "nifty_reason": self.gamma_status["NIFTY"].get("reason", "--"),
                    "sensex_reason": self.gamma_status["SENSEX"].get("reason", "--"),
                },
                "execution": self.last_order_info,
            }

            return {
                "timestamp": sahi_core.ist_now().strftime("%H:%M:%S IST"),
                "config": dict(self.config),
                "funds": dict(self.funds),
                "today_pnl": today_pnl,
                "realized_pnl": self.realized_pnl,
                "unrealized_pnl": unrealized,
                "index_cards": {
                    "NIFTY": dict(self.quantum_cards["NIFTY"]),
                    "SENSEX": dict(self.quantum_cards["SENSEX"]),
                },
                "gamma_status": {
                    "NIFTY": dict(self.gamma_status["NIFTY"]),
                    "SENSEX": dict(self.gamma_status["SENSEX"]),
                },
                "active_chain": active_chain,
                "active_position": dict(self.active_position) if self.active_position else None,
                "last_order": dict(self.last_order_info),
                "pipeline": pipeline,
            }
