#!/usr/bin/env python3
"""Put the four bot reactions on one existing channel post (workflow_dispatch only).

Mahmoud's ask (Dec 23 2026): four distinct reactions from the four channel bots on the
latest public post. The three extra bots are the same ones that react to every automatic
post (thumbs up, heart, clapping); the posting bot adds the fourth (fire).
Prints one line per bot so the run log says exactly which emoji went through.
"""
import json, os, urllib.request

BOTS = [
    ("TELEGRAM_BOT_TOKEN", "\U0001F525"),    # posting bot (@Kamel999bot) - fire
    ("TELEGRAM_BOT_TOKEN_2", "\U0001F44D"),  # thumbs up
    ("TELEGRAM_BOT_TOKEN_3", "\u2764"),      # red heart
    ("TELEGRAM_BOT_TOKEN_4", "\U0001F44F"),  # clapping hands
]


def react(token, chat, mid, emoji):
    body = json.dumps({"chat_id": int(chat), "message_id": int(mid),
                       "reaction": [{"type": "emoji", "emoji": emoji}]}).encode()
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


def main():
    chat = (os.environ.get("REACT_CHAT") or "").strip()
    mid = (os.environ.get("REACT_MESSAGE") or "").strip()
    if not chat or not mid:
        print("REACT_CHAT and REACT_MESSAGE are required")
        return 1
    print("reacting to chat %s message %s" % (chat, mid))
    ok_count = 0
    for env_name, emoji in BOTS:
        token = os.environ.get(env_name)
        if not token:
            print("%s %s: SKIPPED (token not set)" % (env_name, emoji))
            continue
        ok, note = react(token, chat, mid, emoji)
        print("%s %s: %s (%s)" % (env_name, emoji, "ok" if ok else "FAILED", note))
        if ok:
            ok_count += 1
    print("reactions accepted: %d of %d" % (ok_count, len(BOTS)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
