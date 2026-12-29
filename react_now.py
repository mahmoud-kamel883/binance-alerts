#!/usr/bin/env python3
"""Put the four bot reactions on one existing channel post (workflow_dispatch only).

Mahmoud's ask (Dec 24 2026 3:08 PM): all four channel bots react with thumbs up, and the
latest public post was switched over to 👍 the same day. Earlier (Dec 23) the four were
fire / thumbs up / red heart / clapping.
Prints one line per bot so the run log says exactly which emoji went through.
"""
import json, os, urllib.request

# All four bots use thumbs up (Mahmoud, Dec 24 2026 3:08 PM: "خلي الأربع تفاعلات زر اللايك").
BOTS = [
    ("TELEGRAM_BOT_TOKEN", "\U0001F44D"),    # posting bot (@Kamel999bot)
    ("TELEGRAM_BOT_TOKEN_2", "\U0001F44D"),
    ("TELEGRAM_BOT_TOKEN_3", "\U0001F44D"),
    ("TELEGRAM_BOT_TOKEN_4", "\U0001F44D"),
]


CLEAR_WORDS = ("clear", "none", "remove")


def react(token, chat, mid, emoji):
    # An empty reaction list clears this bot's own reaction (Mahmoud, Dec 29 2026: take the
    # reactions off a public post whose trade stopped out). A bot can only clear its own.
    reaction = [] if str(emoji).strip().lower() in CLEAR_WORDS else [{"type": "emoji", "emoji": emoji}]
    body = json.dumps({"chat_id": int(chat), "message_id": int(mid),
                       "reaction": reaction}).encode()
    req = urllib.request.Request("https://api.telegram.org/bot%s/setMessageReaction" % token,
                                 data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            out = json.load(r)
        return bool(out.get("ok")), out.get("description") or "ok"
    except Exception as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:200]
        except Exception:
            pass
        return False, "%s %s" % (type(e).__name__, detail)


def bots_for_run():
    """The bots to react with. REACT_EMOJIS (comma separated, one per bot, in order) overrides
    the emoji for a single run without touching the default list above."""
    raw = (os.environ.get("REACT_EMOJIS") or "").strip()
    if not raw:
        return BOTS
    if raw.lower() in CLEAR_WORDS:
        return [(name, raw.lower()) for name, _default in BOTS]
    wanted = [e.strip() for e in raw.split(",") if e.strip()]
    return [(name, wanted[i]) for i, (name, _default) in enumerate(BOTS) if i < len(wanted)]


def main():
    chat = (os.environ.get("REACT_CHAT") or "").strip()
    mid = (os.environ.get("REACT_MESSAGE") or "").strip()
    if not chat or not mid:
        print("REACT_CHAT and REACT_MESSAGE are required")
        return 1
    bots = bots_for_run()
    print("reacting to chat %s message %s with %d bots" % (chat, mid, len(bots)))
    ok_count = 0
    for env_name, emoji in bots:
        token = os.environ.get(env_name)
        if not token:
            print("%s %s: SKIPPED (token not set)" % (env_name, emoji))
            continue
        ok, note = react(token, chat, mid, emoji)
        print("%s %s: %s (%s)" % (env_name, emoji, "ok" if ok else "FAILED", note))
        if ok:
            ok_count += 1
    print("reactions accepted: %d of %d" % (ok_count, len(bots)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
