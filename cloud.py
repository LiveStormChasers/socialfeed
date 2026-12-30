#!/usr/bin/env python3
"""Move the feed to and from its private storage.

    cloud.py sources   the page list  -> sources.json
    cloud.py pull      the saved feed -> feed.json, plus which pictures exist
    cloud.py push      feed.json and any new pictures -> storage

There is no password or key to keep. GitHub signs a short-lived token saying
which repo and workflow is running, and the site checks that signature.

This output is public: print counts and status codes, never contents.
"""

import json
import math
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import requests

BASE = Path(__file__).resolve().parent
SITE = os.environ.get("FEED_SITE", "").rstrip("/")
AUDIENCE = "lsc-socialfeed"
FEED, SOURCES, MEDIA = BASE / "feed.json", BASE / "sources.json", BASE / "media"
STATE = BASE / ".cloud.json"            # what we started from; gitignored
RECENT = BASE / ".recent.json"          # an ordinary post for each page; gitignored
_token = [None, 0.0]


def token():
    # They last a few minutes, so fetch a new one when this one gets old.
    if not _token[0] or time.time() - _token[1] > 180:
        r = requests.get(os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"],
                         params={"audience": AUDIENCE}, timeout=30,
                         headers={"Authorization": "Bearer "
                                  + os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]})
        r.raise_for_status()
        _token[:] = [r.json()["value"], time.time()]
    return _token[0]


def call(method, path, data=None, headers=None):
    """One request, retried when the trouble is likely to pass."""
    last = ""
    for attempt in range(4):
        if attempt:
            time.sleep(3 * attempt)
        try:
            r = requests.request(method, f"{SITE}/ingest/{path}", data=data, timeout=60,
                                 allow_redirects=False,
                                 headers={"Authorization": "Bearer " + token(),
                                          "User-Agent": "lsc-socialfeed-collector",
                                          **(headers or {})})
        except requests.RequestException as exc:
            last = type(exc).__name__
            continue
        if r.status_code in (200, 404, 412):
            return r
        last = f"HTTP {r.status_code}"
    raise RuntimeError(f"{method} {path.split('/')[0]} failed: {last}")


def minutes_since(stamp, now):
    try:
        return (now - datetime.fromisoformat((stamp or "").replace("Z", "+00:00")).timestamp()) / 60
    except ValueError:
        return None


def ordinary(p):
    return any(k in (p.get("url") or "") for k in ("/posts/", "permalink.php"))


def lacks_photos(p):
    """Several photos listed, one stored: saved before the feed kept them all."""
    ids = {m.group(0) for u in p.get("images") or []
           for m in [re.search(r"\d{6,}_\d{6,}_\d{6,}", str(u).split("?")[0])] if m}
    return len(ids) > 1 and not p.get("more") and not p.get("has_video")


def look_back(items, turn, now=None):
    """For each page, one post from the last day whose numbers have gone old.

    A page's list holds its last ten posts, and Facebook leaves a few out of it
    for no visible reason, so those stopped counting. The longest unread come
    first, more so when they were being shared, when they are recent, and most
    of all when they were dropped soon after going up. The turn moves down the
    first three, so that one that no longer opens cannot hold up the others.

    Posts still short of photos go before all of these, three turns in four.
    """
    now, waiting, short = now or time.time(), {}, {}
    for p in items:
        age, read = minutes_since(p.get("published"), now), minutes_since((p.get("counts") or {}).get("at"), now)
        if not ordinary(p) or not p.get("published_exact") or age is None or not 30 < age < 47 * 60:
            continue
        if lacks_photos(p):
            short.setdefault(p["handle"].lower(), []).append((-age, p["url"], p["published"]))
        if age >= 24 * 60:
            continue
        read = age if read is None else read
        if read > 45:
            score = read * math.log2(2 + ((p.get("counts") or {}).get("shares") or 0))
            score *= (1 - age / (24 * 60)) * (4 if age - read < 90 else 1)
            waiting.setdefault(p["handle"].lower(), []).append((score, p["url"], p["published"]))
    out = {}
    if turn % 4:
        waiting.update(short)
    else:
        waiting = {**short, **waiting}
    for handle, rows in waiting.items():
        rows.sort(reverse=True)
        _, url, published = rows[turn % min(3, len(rows))]
        out[handle] = {"url": url, "published": published}
    return out


def sources():
    r = call("GET", "sources.json")
    if r.status_code == 200:
        SOURCES.write_bytes(r.content)
        print("page list: loaded from private storage")
    else:
        print("page list: none in storage yet, using the secret")
    # One ordinary post per page, for when a page's newest is a reel.
    try:
        r = call("GET", "feed.json")
        known, back, times = {}, {}, {}
        if r.status_code == 200:
            items = r.json()["items"]
            for p in sorted(items, key=lambda p: p.get("sort_time", "")):
                if ordinary(p):
                    known[p["handle"].lower()] = p["url"]
                if p.get("published_exact") and (minutes_since(p.get("published"), time.time()) or 9999) < 1560:
                    # The time, and the numbers in the link: a reel can carry
                    # one time in a page's list and another on its Reels tab.
                    times.setdefault(p["handle"].lower(), []).extend(
                        [p["published"], *re.findall(r"\d{9,}", p.get("url") or "")])
            # An older post's own page still lists the newest ten, so this
            # takes the place of opening the newest and costs no extra request.
            back = look_back(items, int(os.environ.get("GITHUB_RUN_NUMBER") or 0))
        RECENT.write_text(json.dumps({**known, "#back": back, "#times": times}))
        print(f"recent posts: known for {len(known)} page(s), {len(back)} to look back at")
    except (RuntimeError, ValueError, KeyError) as exc:
        print(f"recent posts: not loaded ({type(exc).__name__})")


def pull():
    state = {"feed": "", "sources": False, "media": []}
    r = call("GET", "feed.json")
    if r.status_code == 200:
        FEED.write_bytes(r.content)
        state["feed"] = r.headers["X-Etag"]
        print(f"feed: loaded ({len(r.content):,} bytes)")
    else:
        print("feed: none in storage yet")
    state["sources"] = call("GET", "sources.json").status_code == 200
    state["media"] = call("GET", "media").json()["names"]
    print(f"pictures: {len(state['media'])} already stored")
    STATE.write_text(json.dumps(state))
    return 0 if state["feed"] else 3


def push():
    state = json.loads(STATE.read_text())
    feed = json.loads(FEED.read_text(encoding="utf-8"))
    # Pictures first, so the feed never points at one that is not there yet.
    have, sent = set(state["media"]), 0
    for name in sorted({Path(rec[k]).name for i in feed["items"] for rec in [i, *(i.get("more") or [])]
                        for k in ("preview", "full") if rec.get(k)}):
        if name in have or not (MEDIA / name).is_file():
            continue
        call("PUT", f"media/{name}", (MEDIA / name).read_bytes())
        sent += 1
    r = call("PUT", "feed.json", FEED.read_bytes(),
             {"X-Etag": state["feed"]} if state["feed"] else None)
    if r.status_code == 412:
        print("another run saved first - merging onto it")
        return 4
    if r.status_code != 200:
        raise RuntimeError(f"feed not saved: HTTP {r.status_code}")
    print(f"saved: {len(feed['items'])} posts, {sent} new picture(s)")
    raw = os.environ.get("SOURCES_JSON", "").strip()
    if not state["sources"] and raw:
        code = call("PUT", "sources.json", raw.encode("utf-8")).status_code
        print("page list: copied to private storage" if code == 200 else "page list: not copied")
    try:
        print(f"pictures removed: {call('POST', 'prune').json()['removed']}")
    except (RuntimeError, ValueError, KeyError) as exc:
        print(f"::warning::cleanup skipped: {type(exc).__name__}")
    return 0


if __name__ == "__main__":
    if not SITE:
        sys.exit("FEED_SITE is not set")
    sys.exit({"sources": sources, "pull": pull, "push": push}[sys.argv[1]]() or 0)
