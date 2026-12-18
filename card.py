#!/usr/bin/env python3
"""Trade card image for Crypto Radar signals (1200x675 PNG).

Renders the approved design and, in the bot, sends it to the admin's own Telegram
chat (never to the channel). Every public entry point swallows its own errors so a
card problem can never stop an alert from going out.

CLI:
  python3 card.py --test                       # newest alert in history.json -> admin chat
  python3 card.py --out /tmp/c.png --sym TWT --entry 0.257 [--json '<cfg>']
"""
import io
import json
import os
import sys
import urllib.error
import urllib.request

W, H = 1200, 675
BG_TOP = (11, 16, 33)
BG_BOT = (7, 10, 22)
GLOW = (26, 62, 132)
BLUE = (86, 146, 255)
BLUE_DIM = (52, 88, 158)
WHITE = (238, 242, 255)
GREY = (140, 154, 186)
GREEN = (46, 204, 113)
CARD = (19, 27, 50)
CARD_LINE = (37, 48, 80)
ROW_LINE = (31, 41, 69)

BOLD_PATHS = [
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]
REG_PATHS = [
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]


def _first_existing(paths):
    for p in paths:
        if os.path.exists(p):
            return p
    return paths[-1]


def _font(size, bold=True):
    from PIL import ImageFont

    return ImageFont.truetype(_first_existing(BOLD_PATHS if bold else REG_PATHS), size)


def num(x):
    """Plain decimal text, no scientific notation (same rules as the bot's alert text)."""
    x = float(x)
    if x >= 1000:
        t = "%.2f" % x
    elif x >= 1:
        t = "%.4f" % x
    else:
        t = ("%.8f" % x) if x >= 0.0001 else ("%.10f" % x)
    return t.rstrip("0").rstrip(".") if "." in t else t


def _background():
    from PIL import Image
    import math

    img = Image.new("RGB", (W, H))
    px = img.load()
    gx, gy, gr = W - 40, 30, 430.0
    two_v = 2 * gr * gr
    for y in range(H):
        t = y / (H - 1)
        br = BG_TOP[0] + (BG_BOT[0] - BG_TOP[0]) * t
        bg = BG_TOP[1] + (BG_BOT[1] - BG_TOP[1]) * t
        bb = BG_TOP[2] + (BG_BOT[2] - BG_TOP[2]) * t
        dy = y - gy
        for x in range(W):
            dx = x - gx
            f = math.exp(-((dx * dx + dy * dy) / two_v)) * 0.95
            px[x, y] = (
                int(min(255, br + GLOW[0] * f)),
                int(min(255, bg + GLOW[1] * f)),
                int(min(255, bb + GLOW[2] * f)),
            )
    return img


def _spaced(d, xy, txt, f, fill, sp=3, right=None):
    """Draw letter-spaced text; right= gives the right edge instead of the left one."""
    x, y = xy
    if right is not None:
        w = sum(d.textlength(c, font=f) for c in txt) + sp * (len(txt) - 1)
        x = right - w
    for c in txt:
        d.text((x, y), c, font=f, fill=fill)
        x += d.textlength(c, font=f) + sp


def _fit(d, txt, size, max_w, bold=True, min_size=14):
    """Largest font size <= size whose text fits in max_w."""
    s = size
    while s > min_size:
        f = _font(s, bold)
        if d.textlength(txt, font=f) <= max_w:
            return f
        s -= 2
    return _font(min_size, bold)


def render(base, entry, tps, stop_price, stop_pct):
    """Return PNG bytes. tps = [(price, pct), ...] in order."""
    from PIL import ImageDraw

    img = _background()
    d = ImageDraw.Draw(img)

    # header
    d.ellipse([56, 54, 76, 74], fill=BLUE)
    _spaced(d, (90, 46), "CRYPTO RADAR", _font(30), WHITE, sp=3)
    _spaced(d, (0, 52), "@cryptoradar2", _font(24, bold=False), BLUE, sp=0, right=W - 56)
    d.line([(56, 106), (W - 56, 106)], fill=CARD_LINE, width=2)

    # pair (top left) + SIGNAL tag
    pair = "%s/USDT" % base
    f_pair = _fit(d, pair, 78, 700)
    d.text((54, 126), pair, font=f_pair, fill=WHITE)
    pw = d.textlength(pair, font=f_pair)
    tag = "SIGNAL"
    f_tag = _font(20)
    tw_ = d.textlength(tag, font=f_tag) + 28
    d.rounded_rectangle([54 + pw + 22, 146, 54 + pw + 22 + tw_, 182], radius=18,
                        fill=(22, 42, 84), outline=BLUE_DIM, width=1)
    d.text((54 + pw + 36, 151), tag, font=f_tag, fill=BLUE)

    # entry (top right)
    entry_txt = num(entry)
    _spaced(d, (0, 132), "ENTRY", _font(19), GREY, sp=3, right=W - 56)
    f_entry = _fit(d, entry_txt, 60, 380)
    d.text((W - 56 - d.textlength(entry_txt, font=f_entry), 160), entry_txt, font=f_entry, fill=WHITE)

    # targets card (left, under the pair)
    x0, y0, x1, y1 = 56, 250, 900, 512
    d.rounded_rectangle([x0, y0, x1, y1], radius=18, fill=CARD, outline=CARD_LINE, width=2)
    rows = max(1, len(tps))
    pad = 14
    row_h = (y1 - y0 - pad * 2) / rows
    for i, (price, pct) in enumerate(tps):
        cy = y0 + pad + i * row_h
        if i:
            d.line([(x0 + 22, cy), (x1 - 22, cy)], fill=ROW_LINE, width=1)
        d.text((x0 + 28, cy + row_h / 2 - 15), "TP%d" % (i + 1), font=_font(22), fill=BLUE)
        price_txt = num(price)
        f_price = _fit(d, price_txt, 33, 520)
        d.text((x0 + 110, cy + row_h / 2 - 22), price_txt, font=f_price, fill=WHITE)
        pct_txt = "+%g%%" % pct
        f_pct = _font(29)
        d.text((x1 - 26 - d.textlength(pct_txt, font=f_pct), cy + row_h / 2 - 20), pct_txt, font=f_pct, fill=GREEN)

    # stop loss (bottom, white)
    d.line([(56, 538), (W - 56, 538)], fill=CARD_LINE, width=2)
    _spaced(d, (56, 552), "STOP LOSS", _font(19), GREY, sp=3)
    sl_txt = "-%g%%" % stop_pct
    f_sl = _font(44)
    d.text((214, 540), sl_txt, font=f_sl, fill=WHITE)
    x = 214 + d.textlength(sl_txt, font=f_sl) + 34
    _spaced(d, (x, 558), "PRICE", _font(15), (104, 116, 146), sp=2)
    stop_txt = num(stop_price)
    f_stop = _fit(d, stop_txt, 24, W - 56 - (x + 68), bold=False)
    d.text((x + 68, 550), stop_txt, font=f_stop, fill=(168, 178, 204))

    # footer
    d.text((56, 614), "t.me/cryptoradar2", font=_font(24, bold=False), fill=GREY)
    foot = "Not financial advice"
    f_foot = _font(18, bold=False)
    d.text((W - 56 - d.textlength(foot, font=f_foot), 620), foot, font=f_foot, fill=(100, 112, 142))

    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def send_photo(token, chat_id, png, caption):
    """Multipart sendPhoto with the standard library only."""
    boundary = "----cardboundary7f3a91"
    parts = []
    for name, value in (("chat_id", str(chat_id)), ("caption", caption), ("parse_mode", "HTML")):
        parts.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (boundary, name, value)).encode())
    parts.append(("--%s\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"signal.png\"\r\n"
                  "Content-Type: image/png\r\n\r\n" % boundary).encode())
    parts.append(png)
    parts.append(("\r\n--%s--\r\n" % boundary).encode())
    body = b"".join(parts)
    req = urllib.request.Request(
        "https://api.telegram.org/bot%s/sendPhoto" % token,
        data=body,
        headers={"Content-Type": "multipart/form-data; boundary=%s" % boundary},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def _cfg():
    here = os.path.dirname(os.path.abspath(__file__))
    try:
        with open(os.path.join(here, "config.json")) as f:
            return json.load(f)
    except Exception:
        return {}


def send_for(sym, entry, cfg=None, log=print):
    """Render and send the card for a freshly published alert. Never raises."""
    try:
        cfg = cfg or _cfg()
        quote = cfg.get("quote", "USDT")
        base = sym[:-len(quote)] if sym.endswith(quote) else sym
        token = os.environ.get("TELEGRAM_BOT_TOKEN")
        admin = os.environ.get("ADMIN_CHAT_ID")
        if not token or not admin:
            log("card: TELEGRAM_BOT_TOKEN/ADMIN_CHAT_ID not set; skipped")
            return None
        sl_pct = cfg.get("stop_loss_pct", 7)
        tps = [(entry * (1 + p / 100.0), p) for p in cfg.get("reference_levels_pct", [2, 4, 10, 25])]
        png = render(base, entry, tps, entry * (1 - sl_pct / 100.0), sl_pct)
        caption = "$%s #%s" % (base, base)
        res = send_photo(token, admin, png, caption)
        ok = bool((res or {}).get("ok"))
        log("card %s for %s" % ("sent" if ok else "not sent", base))
        return res
    except Exception as e:
        log("card failed: %s: %s" % (type(e).__name__, e))
        return None


def _git_head_history():
    """history.json as committed at HEAD (before this run's alerts were added)."""
    import subprocess
    try:
        out = subprocess.run(["git", "show", "HEAD:history.json"], capture_output=True, text=True, timeout=30)
        if out.returncode != 0:
            return {}
        return (json.loads(out.stdout).get("alerts") or {})
    except Exception:
        return {}


def send_new_alerts(log=print):
    """Send a card for every alert this run added to history.json. Never raises."""
    here = os.path.dirname(os.path.abspath(__file__))
    hist_path = os.path.join(here, os.environ.get("HISTORY_FILE", "history.json"))
    sent_path = os.path.join(here, "cards_sent.json")
    try:
        before = _git_head_history()
        with open(hist_path) as f:
            after = json.load(f).get("alerts") or {}
        sent = {}
        if os.path.exists(sent_path):
            try:
                with open(sent_path) as f:
                    sent = json.load(f) or {}
            except Exception:
                sent = {}
        new_ids = [k for k in after if k not in before and k not in sent]
        if not new_ids:
            log("card: no new alerts this run")
            return 0
        ok = 0
        for eid in new_ids:
            rec = after[eid]
            try:
                res = send_for(rec.get("sym"), float(rec.get("p") or 0))
            except Exception as e:
                log("card: %s failed: %s" % (eid, e))
                continue
            if res and res.get("ok"):
                sent[eid] = int(__import__("time").time() * 1000)
                ok += 1
        cutoff = int(__import__("time").time() * 1000) - 30 * 86400000
        sent = {k: v for k, v in sent.items() if (v or 0) >= cutoff}
        with open(sent_path, "w") as f:
            json.dump(sent, f, indent=1, sort_keys=True)
        log("card: sent %d of %d new alerts" % (ok, len(new_ids)))
        return 0
    except Exception as e:
        log("card: step failed (%s: %s); alerts unaffected" % (type(e).__name__, e))
        return 0


def _main(argv):
    args = {}
    i = 0
    while i < len(argv):
        if argv[i].startswith("--"):
            key = argv[i][2:]
            val = argv[i + 1] if i + 1 < len(argv) and not argv[i + 1].startswith("--") else "1"
            args[key] = val
            i += 2
        else:
            i += 1
    cfg = _cfg()
    if args.get("json"):
        cfg = json.loads(args["json"])
    if args.get("from-git"):
        return send_new_alerts()
    if args.get("test"):
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, os.environ.get("HISTORY_FILE", "history.json"))) as f:
            hist = json.load(f)
        alerts = hist.get("alerts") or {}
        if not alerts:
            print("no alerts in history")
            return 1
        eid = max(alerts, key=lambda k: alerts[k].get("posted") or 0)
        rec = alerts[eid]
        res = send_for(rec["sym"], float(rec["p"]), cfg)
        print("test card for %s (%s): %s" % (rec["sym"], eid, "ok" if res and res.get("ok") else "failed"))
        return 0 if res and res.get("ok") else 1
    base = args.get("sym", "TWT")
    entry = float(args.get("entry", "0.257"))
    sl_pct = float(args.get("stop_pct", cfg.get("stop_loss_pct", 7)))
    tps = [(entry * (1 + p / 100.0), p) for p in cfg.get("reference_levels_pct", [2, 4, 10, 25])]
    out = args.get("out", "card.png")
    with open(out, "wb") as f:
        f.write(render(base, entry, tps, entry * (1 - sl_pct / 100.0), sl_pct))
    print("wrote %s" % out)
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
