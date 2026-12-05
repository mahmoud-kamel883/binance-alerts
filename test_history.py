"""Tests for the outcome history (history.json) and the panel pause check."""
import json, os, tempfile, unittest
import alert_bot as b
from test_alert_bot import make_klines, fake_get, CFG, NOW, LIVE

class HistoryTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.sp = os.path.join(self.d, "state.json")
        self.hp = os.path.join(self.d, "history.json")
        os.environ.pop("PANEL_STATE_URL", None)

    def test_live_alert_writes_history_record(self):
        b.run(now_ms=NOW, dry=False, state_path=self.sp, c=CFG, getf=fake_get(make_klines()),
              sendf=lambda m: {"result": {"message_id": 11}}, log=lambda *a: None)
        h = b.load_history(self.hp)
        self.assertEqual(len(h["alerts"]), 1)
        rec = list(h["alerts"].values())[0]
        self.assertEqual(rec["sym"], "ABCUSDT")
        self.assertEqual(rec["p"], LIVE[0])
        self.assertEqual(rec["msg"], 11)
        self.assertFalse(rec["closed"])
        self.assertEqual(rec["levels"], {})

    def test_dry_run_writes_no_history(self):
        b.run(now_ms=NOW, dry=True, state_path=self.sp, c=CFG, getf=fake_get(make_klines()),
              sendf=lambda m: None, log=lambda *a: None)
        self.assertFalse(os.path.exists(self.hp))

    def test_follow_ups_record_levels_and_close(self):
        c = dict(b.CFG); t0 = 999_999_960_000
        st = {"sent": {}, "tracked": {"e1": {"sym": "AAAUSDT", "p": 100.0, "t0": t0, "posted": t0, "msg": 7}}}
        hi = [104.5]; lo = [99.0]
        def getf(p, q=None):
            return [[t0, 0, str(hi[0]), str(lo[0]), 0, 0, t0 + 59999]]
        b.follow_ups(st, t0 + 4000000, False, os.path.join(self.d, "state.json"), getf,
                     lambda m, r=None: None, c, lambda *a: None, self.hp)
        rec = b.load_history(self.hp)["alerts"]["e1"]
        self.assertEqual(sorted(rec["levels"]), ["2", "4"])   # 104.5 reaches +2% and +4%
        self.assertIsNone(rec["sl"])
        self.assertFalse(rec["closed"])
        hi[0] = 126.0
        b.follow_ups(st, t0 + 4000000, False, os.path.join(self.d, "state.json"), getf,
                     lambda m, r=None: None, c, lambda *a: None, self.hp)
        rec = b.load_history(self.hp)["alerts"]["e1"]
        self.assertEqual(sorted(rec["levels"]), ["10", "2", "25", "4"])
        self.assertTrue(rec["closed"]); self.assertEqual(rec["reason"], "all_levels")
        self.assertIn("closed_at", rec)
        self.assertEqual(st["tracked"], {})

    def test_stop_recorded(self):
        c = dict(b.CFG); t0 = 999_999_960_000
        st = {"sent": {}, "tracked": {"e2": {"sym": "AAAUSDT", "p": 100.0, "t0": t0, "posted": t0, "msg": 9}}}
        def getf(p, q=None):
            return [[t0, 0, "100.5", "92.0", 0, 0, t0 + 59999]]
        b.follow_ups(st, t0 + 4000000, False, os.path.join(self.d, "state.json"), getf,
                     lambda m, r=None: None, c, lambda *a: None, self.hp)
        rec = b.load_history(self.hp)["alerts"]["e2"]
        self.assertEqual(rec["sl"], t0)          # -7% low hit on the first closed minute
        self.assertEqual(rec["levels"], {})      # +2% never reached
        self.assertFalse(rec["closed"])

    def test_paused_panel_skips_new_alerts(self):
        old = b.panel_paused
        b.panel_paused = lambda log=None: True
        try:
            msgs = []
            r = b.run(now_ms=NOW, dry=False, state_path=self.sp, c=CFG, getf=fake_get(make_klines()),
                      sendf=msgs.append, log=lambda *a: None)
        finally:
            b.panel_paused = old
        self.assertEqual(r["sent"], 0); self.assertEqual(msgs, [])
        self.assertFalse(os.path.exists(self.hp))

    def test_panel_unreachable_runs_unpaused(self):
        os.environ["PANEL_STATE_URL"] = "http://127.0.0.1:1/state"
        try:
            self.assertFalse(b.panel_paused(lambda *a: None))
        finally:
            os.environ.pop("PANEL_STATE_URL", None)

if __name__ == "__main__":
    unittest.main()
