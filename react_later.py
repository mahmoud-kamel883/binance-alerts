#!/usr/bin/env python3
"""The four reactions three minutes after a public post, without holding the alert run's lock.

Triggered by the alert run finishing (react-later.yml, on: workflow_run), in its own concurrency
group. It looks at the newest public post that has no reactions yet; if that post is younger than
the 3-minute rule it waits the remainder (bounded), then places the four through the same scan and
the same marker file as react.yml. Mahmoud's rule (27 Dec 2026): the four go on at least 3 minutes
after the post, 3-4 minutes - never at post time.
"""
import json, os, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import alert_bot as b  # noqa: E402

MARK = os.path.join(HERE, "react_state.json")
MAX_WAIT_S = 240     # never sleep longer than this, whatever a post time claims
PAD_S = 2            # a couple of seconds over the line, so clock skew can never land at 2:59


def load_marker():
    try:
        with open(MARK) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _probe_fresh(seen, probe=None, time_lookup=None, log=print):
    """A post that was published seconds ago is often not on the preview page yet.

    The preview is a cached page, so a run that starts right after a publish can find no new
    post at all and exit without waiting (first manual post, 29 Dec 2026: the run at 19:47:42
    saw nothing, and the four landed at publish+299 s on the next firing). The post's own embed
    page answers immediately, so look for the ids just above the newest one already marked and
    take the publish time from the post itself.
    """
    probe = probe or b.probe_public_post_ids
    time_lookup = time_lookup or b._public_post_time
    try:
        keys = [int(k) for k in seen]
    except Exception:
        return []
    if not keys:
        return []
    try:
        ids = probe(max(keys) + 1)
    except Exception as e:
        log("probe for a just-published post failed (%s)" % type(e).__name__)
        return []
    out = []
    for mid in ids:
        if str(mid) in seen:
            continue
        ts = time_lookup(int(mid))
        if ts:
            out.append((int(mid), int(ts)))
    if out:
        log("preview listed no new post; found %s by id" % ([m for m, _ in out],))
    return out


def wait_for_age(st, fetch=None, sleep=None, now_ms=None, min_age_ms=None, log=print):
    """Sleep until the newest unreacted public post is old enough for the four. Returns seconds waited."""
    fetch = fetch or b.latest_public_posts
    sleep = sleep or time.sleep
    min_age_ms = b.REACT_MIN_AGE_MS if min_age_ms is None else min_age_ms
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    seen = st.get(b.REACT_MARKER_KEY) or {}
    try:
        posts = [(int(p[0]), p[1]) for p in fetch()]
    except Exception as e:
        log("public post list unavailable (%s); the scan decides" % type(e).__name__)
        return 0
    fresh = [(mid, int(ts)) for mid, ts in posts if str(mid) not in seen and ts]
    if not fresh:
        fresh = _probe_fresh(seen, log=log)
    if not fresh:
        return 0
    mid, ts = max(fresh, key=lambda x: x[1])
    age = now_ms - ts
    if age >= min_age_ms:
        return 0
    wait = min(MAX_WAIT_S, (min_age_ms - age) / 1000.0 + PAD_S)
    log("post %s is %d s old; waiting %.0f s so the four land at 3 minutes" % (mid, age // 1000, wait))
    sleep(wait)
    return wait


def main():
    st = load_marker()
    wait_for_age(st)
    now = int(time.time() * 1000)
    done, changed = b.react_scan_step(st, save=None, now_ms=now)
    if changed:
        with open(MARK, "w") as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
    marker = st.get(b.REACT_MARKER_KEY) or {}
    print("react later: reacted=%s changed=%s marker=%d note=%s"
          % (done, changed, len(marker), st.get("react_scan_note")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
