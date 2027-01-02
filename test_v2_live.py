"""Verification tests for v2 Sahi Live Trading System (Layer 1 & Layer 2)."""

import json
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch
from urllib.request import Request, urlopen
from urllib.error import HTTPError

import agent as agent_mod
import gamma_blast
import quantum_v3
import sahi_core
import server as server_mod


def _mock_chain(symbol: str = "NIFTY", spot: float = 24000.0) -> dict:
    step = 100 if symbol == "SENSEX" else 50
    strikes = []
    for i in range(-12, 13):
        st = int(spot + i * step)
        ce_ltp = max(2.5, round(150.0 - i * 11.0, 2))
        pe_ltp = max(2.5, round(150.0 + i * 11.0, 2))
        strikes.append({
            "strike": st,
            "callOi": 100000 + max(0, i) * 15000,
            "callOiChg": -5000 if i == 2 else 1200,
            "callLtp": ce_ltp,
            "callInstrumentId": 100000 + st,
            "putOi": 100000 + max(0, -i) * 15000,
            "putOiChg": 2000,
            "putLtp": pe_ltp,
            "putInstrumentId": 200000 + st,
        })
    return {
        "symbol": symbol,
        "expiry": "2026-12-31",
        "pcr": 1.12,
        "maxCallOiStrike": int(spot + 4 * step),
        "maxPutOiStrike": int(spot - 4 * step),
        "maxPain": int(spot),
        "spotLtp": spot,
        "updatedAt": "14:15:00",
        "strikes": strikes,
        "strikeCount": len(strikes),
        "cacheGuard": "LIVE_CHAIN",
    }


class TestV2SahiLive(unittest.TestCase):
    def test_strict_live_defaults(self) -> None:
        ag = agent_mod.LiveAgent()
        cfg = ag.config
        self.assertEqual(cfg["execution_mode"], "LIVE_ONLY")
        self.assertEqual(cfg["lot_mode"], "1")
        self.assertEqual(cfg["strike_mode"], "OTM")
        self.assertFalse(cfg["vix_shield"])
        self.assertEqual(cfg["daily_profit_goal"], 0)
        self.assertEqual(cfg["max_daily_loss"], 0)

    def test_vix_shield_off_bypasses_all_10_guards(self) -> None:
        ch = _mock_chain("NIFTY", 24000.0)
        # Create choppy ping-pong spot history
        hist = [{"ts": 1000.0 + i * 10, "spot": 24000.0 + (15.0 if i % 2 == 0 else -15.0), "vwap": 24000.0} for i in range(20)]
        q_off = quantum_v3.evaluate_index_quantum("NIFTY", ch, hist, vix_shield=False)
        q_on = quantum_v3.evaluate_index_quantum("NIFTY", ch, hist, vix_shield=True)
        self.assertEqual(q_off["active_blocks"], [])
        self.assertTrue(len(q_on["active_blocks"]) >= 1)

    def test_gamma_blast_strike_picker_12_steps_min_2_inr(self) -> None:
        ch = _mock_chain("NIFTY", 24000.0)
        # Small live balance ₹2,500 -> must still find an affordable OTM strike >= ₹2.00 within ±12 steps!
        pick = gamma_blast.select_strike(
            symbol="NIFTY",
            chain=ch,
            opt_type="CE",
            available_equity_fno=2500.0,
            lot_mode="1",
            strike_mode="OTM",
            lot_size=75,
        )
        self.assertIsNotNone(pick)
        self.assertGreaterEqual(pick["ltp"], 2.0)
        self.assertLessEqual(pick["est_cost"], 2500.0)
        self.assertEqual(pick["lots"], 1)

    def test_manual_buy_never_creates_fake_position_on_sahi_rejection(self) -> None:
        ag = agent_mod.LiveAgent()
        with patch.object(sahi_core, "get_sahi_funds", return_value={"ok": True, "available_equity_fno": 5000.0}), \
             patch.object(sahi_core, "get_instrument_info", return_value={"symbol": "NIFTY26DEC24200CE", "segment": "NFO", "lot_size": 75}), \
             patch.object(sahi_core, "place_live_order", return_value={"ok": False, "error": "Insufficient margin: required ₹8500, available ₹5000", "status": "REJECTED", "order_id": "261230001"}):
            res = ag.manual_buy("NIFTY", 24200, "CE", 124200, 113.0)
            self.assertFalse(res["ok"])
            self.assertIn("Insufficient margin", res["error"])
            self.assertIsNone(ag.active_position)

    def test_http_server_snapshot_and_config(self) -> None:
        ag = agent_mod.LiveAgent()
        ag.chains["NIFTY"] = _mock_chain("NIFTY", 24000.0)
        ag.chains["SENSEX"] = _mock_chain("SENSEX", 81500.0)
        server_mod.LiveRequestHandler.agent = ag
        srv = ThreadingHTTPServer(("127.0.0.1", 0), server_mod.LiveRequestHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with urlopen(f"http://127.0.0.1:{port}/api/snapshot", timeout=3) as r:
                snap = json.loads(r.read().decode())
                self.assertEqual(snap["config"]["execution_mode"], "LIVE_ONLY")
                self.assertEqual(len(snap["active_chain"]["strikes"]), 25)
                self.assertEqual(snap["pipeline"]["total"], 7)

            req = Request(
                f"http://127.0.0.1:{port}/api/agent/config",
                data=json.dumps({"vix_shield": True, "lot_mode": "2", "strike_mode": "ATM"}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req, timeout=3) as r:
                cfg_res = json.loads(r.read().decode())
                self.assertTrue(cfg_res["config"]["vix_shield"])
                self.assertEqual(cfg_res["config"]["lot_mode"], "2")
                self.assertEqual(cfg_res["config"]["strike_mode"], "ATM")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_sahi_app_manual_exit_auto_sync(self) -> None:
        ag = agent_mod.LiveAgent()
        ag.active_position = {
            "symbol": "NIFTY",
            "contract": "NIFTY05JAN27P24500",
            "strike": 24500,
            "opt_type": "PE",
            "instrument_id": 2164170,
            "lots": 1,
            "qty": 65,
            "entry_ltp": 12.25,
            "live_ltp": 14.35,
            "peak_ltp": 14.45,
            "sl": 8.57,
            "t1": 17.15,
            "t2": 25.73,
            "pnl": 136.5,
            "source": "GAMMA_BLAST",
            "order_id": "26123106003015555843",
        }
        with patch.object(sahi_core, "check_contract_open_in_sahi", return_value={"checked": True, "is_open": False, "exit_price": 14.25, "realized_pnl": 130.0}), \
             patch.object(sahi_core, "get_sahi_funds", return_value={"ok": True, "available_equity_fno": 1082.6}):
            ag._tick_position_and_auto_entry()
            self.assertIsNone(ag.active_position)
            self.assertEqual(ag.realized_pnl, 130.0)
            self.assertEqual(ag.last_order_info["status"], "EXITED (Sahi App Sync)")

    def test_individual_shield_filter_toggle(self) -> None:
        ag = agent_mod.LiveAgent()
        cfg = ag.update_config({"shield_filter_toggle": {"key": "anti_chase"}})
        self.assertTrue(cfg["shield_filters"]["anti_chase"])
        self.assertFalse(cfg["vix_shield"])
        ch = _mock_chain("NIFTY", 24000.0)
        ch["spotLtp"] = 24060.0
        hist = [{"ts": 1000.0 + i * 10, "spot": 24000.0 + (2.0 if i < 19 else 60.0), "vwap": 24000.0} for i in range(20)]
        q_res = quantum_v3.evaluate_index_quantum("NIFTY", ch, hist, vix_shield=False, shield_filters=cfg["shield_filters"])
        self.assertIn("Anti-Chase |Z|>1.40", q_res["active_blocks"])

    def test_post_exit_cooloff_60s(self) -> None:
        ag = agent_mod.LiveAgent()
        ag.update_config({"agent_enabled": True})
        ag.funds = {"ok": True, "available_equity_fno": 5000.0}
        ag.chains["NIFTY"] = _mock_chain("NIFTY", 24000.0)
        ag.gamma_status["NIFTY"] = {"symbol": "NIFTY", "ready": True, "signal": "CE", "coil_score": 80, "reason": "Breakout"}
        ag._last_exit_ts = time.time() - 10.0  # Exited 10s ago -> must NOT enter before 60s
        with patch.object(ag, "_execute_live_buy") as mock_buy:
            ag._tick_position_and_auto_entry()
            mock_buy.assert_not_called()

    def test_t1_profit_lock_trailing(self) -> None:
        pos = {
            "entry_ltp": 10.0,
            "live_ltp": 10.0,
            "peak_ltp": 10.0,
            "sl": 7.0,
            "t1": 14.0,
            "t2": 21.0,
            "qty": 65,
            "source": "GAMMA_BLAST",
        }
        # Hit T1 -> SL must immediately lock at 14.0
        pos, reason = gamma_blast.update_trailing_sl(pos, 14.5)
        self.assertIsNone(reason)
        self.assertGreaterEqual(pos["sl"], 14.0)
        self.assertTrue(pos.get("t1_locked"))
        # Pull back to 13.9 -> must trigger exit at T1 lock!
        pos, reason = gamma_blast.update_trailing_sl(pos, 13.9)
        self.assertIsNotNone(reason)
        self.assertIn("SL Hit", reason)

    def test_auto_symbol_mode_sensex_only(self) -> None:
        ag = agent_mod.LiveAgent()
        self.assertEqual(ag.config["auto_symbol_mode"], "SENSEX")
        ag.update_config({"agent_enabled": True, "auto_symbol_mode": "SENSEX"})
        ag.funds = {"ok": True, "available_equity_fno": 5000.0}
        ag.chains["NIFTY"] = _mock_chain("NIFTY", 24000.0)
        ag.gamma_status["NIFTY"] = {"symbol": "NIFTY", "ready": True, "signal": "CE", "coil_score": 85, "reason": "Breakout"}
        # SENSEX has no signal -> must NOT enter NIFTY when auto_symbol_mode is SENSEX
        with patch.object(ag, "_execute_live_buy") as mock_buy:
            ag._tick_position_and_auto_entry()
            mock_buy.assert_not_called()

    def test_pullback_entry_minus_3pct(self) -> None:
        ag = agent_mod.LiveAgent()
        ag.update_config({"pullback_entry": True})
        with patch.object(sahi_core, "get_sahi_funds", return_value={"ok": True, "available_equity_fno": 5000.0}), \
             patch.object(sahi_core, "get_instrument_info", return_value={"symbol": "SENSEX26DEC82100CE", "segment": "BFO", "lot_size": 20}), \
             patch.object(sahi_core, "place_live_order", return_value={"ok": True, "order_id": "123", "symbol": "SENSEX26DEC82100CE", "avg_price": 97.0, "status": "PLACED"}) as mock_ord:
            res = ag.manual_buy("SENSEX", 82100, "CE", 2090846, 100.0)
            self.assertTrue(res["ok"])
            self.assertEqual(mock_ord.call_args.kwargs["limit_price"], 97.0)

    def test_breakeven_lock_plus_15pct(self) -> None:
        pos = {
            "entry_ltp": 20.0,
            "live_ltp": 20.0,
            "peak_ltp": 20.0,
            "sl": 14.0,
            "t1": 28.0,
            "t2": 42.0,
            "qty": 20,
            "source": "GAMMA_BLAST",
        }
        pos, reason = gamma_blast.update_trailing_sl(pos, 23.2, breakeven_lock=True)
        self.assertIsNone(reason)
        self.assertTrue(pos.get("be_locked"))
        self.assertEqual(pos["sl"], 20.5)

    def test_alpha_master_and_sub_toggles(self) -> None:
        ag = agent_mod.LiveAgent()
        cfg = ag.update_config({"alpha_enabled": True, "order_chaser": True})
        self.assertTrue(cfg["order_chaser"])
        self.assertTrue(cfg["synthetic_lead"])
        self.assertTrue(cfg["oi_velocity"])
        self.assertTrue(cfg["greeks_picker"])
        cfg2 = ag.update_config({"oi_velocity": False})
        self.assertFalse(cfg2["alpha_enabled"])
        self.assertTrue(cfg2["synthetic_lead"])

    def test_greeks_strike_picker(self) -> None:
        ch = _mock_chain("NIFTY", 24000.0)
        pick = gamma_blast.select_strike(
            symbol="NIFTY",
            chain=ch,
            opt_type="CE",
            available_equity_fno=5000.0,
            lot_mode="1",
            strike_mode="OTM",
            lot_size=65,
            greeks_picker=True,
        )
        self.assertIsNotNone(pick)
        self.assertGreaterEqual(pick["ltp"], 2.0)

    def test_time_stop_cost_recovery_exit(self) -> None:
        ag = agent_mod.LiveAgent()
        self.assertFalse(ag.config["time_stop_exit"])

        pos = {
            "entry_ltp": 40.0,
            "live_ltp": 40.0,
            "peak_ltp": 40.0,
            "sl": 28.0,
            "t1": 56.0,
            "t2": 84.0,
            "qty": 65,
            "source": "GAMMA_BLAST",
            "entry_ts": 1000.0,
        }
        # Dip below entry by >= ₹0.50 arms Time-Stop
        pos, reason = gamma_blast.update_trailing_sl(
            pos, 37.5, breakeven_lock=True, time_stop_exit=True, now_ts=1050.0
        )
        self.assertIsNone(reason)
        self.assertTrue(pos["went_below_entry"])
        self.assertTrue(pos["time_stop_armed"])

        # Before 2 mins (120s), recovery to +₹1 does NOT exit prematurely
        pos, reason = gamma_blast.update_trailing_sl(
            pos, 41.0, breakeven_lock=True, time_stop_exit=True, now_ts=1090.0
        )
        self.assertIsNone(reason)

        # After 2 mins (120s+), recovery to entry + ₹1 exits cleanly
        pos, reason = gamma_blast.update_trailing_sl(
            pos, 41.0, breakeven_lock=True, time_stop_exit=True, now_ts=1130.0
        )
        self.assertIsNotNone(reason)
        self.assertIn("Time-Stop Recovery +₹1", reason)

        # After 10 mins (600s+), recovery to exact Cost (entry) exits cleanly
        pos2 = dict(pos, be_locked=False, t1_locked=False, went_below_entry=True, entry_ts=1000.0)
        pos2, reason2 = gamma_blast.update_trailing_sl(
            pos2, 40.0, breakeven_lock=True, time_stop_exit=True, now_ts=1620.0
        )
        self.assertIsNotNone(reason2)
        self.assertIn("Time-Stop Cost Exit", reason2)


if __name__ == "__main__":
    unittest.main()
