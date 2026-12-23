#!/usr/bin/env python3
"""One-off manual alert (workflow_dispatch only).

Posts one symbol in the bot's normal message format and registers it in state.json
under "tracked" so the scheduled runs follow its targets and stop exactly like any
other alert. Does nothing unless MANUAL_SYMBOL is set, so scheduled runs are unaffected.
No filter, scoring or alert logic is touched.
"""
import os, sys, time

import alert_bot as b


def send_to(chat_id, text):
    """Send the same text to another chat (public channel) without touching state."""
    old = os.environ.get("TELEGRAM_CHAT_ID")
    os.environ["TELEGRAM_CHAT_ID"] = str(chat_id)
    try:
        return b.send(text)
    finally:
        if old is None:
            os.environ.pop("TELEGRAM_CHAT_ID", None)
        else:
            os.environ["TELEGRAM_CHAT_ID"] = old


def main():
    sym = (os.environ.get("MANUAL_SYMBOL") or "").strip().upper()
    if not sym:
        print("MANUAL_SYMBOL not set; nothing to do")
        return 0

    c = b.CFG
    now = int(time.time() * 1000)
    k = b.get("/api/v3/klines", {"symbol": sym, "interval": c["interval"], "limit": 120})
    k = [x for x in k if x[6] < now]
    if len(k) < b.min_len(c):
        print("not enough candles for %s; not posting" % sym)
        return 1

    d = b.prepare(k, c)
    i = len(k) - 1
    res = b.conditions_at(d, i, c)
    live = float(b.get("/api/v3/ticker/price", {"symbol": sym})["price"])
    if not live > 0:
        print("bad price for %s; not posting" % sym)
        return 1
    chg = float(b.get("/api/v3/ticker/24hr", {"symbol": sym})["priceChangePercent"])

    # Manual post: same format as an alert (no score line anywhere since Mahmoud's Dec 23 2026 change).
    msg = b.fmt(sym, live, res, d["rsi"][i], chg, k[i][6], c,
                regime=b.btc_regime(b.get, now, c))

    # Mahmoud's rule (Dec 23 2026): a manual trade goes to the VIP channel AND the public channel.
    # Each channel's own message id is kept, so every follow-up replies under the coin's post there.
    main_chat = str(os.environ.get("TELEGRAM_CHAT_ID") or "")
    targets = [main_chat]
    for extra in (str(b.PUBLIC_CHAT or ""), (os.environ.get("EXTRA_CHAT_ID") or "").strip()):
        if extra and extra not in targets:
            targets.append(extra)
    chats = {}
    mid = None
    for chat in targets:
        try:
            body = send_to(chat, msg) if chat != main_chat else b.send(msg)
            cmid = ((body or {}).get("result") or {}).get("message_id")
        except Exception as e:
            print("chat %s send failed: %s" % (chat, e))
            if chat == main_chat: raise        # the VIP post is the one that must land
            continue
        if cmid:
            chats[chat] = cmid
            if chat == main_chat: mid = cmid
        print("chat %s message_id=%s" % (chat, cmid))
    if not chats:
        print("no channel accepted the manual post; nothing recorded")
        return 1
    extra_mid = next((v for k, v in chats.items() if k != main_chat), None)
    posted = int(time.time() * 1000)

    state_path = os.environ.get("STATE_FILE", os.path.join(b.HERE, "state.json"))
    st = b.load_state(state_path)
    eid = b.event_id(sym, c["interval"], k[i][0])
    st["sent"][eid] = posted
    day = b.cairo_day(posted)
    st.setdefault("daily", {})[day] = st.get("daily", {}).get(day, 0) + 1
    st.setdefault("tracked", {})[eid] = {"sym": sym, "p": live, "t0": k[i][6] + 1,
                                         "posted": posted, "msg": mid, "chats": chats, "manual": True}
    b.save_state(state_path, st, posted)

    hp = b.history_path_for(state_path)
    h = b.load_history(hp)
    h["alerts"][eid] = {"sym": sym, "p": live, "posted": posted, "t0": k[i][0], "msg": mid, "chats": chats,
                        "manual": True, "levels": {}, "sl": None, "best": 0.0, "closed": False}
    b.save_history(h, hp, posted)

    print("manual alert posted: %s entry=%s message_id=%s event=%s extra_message_id=%s" % (sym, live, mid, eid, extra_mid))
    return 0


if __name__ == "__main__":
    sys.exit(main())
