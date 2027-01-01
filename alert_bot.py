#!/usr/bin/env python3
"""Binance technical-condition alert bot (dry-run by default). Standard library only.
Neutral "conditions met" messages. Not advice, no prediction, no trading.
Env: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID (e.g. @channelname), DRY_RUN (default 1; 0 = publish),
     STATE_FILE (default state.json). Exit code 1 if a send failed or a rate limit stopped the scan.
"""
import json, os, re, sys, time, datetime, urllib.request, urllib.parse, urllib.error

BASE = os.environ.get("BINANCE_BASE", "https://data-api.binance.vision")
HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "config.json")) as _f: CFG = json.load(_f)
INTERVAL_MS = {"15m": 900000, "1h": 3600000, "4h": 14400000, "1d": 86400000}
STATE_KEEP_MS = 7 * 86400000
HISTORY_FILE = os.environ.get("HISTORY_FILE", os.path.join(HERE, "history.json"))
HISTORY_KEEP_MS = 120 * 86400000

class RateLimited(Exception):
    def __init__(self, where, retry_after):
        super().__init__(f"{where} rate limited/banned, retry_after={retry_after}")
        self.where = where
        self.retry_after = retry_after

def _retry_after(e):
    try: return int(e.headers.get("Retry-After", "0"))
    except Exception: return 0

def get(path, params=None, sleep=time.sleep):
    """429/418 -> raise RateLimited immediately (no retry, caller stops the scan). 5xx/network -> 3 tries."""
    url = BASE + path + ("?" + urllib.parse.urlencode(params) if params else "")
    for i in range(3):
        try:
            with urllib.request.urlopen(url, timeout=20) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (429, 418): raise RateLimited("binance", _retry_after(e))
            if e.code < 500 or i == 2: raise
        except (urllib.error.URLError, TimeoutError):
            if i == 2: raise
        sleep(2 * (i + 1))

def rsi_series(closes, n):
    out = [None] * len(closes)
    if len(closes) <= n: return out
    ag = sum(max(closes[i] - closes[i-1], 0) for i in range(1, n+1)) / n
    al = sum(max(closes[i-1] - closes[i], 0) for i in range(1, n+1)) / n
    val = lambda ag, al: 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    out[n] = val(ag, al)
    for i in range(n+1, len(closes)):
        d = closes[i] - closes[i-1]
        ag = (ag*(n-1) + max(d, 0)) / n
        al = (al*(n-1) + max(-d, 0)) / n
        out[i] = val(ag, al)
    return out

def prepare(k, c=None):
    """Build per-list arrays once (no id()-based cache, so no identity-reuse risk)."""
    c = c or CFG
    closes = [float(x[4]) for x in k]
    return {"k": k, "closes": closes, "highs": [float(x[2]) for x in k],
            "vols": [float(x[5]) for x in k], "rsi": rsi_series(closes, c["rsi_period"])}

def _sma(v, n, i): return sum(v[i-n+1:i+1]) / n

def conditions_at(d, i, c=None):
    c = c or CFG
    closes, highs, vols, rsi = d["closes"], d["highs"], d["vols"], d["rsi"]
    window = [rsi[j] for j in range(i - c["rsi_lookback"], i) if rsi[j] is not None]
    lvl = c["rsi_cross_level"]
    return {
        "rsi_recovery": bool(window) and min(window) < lvl and rsi[i] is not None and rsi[i] > lvl,
        "above_ma": closes[i] > _sma(closes, c["ma_period"], i),
        "volume_spike": vols[i] > c["volume_multiple"] * _sma(vols, c["volume_period"], i-1),
        "breakout": closes[i] > max(highs[i - c["breakout_period"]:i]),
    }

def btc_ok(getf, now_ms, c, log=print):
    """Market filter: last closed BTC candle must close above its N-candle average. Fails closed (False) on any problem."""
    f = c.get("btc_filter")
    if not f: return True
    n = f["ma_period"]
    try:
        k = getf("/api/v3/klines", {"symbol": f["symbol"], "interval": c["interval"], "limit": n + 10})
    except RateLimited: raise
    except Exception as e:
        log(f"btc filter: data unavailable ({type(e).__name__}); no new alerts this run"); return False
    closes = [float(x[4]) for x in k if x[6] < now_ms]
    if len(closes) < n:
        log("btc filter: not enough candles; no new alerts this run"); return False
    ok = closes[-1] > sum(closes[-n:]) / n
    if not ok: log("btc filter: BTC is below its average; no new alerts this run")
    return ok

def trend_ok(getf, sym, now_ms, c, log=print):
    """Trend filter (Dec 8 2026): the last CLOSED 4h candle must close above the EMA of its ma_period.
    Off unless config enables it. Fails closed (False) on any data problem, and says why in the log."""
    t = c.get("trend_filter")
    if not t or not t.get("enabled"): return True
    n = t.get("ma_period", 200)
    try:
        k = getf("/api/v3/klines", {"symbol": sym, "interval": t.get("interval", "4h"), "limit": n + 30})
    except RateLimited: raise
    except Exception as e:
        log(f"trend filter {sym}: 4h data unavailable ({type(e).__name__}); signal skipped"); return False
    closes = [float(x[4]) for x in k if x[6] < now_ms]
    if len(closes) < n + 1:
        log(f"trend filter {sym}: not enough closed 4h candles; signal skipped"); return False
    a = 2.0 / (n + 1); e = sum(closes[:n]) / n
    for v in closes[n:]: e = v * a + e * (1 - a)
    if closes[-1] <= e:
        log(f"trend filter {sym}: 4h close {closes[-1]:g} is below EMA{n} {e:.6g}; not published")
        return False
    return True

def passes(res, c=None):
    c = c or CFG
    return all(res[x] for x in c["required_conditions"]) and sum(res.values()) >= c["min_conditions_met"]

_HALAL_CACHE = {}

def load_halal(c=None):
    """Load the halal rulings file named by config.halal_filter. Cached per path."""
    c = c or CFG
    hf = c.get("halal_filter") or {}
    fn = hf.get("file")
    if not hf.get("enabled") or not fn:
        return None
    path = os.path.join(HERE, fn)
    if path in _HALAL_CACHE:
        return _HALAL_CACHE[path]
    with open(path) as f:
        d = json.load(f)
    raw_over = d.get("overrides") or {}
    hl = {
        "source": d.get("source", ""),
        "symbols": {k.upper(): v for k, v in (d.get("symbols") or {}).items()},
        "aliases": {k.upper(): v.upper() for k, v in (d.get("aliases") or {}).items()},
        "overrides": {k.upper(): (v.get("status") if isinstance(v, dict) else v) for k, v in raw_over.items()},
        "notes": {k.upper(): ((v.get("note") or "") if isinstance(v, dict) else "") for k, v in raw_over.items()},
        "allow": {str(x).lower() for x in (d.get("allow") or hf.get("allow") or ["halal"])},
    }
    _HALAL_CACHE[path] = hl
    return hl

def halal_status(base, hl):
    """Ruling for a Binance base asset: override first, then the exact symbol, then the list's aliases."""
    base = base.upper()
    if base in hl["overrides"]:
        return hl["overrides"][base]
    if base in hl["symbols"]:
        return hl["symbols"][base]
    sym = hl["aliases"].get(base)
    if sym:
        if sym in hl["overrides"]:
            return hl["overrides"][sym]
        return hl["symbols"].get(sym, "not_listed")
    return "not_listed"

def halal_ruling(sym, c=None, hl=None):
    """(status, note) for a pair symbol. (None, "") when the filter is off."""
    c = c or CFG
    hl = hl if hl is not None else load_halal(c)
    if hl is None:
        return None, ""
    quote = (c.get("quote") or "").upper()
    up = sym.upper()
    base = up[:-len(quote)] if quote and up.endswith(quote) else up
    return halal_status(base, hl), (hl["notes"].get(base) or "")

def halal_filter(rows, c=None, log=print):
    """Keep only pairs whose ruling is in allow (halal). Returns (kept_rows, stats).
    A coin with no ruling, a haram ruling, a conditional ruling or a name mismatch is never published."""
    c = c or CFG
    hl = load_halal(c)
    if hl is None:
        return rows, {}
    quote = (c.get("quote") or "").upper()
    kept = []
    stats = {"allowed": 0, "haram": 0, "conditional": 0, "not_listed": 0}
    for row in rows:
        sym = row[1]
        base = sym.upper()[:-len(quote)] if quote and sym.upper().endswith(quote) else sym.upper()
        st = halal_status(base, hl)
        if st in hl["allow"]:
            kept.append(row)
            stats["allowed"] += 1
            continue
        reason = st if st in ("haram", "conditional") else "not_listed"
        stats[reason] += 1
        note = hl["notes"].get(base) or ""
        log("skip %s: %s in the halal list%s" % (sym, reason, (" (" + note + ")") if note else ""))
    return kept, stats

def min_len(c=None):
    c = c or CFG
    return max(c["ma_period"], c["breakout_period"], c["volume_period"] + 1, c["rsi_period"] + c["rsi_lookback"] + 2) + c["cooldown_candles"] + 2

def watchlist(c=None):
    rows, _ = _watch(get, c or CFG)
    return rows

def cairo_day(now_ms):
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Africa/Cairo")
    except Exception:
        tz = datetime.timezone(datetime.timedelta(hours=2))
    return datetime.datetime.fromtimestamp(now_ms / 1000, tz).strftime("%Y-%m-%d")

def live_slots(st, h, now_ms):
    """Trades holding a live slot: every open trade plus every trade that hit its stop today.

    Mahmoud's rules, together (30 Dec 2026 and 1 Jan 2027): the cap is two, and a slot is held by
    - any trade still open - no target hit, not closed - whatever day it was published, and
    - any trade that hit its stop today (Cairo), because a stop does not free a slot the same day.
    A target hit frees the slot at once; an expired trade frees it; tomorrow starts clean of the
    stops, but the trades still open keep their slots. Manual posts never take a slot.

    Why there is no Cairo-day filter on the open trades (1 Jan 2027): the counter used to look only
    at trades published on today's Cairo day, so the first scan after midnight dropped every trade
    still open from the day before and five alerts went out in one day against a cap of two. The
    cap counts every trade that has not hit a target yet, whatever day it was published; only the
    stop half is day-bound, because a stop must hold its slot until that Cairo day ends."""
    today = cairo_day(now_ms)
    alerts = h.get("alerts") or {}
    tracked = st.get("tracked") or {}
    held = []

    def stopped(rec):
        return bool(rec.get("reason") == "stopped" or rec.get("stop_posted")
                    or rec.get("stop_suppressed") or rec.get("sl_alert"))

    for eid, rec in sorted(alerts.items(), key=lambda kv: kv[1].get("posted") or 0):
        if rec.get("levels"):
            continue                      # any target hit frees the slot
        if rec.get("manual") or (tracked.get(eid) or {}).get("manual"):
            continue
        if stopped(rec):
            # the stop's own stamp decides its day (sl_alert is the daily close that triggered it);
            # closed_at can be written later, e.g. by the first scan after the Cairo midnight
            when = rec.get("sl_alert") or rec.get("closed_at") or rec.get("posted") or 0
            try:
                if cairo_day(int(when)) == today:
                    held.append(eid)      # a stop holds its slot until the end of that Cairo day
            except (TypeError, ValueError):
                pass
            continue
        if rec.get("closed"):
            continue                      # expired or fully played out: the slot is free
        held.append(eid)
    for eid in sorted((st.get("slots") or {}), key=lambda e: st["slots"][e]):
        if eid in held or eid in alerts:
            continue
        held.append(eid)                  # published, not in the history yet: still open
    return len(held), held


def seed_slots(st, h, now_ms, log=print):
    """Make the slot ledger hold every automatic trade in the sent map, whatever day it was published,
    not just the ones written since the rule went live.

    It runs every scan and only adds what is missing, so the ledger repairs itself. The gate counts
    open trades from history.json as well, so this is the belt to that braces: a trade that was
    published but is not in the history yet still shows in the ledger. Manual posts are marked manual
    by manual_alert.py and never take a slot."""
    slots = st.setdefault("slots", {})
    added = []
    for eid, posted in (st.get("sent") or {}).items():
        try:
            posted = int(posted)
        except (TypeError, ValueError):
            continue
        if eid in slots:
            continue
        rec = ((h.get("alerts") or {}).get(eid) or {})
        if rec.get("manual") or ((st.get("tracked") or {}).get(eid) or {}).get("manual"):
            continue
        slots[eid] = posted; added.append(eid)
    if added:
        log("live slots: automatic posts added to the ledger: %s" % ", ".join(sorted(added)))
    return slots


def event_id(symbol, interval, open_time_ms): return f"{symbol}|{interval}|{open_time_ms}"

def load_state(path):
    try:
        with open(path) as f: return json.load(f)
    except FileNotFoundError: return {"sent": {}, "blocked_until": {}}

def save_state(path, st, now_ms):
    st.setdefault("blocked_until", {})
    st["sent"] = {k: v for k, v in st["sent"].items() if now_ms - v < STATE_KEEP_MS}
    if "retry" in st:
        st["retry"] = {k: v for k, v in st["retry"].items() if now_ms - v.get("ts", 0) < STATE_KEEP_MS}
        if not st["retry"]: del st["retry"]
    if "daily" in st: st["daily"] = {k: v for k, v in st["daily"].items() if k >= cairo_day(now_ms - 3 * 86400000)}
    if "slots" in st: st["slots"] = {k: v for k, v in st["slots"].items() if now_ms - v < STATE_KEEP_MS}
    tmp = path + ".tmp"
    with open(tmp, "w") as f: json.dump(st, f, indent=1, sort_keys=True)
    os.replace(tmp, path)

def _transient(st, key, log, what, now_ms):
    """A per-event network blip. The event is retried on the next run, so one blip must not fail the run
    (a red run emails the owner); the same event failing twice in a row is a real problem and does fail it."""
    r = st.setdefault("retry", {})
    ent = r.get(key) or {"n": 0}
    ent["n"] = ent["n"] + 1; ent["ts"] = now_ms
    r[key] = ent
    log(f"{what} (attempt {ent['n']}; retried next run)")
    return ent["n"] >= 2

def history_path_for(state_path=None):
    """history.json sits next to state.json unless HISTORY_FILE overrides it."""
    if os.environ.get("HISTORY_FILE"): return os.environ["HISTORY_FILE"]
    if state_path: return os.path.join(os.path.dirname(os.path.abspath(state_path)), "history.json")
    return HISTORY_FILE

def load_history(path=None):
    """Outcome log for the control panel: one record per alert, updated while it is followed."""
    path = path or HISTORY_FILE
    try:
        with open(path) as f: return json.load(f)
    except (FileNotFoundError, ValueError): return {"alerts": {}}

def save_history(h, path=None, now_ms=None):
    path = path or HISTORY_FILE
    now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    alerts = h.setdefault("alerts", {})
    for k in [k for k, v in alerts.items() if v.get("posted") and now_ms - v["posted"] > HISTORY_KEEP_MS]:
        del alerts[k]
    tmp = path + ".tmp"
    with open(tmp, "w") as f: json.dump(h, f, indent=1, sort_keys=True)
    os.replace(tmp, path)

def scan_trade(getf, sym, start_ms, now_ms, entry, pcts, sl_pct):
    """Walk closed 1m candles opened at/after start_ms. Returns the first time each target was reached,
    the first time the stop was reached, the best high (% over entry) and the last close."""
    levels = {p: None for p in pcts}
    sl_time = None; best = 0.0; last = entry
    cur = start_ms
    for _ in range(4):
        k = [x for x in getf("/api/v3/klines", {"symbol": sym, "interval": "1m", "startTime": cur, "limit": 1000})
             if x[6] < now_ms and x[0] >= start_ms]
        for x in k:
            hi, lo, close = float(x[2]), float(x[3]), float(x[4])
            for p in pcts:
                if levels[p] is None and hi >= entry * (1 + p / 100.0): levels[p] = x[0]
            if sl_time is None and lo <= entry * (1 - sl_pct / 100.0): sl_time = x[0]
            if (hi / entry - 1.0) * 100.0 > best: best = (hi / entry - 1.0) * 100.0
            last = close
        if len(k) < 1000: break
        cur = k[-1][6] + 1
    return {"levels": levels, "sl": sl_time, "best": round(best, 2), "last": last}

def _num(x):
    """Plain decimal text, no scientific notation, up to 8 significant digits."""
    if x >= 1000: t = "%.2f" % x
    elif x >= 1: t = "%.4f" % x
    else: t = ("%.8f" % x) if x >= 0.0001 else ("%.10f" % x)
    return t.rstrip("0").rstrip(".") if "." in t else t

TP_MEDALS = ["🥇", "🥈", "🥉", "🏆"]

def _clamp01(x):
    return 0.0 if x < 0 else (1.0 if x > 1 else x)

def score_of(d, i, c=None):
    """0-10 signal-strength score: how far each of the four conditions is met past its trigger.
    A heuristic ranking of this alert's own readings, not a probability of profit and not a backtest result."""
    c = c or CFG
    closes, highs, vols, rsi = d["closes"], d["highs"], d["vols"], d["rsi"]
    ma = _sma(closes, c["ma_period"], i)
    vavg = _sma(vols, c["volume_period"], i - 1)
    hi = max(highs[i - c["breakout_period"]:i])
    parts = [
        _clamp01((rsi[i] - c["rsi_cross_level"]) / 20.0),                          # RSI above the cross level
        _clamp01((closes[i] / ma - 1) / 0.05),                                      # distance above the moving average
        _clamp01((vols[i] / vavg - c["volume_multiple"]) / c["volume_multiple"]),  # volume past the spike multiple
        _clamp01((closes[i] / hi - 1) / 0.03),                                      # distance above the breakout high
    ]
    return round(10.0 * sum(parts) / len(parts), 1)

def btc_regime(getf, now_ms, c, log=print):
    """BULL/BEAR/NEUTRAL from the last closed BTC candle against its average. Shown in the message only;
    returns 'N/A' when the data is unavailable, and never blocks an alert."""
    rg = c.get("btc_regime") or {"symbol": "BTCUSDT", "ma_period": 50, "band_pct": 0.5}
    n = rg["ma_period"]
    try:
        k = getf("/api/v3/klines", {"symbol": rg["symbol"], "interval": c["interval"], "limit": n + 10})
    except RateLimited:
        raise
    except Exception as e:
        log(f"btc regime: data unavailable ({type(e).__name__}); showing N/A")
        return "N/A"
    closes = [float(x[4]) for x in k if x[6] < now_ms]
    if len(closes) < n:
        log("btc regime: not enough candles; showing N/A")
        return "N/A"
    ma = sum(closes[-n:]) / n
    band = rg.get("band_pct", 0.5) / 100.0
    if closes[-1] > ma * (1 + band): return "BULL"
    if closes[-1] < ma * (1 - band): return "BEAR"
    return "NEUTRAL"

def fmt(sym, price, res, rsi_v, chg, close_ms, c=None, score=None, regime=None):
    c = c or CFG
    base = sym[:-len(c["quote"])] if sym.endswith(c["quote"]) else sym
    sl = c.get("stop_loss_pct", 7)   # user-requested line, shown as plain arithmetic from the observed price
    lines = ["🚀 BINANCE SIGNAL",
             "═" * 19,
             "",
             "🪙 Pair      : %s/%s" % (base, c["quote"]),
             "📈 Direction : BUY (SPOT)",
             "",
             "💰 Entry Price : %s" % _num(price),
             "",
             "🎯 Targets",
             ""]
    for i, p in enumerate(c["reference_levels_pct"]):
        medal = TP_MEDALS[i] if i < len(TP_MEDALS) else "•"
        lines.append("%s TP%d ➜ %s (+%g%%)" % (medal, i + 1, _num(price * (1 + p / 100.0)), p))
    lines += ["",
              "🛑 Stop Loss ➜ %s (-%g%%)" % (_num(price * (1 - sl / 100.0)), sl),
              ""]
    # Mahmoud's rule (Dec 23 2026): no score line in any published alert, automatic or manual.
    # score_of() still runs for the control panel and logs; it is simply not printed.
    lines.append("🌐 BTC Regime: %s" % (regime or "N/A"))
    return "\n".join(lines)


# Every channel a coin's own post lives in is tracked per trade in its "chats" map
# (channel id -> that channel's message id), so one follow-up replies under the coin's post
# in each channel. Mahmoud's rule (Dec 23 2026): a manual post goes to the VIP channel and the
# public channel, and its target/stop follow-ups reply under the coin's post in both.


def send(text, reply_to=None, chat=None):
    tok = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = chat or os.environ.get("TELEGRAM_CHAT_ID")
    q = {"chat_id": chat, "text": text}
    if reply_to:  # native Telegram reply to the original alert
        q["reply_to_message_id"] = reply_to; q["allow_sending_without_reply"] = "true"
    data = urllib.parse.urlencode(q).encode()
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage", data, timeout=20) as r:
            body = json.load(r)
    except urllib.error.HTTPError as e:
        try: print("telegram send error: HTTP %s %s" % (e.code, e.read().decode("utf-8", "replace")[:300]))
        except Exception: pass
        if e.code == 429: raise RateLimited("telegram", _retry_after(e))
        raise
    if not body.get("ok"): raise RuntimeError("telegram not ok")
    # No reaction at post time (Mahmoud, Dec 27 2026 6:25 PM): a public post gets the four only
    # once it is at least REACT_MIN_AGE_MS old, and the reaction scan is what puts them there.
    return body

# Extra bots that react to every message this bot posts. Each one needs its token in the
# named env var and must be an admin of the chat; the emoji must be allowed in the channel.
# One reaction per bot, four different emojis (Mahmoud, Dec 24 2026 11:08 PM: "حط الـ٤ على كل
# منشور" - the four go on every new public post, not only on the bot's own). The thumbs-up-only
# round earlier the same day is reverted.
REACTION_BOTS = [
    ("TELEGRAM_BOT_TOKEN", "\U0001F525"),     # the posting bot itself - fire
    ("TELEGRAM_BOT_TOKEN_2", "\U0001F44D"),   # thumbs up
    ("TELEGRAM_BOT_TOKEN_3", "\u2764"),       # red heart
    ("TELEGRAM_BOT_TOKEN_4", "\U0001F44F"),   # clapping hands
]

# Reactions go to the public channel only (Mahmoud, Dec 20 2026: "انا عايز تفاعل في العامه بس").
# The private signals channel gets none, from no bot, including the posting bot itself.
PUBLIC_CHAT = "-1001499166030"
PUBLIC_NAME = "cryptoradar2"
REACTION_CHATS = {PUBLIC_CHAT}

# Automatic alerts go to the public channel too (Mahmoud, Dec 28 2026): a new trade is posted to the
# VIP channel and to the public channel in the same format - same entry, same targets, same stop - and
# both message ids are kept, so every target and stop follow-up replies under the coin's own post in
# each channel. The switch is the PUBLIC_MIRROR repo variable: "all" (every new trade), "once" (the next
# trade, then off) or "off" (VIP only, exactly as before); config.json "public_mirror" is the default
# when the variable is unset.
def public_mirror_mode(c=None, env=None):
    """How alerts mirror to the public channel: "all", "once" (one more alert, then off) or "off".

    PUBLIC_MIRROR (the repo variable) wins; config.json "public_mirror" is the default when it is unset."""
    env = os.environ if env is None else env
    raw = env.get("PUBLIC_MIRROR")
    if raw is None or not str(raw).strip():
        raw = (c or CFG).get("public_mirror", "off")
    if isinstance(raw, bool):
        return "all" if raw else "off"
    v = str(raw).strip().lower()
    if v in ("1", "true", "yes", "on", "all", "every"):
        return "all"
    if v in ("once", "next"):
        return "once"
    return "off"


def public_mirror_on(st, c=None, env=None):
    """Mirror this alert? "once" mirrors exactly one alert - the flag is set when that post lands."""
    mode = public_mirror_mode(c, env)
    if mode == "off":
        return False
    if mode == "once" and (st or {}).get("public_mirror_done"):
        return False
    return True


def send_public(sendf, text):
    """Post the same alert text in the public channel through the same sender."""
    return sendf(text, chat=PUBLIC_CHAT)


def _react_post(token, chat_id, message_id, emoji, timeout=10):
    # emoji None sends an empty list, which clears this bot's own reaction on the message.
    reaction = [] if emoji is None else [{"type": "emoji", "emoji": emoji}]
    body = json.dumps({"chat_id": chat_id, "message_id": message_id,
                       "reaction": reaction}).encode()
    req = urllib.request.Request("https://api.telegram.org/bot%s/setMessageReaction" % token,
                                 data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r).get("ok") is True


def clear_extra(chat_id, message_id, log=print, post=None, bots=None):
    """Take the bot reactions off a public post (Mahmoud, Dec 29 2026: a post whose trade stopped
    out must not keep them). A bot can only clear its own reaction, so every token has to send an
    empty list - the same four bots that put them there. Best effort: never raises, never blocks
    the stop post."""
    done = []
    if not chat_id or not message_id:
        return done
    if str(chat_id) not in REACTION_CHATS:
        return done
    for env_name, _emoji in (bots if bots is not None else REACTION_BOTS):
        token = os.environ.get(env_name)
        if not token:
            continue
        try:
            ok = (post or _react_post)(token, chat_id, message_id, None)
            log("clear reaction via %s: %s" % (env_name, "ok" if ok else "refused"))
            if ok:
                done.append(env_name)
        except Exception as e:
            log("clear reaction via %s failed: %s" % (env_name, type(e).__name__))
    return done


def clear_public_stop_reactions(t, log=print, clear=None):
    """Clear the bot reactions on the coin's public post after its trade stopped.

    Only a stopped trade gets here, and the function refuses a trade whose stop is not recorded,
    so a post that is still open can never lose its reactions."""
    t = t or {}
    if not t.get("sl_alert"):
        return []
    chats = t.get("chats") or {}
    mid = chats.get(str(PUBLIC_CHAT)) or chats.get(PUBLIC_CHAT)
    if not mid:
        return []
    return (clear or clear_extra)(PUBLIC_CHAT, mid, log=log)


def react_extra(chat_id, message_id, log=print, post=None, bots=None):
    """One reaction per extra bot on a message that was just posted. Never raises."""
    post = post or _react_post
    done = []
    if not chat_id or not message_id:
        return done
    if str(chat_id) not in REACTION_CHATS:
        return done
    for env_name, emoji in (bots if bots is not None else REACTION_BOTS):
        token = os.environ.get(env_name)
        if not token:
            continue
        try:
            ok = post(token, chat_id, message_id, emoji)
            log("reaction %s via %s: %s" % (emoji, env_name, "ok" if ok else "refused"))
            if ok:
                done.append(env_name)
        except Exception as e:
            log("reaction %s via %s failed: %s" % (emoji, env_name, type(e).__name__))
    return done

# Every new public post gets the four bot reactions (Mahmoud, Dec 24 2026 11:08 PM). The bot
# cannot read channel history through the Bot API, so the public web preview is the source of
# post ids; the marker in state.json keeps each post from being reacted to twice.
PUBLIC_PREVIEW_URL = "https://t.me/s/%s" % PUBLIC_NAME
REACT_MARKER_KEY = "reacted_posts"
REACT_MARKER_MAX = 400        # keep the marker bounded; ids are only compared, never reused
REACT_POSTS_PER_RUN = 5       # cap the work one run can do, so a backlog cannot spam the API
REACT_PROBE_TRIES = 6         # ids to probe after the newest known one when the preview page has no markup
# Mahmoud (Dec 27 2026 6:25 PM, voice): no reaction right after publishing. The four go on a
# post only once it is at least this old; a run that finds a younger post leaves it for the
# run after (never immediate, never skipped).
REACT_MIN_AGE_MS = 3 * 60 * 1000
REACT_UA = "Mozilla/5.0 (compatible; binance-alerts-bot)"


def _tg_page(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": REACT_UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def latest_public_post_ids(timeout=15):
    """Post ids currently visible on the public channel's web preview, oldest first."""
    page = _tg_page(PUBLIC_PREVIEW_URL, timeout=timeout)
    return sorted({int(x) for x in re.findall(r'data-post="%s/(\d+)"' % PUBLIC_NAME, page)})


def _parse_tg_datetime(value):
    """Telegram's datetime="2026-12-27T16:25:11+00:00" -> epoch ms, or None."""
    try:
        return int(datetime.datetime.strptime(value, "%Y-%m-%dT%H:%M:%S%z").timestamp() * 1000)
    except Exception:
        return None


def public_post_times(timeout=15):
    """{post id: publish time in ms} from the public channel's web preview (None when unknown)."""
    page = _tg_page(PUBLIC_PREVIEW_URL, timeout=timeout)
    out = {}
    for block in page.split("tgme_widget_message_wrap")[1:]:
        m = re.search(r'data-post="%s/(\d+)"' % PUBLIC_NAME, block)
        if not m:
            continue
        d = re.search(r'datetime="([^"]+)"', block)
        out[int(m.group(1))] = _parse_tg_datetime(d.group(1)) if d else None
    return out


def _public_post_time(mid, timeout=10):
    """Publish time of one post from its embed page, or None."""
    try:
        page = _tg_page("https://t.me/%s/%d?embed=1&mode=tme" % (PUBLIC_NAME, int(mid)), timeout=timeout)
    except Exception:
        return None
    m = re.search(r'datetime="([^"]+)"', page)
    return _parse_tg_datetime(m.group(1)) if m else None


def latest_public_posts(timeout=15):
    """[(post id, publish time in ms)] from the public preview, oldest first.

    The time is what the 3-minute rule is checked against, so a post whose block carries no
    datetime gets one more try on its embed page rather than being reacted to blind."""
    times = public_post_times(timeout=timeout)
    out = []
    for mid in sorted(times):
        ts = times[mid]
        if ts is None:
            ts = _public_post_time(mid)
        out.append((mid, ts))
    return out


def probe_public_post_ids(start, tries=REACT_PROBE_TRIES, exists=None):
    """Ids that exist from `start` upward, up to the first gap.

    Fallback for a run whose preview page came back without the post markup: a datacenter IP
    can be served a stripped page, and without a second source the scan would go quiet without
    saying so (first live run, Dec 24 2026)."""
    exists = exists or _public_post_exists
    out = []
    mid = int(start)
    for _ in range(tries):
        if not exists(mid):
            break
        out.append(mid)
        mid += 1
    return out


def _public_post_exists(mid, timeout=10):
    try:
        page = _tg_page("https://t.me/%s/%d?embed=1&mode=tme" % (PUBLIC_NAME, int(mid)), timeout=timeout)
    except Exception:
        return False
    return "tgme_widget_message_bubble" in page and "Post not found" not in page


def react_new_public_posts(st, log=print, fetch=None, react=None, limit=REACT_POSTS_PER_RUN, now_ms=None,
                           probe=None, min_age_ms=REACT_MIN_AGE_MS, time_lookup=None):
    """Put the four bot reactions on every public post that has not had them yet.

    The first run only seeds the marker (state["reacted_posts"]) with what is already on the
    channel, so deploying this never sprays reactions over old posts. After that, any post id
    that is not in the marker gets the four reactions once; a post counts as done only when all
    four landed, so a partial (or rate-limited) post is retried on the next run.
    Returns the list of post ids that were fully reacted to this run."""
    fetch = fetch or latest_public_posts
    react = react or react_extra
    probe = probe or probe_public_post_ids
    time_lookup = time_lookup or _public_post_time
    now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    times = {}
    ids = []
    for item in fetch():
        if isinstance(item, (tuple, list)):
            mid, ts = int(item[0]), item[1]
            if ts:
                times[mid] = int(ts)
        else:
            mid = int(item)
        ids.append(mid)
    ids = sorted(set(ids))
    seen = st.get(REACT_MARKER_KEY)
    if not ids and isinstance(seen, dict) and seen:
        ids = probe(max(int(k) for k in seen) + 1)
        if ids:
            log("reaction scan: preview page had no post ids; probed %s" % (ids,))
            for mid in ids:                      # the 3-minute rule needs a publish time
                ts = time_lookup(mid)
                if ts:
                    times[int(mid)] = int(ts)
    if not ids:
        return []
    if not isinstance(seen, dict):
        st[REACT_MARKER_KEY] = {str(i): now_ms for i in ids}
        log("reaction scan: seeded %d existing public posts; only newer posts get reactions" % len(ids))
        return []
    todo = [i for i in ids if str(i) not in seen]
    if not todo:
        return []
    done = []
    for mid in todo[:limit]:
        published = times.get(mid)
        if published and min_age_ms and now_ms - published < min_age_ms:
            log("reaction scan: post %s is %d s old; the four wait %d min"
                % (mid, max(0, (now_ms - published) // 1000), min_age_ms // 60000))
            continue
        try:
            got = react(PUBLIC_CHAT, mid, log=log)
        except Exception as e:
            log("reaction scan: post %s failed (%s); retried next run" % (mid, type(e).__name__))
            continue
        if len(got) == len(REACTION_BOTS):
            seen[str(mid)] = now_ms
            done.append(mid)
        else:
            log("reaction scan: post %s got %d of %d reactions; retried next run"
                % (mid, len(got), len(REACTION_BOTS)))
    if len(seen) > REACT_MARKER_MAX:
        for k in sorted(seen, key=lambda x: seen[x])[:len(seen) - REACT_MARKER_MAX]:
            seen.pop(k, None)
    if done:
        log("reaction scan: four reactions on %d new public post(s): %s" % (len(done), done))
    return done


FOLLOW_WINDOW_MS = 7 * 86400000   # follow each alert for 7 days (Mahmoud's choice, Dec 6 2026), not 48h
LEVEL_NAMES = ["الاول", "الثاني", "الثالث", "الرابع", "الخامس", "السادس"]

def _pct(p):
    return "%g" % p

def follow_text(i, pct):
    name = LEVEL_NAMES[i] if i < len(LEVEL_NAMES) else str(i + 1)
    return "بفضل الله الهدف %s ✅" % name

def _record(rec, scan, pcts):
    """Copy one scan into the history record (first-hit times, best high, last price)."""
    lv = rec.setdefault("levels", {})
    for p in pcts:
        if scan["levels"].get(p) is not None and lv.get(str(p)) is None:
            lv[str(p)] = scan["levels"][p]
    if scan.get("sl") is not None and rec.get("sl") is None: rec["sl"] = scan["sl"]
    rec["best"] = max(rec.get("best") or 0.0, scan.get("best") or 0.0)
    rec["last"] = scan.get("last")
    return rec

SL_TEXT = "🛑 وقف الخسارة — إغلاق شمعة يومية تحت سعر الوقف"

def sl_close_hit(getf, sym, post_ms, now_ms, stop):
    """First 1D candle that CLOSED after the alert was posted with its close below the stop price.
    A wick through the stop does not count: only a closed daily candle below it does (Mahmoud's rule, Dec 21 2026,
    replacing the 12h close)."""
    k = getf("/api/v3/klines", {"symbol": sym, "interval": "1d", "startTime": post_ms - 24 * 3600000, "limit": 1000})
    for x in k:
        if x[6] >= now_ms: continue      # candle not closed yet
        if x[6] <= post_ms: continue     # closed before the alert existed
        if float(x[4]) < stop: return x[0]
    return None

def _manual_public_ids():
    """event id -> public channel message id, read from the manual publish log (older manual posts)."""
    out = {}
    try:
        with open(os.path.join(HERE, "manual_fallbacks.jsonl")) as f:
            for line in f:
                line = line.strip()
                if not line: continue
                try: rec = json.loads(line)
                except Exception: continue
                ev, pub = rec.get("event"), rec.get("msg_public")
                if ev and pub: out[str(ev)] = pub
    except Exception:
        pass
    return out


def _public_post_id(sym):
    """Look this coin's own post up in the public channel's web preview (the bot API cannot search a
    channel). Returns the newest message id that carries the coin, or None. Used only when the stored
    id is missing, so a follow-up still threads instead of going out standalone."""
    try:
        base = str(sym or "").upper()
        if not base: return None
        base = base[:-4] if base.endswith("USDT") else base
        if not base: return None
        req = urllib.request.Request("https://t.me/s/" + PUBLIC_NAME, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read().decode("utf-8", "replace")
        pat = re.compile(r"\b" + re.escape(base) + r"\s*/\s*USDT\b|\b" + re.escape(base) + r"USDT\b")
        found = None
        for blk in raw.split('data-post="')[1:]:
            pid = blk.split('"')[0]
            if not pid.rsplit("/", 1)[-1].isdigit(): continue
            if not pat.search(blk): continue
            if "tgme_widget_message_reply" in blk: continue   # a follow-up, not the coin's own post
            found = int(pid.rsplit("/", 1)[-1])
        return found
    except Exception as e:
        print("public post lookup failed for %s: %s" % (sym, type(e).__name__))
        return None


def chats_for(t, eid=None, lookup=False):
    """channel id -> message id of this coin's own post. Public and private ids differ for the same coin."""
    chats = dict((str(k), v) for k, v in ((t or {}).get("chats") or {}).items()
                 if v and str(k) not in ("None", "null", ""))
    if not chats and (t or {}).get("msg"):
        main = os.environ.get("TELEGRAM_CHAT_ID") or (t or {}).get("chat")
        if main: chats[str(main)] = t["msg"]
    if eid:
        pub = _manual_public_ids().get(str(eid))
        if pub: chats.setdefault(PUBLIC_CHAT, pub)
    if lookup and (t or {}).get("manual") and str(PUBLIC_CHAT) not in chats:
        # A mirrored automatic alert and a manual post both store their public id above, so this lookup
        # only serves an older manual trade recorded before the public id was kept. A plain automatic
        # alert with the mirror off is not in the public channel, so it is never looked up there.
        mid = _public_post_id((t or {}).get("sym"))
        if mid: chats[str(PUBLIC_CHAT)] = mid
    return chats


def send_update(text, t, eid, sendf, log=print):
    """Post one follow-up as a reply to the coin's own post, in every channel that has one.
    Mahmoud's rule (Dec 20 2026): an update must thread under the coin's post in that same channel,
    never go out standalone. A channel with no stored id is skipped; one failing channel does not
    stop the others, and only a total failure is raised so the caller can retry."""
    chats = chats_for(t, eid, lookup=True)
    if not chats:
        log("no post to reply to for %s; nothing sent (a follow-up never goes out standalone)" % eid)
        return []
    ok = []; last = None
    for chat, mid in chats.items():
        try:
            sendf(text, mid, chat)
            ok.append(chat)
        except RateLimited:
            raise
        except Exception as e:
            last = e
            log("update to %s failed: %s" % (chat, type(e).__name__))
    if chats and not ok and last is not None:
        raise last
    return ok


def follow_ups(st, now_ms, dry, state_path, getf, sendf, c, log, history_path=None, paused=False):
    """Observation only: after an alert, if any closed 1m candle opened after publication has a high at or above
    a reference level (+pct of the alert price), post once per level (all levels in reference_levels_pct).
    Not a realized profit. Tracking ends after the last level is posted or after the follow window (7 days).
    Each run also writes what the trade has reached so far into history.json for the control panel."""
    history_path = history_path or history_path_for(state_path)
    fails = 0; posted = 0
    tr = st.setdefault("tracked", {})
    pcts = list(c["reference_levels_pct"])
    sl_pct = c.get("stop_loss_pct", 7)
    # Per-trade stop suppression (Mahmoud, Dec 30 2026, TAO): an event listed here still gets its stop
    # recorded and the trade closed, but no stop message goes to either channel. The general stop rule
    # is untouched for every other coin.
    suppress_stops = set(c.get("suppress_stop_events") or [])
    hist = None if dry else load_history(history_path)
    dirty = False
    for eid, t in list(tr.items()):
        post_ms = t.get("posted") or t["t0"]
        start = -(-post_ms // 60000) * 60000
        rec = None
        if hist is not None:
            rec = hist["alerts"].setdefault(eid, {"sym": t["sym"], "p": t["p"], "posted": post_ms, "t0": t["t0"],
                                                   "msg": t.get("msg"), "levels": {}, "sl": None, "best": 0.0,
                                                   "closed": False})
            dirty = True
        if now_ms > post_ms + FOLLOW_WINDOW_MS:
            if rec is not None:
                _record(rec, scan_trade(getf, t["sym"], start, now_ms, t["p"], pcts, sl_pct), pcts)
                rec["closed"] = True; rec["closed_at"] = now_ms; rec["reason"] = "expired"
                save_history(hist, history_path, now_ms); dirty = False
            del tr[eid]; log(f"follow-up expired: {eid}"); continue
        done = t.setdefault("done", [])
        todo = [i for i in range(len(pcts)) if i not in done]
        if not todo:
            if rec is not None:
                rec["closed"] = True; rec["closed_at"] = now_ms; rec["reason"] = "all_levels"
                save_history(hist, history_path, now_ms); dirty = False
            del tr[eid]; continue
        # 1-minute candles that OPENED after the alert was published and have closed; nothing from before publication counts
        scan = scan_trade(getf, t["sym"], start, now_ms, t["p"], pcts, sl_pct)
        if rec is not None: _record(rec, scan, pcts)
        # stop-loss alert: fires only when a daily (1D) candle CLOSES below the stop line, once per alert,
        # posted as a reply to the original alert. The first -7% touch stays recorded silently in rec["sl"].
        # Once the stop is confirmed the alert is closed for good: no target posts after it.
        if not t.get("sl_alert"):
            stop = t["p"] * (1 - sl_pct / 100.0)
            hit = sl_close_hit(getf, t["sym"], post_ms, now_ms, stop)
            if hit is not None:
                # Mahmoud's rule (Dec 8 2026): a trade that already posted at least one target is
                # closed silently when the stop condition triggers; nothing goes to the channel.
                silent = bool(t.get("done"))
                suppressed = eid in suppress_stops
                if suppressed and not silent:
                    log(f"[SUPPRESSED stop] {eid}: stop confirmed, no post (suppressed by config)")
                elif silent:
                    log(f"[SILENT stop] {eid}: closed at the stop, no post (targets already posted: {t.get('done')})")
                else:
                    log(("[DRY-RUN stop] " if dry else "[SEND stop] ") + SL_TEXT + "\n---")
                sent_stop = dry or silent or suppressed or paused
                if not dry and not paused and not silent and not suppressed:
                    try:
                        send_update(SL_TEXT, t, eid, sendf, log)
                        sent_stop = True
                    except RateLimited: raise
                    except Exception as e:
                        if _transient(st, "stop:" + eid, log, f"stop alert send failed for {eid}: {type(e).__name__}", now_ms):
                            fails += 1
                        save_state(state_path, st, now_ms)
                if sent_stop:
                    st.get("retry", {}).pop("stop:" + eid, None)
                    t["sl_alert"] = hit
                    if rec is not None:
                        rec["sl_alert"] = hit
                        rec["stop_posted"] = not silent and not suppressed
                        if suppressed:
                            rec["stop_suppressed"] = True
                        rec["closed"] = True; rec["closed_at"] = now_ms; rec["reason"] = "stopped"
                    if not dry and not paused:
                        # the trade is over - a published stop or a silent one: the coin's public
                        # post must not keep the bot reactions (Mahmoud, Dec 29 2026). Best effort,
                        # and only ever for a trade whose stop is recorded, never an open one.
                        clear_public_stop_reactions(t, log)
                    if not dry:
                        del tr[eid]                      # stop confirmed: following ends here
                        save_state(state_path, st, now_ms)
                        if hist is not None: save_history(hist, history_path, now_ms); dirty = False
                        if not silent:
                            posted += 1
                            if posted >= 10:
                                if dirty and hist is not None: save_history(hist, history_path, now_ms)
                                return fails
                continue
        for i in todo:
            if scan["levels"][pcts[i]] is None: break
            msg = follow_text(i, pcts[i])  # sentence only, sent as a native reply to the original alert
            log(("[DRY-RUN follow-up] " if dry else
                 ("[PAUSED follow-up, recorded] " if paused else "[SEND follow-up] ")) + msg + "\n---")
            if dry: continue
            if not paused:
                try:
                    send_update(msg, t, eid, sendf, log)
                except RateLimited: raise
                except Exception as e:
                    if _transient(st, "follow:%s:%d" % (eid, i), log, f"follow-up send failed for {eid}: {type(e).__name__}", now_ms):
                        fails += 1
                    save_state(state_path, st, now_ms)
                    break
            done.append(i)
            st.get("retry", {}).pop("follow:%s:%d" % (eid, i), None)
            if len(done) >= len(pcts):
                if rec is not None:
                    rec["closed"] = True; rec["closed_at"] = now_ms; rec["reason"] = "all_levels"
                del tr[eid]
            save_state(state_path, st, now_ms)
            if hist is not None: save_history(hist, history_path, now_ms); dirty = False
            posted += 1
            if posted >= 10:
                if dirty and hist is not None: save_history(hist, history_path, now_ms)
                return fails
    if dirty and hist is not None: save_history(hist, history_path, now_ms)
    return fails

TEST_TEXT = "اختبار تشغيل التنبيهات الفنية، ليست توصيات شراء أو بيع"

def test_post(state_path=None, sendf=None):
    """One-time approved channel test post. Guarded so it can never send twice."""
    sendf = sendf or send
    path = state_path or os.environ.get("STATE_FILE", os.path.join(HERE, "state.json"))
    st = load_state(path)
    if st.get("test_post_done"):
        print("test post already done; not sending"); return 0
    body = sendf(TEST_TEXT)
    st["test_post_done"] = int(time.time() * 1000)
    save_state(path, st, st["test_post_done"])
    print("test post sent, message_id:", ((body.get("result") or {}).get("message_id")))
    return 0

PANEL_UA = "binance-alerts-bot/1.0 (+https://github.com/mahmoud-kamel883/binance-alerts)"

def panel_paused(log=print):
    """Ask the control panel whether publishing is paused. Fail-open: an unreachable panel never stops the bot.
    Sends a real User-Agent: Cloudflare fronts the panel and rejects python-urllib's default UA with 403."""
    url = os.environ.get("PANEL_STATE_URL")
    if not url: return False
    req = urllib.request.Request(url, headers={"User-Agent": PANEL_UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return bool(json.load(r).get("paused"))
    except urllib.error.HTTPError as e:
        try: body = e.read().decode("utf-8", "replace").strip().replace("\n", " ")[:120]
        except Exception: body = ""
        log("panel state unavailable (HTTP %s: %s); running unpaused" % (e.code, body))
        return False
    except Exception as e:
        log("panel state unavailable (%s); running unpaused" % type(e).__name__)
        return False

def publish_paused():
    """Pause switch (Mahmoud, 1 Jan 2027: no trades and no messages until he says otherwise).
    While it is on the bot keeps scanning and keeps state.json / history.json up to date exactly as a
    live run would - alerts, targets and stops are recorded as if published - but nothing is sent to
    Telegram, no public mirror, no reactions and no card. So resuming does not release a backlog:
    the events covered by the pause are already recorded, and the next new one is the first to go out."""
    return os.environ.get("PAUSE_PUBLISH", "0") == "1"


def run(now_ms=None, dry=True, state_path=None, c=None, getf=None, sendf=None, log=print, paused=None):
    c = c or CFG; getf = getf or get; sendf = sendf or send
    now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    state_path = state_path or os.environ.get("STATE_FILE", os.path.join(HERE, "state.json"))
    st = load_state(state_path)
    st.setdefault("blocked_until", {})
    for svc, until in st["blocked_until"].items():
        if now_ms < until:
            # A saved block is a deliberate skip, not a failure: log it with the end time and
            # exit 0 so a rate-limited window does not show up as a red run (20 Dec 2026).
            until_eet = datetime.datetime.fromtimestamp(
                until / 1000, datetime.timezone(datetime.timedelta(hours=2))).strftime("%d %b %H:%M:%S EET")
            msg = f"{svc} blocked until {until} ({until_eet}) (saved from an earlier rate limit); not calling APIs"
            log("SKIP: " + msg + " - no scan this run, exiting 0")
            return {"sent": 0, "failures": 0, "stopped": msg, "skipped": True}
    ivl = INTERVAL_MS[c["interval"]]
    sent = failures = 0; stopped = None
    paused = publish_paused() if paused is None else paused
    if paused:
        log("PUBLISH PAUSED (PAUSE_PUBLISH=1): scanning and recording, sending nothing")
    panel = panel_paused(log)
    if panel: log("paused from the control panel: no new alerts this run (follow-ups still run)")
    scanned = evaluated = short = stale = all_pass = dup = cooldown = capped = pumped = trend_blocked = 0
    cond_hits = {k: 0 for k in ("rsi_recovery", "above_ma", "volume_spike", "breakout")}
    hstats = {}
    h_slots = load_history(history_path_for(state_path))
    seed_slots(st, h_slots, now_ms, log)
    try:
        failures += follow_ups(st, now_ms, dry, state_path, getf, sendf, c, log, history_path_for(state_path), paused=paused)
        rows, hstats = _watch(getf, c, log) if (not panel and btc_ok(getf, now_ms, c, log)) else ([], {})
        for qv, sym, chg in rows:
            scanned += 1
            k = getf("/api/v3/klines", {"symbol": sym, "interval": c["interval"], "limit": 120})
            k = [x for x in k if x[6] < now_ms]            # closed candles only
            if len(k) < min_len(c):
                short += 1; continue
            if now_ms - k[-1][6] > 2 * ivl:                 # stale-data check
                stale += 1; log(f"skip {sym}: last closed candle is stale"); continue
            d = prepare(k, c); i = len(k) - 1
            res = conditions_at(d, i, c)
            evaluated += 1
            for _ck, _cv in res.items():
                if _cv: cond_hits[_ck] = cond_hits.get(_ck, 0) + 1
            if not passes(res, c): continue
            all_pass += 1
            if not trend_ok(getf, sym, now_ms, c, log):
                trend_blocked += 1; continue
            # user rule (Dec 7 2026): never publish a coin that is up more than max_1h_change_pct in the last hour
            lim1h = c.get("max_1h_change_pct")
            if lim1h is not None:
                _prev, _cur = d["closes"][i - 1], d["closes"][i]
                ch1h = (_cur / _prev - 1.0) * 100.0 if _prev > 0 else 0.0
                if ch1h > lim1h:
                    pumped += 1
                    log("skip %s: up %.1f%% in the last hour (limit %g%%); not published" % (sym, ch1h, lim1h))
                    continue
            eid = event_id(sym, c["interval"], k[i][0])
            today = cairo_day(now_ms)
            max_slots = c.get("max_live_slots", 2)
            if max_slots:
                used, open_evs = live_slots(st, h_slots, now_ms)
                if used + sent >= max_slots:
                    capped += 1
                    log(("would block: " if dry else "slots full: ") +
                        "%d of %d open trades%s; no new alert"
                        % (used + sent, max_slots,
                           (" (" + ", ".join(open_evs) + ")") if open_evs else ""))
                    break
            if eid in st["sent"]:
                dup += 1; continue                           # durable same-candle dedupe
            if any(passes(conditions_at(d, j, c), c) for j in range(i - c["cooldown_candles"], i)):
                cooldown += 1; continue
            # publication-time price: fetched right before sending, base for the shown levels, the stop line and follow-up
            try:
                live = float(getf("/api/v3/ticker/price", {"symbol": sym})["price"])
                if not live > 0: raise ValueError("bad price")
            except RateLimited: raise
            except Exception as e:
                failures += 1; log(f"skip {eid}: live price unavailable ({type(e).__name__}); not sent, retried next run"); continue
            msg = fmt(sym, live, res, d["rsi"][i], chg, k[i][6], c,
                      score=score_of(d, i, c), regime=btc_regime(getf, now_ms, c, log))
            log(("[DRY-RUN] " if dry else
                 ("[PAUSED, recorded] " if paused else "[SEND] ")) + msg + "\n---")
            if not dry:
                if paused:
                    body = None            # recorded as published below, nothing leaves the bot
                else:
                    try:
                        body = sendf(msg)
                    except RateLimited: raise
                    except Exception as e:
                        # not marked sent -> retried next run. One network blip is not a broken bot: only a
                        # repeat failure of the same alert on the next run fails the run.
                        if _transient(st, "send:" + eid, log, f"send failed for {eid}: {type(e).__name__}", now_ms):
                            failures += 1
                        save_state(state_path, st, now_ms)
                        continue
                st.get("retry", {}).pop("send:" + eid, None)
                st["sent"][eid] = now_ms
                st.setdefault("daily", {})[today] = st.get("daily", {}).get(today, 0) + 1
                st.setdefault("slots", {})[eid] = now_ms      # takes one of today's live slots
                mid = ((body or {}).get("result") or {}).get("message_id")
                alert_chat = str(os.environ.get("TELEGRAM_CHAT_ID"))
                chats = {} if paused else {alert_chat: mid}
                # Mahmoud's rule (Dec 28 2026): an automatic alert is mirrored to the public channel in the
                # same format, so its follow-ups reply under the coin's post there too. Best effort by design:
                # the VIP post is the one that must land, so a mirror failure never fails the run and never
                # leaves the alert unrecorded (that would publish it twice on the next run).
                if public_mirror_on(st, c) and not paused:
                    try:
                        pbody = send_public(sendf, msg)
                        pmid = ((pbody or {}).get("result") or {}).get("message_id")
                        if pmid:
                            chats[str(PUBLIC_CHAT)] = pmid
                            if public_mirror_mode(c) == "once":
                                st["public_mirror_done"] = eid     # one alert only until re-armed
                            log("public mirror: %s posted to %s message_id=%s" % (sym, PUBLIC_CHAT, pmid))
                        else:
                            log("public mirror: %s sent to %s but returned no message id; follow-ups stay VIP-only"
                                % (sym, PUBLIC_CHAT))
                    except RateLimited as e:
                        log("public mirror skipped for %s: %s (the VIP post stands, no retry)" % (eid, e))
                    except Exception as e:
                        log("public mirror failed for %s: %s (the VIP post stands)" % (eid, type(e).__name__))
                st.setdefault("tracked", {})[eid] = {"sym": sym, "p": live, "t0": k[i][6] + 1, "posted": int(time.time() * 1000),
                                                     "msg": mid, "chats": chats, "paused": paused}
                h = load_history(history_path_for(state_path))
                h["alerts"][eid] = {"sym": sym, "p": live, "posted": st["tracked"][eid]["posted"], "t0": k[i][6],
                                    "msg": mid, "chats": chats, "levels": {}, "sl": None, "best": 0.0, "closed": False,
                                    "paused": paused}
                save_history(h, history_path_for(state_path), now_ms)
                save_state(state_path, st, now_ms)
            sent += 1
            if sent >= c["max_alerts_per_run"]: break
    except RateLimited as e:
        stopped = str(e); log("STOP: " + stopped)
        st["blocked_until"][e.where] = now_ms + max(e.retry_after, 60) * 1000  # persisted, honored by later runs
        save_state(state_path, st, now_ms)
    try:
        wl_n = len(_load_watchlist(c) or [])
    except Exception:
        wl_n = 0
    log("scan: watchlist=%d candidates=%d evaluated=%d short=%d stale=%d "
        "cond_rsi=%d cond_ma=%d cond_vol=%d cond_breakout=%d all_conditions=%d trend_blocked=%d pumped=%d dup=%d cooldown=%d capped=%d"
        % (wl_n, scanned, evaluated, short, stale, cond_hits["rsi_recovery"], cond_hits["above_ma"],
           cond_hits["volume_spike"], cond_hits["breakout"], all_pass, trend_blocked, pumped, dup, cooldown, capped))
    if hstats:
        log("halal filter: allowed=%d haram=%d conditional=%d not_listed=%d"
            % (hstats.get("allowed", 0), hstats.get("haram", 0),
               hstats.get("conditional", 0), hstats.get("not_listed", 0)))
    log(f"done: alerts={sent} failures={failures} stopped={stopped} mode={'dry' if dry else ('paused' if paused else 'live')}")
    rep = os.environ.get("HALAL_REPORT")
    if rep:
        try:
            with open(rep, "w") as f:
                json.dump({"at": int(time.time() * 1000), "dry": dry, "watchlist": wl_n,
                           "candidates": scanned, "halal": hstats, "alerts": sent,
                           "evaluated": evaluated, "all_conditions": all_pass}, f, ensure_ascii=False)
        except Exception as e:
            log("halal report write failed: %s" % type(e).__name__)
    return {"sent": sent, "failures": failures, "stopped": stopped}

# Mahmoud's rule (Dec 23 2026): a dollar (or euro) stablecoin must never be postable. The watchlist
# is his own list, so the guard sits in the scan itself rather than only in config, and it covers any
# stablecoin that is added to the list later.
STABLE_BASES = {
    "USDT", "USDC", "FDUSD", "TUSD", "DAI", "BUSD", "USDP", "USDD", "USDE", "PYUSD", "RLUSD", "USD1",
    "USDS", "USDJ", "USDY", "USDF", "USDR", "XUSD", "EUR", "AEUR", "EURI", "EURC", "EURT", "GYEN", "FRAX",
    "LUSD", "CRVUSD", "GHO", "DOLA", "MIM", "SUSD", "ALUSD", "UST", "USTC", "XSGD", "ZUSD", "BUIDL",
    "U",
}

def is_stable(sym, c=None):
    """True when the coin itself is a stablecoin (a USDT pair on a pegged dollar/euro token)."""
    c = c or CFG
    s = str(sym or "").upper()
    base = s[:-len(c["quote"])] if s.endswith(c["quote"]) else s
    return base in STABLE_BASES

def _load_watchlist(c):
    fn = c.get("watchlist_file")
    if not fn: return None
    with open(os.path.join(HERE, fn)) as f:
        return {l.strip().upper() for l in f if l.strip() and not l.startswith("#")}

def _watch(getf, c, log=print):
    rows = []
    wl = _load_watchlist(c)
    if wl is not None:   # explicit user list only: no top-N cut, no substitution, no name filters
        # live status check: only pairs Binance reports as TRADING and spot-allowed right now (fails closed on error)
        info = getf("/api/v3/exchangeInfo", {"permissions": "SPOT", "symbolStatus": "TRADING"})
        tradable = {y["symbol"] for y in info["symbols"] if y.get("status") == "TRADING" and y.get("isSpotTradingAllowed", True)}
        hl = load_halal(c)
        stats = {"allowed": 0, "haram": 0, "conditional": 0, "not_listed": 0}
        for x in getf("/api/v3/ticker/24hr"):
            s = x["symbol"]
            if not (s in tradable and s.endswith(c["quote"]) and s[:-len(c["quote"])] in wl):
                continue
            if is_stable(s, c):
                stats["stable"] = stats.get("stable", 0) + 1
                log("skip %s: stablecoin" % s)
                continue
            st, note = halal_ruling(s, c, hl)
            if st is not None and st not in hl["allow"]:
                reason = st if st in ("haram", "conditional") else "not_listed"
                stats[reason] += 1
                log("skip %s: %s in the halal list%s" % (s, reason, (" (" + note + ")") if note else ""))
                continue
            if st is not None:
                stats["allowed"] += 1
            qv = float(x["quoteVolume"])
            if qv >= c.get("min_quote_volume_24h", 0): rows.append((qv, s, float(x["priceChangePercent"])))
        rows.sort(reverse=True)
        return rows, stats
    for x in getf("/api/v3/ticker/24hr"):
        s = x["symbol"]
        if not s.endswith(c["quote"]) or s in c["exclude_symbols"] or is_stable(s, c): continue
        base = s[:-len(c["quote"])]
        if any(base.endswith(b) for b in c["exclude_substrings"]): continue
        qv = float(x["quoteVolume"])
        if qv >= c["min_quote_volume_24h"]: rows.append((qv, s, float(x["priceChangePercent"])))
    rows.sort(reverse=True)
    return halal_filter(rows[:c["top_n"]], c, log)

def exit_code(r):
    """1 only for a real problem: send failures, or a scan cut short this run.
    A run that skipped because of a saved rate-limit block is expected behaviour, so 0."""
    return 1 if (r.get("failures") or (r.get("stopped") and not r.get("skipped"))) else 0

def state_selftest(path=None):
    """Dry-run helper: records a harmless marker in state.json so the workflow's commit step can be verified. No network, no sends."""
    path = path or os.environ.get("STATE_FILE", os.path.join(HERE, "state.json"))
    now = int(time.time() * 1000)
    st = load_state(path); st["selftest_at_ms"] = now
    save_state(path, st, now)
    print("state selftest written:", now)

def react_scan_step(st, log=print, save=None, fetch=None, react=None, limit=REACT_POSTS_PER_RUN, now_ms=None,
                    probe=None):
    """Run the public-post scan and persist the state whenever the marker changed.

    Seeding counts as a change: the first run only writes the marker (nothing is reacted to),
    and if that write is skipped the next run seeds again, so no post ever gets reactions.
    A run that finds no post ids leaves a note in state.json (react_scan_note), because the
    workflow log is not readable from here and a silent no-op is what hid the first failure.
    Returns (reacted ids, changed)."""
    prev = set(st[REACT_MARKER_KEY]) if isinstance(st.get(REACT_MARKER_KEY), dict) else None
    had_note = st.get("react_scan_note")
    note = None
    try:
        done = react_new_public_posts(st, log=log, fetch=fetch, react=react, limit=limit, now_ms=now_ms,
                                      probe=probe)
    except Exception as e:
        done = []
        note = "error %s" % type(e).__name__
        log("reaction scan failed: %s" % type(e).__name__)
    cur = st.get(REACT_MARKER_KEY)
    if note is None and not isinstance(cur, dict):
        note = "no post ids from the preview page"
    if note:
        st["react_scan_note"] = note
    else:
        st.pop("react_scan_note", None)
    marker_changed = isinstance(cur, dict) and (prev is None or set(cur) != prev)
    changed = marker_changed or st.get("react_scan_note") != had_note
    if changed and save is not None:
        save(st)
    return done, changed


def react_scan_cli():
    """One-off: react to a single post (REACT_ONLY=<id>) or run the scan now. Used to test the
    four reactions on a post that has none, without touching the alert path."""
    only = (os.environ.get("REACT_ONLY") or "").strip()
    if only:
        got = react_extra(PUBLIC_CHAT, int(only))
        print("reactions on post %s: %d of %d (%s)" % (only, len(got), len(REACTION_BOTS), got))
        return 0 if len(got) == len(REACTION_BOTS) else 1
    path = os.environ.get("STATE_FILE", os.path.join(HERE, "state.json"))
    st = load_state(path)
    now = int(time.time() * 1000)
    done, changed = react_scan_step(st, save=lambda s: save_state(path, s, now), now_ms=now)
    print("reaction scan done: %s%s" % (done or "nothing new", "" if changed else " (state unchanged)"))
    return 0


if __name__ == "__main__":
    if os.environ.get("REACT_SCAN") == "1":
        sys.exit(react_scan_cli())
    if os.environ.get("TEST_POST") == "1":
        sys.exit(test_post())
    if os.environ.get("STATE_SELFTEST") == "1":
        state_selftest()
    dry = os.environ.get("DRY_RUN", "1") != "0"
    r = run(dry=dry)
    # every new public post carries the four bot reactions, whoever posted it (Mahmoud, Dec 24 2026).
    # Runs after the scan, live mode only, and can never change the run result.
    if not dry:
        try:
            path = os.environ.get("STATE_FILE", os.path.join(HERE, "state.json"))
            st = load_state(path)
            now = int(time.time() * 1000)
            react_scan_step(st, save=lambda s: save_state(path, s, now), now_ms=now)
        except Exception as e:
            print("reaction scan skipped: %s" % type(e).__name__)
    sys.exit(exit_code(r))
