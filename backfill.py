#!/usr/bin/env python3
"""Approximate backfill of the panel's history from the bot's sent-alert IDs.

The bot only started keeping outcomes today, so the days before that have no history.
state.json still holds the alert IDs of the last 7 days (symbol|candle|open_time).
For each of them this reconstructs a trade record from public Binance candles:

  entry  ~= close of the 1h candle the alert fired on (the bot posts minutes after it closes)
  posted ~= that candle's close + 2 minutes
  then the same 1m walk the live bot uses: first hit of each target, first hit of the stop, best high.

Records are written with "approx": true. The panel marks a week that contains them as approximate.
Standard library only, same as the bot.

Usage:
  python3 backfill.py                 # dry run: prints what it would write
  python3 backfill.py --write         # writes history.json
  python3 backfill.py --days 7 --write
"""
import json, os, sys, time
import alert_bot as b

POST_LAG_MS = 2 * 60 * 1000   # the bot publishes a couple of minutes after the candle closes


def candle_close_price(getf, sym, open_ms):
    k = getf("/api/v3/klines", {"symbol": sym, "interval": "1h", "startTime": open_ms, "limit": 1})
    if not k: return None, None
    x = k[0]
    if int(x[0]) != int(open_ms): return None, None
    return float(x[4]), int(x[6])   # close price, close time


def backfill(days=7, state_path=None, history_path=None, getf=None, now_ms=None, write=False, log=print):
    getf = getf or b.get
    now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    state_path = state_path or os.environ.get("STATE_FILE", os.path.join(b.HERE, "state.json"))
    history_path = history_path or b.history_path_for(state_path)
    st = b.load_state(state_path)
    hist = b.load_history(history_path)
    pcts = list(b.CFG["reference_levels_pct"])
    sl_pct = b.CFG.get("stop_loss_pct", 7)
    cutoff = now_ms - days * 86400000

    added = skipped = 0
    for eid, sent_ms in sorted(st.get("sent", {}).items(), key=lambda kv: kv[1]):
        if eid in hist["alerts"] or sent_ms < cutoff: continue
        try:
            sym, interval, open_ms = eid.split("|")
            open_ms = int(open_ms)
        except ValueError:
            skipped += 1; continue
        if interval != "1h":      # backfill only knows the 1h layout the bot runs on
            skipped += 1; continue
        try:
            entry, close_ms = candle_close_price(getf, sym, open_ms)
        except b.RateLimited:
            raise
        except Exception as e:
            skipped += 1; log(f"skip {eid}: candle unavailable ({type(e).__name__})"); continue
        if not entry:
            skipped += 1; log(f"skip {eid}: no candle at that open time"); continue
        posted = min(close_ms + POST_LAG_MS, now_ms)
        start = -(-posted // 60000) * 60000
        scan = b.scan_trade(getf, sym, start, now_ms, entry, pcts, sl_pct)
        rec = {"sym": sym, "p": entry, "posted": posted, "t0": open_ms, "msg": None,
               "levels": {str(p): t for p, t in scan["levels"].items() if t is not None},
               "sl": scan["sl"], "best": scan["best"], "last": scan["last"],
               "approx": True, "closed": False}
        if now_ms > posted + b.FOLLOW_WINDOW_MS:
            rec["closed"] = True; rec["closed_at"] = posted + b.FOLLOW_WINDOW_MS; rec["reason"] = "expired"
        hist["alerts"][eid] = rec
        added += 1
        if write: b.save_history(hist, history_path, now_ms)   # save as we go, so a long run can resume
        log("%s %-10s entry~%-10s levels=%s sl=%s best=%.1f%%" % (
            time.strftime("%d/%m %H:%M", time.localtime(posted / 1000)), sym, b._num(entry),
            sorted(rec["levels"].keys(), key=int) or "-", "hit" if rec["sl"] else "-", rec["best"]))
    if write and added:
        b.save_history(hist, history_path, now_ms)
    log(f"backfill: added={added} skipped={skipped} written={'yes' if write and added else 'no (dry run)'}")
    return {"added": added, "skipped": skipped, "written": bool(write and added)}


if __name__ == "__main__":
    days = 7
    if "--days" in sys.argv:
        days = int(sys.argv[sys.argv.index("--days") + 1])
    backfill(days=days, write="--write" in sys.argv)
