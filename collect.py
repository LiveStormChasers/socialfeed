#!/usr/bin/env python3
"""
Social feed collector — runs inside GitHub Actions, writes feed.json.

Fetch routes, tried in order per platform:

  X          1. syndication.twitter.com timeline-profile page (__NEXT_DATA__ JSON)
             2. cdn.syndication.twimg.com timeline JSON
             3. logged-in browser, only if the X_COOKIES secret is set
  Facebook   1. logged-out page fetch, posts read from the embedded JSON blobs
             2. logged-out browser, posts read from the rendered DOM
             3. logged-in browser, only if the FB_COOKIES secret is set

Nothing here needs an account: public Facebook Pages render for logged-out
visitors, and X's syndication endpoints are the ones that serve embedded
timelines on third-party sites. All of them are unofficial and can change
without notice, which is why every source records why it failed instead of
silently producing an empty feed.

Local use:
    python collect.py                 normal run
    python collect.py --only x        one platform
    python collect.py --verbose       show each attempt
"""

import argparse
import base64
import functools
import hashlib
import hmac
import io
import json
import os
import random
import re
import sys
import time
import traceback
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import requests

BASE = Path(__file__).resolve().parent
CONFIG_PATH = BASE / "sources.json"
FEED_PATH = BASE / "feed.json"
MEDIA_DIR = BASE / "media"
RECENT_PATH = BASE / ".recent.json"    # written by cloud.py sources

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36")

SYNDICATION_PAGE = "https://syndication.twitter.com/srv/timeline-profile/screen-name/{handle}"
SYNDICATION_CDN = "https://cdn.syndication.twimg.com/timeline/profile"

VERBOSE = False
ID_PARAMS = ("story_fbid", "fbid", "id", "v")


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

# Logs on a public repo are public. Every line goes through scrub(), so a
# message written later cannot name an account by accident: known handles and
# labels become tags, and links are dropped whatever they point at.
_PRIVATE = {}
_LINK = re.compile(r"(?:https?://|www\.)[^\s\"'<>]+", re.I)


def register_private(sources):
    for s in sources or []:
        handle = s.get("handle") or ""
        tag = src_tag(s.get("platform"), handle)
        words = [handle, s.get("label") or "", *re.findall(r"\d{6,}", handle)]
        if handle.lower().startswith("http"):
            words.append(handle.rstrip("/").rsplit("/", 1)[-1])
        for w in words:
            if len(w) >= 3:
                _PRIVATE[w.lower()] = tag


def scrub(msg):
    out = _LINK.sub("[link]", str(msg))
    if _PRIVATE:
        words = sorted(_PRIVATE, key=len, reverse=True)
        out = re.sub("|".join(map(re.escape, words)),
                     lambda m: _PRIVATE.get(m.group(0).lower(), "[page]"), out, flags=re.I)
    return out


def log(msg):
    print(f"{datetime.now(timezone.utc).strftime('%H:%M:%S')}  {scrub(msg)}", flush=True)


def vlog(msg):
    if VERBOSE:
        log("    " + msg)


def now_utc():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_json(path, fallback):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return fallback


@functools.lru_cache(maxsize=4)
def tag_key(passphrase):
    # Stretched exactly as hard as the feed itself. Tags are public and page
    # names are guessable, so a fast hash here would let someone test password
    # guesses against a tag instead of against the slow lock on the feed.
    return hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"),
                               b"socialfeed source tags", 600_000)


def src_tag(platform, handle):
    """A stable, non-identifying name for a source, for use in logs.

    Actions logs and job summaries are public on a public repo, so printing
    "facebook/<handle>" would publish the watch list just as surely as keeping
    it in sources.json did. This gives each source a short tag instead: the
    same source gets the same tag on every run, so a run is still readable and
    one source is still followable across runs, but nothing is named. The
    decrypted health panel shows this tag next to the real name, which is how
    a log line gets matched back to an account.
    """
    key = f"{(platform or '').lower()}:{(handle or '').lower()}"
    # Keyed, not a bare hash: anyone can hash a list of likely page names and
    # look for matches, which is exactly how the old tags could be reversed.
    return "src-" + hmac.new(tag_key(os.environ.get("FEED_PASSPHRASE", "")), key.encode("utf-8", "replace"),
                             hashlib.sha256).hexdigest()[:8]


def category_map(cfg):
    """(platform, handle) -> category, lower-cased.

    The category lives on the source, not on each post: a post collected
    before categories existed still groups correctly, because the page looks
    the category up by handle rather than reading it off the post.
    """
    out = {}
    for s in (cfg.get("sources") or []):
        key = ((s.get("platform") or "").lower(), (s.get("handle") or "").lower())
        out[key] = (s.get("category") or "").strip().lower()
    return out


def load_config():
    cfg = read_config()
    if cfg:
        register_private(cfg.get("sources"))
    return cfg


def read_config():
    """The page list: the stored copy if cloud.py fetched one, else the secret.

    The repo is public, so the list never appears in it. SOURCES_JSON is what
    seeds the storage and what a run falls back to if storage cannot be read.
    """
    cfg = load_json(CONFIG_PATH, None)
    if isinstance(cfg, dict) and "sources" in cfg:
        return cfg

    raw = os.environ.get("SOURCES_JSON", "").strip()
    if not raw:
        return None
    try:
        cfg = json.loads(raw)
    except ValueError:
        # Not the exception text: it can quote the list.
        log("SOURCES_JSON is set but is not valid JSON.")
        return None
    if not isinstance(cfg, dict) or "sources" not in cfg:
        log("SOURCES_JSON parsed but has no 'sources' key.")
        return None
    log(f"page list loaded from the secret ({len(cfg.get('sources') or [])} entries)")
    return cfg


def save_part(path, data):
    """A shard's result, locked before it leaves the runner.

    Workflow artifacts on a public repo can be downloaded by any signed-in
    GitHub user, so the handoff to the merge job must never be plain text.
    """
    passphrase = os.environ.get("FEED_PASSPHRASE", "")
    if not passphrase:
        if os.environ.get("GITHUB_ACTIONS"):
            raise RuntimeError("FEED_PASSPHRASE is not set - refusing to write an unlocked part")
        return save_json(path, data)
    from encrypt_feed import encrypt
    save_json(path, encrypt(json.dumps(data).encode("utf-8"), passphrase))


def load_part(path):
    part = load_json(path, None)
    if isinstance(part, dict) and "ct" in part:
        from encrypt_feed import decrypt
        try:
            part = json.loads(decrypt(part, os.environ.get("FEED_PASSPHRASE", "")))
        except Exception as exc:
            log(f"  ! could not unlock {Path(path).name}: {type(exc).__name__}")
            return None
    return part


def save_json(path, data):
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def canonical_url(url):
    """Strip tracking params but keep the ones that identify the post.

    Facebook's permalink.php / story.php URLs carry the post id in the query
    string, so a blanket strip would collapse every such post into one entry.
    """
    if not url:
        return ""
    parts = urlsplit(url)
    keep = ""
    if parts.query and re.search(r"/(permalink|story|photo|video|watch)\.php$", parts.path):
        pairs = [kv for kv in parts.query.split("&") if kv.split("=")[0] in ID_PARAMS]
        keep = "&".join(sorted(pairs))
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), keep, ""))


# Facebook writes the same post id into several URL shapes: /posts/<id>,
# /reel/<id>, /videos/<id>, /photo/?fbid=<id>, permalink.php?story_fbid=<id>.
FB_POST_NUMBER = re.compile(
    r"/(?:posts|reel|reels|videos?|photos?|permalink)/(\d{6,})"
    r"|[?&](?:story_fbid|fbid|v)=(\d{6,})")


def facebook_post_number(url):
    """The numeric post id, whichever URL shape Facebook used.

    One post reached the feed twice because the page JSON described it as
    /<page>/posts/1972707866740878 while the rendered page linked to
    /reel/1972707866740878/. Same post, same number, different path - and
    hashing the path gave it two identities. Hash the number instead.
    """
    if not url:
        return ""
    m = FB_POST_NUMBER.search(url)
    if not m:
        return ""
    return next((g for g in m.groups() if g), "")


FB_MEDIA_ID = re.compile(r"(\d{6,}_\d{6,}_\d{6,})")


def facebook_media_id(images):
    """The CDN's id for the post's first photo.

    Stable exactly where the permalink is not. A pfbid link is minted fresh on
    every view, so it identifies a *sighting* rather than a post - but the
    photo keeps the same id across both routes and across runs.
    """
    for src in (images or []):
        name = str(src).split("?")[0].rsplit("/", 1)[-1]
        m = FB_MEDIA_ID.search(name)
        if m:
            return m.group(1)
    return ""


def facebook_identity(url, images, text, handle):
    """One key for a Facebook post, whichever route found it.

    Every duplicate in this feed has been the same failure: two routes
    describing one post with no key in common. So the routes no longer get to
    invent their own identity - both call this, and it works down a ladder
    from most to least reliable:

      1. the post number in the permalink - exact, and shared by both routes
      2. the photo's CDN id - survives a rotating pfbid link
      3. the post's own words
      4. the URL, as a last resort
    """
    number = facebook_post_number(url)
    if number:
        # Facebook post numbers are unique on their own, so no handle here:
        # a route that mislabels the page still lands on the same post.
        return f"facebook:post:{number}"
    media = facebook_media_id(images)
    if media:
        return f"facebook:media:{(handle or '').lower()}:{media}"
    body = dedup_text(text)[:180]
    if body:
        return f"facebook:text:{(handle or '').lower()}:{body}"
    return canonical_url(url) or f"facebook:{(handle or '').lower()}"


def post_id(url, text, platform, handle, images=None):
    if (platform or "").lower() == "facebook":
        key = facebook_identity(url, images, text, handle)
    else:
        key = canonical_url(url) if url else f"{platform}:{handle}:{(text or '')[:180]}"
    return hashlib.sha1(key.encode("utf-8", "replace")).hexdigest()[:16]


def parse_twitter_date(raw):
    if not raw:
        return None
    for fmt in ("%a %b %d %H:%M:%S %z %Y", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            dt = datetime.strptime(raw, fmt)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


# --------------------------------------------------------------------------
# Facebook relative-time parsing (only used on the cookie route)
# --------------------------------------------------------------------------

REL_RE = re.compile(r"^\s*(\d+)\s*(m|min|mins|minutes?|h|hr|hrs|hours?|d|days?|w|weeks?)\b", re.I)
ABS_RE = re.compile(
    r"([A-Z][a-z]{2,8})\s+(\d{1,2})(?:,\s*(\d{4}))?(?:\s+at\s+(\d{1,2}):(\d{2})\s*([AP]M))?", re.I)
MONTHS = {m.lower(): i for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June", "July",
     "August", "September", "October", "November", "December"], start=1)}
MONTHS.update({m[:3].lower(): i for m, i in list(MONTHS.items())})


def parse_loose_time(raw):
    if not raw:
        return None
    s = raw.strip()
    ref = now_utc()
    if re.match(r"^\s*(just now|now)\s*$", s, re.I):
        return ref
    m = REL_RE.match(s)
    if m:
        n, unit = int(m.group(1)), m.group(2).lower()
        if unit.startswith("m"):
            return ref - timedelta(minutes=n)
        if unit.startswith("h"):
            return ref - timedelta(hours=n)
        if unit.startswith("d"):
            return ref - timedelta(days=n)
        if unit.startswith("w"):
            return ref - timedelta(weeks=n)
    if re.match(r"^\s*yesterday", s, re.I):
        base = ref - timedelta(days=1)
        tm = re.search(r"(\d{1,2}):(\d{2})\s*([AP]M)", s, re.I)
        if tm:
            hour = int(tm.group(1)) % 12 + (12 if tm.group(3).upper() == "PM" else 0)
            return base.replace(hour=hour, minute=int(tm.group(2)), second=0, microsecond=0)
        return base
    m = ABS_RE.search(s)
    if m and m.group(1).lower() in MONTHS:
        month, day = MONTHS[m.group(1).lower()], int(m.group(2))
        year = int(m.group(3)) if m.group(3) else ref.year
        hour, minute = 12, 0
        if m.group(4):
            hour = int(m.group(4)) % 12 + (12 if (m.group(6) or "AM").upper() == "PM" else 0)
            minute = int(m.group(5))
        try:
            dt = datetime(year, month, day, hour, minute, tzinfo=timezone.utc)
        except ValueError:
            return None
        if not m.group(3) and dt > ref + timedelta(days=1):
            dt = dt.replace(year=year - 1)
        return dt
    return None


# --------------------------------------------------------------------------
# X: syndication routes
# --------------------------------------------------------------------------

def syndication_token(handle):
    """The CDN endpoint wants a token derived from the account. Any stable
    value works in practice; this mirrors the widget's own derivation."""
    n = int(hashlib.sha1(handle.lower().encode()).hexdigest()[:12], 16)
    return re.sub(r"[0.]", "", format(n / 1e15 * 3.141592653589793, "f"))[:14] or "0"


MAX_WALK_NODES = 400000


def walk_json(root):
    """Breadth-first iteration over every node in a JSON tree.

    Iterative on purpose. These payloads nest far deeper than is comfortable
    for recursion — Facebook's runs past twenty levels before reaching a post —
    and a depth cap tuned by eye silently drops the real data.
    """
    queue = deque([root])
    seen = 0
    while queue:
        node = queue.popleft()
        seen += 1
        if seen > MAX_WALK_NODES:
            return
        yield node
        if isinstance(node, dict):
            queue.extend(node.values())
        elif isinstance(node, list):
            queue.extend(node)


def harvest_tweets(node, found=None):
    """Pull out anything shaped like a tweet, wherever it sits.

    Structural rather than path-based: the syndication payload has been
    reshaped several times, but a tweet has always been an object carrying
    id_str + created_at + some text field.
    """
    if found is None:
        found = {}
    for n in walk_json(node):
        if not isinstance(n, dict):
            continue
        text = n.get("full_text") or n.get("text")
        if isinstance(n.get("id_str"), str) and n.get("created_at") and isinstance(text, str):
            found.setdefault(n["id_str"], n)
    return found


def tweet_media(tw):
    """Collect image URLs and video info from any of the shapes seen in the wild."""
    images, has_video, video_url = [], False, ""

    def add(u):
        if u and isinstance(u, str) and u not in images:
            images.append(re.sub(r"name=[^&]+", "name=large", u))

    for p in tw.get("photos") or []:
        if isinstance(p, dict):
            add(p.get("url") or p.get("media_url_https"))

    for m in (tw.get("mediaDetails") or []):
        if not isinstance(m, dict):
            continue
        if m.get("type") in ("video", "animated_gif"):
            has_video = True
            variants = ((m.get("video_info") or {}).get("variants")) or []
            mp4 = [v for v in variants if isinstance(v, dict) and v.get("content_type") == "video/mp4"]
            if mp4:
                best = max(mp4, key=lambda v: v.get("bitrate") or 0)
                video_url = best.get("url", "")
        add(m.get("media_url_https"))

    vid = tw.get("video")
    if isinstance(vid, dict):
        has_video = True
        add(vid.get("poster"))
        for v in vid.get("variants") or []:
            if isinstance(v, dict) and v.get("type") == "video/mp4" and not video_url:
                video_url = v.get("src", "")

    ext = ((tw.get("entities") or {}).get("media")) or []
    for m in ext:
        if isinstance(m, dict):
            add(m.get("media_url_https"))
            if m.get("type") in ("video", "animated_gif"):
                has_video = True

    card = tw.get("card") or {}
    binding = (card.get("binding_values") or {}) if isinstance(card, dict) else {}
    if isinstance(binding, dict):
        for key in ("thumbnail_image_large", "photo_image_full_size_large", "summary_photo_image"):
            val = binding.get(key)
            if isinstance(val, dict):
                add(((val.get("image_value") or {}).get("url")))

    return images[:4], has_video, video_url


def normalise_tweet(tw, handle, label):
    user = tw.get("user") or {}
    author = user.get("screen_name") or handle
    tid = tw.get("id_str") or ""
    url = f"https://x.com/{author}/status/{tid}" if tid else ""
    text = (tw.get("full_text") or tw.get("text") or "").strip()
    text = re.sub(r"\s*https://t\.co/\w+\s*$", "", text)
    ts = parse_twitter_date(tw.get("created_at"))
    images, has_video, video_url = tweet_media(tw)
    return {
        "id": post_id(url, text, "x", handle),
        "platform": "x",
        "source": label,
        "handle": handle,
        "author": author,
        "url": url,
        "text": text,
        "published": iso(ts) if ts else "",
        "published_exact": bool(ts),
        "images": images,
        "has_video": has_video,
        "video_url": video_url,
        "repost": bool(tw.get("retweeted_status") or tw.get("retweeted_status_result")),
    }


def fetch_x_syndication(handle, label, limit, session):
    """Route 1: the timeline-profile page, which embeds __NEXT_DATA__."""
    url = SYNDICATION_PAGE.format(handle=handle)
    r = session.get(url, timeout=30, headers={
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://platform.twitter.com/",
    })
    vlog(f"route 1 -> HTTP {r.status_code}, {len(r.content)} bytes")
    r.raise_for_status()

    m = re.search(r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>', r.text, re.S)
    if not m:
        raise RuntimeError("no __NEXT_DATA__ block in response")
    data = json.loads(m.group(1))
    tweets = harvest_tweets(data)
    if not tweets:
        raise RuntimeError("payload had no tweet objects")
    ordered = sorted(tweets.values(),
                     key=lambda t: parse_twitter_date(t.get("created_at")) or datetime.min.replace(tzinfo=timezone.utc),
                     reverse=True)
    return [normalise_tweet(t, handle, label) for t in ordered[:limit]]


def fetch_x_cdn(handle, label, limit, session):
    """Route 2: the CDN timeline JSON used by older embed widgets."""
    r = session.get(SYNDICATION_CDN, timeout=30, params={
        "screen_name": handle,
        "token": syndication_token(handle),
        "lang": "en",
        "suppress_response_codes": "true",
    }, headers={
        "User-Agent": UA,
        "Accept": "application/json",
        "Referer": "https://platform.twitter.com/",
    })
    vlog(f"route 2 -> HTTP {r.status_code}, {len(r.content)} bytes")
    r.raise_for_status()
    body = r.json()
    if isinstance(body, dict) and isinstance(body.get("body"), str):
        inner = re.search(r'id="__NEXT_DATA__"[^>]*>(.*?)</script>', body["body"], re.S)
        body = json.loads(inner.group(1)) if inner else body
    tweets = harvest_tweets(body)
    if not tweets:
        raise RuntimeError("payload had no tweet objects")
    ordered = sorted(tweets.values(),
                     key=lambda t: parse_twitter_date(t.get("created_at")) or datetime.min.replace(tzinfo=timezone.utc),
                     reverse=True)
    return [normalise_tweet(t, handle, label) for t in ordered[:limit]]


# --------------------------------------------------------------------------
# Facebook, logged out
#
# A public Page renders for logged-out visitors: the post data ships inside
# JSON blobs in <script> tags, behind a login modal that only covers it
# visually. Route 1 reads those blobs with a plain HTTP fetch. Route 2 renders
# the same page in a browser and reads the DOM, which survives payload
# reshuffles better. Neither needs an account.
# --------------------------------------------------------------------------

FB_PAGE_URLS = (
    "https://www.facebook.com/{handle}",
    "https://www.facebook.com/{handle}/posts",
    "https://m.facebook.com/{handle}",
)

MEDIA_KEYS = ("photo_image", "image", "preferred_thumbnail", "full_width_image",
              "large_share_image", "thumbnail_image", "blurred_image", "viewer_image")
VIDEO_KEYS = ("playable_url", "playable_url_quality_hd", "browser_native_hd_url",
              "browser_native_sd_url", "hd_src", "sd_src")


# Facebook's own artwork: coloured backgrounds behind text posts, and stickers.
# Never a page's upload, and shared by every post that uses the same one.
ARTWORK = re.compile(r"/t39\.(?:10873|1997)-\d+/")
# Parts of a post that hold other people's pictures, or none of its own.
NOT_THE_POST = ("feedback", "comet_ufi_summary_and_actions_renderer", "comments",
                "interesting_top_level_comments", "text_format_metadata")


def own_parts(node):
    """walk_json, without the comments and the coloured background."""
    stack = [node]
    while stack:
        n = stack.pop()
        if isinstance(n, dict):
            if n.get("__typename") == "Comment":
                continue
            yield n
            stack.extend(v for k, v in reversed(list(n.items()))
                         if isinstance(v, (dict, list)) and k not in NOT_THE_POST)
        elif isinstance(n, list):
            stack.extend(reversed(n))


MOST_PHOTOS = 10


def own_pictures(urls):
    """The post's own photos, each once: Facebook lists every one at two sizes."""
    seen, out = set(), []
    for u in urls or []:
        key = facebook_media_id([u]) or str(u)
        if key not in seen and not ARTWORK.search(str(u)):
            seen.add(key)
            out.append(u)
    return out


def deep_collect(node, want_keys, limit=24):
    """Pull URLs living under any of want_keys, at any depth."""
    out = []
    for n in own_parts(node):
        if not isinstance(n, dict):
            continue
        for k, v in n.items():
            if k not in want_keys:
                continue
            url = v.get("uri") if isinstance(v, dict) else v
            if isinstance(url, str) and url.startswith("http") and url not in out:
                out.append(url)
                if len(out) >= limit:
                    return out
    return out


NOT_A_POST = {"Comment", "Reply", "Feedback", "CommentsEdge", "User", "Page", "Group"}
URL_FIELDS = ("wwwURL", "url", "permalink_url", "permalink")


def decode_story_id(sid):
    """Facebook's encoded story id embeds the numeric post id.

    'UzpfSTEwMDA2MzY1NjAxNjQzNToxNjg2ODAxNTcwMTE4MzYx' base64-decodes to
    'S:_I100063656016435:1686801570118361' - the trailing number is the post.
    """
    if not isinstance(sid, str) or not sid.startswith("Uzpf"):
        return None
    try:
        raw = base64.b64decode(sid + "==").decode("utf-8", "replace")
    except Exception:
        return None
    m = re.search(r"(\d{6,})\s*$", raw)
    return m.group(1) if m else None


def fragment_key(node):
    """Which post a fragment belongs to, or None if it isn't part of one."""
    pid = node.get("post_id")
    if isinstance(pid, str) and pid.strip():
        return pid.strip()
    return decode_story_id(node.get("id"))


def whole(v):
    """A count, whichever of Facebook's shapes it came in. None = not given."""
    if isinstance(v, dict):
        v = v.get("count", v.get("total_count"))
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        return None
    return v


def post_counts(node):
    """Reactions, shares and comments under a post, or {} if not shown.

    They all sit in one summary block. Read only that block: comments carry
    reaction counts of their own, and picking those up would put a comment's
    number on the post. A number Facebook left out stays out - never a zero.
    """
    for n in walk_json(node):
        ufi = n.get("comet_ufi_summary_and_actions_renderer") if isinstance(n, dict) else None
        fb = ufi.get("feedback") if isinstance(ufi, dict) else None
        if not isinstance(fb, dict):
            continue
        said = fb.get("comment_rendering_instance")
        got = {"reactions": whole(fb.get("reaction_count")),
               "shares": whole(fb.get("share_count")),
               "comments": whole(said.get("comments")) if isinstance(said, dict) else None,
               "views": whole(fb.get("video_view_count"))}
        got = {k: v for k, v in got.items() if v is not None}
        if got:
            return got
    return {}


TRAIL_HOURS, TRAIL_GAP_MIN = 3, 8


def count_minute(counts):
    """When these numbers were read, in whole minutes, or None."""
    try:
        at = datetime.fromisoformat((counts.get("at") or "").replace("Z", "+00:00"))
        return int(at.timestamp() // 60)
    except ValueError:
        return None


def keep_counts(winner, loser):
    """When two records turn out to be one post, keep the newer numbers.

    The older ones are not thrown away: they become the trail, a few hours of
    [minute, shares, reactions], which is how the page knows what is climbing.
    """
    a, b = winner.get("counts") or {}, loser.get("counts") or {}
    if not a and not b:
        return
    new, old = (b, a) if b.get("at", "") > a.get("at", "") else (a, b)
    points = {}
    for c in (old, new):
        for p in c.get("was") or []:
            points[p[0]] = p
    t_old, t_new = count_minute(old), count_minute(new)
    if t_old is not None and t_new is not None and t_old < t_new and old.get("shares") is not None:
        points[t_old] = [t_old, old["shares"], old.get("reactions")]
    trail = []
    born = count_minute({"at": winner.get("published")}) if winner.get("published_exact") else None
    for t in sorted(points):
        if born is not None and t < born - 2:
            continue                        # read off some other post
        if t_new is not None and t_new - TRAIL_HOURS * 60 <= t < t_new \
                and (not trail or t - trail[-1][0] >= TRAIL_GAP_MIN):
            trail.append(points[t])
    winner["counts"] = {**{k: v for k, v in new.items() if k != "was"},
                        **({"was": trail} if trail else {})}


def fragment_payload(node):
    """The useful bits this fragment carries, if any."""
    out = {}

    msg = node.get("message")
    if isinstance(msg, dict) and isinstance(msg.get("text"), str) and msg["text"].strip():
        out["text"] = msg["text"].strip()

    ct = node.get("creation_time")
    if isinstance(ct, (int, float)) and ct > 0:
        out["created"] = float(ct)

    for f in URL_FIELDS:
        v = node.get(f)
        if isinstance(v, str) and v.startswith("http") and "facebook.com" in v:
            out["url"] = v
            break

    if "attachments" in node or "comet_sections" in node:
        imgs = [u for u in deep_collect(node, MEDIA_KEYS)
                if isinstance(u, str) and ("scontent" in u or "fbcdn" in u)
                and not ARTWORK.search(u)]
        vids = [u for u in deep_collect(node, VIDEO_KEYS)
                if isinstance(u, str) and u.startswith("http")]
        if imgs:
            out["images"] = imgs
        if vids:
            out["videos"] = vids
        # An album lists only its first few; the count says how many there are.
        total = max((whole(n.get("all_subattachments")) or 0 for n in own_parts(node)), default=0)
        if total > 1:
            out["photos"] = total
        counts = post_counts(node)
        if counts:
            out["counts"] = counts

    who = node.get("actors")
    if isinstance(who, list) and who and isinstance(who[0], dict) and who[0].get("id"):
        out["owner"] = str(who[0]["id"])

    return out


def harvest_fb_posts(node, found=None):
    """Collect Facebook posts, merging the fragments each one is split across.

    A single post arrives as several objects: one carries creation_time and
    attachments, another the message text, another the permalink. They share a
    post_id (or an encoded id that contains it). Treating each fragment as its
    own post yields textless duplicates, so merge by identity instead.
    """
    if found is None:
        found = {}
    for n in walk_json(node):
        if not isinstance(n, dict):
            continue
        if n.get("__typename") in NOT_A_POST or n.get("is_comment"):
            continue
        key = fragment_key(n)
        if not key:
            continue
        part = fragment_payload(n)
        if not part:
            continue
        slot = found.setdefault(key, {})
        for field in ("text", "created", "url", "counts", "owner", "photos"):
            if field in part and field not in slot:
                slot[field] = part[field]
        for field in ("images", "videos"):
            if field in part:
                merged = slot.setdefault(field, [])
                for u in part[field]:
                    if u not in merged:
                        merged.append(u)
    return found


def borrowed(payload):
    """Posts by someone else that sit inside a post that shared them."""
    out = set()
    for n in walk_json(payload):
        inner = n.get("attached_story") if isinstance(n, dict) else None
        if not isinstance(inner, dict):
            continue
        mine, theirs = fragment_payload(n).get("owner"), {}
        for k, v in harvest_fb_posts(inner).items():
            theirs[k] = v.get("owner")
        out |= {k for k, who in theirs.items() if mine and who and who != mine}
    return out


def script_payloads(html):
    """Every JSON object embedded in a <script> tag, best effort.

    Facebook ships its page data as <script type="application/json"> blobs;
    anything that is not parseable JSON is skipped rather than raising.
    """
    for m in re.finditer(r"<script[^>]*>(.*?)</script>", html, re.S):
        blob = m.group(1).strip()
        if not blob.startswith("{") or len(blob) < 80:
            continue
        try:
            yield json.loads(blob)
        except ValueError:
            continue


def normalise_fb_post(key, slot, handle, label):
    text = (slot.get("text") or "").strip()
    url = slot.get("url") or ""
    if not url and key.isdigit():
        url = f"https://www.facebook.com/{handle}/posts/{key}"

    ts = None
    if slot.get("created"):
        ts = datetime.fromtimestamp(slot["created"], tz=timezone.utc)

    images = own_pictures(slot.get("images"))[:MOST_PHOTOS]
    videos = slot.get("videos") or []

    # Identity must not depend on which URL form Facebook served: the same post
    # appears as /posts/<numeric id> on one run and /posts/pfbid... on the next.
    #
    # But the fragment key is not always the number in the permalink. A reel
    # carries one id in the page JSON and a different one in its
    # /reel/<id> link, so keying off the JSON id gave the same reel two
    # identities - the page-JSON route and the browser route disagreed about a
    # post they both linked to identically. The permalink is the one thing both
    # routes see the same, so prefer the number in it and fall back to the
    # fragment key only when the URL carries no number of its own.
    # No route-specific identity any more - the same ladder decides for both,
    # so the page JSON and the rendered page cannot disagree about what post
    # this is. When the permalink is a pfbid (which rotates on every view) and
    # there is no photo and no text to fall back on, the fragment key is still
    # the most stable thing we hold, so keep it as the URL of last resort.
    # Keep the fragment key authoritative. It is the one stable number this
    # route has, and dropping it for the raw permalink would bring back the
    # older bug where a post served as /posts/<number> one run and
    # /posts/pfbid... the next entered the feed twice. Where this route and the
    # browser route still end up with different keys, collapse_by_media below
    # reconciles them on the photo, which both of them see.
    identity = (url if (url and facebook_post_number(url))
                else f"https://www.facebook.com/{handle}/posts/{key}")

    post = {
        "id": post_id(identity, text, "facebook", handle, images),
        "platform": "facebook",
        "source": label,
        "handle": handle,
        "author": handle,
        "url": url,
        "text": text,
        "published": iso(ts) if ts else "",
        "published_exact": bool(ts),
        "images": images,
        "has_video": bool(videos),
        "video_url": videos[0] if videos else "",
        "repost": False,
    }
    if slot.get("counts"):
        post["counts"] = {**slot["counts"], "at": iso(now_utc())}
    if (slot.get("photos") or 0) > len(images) > 1:
        post["photos"] = slot["photos"]
    post["sure"] = True         # read from the page's data; merge() takes this off
    return post


def post_link(url):
    """The part of a post's address that is the same in every form of it."""
    m = re.search(r"pfbid\w{6,}", url or "")
    return m.group(0) if m else facebook_post_number(url) or canonical_url(url)


def match_counts(posts, found):
    """Put the numbers from the page's data onto posts read off the screen.

    The two describe the same page view, so the link is the same in both. Text
    is the fallback, and only when it is long enough to mean something.
    """
    slots = [v for v in found.values() if v.get("counts")]
    by_url = {post_link(v["url"]): v for v in slots if v.get("url")}
    for p in posts:
        slot = by_url.get(post_link(p["url"])) if p.get("url") else None
        body = dedup_text(p.get("text"))
        if slot is None and len(body) >= PREFIX_MIN:
            hits = [v for v in slots if dedup_text(v.get("text")).startswith(body)]
            slot = hits[0] if len(hits) == 1 else None
        if slot:
            p["counts"] = {**slot["counts"], "at": iso(now_utc())}
    return posts


FB_HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Upgrade-Insecure-Requests": "1",
}


def fetch_fb_post_page(url, handle, label, limit, session, asked=""):
    """Route 2: one post's own page, which carries the page's last ten or so.

    A page's front door shows a logged-out visitor one post. A post's own page
    lists the ones around it, complete, with their share counts - so a single
    request here both refreshes the numbers on recent posts and finds any that
    went up between two runs.
    """
    r = session.get(url, timeout=45, headers=FB_HEADERS)
    vlog(f"post page {url} -> HTTP {r.status_code}, {len(r.content)} bytes")
    if not r.ok:
        raise RuntimeError(f"HTTP {r.status_code}")
    found = {}
    # The page can run to 17MB, nearly all of it comments. The posts sit in the
    # few blocks that carry the share bar.
    for m in re.finditer(r"<script[^>]*>(.*?)</script>", r.text, re.S):
        blob = m.group(1).strip()
        if blob.startswith("{") and "comet_ufi_summary_and_actions_renderer" in blob:
            try:
                harvest_fb_posts(json.loads(blob), found)
            except ValueError:
                continue
    # Shared posts sit inside the ones that shared them. Keep only what the
    # owner of the post we asked for wrote.
    want = post_link(url)
    owner = next((v.get("owner") for k, v in found.items()
                  if k == want or (v.get("url") and post_link(v["url"]) == want)), None)
    if not owner:
        # Facebook mints a new link code on some views, so the post is there
        # under another one. The page's name in the address does not change.
        def page_of(u):
            parts = urlsplit(u or "")
            first = parts.path.strip("/").split("/")[0].lower()
            if first in ("permalink.php", "story.php"):
                m = re.search(r"(?:^|&)id=(\d+)", parts.query)
                return m.group(1) if m else ""
            return "" if first in ("reel", "watch", "share", "") else first
        page = page_of(url)
        owner = next((v.get("owner") for v in found.values()
                      if page and v.get("owner") and page_of(v.get("url")) == page), None)
    if not owner:
        raise RuntimeError(f"post page held no post of this page's ({len(found)} seen)")
    posts = [normalise_fb_post(k, v, handle, label) for k, v in found.items()
             if v.get("owner") == owner and v.get("created")]
    posts = [p for p in posts if p["text"] or p["images"] or p["has_video"]]
    posts.sort(key=lambda p: p.get("published") or "", reverse=True)
    if asked:
        # The older post this page was opened for comes along, wherever it falls.
        old = [p for p in posts if p.get("published") == asked]
        if not old:
            raise RuntimeError("the older post did not open")
        return posts[:limit] + [p for p in old if p not in posts[:limit]]
    return posts[:limit]


def reduced(v):
    """A count as a reel's page writes it: "70", "1.2K", 2284. None = not given."""
    if isinstance(v, str):
        m = re.fullmatch(r"([\d.,]+)\s*([KMB]?)", v.strip(), re.I)
        if not m:
            return None
        try:
            return round(float(m.group(1).replace(",", "")) * {"": 1, "K": 1e3, "M": 1e6, "B": 1e9}[m.group(2).upper()])
        except ValueError:
            return None
    return whole(v)


def reels_listed(payloads):
    """The reels on a page's Reels tab: [{post, video, created, picture}]."""
    out = {}
    for payload in payloads:
        for n in walk_json(payload):
            shell = n.get("profile_reel_node") if isinstance(n, dict) else None
            node = shell.get("node") if isinstance(shell, dict) else None
            if not isinstance(node, dict) or not node.get("post_id") or not node.get("creation_time"):
                continue
            media = next((m.get("media") for m in node.get("attachments") or []
                          if isinstance(m, dict) and isinstance(m.get("media"), dict)), {})
            thumb = media.get("thumbnailImage")
            picture = (thumb.get("uri") if isinstance(thumb, dict) else "") or media.get("first_frame_thumbnail") or ""
            if media.get("id"):
                out[str(node["post_id"])] = {"post": str(node["post_id"]), "video": str(media["id"]),
                                             "created": int(node["creation_time"]), "picture": picture}
    return sorted(out.values(), key=lambda v: v["created"], reverse=True)


def read_reel(payloads, post):
    """One reel's words and numbers off its own page, or None if not there."""
    slot, counts = {}, {}
    for payload in payloads:
        for n in walk_json(payload):
            if not isinstance(n, dict) or str(n.get("post_id") or "") != post:
                continue
            slot.setdefault("seen", True)
            part = fragment_payload(n)
            for k in ("text", "created", "owner"):
                if part.get(k):
                    slot.setdefault(k, part[k])
            for f in walk_json(n):
                if not isinstance(f, dict):
                    continue
                for k, v in (("reactions", f.get("likers") or f.get("unified_reactors")),
                             ("shares", f.get("share_count_reduced")), ("comments", f.get("total_comment_count"))):
                    v = reduced(v) if v is not None else None
                    if v is not None:
                        counts.setdefault(k, v)
    if not slot:
        return None
    if counts:
        slot["counts"] = counts
    return slot


def fetch_missed_reels(handle, label, posts, session, most=2):
    """Reels from the last day that neither of the other routes showed.

    A page's front shows one post and its list of ten leaves some reels out,
    so a few never arrived. The Reels tab has them all with exact times. Only
    the ones the feed does not hold are opened, at most two a turn.
    """
    m = re.search(r"profile\.php\?id=(\d+)", handle)
    tab = f"https://www.facebook.com/profile.php?id={m.group(1)}&sk=reels_tab" if m \
        else f"https://www.facebook.com/{handle}/reels/"
    r = session.get(tab, timeout=45, headers=FB_HEADERS)
    if not r.ok:
        raise RuntimeError(f"HTTP {r.status_code}")
    listed = reels_listed(script_payloads(r.text))
    held = list(((load_json(RECENT_PATH, {}) or {}).get("#times") or {}).get(handle.lower()) or [])
    for p in posts:
        if p.get("handle") == handle and p.get("published"):
            held += [p["published"], *re.findall(r"\d{9,}", p.get("url") or "")]
    have, ids = set(), {t for t in held if t.isdigit()}
    for t in held:
        if t in ids:
            continue
        try:
            have.add(int(datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp()))
        except ValueError:
            continue
    now = now_utc().timestamp()
    missed = [v for v in listed if now - v["created"] < 86400
              and v["video"] not in ids and v["post"] not in ids
              and not any(v["created"] + d in have for d in (-2, -1, 0, 1, 2))]
    got = []
    for v in missed[:most]:
        time.sleep(random.uniform(1.5, 3.5))
        url = f"https://www.facebook.com/reel/{v['video']}/"
        page = session.get(url, timeout=45, headers=FB_HEADERS)
        slot = read_reel(script_payloads(page.text), v["post"]) if page.ok else None
        if slot is None:
            continue
        slot.update(created=v["created"], url=url, images=own_pictures([v["picture"]] if v["picture"] else []))
        post = normalise_fb_post(v["post"], slot, handle, label)
        post["has_video"] = True
        got.append(post)
    log(f"  {src_tag('facebook', handle)}: reels tab, {len(listed)} listed, {len(missed)} missed, {len(got)} brought in")
    return got


def look_back_at(handle):
    """An older post of this page's whose numbers have gone old, or {}."""
    return ((load_json(RECENT_PATH, {}) or {}).get("#back") or {}).get(handle.lower()) or {}


def open_post_url(posts, handle):
    """An ordinary post of this page's to open, or "".

    Not a reel: a reel's page lists other people's reels instead. When the
    newest post is one, use the last ordinary post the feed already holds.
    """
    def usable(u):
        return bool(u) and "facebook.com" in u and ("/posts/" in u or "permalink.php" in u)
    for p in sorted(posts, key=lambda p: p.get("published") or "", reverse=True):
        if usable(p.get("url")):
            return plain_post_url(p["url"])
    known = (load_json(RECENT_PATH, {}) or {}).get(handle.lower())
    return plain_post_url(known) if usable(known) else ""


def plain_post_url(url):
    """permalink.php?story_fbid=X&id=Y as /Y/posts/X, the form runners get answered."""
    m = re.search(r"[?&]story_fbid=(\w+)", url), re.search(r"[?&]id=(\d+)", url)
    if "permalink.php" in url and all(m):
        return f"https://www.facebook.com/{m[1].group(1)}/posts/{m[0].group(1)}"
    return url


def fetch_fb_public_html(handle, label, limit, session):
    """Route 1: logged-out page fetch, post data read out of the script blobs."""
    last = ""
    for template in FB_PAGE_URLS:
        url = handle if handle.startswith("http") else template.format(handle=handle)
        try:
            r = session.get(url, timeout=35, headers=FB_HEADERS)
            vlog(f"public html {url} -> HTTP {r.status_code}, {len(r.content)} bytes")
            if not r.ok:
                last = f"HTTP {r.status_code}"
                continue

            found, others = {}, set()
            for payload in script_payloads(r.text):
                harvest_fb_posts(payload, found)
                others |= borrowed(payload)
            for k in others:
                found.pop(k, None)
            if not found:
                last = f"page rendered but held no post objects ({len(r.content)} bytes)"
                continue

            posts = [normalise_fb_post(k, v, handle, label) for k, v in found.items()]
            posts = [p for p in posts if p["text"] or p["images"] or p["has_video"]]
            posts.sort(key=lambda p: p.get("published") or "", reverse=True)
            if posts:
                return posts[:limit]
            last = "post objects held no usable content"
        except Exception as exc:
            last = f"{type(exc).__name__}: {exc}"
        time.sleep(1.0)
        if handle.startswith("http"):
            break
    raise RuntimeError(last or "no public HTML route succeeded")


# --------------------------------------------------------------------------
# browser routes — logged out by default, logged in when a cookie secret exists
# --------------------------------------------------------------------------

def parse_cookies(raw, default_domain):
    """Accept a Playwright storage_state, a plain cookie array, or a
    'name=value; name2=value2' header string."""
    if not raw or not raw.strip():
        return []
    raw = raw.strip()
    cookies = []
    if raw.startswith("{") or raw.startswith("["):
        try:
            data = json.loads(raw)
        except ValueError:
            return []
        arr = data.get("cookies", []) if isinstance(data, dict) else data
        for c in arr:
            if not isinstance(c, dict) or "name" not in c:
                continue
            cookies.append({
                "name": c["name"],
                "value": str(c.get("value", "")),
                "domain": c.get("domain") or default_domain,
                "path": c.get("path") or "/",
                "secure": bool(c.get("secure", True)),
                "httpOnly": bool(c.get("httpOnly", False)),
            })
    else:
        for pair in raw.split(";"):
            if "=" not in pair:
                continue
            name, _, value = pair.strip().partition("=")
            if name:
                cookies.append({"name": name.strip(), "value": value.strip(),
                                "domain": default_domain, "path": "/", "secure": True})
    return cookies


X_EXTRACT = r"""
(opts) => {
  const limit = opts.limit;
  const out = [];
  for (const a of document.querySelectorAll('article[data-testid="tweet"], article[role="article"]')) {
    if (out.length >= limit) break;
    const timeEl = a.querySelector('time[datetime]');
    const link = timeEl ? timeEl.closest('a[href*="/status/"]') : a.querySelector('a[href*="/status/"]');
    const textEl = a.querySelector('[data-testid="tweetText"]');
    const images = [];
    a.querySelectorAll('[data-testid="tweetPhoto"] img, img[src*="twimg.com/media/"]').forEach(i => {
      let s = i.currentSrc || i.src || ''; if (!s) return;
      s = s.replace(/name=[^&]+/, 'name=large'); if (!images.includes(s)) images.push(s);
    });
    const videos = [];
    a.querySelectorAll('video').forEach(v => {
      if (v.poster && !images.includes(v.poster)) images.push(v.poster);
      const src = v.currentSrc || v.src || '';
      videos.push(src.startsWith('blob:') ? '' : src);
    });
    if (!videos.length && a.querySelector('[data-testid="videoPlayer"], [data-testid="videoComponent"]')) videos.push('');
    const author = (a.querySelector('[data-testid="User-Name"] a[href^="/"]') || {getAttribute:()=>''})
                     .getAttribute('href') || '';
    const text = textEl ? textEl.innerText.trim() : '';
    if (!text && !images.length && !videos.length) continue;
    out.push({
      url: link ? link.href.split('?')[0] : '',
      text: text,
      iso_time: timeEl ? timeEl.getAttribute('datetime') : '',
      raw_time: timeEl ? timeEl.innerText.trim() : '',
      images: images.slice(0, 4),
      videos: videos,
      author: author.replace(/^\//, ''),
      repost: /^\s*\S+\s+reposted/i.test(a.innerText || '')
    });
  }
  return out;
}
"""

FB_EXTRACT = r"""
(opts) => {
  const limit = opts.limit, name = (opts.name || '').toLowerCase();
  const out = [], seen = new Set();
  // Why nodes get discarded, so a shallow run can be diagnosed from the log
  // instead of guessed at.
  const drop = { nested: 0, salvaged: 0, noKey: 0, duplicate: 0, empty: 0 };

  const chrome = new RegExp(
    '^(?:like|comment|share|send|reply|see more|see less|all reactions'
    + '|most relevant|top comments|follow|message|\u00b7|and \d+ others'
    + '|view more comments|view \d+ more comments|view all \d+ repl(?:y|ies)'
    + '|\d+ repl(?:y|ies)|write a comment|author|view previous comments'
    + '|just now|yesterday|today'
    + '|\d+\s*(?:s|m|h|d|w|min|mins|hr|hrs|hour|hours|day|days|week|weeks)'
    + '|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+\d{1,2}.*'
    + '|\d+\s*(?:comments?|shares?|views?|likes?|reactions?)'
    + '):?$', 'i');

  // Everything needed to turn one article node into a post, so the same
  // reading can be applied to a nested node that had to be salvaged.
  function read(a) {
    let url = '', rawTime = '';
    for (const l of a.querySelectorAll('a[href]')) {
      const h = l.getAttribute('href') || '';
      if (/\/(posts|permalink|videos|photos|reel)\//.test(h) || /story_fbid=/.test(h) ||
          /\/share\/(p|v|r)\//.test(h)) {
        const u = new URL(l.href, location.href);
        const keep = ['story_fbid','fbid','id','v'];
        Array.from(u.searchParams.keys()).forEach(k => { if (!keep.includes(k)) u.searchParams.delete(k); });
        u.hash = '';
        url = u.toString().replace(/\?$/, '');
        const label = l.getAttribute('aria-label') || l.innerText || '';
        if (label && label.length < 60) rawTime = label.trim();
        break;
      }
    }

    let text = '';
    const body = a.querySelector('div[data-ad-preview="message"], div[data-ad-comet-preview="message"], [data-testid="post_message"]');
    if (body) text = body.innerText.trim();
    else {
      // Short lines have to be kept - "DOLLY, is that you?" is nineteen
      // characters - but that let the page's own furniture in as body text:
      // one card read "Chief Meteorologist Echo Meteorologist / Just now", which is
      // the byline and the timestamp. Drop the furniture by name instead.
      // Comments are themselves role="article" nodes inside the post, so
      // innerText swept them into the body: a short post came back as
      // "The weather is quiet... | All reactions: | Nathaniel Parsley | ..."
      // and a DIFFERENT commenter each run, which made one post look like a
      // new post every time. Hide them, read the body, put them back.
      const kids = a.querySelectorAll('div[role="article"]');
      const wasHidden = [];
      kids.forEach(k => { wasHidden.push(k.style.display); k.style.display = 'none'; });
      const raw = a.innerText || '';
      kids.forEach((k, i) => { k.style.display = wasHidden[i]; });
      text = raw.split('\n')
        .map(l => l.trim())
        // The byline is not always the bare page name. A short line carrying
        // the page's name is a byline; a long one is someone writing about it.
        .filter(l => l.length > 3 && !chrome.test(l)
                     && !(name && l.toLowerCase().includes(name) && l.length < 60))
        .slice(0, 8).join('\n').trim();
    }
    text = text.replace(/\s*See more\s*$/i, '').trim();

    const images = [];
    a.querySelectorAll('img').forEach(i => {
      const s = i.currentSrc || i.src || '';
      if (!s || s.startsWith('data:') || !/scontent|fbcdn/.test(s)) return;
      if (/\/t39\.(10873|1997)-\d+\//.test(s)) return;      // stickers, coloured backgrounds
      const box = i.closest('div[role="article"]');
      if (box !== a && /^(comment|reply)/i.test((box && box.getAttribute('aria-label')) || '')) return;
      const w = i.naturalWidth || i.width || 0, h = i.naturalHeight || i.height || 0;
      if ((w && w < 200) || (h && h < 200)) return;
      if (!images.includes(s)) images.push(s);
    });
    const videos = [];
    a.querySelectorAll('video').forEach(v => {
      if (v.poster && !images.includes(v.poster)) images.push(v.poster);
      const src = v.currentSrc || v.src || '';
      videos.push(src.startsWith('blob:') ? '' : src);
    });

    const key = url || text.slice(0, 120) || (images[0] || '');
    if (!key) { drop.noKey++; return null; }
    if (seen.has(key)) { drop.duplicate++; return null; }
    if (!text && !images.length && !videos.length) { drop.empty++; return null; }
    seen.add(key);
    return { url, text, iso_time: '', raw_time: rawTime,
             images: images.slice(0, 4), videos, author: '', repost: false };
  }

  // A shared post nests one article inside another: normally the outer node is
  // the post and the inner is what it shared, so the inner is skipped. But
  // Facebook also renders outer shells it never fills for a logged-out
  // visitor, and skipping their children threw real posts away with them. So
  // nested nodes are held back rather than discarded, and read afterwards only
  // where their parent produced nothing.
  const all = Array.prototype.slice.call(document.querySelectorAll('div[role="article"]'));
  const nestedOf = a => (a.parentElement ? a.parentElement.closest('div[role="article"]') : null);
  const top = all.filter(a => !nestedOf(a));
  const held = all.filter(a => nestedOf(a)).map(a => ({ node: a, parent: nestedOf(a) }));

  const produced = new Set();
  for (const a of top) {
    if (out.length >= limit) break;
    const post = read(a);
    if (post) { out.push(post); produced.add(a); }
  }
  for (const h of held) {
    if (out.length >= limit) break;
    if (produced.has(h.parent)) { drop.nested++; continue; }
    const post = read(h.node);
    if (post) { out.push(post); drop.salvaged++; }
  }
  return { posts: out, drop };
}
"""


# A logged-out public Page puts a login modal over the content and locks the
# scroll. The posts are already in the DOM underneath, so clear the overlay
# rather than trying to dismiss it through the UI.
CLEAR_OVERLAY = r"""
() => {
  const kill = el => { try { el && el.remove(); } catch(e){} };

  // The login CTA is a form, not a dialog, and its wrapper carries no text -
  // so match it structurally and climb to whatever fixed layer contains it.
  const form = document.querySelector('#login_popup_cta_form');
  if (form) {
    let n = form;
    for (let i = 0; i < 10 && n.parentElement && n.parentElement !== document.body; i++) {
      const pos = getComputedStyle(n.parentElement).position;
      n = n.parentElement;
      if (pos === 'fixed' || pos === 'sticky') break;
    }
    kill(n);
  }

  // Modals proper. Do not test their text: the outer node is often empty.
  document.querySelectorAll('[role="dialog"], [aria-modal="true"]').forEach(kill);
  document.querySelectorAll('div[data-testid="cookie-policy-manage-dialog"]').forEach(kill);

  // Any leftover fixed layer covering most of the viewport is a gate, not content.
  document.querySelectorAll('body > div, body > div > div').forEach(d => {
    const s = getComputedStyle(d);
    if (s.position !== 'fixed') return;
    const r = d.getBoundingClientRect();
    if (r.height > window.innerHeight * 0.6 && r.width > window.innerWidth * 0.6) kill(d);
  });

  // Facebook pins the document while the gate is up.
  for (const el of [document.body, document.documentElement]) {
    el.style.setProperty('overflow', 'auto', 'important');
    el.style.setProperty('position', 'static', 'important');
    el.style.setProperty('height', 'auto', 'important');
    el.style.removeProperty('padding-right');
  }
  return document.querySelectorAll('div[role="article"]').length;
}
"""


def fetch_with_browser(platform, handle, label, limit, cookies, cfg):
    """Render the page in Chromium and read the DOM.

    Works logged out — pass cookies only when a secret is configured.
    """
    from playwright.sync_api import sync_playwright

    if platform == "x":
        url, script, wait = f"https://x.com/{handle}", X_EXTRACT, "article"
    else:
        url = handle if handle.startswith("http") else f"https://www.facebook.com/{handle}"
        script, wait = FB_EXTRACT, 'div[role="article"]'

    raw = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--disable-blink-features=AutomationControlled"])
        ctx = browser.new_context(user_agent=UA, viewport={"width": 1360, "height": 1000},
                                  locale="en-US", timezone_id="America/Chicago")
        if cookies:
            ctx.add_cookies(cookies)
        page = ctx.new_page()
        # Posts loaded by scrolling bring their share counts in these replies,
        # not in the rendered page. Read them afterwards, not in the callback.
        replies = []
        if platform == "facebook":
            page.on("response", lambda r: replies.append(r)
                    if "/api/graphql" in r.url and len(replies) < 60 else None)
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(3000)

        try:
            page.keyboard.press("Escape")
            found = page.evaluate(CLEAR_OVERLAY)
            vlog(f"overlay cleared, {found} article node(s) present")
        except Exception as exc:
            vlog(f"overlay clear failed: {exc}")

        # A login *popup* over readable content is not a wall - only an actual
        # redirect to the login page is. Check the path, not the whole URL.
        current = page.url or ""
        path = urlsplit(current).path
        walled = (path.startswith("/login") or path.startswith("/checkpoint")
                  or "/i/flow/login" in current)
        if walled:
            ctx.close(); browser.close()
            raise RuntimeError("redirected to a login page" +
                               (" — session cookies expired" if cookies else
                                " — this page is not viewable logged out"))

        page.wait_for_selector(wait, timeout=20000)

        # Scroll until the post count stops growing. Facebook re-inserts the
        # login gate as you go, so clear it every round or scrolling stops.
        #
        # Two things used to cut this short. The wait after each scroll was
        # 1.4s, which is less than Facebook takes to render the next batch, so
        # a round that was merely slow looked empty; and two such rounds ended
        # the loop. Measured on a live run, the whole scroll finished in four
        # seconds with the count stuck at three - it was quitting before the
        # page had answered. Smaller steps, a longer wait, and more patience
        # before giving up.
        seen_before = 0
        stalled = 0
        rounds = int(cfg.get("scroll_rounds", 10))
        patience = int(cfg.get("scroll_patience", 3))
        step = int(cfg.get("scroll_step_px", 1800))
        pause = int(cfg.get("scroll_pause_ms", 2200))
        for i in range(rounds):
            page.mouse.wheel(0, step)
            page.wait_for_timeout(pause)
            # Lazy-loaded posts arrive on the network, so give a quiet moment
            # a chance to mean "loaded" rather than guessing from the clock.
            try:
                page.wait_for_load_state("networkidle", timeout=2500)
            except Exception:
                pass
            try:
                found = page.evaluate(CLEAR_OVERLAY)
            except Exception:
                found = 0
            if found and found <= seen_before:
                stalled += 1
                if stalled >= patience:
                    vlog(f"scroll stalled at {seen_before} node(s) after {i+1} round(s)")
                    break
            else:
                stalled = 0
            seen_before = max(seen_before, found or 0)
        vlog(f"after scrolling, {seen_before} article node(s) present")

        result = page.evaluate(script, {"limit": limit, "name": label or handle})
        # The X extractor still returns a bare list; the Facebook one returns
        # {posts, drop} so a shallow run says why.
        if isinstance(result, dict):
            raw = result.get("posts") or []
            drop = result.get("drop") or {}
            reasons = ", ".join(f"{k}={v}" for k, v in drop.items() if v)
            vlog(f"extractor returned {len(raw)} post(s) from {seen_before} node(s)"
                 + (f" (discarded: {reasons})" if reasons else ""))
        else:
            raw = result or []
            vlog(f"extractor returned {len(raw)} post(s) from {seen_before} node(s)")
        found = {}
        if platform == "facebook":
            # The numbers are an extra. Nothing here may cost us the posts.
            try:
                for payload in script_payloads(page.content()):
                    harvest_fb_posts(payload, found)
            except Exception as exc:
                vlog(f"no counts from the page: {type(exc).__name__}")
            for r in replies:
                try:
                    for line in r.text().splitlines():
                        if line.startswith("{"):
                            harvest_fb_posts(json.loads(line), found)
                except Exception:
                    continue
        ctx.close()
        browser.close()

    posts = []
    for item in raw or []:
        ts = parse_twitter_date(item.get("iso_time")) or parse_loose_time(item.get("raw_time"))
        vids = [v for v in (item.get("videos") or [])]
        text = (item.get("text") or "").strip()
        if platform == "facebook":
            text = drop_hidden(text)
        posts.append({
            "id": post_id(item.get("url"), text, platform, handle,
                          item.get("images") or []),
            "platform": platform, "source": label, "handle": handle,
            "author": item.get("author") or handle, "url": item.get("url") or "",
            "text": text, "published": iso(ts) if ts else "",
            "published_exact": bool(item.get("iso_time")),
            "images": item.get("images") or [], "has_video": bool(vids),
            "video_url": next((v for v in vids if v), ""),
            "repost": bool(item.get("repost")),
        })
    return match_counts(posts, found)


# --------------------------------------------------------------------------
# per-source dispatch
# --------------------------------------------------------------------------

def collect_facebook(handle, label, limit, cfg, session, secrets, budget=None):
    """Union of every route that works, not the first one that does.

    The cheap fetch always runs. The browser pass is rationed: it is slow, and
    - the thing that actually bit us - hammering Facebook with back-to-back
    rendered page loads gets the whole run progressively cut off. `budget`
    carries the remaining browser allowance and a consecutive-wall counter that
    trips a breaker for the rest of the run.
    """
    budget = budget if budget is not None else {"browser": 99, "walls": 0, "eligible": None}
    posts, seen, notes = [], set(), []

    # Once Facebook is serving throttle shells, every further request this run
    # gets one too. Asking anyway does not just waste time - it digs the hole
    # deeper for the next run. Report the remaining sources as skipped and go.
    if budget.get("throttled"):
        note = "throttled earlier this run - not asking again"
        log(f"  {src_tag('facebook', handle)}: skipped ({note})")
        return [], {"platform": "facebook", "handle": handle, "label": label,
                    "ok": False, "route": "", "error": note,
                    "checked": iso(now_utc())}

    def absorb(name, fn):
        try:
            got = fn() or []
        except Exception as exc:
            notes.append(f"{name}: {type(exc).__name__}: {exc}")
            return
        added = 0
        for post in got:
            twin = next((p for p in posts if p["id"] == post["id"]), None)
            if twin is not None and different_posts(post, twin):
                post["id"] = hashlib.sha1(f"{post['id']}|{post['published']}".encode()).hexdigest()[:16]
            if post["id"] in seen:
                continue
            seen.add(post["id"])
            posts.append(post)
            added += 1
        notes.append(f"{name}: +{added}")
        vlog(f"{name} contributed {added} new post(s)")

    absorb("public html", lambda: fetch_fb_public_html(handle, label, limit, session))

    # Throttle detection. Over its budget, Facebook stops refusing and starts
    # answering HTTP 200 with a shell that carries no post data - measured at
    # ~430KB against ~950KB-1MB for a real page, identical to the byte for
    # every page asked for after the cutoff. One page returning nothing is
    # that page's business; three different pages in a row returning nothing
    # is the IP being throttled, and every further request this run digs the
    # hole deeper. Consecutive-across-sources is the signal, not size, so a
    # page that genuinely has no public posts cannot trip it alone.
    if posts:
        budget["starved"] = 0
    elif any("held no post objects" in n for n in notes):
        budget["starved"] = budget.get("starved", 0) + 1
        if budget["starved"] >= 3:
            budget["throttled"] = True
            log("  ! three pages in a row came back stripped - Facebook is "
                "throttling this runner; stopping Facebook for this run")

    deep, back = False, look_back_at(handle)
    if back and not budget.get("throttled") and len(posts) < limit:
        if posts:
            time.sleep(random.uniform(1.0, 2.5))
        absorb("look back", lambda: fetch_fb_post_page(
            plain_post_url(back["url"]), handle, label, limit, session, back["published"]))
        deep = notes[-1].startswith("look back: +")
    if not deep and not budget.get("throttled") and len(posts) < limit:
        opened = open_post_url(posts, handle)
        if opened:
            if posts:
                time.sleep(random.uniform(1.0, 2.5))
            absorb("post page", lambda: fetch_fb_post_page(opened, handle, label, limit, session))
            deep = notes[-1].startswith("post page: +")

    eligible = budget.get("eligible")
    # The browser route goes to the same IP, and in the run that exposed this
    # it hit a login wall at the same moment the fetches started coming back
    # stripped. Spending it here would only confirm the throttle.
    may_browse = (budget["browser"] > 0
                  and not budget.get("throttled")
                  and (eligible is None or handle in eligible))

    # The post page already gave everything the browser could, and with numbers.
    if deep:
        pass
    elif len(posts) < limit and may_browse:
        before = len(posts)
        budget["browser"] -= 1
        absorb("logged-out browser",
               lambda: fetch_with_browser("facebook", handle, label, limit, [], cfg))
        if len(posts) == before and "login page" in (notes[-1] if notes else ""):
            budget["walls"] += 1
            if budget["walls"] >= 3:
                budget["browser"] = 0
                log("  ! three login walls in a row - skipping the browser pass "
                    "for the rest of this run")
        else:
            budget["walls"] = 0
    elif len(posts) < limit and not may_browse:
        notes.append("browser: skipped (rationed this run)")

    if len(posts) < limit and secrets.get("fb_cookies") and budget["browser"] > 0:
        absorb("logged-in browser",
               lambda: fetch_with_browser("facebook", handle, label, limit,
                                          secrets["fb_cookies"], cfg))

    posts.sort(key=lambda p: p.get("published") or "", reverse=True)
    posts = posts[:limit] + [p for p in posts[limit:] if back and p.get("published") == back["published"]]

    if posts:
        log(f"  {src_tag('facebook', handle)}: {len(posts)} post(s) [{'; '.join(notes)}]")
        return posts, {"platform": "facebook", "handle": handle, "label": label,
                       "ok": True, "route": "; ".join(notes), "error": "",
                       "count": len(posts), "checked": iso(now_utc())}

    log(f"  {src_tag('facebook', handle)}: FAILED - {'; '.join(notes)}")
    return [], {"platform": "facebook", "handle": handle, "label": label, "ok": False,
                "route": "", "error": "; ".join(notes)[:400],
                "checked": iso(now_utc())}


def collect_source(src, cfg, session, secrets, budget=None):
    platform = src["platform"].lower()
    handle = src["handle"].strip().strip("/")
    label = src.get("label") or handle
    limit = int(cfg.get("max_posts_per_source", 12))
    attempts = []

    if platform == "x":
        routes = [("syndication page", lambda: fetch_x_syndication(handle, label, limit, session)),
                  ("syndication cdn", lambda: fetch_x_cdn(handle, label, limit, session))]
        if secrets.get("x_cookies"):
            routes.append(("logged-in browser",
                           lambda: fetch_with_browser("x", handle, label, limit,
                                                      secrets["x_cookies"], cfg)))
    elif platform == "facebook":
        # Facebook is different from X: the routes are not interchangeable, they
        # see different amounts. A plain fetch returns the one post the page
        # server-renders; a real browser can scroll past the login popup for
        # several more. So run both and union the results rather than stopping
        # at the first route that returns anything.
        return collect_facebook(handle, label, limit, cfg, session, secrets, budget)
    else:
        return [], {"platform": platform, "handle": handle, "label": label,
                    "ok": False, "route": "", "error": f"unknown platform '{platform}'",
                    "checked": iso(now_utc())}

    for name, fn in routes:
        try:
            posts = fn()
            if posts:
                log(f"  {src_tag(platform, handle)}: {len(posts)} post(s) via {name}")
                return posts, {"platform": platform, "handle": handle, "label": label,
                               "ok": True, "route": name, "error": "", "count": len(posts),
                               "checked": iso(now_utc())}
            attempts.append(f"{name}: returned nothing")
        except Exception as exc:
            attempts.append(f"{name}: {type(exc).__name__}: {exc}")
            vlog(f"{name} failed: {exc}")
        time.sleep(1.5)

    log(f"  {src_tag(platform, handle)}: FAILED — {'; '.join(attempts)}")
    status = {"platform": platform, "handle": handle, "label": label, "ok": False,
              "route": "", "error": "; ".join(attempts)[:400], "checked": iso(now_utc())}
    return [], status


# --------------------------------------------------------------------------
# preview images — downscaled so the repo does not balloon
# --------------------------------------------------------------------------

# Previews are published, so they are encrypted too: a post's photo can be
# traced back to the page that posted it. The key is random and travels inside
# the encrypted feed, so whoever can open the feed can open the pictures.
MEDIA_KEY = None


def use_media_key(previous):
    global MEDIA_KEY
    try:
        key = base64.b64decode((previous or {}).get("media_key") or "")
    except ValueError:
        key = b""
    MEDIA_KEY = key if len(key) == 32 else os.urandom(32)
    return base64.b64encode(MEDIA_KEY).decode("ascii")


def full_size(url):
    """The same picture without Facebook's shrinking.

    A post lists its pictures at card size, often only 520 across. The address
    says so in "ctp"; without that part the same signed address gives the
    whole picture. Only when "cstp", the size it is signed up to, is there.
    """
    if "fbcdn.net/" in url and "cstp=" in url:
        return re.sub(r"&ctp=[^&]*", "", url)
    return url


def lock_picture(img, name, quality):
    """Write one picture, encrypted, under a name that gives nothing away."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    dest = MEDIA_DIR / name
    MEDIA_DIR.mkdir(exist_ok=True)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality, optimize=True)
    # Encryption hides the content but not the length, and the same photo always
    # compresses to the same length. Round every file up to a 64KB step so a
    # locked picture cannot be matched by size. Bytes after a JPEG's end marker
    # are ignored by every decoder.
    raw = buf.getvalue()
    raw += b"\0" * (-len(raw) % 65536)
    iv = os.urandom(12)
    dest.write_bytes(iv + AESGCM(MEDIA_KEY).encrypt(iv, raw, None))
    return f"media/{name}"


def save_preview(url, session, cfg):
    """Fetch one picture and store it: {preview, size, full} or {}.

    "preview" is what the feed shows. "full" is the big one, opened only when
    somebody asks to see the post larger, and left out when the picture is no
    bigger than the preview.
    """
    from PIL import Image

    if not MEDIA_KEY:
        raise RuntimeError("no media key - refusing to write an unlocked preview")

    r = None
    for address in dict.fromkeys((full_size(url), url)):
        r = session.get(address, timeout=30, headers={"User-Agent": UA, "Referer": "https://x.com/"})
        if r.ok and len(r.content) <= int(cfg.get("max_download_bytes", 12000000)):
            break
    else:
        return {}

    img = Image.open(io.BytesIO(r.content))
    if img.mode != "RGB":
        img = img.convert("RGB")
    # One flat colour is the background of a text post, not a picture.
    if all(hi - lo <= 8 for lo, hi in img.resize((32, 32)).getextrema()):
        return {}

    def fit(width, height):
        k = min(1, width / img.width, height / img.height)
        return img if k == 1 else img.resize(
            (max(1, round(img.width * k)), max(1, round(img.height * k))), Image.LANCZOS)

    # Keyed name, so it cannot be matched to an image address either.
    stem = hmac.new(MEDIA_KEY, (url + "#2").encode(), hashlib.sha256).hexdigest()
    small = fit(int(cfg.get("preview_max_width", 900)), 4000)
    got = {"preview": lock_picture(small, stem[:20] + ".bin", int(cfg.get("preview_quality", 78))),
           "size": [small.width, small.height]}
    if img.width > small.width:
        most = int(cfg.get("full_max", 2048))
        got["full"] = lock_picture(fit(most, most), stem[20:40] + ".bin", int(cfg.get("full_quality", 88)))
    return got


# "more" is the rest of the photos, in order: [{id, preview, size, full}].
# "lead" is there only when "preview" is not the first photo listed.
PICTURE = ("preview", "size", "full", "hd", "lead", "more")


def stored_names(items):
    """The file names of every picture the feed points at."""
    return {Path(rec[k]).name for p in items for rec in [p, *(p.get("more") or [])]
            for k in ("preview", "full") if rec.get(k)}


def take_picture(post, other):
    """Give a post the picture another record of it already has stored."""
    if not other.get("preview"):
        return
    same = facebook_media_id(post.get("images")) == facebook_media_id(other.get("images"))
    if not post.get("preview") or (same and other.get("hd") and not post.get("hd")):
        for k in PICTURE:
            post.pop(k, None)
            if other.get(k):
                post[k] = other[k]
    elif same and len(other.get("more") or []) > len(post.get("more") or []) < len(own_pictures(post.get("images"))) - 1:
        post["more"] = other["more"]


def drop_picture(post):
    for k in PICTURE:
        post.pop(k, None)
    post["preview"] = ""


def download_previews(posts, session, cfg):
    if not cfg.get("download_previews", True):
        for p in posts:
            p.setdefault("preview", "")
        return
    # Pictures saved small before the full size was known about are fetched
    # again, a few each run so that no run takes long.
    again = int(cfg.get("sharpen_per_run", 40))
    for post in sorted(posts, key=lambda p: p.get("published") or "", reverse=True):
        old = {k: post[k] for k in PICTURE if post.get(k)}
        if post.get("preview"):
            if post.get("hd") or not post.get("images") or again <= 0:
                continue
            again -= 1
        drop_picture(post)
        for url in post.get("images", []):
            if not url.startswith("http"):
                continue
            try:
                got = save_preview(url, session, cfg)
                if got:
                    post.update(got, hd=1)
                    if url != post["images"][0]:
                        post["lead"] = facebook_media_id([url])
                    break
            except Exception as exc:
                vlog(f"preview failed for {url[:70]}: {exc}")
        if not post["preview"]:
            post.update(old)
        elif old.get("more"):
            post["more"] = old["more"]
    download_more(posts, session, cfg)


def download_more(posts, session, cfg):
    """The second photo onwards. Ones already stored are kept, not fetched."""
    left = int(cfg.get("more_per_run", 60))
    for post in sorted(posts, key=lambda p: p.get("published") or "", reverse=True):
        if (post.get("platform") or "").lower() != "facebook" or not post.get("preview"):
            continue
        urls = own_pictures(post.get("images"))
        lead = post.get("lead") or facebook_media_id(urls[:1])
        have = {m["id"]: m for m in post.get("more") or []}
        if not post.get("sure") and len(have) >= len(urls):
            continue                        # read off the screen, which can miss some
        more = []
        for url in urls[:MOST_PHOTOS]:
            mid = facebook_media_id([url])
            if not mid or mid == lead:
                continue
            if mid not in have and left > 0:
                left -= 1
                try:
                    got = save_preview(url, session, cfg)
                    if got:
                        have[mid] = {"id": mid, **got}
                except Exception as exc:
                    vlog(f"photo failed for {url[:70]}: {exc}")
            if mid in have:
                more.append(have[mid])
        post.pop("more", None)
        if more:
            post["more"] = more


# --------------------------------------------------------------------------
# merge, prune
# --------------------------------------------------------------------------

def richness(p):
    """How complete a post record is, for picking between duplicates."""
    return (len(p.get("text") or ""), len(p.get("images") or []),
            1 if p.get("url") else 0, 1 if p.get("published_exact") else 0)


def collapse_twins(items):
    """Merge records that are plainly the same post seen twice.

    An account does not publish two different posts in the same second, so
    identical (platform, handle, exact timestamp) means one post that reached us
    under two identities - which happens when Facebook serves a numeric
    permalink one run and a pfbid one the next. Keep the richer record but the
    earlier first_seen, so the post does not jump to the top of the feed.
    """
    best = {}
    passthrough = []
    for p in items:
        if not p.get("published") or not p.get("published_exact"):
            passthrough.append(p)
            continue
        key = (p.get("platform"), (p.get("handle") or "").lower(), p["published"])
        prev = best.get(key)
        if prev is None:
            best[key] = p
            continue
        winner, loser = (p, prev) if richness(p) > richness(prev) else (prev, p)
        seen = [x.get("first_seen") for x in (winner, loser) if x.get("first_seen")]
        if seen:
            winner["first_seen"] = min(seen)
        keep_counts(winner, loser)
        take_picture(winner, loser)
        best[key] = winner
    # Exact first (same post number), then the text fallback for posts whose
    # only permalink is a pfbid and so carries no number to match on.
    # Exact signals first - post number, then the photo - and only then the
    # text fallback, for posts that offer neither.
    merged = collapse_by_post_number(list(best.values()) + passthrough)
    merged = collapse_by_url(merged)
    return collapse_prefixes(collapse_by_media(merged))


def dedup_text(t):
    """Text reduced to what both routes agree on.

    Whitespace and case go, and so does the trailing ellipsis Facebook adds
    when it collapses a long body behind "See more". That ellipsis is the
    whole reason the prefix test used to fail: the truncated copy ends
    "...main structure.…" while the full post continues "...main structure.
    The fire is now...", so the short one is not literally a prefix of the
    long one until the marker is removed.
    """
    # Keep only letters and digits.
    #
    # The two routes disagree about punctuation constantly, and every time I
    # patched one difference another surfaced: trailing "..." against "…", a
    # leading "🔴", then a "🌅" in the middle of a sentence that the rendered
    # page dropped and the page JSON kept. Every one of those defeated the
    # match while the words were identical. So compare the words and ignore
    # the decoration entirely - it is only ever used for matching, never for
    # display. Two genuinely different posts still differ in their letters.
    s = re.sub(r"[^0-9a-z]+", "", (t or "").lower())
    return re.sub(r"(?:seemore)+$", "", s)


# Facebook's rendered page collapses long posts behind "See more", so the
# browser route sees a truncated body; the JSON route sees the whole thing.
# Below this length a "prefix" is too weak to prove anything on its own.
#
# This is the fallback for posts whose only permalink is a pfbid, which
# carries no post number to match on. 60 was too strict - a real duplicate in
# the feed shared a 48-character opening and survived. Checked against the
# live feed, 40 folds exactly the genuine duplicates and nothing else, and it
# is still paired with "same account" and "within a day".
PREFIX_MIN = 40

# When Facebook has visibly cut the text off, a much shorter overlap is still
# conclusive - but not a handful of letters, which any two posts might share.
TRUNCATED_MIN = 15

TRUNCATION_MARK = re.compile(r"(?:\.{2,}|…|see\s*more)\s*$", re.I)


def looks_truncated(text):
    """Did Facebook cut this body off rather than give us the whole thing?

    The rendered page collapses a long post behind "See more" and leaves an
    ellipsis - sometimes the character, sometimes plain dots, sometimes both.
    That marker is Facebook saying "there is more", which is exactly what
    makes a short body trustworthy as a prefix of a longer one.
    """
    return bool(TRUNCATION_MARK.search((text or "").strip()))


def collapse_by_post_number(items):
    """Merge records whose permalinks carry the same Facebook post number.

    This is the exact test - no text, no timestamps, no guessing. It also
    rescues records stored under an older identity scheme, which text matching
    cannot always reach: whatever id they were saved with, if two of them point
    at post 1592783045831172 they are one post.
    """
    best, passthrough = {}, []
    for p in items:
        number = (facebook_post_number(p.get("url"))
                  if (p.get("platform") or "").lower() == "facebook" else "")
        if not number:
            passthrough.append(p)
            continue
        key = ("facebook", number)
        prev = best.get(key)
        if prev is None:
            best[key] = p
            continue
        winner, loser = (p, prev) if richness(p) > richness(prev) else (prev, p)
        seen = [x.get("first_seen") for x in (winner, loser) if x.get("first_seen")]
        if seen:
            winner["first_seen"] = min(seen)
        keep_counts(winner, loser)
        take_picture(winner, loser)
        if not winner.get("images") and loser.get("images"):
            winner["images"] = loser["images"]
        best[key] = winner
    return list(best.values()) + passthrough


def collapse_by_url(items):
    """Merge records that point at the exact same permalink.

    Two different posts never share a permalink, so this is as safe as the
    post-number test and catches what that one cannot: a pfbid link carries no
    number, and when one post came back four times with a different commenter
    scraped into its body each run, the identical URL was the only thing all
    four had in common.
    """
    best, passthrough = {}, []
    for p in items:
        url = canonical_url(p.get("url")) if p.get("url") else ""
        if not url:
            passthrough.append(p)
            continue
        prev = best.get(url)
        if prev is None:
            best[url] = p
            continue
        winner, loser = (p, prev) if richness(p) > richness(prev) else (prev, p)
        seen = [x.get("first_seen") for x in (winner, loser) if x.get("first_seen")]
        if seen:
            winner["first_seen"] = min(seen)
        keep_counts(winner, loser)
        take_picture(winner, loser)
        if not winner.get("images") and loser.get("images"):
            winner["images"] = loser["images"]
        best[url] = winner
    return list(best.values()) + passthrough


def collapse_by_media(items):
    """Merge records from one account that carry the same photo.

    The two routes cannot always agree on a key: the page JSON holds a stable
    post number the rendered page never sees, and the rendered page only has a
    pfbid permalink, which is minted fresh on every view. Both of them do see
    the photo, and the CDN's id for it does not change - so where a post has
    one, it settles the question without any text matching at all.

    Scoped to the account, because two pages can legitimately post the same
    photo and those are two posts.
    """
    best, passthrough = {}, []
    for p in items:
        media = (facebook_media_id(p.get("images"))
                 if (p.get("platform") or "").lower() == "facebook" else "")
        prev = best.get(((p.get("handle") or "").lower(), media)) if media else None
        if prev is not None and different_posts(p, prev):
            passthrough.append(p)           # the same picture, used twice
            continue
        if not media:
            passthrough.append(p)
            continue
        key = ((p.get("handle") or "").lower(), media)
        prev = best.get(key)
        if prev is None:
            best[key] = p
            continue
        winner, loser = (p, prev) if richness(p) > richness(prev) else (prev, p)
        seen = [x.get("first_seen") for x in (winner, loser) if x.get("first_seen")]
        if seen:
            winner["first_seen"] = min(seen)
        keep_counts(winner, loser)
        take_picture(winner, loser)
        if not winner.get("text") and loser.get("text"):
            winner["text"] = loser["text"]
        best[key] = winner
    return list(best.values()) + passthrough


def collapse_prefixes(items):
    """Merge a truncated copy of a post into the full one.

    The two Facebook routes disagree about the same post in two ways at once:
    the browser sees "TOMORROW NIGHT'S LUNAR ECLIPSE will ... could make f..."
    with a relative "3h" timestamp, while the page JSON has the full body and
    a real creation time. On top of that Facebook mints a fresh pfbid
    permalink on every view, so neither the URL nor the text nor the timestamp
    matches, and the same post entered the feed again on every run.

    What does hold is that the short version is a prefix of the long one. So:
    same account, one body a prefix of the other, and no more than a day
    apart - one post. Keep the richer record and the earlier first_seen.
    """
    by_account = {}
    for p in items:
        by_account.setdefault((p.get("platform"), (p.get("handle") or "").lower()),
                              []).append(p)

    out = []
    for group in by_account.values():
        # Longest body first, so a full post absorbs its truncated twins
        # rather than several truncations each claiming to be separate.
        group.sort(key=lambda p: len(dedup_text(p.get("text"))), reverse=True)
        kept = []
        for p in group:
            body = dedup_text(p.get("text"))
            match = None
            for k in kept:
                kbody = dedup_text(k.get("text"))
                if not body or not kbody:
                    continue
                # Identical wording is the same post at any length. "DOLLY, is
                # that you?" is nineteen characters and was slipping through
                # the prefix rule's length floor, so it entered the feed again
                # on every run under a new pfbid.
                same = body == kbody
                # A prefix normally has to be long enough that two different
                # posts are unlikely to share it. But if the shorter body ends
                # in a truncation marker, we are not guessing: Facebook told us
                # it cut the text off, and a cut-off body IS a prefix of the
                # whole one. That evidence beats any length threshold, and it
                # stops the floor from being lowered every time a slightly
                # shorter post turns up.
                is_prefix = kbody.startswith(body) or body.startswith(kbody)
                shorter = p if len(body) <= len(kbody) else k
                long_enough = (len(body) >= PREFIX_MIN and len(kbody) >= PREFIX_MIN)
                cut_off = (looks_truncated(shorter.get("text"))
                           and min(len(body), len(kbody)) >= TRUNCATED_MIN)
                prefix = is_prefix and (long_enough or cut_off)
                # Two exact times apart are two posts, however alike the words:
                # pages do run the same line again a few hours later.
                if (same or prefix) and within_a_day(p, k) and not different_posts(p, k):
                    match = k
                    break
            if match is None:
                kept.append(p)
                continue
            winner, loser = ((p, match) if richness(p) > richness(match)
                             else (match, p))
            seen = [x.get("first_seen") for x in (winner, loser) if x.get("first_seen")]
            if seen:
                winner["first_seen"] = min(seen)
            keep_counts(winner, loser)
            take_picture(winner, loser)
            if not winner.get("images") and loser.get("images"):
                winner["images"] = loser["images"]
            kept[kept.index(match)] = winner
        out.extend(kept)
    return out


def within_a_day(a, b):
    """True when two records are close enough in time to be the same post.

    Relative timestamps ("3h") are parsed at whatever moment the run happened,
    so two sightings of one post can land an hour or more apart. A day is
    generous enough to cover that drift and still refuse to merge a genuine
    repost of the same wording on another day.
    """
    def when(p):
        raw = p.get("published") or ""
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None

    ta, tb = when(a), when(b)
    if not ta or not tb:
        return True          # undated records fall back to the text match
    return abs((ta - tb).total_seconds()) <= 86400


# Lines that only ever appear BELOW a post's body - the reaction bar and the
# comment thread. Everything from the first one of these onwards is furniture.
FURNITURE = re.compile(
    r"^(?:all reactions|view more comments|view \d+ more comments"
    r"|view all \d+ repl(?:y|ies)|\d+ repl(?:y|ies)|most relevant|top comments"
    r"|write a comment|view previous comments|see translation)\b[:\s]*$", re.I)


# Lines Facebook hides on the page for screen readers. They sit ABOVE the body
# and only turn up when a post had to be read off the whole card.
HIDDEN = re.compile(
    r"^(?:accounts with a verified badge have been authenticated.*"
    r"|.{0,40}\bago, view post|(?:just now|yesterday.{0,20}), view post)$", re.I)
HIDDEN_DATE = re.compile(r"^(?:mon|tues|wednes|thurs|fri|satur|sun)day, \w+ \d{1,2}, \d{4} at \d.*$", re.I)
BARE_NUMBER = re.compile(r"^[\d.,]+\s?[KM]?$", re.I)


def drop_hidden(text):
    """Remove screen-reader lines, and the reaction total that trails with them.

    Someone can write a date or a number on a line of their own, so those only
    go when an unmistakable hidden line proves the card was read whole.
    """
    lines = (text or "").split("\n")
    if not any(HIDDEN.match(l.strip()) for l in lines[:4]):
        return text or ""
    head = [l for l in lines[:5] if not HIDDEN.match(l.strip()) and not HIDDEN_DATE.match(l.strip())]
    lines = head + lines[5:]
    while lines and (not lines[-1].strip() or BARE_NUMBER.match(lines[-1].strip())):
        lines.pop()
    return "\n".join(lines).strip()


def clean_body(text):
    """Cut a post's text off where its comment thread begins.

    The extractor no longer sweeps comments into the body, but records already
    in the feed still carry them - and because the polluted copy is LONGER, the
    "keep the richer record" rule would pick it over a clean one. Cleaning on
    the way through fixes the stored ones too, rather than waiting two days for
    them to age out.
    """
    kept = []
    for line in drop_hidden(text).split("\n"):
        if FURNITURE.match(line.strip()):
            break
        kept.append(line)
    return "\n".join(kept).strip()


def different_posts(a, b):
    """True when both say exactly when they went up, and it was not together."""
    if not (a.get("published_exact") and b.get("published_exact")):
        return False
    x, y = count_minute({"at": a.get("published")}), count_minute({"at": b.get("published")})
    return x is not None and y is not None and abs(x - y) > 2


def set_right(existing, fresh):
    """Undo what an earlier run got wrong, before anything is matched up.

    A sticker from the comments, or the coloured background behind the words,
    used to be saved as the post's picture. Two posts on the same background
    then looked like one, and one took the other's numbers.
    """
    now_known = {((p.get("handle") or "").lower(), p.get("published")): p
                 for p in fresh if p.get("sure") and p.get("published")}
    for p in existing:
        if (p.get("platform") or "").lower() != "facebook":
            continue
        pics = own_pictures(p.get("images"))
        if len(pics) != len(p.get("images") or []):
            p["images"] = pics
            if not pics:
                drop_picture(p)
        true = now_known.get(((p.get("handle") or "").lower(), p.get("published")))
        if true is not None and p.get("published_exact") \
                and facebook_media_id(true.get("images")) != facebook_media_id(p.get("images")):
            drop_picture(p)
            p["images"] = list(true.get("images") or [])
            take_picture(p, true)
        first = min((w[0] for w in (p.get("counts") or {}).get("was") or []), default=None)
        born = count_minute({"at": p.get("published")}) if p.get("published_exact") else None
        if first is not None and born is not None and first < born - 2:
            p.pop("counts")


def merge(existing, fresh, cfg):
    for p in fresh:
        if (p.get("platform") or "").lower() == "facebook":
            p["images"] = own_pictures(p.get("images"))
    set_right(existing, fresh)
    for p in list(existing) + list(fresh):
        cleaned = clean_body(p.get("text"))
        if cleaned != (p.get("text") or ""):
            # Read off the whole card, so its "picture" may be just the coloured
            # background behind a text post. Those come from Facebook's own
            # artwork folder, never from the page's uploads.
            pics = p.get("images") or []
            if pics and drop_hidden(p.get("text")) != p.get("text") and all("/t39.10873-6/" in u for u in pics):
                p["images"] = []
                drop_picture(p)
            p["text"] = cleaned
    by_id = {p["id"]: p for p in existing}
    stamp = iso(now_utc())
    added = 0
    for post in fresh:
        post.pop("sure", None)
        old = by_id.get(post["id"])
        if old and different_posts(post, old):
            post["id"] = hashlib.sha1(f"{post['id']}|{post['published']}".encode()).hexdigest()[:16]
            old = by_id.get(post["id"])
        if old:
            post["first_seen"] = old.get("first_seen", stamp)
            post["published"] = post.get("published") or old.get("published", "")
            take_picture(post, old)
            post.setdefault("preview", "")
            keep_counts(post, old)
            by_id[post["id"]] = post
        else:
            post["first_seen"] = stamp
            by_id[post["id"]] = post
            added += 1

    items = collapse_twins(list(by_id.values()))
    # A page's name in the watch list can change; saved posts take the new one.
    names = {(p.get("platform"), p.get("handle")): p["source"] for p in fresh if p.get("source")}
    for p in items:
        p["source"] = names.get((p.get("platform"), p.get("handle")), p.get("source", ""))
        p["sort_time"] = p.get("published") or p.get("first_seen") or stamp
    items.sort(key=lambda p: p["sort_time"], reverse=True)

    keep_days = int(cfg.get("keep_days", 45))
    if keep_days > 0:
        cutoff = iso(now_utc() - timedelta(days=keep_days))
        items = [p for p in items if p["sort_time"] >= cutoff]
    return items[: int(cfg.get("max_feed_items", 300))], added


def prune_media(items):
    if not MEDIA_DIR.exists():
        return 0
    keep = stored_names(items)
    removed = 0
    for f in MEDIA_DIR.iterdir():
        if f.is_file() and f.name not in keep:
            try:
                f.unlink()
                removed += 1
            except OSError:
                pass
    return removed


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def rotate_sources(sources, cursor, step):
    """Start each run at a different point in the source list.

    Returns (ordered_sources, cursor_for_next_run). Facebook stops answering
    partway through a run, so whoever is at the back of the list never gets
    collected. Rotating the starting point spreads that loss around instead of
    letting it fall on the same accounts every time.
    """
    if not sources:
        return sources, 0
    try:
        start = int(cursor or 0) % len(sources)
    except (TypeError, ValueError):
        start = 0
    try:
        step = max(1, int(step))
    except (TypeError, ValueError):
        step = 1
    return sources[start:] + sources[:start], (start + step) % len(sources)


def shard_sources(sources, shard, shards):
    """Deal the sources out across parallel jobs, round-robin.

    The throttle is per source IP, and every GitHub-hosted job is a fresh VM.
    Splitting nineteen sources across five jobs means each one asks Facebook
    for about four pages instead of nineteen - under the threshold that was
    costing us most of the list. Round-robin rather than contiguous blocks so
    that when the run order rotates, neighbours do not all move together.
    """
    if shards <= 1:
        return sources
    return [s for i, s in enumerate(sources) if i % shards == shard % shards]


STARVED_MARK = "held no post objects"


def retry_starved(status, cfg, session, cap):
    """Re-ask for the pages that came back stripped, from this job's address.

    GitHub hands out runner IPs from a shared pool and recycles them, so a
    shard can draw an address Facebook is already throttling - its pages come
    back as the ~430KB shell while the other shards do fine. The merge job is
    a sixth fresh VM whose address has not spoken to Facebook this run, so it
    usually gets a straight answer.

    Capped deliberately: if this address is dirty too, working through the
    whole list would only confirm it and burn the address for the next run.
    Anything still missing is picked up by the next beat.

    Returns (posts, handles_recovered). `status` rows are updated in place.
    """
    rows = {id(s): s for s in status}
    targets = [s for s in status
               if not s.get("ok")
               and (s.get("platform") or "").lower() == "facebook"
               and STARVED_MARK in (s.get("error") or "")][:max(0, cap)]
    if not targets:
        return [], []

    log(f"Retrying {len(targets)} starved source(s) from the merge runner: "
        + ", ".join(src_tag(s.get("platform"), s.get("handle")) for s in targets))

    # No browser on this runner - the merge job does not install Chromium, and
    # the cheap fetch is what the throttle was blocking anyway.
    budget = {"browser": 0, "walls": 0, "eligible": None,
              "throttled": False, "starved": 0}
    posts, recovered = [], []
    for n, row in enumerate(targets):
        src = {"platform": "facebook", "handle": row.get("handle", ""),
               "label": row.get("label") or row.get("handle", "")}
        try:
            got, st = collect_source(src, cfg, session, {}, budget)
        except Exception as exc:
            log(f"  retry of {src_tag('facebook', src['handle'])} failed: {type(exc).__name__}: {exc}")
            continue
        if st.get("ok"):
            posts.extend(got)
            recovered.append(src_tag("facebook", src["handle"]))
            st["route"] = f"{st.get('route', '')} (recovered on merge runner)".strip()
            rows[id(row)].clear()
            rows[id(row)].update(st)
        if budget.get("throttled"):
            log("  merge runner is throttled too - leaving the rest for the next beat")
            break
        if n < len(targets) - 1:
            time.sleep(random.uniform(3.0, 7.0))

    log(f"Retry recovered {len(recovered)}/{len(targets)} source(s)"
        + (f": {', '.join(recovered)}" if recovered else ""))
    return posts, recovered


def remember_last_good(status, previous):
    """Note when each page last worked.

    Facebook turns away a few pages on almost every run and lets them in on the
    next. One miss is normal; the page only raises the alarm when a source has
    not worked for hours, and it needs these times to tell the difference.
    """
    before = {src_tag(s.get("platform"), s.get("handle")): s
              for s in (previous or {}).get("sources", []) if isinstance(s, dict)}
    for row in status:
        old = before.get(src_tag(row.get("platform"), row.get("handle")), {})
        now = row.get("checked") or iso(now_utc())
        if row.get("ok"):
            row["last_ok"], row["missing_since"] = now, ""
        else:
            row["last_ok"] = old.get("last_ok", "") or (old.get("checked", "") if old.get("ok") else "")
            row["missing_since"] = old.get("missing_since") or now


# When something is worth writing down. One missed run is normal, so a page only
# goes in the log after half an hour of misses.
LOG_PAGE_MIN, LOG_GAP_MIN, LOG_DAYS, LOG_MAX = 30, 25, 14, 200


def minutes_between(a, b):
    try:
        t = [datetime.fromisoformat((x or "").replace("Z", "+00:00")) for x in (a, b)]
        return (t[1] - t[0]).total_seconds() / 60
    except ValueError:
        return 0


def fill_missing(status, cfg):
    """A job that died takes its pages with it. Give them a row, so they show
    up as missed instead of quietly vanishing from the page."""
    have = {src_tag(s.get("platform"), s.get("handle")) for s in status}
    for s in cfg.get("sources") or []:
        if s.get("enabled", True) and src_tag(s.get("platform"), s.get("handle")) not in have:
            status.append({"platform": (s.get("platform") or "").lower(), "handle": s.get("handle"),
                           "label": s.get("label") or s.get("handle"), "ok": False, "route": "",
                           "error": "its job did not report", "checked": iso(now_utc())})


def update_issues(previous, status, fresh):
    """The site's issue log: what went wrong, when it began and when it ended.

    An issue is opened once and closed once, however many runs it lasts.
    """
    now = iso(now_utc())
    log_ = [dict(i) for i in (previous.get("issues") or []) if isinstance(i, dict)]
    open_ = {i["key"]: i for i in log_ if not i.get("end")}
    seen = {}

    def raise_(key, kind, start, **more):
        seen[key] = True
        if key in open_:
            open_[key].update(more)
        else:
            log_.append({"key": key, "kind": kind, "start": start, "end": "", **more})

    last = previous.get("generated")
    gap = minutes_between(last, now)
    if gap > LOG_GAP_MIN:
        log_.append({"key": "gap", "kind": "gap", "start": last, "end": now})

    missed = [s for s in status if not s.get("ok")]
    lost = [s for s in missed if s.get("error") == "its job did not report"]
    many = len(status) >= 9 and len(missed) - len(lost) >= len(status) / 3
    if many:
        raise_("blocked", "blocked", now, pages=len(missed) - len(lost), of=len(status))
    if lost:
        raise_("job", "job", now, pages=len(lost))
    with_numbers = sum(1 for p in fresh if p.get("counts"))
    if len(fresh) >= 10 and with_numbers < len(fresh) / 2:
        raise_("numbers", "numbers", now)
    for s in missed:
        since = s.get("missing_since")
        key = "page:" + src_tag(s.get("platform"), s.get("handle"))
        # While most pages are being refused, that is one problem, not thirty.
        if key in open_ or (not many and minutes_between(since, now) >= LOG_PAGE_MIN):
            raise_(key, "page", since or now, name=s.get("label") or s.get("handle"),
                   error=(s.get("error") or "")[:200])
    for key, i in open_.items():
        if key not in seen:
            i["end"] = now
    cutoff = iso(now_utc() - timedelta(days=LOG_DAYS))
    log_ = [i for i in log_ if not i.get("end") or i["end"] >= cutoff]
    log_.sort(key=lambda i: i.get("start") or "", reverse=True)
    return log_[:LOG_MAX]


def merge_parts(args):
    """Second phase: fold every shard's partial result into feed.json."""
    cfg = load_config()
    if cfg is None:
        log("No watch list: set the SOURCES_JSON secret, or add sources.json locally.")
        return 1

    parts = sorted(p for p in Path(args.merge).glob("**/*")
                   if p.suffix in (".enc", ".json"))
    if not parts:
        log(f"No shard results found under {args.merge}.")
        return 1

    fresh, status, cursor = [], [], 0
    for path in parts:
        part = load_part(path)
        if not isinstance(part, dict):
            log(f"  ! {path.name} is unreadable - skipping it")
            continue
        fresh.extend(part.get("fresh", []))
        status.extend(part.get("status", []))
        cursor = part.get("next_cursor", cursor) or cursor
        log(f"  {path.name}: {len(part.get('fresh', []))} post(s), "
            f"{sum(1 for s in part.get('status', []) if s.get('ok'))} source(s) ok")

    session = requests.Session()

    # Second chance for anything a dirty shard IP starved, before the feed is
    # written - so a recovered source lands in this run rather than the next.
    if not getattr(args, "no_retry", False):
        recovered_posts, _ = retry_starved(
            status, cfg, session, int(cfg.get("retry_starved_max", 4)))
        fresh.extend(recovered_posts)

    # Previews are downloaded here, once, rather than in every shard: the
    # images come from fbcdn, which has not been the thing refusing us, and
    # doing it in one place keeps the media folder consistent.
    previous = load_json(FEED_PATH, {}) or {}
    # A page that posts rarely lists posts from weeks ago. merge() would drop
    # them again, so do not fetch their pictures first.
    keep_days = int(cfg.get("keep_days", 45))
    if keep_days > 0:
        cutoff = iso(now_utc() - timedelta(days=keep_days))
        fresh = [p for p in fresh if not p.get("published_exact") or p.get("published", "") >= cutoff]
    # Facebook signs picture addresses anew on every view, so the same photo
    # looked new each run and was fetched and stored all over again.
    set_right(previous.get("items", []), fresh)
    have = {}
    for p in previous.get("items", []):
        if p.get("preview") and p.get("images"):
            have[p["id"]] = p
            if p.get("published_exact"):        # the same post can come back under another id
                have[(p.get("handle"), p["published"])] = p
    for p in fresh:
        old = have.get(p["id"]) or have.get((p.get("handle"), p.get("published")))
        if old and not different_posts(p, old):
            take_picture(p, old)
    media_key = use_media_key(previous)
    if fresh:
        download_previews(fresh, session, cfg)

    existing = previous.get("items", []) if isinstance(previous, dict) else []
    items, added = merge(existing, fresh, cfg)
    removed = prune_media(items)

    fill_missing(status, cfg)
    status.sort(key=lambda s: (s.get("platform", ""), s.get("handle", "")))
    remember_last_good(status, previous)
    issues = update_issues(previous, status, fresh)
    cats = category_map(cfg)
    for row in status:
        row["tag"] = src_tag(row.get("platform"), row.get("handle"))
        row["category"] = cats.get(
            ((row.get("platform") or "").lower(), (row.get("handle") or "").lower()), "")
    ok_count = sum(1 for s in status if s.get("ok"))
    save_json(FEED_PATH, {
        "generated": iso(now_utc()),
        "count": len(items),
        "order_cursor": cursor,
        "media_key": media_key,
        "issues": issues,
        "issues_since": previous.get("issues_since") or iso(now_utc()),
        "sources": status,
        "items": items,
    })
    log(f"Merged {len(parts)} shard(s). {len(fresh)} scraped, {added} new, "
        f"{len(items)} in feed, {ok_count}/{len(status)} sources ok"
        f"{f', {removed} stale preview(s) removed' if removed else ''}.")
    # How many, never the numbers: a post could be looked up by its counts.
    log(f"Sharp pictures: {sum(1 for p in items if p.get('hd'))} of {sum(1 for p in items if p.get('preview'))}")
    log(f"Albums: {sum(1 for p in items if p.get('more'))} post(s), {sum(len(p.get('more') or []) for p in items)} further photo(s)")
    log(f"Numbers: {sum(1 for p in fresh if p.get('counts'))} of {len(fresh)} scraped posts, "
        f"{len({p['handle'] for p in fresh if p.get('counts')})} of {ok_count} pages")
    if ok_count == 0 and not items:
        log("No source succeeded and there is nothing cached — check the errors above.")
        return 1
    return 0


def run(args):
    global VERBOSE
    VERBOSE = args.verbose

    if getattr(args, "merge", None):
        return merge_parts(args)

    cfg = load_config()
    if cfg is None:
        log("No watch list: set the SOURCES_JSON secret, or add sources.json locally.")
        return 1

    secrets = {
        "x_cookies": parse_cookies(os.environ.get("X_COOKIES", ""), ".x.com"),
        "fb_cookies": parse_cookies(os.environ.get("FB_COOKIES", ""), ".facebook.com"),
    }
    for key, label in (("x_cookies", "X"), ("fb_cookies", "Facebook")):
        if secrets[key]:
            log(f"{label} cookies present ({len(secrets[key])} cookie(s)) — logged-in route enabled")

    sources = [s for s in cfg.get("sources", []) if s.get("enabled", True)]
    if args.only:
        sources = [s for s in sources if s.get("platform", "").lower() == args.only]
    if not sources:
        log("No enabled sources.")
        return 1

    session = requests.Session()
    fresh, status = [], []

    previous = load_json(FEED_PATH, {}) or {}

    # Facebook cuts a run off after roughly its first eight page requests -
    # cheap fetches included, not just the browser ones - so a source's
    # POSITION in the run decides whether it is collected at all. Rotating
    # where the list starts each run means nothing is permanently stuck in a
    # losing slot: over a few runs every source gets an early position, and
    # since the feed accumulates, partial runs still converge on full coverage.
    # Shards never see the unlocked feed, so they had no cursor and every run
    # used the same order - the same pages missed the deep read every time.
    # The run number is the one counter all nine shards agree on.
    step = int(cfg.get("rotate_by", 6) or 6)
    start = previous.get("order_cursor")
    if start is None:
        start = int(os.environ.get("GITHUB_RUN_NUMBER") or 0) * step
    # Whose Reels tab to check this time: one page per job, a different one each
    # run. Jobs hold pages a whole number of jobs apart, so counting in jobs
    # gives every job exactly one.
    per = max(1, int(getattr(args, "shards", 1) or 1))
    turns = -(-len(sources) // per)
    turn = int(os.environ.get("GITHUB_RUN_NUMBER") or 0)
    reels_due = {s["handle"] for i, s in enumerate(sources)
                 if s.get("platform", "").lower() == "facebook" and (i // per + turn) % turns == 0}
    sources, cursor = rotate_sources(sources, start,
                                     cfg.get("rotate_by", 6))
    log(f"Run order starts at {src_tag(sources[0].get('platform'), sources[0].get('handle'))}")

    shards = max(1, int(getattr(args, "shards", 1) or 1))
    if shards > 1:
        sources = shard_sources(sources, int(args.shard or 0), shards)
        log(f"Shard {args.shard}/{shards}: "
            + ", ".join(src_tag(s.get("platform"), s.get("handle")) for s in sources))
        if not sources:
            log("Nothing in this shard.")
            save_part(Path(args.out), {"fresh": [], "status": [],
                                       "next_cursor": cursor})
            return 0

    # The browser pass is the expensive route, so spend it on the sources at
    # the front of this run's order - the slots least likely to be refused.
    # Each shard gets its own allowance: it is a separate machine with its own
    # standing at Facebook, so one shard's bad luck should not ration another's.
    per_run = max(1, int(cfg.get("browser_pass_per_run", 4)))
    if shards > 1:
        per_run = max(1, int(cfg.get("browser_pass_per_shard", 2)))
    eligible = set(list(dict.fromkeys(
        s["handle"] for s in sources
        if s.get("platform", "").lower() == "facebook"))[:per_run])
    if eligible:
        log(f"Deep pass this run: "
            + ", ".join(src_tag("facebook", h) for h in sorted(eligible)))

    budget = {"browser": per_run, "walls": 0, "eligible": eligible or None,
              "throttled": False, "starved": 0}

    for n, src in enumerate(sources):
        try:
            posts, st = collect_source(src, cfg, session, secrets, budget)
        except Exception:
            log(traceback.format_exc())
            posts, st = [], {"platform": src.get("platform"), "handle": src.get("handle"),
                             "label": src.get("label"), "ok": False, "route": "",
                             "error": "unhandled error, see run log", "checked": iso(now_utc())}
        fresh.extend(posts)
        status.append(st)
        # Space the requests out. Back-to-back hits are what trip the blocking.
        # No point pacing ourselves between sources we are about to skip.
        if n < len(sources) - 1:
            nxt = sources[n + 1].get("platform", "").lower()
            if not (budget.get("throttled") and nxt == "facebook"):
                time.sleep(random.uniform(3.0, 7.0))

    # Last, once every page has had its turn: it must never cost a page its posts.
    for src in sources if shards > 1 else []:
        if src["handle"] in reels_due and not budget.get("throttled"):
            time.sleep(random.uniform(2.0, 5.0))
            try:
                fresh.extend(fetch_missed_reels(src["handle"], src.get("label") or src["handle"], fresh, session))
            except Exception as exc:
                log(f"  {src_tag('facebook', src['handle'])}: reels tab not read ({type(exc).__name__})")

    # A shard's job ends here: hand the raw catch to the merge job, which owns
    # feed.json. Shards must never write it - five jobs committing the same
    # file in parallel is how you lose posts.
    if shards > 1:
        save_part(Path(args.out), {"fresh": fresh, "status": status,
                                   "next_cursor": cursor})
        ok_count = sum(1 for s in status if s.get("ok"))
        log(f"Shard {args.shard} done. {len(fresh)} post(s), "
            f"{ok_count}/{len(status)} sources ok -> {args.out}")
        return 0

    media_key = use_media_key(previous)
    if fresh:
        download_previews(fresh, session, cfg)

    existing = previous.get("items", []) if isinstance(previous, dict) else []
    items, added = merge(existing, fresh, cfg)
    removed = prune_media(items)

    cats = category_map(cfg)
    for row in status:
        row["tag"] = src_tag(row.get("platform"), row.get("handle"))
        row["category"] = cats.get(
            ((row.get("platform") or "").lower(), (row.get("handle") or "").lower()), "")
    ok_count = sum(1 for s in status if s.get("ok"))
    save_json(FEED_PATH, {
        "generated": iso(now_utc()),
        "count": len(items),
        "order_cursor": cursor,
        "media_key": media_key,
        "sources": status,
        "items": items,
    })

    log(f"Done. {len(fresh)} scraped, {added} new, {len(items)} in feed, "
        f"{ok_count}/{len(status)} sources ok"
        f"{f', {removed} stale preview(s) removed' if removed else ''}.")

    # Never fail the workflow just because a platform blocked us — the run
    # still has to commit whatever it did get. Only a total wipeout is an error.
    if ok_count == 0 and not items:
        log("No source succeeded and there is nothing cached — check the errors above.")
        return 1
    return 0


def print_summary():
    """The run summary table. The page it lands on is public."""
    feed = load_json(FEED_PATH, None)
    if not isinstance(feed, dict):
        print("No feed was produced.")
        return 0
    register_private(feed.get("sources"))
    print(f"**{feed.get('count', 0)} posts**, generated {feed.get('generated', '?')}\n")
    print("| Source | Status | Detail |\n|---|---|---|")
    # By tag, not by name: alphabetical order would itself be a hint.
    for s in sorted(feed.get("sources", []),
                    key=lambda s: src_tag(s.get("platform"), s.get("handle"))):
        mark = "ok" if s.get("ok") else "missed"
        why = scrub(s.get("route") or s.get("error") or "-")
        why = " ".join(why.split("Call log")[0].split()).replace("|", "/")[:160]
        print(f"| {src_tag(s.get('platform'), s.get('handle'))} | {mark} | {why} |")
    return 0


def main():
    ap = argparse.ArgumentParser(description="Collect public X / Facebook posts into feed.json")
    ap.add_argument("--only", choices=["x", "facebook"], help="only run one platform")
    ap.add_argument("--verbose", action="store_true", help="log every fetch attempt")
    ap.add_argument("--shard", type=int, default=0, help="which shard this job is")
    ap.add_argument("--shards", type=int, default=1,
                    help="how many parallel jobs are splitting the sources")
    ap.add_argument("--out", default="part.json",
                    help="where a shard writes its partial result")
    ap.add_argument("--merge", help="merge every shard result in this directory "
                                    "into feed.json")
    ap.add_argument("--no-retry", action="store_true",
                    help="with --merge, skip the second attempt at starved sources")
    ap.add_argument("--summary", action="store_true",
                    help="print the public run summary and exit")
    args = ap.parse_args()
    if args.summary:
        sys.exit(print_summary())
    if args.shards > 1 and not (0 <= args.shard < args.shards):
        ap.error(f"--shard must be between 0 and {args.shards - 1}")
    try:
        code = run(args)
    except Exception:
        log(traceback.format_exc())     # scrubbed, unlike Python's own
        code = 1
    sys.exit(code)


if __name__ == "__main__":
    main()
