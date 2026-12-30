"""Layer 1 — Standalone Sahi Live Core HTTP Server & Poller.

Pure Layer 1 (NO Quantum / Gamma / Auto-Agent dependency):
  - Sahi API Auth (Static IP 35.200.252.151) & Real Live Balance (`available_equity_fno`)
  - NIFTY & SENSEX Live Spot + 25-Strike Option Chain (rate-limit cache fallback)
  - Direct Sahi Live Manual Buy & Exit (never opens fake/virtual positions on rejection)
"""

from __future__ import annotations

import argparse
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional

import sahi_core

BASE_DIR = Path(__file__).resolve().parent
DASHBOARD_HTML = BASE_DIR / "dashboard.html"


class Layer1CoreState:
    """Thread-safe state for Layer 1 Sahi Live Core."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.start_ts = time.time()
        self.active_symbol: str = "NIFTY"
        self.lot_mode: str = "1"  # "1", "2", "3", "4", "AUTO" (As per Capital)

        self.funds: Dict[str, Any] = {
            "ok": False,
            "available_equity_fno": 0.0,
            "error": "Connecting to Sahi...",
        }
        self.chains: Dict[str, Optional[Dict[str, Any]]] = {"NIFTY": None, "SENSEX": None}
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

    def _reset_if_new_day_locked(self) -> None:
        today = sahi_core.ist_now().strftime("%Y-%m-%d")
        if today != self.last_trade_date:
            self.last_trade_date = today
            self.realized_pnl = 0.0

    def update_config(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            if "active_symbol" in updates:
                self.active_symbol = "SENSEX" if "SENSEX" in str(updates["active_symbol"]).upper() else "NIFTY"
            if "lot_mode" in updates:
                lm = str(updates["lot_mode"]).upper()
                if lm in ("1", "2", "3", "4", "AUTO"):
                    self.lot_mode = lm
            return {"active_symbol": self.active_symbol, "lot_mode": self.lot_mode}

    def refresh_market_tick(self) -> None:
        funds = sahi_core.get_sahi_funds(ttl_sec=15.0)
        with self._lock:
            self._reset_if_new_day_locked()
            self.funds = funds

        for sym in ("NIFTY", "SENSEX"):
            try:
                ch = sahi_core.fetch_option_chain(sym)
            except Exception as exc:
                ch = sahi_core.get_cached_chain(sym)
                if ch:
                    ch["cacheGuard"] = f"FALLBACK ({type(exc).__name__})"
            if ch:
                with self._lock:
                    self.chains[sym] = ch

        # Update active live position LTP if open
        with self._lock:
            pos = dict(self.active_position) if self.active_position else None
        if pos:
            iid = int(pos.get("instrument_id") or 0)
            ltp_map = sahi_core.get_live_ltp([iid]) if iid else {}
            live_ltp = ltp_map.get(iid, 0.0)
            if live_ltp <= 0:
                ch = self.chains.get(pos["symbol"])
                if ch:
                    lkey = "callLtp" if pos["opt_type"] == "CE" else "putLtp"
                    row = next((r for r in (ch.get("strikes") or []) if int(r["strike"]) == int(pos["strike"])), None)
                    if row:
                        live_ltp = float(row.get(lkey) or 0.0)
            if live_ltp > 0:
                with self._lock:
                    if self.active_position:
                        entry = float(self.active_position["entry_ltp"])
                        qty = int(self.active_position["qty"])
                        self.active_position["live_ltp"] = round(live_ltp, 2)
                        self.active_position["pnl"] = round((live_ltp - entry) * qty, 2)

    def manual_buy(
        self, symbol: str, strike: int, opt_type: str, instrument_id: int, ltp: float
    ) -> Dict[str, Any]:
        """Direct Sahi Live Manual Buy. Never opens a fake position on Sahi rejection."""
        sym = "SENSEX" if "SENSEX" in str(symbol).upper() else "NIFTY"
        ot = "CE" if str(opt_type).upper().startswith("C") else "PE"

        with self._lock:
            if self.active_position is not None:
                return {
                    "ok": False,
                    "error": f"Active position already open ({self.active_position['contract']}). Exit first.",
                }
            self.funds = sahi_core.get_sahi_funds(ttl_sec=5.0)
            avail = float(self.funds.get("available_equity_fno") or 0.0)
            info = sahi_core.get_instrument_info(sym, int(instrument_id))
            lot_size = int(info["lot_size"])
            if self.lot_mode in ("1", "2", "3", "4"):
                lots = int(self.lot_mode)
            else:
                lots = max(1, int((avail * 0.95) // (ltp * lot_size))) if (avail > 0 and ltp > 0) else 1
            qty = lots * lot_size

        res = sahi_core.place_live_order(
            symbol_root=sym,
            instrument_id=int(instrument_id),
            txn_type="B",
            qty=qty,
        )
        now_str = sahi_core.ist_now().strftime("%H:%M:%S")
        with self._lock:
            if not res.get("ok"):
                err_msg = str(res.get("error") or "Sahi rejected order")
                self.last_order_info = {
                    "order_id": res.get("order_id") or "--",
                    "status": res.get("status") or "REJECTED",
                    "symbol": res.get("symbol") or f"{sym} {strike} {ot}",
                    "error": err_msg,
                    "time": now_str,
                }
                return {"ok": False, "error": err_msg, "order": self.last_order_info}

            fill_px = float(res.get("avg_price") or 0.0) or float(ltp)
            contract = res.get("symbol") or f"{sym} {strike} {ot}"
            self.active_position = {
                "symbol": sym,
                "contract": contract,
                "strike": int(strike),
                "opt_type": ot,
                "instrument_id": int(instrument_id),
                "lots": int(lots),
                "qty": int(qty),
                "entry_ltp": round(fill_px, 2),
                "live_ltp": round(fill_px, 2),
                "pnl": 0.0,
                "order_id": res.get("order_id") or "--",
                "entry_time": now_str,
            }
            self.last_order_info = {
                "order_id": res.get("order_id") or "--",
                "status": res.get("status") or "PLACED",
                "symbol": contract,
                "error": None,
                "time": now_str,
            }
            self.funds = sahi_core.get_sahi_funds(ttl_sec=0.0, force=True)
            return {"ok": True, "position": dict(self.active_position), "order": self.last_order_info}

    def exit_position(self) -> Dict[str, Any]:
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
        )
        now_str = sahi_core.ist_now().strftime("%H:%M:%S")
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
            self.last_order_info = {
                "order_id": res.get("order_id") or "--",
                "status": "EXITED",
                "symbol": pos["contract"],
                "error": None,
                "time": now_str,
            }
            self.funds = sahi_core.get_sahi_funds(ttl_sec=0.0, force=True)
            return {"ok": True, "exit_price": exit_px, "trade_pnl": trade_pnl, "today_pnl": self.realized_pnl}

    def get_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            unrealized = float(self.active_position.get("pnl") or 0.0) if self.active_position else 0.0
            today_pnl = round(self.realized_pnl + unrealized, 2)
            sahi_st = sahi_core.get_sahi_status()

            def _idx_summary(sym: str) -> Dict[str, Any]:
                ch = self.chains.get(sym) or {}
                return {
                    "symbol": sym,
                    "spot": float(ch.get("spotLtp") or 0.0),
                    "expiry": ch.get("expiry", "--"),
                    "pcr": ch.get("pcr", 0.0),
                    "max_pain": ch.get("maxPain", 0),
                    "call_wall": ch.get("maxCallOiStrike", 0),
                    "put_wall": ch.get("maxPutOiStrike", 0),
                    "updated_at": ch.get("updatedAt", "--"),
                    "cache_guard": ch.get("cacheGuard", "STANDBY"),
                }

            return {
                "timestamp": sahi_core.ist_now().strftime("%H:%M:%S IST"),
                "layer": "LAYER_1_CORE",
                "config": {
                    "execution_mode": "LIVE_ONLY",
                    "active_symbol": self.active_symbol,
                    "lot_mode": self.lot_mode,
                },
                "funds": dict(self.funds),
                "today_pnl": today_pnl,
                "sahi_status": sahi_st,
                "index_cards": {
                    "NIFTY": _idx_summary("NIFTY"),
                    "SENSEX": _idx_summary("SENSEX"),
                },
                "active_chain": self.chains.get(self.active_symbol),
                "active_position": dict(self.active_position) if self.active_position else None,
                "last_order": dict(self.last_order_info),
            }


class Layer1RequestHandler(BaseHTTPRequestHandler):
    state: Layer1CoreState = None  # type: ignore

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, code: int, payload: Dict[str, Any]) -> None:
        raw = json.dumps(payload, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, path: Path) -> None:
        if not path.exists():
            self.send_error(404, "dashboard.html not found")
            return
        raw = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def do_GET(self) -> None:
        path = self.path.split("?")[0]
        if path in ("/", "/dashboard.html", "/index.html"):
            self._send_html(DASHBOARD_HTML)
        elif path == "/api/snapshot":
            self._send_json(200, self.state.get_snapshot())
        elif path == "/api/health":
            self._send_json(200, {"ok": True, "layer": "LAYER_1_CORE", "sahi": sahi_core.get_sahi_status()})
        else:
            self._send_json(404, {"ok": False, "error": "Not found"})

    def do_POST(self) -> None:
        path = self.path.split("?")[0]
        body = self._read_json_body()

        if path == "/api/config":
            cfg = self.state.update_config(body)
            self._send_json(200, {"ok": True, "config": cfg})
        elif path == "/api/order/buy":
            res = self.state.manual_buy(
                symbol=str(body.get("symbol") or "NIFTY"),
                strike=int(body.get("strike") or 0),
                opt_type=str(body.get("opt_type") or "CE"),
                instrument_id=int(body.get("instrument_id") or 0),
                ltp=float(body.get("ltp") or 0.0),
            )
            self._send_json(200 if res.get("ok") else 400, res)
        elif path == "/api/order/exit":
            res = self.state.exit_position()
            self._send_json(200 if res.get("ok") else 400, res)
        elif path == "/api/funds/refresh":
            funds = sahi_core.get_sahi_funds(ttl_sec=0.0, force=True)
            with self.state._lock:
                self.state.funds = funds
            self._send_json(200, {"ok": True, "funds": funds})
        else:
            self._send_json(404, {"ok": False, "error": "Not found"})


def _poller_loop(state: Layer1CoreState, stop_evt: threading.Event) -> None:
    while not stop_evt.is_set():
        try:
            state.refresh_market_tick()
        except Exception:
            pass
        stop_evt.wait(4.0)


def main() -> None:
    parser = argparse.ArgumentParser(description="v2 Sahi Live Trading System — Layer 1 Core")
    parser.add_argument("--port", type=int, default=int(os.getenv("PORT", "8787") or "8787"))
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    state = Layer1CoreState()
    Layer1RequestHandler.state = state

    stop_evt = threading.Event()
    poller = threading.Thread(target=_poller_loop, args=(state, stop_evt), daemon=True)
    poller.start()

    server = ThreadingHTTPServer(("0.0.0.0", args.port), Layer1RequestHandler)
    print(f"[Sahi Live v2 · Layer 1 Core] Serving on http://0.0.0.0:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_evt.set()
        server.server_close()


if __name__ == "__main__":
    main()
