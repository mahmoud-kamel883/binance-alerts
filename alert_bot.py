#!/usr/bin/env python3
"""Binance technical-condition alert bot (dry-run by default). Standard library only.
Neutral "conditions met" messages. Not advice, no prediction, no trading.
Env: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID (e.g. @channelname), DRY_RUN (default 1; 0 = publish),
     STATE_FILE (default state.json). Exit code 1 if a send failed or a rate limit stopped the scan.
"""
import json, os, sys, time, datetime, urllib.request, urllib.parse, urllib.error

BASE = os.environ.get("BINANCE_BASE", "https://data-api.binance.vision")
HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "config.json")) as _f: CFG = json.load(_f)
INTERVAL_MS = {"15m": 900000, "1h": 3600000, "4h": 14400000, "1d": 86400000}
STATE_KEEP_MS = 7 * 86400000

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

def passes(res, c=None):
    c = c or CFG
    return all(res[x] for x in c["required_conditions"]) and sum(res.values()) >= c["min_conditions_met"]

def min_len(c=None):
    c = c or CFG
    return max(c["ma_period"], c["breakout_period"], c["volume_period"] + 1, c["rsi_period"] + c["rsi_lookback"] + 2) + c["cooldown_candles"] + 2

def watchlist(c=None):
    return _watch(get, c or CFG)

def cairo_day(now_ms):
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Africa/Cairo")
    except Exception:
        tz = datetime.timezone(datetime.timedelta(hours=2))
    return datetime.datetime.fromtimestamp(now_ms / 1000, tz).strftime("%Y-%m-%d")

def event_id(symbol, interval, open_time_ms): return f"{symbol}|{interval}|{open_time_ms}"

def load_state(path):
    try:
        with open(path) as f: return json.load(f)
    except FileNotFoundError: return {"sent": {}, "blocked_until": {}}

def save_state(path, st, now_ms):
    st.setdefault("blocked_until", {})
    st["sent"] = {k: v for k, v in st["sent"].items() if now_ms - v < STATE_KEEP_MS}
    if "daily" in st: st["daily"] = {k: v for k, v in st["daily"].items() if k >= cairo_day(now_ms - 3 * 86400000)}
    tmp = path + ".tmp"
    with open(tmp, "w") as f: json.dump(st, f, indent=1, sort_keys=True)
    os.replace(tmp, path)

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
              "",
              "⛳ Score: %s/10" % ("%.1f" % score if score is not None else "N/A"),
              "",
              "🌐 BTC Regime: %s" % (regime or "N/A")]
    return "\n".join(lines)

def send(text, reply_to=None):
    tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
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
    return body

FOLLOW_WINDOW_MS = 48 * 3600 * 1000
LEVEL_NAMES = ["الاول", "الثاني", "الثالث", "الرابع", "الخامس", "السادس"]

def _pct(p):
    return "%g" % p

def follow_text(i, pct):
    name = LEVEL_NAMES[i] if i < len(LEVEL_NAMES) else str(i + 1)
    return "بفضل الله الهدف %s ✅" % name

def follow_ups(st, now_ms, dry, state_path, getf, sendf, c, log):
    """Observation only: after an alert, if any closed 1m candle opened after publication has a high at or above
    a reference level (+pct of the alert price), post once per level (all levels in reference_levels_pct).
    Not a realized profit. Tracking ends after the last level is posted or after 48h."""
    fails = 0; posted = 0
    tr = st.setdefault("tracked", {})
    pcts = list(c["reference_levels_pct"])
    for eid, t in list(tr.items()):
        post_ms = t.get("posted") or t["t0"]
        if now_ms > post_ms + FOLLOW_WINDOW_MS:
            del tr[eid]; log(f"follow-up expired: {eid}"); continue
        done = t.setdefault("done", [])
        todo = [i for i in range(len(pcts)) if i not in done]
        if not todo: del tr[eid]; continue
        # 1-minute candles that OPENED after the alert was published and have closed; nothing from before publication counts
        start = -(-post_ms // 60000) * 60000
        top = 0.0; cur = start
        for _ in range(4):
            k = [x for x in getf("/api/v3/klines", {"symbol": t["sym"], "interval": "1m", "startTime": cur, "limit": 1000}) if x[6] < now_ms and x[0] >= start]
            if k: top = max(top, max(float(x[2]) for x in k))
            if len(k) < 1000: break
            cur = k[-1][6] + 1
        base = t["sym"][:-len(c["quote"])]
        for i in todo:
            if top < t["p"] * (1 + pcts[i] / 100.0): break
            msg = follow_text(i, pcts[i])  # sentence only, sent as a native reply to the original alert
            log(("[DRY-RUN follow-up] " if dry else "[SEND follow-up] ") + msg + "\n---")
            if dry: continue
            try:
                sendf(msg, t["msg"]) if t.get("msg") else sendf(msg)
            except RateLimited: raise
            except Exception as e:
                fails += 1; log(f"follow-up send failed for {eid}: {type(e).__name__}"); break
            done.append(i)
            if len(done) >= len(pcts): del tr[eid]
            save_state(state_path, st, now_ms)
            posted += 1
            if posted >= 10: return fails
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

def run(now_ms=None, dry=True, state_path=None, c=None, getf=None, sendf=None, log=print):
    c = c or CFG; getf = getf or get; sendf = sendf or send
    now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    state_path = state_path or os.environ.get("STATE_FILE", os.path.join(HERE, "state.json"))
    st = load_state(state_path)
    st.setdefault("blocked_until", {})
    for svc, until in st["blocked_until"].items():
        if now_ms < until:
            msg = f"{svc} blocked until {until} (saved from an earlier rate limit); not calling APIs"
            log("STOP: " + msg); return {"sent": 0, "failures": 0, "stopped": msg}
    ivl = INTERVAL_MS[c["interval"]]
    sent = failures = 0; stopped = None
    scanned = evaluated = short = stale = all_pass = dup = cooldown = capped = 0
    cond_hits = {k: 0 for k in ("rsi_recovery", "above_ma", "volume_spike", "breakout")}
    try:
        failures += follow_ups(st, now_ms, dry, state_path, getf, sendf, c, log)
        rows = _watch(getf, c) if btc_ok(getf, now_ms, c, log) else []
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
            eid = event_id(sym, c["interval"], k[i][0])
            cap = c.get("max_alerts_per_day"); today = cairo_day(now_ms)
            if cap and st.get("daily", {}).get(today, 0) + sent >= cap and not dry:
                capped += 1
                log(f"daily cap {cap} reached for {today}; no more new alerts today"); break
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
            log(("[DRY-RUN] " if dry else "[SEND] ") + msg + "\n---")
            if not dry:
                try:
                    body = sendf(msg)
                except RateLimited: raise
                except Exception as e:
                    failures += 1; log(f"send failed for {eid}: {type(e).__name__}"); continue  # not marked sent -> retried next run
                st["sent"][eid] = now_ms
                st.setdefault("daily", {})[today] = st.get("daily", {}).get(today, 0) + 1
                mid = ((body or {}).get("result") or {}).get("message_id")
                st.setdefault("tracked", {})[eid] = {"sym": sym, "p": live, "t0": k[i][6] + 1, "posted": int(time.time() * 1000), "msg": mid}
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
        "cond_rsi=%d cond_ma=%d cond_vol=%d cond_breakout=%d all_conditions=%d dup=%d cooldown=%d capped=%d"
        % (wl_n, scanned, evaluated, short, stale, cond_hits["rsi_recovery"], cond_hits["above_ma"],
           cond_hits["volume_spike"], cond_hits["breakout"], all_pass, dup, cooldown, capped))
    log(f"done: alerts={sent} failures={failures} stopped={stopped} mode={'dry' if dry else 'live'}")
    return {"sent": sent, "failures": failures, "stopped": stopped}

def _load_watchlist(c):
    fn = c.get("watchlist_file")
    if not fn: return None
    with open(os.path.join(HERE, fn)) as f:
        return {l.strip().upper() for l in f if l.strip() and not l.startswith("#")}

def _watch(getf, c):
    rows = []
    wl = _load_watchlist(c)
    if wl is not None:   # explicit user list only: no top-N cut, no substitution, no name filters
        # live status check: only pairs Binance reports as TRADING and spot-allowed right now (fails closed on error)
        info = getf("/api/v3/exchangeInfo", {"permissions": "SPOT", "symbolStatus": "TRADING"})
        tradable = {y["symbol"] for y in info["symbols"] if y.get("status") == "TRADING" and y.get("isSpotTradingAllowed", True)}
        for x in getf("/api/v3/ticker/24hr"):
            s = x["symbol"]
            if s in tradable and s.endswith(c["quote"]) and s[:-len(c["quote"])] in wl:
                qv = float(x["quoteVolume"])
                if qv >= c.get("min_quote_volume_24h", 0): rows.append((qv, s, float(x["priceChangePercent"])))
        rows.sort(reverse=True)
        return rows
    for x in getf("/api/v3/ticker/24hr"):
        s = x["symbol"]
        if not s.endswith(c["quote"]) or s in c["exclude_symbols"]: continue
        base = s[:-len(c["quote"])]
        if any(base.endswith(b) for b in c["exclude_substrings"]): continue
        qv = float(x["quoteVolume"])
        if qv >= c["min_quote_volume_24h"]: rows.append((qv, s, float(x["priceChangePercent"])))
    rows.sort(reverse=True)
    return rows[:c["top_n"]]

def state_selftest(path=None):
    """Dry-run helper: records a harmless marker in state.json so the workflow's commit step can be verified. No network, no sends."""
    path = path or os.environ.get("STATE_FILE", os.path.join(HERE, "state.json"))
    now = int(time.time() * 1000)
    st = load_state(path); st["selftest_at_ms"] = now
    save_state(path, st, now)
    print("state selftest written:", now)

if __name__ == "__main__":
    if os.environ.get("TEST_POST") == "1":
        sys.exit(test_post())
    if os.environ.get("STATE_SELFTEST") == "1":
        state_selftest()
    r = run(dry=os.environ.get("DRY_RUN", "1") != "0")
    sys.exit(1 if (r["failures"] or r["stopped"]) else 0)
