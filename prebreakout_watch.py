#!/usr/bin/env python3
"""Daily pre-breakout watchlist: log top candidates, score them after 24h.

Measurement only. Does not read or write config.json / state.json / history.json,
does not post to Telegram, does not touch the live alert logic.

Variant under test: price above the 50h MA and 1h volume above its 20-bar
average. No compression clause. Ranked by volume ratio, top 6 per day, one entry
per symbol per 24h. A 6-symbol random baseline is logged at the same timestamp
with the same rule, seeded from the date, so the comparison is apples to apples.

Method rules (fixed 8 Dec 2026, after the pilot batch):
- Both candidates and controls take the price of the last CLOSED 1h bar at the
  log timestamp; the still-forming bar is never used.
- An entry is scored only when all 24 forward bars exist AND are closed.
- A bar that touches both +5% and -5% inside the same hour is recorded as
  ambiguous and excluded from the up-first / down-first rates.

Append-only JSONL: entries are never edited; scoring appends separate records.
"""
import json, os, random, sys, time, urllib.request, urllib.error
from datetime import datetime, timezone

BASE = os.environ.get("BINANCE_BASE", "https://data-api.binance.vision")
LOG = os.environ.get("PB_LOG", "prebreakout_log.jsonl")
WL = os.environ.get("PB_WATCHLIST", "watchlist.txt")
TOP_N = 6
MA_PERIOD = 50
VOL_PERIOD = 20
UP, DN = 1.05, 0.95
FWD_BARS = 24
H24 = 24 * 3600 * 1000
# Fixed window: the trial collects until this instant, then only finishes scoring.
COLLECT_UNTIL_MS = int(datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc).timestamp() * 1000)
# Entries logged at or after this instant use the fixed method (cohort "v2").
V2_START_MS = int(datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc).timestamp() * 1000)


def http_json(path, params):
    q = "&".join("%s=%s" % (k, v) for k, v in params.items())
    url = "%s%s?%s" % (BASE, path, q)
    for attempt in range(4):
        try:
            with urllib.request.urlopen(url, timeout=20) as r:
                return json.load(r)
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError):
            if attempt == 3:
                return None
            time.sleep(1.5 * (attempt + 1))
    return None


def klines(sym, **params):
    d = http_json("/api/v3/klines", dict(symbol=sym, interval="1h", **params))
    return d if isinstance(d, list) else None


def closed(bar, now_ms):
    return int(bar[6]) < now_ms


def symbols():
    out, seen = [], set()
    with open(WL) as f:
        for line in f:
            s = line.strip().upper()
            if not s or s.startswith("#"):
                continue
            if not s.endswith("USDT"):
                s += "USDT"
            if s not in seen:
                seen.add(s)
                out.append(s)
    return out


def load_log():
    recs = []
    if os.path.exists(LOG):
        with open(LOG) as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        recs.append(json.loads(line))
                    except json.JSONDecodeError:
                        pass
    return recs


def append(recs):
    if not recs:
        return
    with open(LOG, "a") as f:
        for r in recs:
            f.write(json.dumps(r, sort_keys=True) + "\n")


def iso(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def cohort_of(entry):
    return entry.get("cohort") or ("v2" if int(entry["logged_at_ms"]) >= V2_START_MS else "pilot")


def main():
    now_ms = int(time.time() * 1000)
    day = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
    recs = load_log()
    entries = [r for r in recs if r.get("kind") == "entry"]
    scored = {r["id"] for r in recs if r.get("kind") == "score"}
    new = []

    # ---------- 1. new entries (only inside the collection window) ----------
    collecting = now_ms <= COLLECT_UNTIL_MS
    if collecting:
        recent = {}
        for e in entries:
            if e.get("variant") == "ma_vol":
                recent[e["symbol"]] = max(recent.get(e["symbol"], 0), int(e["logged_at_ms"]))
        cands = []
        for sym in symbols():
            k = klines(sym, limit=MA_PERIOD + 2)
            if not k:
                continue
            k = [x for x in k if closed(x, now_ms)]      # last CLOSED bar only
            if len(k) < MA_PERIOD + 1:
                continue
            closes = [float(x[4]) for x in k]
            vols = [float(x[5]) for x in k]
            ma = sum(closes[-MA_PERIOD:]) / MA_PERIOD
            vma = sum(vols[-VOL_PERIOD - 1:-1]) / VOL_PERIOD
            price, vol = closes[-1], vols[-1]
            if not (price > ma and vol > vma and vma > 0):
                continue
            if sym in recent and now_ms - recent[sym] < H24:
                continue
            cands.append(dict(symbol=sym, price=price, vol_ratio=round(vol / vma, 2),
                              bar_close=iso(int(k[-1][6]) + 1), bar_close_ms=int(k[-1][6]) + 1,
                              ma50=ma))
        cands.sort(key=lambda c: -c["vol_ratio"])
        for i, c in enumerate(cands[:TOP_N], 1):
            new.append(dict(kind="entry", id="pb-%s-%d" % (day, i), logged_at=iso(now_ms),
                            logged_at_ms=now_ms, variant="ma_vol", rank=i, cohort="v2", **c))
        rng = random.Random("pb-%s" % day)
        pool = [s for s in symbols() if s not in recent or now_ms - recent[s] >= H24]
        for i, sym in enumerate(rng.sample(pool, min(TOP_N, len(pool))), 1):
            k = klines(sym, limit=3)
            if not k:
                continue
            k = [x for x in k if closed(x, now_ms)]      # same rule as the candidates
            if not k:
                continue
            new.append(dict(kind="entry", id="rb-%s-%d" % (day, i), logged_at=iso(now_ms),
                            logged_at_ms=now_ms, variant="random", rank=i, cohort="v2",
                            symbol=sym, price=float(k[-1][4]),
                            bar_close=iso(int(k[-1][6]) + 1), bar_close_ms=int(k[-1][6]) + 1))

    # ---------- 2. score entries whose 24 forward bars are all closed ----------
    sc = []
    for e in entries:
        if e["id"] in scored:
            continue
        if now_ms - int(e["logged_at_ms"]) < 23 * 3600 * 1000:
            continue
        k = klines(e["symbol"], startTime=int(e["logged_at_ms"]) - 2 * 3600 * 1000, limit=40)
        if not k:
            continue
        # the entry bar: the closed bar recorded on the entry, else the bar containing logged_at
        entry_bar = None
        if e.get("bar_close_ms"):
            for x in k:
                if int(x[6]) + 1 == int(e["bar_close_ms"]):
                    entry_bar = x
                    break
        if entry_bar is None:
            for x in k:
                if int(x[0]) <= int(e["logged_at_ms"]) < int(x[6]):
                    entry_bar = x
                    break
        if entry_bar is None:
            continue
        fwd = [x for x in k if int(x[0]) > int(entry_bar[0])]
        fwd = fwd[:FWD_BARS]
        if len(fwd) < FWD_BARS or not all(closed(x, now_ms) for x in fwd):
            continue                                  # never score on an open candle
        px = float(e["price"])
        highs = [float(x[2]) for x in fwd]
        lows = [float(x[3]) for x in fwd]
        iu = next((i for i, h in enumerate(highs) if h >= px * UP), None)
        idd = next((i for i, l in enumerate(lows) if l <= px * DN), None)
        ambiguous = iu is not None and iu == idd
        up_first = iu is not None and (idd is None or iu < idd)
        dn_first = idd is not None and (iu is None or idd < iu)
        sc.append(dict(kind="score", id=e["id"], variant=e["variant"], cohort=cohort_of(e),
                       symbol=e["symbol"], logged_at=e["logged_at"], scored_at=iso(now_ms),
                       entry_bar_close=iso(int(entry_bar[6]) + 1),
                       bars_used=len(fwd), ambiguous=ambiguous,
                       up_first=up_first, down_first=dn_first,
                       touch_5pct=iu is not None, touch_5pct_down=idd is not None,
                       max_up_pct=round((max(highs) / px - 1) * 100, 2),
                       max_dn_pct=round((min(lows) / px - 1) * 100, 2),
                       net_24h_pct=round((float(fwd[-1][4]) / px - 1) * 100, 2)))

    # ---------- 3. running comparison, per cohort ----------
    by_id = {e["id"]: e for e in entries}
    allsc = [r for r in recs if r.get("kind") == "score"] + sc
    summary = {}
    for coh in ("pilot", "v2"):
        for variant in ("ma_vol", "random"):
            rows = [r for r in allsc if r.get("cohort") == coh and r.get("variant") == variant
                    and r["id"] in by_id]
            if not rows:
                summary["%s_%s" % (coh, variant)] = {"n": 0}
                continue
            dec = [r for r in rows if not r.get("ambiguous")]
            n = len(rows)
            d = max(1, len(dec))
            summary["%s_%s" % (coh, variant)] = dict(
                n=n, ambiguous=sum(1 for r in rows if r.get("ambiguous")),
                up_first_pct=round(100.0 * sum(1 for r in dec if r["up_first"]) / d, 1),
                down_first_pct=round(100.0 * sum(1 for r in dec if r["down_first"]) / d, 1),
                touch_5pct=round(100.0 * sum(1 for r in rows if r["touch_5pct"]) / n, 1),
                avg_max_up_pct=round(sum(r["max_up_pct"] for r in rows) / n, 2),
                avg_max_dn_pct=round(sum(r["max_dn_pct"] for r in rows) / n, 2),
                avg_net_24h_pct=round(sum(r["net_24h_pct"] for r in rows) / n, 2))

    eligible = [e for e in entries if int(e["logged_at_ms"]) <= COLLECT_UNTIL_MS]
    complete = now_ms > COLLECT_UNTIL_MS and all(e["id"] in scored or
                                                 any(r["id"] == e["id"] for r in sc) for e in eligible)
    append(new + sc + [dict(kind="summary", as_of=iso(now_ms), collecting=collecting,
                            collect_until=iso(COLLECT_UNTIL_MS), complete=complete,
                            entries_total=len(entries) + len(new), **summary)])

    # ---------- 4. digest for the Actions log ----------
    print("pre-breakout watchlist %s | collecting=%s | new entries %d | scored %d | eligible %d"
          % (day, collecting, len(new), len(sc), len(eligible)))
    for r in new:
        print("  %-5s %-12s %-12.8g %s" % (r["variant"], r["symbol"], r["price"],
                                            ("vol x%.2f" % r["vol_ratio"]) if "vol_ratio" in r else ""))
    for k in sorted(summary):
        print("%s: %s" % (k, summary[k]))
    print("PB_DONE=%s" % ("true" if complete else "false"))
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a") as f:
            f.write("done=%s\n" % ("true" if complete else "false"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
