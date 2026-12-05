"""Tests for the approximate backfill."""
import os, tempfile, unittest
import alert_bot as b
import backfill

T0 = 999_999_960_000  # 1h boundary-ish, matches other tests

def fake(entry=100.0, hi=104.5, lo=99.0):
    def g(path, params=None):
        if path.endswith("klines") and params.get("interval") == "1h":
            return [[T0, "99", "101", "98", str(entry), "10", T0 + 3599999]]
        return [[T0 + 3720000, "100", str(hi), str(lo), "100", "1", T0 + 3839999]]
    return g

class T(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.sp = os.path.join(self.d, "state.json")
        self.hp = os.path.join(self.d, "history.json")
        b.save_state(self.sp, {"sent": {"ABCUSDT|1h|%d" % T0: T0 + 3600000}, "blocked_until": {}}, T0 + 3600000)

    def test_adds_approx_record(self):
        r = backfill.backfill(days=7, state_path=self.sp, history_path=self.hp,
                              getf=fake(), now_ms=T0 + 3600000 + 7200000, write=True, log=lambda *a: None)
        self.assertEqual(r["added"], 1)
        rec = b.load_history(self.hp)["alerts"]["ABCUSDT|1h|%d" % T0]
        self.assertTrue(rec["approx"]); self.assertEqual(rec["p"], 100.0)
        self.assertEqual(sorted(rec["levels"]), ["2", "4"])
        self.assertIsNone(rec["sl"]); self.assertFalse(rec["closed"])

    def test_skips_existing_and_old(self):
        b.save_history({"alerts": {"ABCUSDT|1h|%d" % T0: {"p": 1}}}, self.hp, T0)
        r = backfill.backfill(days=7, state_path=self.sp, history_path=self.hp, getf=fake(),
                              now_ms=T0 + 3600000 + 7200000, write=True, log=lambda *a: None)
        self.assertEqual(r["added"], 0)
        self.assertEqual(b.load_history(self.hp)["alerts"]["ABCUSDT|1h|%d" % T0], {"p": 1})

    def test_dry_run_writes_nothing(self):
        r = backfill.backfill(days=7, state_path=self.sp, history_path=self.hp, getf=fake(),
                              now_ms=T0 + 3600000 + 7200000, write=False, log=lambda *a: None)
        self.assertEqual(r["added"], 1); self.assertFalse(r["written"])
        self.assertFalse(os.path.exists(self.hp))

if __name__ == "__main__":
    unittest.main()
