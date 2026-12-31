"""Layer 1 + Layer 2 HTTP Server & Poller for v2 Sahi Live Trading System.

Links Layer 1 (`sahi_core.py`) with Layer 2 (`agent.py` -> `quantum_v3.py` + `gamma_blast.py`).
"""

from __future__ import annotations

import argparse
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict

from agent import LiveAgent
import sahi_core

BASE_DIR = Path(__file__).resolve().parent
DASHBOARD_HTML = BASE_DIR / "dashboard.html"


class LiveRequestHandler(BaseHTTPRequestHandler):
    agent: LiveAgent = None  # type: ignore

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
            self._send_json(200, self.agent.get_snapshot())
        elif path == "/api/health":
            self._send_json(
                200,
                {
                    "ok": True,
                    "layer": "LAYER_1_AND_2",
                    "mode": "LIVE_ONLY",
                    "sahi": sahi_core.get_sahi_status(),
                },
            )
        else:
            self._send_json(404, {"ok": False, "error": "Not found"})

    def do_POST(self) -> None:
        path = self.path.split("?")[0]
        body = self._read_json_body()

        if path in ("/api/agent/config", "/api/config"):
            cfg = self.agent.update_config(body)
            self._send_json(200, {"ok": True, "config": cfg})
        elif path == "/api/order/buy":
            res = self.agent.manual_buy(
                symbol=str(body.get("symbol") or "NIFTY").upper(),
                strike=int(body.get("strike") or 0),
                opt_type=str(body.get("opt_type") or "CE").upper(),
                instrument_id=int(body.get("instrument_id") or 0),
                ltp=float(body.get("ltp") or 0.0),
            )
            self._send_json(200 if res.get("ok") else 400, res)
        elif path == "/api/order/exit":
            reason = str(body.get("reason") or "MANUAL_EXIT")
            res = self.agent.exit_position(reason=reason)
            self._send_json(200 if res.get("ok") else 400, res)
        elif path == "/api/funds/refresh":
            funds = sahi_core.get_sahi_funds(ttl_sec=0.0, force=True)
            with self.agent._lock:
                self.agent.funds = funds
            self._send_json(200, {"ok": True, "funds": funds})
        else:
            self._send_json(404, {"ok": False, "error": "Not found"})


def _poller_loop(agent: LiveAgent, stop_evt: threading.Event) -> None:
    while not stop_evt.is_set():
        try:
            agent.refresh_market_tick()
        except Exception:
            pass
        stop_evt.wait(1.5)


def main() -> None:
    parser = argparse.ArgumentParser(description="v2 Sahi Live Trading System (Layer 1 + Layer 2)")
    parser.add_argument("--port", type=int, default=int(os.getenv("PORT", "8000") or "8000"))
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--auto-trade", action="store_true")
    args = parser.parse_args()

    agent = LiveAgent()
    if args.auto_trade:
        agent.update_config({"agent_enabled": True})

    LiveRequestHandler.agent = agent
    stop_evt = threading.Event()
    poller = threading.Thread(target=_poller_loop, args=(agent, stop_evt), daemon=True)
    poller.start()

    server = ThreadingHTTPServer(("0.0.0.0", args.port), LiveRequestHandler)
    print(f"[Sahi Live v2] Serving on http://0.0.0.0:{args.port} (LIVE_ONLY · Layer 1+2)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_evt.set()
        server.server_close()


if __name__ == "__main__":
    main()
