import json, os, tempfile, unittest, urllib.error, io
import alert_bot as b

# The workflow exports PANEL_STATE_URL, so a paused panel would make every send
# assertion fail. Tests always run unpaused.
os.environ.pop("PANEL_STATE_URL", None)
# The public mirror is a repo variable in the workflow; the suite decides per test, so an inherited
# PUBLIC_MIRROR must not turn it on behind a test's back.
os.environ.pop("PUBLIC_MIRROR", None)
# The workflow exports PAUSE_PUBLISH=1 while publishing is paused (Mahmoud, 1 Jan 2027). The suite
# decides per test, so an inherited pause must not silently turn every send assertion into a no-op.
os.environ.pop("PAUSE_PUBLISH", None)

IV = 3600000
NOW = 1_800_000_000_000 - (1_800_000_000_000 % IV) + 5 * 60000  # 5 min after an hour boundary

def make_klines(n=120, signal=True):
    """Flat-ish series that dips then recovers with a volume spike on the last closed candle."""
    k = []
    t0 = NOW - (n + 1) * IV + (IV - 5 * 60000) - IV  # align so open times are hour boundaries
    t0 = (NOW - NOW % IV) - n * IV
    price = 100.0
    for i in range(n):
        if i < 60: price *= 1.001
        elif i < n - 4: price *= 0.995
        else: price *= 1.03 if signal else 0.995
        vol = 100.0 * (6 if (signal and i == n - 1) else 1)
        o = t0 + i * IV
        k.append([o, str(price), str(price * 1.002), str(price * 0.99), str(price), str(vol), o + IV - 1])
    k.append([t0 + n * IV, "1", "1", "1", "1", "1", t0 + (n + 1) * IV - 1])  # open candle
    return k

CFG = dict(b.CFG, watchlist_file=None, required_conditions=["rsi_recovery", "volume_spike"], min_conditions_met=2, rsi_cross_level=40,
           rsi_lookback=8, cooldown_candles=3, top_n=1, max_alerts_per_run=5, btc_filter=None, trend_filter=None,
           public_mirror="off", halal_filter={"enabled": False})

def fake_get(klines):
    def g(path, params=None):
        if path.endswith("ticker/24hr"):
            return [{"symbol": "ABCUSDT", "quoteVolume": "9000000", "priceChangePercent": "2.0"}]
        if path.endswith("ticker/price"):
            return {"symbol": params["symbol"], "price": str(LIVE[0])}
        return klines
    return g

LIVE = [100.0]

class T(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(); self.sp = os.path.join(self.d, "state.json"); self.log = []

    def go(self, kl, send, dry=False, now=NOW):
        return b.run(now_ms=now, dry=dry, state_path=self.sp, c=CFG, getf=fake_get(kl), sendf=send, log=self.log.append)

    def test_signal_fires_with_time_and_units(self):
        msgs = []; r = self.go(make_klines(), msgs.append)
        self.assertEqual(r["sent"], 1, self.log)
        self.assertIn("USDT", msgs[0]); self.assertNotIn("UTC", msgs[0]); self.assertIn("ABC/USDT", msgs[0])

    def test_message_format_targets_and_metadata(self):
        res = {"rsi_recovery": True, "above_ma": True, "volume_spike": True, "breakout": False}
        m = b.fmt("ABCUSDT", 100.0, res, 45.0, 1.0, NOW - 5 * 60000 - 1, score=7.8, regime="NEUTRAL")
        for label, v, p in (("🥇 TP1", "102", 2), ("🥈 TP2", "104", 4), ("🥉 TP3", "110", 10), ("🏆 TP4", "125", 25)):
            self.assertIn("%s ➜ %s (+%g%%)" % (label, v, p), m)
        self.assertIn("SPOT", m); self.assertNotIn("/4", m)
        self.assertNotIn("⛳", m); self.assertNotIn("Score", m); self.assertIn("🌐 BTC Regime: NEUTRAL", m)
        self.assertNotIn("e-", m)

    def test_small_price_has_no_scientific_notation(self):
        self.assertNotIn("e-", b._num(0.00000123))
        self.assertEqual(b._num(0.5), "0.5")
        self.assertEqual(b._num(1234.5), "1234.5")

    def test_explicit_watchlist_only(self):
        import tempfile
        d = tempfile.mkdtemp(); fn = os.path.join(d, "wl.txt")
        open(fn, "w").write("AAA\nBBB\n")
        orig = b.HERE; b.HERE = d
        try:
            cfg = dict(b.CFG, watchlist_file="wl.txt", min_quote_volume_24h=0, top_n=1,
                       halal_filter={"enabled": False})
            rows = [{"symbol": "AAAUSDT", "quoteVolume": "10", "priceChangePercent": "1"},
                    {"symbol": "BBBUSDT", "quoteVolume": "20", "priceChangePercent": "1"},
                    {"symbol": "CCCUSDT", "quoteVolume": "999999999", "priceChangePercent": "1"},
                    {"symbol": "AAABTC", "quoteVolume": "5", "priceChangePercent": "1"}]
            info = {"symbols": [{"symbol": "AAAUSDT", "status": "TRADING", "isSpotTradingAllowed": True},
                                {"symbol": "BBBUSDT", "status": "TRADING", "isSpotTradingAllowed": True}]}
            got, _ = b._watch(lambda p, q=None: info if "exchangeInfo" in p else rows, cfg)
            info["symbols"][1]["status"] = "BREAK"   # a paused pair must drop out
            got2, _ = b._watch(lambda p, q=None: info if "exchangeInfo" in p else rows, cfg)
        finally:
            b.HERE = orig
        self.assertEqual([r[1] for r in got], ["BBBUSDT", "AAAUSDT"])
        self.assertEqual([r[1] for r in got2], ["AAAUSDT"])

    def test_duplicate_invocation_same_candle(self):
        msgs = []
        self.go(make_klines(), msgs.append)
        r = self.go(make_klines(), msgs.append, now=NOW + 15 * 60000)  # 15-min rerun, same closed candle
        self.assertEqual(len(msgs), 1); self.assertEqual(r["sent"], 0)

    def test_failed_send_not_marked_and_retried(self):
        def bad(m): raise RuntimeError("boom")
        r = self.go(make_klines(), bad)  # one blip: alert stays unsent, the run itself is not failed
        self.assertEqual(r["failures"], 0); self.assertEqual(r["sent"], 0)
        self.assertEqual(b.load_state(self.sp)["sent"], {})
        msgs = []; r2 = self.go(make_klines(), msgs.append)  # next run posts the same alert
        self.assertEqual(len(msgs), 1); self.assertEqual(r2["failures"], 0)
        self.assertNotIn("retry", b.load_state(self.sp))

    def test_same_send_failing_twice_fails_the_run(self):
        def bad(m): raise urllib.error.URLError("network down")
        self.assertEqual(self.go(make_klines(), bad)["failures"], 0)
        r = self.go(make_klines(), bad, now=NOW + 15 * 60000)  # same alert, next run: a real problem
        self.assertEqual(r["failures"], 1); self.assertEqual(r["sent"], 0)

    def test_dry_run_sends_and_stores_nothing(self):
        msgs = []; self.go(make_klines(), msgs.append, dry=True)
        self.assertEqual(msgs, []); self.assertFalse(os.path.exists(self.sp))

    def test_binance_429_stops_scan_no_retry(self):
        calls = []
        def g(path, params=None):
            calls.append(path); raise b.RateLimited("binance", 30)
        r = b.run(now_ms=NOW, dry=False, state_path=self.sp, c=CFG, getf=g, sendf=lambda *a, **k: None, log=self.log.append)
        self.assertEqual(len(calls), 1); self.assertIn("rate limited", r["stopped"])

    def test_rate_limit_block_persists_across_runs(self):
        def g(path, params=None): raise b.RateLimited("binance", 120)
        b.run(now_ms=NOW, dry=True, state_path=self.sp, c=CFG, getf=g, sendf=lambda *a, **k: None, log=self.log.append)
        self.assertEqual(b.load_state(self.sp)["blocked_until"]["binance"], NOW + 120000)
        calls = []
        def g2(path, params=None): calls.append(path); return []
        r = b.run(now_ms=NOW + 60000, dry=True, state_path=self.sp, c=CFG, getf=g2, sendf=lambda *a, **k: None, log=self.log.append)
        self.assertEqual(calls, []); self.assertIn("blocked until", r["stopped"])
        # a saved block is a deliberate skip: marked skipped, logged with the end time, exit 0
        self.assertTrue(r.get("skipped")); self.assertEqual(b.exit_code(r), 0)
        self.assertTrue(any(l.startswith("SKIP: ") and "EET" in l for l in self.log))
        r = b.run(now_ms=NOW + 130000, dry=True, state_path=self.sp, c=CFG, getf=g2, sendf=lambda *a, **k: None, log=self.log.append)
        self.assertIsNone(r["stopped"]); self.assertTrue(calls)

    def test_send_update_replies_in_every_channel_that_has_the_post(self):
        calls = []
        def sendf(text, reply_to=None, chat=None):
            calls.append((text, reply_to, chat))
        t = {"sym": "AAAUSDT", "chats": {"-100priv": 11, "-1001499166030": 22}}
        ok = b.send_update("upd", t, "e1", sendf, log=self.log.append)
        self.assertEqual(calls, [("upd", 11, "-100priv"), ("upd", 22, "-1001499166030")])
        self.assertEqual(sorted(ok), ["-1001499166030", "-100priv"])

    def test_send_update_falls_back_to_legacy_msg_and_manual_public_id(self):
        import os
        os.environ["TELEGRAM_CHAT_ID"] = "-100priv"
        old = b._manual_public_ids
        b._manual_public_ids = lambda: {"e1": 8378}
        calls = []
        try:
            b.send_update("upd", {"sym": "AAAUSDT", "msg": 1540}, "e1",
                          lambda text, reply_to=None, chat=None: calls.append((reply_to, chat)),
                          log=self.log.append)
        finally:
            b._manual_public_ids = old
        self.assertEqual(sorted(calls), [(1540, "-100priv"), (8378, b.PUBLIC_CHAT)])

    def test_send_update_one_failing_channel_does_not_block_the_other(self):
        seen = []
        def sendf(text, reply_to=None, chat=None):
            if chat == "-1001499166030":
                raise RuntimeError("channel unavailable")
            seen.append((reply_to, chat))
        t = {"chats": {"-100priv": 11, "-1001499166030": 22}}
        ok = b.send_update("upd", t, "e1", sendf, log=self.log.append)
        self.assertEqual(seen, [(11, "-100priv")])
        self.assertEqual(ok, ["-100priv"])
        self.assertTrue(any("failed" in l for l in self.log))

    def test_new_alert_stores_the_post_id_per_channel(self):
        import os
        os.environ["TELEGRAM_CHAT_ID"] = "-100priv"
        r = self.go(make_klines(), lambda *a, **k: {"result": {"message_id": 5}})
        st = json.load(open(self.sp))
        eid = list(st["tracked"].keys())[0]
        self.assertEqual(st["tracked"][eid]["chats"], {"-100priv": 5})

    def test_send_update_never_posts_standalone(self):
        calls = []
        ok = b.send_update("upd", {"sym": "AAAUSDT"}, "e1",
                           lambda *a, **k: calls.append(a), log=self.log.append)
        self.assertEqual(calls, [])
        self.assertEqual(ok, [])
        self.assertTrue(any("standalone" in l for l in self.log))

    def test_chats_for_ignores_a_missing_channel_env(self):
        import os
        os.environ.pop("TELEGRAM_CHAT_ID", None)
        self.assertEqual(b.chats_for({"msg": 5}, "e1"), {})

    def test_chats_for_looks_up_the_public_post_for_a_manual_trade_only(self):
        import os
        os.environ.pop("TELEGRAM_CHAT_ID", None)
        old = b._public_post_id
        b._public_post_id = lambda sym: 8378
        try:
            manual = b.chats_for({"sym": "WLDUSDT", "msg": 1500, "manual": True}, "e1", lookup=True)
            auto = b.chats_for({"sym": "WLDUSDT", "msg": 1500}, "e1", lookup=True)
        finally:
            b._public_post_id = old
        self.assertEqual(manual.get(b.PUBLIC_CHAT), 8378)
        self.assertEqual(auto.get(b.PUBLIC_CHAT), None)   # an automatic alert is not in the public channel
        self.assertEqual(manual.get("None"), None)

    def test_react_extra_one_per_bot_best_effort(self):
        import os as _os
        # the ambient env is cleaned too: CI sets the real tokens, which would otherwise be picked up here
        old = {k: _os.environ.get(k) for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_BOT_TOKEN_2",
                                               "TELEGRAM_BOT_TOKEN_3", "TELEGRAM_BOT_TOKEN_4")}
        _os.environ.pop("TELEGRAM_BOT_TOKEN", None)      # the posting bot -> skipped in this test
        _os.environ["TELEGRAM_BOT_TOKEN_2"] = "t2"
        _os.environ["TELEGRAM_BOT_TOKEN_3"] = "t3"
        _os.environ.pop("TELEGRAM_BOT_TOKEN_4", None)   # missing token -> skipped
        calls = []
        def post(tok, chat, mid, emoji):
            calls.append((tok, chat, mid, emoji))
            if tok == "t3":
                raise RuntimeError("bot is not an admin")
            return True
        try:
            done = b.react_extra("-1001499166030", 42, log=self.log.append, post=post)
        finally:
            for k, v in old.items():
                if v is None: _os.environ.pop(k, None)
                else: _os.environ[k] = v
        self.assertEqual([c[0] for c in calls], ["t2", "t3"])       # t4 has no token
        self.assertEqual([c[1] for c in calls], ["-1001499166030", "-1001499166030"])
        self.assertEqual([c[2] for c in calls], [42, 42])
        self.assertNotEqual(calls[0][3], calls[1][3])               # distinct emoji per bot
        self.assertEqual(done, ["TELEGRAM_BOT_TOKEN_2"])            # only the successful one
        self.assertTrue(any("failed" in l and "TELEGRAM_BOT_TOKEN_3" in l for l in self.log))

    def test_react_extra_skips_the_private_channel(self):
        import os as _os
        old = {k: _os.environ.get(k) for k in ("TELEGRAM_BOT_TOKEN_2", "TELEGRAM_BOT_TOKEN_3")}
        _os.environ["TELEGRAM_BOT_TOKEN_2"] = "t2"
        _os.environ["TELEGRAM_BOT_TOKEN_3"] = "t3"
        calls = []
        try:
            done = b.react_extra("-1001666696916", 1540, log=self.log.append,
                                 post=lambda *a: calls.append(a) or True)
        finally:
            for k, v in old.items():
                if v is None: _os.environ.pop(k, None)
                else: _os.environ[k] = v
        self.assertEqual(calls, [])          # the private signals channel gets no bot reactions
        self.assertEqual(done, [])

    def test_react_extra_never_blocks_a_post(self):
        import urllib.request as _ur
        old = {k: os.environ.get(k) for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TELEGRAM_BOT_TOKEN_2")}
        os.environ["TELEGRAM_BOT_TOKEN"] = "tok"
        os.environ["TELEGRAM_CHAT_ID"] = "-1001499166030"
        os.environ["TELEGRAM_BOT_TOKEN_2"] = "t2"
        class Resp(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False
        real_open = _ur.urlopen
        def fake_open(req, data=None, timeout=0):
            return Resp(json.dumps({"ok": True, "result": {"message_id": 77}}).encode())
        def boom(*a, **k):
            raise RuntimeError("reaction endpoint down")
        _ur.urlopen = fake_open
        b._react_post = boom
        try:
            body = b.send("hello")
        finally:
            _ur.urlopen = real_open
            for k, v in old.items():
                if v is None: os.environ.pop(k, None)
                else: os.environ[k] = v
        self.assertEqual(body["result"]["message_id"], 77)   # the post still went out

    def test_exit_code_skip_vs_failure(self):
        self.assertEqual(b.exit_code({"sent": 0, "failures": 0, "stopped": None}), 0)
        self.assertEqual(b.exit_code({"sent": 0, "failures": 0, "stopped": "binance blocked until 1", "skipped": True}), 0)
        self.assertEqual(b.exit_code({"sent": 0, "failures": 1, "stopped": None}), 1)
        self.assertEqual(b.exit_code({"sent": 0, "failures": 0, "stopped": "binance rate limited/banned, retry_after=567"}), 1)

    def test_get_maps_429_and_418_no_retries(self):
        n = {"c": 0}
        def fake_open(url, timeout=0):
            n["c"] += 1
            raise urllib.error.HTTPError(url, 429, "x", {"Retry-After": "17"}, io.BytesIO(b""))
        orig = b.urllib.request.urlopen; b.urllib.request.urlopen = fake_open
        try:
            with self.assertRaises(b.RateLimited) as cm: b.get("/api/v3/ping", sleep=lambda s: None)
            self.assertEqual(cm.exception.retry_after, 17); self.assertEqual(n["c"], 1)
        finally: b.urllib.request.urlopen = orig

    def test_telegram_429_stops_and_not_marked(self):
        def lim(m): raise b.RateLimited("telegram", 5)
        r = self.go(make_klines(), lim)
        self.assertIn("telegram", r["stopped"]); self.assertEqual(b.load_state(self.sp)["sent"], {})

    def test_stale_data_skipped(self):
        msgs = []; r = self.go(make_klines(), msgs.append, now=NOW + 5 * IV)
        self.assertEqual(msgs, []); self.assertTrue(any("stale" in l for l in self.log))

    def test_btc_filter_blocks_when_btc_below_average(self):
        c = dict(CFG, btc_filter={"symbol": "BTCUSDT", "ma_period": 50}); msgs = []
        def g(path, params=None):
            if params and params.get("symbol") == "BTCUSDT": return make_klines(120, signal=False)  # falling, last close below MA
            return fake_get(make_klines())(path, params)
        r = b.run(now_ms=NOW, dry=False, state_path=self.sp, c=c, getf=g, sendf=lambda *a, **k: msgs.append(a[0]), log=self.log.append)
        self.assertEqual(msgs, []); self.assertTrue(any("btc filter" in l for l in self.log))

    def test_btc_filter_allows_when_btc_above_average(self):
        c = dict(CFG, btc_filter={"symbol": "BTCUSDT", "ma_period": 50}); msgs = []
        def g(path, params=None):
            if params and params.get("symbol") == "BTCUSDT": return make_klines(120, signal=True)  # rising at the end
            return fake_get(make_klines())(path, params)
        b.run(now_ms=NOW, dry=False, state_path=self.sp, c=c, getf=g, sendf=lambda *a, **k: msgs.append(a[0]), log=self.log.append)
        self.assertEqual(len(msgs), 1, self.log)

    def test_btc_filter_fails_closed_without_data(self):
        c = dict(CFG, btc_filter={"symbol": "BTCUSDT", "ma_period": 200}); msgs = []
        b.run(now_ms=NOW, dry=False, state_path=self.sp, c=c, getf=fake_get(make_klines()), sendf=lambda *a, **k: msgs.append(a[0]), log=self.log.append)
        self.assertEqual(msgs, [])

    def test_breakout_required_in_default_config(self):
        self.assertIn("breakout", b.CFG["required_conditions"]); self.assertEqual(b.CFG["max_live_slots"], 2)
        self.assertNotIn("max_alerts_per_day", b.CFG)

    def test_two_live_slots_block_the_next_trade(self):
        """Mahmoud's rule (30 Dec 2026): two trades live at once. Two published today with no target
        hit yet and the bot publishes nothing more."""
        c = dict(CFG, max_live_slots=2); msgs = []
        json.dump({"sent": {}, "blocked_until": {},
                   "slots": {"AAAUSDT|1h|1": NOW, "BBBUSDT|1h|2": NOW}}, open(self.sp, "w"))
        b.run(now_ms=NOW, dry=False, state_path=self.sp, c=c, getf=fake_get(make_klines()), sendf=lambda *a, **k: msgs.append(a[0]), log=self.log.append)
        self.assertEqual(msgs, []); self.assertTrue(any("slots full" in l for l in self.log), self.log)

    def test_publishing_takes_one_of_todays_slots(self):
        c = dict(CFG, max_live_slots=2); msgs = []
        b.run(now_ms=NOW, dry=False, state_path=self.sp, c=c, getf=fake_get(make_klines()), sendf=lambda *a, **k: msgs.append(a[0]), log=self.log.append)
        self.assertEqual(len(msgs), 1)
        st = json.load(open(self.sp))
        self.assertEqual(list(st["slots"].values()), [NOW])
        self.assertEqual(st["daily"][b.cairo_day(NOW)], 1)

    def test_a_target_hit_frees_a_slot_and_a_stop_does_not(self):
        """One trade hit a target (slot free), the other stopped out (slot stays spent): exactly one
        new trade may go out, and a stop on its own never opens a slot."""
        c = dict(CFG, max_live_slots=2); msgs = []
        json.dump({"sent": {}, "blocked_until": {},
                   "slots": {"AAAUSDT|1h|1": NOW, "BBBUSDT|1h|2": NOW}}, open(self.sp, "w"))
        json.dump({"alerts": {"AAAUSDT|1h|1": {"levels": {"2": NOW}},
                              "BBBUSDT|1h|2": {"levels": {}, "sl": NOW, "stop_posted": True}}},
                  open(os.path.join(self.d, "history.json"), "w"))
        b.run(now_ms=NOW, dry=False, state_path=self.sp, c=c, getf=fake_get(make_klines()), sendf=lambda *a, **k: msgs.append(a[0]), log=self.log.append)
        self.assertEqual(len(msgs), 1, self.log)

    def test_the_ledger_keeps_todays_earlier_trades(self):
        """The rule went live mid-day: a ledger written after a publish must still count the trades
        that were already published earlier today."""
        c = dict(CFG, max_live_slots=2); msgs = []
        json.dump({"sent": {"OLDUSDT|1h|0": NOW, "AAAUSDT|1h|1": NOW}, "blocked_until": {},
                   "slots": {"AAAUSDT|1h|1": NOW}}, open(self.sp, "w"))
        b.run(now_ms=NOW, dry=False, state_path=self.sp, c=c, getf=fake_get(make_klines()), sendf=lambda *a, **k: msgs.append(a[0]), log=self.log.append)
        self.assertEqual(msgs, []); self.assertTrue(any("slots full" in l for l in self.log), self.log)

    def test_both_targets_free_both_slots(self):
        c = dict(CFG, max_live_slots=2); msgs = []
        json.dump({"sent": {}, "blocked_until": {},
                   "slots": {"AAAUSDT|1h|1": NOW, "BBBUSDT|1h|2": NOW}}, open(self.sp, "w"))
        json.dump({"alerts": {"AAAUSDT|1h|1": {"levels": {"2": NOW}},
                              "BBBUSDT|1h|2": {"levels": {"2": NOW}}}},
                  open(os.path.join(self.d, "history.json"), "w"))
        b.run(now_ms=NOW, dry=False, state_path=self.sp, c=c, getf=fake_get(make_klines()), sendf=lambda *a, **k: msgs.append(a[0]), log=self.log.append)
        # the gate opens both slots; the fake market data only offers one candidate, so one goes out
        self.assertEqual(len(msgs), 1, self.log)
        self.assertFalse(any("slots full" in l for l in self.log), self.log)

    def test_an_open_trade_from_an_earlier_day_still_holds_its_slot(self):
        """Mahmoud's rule (1 Jan 2027): the cap is two OPEN trades, not two trades a day. A trade
        published yesterday that has hit no target and is not closed counts against the cap."""
        c = dict(CFG, max_live_slots=2); msgs = []
        json.dump({"sent": {}, "blocked_until": {}, "slots": {}}, open(self.sp, "w"))
        json.dump({"alerts": {"AAAUSDT|1h|1": {"sym": "AAAUSDT", "posted": NOW - 24 * IV, "levels": {}, "closed": False},
                              "BBBUSDT|1h|2": {"sym": "BBBUSDT", "posted": NOW - IV, "levels": {}, "closed": False}}},
                  open(os.path.join(self.d, "history.json"), "w"))
        b.run(now_ms=NOW, dry=False, state_path=self.sp, c=c, getf=fake_get(make_klines()), sendf=lambda *a, **k: msgs.append(a[0]), log=self.log.append)
        self.assertEqual(msgs, []); self.assertTrue(any("slots full" in l for l in self.log), self.log)

    def test_a_closed_trade_from_an_earlier_day_frees_its_slot(self):
        """A trade closed by its stop no longer counts as open, whatever day it was published."""
        c = dict(CFG, max_live_slots=2); msgs = []
        json.dump({"sent": {}, "blocked_until": {}, "slots": {}}, open(self.sp, "w"))
        json.dump({"alerts": {"AAAUSDT|1h|1": {"sym": "AAAUSDT", "posted": NOW - 24 * IV, "levels": {},
                                                "closed": True, "reason": "stopped"},
                              "BBBUSDT|1h|2": {"sym": "BBBUSDT", "posted": NOW - IV, "levels": {}, "closed": False}}},
                  open(os.path.join(self.d, "history.json"), "w"))
        b.run(now_ms=NOW, dry=False, state_path=self.sp, c=c, getf=fake_get(make_klines()), sendf=lambda *a, **k: msgs.append(a[0]), log=self.log.append)
        self.assertEqual(len(msgs), 1, self.log)

    def test_a_stop_today_keeps_its_slot_until_midnight(self):
        """Mahmoud (30 Dec 2026): a stop does not free a slot the same day. One trade stopped today
        plus one open trade fill both slots, whatever day the open one was published."""
        c = dict(CFG, max_live_slots=2); msgs = []
        json.dump({"sent": {}, "blocked_until": {}, "slots": {}}, open(self.sp, "w"))
        json.dump({"alerts": {"AAAUSDT|1h|1": {"sym": "AAAUSDT", "posted": NOW - 24 * IV, "levels": {},
                                                "closed": True, "closed_at": NOW - IV, "reason": "stopped"},
                              "BBBUSDT|1h|2": {"sym": "BBBUSDT", "posted": NOW - IV, "levels": {}, "closed": False}}},
                  open(os.path.join(self.d, "history.json"), "w"))
        b.run(now_ms=NOW, dry=False, state_path=self.sp, c=c, getf=fake_get(make_klines()), sendf=lambda *a, **k: msgs.append(a[0]), log=self.log.append)
        self.assertEqual(msgs, []); self.assertTrue(any("slots full" in l for l in self.log), self.log)

    def test_no_signal_no_alert(self):
        msgs = []; self.go(make_klines(signal=False), msgs.append); self.assertEqual(msgs, [])

    def test_state_selftest_writes_marker(self):
        b.state_selftest(self.sp)
        self.assertIn("selftest_at_ms", b.load_state(self.sp))

    def test_no_identity_cache_reuse(self):
        a = b.prepare(make_klines()[:-1]); c2 = b.prepare(make_klines(signal=False)[:-1])
        self.assertNotEqual(a["closes"][-1], c2["closes"][-1])


class FormatExact(unittest.TestCase):
    def test_approved_exact_text(self):
        m = b.fmt("ABCUSDT", 100.0, {"rsi_recovery": True}, 45.0, 1.0, 0, score=7.8, regime="NEUTRAL")
        want = "\n".join(["🚀 BINANCE SIGNAL", "═" * 19, "",
                          "🪙 Pair      : ABC/USDT", "📈 Direction : BUY (SPOT)", "",
                          "💰 Entry Price : 100", "", "🎯 Targets", "",
                          "🥇 TP1 ➜ 102 (+2%)", "🥈 TP2 ➜ 104 (+4%)",
                          "🥉 TP3 ➜ 110 (+10%)", "🏆 TP4 ➜ 125 (+25%)", "",
                          "🛑 Stop Loss ➜ 93 (-7%)", "",
                          "🌐 BTC Regime: NEUTRAL"])
        self.assertEqual(m, want)

class ManualFormatNoScore(unittest.TestCase):
    def test_manual_post_has_no_score_line(self):
        m = b.fmt("ABCUSDT", 100.0, {"rsi_recovery": True}, 45.0, 1.0, 0, regime="NEUTRAL")
        self.assertNotIn("Score", m)
        self.assertNotIn("⛳", m)
        want = "\n".join(["🚀 BINANCE SIGNAL", "═" * 19, "",
                           "🪙 Pair      : ABC/USDT", "📈 Direction : BUY (SPOT)", "",
                           "💰 Entry Price : 100", "", "🎯 Targets", "",
                           "🥇 TP1 ➜ 102 (+2%)", "🥈 TP2 ➜ 104 (+4%)",
                           "🥉 TP3 ➜ 110 (+10%)", "🏆 TP4 ➜ 125 (+25%)", "",
                           "🛑 Stop Loss ➜ 93 (-7%)", "",
                           "🌐 BTC Regime: NEUTRAL"])
        self.assertEqual(m, want)

    def test_manual_post_goes_to_both_channels_with_a_post_id_each(self):
        import tempfile, os as _os, time as _t
        d = tempfile.mkdtemp(); sp = _os.path.join(d, "state.json")
        sent = []
        real_get, real_send = b.get, b.send
        def fake_get(path, params=None):
            if path.endswith("/klines"):
                now = int(_t.time() * 1000)
                return [[now - i * 3600000, "100", "101", "99", "100.5", "1000",
                         now - i * 3600000 + 3599999, "0", 1, "0", "0", "0"] for i in range(60, 0, -1)]
            if path.endswith("/ticker/price"): return {"price": "100.5"}
            if path.endswith("/ticker/24hr"): return {"priceChangePercent": "1.5"}
            return []
        def fake_send(text, reply_to=None, chat=None):
            sent.append(chat or _os.environ.get("TELEGRAM_CHAT_ID"))
            return {"ok": True, "result": {"message_id": 100 + len(sent)}}
        env = {k: _os.environ.get(k) for k in ("MANUAL_SYMBOL", "TELEGRAM_CHAT_ID", "STATE_FILE", "HISTORY_FILE", "EXTRA_CHAT_ID")}
        _os.environ.update({"MANUAL_SYMBOL": "ABCUSDT", "TELEGRAM_CHAT_ID": "-100priv", "STATE_FILE": sp,
                            "HISTORY_FILE": _os.path.join(d, "history.json")})
        _os.environ.pop("EXTRA_CHAT_ID", None)
        b.get, b.send = fake_get, fake_send
        try:
            import manual_alert
            rc = manual_alert.main()
        finally:
            b.get, b.send = real_get, real_send
            for k, v in env.items():
                if v is None: _os.environ.pop(k, None)
                else: _os.environ[k] = v
        self.assertEqual(rc, 0)
        self.assertEqual(sent, ["-100priv", b.PUBLIC_CHAT])          # VIP first, then the public channel
        st = json.load(open(sp))
        eid = list(st["tracked"])[0]
        rec = st["tracked"][eid]
        self.assertTrue(rec["manual"])
        self.assertEqual(rec["chats"], {"-100priv": 101, b.PUBLIC_CHAT: 102})

    def test_automatic_alert_has_no_score_either(self):
        m = b.fmt("ABCUSDT", 100.0, {"rsi_recovery": True}, 45.0, 1.0, 0, score=7.8, regime="NEUTRAL")
        self.assertNotIn("⛳", m); self.assertNotIn("Score", m)

class PublicMirror(unittest.TestCase):
    """An automatic alert also goes to the public channel, same format, same levels (Mahmoud, Dec 28 2026)."""
    def setUp(self):
        self.d = tempfile.mkdtemp(); self.sp = os.path.join(self.d, "state.json"); self.log = []
        self.calls = []
        self.old = {k: os.environ.get(k) for k in ("PUBLIC_MIRROR", "TELEGRAM_CHAT_ID")}
        os.environ["TELEGRAM_CHAT_ID"] = "-100priv"
        os.environ.pop("PUBLIC_MIRROR", None)

    def tearDown(self):
        for k, v in self.old.items():
            if v is None: os.environ.pop(k, None)
            else: os.environ[k] = v

    def send(self, text, reply_to=None, chat=None):
        chat = chat or os.environ.get("TELEGRAM_CHAT_ID")
        self.calls.append((chat, text))
        return {"result": {"message_id": 700 + len(self.calls)}}

    def run_it(self, public_mirror="off", sendf=None):
        return b.run(now_ms=NOW, dry=False, state_path=self.sp, c=dict(CFG, public_mirror=public_mirror),
                     getf=fake_get(make_klines()), sendf=sendf or self.send, log=self.log.append)

    def test_off_posts_to_the_vip_channel_only(self):
        r = self.run_it("off")
        self.assertEqual(r["sent"], 1)
        self.assertEqual([c for c, _ in self.calls], ["-100priv"])
        st = b.load_state(self.sp); eid = next(iter(st["tracked"]))
        self.assertEqual(list(st["tracked"][eid]["chats"]), ["-100priv"])
        h = b.load_history(b.history_path_for(self.sp))
        self.assertEqual(list(h["alerts"][eid]["chats"]), ["-100priv"])

    def test_on_posts_the_same_text_to_both_and_keeps_both_ids(self):
        r = self.run_it("all")
        self.assertEqual(r["sent"], 1)
        self.assertEqual([c for c, _ in self.calls], ["-100priv", b.PUBLIC_CHAT])
        self.assertEqual(self.calls[0][1], self.calls[1][1])       # same entry, targets and stop
        st = b.load_state(self.sp); eid = next(iter(st["tracked"]))
        self.assertEqual(st["tracked"][eid]["chats"], {"-100priv": 701, b.PUBLIC_CHAT: 702})
        h = b.load_history(b.history_path_for(self.sp))
        self.assertEqual(h["alerts"][eid]["chats"], {"-100priv": 701, b.PUBLIC_CHAT: 702})
        self.assertEqual(h["alerts"][eid]["msg"], 701)             # the VIP id stays the main one

    def test_repo_variable_wins_over_config(self):
        os.environ["PUBLIC_MIRROR"] = "off"
        self.run_it("all")
        self.assertEqual([c for c, _ in self.calls], ["-100priv"])
        self.calls.clear(); self.sp = os.path.join(tempfile.mkdtemp(), "state.json")
        os.environ["PUBLIC_MIRROR"] = "all"
        self.run_it("off")
        self.assertEqual([c for c, _ in self.calls], ["-100priv", b.PUBLIC_CHAT])

    def test_a_public_failure_does_not_fail_or_duplicate_the_alert(self):
        def send(text, reply_to=None, chat=None):
            chat = chat or os.environ.get("TELEGRAM_CHAT_ID")
            if chat == b.PUBLIC_CHAT: raise RuntimeError("telegram down")
            self.calls.append((chat, text)); return {"result": {"message_id": 701}}
        r = self.run_it("all", sendf=send)
        self.assertEqual(r["sent"], 1)
        self.assertEqual(r["failures"], 0)
        st = b.load_state(self.sp); eid = next(iter(st["tracked"]))
        self.assertIn(eid, st["sent"])                              # recorded, so never posted twice
        self.assertEqual(list(st["tracked"][eid]["chats"]), ["-100priv"])

    def test_follow_ups_reply_under_the_coin_post_in_both_channels(self):
        self.run_it("all")
        st = b.load_state(self.sp); eid = next(iter(st["tracked"]))
        sent = []
        b.send_update("بفضل الله الهدف الاول ✅", st["tracked"][eid], eid,
                      lambda text, reply_to=None, chat=None: sent.append((chat, reply_to)), log=self.log.append)
        self.assertEqual(sorted(sent), sorted([("-100priv", 701), (b.PUBLIC_CHAT, 702)]))

    def test_once_mirrors_one_alert_then_stays_off(self):
        self.run_it("once")
        self.assertEqual([c for c, _ in self.calls], ["-100priv", b.PUBLIC_CHAT])
        st = b.load_state(self.sp); eid = next(iter(st["tracked"]))
        self.assertEqual(st["public_mirror_done"], eid)            # one alert only, as asked
        self.assertFalse(b.public_mirror_on(st, dict(CFG, public_mirror="once")))
        self.assertTrue(b.public_mirror_on(st, dict(CFG, public_mirror="all")))   # every trade overrides it
        self.assertFalse(b.public_mirror_on({}, dict(CFG, public_mirror="off")))

    def test_a_dry_run_sends_nothing(self):
        b.run(now_ms=NOW, dry=True, state_path=self.sp, c=dict(CFG, public_mirror="all"),
              getf=fake_get(make_klines()), sendf=self.send, log=self.log.append)
        self.assertEqual(self.calls, [])


class StablecoinGuard(unittest.TestCase):
    def test_stablecoins_are_recognised(self):
        for s in ("UUSDT", "USDCUSDT", "FDUSDUSDT", "TUSDUSDT", "DAIUSDT", "BUSDUSDT", "PYUSDUSDT", "EURUSDT"):
            self.assertTrue(b.is_stable(s), s)

    def test_real_coins_are_not_flagged(self):
        for s in ("BANDUSDT", "BIOUSDT", "BTCUSDT", "SENTUSDT", "WLDUSDT"):
            self.assertFalse(b.is_stable(s), s)

    def test_watchlist_scan_skips_a_stablecoin(self):
        wl = {"U", "BAND", "BIO"}
        cfg = dict(b.CFG); cfg["watchlist_file"] = None
        def fake_get(path, params=None):
            if path.endswith("/exchangeInfo"):
                return {"symbols": [{"symbol": s + "USDT", "status": "TRADING", "isSpotTradingAllowed": True}
                                    for s in ("U", "BAND", "BIO")]}
            if path.endswith("/ticker/24hr"):
                return [{"symbol": s + "USDT", "quoteVolume": "5000000", "priceChangePercent": "1.0"}
                        for s in ("U", "BAND", "BIO")]
            return []
        old = b._load_watchlist
        b._load_watchlist = lambda c: wl
        try:
            rows, stats = b._watch(fake_get, cfg, log=lambda *a: None)
        finally:
            b._load_watchlist = old
        syms = [r[1] for r in rows]
        self.assertNotIn("UUSDT", syms)
        self.assertIn("BANDUSDT", syms)
        self.assertGreaterEqual(stats.get("stable", 0), 1)

class FourReactions(unittest.TestCase):
    def test_four_bots_with_distinct_emojis_including_the_poster(self):
        bots = b.REACTION_BOTS
        self.assertEqual(len(bots), 4, bots)
        self.assertEqual(bots[0][0], "TELEGRAM_BOT_TOKEN")      # the bot that posts also reacts
        emojis = [e for _, e in bots]
        self.assertEqual(len(set(emojis)), 4, emojis)           # one distinct emoji each

class ReactEveryPublicPost(unittest.TestCase):
    """Every new public post gets the four reactions once, and only once (Mahmoud, Dec 24 2026)."""
    def setUp(self):
        self.log = []
        self.calls = []
    def _react(self, ok_n=None, fail=False):
        def react(chat, mid, log=print, **kw):
            self.calls.append((chat, mid))
            if fail: raise RuntimeError("telegram down")
            n = ok_n if ok_n is not None else len(b.REACTION_BOTS)
            return ["TELEGRAM_BOT_TOKEN"] * n
        return react
    def test_first_run_seeds_the_marker_and_reacts_to_nothing(self):
        st = {}
        done = b.react_new_public_posts(st, log=self.log.append, fetch=lambda: [10, 11, 12],
                                        react=self._react())
        self.assertEqual(done, [])
        self.assertEqual(self.calls, [])
        self.assertEqual(sorted(st["reacted_posts"]), ["10", "11", "12"])
    def test_new_post_gets_the_four_once(self):
        st = {"reacted_posts": {"10": 1, "11": 2}}
        done = b.react_new_public_posts(st, log=self.log.append, fetch=lambda: [10, 11, 12],
                                        react=self._react(), now_ms=999)
        self.assertEqual(done, [12])
        self.assertEqual(self.calls, [(b.PUBLIC_CHAT, 12)])
        self.assertEqual(st["reacted_posts"]["12"], 999)
        self.calls.clear()
        self.assertEqual(b.react_new_public_posts(st, log=self.log.append, fetch=lambda: [10, 11, 12],
                                                  react=self._react(), now_ms=1000), [])
        self.assertEqual(self.calls, [])
    def test_a_partial_reaction_set_is_retried_next_run(self):
        st = {"reacted_posts": {"10": 1}}
        done = b.react_new_public_posts(st, log=self.log.append, fetch=lambda: [10, 11],
                                        react=self._react(ok_n=2), now_ms=5)
        self.assertEqual(done, [])
        self.assertNotIn("11", st["reacted_posts"])
        self.calls.clear()
        done = b.react_new_public_posts(st, log=self.log.append, fetch=lambda: [10, 11],
                                        react=self._react(), now_ms=6)
        self.assertEqual(done, [11])
        self.assertEqual(len(self.calls), 1)
    def test_a_telegram_error_does_not_stop_the_run(self):
        st = {"reacted_posts": {"10": 1}}
        done = b.react_new_public_posts(st, log=self.log.append, fetch=lambda: [10, 11],
                                        react=self._react(fail=True), now_ms=7)
        self.assertEqual(done, [])
        self.assertNotIn("11", st["reacted_posts"])
    def test_seeding_is_saved(self):
        # the first run reacts to nothing, so the marker write must not be skipped: otherwise the
        # next run seeds again and no post ever gets reactions (found in the live run, Dec 24 2026)
        st = {}
        saved = []
        done, changed = b.react_scan_step(st, log=self.log.append, fetch=lambda: [10, 11],
                                          react=self._react(), save=saved.append, now_ms=3)
        self.assertEqual(done, [])
        self.assertTrue(changed)
        self.assertEqual(len(saved), 1)
        self.assertEqual(sorted(saved[0]["reacted_posts"]), ["10", "11"])
    def test_nothing_new_does_not_save(self):
        st = {"reacted_posts": {"10": 1}}
        saved = []
        done, changed = b.react_scan_step(st, log=self.log.append, fetch=lambda: [10],
                                          react=self._react(), save=saved.append, now_ms=4)
        self.assertEqual(done, [])
        self.assertFalse(changed)
        self.assertEqual(saved, [])
    def test_a_new_post_is_saved(self):
        st = {"reacted_posts": {"10": 1}}
        saved = []
        done, changed = b.react_scan_step(st, log=self.log.append, fetch=lambda: [10, 11],
                                          react=self._react(), save=saved.append, now_ms=5)
        self.assertEqual(done, [11])
        self.assertTrue(changed)
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["reacted_posts"]["11"], 5)
    def test_preview_without_markup_falls_back_to_probing(self):
        # a datacenter IP can be served a preview page with no post ids (first live run, Dec 24 2026)
        st = {"reacted_posts": {"10": 1}}
        done = b.react_new_public_posts(st, log=self.log.append, fetch=lambda: [], probe=lambda start: [11],
                                        react=self._react(), now_ms=9, time_lookup=lambda mid: None)
        self.assertEqual(done, [11])
        self.assertEqual(self.calls, [(b.PUBLIC_CHAT, 11)])
    def test_probing_stops_at_the_first_missing_id(self):
        seen = {}
        def exists(mid):
            seen[mid] = True
            return mid in (11, 12)
        self.assertEqual(b.probe_public_post_ids(11, tries=5, exists=exists), [11, 12])
        self.assertEqual(sorted(seen), [11, 12, 13])
    def test_nothing_found_leaves_a_note_and_saves(self):
        st = {}
        saved = []
        done, changed = b.react_scan_step(st, log=self.log.append, fetch=lambda: [], probe=lambda start: [],
                                          react=self._react(), save=saved.append, now_ms=11)
        self.assertEqual(done, [])
        self.assertTrue(changed)
        self.assertIn("no post ids", saved[0]["react_scan_note"])
    def test_a_working_scan_clears_the_note(self):
        st = {"reacted_posts": {"10": 1}, "react_scan_note": "no post ids from the preview page"}
        saved = []
        done, changed = b.react_scan_step(st, log=self.log.append, fetch=lambda: [10],
                                          react=self._react(), save=saved.append, now_ms=12)
        self.assertEqual(done, [])
        self.assertTrue(changed)
        self.assertNotIn("react_scan_note", saved[0])
    def test_a_fetch_error_is_noted_and_never_raises(self):
        def boom():
            raise OSError("network down")
        st = {"reacted_posts": {"10": 1}}
        saved = []
        done, changed = b.react_scan_step(st, log=self.log.append, fetch=boom, react=self._react(),
                                          save=saved.append, now_ms=13)
        self.assertEqual(done, [])
        self.assertTrue(changed)
        self.assertEqual(saved[0]["react_scan_note"], "error OSError")
    def test_a_post_younger_than_three_minutes_waits_for_a_later_run(self):
        # Mahmoud, Dec 27 2026 6:25 PM: never react right after publishing; 3 minutes minimum.
        now = 10 ** 7
        st = {"reacted_posts": {"10": 1}}
        done = b.react_new_public_posts(st, log=self.log.append, fetch=lambda: [(11, now - 90 * 1000)],
                                        react=self._react(), now_ms=now)
        self.assertEqual(done, [])
        self.assertEqual(self.calls, [])
        self.assertNotIn("11", st["reacted_posts"])
        done = b.react_new_public_posts(st, log=self.log.append, fetch=lambda: [(11, now - 90 * 1000)],
                                        react=self._react(), now_ms=now + b.REACT_MIN_AGE_MS)
        self.assertEqual(done, [11])
        self.assertEqual(self.calls, [(b.PUBLIC_CHAT, 11)])

    def test_an_old_post_is_reacted_to_in_the_same_run(self):
        now = 10 ** 7
        st = {"reacted_posts": {"10": 1}}
        done = b.react_new_public_posts(st, log=self.log.append, fetch=lambda: [(11, now - 600 * 1000)],
                                        react=self._react(), now_ms=now)
        self.assertEqual(done, [11])

    def test_an_unknown_publish_time_does_not_block_the_four(self):
        now = 10 ** 7
        st = {"reacted_posts": {"10": 1}}
        done = b.react_new_public_posts(st, log=self.log.append, fetch=lambda: [(11, None)],
                                        react=self._react(), now_ms=now)
        self.assertEqual(done, [11])

    def test_the_marker_stays_bounded(self):
        old = {"%d" % i: i for i in range(b.REACT_MARKER_MAX + 5)}
        st = {"reacted_posts": dict(old)}
        b.react_new_public_posts(st, log=self.log.append, fetch=lambda: [999999], react=self._react(), now_ms=10**6)
        self.assertLessEqual(len(st["reacted_posts"]), b.REACT_MARKER_MAX)
        self.assertIn("999999", st["reacted_posts"])

class ClearStopReactions(unittest.TestCase):
    """A public post whose trade stopped loses the bot reactions; a post that is still open never
    does (Mahmoud, Dec 29 2026, approved as a standing rule)."""

    def setUp(self):
        self.log = []

    def test_clear_extra_one_empty_reaction_per_bot(self):
        import os as _os
        keys = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_BOT_TOKEN_2", "TELEGRAM_BOT_TOKEN_3", "TELEGRAM_BOT_TOKEN_4")
        old = {k: _os.environ.get(k) for k in keys}
        for k in keys:
            _os.environ.pop(k, None)
        _os.environ["TELEGRAM_BOT_TOKEN"] = "t1"
        _os.environ["TELEGRAM_BOT_TOKEN_3"] = "t3"
        calls = []

        def post(tok, chat, mid, emoji):
            calls.append((tok, chat, mid, emoji))
            return tok != "t3"                       # one bot refuses, the others still clear

        try:
            done = b.clear_extra("-1001499166030", 8402, log=self.log.append, post=post)
        finally:
            for k, v in old.items():
                if v is None:
                    _os.environ.pop(k, None)
                else:
                    _os.environ[k] = v
        self.assertEqual([c[0] for c in calls], ["t1", "t3"])     # only the bots that have a token
        self.assertEqual([c[2] for c in calls], [8402, 8402])
        self.assertTrue(all(c[3] is None for c in calls))         # an empty list, never an emoji
        self.assertEqual(done, ["TELEGRAM_BOT_TOKEN"])
        self.assertTrue(any(("refused" in l or "failed" in l) and "TELEGRAM_BOT_TOKEN_3" in l
                            for l in self.log))

    def test_clear_extra_never_touches_the_private_channel(self):
        import os as _os
        old = _os.environ.get("TELEGRAM_BOT_TOKEN_2")
        _os.environ["TELEGRAM_BOT_TOKEN_2"] = "t2"
        calls = []
        try:
            done = b.clear_extra("-1001666696916", 1540, log=self.log.append,
                                 post=lambda *a: calls.append(a) or True)
        finally:
            if old is None:
                _os.environ.pop("TELEGRAM_BOT_TOKEN_2", None)
            else:
                _os.environ["TELEGRAM_BOT_TOKEN_2"] = old
        self.assertEqual(calls, [])
        self.assertEqual(done, [])

    def test_it_refuses_a_trade_whose_stop_is_not_recorded(self):
        calls = []
        open_trade = {"sym": "AAAUSDT", "chats": {"-1001499166030": 8402}}
        self.assertEqual(b.clear_public_stop_reactions(open_trade, log=self.log.append,
                                                       clear=lambda *a, **k: calls.append(a)), [])
        self.assertEqual(calls, [])                  # a post that is still open keeps its reactions

    def _run(self, tracked, getf):
        import os, tempfile
        os.environ["TELEGRAM_CHAT_ID"] = "@chan"
        c = dict(b.CFG)
        st = {"sent": {}, "tracked": tracked}
        sent = []
        sent_fn = lambda m, r=None, chat=None: sent.append((m, r))
        cleared = []
        real = b.clear_public_stop_reactions
        b.clear_public_stop_reactions = lambda t, log=print: cleared.append(dict(t)) or []
        try:
            d = tempfile.mkdtemp()
            path = os.path.join(d, "state.json")
            b.follow_ups(st, tracked["e1"]["t0"] + 25 * 3600000, False, path, getf, sent_fn, c,
                         lambda *a: None)
        finally:
            b.clear_public_stop_reactions = real
        return sent, cleared

    def _stop_getf(self, t0):
        def getf(p, q=None):
            if q and q.get("interval") == "1d":
                return [[t0, "100", "100", "92", "92.5", "0", t0 + 24 * 3600000 - 1]]  # close below 93
            return [[t0, "100", "101", "99", "100", "0", t0 + 59999]]
        return getf

    def test_a_published_stop_clears_the_public_post(self):
        t0 = 999_999_960_000
        tracked = {"e1": {"sym": "AAAUSDT", "p": 100.0, "t0": t0, "posted": t0, "msg": 7,
                          "chats": {"-1001666696916": 1616, "-1001499166030": 8402}}}
        sent, cleared = self._run(tracked, self._stop_getf(t0))
        self.assertEqual(sent, [(b.SL_TEXT, 1616), (b.SL_TEXT, 8402)])   # VIP then public
        self.assertEqual(len(cleared), 1)            # and the public post loses the bot reactions
        self.assertEqual(cleared[0]["chats"]["-1001499166030"], 8402)

    def test_an_open_trade_never_clears(self):
        t0 = 999_999_960_000
        tracked = {"e1": {"sym": "AAAUSDT", "p": 100.0, "t0": t0, "posted": t0, "msg": 7,
                          "chats": {"-1001499166030": 8402}}}
        def getf_up(p, q=None):
            return [[t0, "100", "103", "99", "102", "0", t0 + 59999]]   # target hit, no stop
        sent, cleared = self._run(tracked, getf_up)
        self.assertEqual(cleared, [])                # a post that is still open keeps its reactions
        self.assertEqual(len(sent), 1)               # the target posted as usual

    def test_a_silent_stop_clears_too(self):
        t0 = 999_999_960_000
        tracked = {"e1": {"sym": "AAAUSDT", "p": 100.0, "t0": t0, "posted": t0, "msg": 7, "done": [0],
                          "chats": {"-1001499166030": 8402}}}
        sent, cleared = self._run(tracked, self._stop_getf(t0))
        self.assertEqual(sent, [])                   # nothing is published for a silent stop
        self.assertEqual(len(cleared), 1)            # but the trade is over: the post is cleared


class FollowTest(unittest.TestCase):
    def test_follow_up_once_and_expiry(self):
        import os, tempfile
        os.environ["TELEGRAM_CHAT_ID"] = "@chan"
        c = dict(b.CFG); t0 = 999_999_960_000
        st = {"sent": {}, "tracked": {"e1": {"sym": "AAAUSDT", "p": 100.0, "t0": t0, "posted": t0, "msg": 7},
                                      "e2": {"sym": "BBBUSDT", "p": 100.0, "t0": t0, "posted": t0, "msg": 8}}}
        def getf(p, q=None):
            hi = 102.0 if q["symbol"] == "AAAUSDT" else 101.9
            pre = [[t0 - 60000, '100', '999', '99', '100', 0, t0 - 1]]  # before publication: must be ignored
            return pre + [[t0, '100', str(hi), '99', '100', 0, t0 + 59999]]
        sent = []; sent_fn = lambda m, r=None, chat=None: sent.append((m, r))
        path = tempfile.mktemp()
        f = b.follow_ups(st, t0 + 4000000, False, path, getf, sent_fn, c, lambda *a: None)
        self.assertEqual(f, 0); self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][1], 7); self.assertNotIn("USDT", sent[0][0]); self.assertNotIn("t.me", sent[0][0]); self.assertEqual(st["tracked"]["e1"]["done"], [0])
        b.follow_ups(st, t0 + 4000000, False, path, getf, sent_fn, c, lambda *a: None)
        self.assertEqual(len(sent), 1)   # no repeat
        b.follow_ups(st, t0 + b.FOLLOW_WINDOW_MS + 1, False, path, getf, sent_fn, c, lambda *a: None)
        self.assertEqual(st["tracked"], {})   # expired, never posted
        dry = {"sent": {}, "tracked": {"e1": {"sym": "AAAUSDT", "p": 100.0, "t0": t0, "posted": t0, "msg": 7}}}
        b.follow_ups(dry, t0 + 4000000, True, path, getf, sent_fn, c, lambda *a: None)
        self.assertEqual(len(sent), 1); self.assertIn("e1", dry["tracked"])
    def test_stop_alert_on_a_closed_daily_candle_below_the_stop(self):
        import os, tempfile
        os.environ["TELEGRAM_CHAT_ID"] = "@chan"
        c = dict(b.CFG); t0 = 999_999_960_000
        st = {"sent": {}, "tracked": {"e1": {"sym": "AAAUSDT", "p": 100.0, "t0": t0, "posted": t0, "msg": 7}}}
        def getf(p, q=None):
            if q and q.get("interval") == "1d":
                return [[t0, "100", "100", "92", "92.5", "0", t0 + 24 * 3600000 - 1]]  # daily close below 93
            return [[t0, "100", "101", "99", "100", "0", t0 + 59999]]
        sent = []; sent_fn = lambda m, r=None, chat=None: sent.append((m, r))
        d = tempfile.mkdtemp(); path = os.path.join(d, "state.json"); hp = os.path.join(d, "history.json")
        b.follow_ups(st, t0 + 25 * 3600000, False, path, getf, sent_fn, c, lambda *a: None)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], b.SL_TEXT); self.assertEqual(sent[0][1], 7)   # reply to the original alert
        self.assertNotIn("e1", st["tracked"])          # stop confirmed: following ends here
        rec = b.load_history(hp)["alerts"]["e1"]
        self.assertTrue(rec["closed"]); self.assertEqual(rec["reason"], "stopped")
        self.assertEqual(rec["sl_alert"], t0)
        b.follow_ups(st, t0 + 26 * 3600000, False, path, getf, sent_fn, c, lambda *a: None)
        self.assertEqual(len(sent), 1)   # nothing more for this alert, not even targets

    def test_stop_is_silent_when_a_target_already_posted(self):
        import os, tempfile
        os.environ["TELEGRAM_CHAT_ID"] = "@chan"
        c = dict(b.CFG); t0 = 999_999_960_000
        # e1 already posted TP1 (done [0]); e2 never hit a target
        st = {"sent": {}, "tracked": {
            "e1": {"sym": "AAAUSDT", "p": 100.0, "t0": t0, "posted": t0, "msg": 7, "done": [0]},
            "e2": {"sym": "BBBUSDT", "p": 100.0, "t0": t0, "posted": t0, "msg": 8, "done": []}}}
        def getf(p, q=None):
            if q and q.get("interval") == "1d":
                return [[t0, "100", "100", "92", "92.5", "0", t0 + 24 * 3600000 - 1]]  # daily close below 93
            return [[t0, "100", "101", "99", "100", "0", t0 + 59999]]
        sent = []; sent_fn = lambda m, r=None, chat=None: sent.append((m, r))
        d = tempfile.mkdtemp(); path = os.path.join(d, "state.json"); hp = os.path.join(d, "history.json")
        b.follow_ups(st, t0 + 25 * 3600000, False, path, getf, sent_fn, c, lambda *a: None)
        self.assertEqual(sent, [(b.SL_TEXT, 8)])        # only e2, which never hit a target, posts
        self.assertEqual(st["tracked"], {})             # both stops confirmed: following ends here
        h = b.load_history(hp)["alerts"]
        self.assertEqual(h["e1"]["reason"], "stopped")
        self.assertFalse(h["e1"]["stop_posted"])        # suppressed: a target had already posted
        self.assertEqual(h["e1"]["sl_alert"], t0)
        self.assertTrue(h["e2"]["stop_posted"])         # kept in the record as a real stop post
        b.follow_ups(st, t0 + 26 * 3600000, False, path, getf, sent_fn, c, lambda *a: None)
        self.assertEqual(len(sent), 1)                  # nothing more for either alert

    def test_a_suppressed_event_posts_no_stop_but_still_closes(self):
        import os, tempfile
        os.environ["TELEGRAM_CHAT_ID"] = "@chan"
        t0 = 999_999_960_000
        # e1 is named in suppress_stop_events (TAO); e2 is not and must keep posting its stop
        c = dict(b.CFG); c["suppress_stop_events"] = ["e1"]
        st = {"sent": {}, "tracked": {
            "e1": {"sym": "TAOUSDT", "p": 100.0, "t0": t0, "posted": t0, "msg": 7},
            "e2": {"sym": "BBBUSDT", "p": 100.0, "t0": t0, "posted": t0, "msg": 8}}}
        def getf(p, q=None):
            if q and q.get("interval") == "1d":
                return [[t0, "100", "100", "92", "92.5", "0", t0 + 24 * 3600000 - 1]]  # daily close below 93
            return [[t0, "100", "101", "99", "100", "0", t0 + 59999]]
        sent = []; sent_fn = lambda m, r=None, chat=None: sent.append((m, r))
        logs = []
        d = tempfile.mkdtemp(); path = os.path.join(d, "state.json"); hp = os.path.join(d, "history.json")
        b.follow_ups(st, t0 + 25 * 3600000, False, path, getf, sent_fn, c, logs.append)
        self.assertEqual(sent, [(b.SL_TEXT, 8)])        # e1 suppressed, e2 posts as before
        self.assertEqual(st["tracked"], {})             # both stops confirmed: following ends here
        h = b.load_history(hp)["alerts"]
        self.assertEqual(h["e1"]["reason"], "stopped")
        self.assertEqual(h["e1"]["sl_alert"], t0)
        self.assertFalse(h["e1"]["stop_posted"])        # no post on either channel
        self.assertTrue(h["e1"]["stop_suppressed"])     # and the record says why
        self.assertTrue(h["e2"]["stop_posted"])         # every other coin keeps the general rule
        self.assertNotIn("stop_suppressed", h["e2"])
        self.assertTrue(any("SUPPRESSED stop" in x for x in logs))
        b.follow_ups(st, t0 + 26 * 3600000, False, path, getf, sent_fn, c, logs.append)
        self.assertEqual(len(sent), 1)                  # no retry, nothing more for either alert

    def test_stop_alert_ignores_a_wick_through_the_stop(self):
        import os, tempfile
        os.environ["TELEGRAM_CHAT_ID"] = "@chan"
        c = dict(b.CFG); t0 = 999_999_960_000
        st = {"sent": {}, "tracked": {"e1": {"sym": "AAAUSDT", "p": 100.0, "t0": t0, "posted": t0, "msg": 7}}}
        def getf(p, q=None):
            if q and q.get("interval") == "1d":
                return [[t0, "100", "100", "90", "95", "0", t0 + 24 * 3600000 - 1]]  # wick only
            return [[t0, "100", "101", "99", "100", "0", t0 + 59999]]
        sent = []; path = tempfile.mktemp()
        b.follow_ups(st, t0 + 25 * 3600000, False, path, getf, lambda m, r=None, chat=None: sent.append(m), c, lambda *a: None)
        self.assertEqual(sent, []); self.assertNotIn("sl_alert", st["tracked"]["e1"])

    def test_a_12h_close_below_the_stop_no_longer_posts(self):
        import os, tempfile
        os.environ["TELEGRAM_CHAT_ID"] = "@chan"
        c = dict(b.CFG); t0 = 999_999_960_000
        st = {"sent": {}, "tracked": {"e1": {"sym": "AAAUSDT", "p": 100.0, "t0": t0, "posted": t0, "msg": 7}}}
        def getf(p, q=None):
            if q and q.get("interval") == "12h":
                return [[t0 - 12 * 3600000, "100", "100", "92", "92.5", "0", t0 + 12 * 3600000 - 1]]
            if q and q.get("interval") == "1d":
                return [[t0, "100", "101", "92", "96", "0", t0 + 24 * 3600000 - 1]]  # daily close above 93
            return [[t0, "100", "101", "99", "100", "0", t0 + 59999]]
        sent = []; path = tempfile.mktemp()
        b.follow_ups(st, t0 + 25 * 3600000, False, path, getf, lambda m, r=None, chat=None: sent.append(m), c, lambda *a: None)
        self.assertEqual(sent, [])
        self.assertNotIn("sl_alert", st["tracked"]["e1"])

    def test_follow_window_is_seven_days(self):
        self.assertEqual(b.FOLLOW_WINDOW_MS, 7 * 86400000)

    def test_all_levels(self):
        import os, tempfile
        os.environ["TELEGRAM_CHAT_ID"] = "@chan"
        c = dict(b.CFG); t0 = 999_999_960_000
        st = {"sent": {}, "tracked": {"e1": {"sym": "AAAUSDT", "p": 100.0, "t0": t0, "posted": t0, "msg": 7}}}
        hi = [104.5]
        def getf(p, q=None):
            return [[t0, '100', str(hi[0]), '99', '100', 0, t0 + 59999]]
        sent = []; sent_fn = lambda m, r=None, chat=None: sent.append((m, r)); path = tempfile.mktemp()
        b.follow_ups(st, t0 + 4000000, False, path, getf, sent_fn, c, lambda *a: None)
        self.assertEqual(len(sent), 2); self.assertEqual(sent[0][0], "بفضل الله الهدف الاول ✅"); self.assertIn("الثاني", sent[1][0]); self.assertEqual({r for _, r in sent}, {7}); self.assertIn("e1", st["tracked"])
        b.follow_ups(st, t0 + 4000000, False, path, getf, sent_fn, c, lambda *a: None)
        self.assertEqual(len(sent), 2)
        hi[0] = 126.0
        b.follow_ups(st, t0 + 4000000, False, path, getf, sent_fn, c, lambda *a: None)
        self.assertEqual(len(sent), 4); self.assertEqual(sent[3][0], "بفضل الله الهدف الرابع ✅"); self.assertEqual(st["tracked"], {})
    def test_test_post_only_once(self):
        import tempfile
        p = tempfile.mktemp(); sent = []
        b.test_post(p, lambda m: sent.append(m) or {"result": {"message_id": 1}})
        b.test_post(p, lambda m: sent.append(m) or {"result": {"message_id": 2}})
        self.assertEqual(len(sent), 1)

class LivePrice(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(); self.sp = os.path.join(self.d, "state.json")
    def run_(self, getf, sent):
        return b.run(now_ms=NOW, dry=False, state_path=self.sp, c=CFG, getf=getf, sendf=lambda *a, **k: sent.append(a[0]) or {"result": {"message_id": 5}}, log=lambda *a: None)
    def test_levels_and_tracking_use_publication_price(self):
        LIVE[0] = 80.0; sent = []
        r = self.run_(fake_get(make_klines()), sent)
        self.assertEqual(r["sent"], 1); self.assertIn("💰 Entry Price : 80", sent[0]); self.assertIn("🥇 TP1 ➜ 81.6 (+2%)", sent[0]); self.assertIn("🛑 Stop Loss ➜ 74.4 (-7%)", sent[0])
        self.assertEqual(list(b.load_state(self.sp)["tracked"].values())[0]["p"], 80.0)
    def test_price_fetch_failure_fails_closed(self):
        g0 = fake_get(make_klines()); sent = []
        def g(path, params=None):
            if path.endswith("ticker/price"): raise urllib.error.URLError("x")
            return g0(path, params)
        r = self.run_(g, sent)
        self.assertEqual(sent, []); self.assertEqual(r["failures"], 1); self.assertEqual(b.load_state(self.sp)["sent"], {})

    def test_halal_filter_keeps_only_halal(self):
        d = tempfile.mkdtemp()
        json.dump({"symbols": {"AAA": "halal", "BBB": "haram", "CCC": "conditional", "SKALE": "halal"},
                   "aliases": {"SKL": "SKALE"},
                   "overrides": {"DDD": {"status": "not_listed", "note": "different project"}},
                   "allow": ["halal"]}, open(os.path.join(d, "hl.json"), "w"))
        hl = b.load_halal({"halal_filter": {"enabled": True, "file": os.path.join(d, "hl.json"), "allow": ["halal"]}})
        self.assertEqual(b.halal_status("AAA", hl), "halal")
        self.assertEqual(b.halal_status("BBB", hl), "haram")
        self.assertEqual(b.halal_status("CCC", hl), "conditional")
        self.assertEqual(b.halal_status("ZZZ", hl), "not_listed")
        self.assertEqual(b.halal_status("SKL", hl), "halal")
        self.assertEqual(b.halal_status("DDD", hl), "not_listed")
        rows = [(10, "AAAUSDT", 1.0), (9, "BBBUSDT", 1.0), (8, "CCCUSDT", 1.0),
                (7, "ZZZUSDT", 1.0), (6, "SKLUSDT", 1.0)]
        kept, stats = b.halal_filter(rows, {"quote": "USDT",
                                            "halal_filter": {"enabled": True, "file": os.path.join(d, "hl.json")}},
                                     lambda *a: None)
        self.assertEqual([r[1] for r in kept], ["AAAUSDT", "SKLUSDT"])
        self.assertEqual(stats, {"allowed": 2, "haram": 1, "conditional": 1, "not_listed": 1})

    def test_halal_filter_missing_file_fails_closed(self):
        with self.assertRaises(Exception):
            b.load_halal({"halal_filter": {"enabled": True, "file": "/nonexistent/hl.json"}})

if __name__ == "__main__":
    unittest.main(verbosity=2)


class PumpGuard(unittest.TestCase):
    """User rule, Dec 7 2026: a coin up more than 10% in the last hour is never published."""

    def _kl(self, jump):
        kl = make_klines()
        prev = float(kl[-3][4]); top = prev * jump
        kl[-2][4] = str(top); kl[-2][2] = str(top * 1.001)
        return kl

    def test_blocks_a_coin_up_more_than_10_percent_in_the_last_hour(self):
        kl = self._kl(1.12); msgs = []; log = []
        d = tempfile.mkdtemp()
        b.run(now_ms=NOW, dry=False, state_path=os.path.join(d, 'state.json'),
              c=dict(CFG, max_1h_change_pct=10), getf=fake_get(kl), sendf=lambda *a, **k: msgs.append(a[0]), log=log.append)
        self.assertEqual(msgs, [], log)
        self.assertTrue(any("last hour" in l for l in log), log)

    def test_the_guard_is_what_blocks_it(self):
        kl = self._kl(1.12); msgs = []; log = []
        d = tempfile.mkdtemp()
        b.run(now_ms=NOW, dry=False, state_path=os.path.join(d, 'state.json'),
              c=dict(CFG, max_1h_change_pct=None), getf=fake_get(kl), sendf=lambda *a, **k: msgs.append(a[0]), log=log.append)
        self.assertEqual(len(msgs), 1, log)

    def test_a_coin_below_the_limit_still_publishes(self):
        msgs = []; log = []
        d = tempfile.mkdtemp()
        b.run(now_ms=NOW, dry=False, state_path=os.path.join(d, 'state.json'),
              c=dict(CFG, max_1h_change_pct=10), getf=fake_get(make_klines()), sendf=lambda *a, **k: msgs.append(a[0]), log=log.append)
        self.assertEqual(len(msgs), 1, log)


class TrendFilter(unittest.TestCase):
    """Dec 8 2026: a signal is dropped when the last closed 4h candle is below its EMA, and the
    filter is inert unless the config turns it on."""

    def _series(self, rising, n=200):
        k = []; t0 = (NOW - NOW % IV) - n * IV; p = 100.0
        for i in range(n):
            p *= 1.002 if (rising or i < 150) else 0.99
            k.append([t0 + i * IV, str(p), str(p * 1.001), str(p * 0.999), str(p), "1", t0 + i * IV + IV - 1])
        return k

    def _go(self, rising=True, enabled=True, four_h=None, ma=50):
        d = tempfile.mkdtemp(); msgs = []; log = []
        base = make_klines()
        def g(path, params=None):
            if params and params.get("interval") == "4h":
                return four_h if four_h is not None else self._series(rising)
            return fake_get(base)(path, params)
        b.run(now_ms=NOW, dry=False, state_path=os.path.join(d, "state.json"),
              c=dict(CFG, trend_filter={"enabled": enabled, "interval": "4h", "ma_period": ma}),
              getf=g, sendf=lambda *a, **k: msgs.append(a[0]), log=log.append)
        return msgs, log

    def test_blocks_when_4h_price_is_below_its_ema(self):
        msgs, log = self._go(rising=False)
        self.assertEqual(msgs, [], log)
        self.assertTrue(any("trend filter" in l for l in log), log)

    def test_allows_when_4h_price_is_above_its_ema(self):
        msgs, log = self._go(rising=True)
        self.assertEqual(len(msgs), 1, log)

    def test_filter_is_inert_when_disabled(self):
        msgs, log = self._go(rising=False, enabled=False)
        self.assertEqual(len(msgs), 1, log)

    def test_fails_closed_without_enough_4h_candles(self):
        msgs, log = self._go(four_h=self._series(True, n=10), ma=50)
        self.assertEqual(msgs, [], log)
        self.assertTrue(any("not enough closed 4h candles" in l for l in log), log)

    def test_live_config_turns_the_filter_on_at_1_5x_volume(self):
        self.assertEqual(b.CFG["volume_multiple"], 1.5)
        self.assertTrue(b.CFG["trend_filter"]["enabled"])
        self.assertEqual(b.CFG["trend_filter"]["ma_period"], 200)
        self.assertEqual(b.CFG["max_live_slots"], 2)

    def test_live_config_entry_settings(self):
        """Dec 8 2026: ma_period 20 and rsi_cross_level 45; everything else stays as it was."""
        self.assertEqual(b.CFG["ma_period"], 20)
        self.assertEqual(b.CFG["rsi_cross_level"], 45)
        self.assertEqual(b.CFG["volume_multiple"], 1.5)
        self.assertEqual(b.CFG["max_live_slots"], 2)
        self.assertTrue(b.CFG["trend_filter"]["enabled"])
        self.assertEqual(b.CFG["trend_filter"]["ma_period"], 200)
        self.assertNotIn("record_tp1_result", b.CFG)
        self.assertNotIn("exit_at_tp1", b.CFG)


class PauseMode(unittest.TestCase):
    """Mahmoud, 1 Jan 2027: no trades and no messages until he says otherwise. While paused the bot
    records exactly what a live run would record, and sends nothing at all."""

    def setUp(self):
        self.d = tempfile.mkdtemp(); self.sp = os.path.join(self.d, "state.json"); self.log = []

    def test_the_pause_flag_comes_from_the_environment(self):
        os.environ["PAUSE_PUBLISH"] = "1"
        try:
            self.assertTrue(b.publish_paused())
        finally:
            os.environ.pop("PAUSE_PUBLISH", None)
        self.assertFalse(b.publish_paused())

    def test_paused_mode_records_the_alert_and_sends_nothing(self):
        sent = []
        r = b.run(now_ms=NOW, dry=False, state_path=self.sp, c=CFG, getf=fake_get(make_klines()),
                  sendf=sent.append, log=self.log.append, paused=True)
        self.assertEqual(sent, [], self.log)                    # nothing leaves the bot
        self.assertEqual(r["sent"], 1)                          # but the alert is recorded
        st = b.load_state(self.sp)
        self.assertEqual(list(st["sent"]), [b.event_id("ABCUSDT", CFG["interval"], (NOW - NOW % IV) - IV)])
        h = b.load_history(b.history_path_for(self.sp))
        self.assertEqual(len(h["alerts"]), 1)
        self.assertTrue(list(h["alerts"].values())[0]["paused"])
        self.assertIn("PAUSED, recorded", "\n".join(self.log))
        # resuming does not release it: the first live run has nothing left to publish
        sent2 = []
        r2 = b.run(now_ms=NOW + 15 * 60000, dry=False, state_path=self.sp, c=CFG,
                   getf=fake_get(make_klines()), sendf=sent2.append, log=self.log.append, paused=False)
        self.assertEqual(sent2, [])
        self.assertEqual(r2["sent"], 0)

    def test_paused_mode_records_a_target_hit_without_sending(self):
        t0 = 999_999_960_000
        st = {"sent": {}, "tracked": {"e1": {"sym": "AAAUSDT", "p": 100.0, "t0": t0, "posted": t0, "msg": 7}}}
        def getf(p, q=None):
            if q and q.get("interval") == "1d":
                return [[t0, "100", "100", "99", "100", "0", t0 + 86400000 - 1]]
            return [[t0, "100", "103", "99", "100", "0", t0 + 59999]]
        sent = []
        b.follow_ups(st, t0 + 25 * 3600000, False, self.sp, getf, lambda *a, **k: sent.append(a),
                     CFG, self.log.append, paused=True)
        self.assertEqual(sent, [], self.log)
        self.assertEqual(st["tracked"]["e1"]["done"], [0])       # recorded as posted
        h = b.load_history(b.history_path_for(self.sp))
        self.assertIn("2", h["alerts"]["e1"]["levels"])
        self.assertIn("PAUSED follow-up, recorded", "\n".join(self.log))

    def test_paused_mode_records_a_stop_without_sending(self):
        t0 = 999_999_960_000
        st = {"sent": {}, "tracked": {"e1": {"sym": "AAAUSDT", "p": 100.0, "t0": t0, "posted": t0, "msg": 7}}}
        def getf(p, q=None):
            if q and q.get("interval") == "1d":
                return [[t0, "100", "100", "92", "92.5", "0", t0 + 86400000 - 1]]   # daily close under 93
            return [[t0, "100", "100.5", "99", "100", "0", t0 + 59999]]
        sent, cleared = [], []
        real = b.clear_public_stop_reactions
        b.clear_public_stop_reactions = lambda t, log=print: cleared.append(t)
        try:
            b.follow_ups(st, t0 + 25 * 3600000, False, self.sp, getf, lambda *a, **k: sent.append(a),
                         CFG, self.log.append, paused=True)
        finally:
            b.clear_public_stop_reactions = real
        self.assertEqual(sent, [], self.log)
        self.assertEqual(cleared, [])                            # no Telegram call either
        self.assertNotIn("e1", st["tracked"])
        h = b.load_history(b.history_path_for(self.sp))
        self.assertEqual(h["alerts"]["e1"]["reason"], "stopped")
        self.assertTrue(h["alerts"]["e1"]["sl_alert"])
