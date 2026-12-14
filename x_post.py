#!/usr/bin/env python3
"""Post newly published alerts to X (Twitter), in the format Mahmoud approved on Dec 14 2026.

Disabled by default and safe to run: it does nothing unless ALL of these hold
  1. X_POST_ENABLED is "1" (repo variable, off by default),
  2. the four X OAuth 1.0a secrets are present (X_API_KEY, X_API_SECRET, X_ACCESS_TOKEN, X_ACCESS_SECRET),
  3. the alert was published by the bot in the last WINDOW_MIN minutes,
  4. that alert has not been posted to X yet (tracked as an "x" key inside its history.json record).

It never posts twice, never raises, and never touches the channel or the bot's own state:
a failure here must not fail the alert run. Run with X_DRY=1 to print the exact text without posting.

The text is built from history.json + config.json, so it matches what the channel received.
"""
import base64
import hashlib
import hmac
import json
import os
import random
import secrets
import string
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CHANNEL_LINK = "https://t.me/binancesignal3"     # approved: channel link before the hashtags, no other links
MARKET_TAGS = "$btc $eth $bnb"                   # approved Dec 14: market tags line just above the coin hashtag
WINDOW_MIN = 45                                   # only alerts published this recently are eligible
TWEET_URL = "https://api.x.com/2/tweets"
MAX_CHARS = 280


def _load(name):
    with open(os.path.join(HERE, name)) as f:
        return json.load(f)


def _num(x):
    """Same formatting the Telegram message uses, so both channels show identical numbers."""
    if x >= 1000: t = "%.2f" % x
    elif x >= 1: t = "%.4f" % x
    else: t = ("%.8f" % x) if x >= 0.0001 else ("%.10f" % x)
    return t.rstrip("0").rstrip(".") if "." in t else t


def build_text(sym, entry, pcts, stop_pct):
    """The exact approved format (Dec 14 2026): base symbol with $ above, plain channel link, tag + $tag below."""
    base = sym[:-4] if sym.endswith("USDT") else sym
    lines = [
        "🚀 BINANCE SIGNAL BOT",
        "═" * 19,
        "",
        "🪙 Pair      : $%s/USDT" % base,
        "",
        "💰 Entry  : %s" % _num(entry),
        "",
        "🎯 Targets",
        "",
    ]
    for i, p in enumerate(pcts, 1):
        # "1: price" — no arrow and no "TP": X reorders a line that starts with an RTL-neutral arrow,
        # which pushed the number to the end. Every line here starts with a Latin letter or a digit.
        lines.append("%d: %s" % (i, _num(entry * (1 + p / 100.0))))
    lines += [
        "",
        "🛑 Stop: %s (-%g%%)" % (_num(entry * (1 - stop_pct / 100.0)), stop_pct),
        "",
        CHANNEL_LINK,
        MARKET_TAGS,
        "",
        "#%s $%s" % (base.lower(), base.lower()),
    ]
    return "\n".join(lines)


def _oauth1(method, url, consumer_key, consumer_secret, token, token_secret, body):
    """OAuth 1.0a signature (HMAC-SHA1), stdlib only. X requires user-context auth for POST /2/tweets."""
    oauth = {
        "oauth_consumer_key": consumer_key,
        "oauth_nonce": "".join(random.choice(string.ascii_letters + string.digits) for _ in range(32)),
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": str(int(time.time())),
        "oauth_token": token,
        "oauth_version": "1.0",
    }
    pairs = [(k, v) for k, v in oauth.items()]
    params = "&".join("%s=%s" % (urllib.parse.quote(k, safe=""), urllib.parse.quote(v, safe=""))
                      for k, v in sorted(pairs))
    base = "&".join([method.upper(), urllib.parse.quote(url, safe=""), urllib.parse.quote(params, safe="")])
    key = "%s&%s" % (urllib.parse.quote(consumer_secret, safe=""), urllib.parse.quote(token_secret, safe=""))
    sig = base64.b64encode(hmac.new(key.encode(), base.encode(), hashlib.sha1).digest()).decode()
    oauth["oauth_signature"] = sig
    return "OAuth " + ", ".join('%s="%s"' % (urllib.parse.quote(k, safe=""), urllib.parse.quote(v, safe=""))
                                for k, v in sorted(oauth.items()))


def post_to_x(text, creds):
    body = json.dumps({"text": text}).encode()
    auth = _oauth1("POST", TWEET_URL, creds["key"], creds["secret"], creds["token"], creds["token_secret"], body)
    req = urllib.request.Request(TWEET_URL, data=body,
                                 headers={"Authorization": auth, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def main():
    enabled = os.environ.get("X_POST_ENABLED", "0").strip() == "1"
    creds = {
        "key": os.environ.get("X_API_KEY", "").strip(),
        "secret": os.environ.get("X_API_SECRET", "").strip(),
        "token": os.environ.get("X_ACCESS_TOKEN", "").strip(),
        "token_secret": os.environ.get("X_ACCESS_SECRET", "").strip(),
    }
    have_creds = all(creds.values())
    dry = os.environ.get("X_DRY", "0").strip() == "1"

    cfg = _load("config.json")
    hist = _load("history.json")
    alerts = hist.get("alerts", {})
    pcts = cfg.get("reference_levels_pct", [2, 4, 10, 25])
    stop_pct = cfg.get("stop_loss_pct", 7)
    now_ms = int(time.time() * 1000)
    window_ms = WINDOW_MIN * 60 * 1000

    if not enabled or not have_creds:
        # Nothing to do, and nothing to say: print the built text once for dry inspection only.
        if dry:
            for k, v in sorted(alerts.items(), key=lambda kv: (kv[1].get("posted") or 0), reverse=True)[:3]:
                print("[DRY] %s\n%s\n--- %d chars" % (k, build_text(v["sym"], v["p"], pcts, stop_pct),
                                                     len(build_text(v["sym"], v["p"], pcts, stop_pct))))
        print("x: disabled (enabled=%s creds=%s); nothing posted" % (enabled, have_creds))
        return 0

    posted = 0
    changed = False
    for key, rec in sorted(alerts.items(), key=lambda kv: (kv[1].get("posted") or 0)):
        if not isinstance(rec, dict) or not rec.get("sym") or not rec.get("p"):
            continue
        ts = rec.get("posted") or 0
        if ts < now_ms - window_ms or rec.get("x"):
            continue
        text = build_text(rec["sym"], rec["p"], pcts, stop_pct)
        if len(text) > MAX_CHARS:
            print("x: %s text is %d chars, over the %d limit; skipped" % (key, len(text), MAX_CHARS))
            continue
        if dry:
            print("[DRY] would post %s:\n%s\n--- %d chars" % (key, text, len(text)))
            continue
        try:
            body = post_to_x(text, creds)
            tid = ((body or {}).get("data") or {}).get("id")
            rec["x"] = tid or int(time.time() * 1000)
            changed = True
            posted += 1
            print("x: posted %s -> tweet %s" % (key, tid))
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            print("x: HTTP %s posting %s: %s" % (e.code, key, detail))
        except Exception as e:
            print("x: %s posting %s" % (type(e).__name__, key))

    if changed:
        with open(os.path.join(HERE, "history.json"), "w") as f:
            json.dump(hist, f, indent=2, sort_keys=True)
    print("x: done, %d posted" % posted)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:            # never fail the alert run because of X
        print("x: skipped (%s: %s)" % (type(e).__name__, e))
        sys.exit(0)
