#!/usr/bin/env python3
"""Daily pre-breakout watchlist: log top candidates, score them after 24h.

Measurement only. Does not read or write config.json / state.json / history.json,
does not post to Telegram, does not touch the live alert logic.

Variant under test (approved Dec 8 2026): price above the 50h MA and 1h volume
above its 20-bar average. No compression clause (the compression screen was
tested and made results worse). Ranked by volume ratio, top 6 per day, one entry
per symbol per 24h. A 6-symbol random baseline is logged the same way each day,
seeded from the date, so the comparison is apples to apples.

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
H24 = 24 * 3600 * 1000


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


def main():
    now_ms = int(time.time() * 1000)
    day = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
    recs = load_log()
    entries = [r for r in recs if r.get("kind") == "entry"]
    scored = {r["id"] for r in recs if r.get("kind") == "score"}

    # ---------- 1. new entries ----------
    recent = {}
    for e in entries:
        if e.get("variant") == "ma_vol":
            recent[e["symbol"]] = max(recent.get(e["symbol"], 0), int(e["logged_at_ms"]))
    cands = []
    for sym in symbols():
        k = klines(sym, limit=MA_PERIOD + 2)
        if not k or len(k) < MA_PERIOD + 1:
            continue
        closes = [float(x[4]) for x in k]
        vols = [float(x[5]) for x in k]
        if k[-1][6] >= now_ms:            # skip a still-forming candle
            closes, vols, k = closes[:-1], vols[:-1], k[:-1]
        if len(closes) < MA_PERIOD + 1:
            continue
        ma = sum(closes[-MA_PERIOD:]) / MA_PERIOD
        vma = sum(vols[-VOL_PERIOD - 1:-1]) / VOL_PERIOD
        price, vol = closes[-1], vols[-1]
        if not (price > ma and vol > vma and vma > 0):
            continue
        if sym in recent and now_ms - recent[sym] < H24:
            continue
        cands.append(dict(symbol=sym, price=price, vol_ratio=round(vol / vma, 2),
                          bar_close=iso(int(k[-1][6]) + 1), ma50=ma))
    cands.sort(key=lambda c: -c["vol_ratio"])
    new = []
    for i, c in enumerate(cands[:TOP_N], 1):
        new.append(dict(kind="entry", id="pb-%s-%d" % (day, i), logged_at=iso(now_ms),
                        logged_at_ms=now_ms, variant="ma_vol", rank=i, **c))
    rng = random.Random("pb-%s" % day)
    pool = [s for s in symbols() if s not in recent or now_ms - recent[s] >= H24]
    for i, sym in enumerate(rng.sample(pool, min(TOP_N, len(pool))), 1):
        k = klines(sym, limit=2)
        px = float(k[-1][4]) if k else None
        if px is None:
            continue
        new.append(dict(kind="entry", id="rb-%s-%d" % (day, i), logged_at=iso(now_ms),
                        logged_at_ms=now_ms, variant="random", rank=i, symbol=sym, price=px))

    # ---------- 2. score entries older than 24h ----------
    sc = []
    for e in entries:
        # 23h, not 24h: the daily run logs entries a couple of minutes after it starts,
        # so a strict 24h check would skip them until the run after next. The real gate
        # is the 24 complete forward bars below.
        if e["id"] in scored or now_ms - int(e["logged_at_ms"]) < 23 * 3600 * 1000:
            continue
        k = klines(e["symbol"], startTime=int(e["logged_at_ms"]) - 3600 * 1000, limit=30)
        if not k:
            continue
        entry_bar = None
        for x in k:
            if int(x[0]) <= int(e["logged_at_ms"]) < int(x[6]):
                entry_bar = x
                break
        if entry_bar is None:
            continue
        fwd = [x for x in k if int(x[0]) > int(entry_bar[0])][:24]
        if len(fwd) < 24:
            continue
        px = float(e["price"])
        highs = [float(x[2]) for x in fwd]
        lows = [float(x[3]) for x in fwd]
        iu = next((i for i, h in enumerate(highs) if h >= px * UP), None)
        idd = next((i for i, l in enumerate(lows) if l <= px * DN), None)
        up_first = iu is not None and (idd is None or iu < idd)
        dn_first = idd is not None and not up_first
        sc.append(dict(kind="score", id=e["id"], variant=e["variant"], symbol=e["symbol"],
                       logged_at=e["logged_at"], scored_at=iso(now_ms),
                       up_first=up_first, down_first=dn_first,
                       touch_5pct=iu is not None, touch_5pct_down=idd is not None,
                       max_up_pct=round((max(highs) / px - 1) * 100, 2),
                       max_dn_pct=round((min(lows) / px - 1) * 100, 2),
                       net_24h_pct=round((float(fwd[-1][4]) / px - 1) * 100, 2)))

    # ---------- 3. running comparison ----------
    by_id = {e["id"]: e for e in entries}
    allsc = [r for r in recs if r.get("kind") == "score"] + sc
    summary = {}
    for variant in ("ma_vol", "random"):
        rows = [r for r in allsc if r.get("variant") == variant and r["id"] in by_id]
        if not rows:
            summary[variant] = {"n": 0}
            continue
        n = len(rows)
        summary[variant] = dict(
            n=n,
            up_first_pct=round(100.0 * sum(r["up_first"] for r in rows) / n, 1),
            down_first_pct=round(100.0 * sum(r["down_first"] for r in rows) / n, 1),
            touch_5pct=round(100.0 * sum(r["touch_5pct"] for r in rows) / n, 1),
            avg_max_up_pct=round(sum(r["max_up_pct"] for r in rows) / n, 2),
            avg_max_dn_pct=round(sum(r["max_dn_pct"] for r in rows) / n, 2),
            avg_net_24h_pct=round(sum(r["net_24h_pct"] for r in rows) / n, 2))
    days = len({e["logged_at"][:10] for e in entries})
    append(new + sc + [dict(kind="summary", as_of=iso(now_ms), days_logged=days,
                            entries_total=len(entries) + len(new), **summary)])

    # ---------- 4. digest for the Actions log ----------
    print("pre-breakout watchlist %s | new entries %d | scored %d | days logged %d"
          % (day, len(new), len(sc), days))
    for r in new:
        print("  %-5s %-12s %-12.8g %s" % (r["variant"], r["symbol"], r["price"],
                                            ("vol x%.2f" % r["vol_ratio"]) if "vol_ratio" in r else ""))
    for variant in ("ma_vol", "random"):
        s = summary[variant]
        print("%s: %s" % (variant, s))
    return 0


if __name__ == "__main__":
    sys.exit(main())
