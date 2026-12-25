#!/usr/bin/env python3
"""Fast reaction scan: put the four bot reactions on every new public post.

Runs from its own workflow (react-scan.yml) on a short cadence and keeps its OWN marker file
(react_state.json), so it never writes state.json and can never race the alert run that owns
that file. alert_bot.py's in-run scan stays as the slow backstop; both are idempotent because
Telegram allows one reaction per bot per message.
"""
import json, os, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import alert_bot as b  # noqa: E402

MARK = os.path.join(HERE, "react_state.json")


def load_marker():
    try:
        with open(MARK) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def main():
    st = load_marker()
    now = int(time.time() * 1000)
    done, changed = b.react_scan_step(st, save=None, now_ms=now)
    if changed:
        with open(MARK, "w") as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
    marker = st.get(b.REACT_MARKER_KEY) or {}
    print("react scan: reacted=%s changed=%s marker=%d note=%s"
          % (done, changed, len(marker), st.get("react_scan_note")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
