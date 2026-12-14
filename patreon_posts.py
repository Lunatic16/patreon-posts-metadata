#!/usr/bin/env python3
"""
patreon_posts.py - Extract post metadata from a creator's public Patreon feed
and show it as a terminal dashboard. JSON, HTML and CSV exports are opt-in.

Only metadata that Patreon's public endpoint exposes is collected (titles, dates,
type, like/comment counts, tier gating, teaser text, thumbnails, URLs).
Paywalled content is NOT fetched or bypassed.

Usage:
    ./patreon_posts.py                      interactive: find a creator, search their posts
    ./patreon_posts.py <creator-url | vanity | campaign_id> [options]     dashboard
    ./patreon_posts.py -i [creator name]    interactive, with the name filled in

Examples:
    ./patreon_posts.py https://www.patreon.com/somecreator
    ./patreon_posts.py somecreator --max 200
    ./patreon_posts.py somecreator --latest 25
    ./patreon_posts.py somecreator --search reaction --since 2026-11-01 --sort likes --top 20 --csv out.csv
    ./patreon_posts.py somecreator --json posts.json          # opt-in JSON export
    ./patreon_posts.py somecreator --html posts.html --open   # opt-in HTML report

Single post details (from a post URL, or a bare ID with --post):
    ./patreon_posts.py https://www.patreon.com/posts/some-title-12345678
    ./patreon_posts.py 12345678 --post --json post.json

Creator list keys:
    type a name    up/down move    Enter select    Ctrl-O open in browser
    Esc clear, then quit

Post search keys:
    type to filter    up/down, PgUp/PgDn, Home/End move    Enter details
    Ctrl-O open in browser    Tab change sort    Ctrl-W/Ctrl-U delete word/all
    Esc clear search, then back to the creator list (or quit)    Ctrl-C quit
    Ctrl-R retry if loading older posts failed

The post search opens as soon as the first page arrives and keeps loading older
posts in the background, with no limit unless you pass --max. The dashboard and
exports fetch up to 100 posts first (--max N to change, --max 0 for all).

More:
    - Latest-N view: --latest 25 keeps only the 25 most recent posts
    - Series grouping (e.g. "ONE PIECE", "DRAGON BALL") with per-series averages
    - Change tracking between runs (new posts, likes/comments gained) via a local
      snapshot in ~/.local/share/patreon_posts/ (disable with --no-history)
    - Several post links at once, clickable links in supporting terminals

Dependency-free (stdlib only). Progress goes to stderr, results to stdout/files.
"""

import argparse
import codecs
import csv
import functools
import html
import json
import os
import queue
import re
import select
import shutil
import signal
import sys
import textwrap
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import termios  # POSIX only; without it the static dashboard is used
except ImportError:
    termios = None

API_POSTS = "https://www.patreon.com/api/posts"
API_SEARCH = "https://www.patreon.com/api/search"
UA = (
    "Mozilla/5.0 (X11; Fedora; Linux x86_64; rv:128.0) "
    "Gecko/20100101 Firefox/128.0"
)

# --------------------------------------------------------------------------- #
# Terminal styling (Tokyo Night, truecolor; honours NO_COLOR and non-TTY output)
# --------------------------------------------------------------------------- #

RGB = {
    "dim": (86, 95, 137),
    "text": (192, 202, 245),
    "muted": (154, 165, 206),  # secondary text that stays readable on black
    "blue": (122, 162, 247),
    "cyan": (125, 207, 255),
    "green": (158, 206, 106),
    "purple": (187, 154, 247),
    "orange": (255, 158, 100),
    "red": (247, 118, 142),
    "yellow": (224, 175, 104),
    "teal": (115, 218, 202),
}
TYPE_COLORS = ["cyan", "purple", "teal", "yellow", "blue", "orange"]
ANSI_RE = re.compile(r"\033\[[0-9;]*m|\033\]8;;[^\033]*\033\\")
NO_COLOR = bool(os.environ.get("NO_COLOR"))


def paint(text, color=None, bold=False, err=False):
    stream = sys.stderr if err else sys.stdout
    if NO_COLOR or not stream.isatty() or not (color or bold):
        return text
    codes = ""
    if bold:
        codes += "\033[1m"
    if color:
        r, g, b = RGB[color]
        codes += f"\033[38;2;{r};{g};{b}m"
    return f"{codes}{text}\033[0m"


KEEP_EMOJI = False
_EMOJI_RANGES = (
    (0x1F000, 0x1FAFF), (0x2600, 0x27BF), (0x2B00, 0x2BFF), (0x2300, 0x23FF),
    (0xFE00, 0xFE0F), (0x200B, 0x200D), (0x20E3, 0x20E3), (0xE0000, 0xE007F),
)


def char_width(ch):
    o = ord(ch)
    if (unicodedata.combining(ch) or o in (0x200B, 0x200C, 0x200D, 0xFE0E, 0xFE0F)
            or 0x1F3FB <= o <= 0x1F3FF or 0xE0020 <= o <= 0xE007F):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in "WF" else 1


def link(text, url):
    """OSC 8 clickable hyperlink; terminals without support just show the text."""
    if not url or NO_COLOR or not sys.stdout.isatty() or not re.match(r"https?://", url):
        return text
    return f"\033]8;;{url}\033\\{text}\033]8;;\033\\"


def vlen(s):
    """Visible width of a string (ANSI-stripped, wide chars count as 2)."""
    return sum(char_width(ch) for ch in ANSI_RE.sub("", s))


def strip_emoji(s):
    return "".join(ch for ch in s if not any(a <= ord(ch) <= b for a, b in _EMOJI_RANGES))


def clean_title(t):
    """Emoji (esp. ZWJ/variation-selector sequences) render at inconsistent widths
    across terminals and break box alignment, so the terminal view drops them.
    JSON/HTML keep the original title. Use --emoji to keep them in the terminal."""
    if KEEP_EMOJI:
        return t
    out = re.sub(r"\s{2,}", " ", strip_emoji(t)).strip()
    return out or t


TYPE_LABELS = {
    "video external file": "video", "video embed": "video embed", "image file": "image",
    "audio file": "audio", "audio embed": "audio embed", "text only": "text",
    "livestream youtube": "livestream", "livestream crowdcast": "livestream",
}


def type_label(t):
    t = t.replace("_", " ")
    return TYPE_LABELS.get(t, t)


def pad(s, width, align="left"):
    gap = max(0, width - vlen(s))
    if align == "right":
        return " " * gap + s
    if align == "center":
        return " " * (gap // 2) + s + " " * (gap - gap // 2)
    return s + " " * gap


def clip(s, width):
    """Truncate plain text to a visible width, adding an ellipsis."""
    if vlen(s) <= width:
        return s
    out, w = "", 0
    for ch in s:
        cw = char_width(ch)
        if w + cw > width - 1:
            break
        out, w = out + ch, w + cw
    return out + "…"


def type_color(t):
    return TYPE_COLORS[sum(map(ord, t)) % len(TYPE_COLORS)]


def log(msg):
    print(paint(msg, "dim", err=True), file=sys.stderr)


def progress(done, total, label="Fetching posts"):
    """In-place progress bar on stderr (silent when stderr is not a terminal)."""
    if not sys.stderr.isatty():
        print(f"  {label}: {done}/{total}", file=sys.stderr)
        return
    width = 28
    frac = min(1.0, done / total) if total else 1.0
    filled = int(width * frac)
    bar = paint("━" * filled, "blue", err=True) + paint("━" * (width - filled), "dim", err=True)
    end = "\n" if done >= total else ""
    print(f"\r  {paint(label, 'text', err=True)} {bar} {paint(f'{done}/{total}', 'cyan', err=True)}\033[K", end=end, file=sys.stderr, flush=True)


def http_get(url, retries=3, notify=log):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    for attempt in range(1, retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code in (429, 503) and attempt < retries:
                wait = 2 ** attempt
                notify(f"  HTTP {e.code}, retrying in {wait}s...")
                time.sleep(wait)
                continue
            raise
        except urllib.error.URLError:
            if attempt < retries:
                time.sleep(2 ** attempt)
                continue
            raise


# --------------------------------------------------------------------------- #
# Campaign resolution
# --------------------------------------------------------------------------- #

CAMPAIGN_PATTERNS = [
    r'"campaign"\s*:\s*\{\s*"data"\s*:\s*\{\s*"id"\s*:\s*"(\d+)"',
    r'patreon\.com/api/campaigns/(\d+)',
    r'"campaign_id"\s*:\s*"?(\d+)"?',
    r'"type"\s*:\s*"campaign"\s*,\s*"id"\s*:\s*"(\d+)"',
    r'"id"\s*:\s*"(\d+)"\s*,\s*"type"\s*:\s*"campaign"',
]


def parse_target(target):
    """Return (campaign_id or None, vanity or None)."""
    target = target.strip()
    if target.isdigit():
        return target, None
    if "patreon.com" in target:
        path = urllib.parse.urlparse(
            target if "://" in target else "https://" + target
        ).path.strip("/")
        parts = path.split("/")
        if parts and parts[0] == "c" and len(parts) > 1:
            return None, parts[1]
        if parts and parts[0] == "user":
            return None, None
        return None, parts[0] if parts and parts[0] else None
    return None, target.lstrip("@/")


def resolve_campaign_id(vanity):
    log(f"Resolving campaign for '{vanity}'...")
    # 1) campaigns lookup by vanity
    try:
        q = urllib.parse.urlencode({"filter[vanity]": vanity, "json-api-version": "1.0"})
        data = json.loads(http_get(f"https://www.patreon.com/api/campaigns?{q}"))
        items = data.get("data") or []
        if items:
            return items[0]["id"]
    except Exception:
        pass
    # 2) scrape creator page
    page = http_get(f"https://www.patreon.com/{urllib.parse.quote(vanity)}")
    for pat in CAMPAIGN_PATTERNS:
        m = re.search(pat, page)
        if m:
            return m.group(1)
    return None


# --------------------------------------------------------------------------- #
# Creator search
# --------------------------------------------------------------------------- #

def parse_creators(payload):
    """Turn a search response into a list of creators, in Patreon's order."""
    items = payload.get("data") or []
    found, seen = [], set()
    for item in items:
        a = item.get("attributes") or {}
        m = re.fullmatch(r"(?:campaign_)?(\d+)", str(item.get("id") or ""))
        if not m or not str(item.get("type") or "").startswith("campaign") or m.group(1) in seen:
            continue
        seen.add(m.group(1))
        url = str(a.get("url") or "")
        vanity = a.get("vanity") or (parse_target(url)[1] if "patreon.com" in url else None)
        if vanity == "user":
            vanity = None
        posts = a.get("post_count")
        found.append({
            "id": m.group(1),
            "vanity": vanity,
            "name": str(a.get("name") or a.get("creator_name") or a.get("full_name")
                        or vanity or f"Campaign {m.group(1)}"),
            "by": str(a.get("creator_name") or ""),
            "about": str(a.get("creation_name") or a.get("summary") or ""),
            "patrons": a.get("patron_count"),
            "posts": a.get("total_posts") if posts is None else posts,
            "nsfw": bool(a.get("is_nsfw")),
            "url": url,
        })
    if items and not found:
        raise ValueError("unrecognised search response")
    return found


def search_creators(query):
    """Creators matching a name. One attempt only, so nothing is logged over the picker."""
    q = urllib.parse.urlencode({"q": query, "json-api-version": "1.0"})
    found = parse_creators(json.loads(http_get(f"{API_SEARCH}?{q}", retries=1)))
    # an exact name goes first, so it can be accepted with a single Enter
    squash = lambda s: re.sub(r"\W+", "", s or "").casefold()
    want = squash(query)
    found.sort(key=lambda c: want not in (squash(c["vanity"]), squash(c["name"])))
    return found


# --------------------------------------------------------------------------- #
# Fetching
# --------------------------------------------------------------------------- #

POST_FIELDS = ",".join(
    [
        "title", "teaser_text", "published_at", "post_type", "url",
        "like_count", "comment_count", "is_paid", "is_public",
        "min_cents_pledged_to_view", "image", "embed", "content_teaser_text",
        "current_user_can_view", "comment_count", "pledge_url",
    ]
)


def build_url(campaign_id, cursor=None, page_size=20):
    params = {
        "include": "campaign,user",
        "fields[post]": POST_FIELDS,
        "fields[user]": "full_name,vanity,url",
        "fields[campaign]": "name,vanity,url,creation_name",
        "filter[campaign_id]": campaign_id,
        "filter[is_draft]": "false",
        "sort": "-published_at",
        "page[count]": str(page_size),
        "json-api-version": "1.0",
    }
    if cursor:
        params["page[cursor]"] = cursor
    return API_POSTS + "?" + urllib.parse.urlencode(params)


def normalize(item):
    a = item.get("attributes", {})
    img = a.get("image") or {}
    embed = a.get("embed") or {}
    cents = a.get("min_cents_pledged_to_view")
    teaser = (a.get("teaser_text") or a.get("content_teaser_text") or "").strip()
    return {
        "id": item.get("id"),
        "title": (a.get("title") or "Untitled").strip(),
        "type": a.get("post_type") or "unknown",
        "published_at": a.get("published_at"),
        "published_local": (
            parse_dt(a.get("published_at")).astimezone().strftime("%Y-%m-%d %H:%M %Z")
            if parse_dt(a.get("published_at")) else None
        ),
        "weekday": (
            parse_dt(a.get("published_at")).astimezone().strftime("%A")
            if parse_dt(a.get("published_at")) else None
        ),
        "url": a.get("url"),
        "likes": a.get("like_count") or 0,
        "comments": a.get("comment_count") or 0,
        "is_public": bool(a.get("is_public")),
        "is_paid": bool(a.get("is_paid")),
        "min_tier_usd": round(cents / 100, 2) if cents else 0,
        "teaser": teaser,
        "thumbnail": img.get("thumb_url") or img.get("large_url") or img.get("url"),
        "embed_provider": embed.get("provider"),
        "embed_url": embed.get("url"),
    }


class PostFeed:
    """A creator's posts, newest first, fetched one page at a time."""

    def __init__(self, campaign_id, limit=None, delay=1.0, enough=None):
        self.campaign_id, self.limit, self.delay = campaign_id, limit, delay
        self.enough = enough  # optional test: do the posts so far already cover the filters?
        self.posts, self.meta = [], {}
        self.cursor, self.ids, self.cursors = None, set(), set()
        self.done = False
        self.exhausted = False  # reached the creator's oldest post

    def next_page(self, **http):
        """Fetch one page and return the posts it added. On error nothing changes,
        so calling again retries the same page."""
        payload = json.loads(http_get(build_url(self.campaign_id, self.cursor), **http))
        for inc in payload.get("included", []):
            if inc.get("type") in ("campaign", "user"):
                self.meta.setdefault(inc["type"], inc.get("attributes", {}))
        data = payload.get("data", [])
        added = []
        for post in map(normalize, data):
            if post["id"] not in self.ids:  # pages can overlap if the feed changes
                self.ids.add(post["id"])
                added.append(post)
        if self.limit:
            added = added[: self.limit - len(self.posts)]
        self.posts += added
        cursor = payload.get("meta", {}).get("pagination", {}).get("cursors", {}).get("next")
        self.exhausted = not data or not cursor or cursor in self.cursors
        self.cursors.add(cursor)
        self.cursor = cursor
        self.done = bool(self.exhausted
                         or (self.limit and len(self.posts) >= self.limit)
                         or (self.enough and self.enough(self.posts)))
        return added


def fetch_all(feed):
    """Fetch the whole feed (up to its limit) before returning, with progress."""
    while not feed.done:
        feed.next_page()
        if feed.limit:
            progress(len(feed.posts), feed.limit)
        elif sys.stderr.isatty():
            print(f"\r  Fetching posts: {len(feed.posts):,}\033[K", end="", file=sys.stderr, flush=True)
        else:
            print(f"  Fetching posts: {len(feed.posts)}", file=sys.stderr)
        if not feed.done:
            time.sleep(feed.delay)
    if feed.posts and (not feed.limit or len(feed.posts) < feed.limit) and sys.stderr.isatty():
        print(file=sys.stderr)
    return feed.posts


class BackgroundLoader:
    """Fetches the rest of a feed on a worker thread. Results arrive on `events`
    as ("posts", list), ("retrying", text), ("error", text) or ("done", exhausted)."""

    def __init__(self, feed):
        self.feed = feed
        self.events = queue.Queue()
        self.stopped = threading.Event()
        self.thread = None

    def start(self):
        """Start loading, or resume after an error."""
        if self.feed.done or (self.thread and self.thread.is_alive()):
            return
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self):
        self.stopped.set()

    def _run(self):
        # nothing here may print: the search screen owns the terminal
        notify = lambda text: self.events.put(("retrying", text.strip()))
        try:
            while not self.feed.done and not self.stopped.wait(self.feed.delay):
                added = self.feed.next_page(retries=4, notify=notify)
                self.events.put(("posts", added))
            if self.feed.done:
                self.events.put(("done", self.feed.exhausted))
        except urllib.error.HTTPError as e:
            self.events.put(("error", f"HTTP {e.code} from Patreon"))
        except ValueError:
            self.events.put(("error", "unexpected reply from Patreon"))
        except Exception as e:  # a worker thread must always report back
            self.events.put(("error", f"network problem: {getattr(e, 'reason', e)}"))


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #

def fmt_date(iso):
    if not iso:
        return "-"
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).strftime("%Y-%m-%d")
    except ValueError:
        return iso[:10]


SPARK = "▁▂▃▄▅▆▇█"


def sparkline(values):
    hi = max(values, default=0)
    if hi == 0:
        return SPARK[0] * len(values)
    return "".join(SPARK[min(7, int(v / hi * 7 + 0.5))] if v else "·" for v in values)


def monthly_counts(posts, months=24):
    counts = {}
    for p in posts:
        if p["published_at"]:
            counts[p["published_at"][:7]] = counts.get(p["published_at"][:7], 0) + 1
    if not counts:
        return [], "", ""
    last = max(counts)
    y, m = int(last[:4]), int(last[5:7])
    keys = []
    for _ in range(months):
        keys.append(f"{y:04d}-{m:02d}")
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    keys.reverse()
    first_real = next((i for i, k in enumerate(keys) if k >= min(counts)), 0)
    keys = keys[first_real:]
    return [counts.get(k, 0) for k in keys], keys[0], keys[-1]


def human(n):
    return f"{n / 1000:.1f}k" if n >= 10_000 else f"{n:,}"


def parse_dt(iso):
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None


def fmt_datetime(iso):
    """Local-time 'YYYY-MM-DD HH:MM' for terminal display."""
    dt = parse_dt(iso)
    return dt.astimezone().strftime("%Y-%m-%d %H:%M") if dt else fmt_date(iso)


def activity_series(posts):
    """Daily bins for short spans (<= 75 days), monthly bins otherwise."""
    dts = [parse_dt(p["published_at"]) for p in posts]
    days = [d.astimezone().date() for d in dts if d]
    if not days:
        return [], "", "", ""
    lo, hi = min(days), max(days)
    span = (hi - lo).days + 1
    if span <= 75:
        c = Counter(days)
        return [c.get(lo + timedelta(days=i), 0) for i in range(span)], lo.isoformat(), hi.isoformat(), "day"
    c = Counter((d.year, d.month) for d in days)
    y, m, series, labels = lo.year, lo.month, [], []
    while (y, m) <= (hi.year, hi.month):
        series.append(c.get((y, m), 0))
        labels.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return series[-36:], labels[-36:][0], labels[-1], "month"


def posting_pattern(posts):
    hours, weekdays = [0] * 24, [0] * 7
    for p in posts:
        d = parse_dt(p["published_at"])
        if d:
            local = d.astimezone()
            hours[local.hour] += 1
            weekdays[local.weekday()] += 1
    return hours, weekdays


SERIES_RULES = [
    re.compile(r"^(.*?)\s+(?:EPS?\.?|EPISODES?)\s*\d", re.I),
    re.compile(r"^(.*?)\s+\d+x\d+\b", re.I),
    re.compile(r"^(.*?)\s+(?:\(\d+x\d+\)\s*)?REACTION\b", re.I),
]


@functools.lru_cache(maxsize=None)  # re-run on every loaded page
def series_name(title, custom=None):
    """Guess the show/series a post belongs to from its title (None if no match)."""
    t = re.sub(r"\s{2,}", " ", strip_emoji(title)).strip()
    for rx in ([custom] if custom else SERIES_RULES):
        m = rx.search(t)
        if m and m.group(1).strip():
            name = re.sub(r"^[^\w\"']+|[^\w\"')]+$", "", m.group(1).strip()).strip("\"'")
            if name:
                return re.sub(r"\s+", " ", name)
    return None


def annotate_series(posts, custom=None):
    """Sets p['series']; one-off matches are folded into 'Other'."""
    display, found = {}, []
    for p in posts:
        n = series_name(p["title"], custom)
        key = n.upper() if n else None
        if key:
            display.setdefault(key, n)
        found.append(key)
    counts = Counter(k for k in found if k)
    for p, key in zip(posts, found):
        p["series"] = display[key] if key and counts[key] >= 2 else "Other"


def series_summary(posts):
    groups = {}
    for p in posts:
        groups.setdefault(p.get("series") or "Other", []).append(p)
    rows = []
    for name, ps in groups.items():
        if name == "Other":
            continue
        ds = sorted(x["published_at"][:10] for x in ps if x["published_at"])
        rows.append({
            "name": name,
            "posts": len(ps),
            "likes": sum(x["likes"] for x in ps),
            "avg_likes": round(sum(x["likes"] for x in ps) / len(ps)),
            "avg_comments": round(sum(x["comments"] for x in ps) / len(ps)),
            "first": ds[0] if ds else None,
            "last": ds[-1] if ds else None,
        })
    rows.sort(key=lambda r: (-r["posts"], -r["avg_likes"]))
    return rows


def snapshot_path(campaign_id):
    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / "patreon_posts" / f"{campaign_id}.json"


def load_snapshot(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def diff_history(prev, posts, partial=False):
    """Compare against the previous snapshot; annotates posts with deltas.
    `partial` means older pages are still to come."""
    if not prev or not isinstance(prev.get("posts"), dict):
        return None
    old = prev["posts"]
    cur_ids = {p["id"] for p in posts}
    dates = [p["published_at"] for p in posts if p["published_at"]]
    cutoff = min(dates) if dates else ""
    d = {"since": prev.get("fetched_at"), "new": [], "removed": [], "likes": 0, "comments": 0}
    # oldest post seen before: anything unseen and older is only newly loaded, not new
    floor = min((o["published_at"] for o in old.values() if o.get("published_at")), default="")
    for p in posts:
        o = old.get(p["id"])
        if o is None:
            date = p["published_at"] or ""
            is_new = not (floor and date and date <= floor)
            p["is_new"], p["likes_delta"], p["comments_delta"] = is_new, 0, 0
            if is_new:
                d["new"].append(p["id"])
            continue
        dl, dc = p["likes"] - o.get("likes", 0), p["comments"] - o.get("comments", 0)
        p["is_new"], p["likes_delta"], p["comments_delta"] = False, dl, dc
        d["likes"] += dl
        d["comments"] += dc
    for pid, o in old.items():
        # only call a post "removed" if it falls inside the window we just fetched
        date = o.get("published_at") or ""
        # mid-load, a post sharing the oldest timestamp may be on the next page
        if pid not in cur_ids and (date > cutoff if partial else date >= cutoff):
            d["removed"].append({"id": pid, "title": o.get("title")})
    return d


def save_snapshot(path, posts, prev, history):
    merged = dict((prev or {}).get("posts", {}))
    for r in (history or {}).get("removed", []):
        merged.pop(r["id"], None)
    for p in posts:
        merged[p["id"]] = {
            "likes": p["likes"], "comments": p["comments"],
            "title": p["title"], "published_at": p["published_at"],
        }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        "posts": merged}),
            encoding="utf-8",
        )
        tmp.replace(path)
    except OSError as e:
        log(f"warning: could not save history snapshot: {e}")


def history_brief(h):
    if not h:
        return None
    return {"since": h["since"], "new": len(h["new"]), "removed": len(h["removed"]),
            "likes": h["likes"], "comments": h["comments"]}


def print_terminal(posts, name, rows=None, history=None):
    cols = max(72, min(shutil.get_terminal_size((100, 24)).columns, 120))
    inner = cols - 2
    d = lambda s: paint(s, "dim")

    def row(content="", align="left"):
        print(d("│") + " " + pad(content, inner - 2, align) + " " + d("│"))

    def rule(left, mid, right, label=""):
        if label:
            seg = f"{mid} {label} "
            print(d(left + mid) + paint(f" {label} ", "blue", bold=True) + d(mid * (inner - vlen(seg)) + right))
        else:
            print(d(left + mid * inner + right))

    likes = sum(p["likes"] for p in posts)
    comments = sum(p["comments"] for p in posts)
    public = sum(p["is_public"] for p in posts)
    dates = sorted(p["published_at"][:10] for p in posts if p["published_at"])

    print()
    rule("╭", "─", "╮")
    row(paint("◆ " + name, "blue", bold=True) + paint("  ·  Patreon posts", "dim"))
    if dates:
        row(paint(f"{dates[0]}  →  {dates[-1]}", "dim"))
    rule("├", "─", "┤")

    stats = [
        (human(len(posts)), "posts", "cyan"),
        (human(likes), "likes", "red"),
        (human(comments), "comments", "yellow"),
        (str(public), "public", "green"),
        (str(len(posts) - public), "patrons-only", "orange"),
    ]
    cell = (inner - 2) // len(stats)
    row("".join(pad(paint(v, c, bold=True) + " " + paint(l, "dim"), cell) for v, l, c in stats))

    if history:
        rule("├", "─", "┤", f"Since last run ({rel_time(history['since']) or 'earlier'})")
        bits = [
            paint(f"+{len(history['new'])} new", "green", bold=True),
            paint(f"♥ {history['likes']:+,}", "red", bold=True) + paint(" on existing", "dim"),
            paint(f"✎ {history['comments']:+,}", "yellow", bold=True),
        ]
        if history["removed"]:
            bits.append(paint(f"{len(history['removed'])} removed", "orange"))
        row("   ".join(bits))
        gainers = sorted((p for p in posts if p.get("likes_delta", 0) > 0),
                         key=lambda p: p["likes_delta"], reverse=True)[:3]
        for p in gainers:
            row(paint(pad(f"+{p['likes_delta']}", 6), "green") + paint("♥  ", "red")
                + clip(clean_title(p["title"]), inner - 14))

    series, k0, k1, unit = activity_series(posts)
    if len(series) > 1:
        rule("├", "─", "┤", f"Activity (posts/{unit})")
        row(paint(sparkline(series), "teal") + "  " + paint(f"{k0} → {k1}  peak {max(series)}/{unit}", "dim"))
    hours, weekdays = posting_pattern(posts)
    if sum(hours) > 1:
        rule("├", "─", "┤", "Posting pattern (local time)")
        peak_h = max(range(24), key=lambda h: hours[h])
        row(paint("hour  ", "dim") + paint(sparkline(hours), "purple")
            + paint(f"  00h → 23h   busiest {peak_h:02d}:00", "dim"))
        names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        hi_d = max(range(7), key=lambda i: weekdays[i])
        row(paint("day   ", "dim") + "  ".join(
            paint(n, "yellow" if i == hi_d else "dim") + " " + paint(sparkline(weekdays)[i], "purple")
            for i, n in enumerate(names)))

    top = sorted(posts, key=lambda p: p["likes"], reverse=True)[:5]
    if top and top[0]["likes"]:
        rule("├", "─", "┤", "Top by likes")
        bw = 18
        tw = inner - 2 - bw - 10
        for p in top:
            n = round(bw * p["likes"] / top[0]["likes"]) or 1
            bar = paint("█" * n, "red") + paint("░" * (bw - n), "dim")
            row(f"{bar} {paint(pad(str(p['likes']), 6, 'right'), 'red', bold=True)}  " + clip(clean_title(p["title"]), tw))

    srows = series_summary(posts)
    if len(srows) >= 2:
        rule("├", "─", "┤", "Series")
        top_n = max(r["posts"] for r in srows)
        for r in srows[:8]:
            n = max(1, round(10 * r["posts"] / top_n))
            bar = paint("█" * n, "cyan") + paint("░" * (10 - n), "dim")
            tail = (paint(f"{r['posts']:>3}", "text", bold=True) + paint(" posts  avg ", "dim")
                    + paint(f"♥ {r['avg_likes']:>4}", "red") + "  "
                    + paint(f"✎ {r['avg_comments']:>3}", "yellow")
                    + paint(f"  last {r['last'] or '-'}", "dim"))
            nw = inner - 2 - 11 - vlen(tail) - 2
            row(bar + " " + pad(clip(r["name"], nw), nw) + "  " + tail)
        others = sum(1 for p in posts if (p.get("series") or "Other") == "Other")
        if others or len(srows) > 8:
            extra = f", {len(srows) - 8} more series" if len(srows) > 8 else ""
            row(paint(f"… {others} ungrouped posts{extra}", "dim"))

    rule("├", "─", "┤", f"All posts ({len(posts)})")
    wd, wl, wc, wa = 16, 6, 5, 9
    wt = max(6, min(14, max(len(type_label(p['type'])) for p in posts)))
    wtitle = inner - 2 - (wd + wt + wl + wc + wa + 10)
    hdr = "  ".join([
        pad("POSTED (local)", wd), pad("TYPE", wt), pad("TITLE", wtitle),
        pad("♥", wl, "right"), pad("✎", wc, "right"), pad("ACCESS", wa),
    ])
    row(paint(hdr, "dim", bold=True))
    shown = posts[:rows] if rows else posts
    for p in shown:
        if p["is_public"]:
            access = paint("● public", "green")
        else:
            tier = f"${p['min_tier_usd']:g}+" if p["min_tier_usd"] else "patrons"
            access = paint("◆ " + tier, "orange")
        ptype = type_label(p["type"])
        cells = [
            paint(pad(fmt_datetime(p["published_at"]), wd), "cyan"),
            paint(pad(clip(ptype, wt), wt), type_color(p["type"])),
            pad(link(clip(clean_title(p["title"]), wtitle), p.get("url")), wtitle),
            paint(pad(str(p["likes"]), wl, "right"), "red"),
            paint(pad(str(p["comments"]), wc, "right"), "yellow"),
            pad(access, wa),
        ]
        row("  ".join(cells))
    if rows and len(posts) > rows:
        row(paint(f"… {len(posts) - rows} more (use --top to show more rows)", "dim"))
    rule("╰", "─", "╯")
    print()


HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__ - Patreon Posts</title>
<style>
:root{
  --bg:#1a1b26;--surface:#1f2335;--card:#24283b;--border:#2f3549;
  --text:#c0caf5;--muted:#7982a9;--blue:#7aa2f7;--cyan:#7dcfff;
  --green:#9ece6a;--orange:#ff9e64;--purple:#bb9af7;--red:#f7768e;
}
*{box-sizing:border-box;margin:0}
body{background:var(--bg);color:var(--text);
  font:15px/1.5 Inter,system-ui,-apple-system,"Segoe UI",sans-serif;min-height:100vh}
header{padding:48px 24px 24px;max-width:1200px;margin:auto}
h1{font-size:2rem;letter-spacing:-.02em}
.sub{color:var(--muted);margin-top:4px}
.stats{display:flex;gap:12px;flex-wrap:wrap;margin-top:24px}
.stat{background:var(--surface);border:1px solid var(--border);border-radius:12px;
  padding:12px 18px;min-width:120px}
.stat b{display:block;font-size:1.4rem;color:var(--blue)}
.stat span{color:var(--muted);font-size:.8rem;text-transform:uppercase;letter-spacing:.06em}
.hist{color:var(--green);margin-top:10px;font-size:.9rem}
.panels{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:14px;margin-top:20px}
.panel{background:var(--surface);border:1px solid var(--border);border-radius:14px;padding:14px 16px}
.panel h2{font-size:.72rem;color:var(--muted);text-transform:uppercase;letter-spacing:.07em;font-weight:600;margin-bottom:10px}
.panel svg{width:100%;height:auto;display:block}
.heat{display:grid;grid-template-columns:30px repeat(24,1fr);gap:2px;align-items:center}
.hc{aspect-ratio:1;border-radius:3px;background:var(--bg)}
.hl,.hh{font-size:.62rem;color:var(--muted)}
.chips{display:flex;gap:8px;flex-wrap:wrap;margin-top:16px}
.chip{background:var(--surface);color:var(--text);border:1px solid var(--border);border-radius:99px;padding:5px 12px;font:inherit;font-size:.8rem;cursor:pointer}
.chip b{color:var(--blue);margin-left:6px}
.chip:hover,.chip.on{border-color:var(--blue)}
.new{background:var(--green);color:var(--bg);border-radius:6px;padding:0 6px;font-size:.65rem;font-weight:700}
.gain{color:var(--green)}
.controls{max-width:1200px;margin:0 auto;padding:0 24px 24px;display:flex;gap:10px;flex-wrap:wrap;
  position:sticky;top:0;background:linear-gradient(var(--bg) 80%,transparent);padding-top:12px;z-index:5}
input,select{background:var(--surface);color:var(--text);border:1px solid var(--border);
  border-radius:10px;padding:10px 14px;font:inherit;outline:none}
input{flex:1;min-width:220px}
input:focus,select:focus{border-color:var(--blue)}
main{max-width:1200px;margin:auto;padding:0 24px 64px;
  display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:18px}
.card{background:var(--card);border:1px solid var(--border);border-radius:16px;overflow:hidden;
  display:flex;flex-direction:column;transition:transform .15s,border-color .15s;
  text-decoration:none;color:inherit}
.card:hover{transform:translateY(-3px);border-color:var(--blue)}
.thumb{aspect-ratio:16/9;background:var(--surface) center/cover no-repeat;position:relative}
.thumb.empty{display:grid;place-items:center;color:var(--border);font-size:2.4rem}
.badge{position:absolute;top:10px;left:10px;font-size:.7rem;font-weight:600;padding:3px 9px;
  border-radius:99px;background:rgba(26,27,38,.85);backdrop-filter:blur(6px);
  text-transform:uppercase;letter-spacing:.05em}
.badge.public{color:var(--green)}.badge.locked{color:var(--orange)}
.body{padding:16px;display:flex;flex-direction:column;gap:8px;flex:1}
.meta{display:flex;justify-content:space-between;font-size:.78rem;color:var(--muted)}
.type{color:var(--purple);text-transform:capitalize}
.card h3{font-size:1.02rem;line-height:1.35}
.teaser{color:var(--muted);font-size:.86rem;display:-webkit-box;-webkit-line-clamp:3;
  -webkit-box-orient:vertical;overflow:hidden}
.foot{margin-top:auto;display:flex;gap:14px;font-size:.82rem;color:var(--muted);padding-top:6px}
.foot .l{color:var(--red)}
.empty-state{grid-column:1/-1;text-align:center;color:var(--muted);padding:64px 0}
</style>
</head>
<body>
<header>
  <h1>__TITLE__</h1>
  <p class="sub">__SUB__</p>
  <div class="stats" id="stats"></div>
  <p class="hist" id="hist"></p>
  <div class="panels">
    <div class="panel"><h2>Posting activity</h2><div id="chart"></div></div>
    <div class="panel"><h2>When they post (your local time)</h2><div id="heat" class="heat"></div></div>
  </div>
  <div class="chips" id="chips"></div>
</header>
<div class="controls">
  <input id="q" type="search" placeholder="Search titles and teasers...">
  <select id="type"><option value="">All types</option></select>
  <select id="series"><option value="">All series</option></select>
  <select id="access">
    <option value="">All access</option><option value="public">Public</option><option value="locked">Patrons only</option>
  </select>
  <select id="sort">
    <option value="date">Newest</option><option value="likes">Most liked</option>
    <option value="comments">Most comments</option>
    <option value="likes_delta" id="gainopt">Biggest gain since last run</option>
  </select>
</div>
<main id="grid"></main>
<script>
const POSTS = __DATA__;
const META = __META__;
const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const safeUrl = u => /^https?:\\/\\//.test(u || "") ? u : "#";
const fmt = d => d ? new Date(d).toLocaleString(undefined,{year:"numeric",month:"short",day:"numeric",hour:"numeric",minute:"2-digit"}) : "-";

const types = [...new Set(POSTS.map(p => p.type))].sort();
types.forEach(t => $("type").insertAdjacentHTML("beforeend", `<option>${esc(t)}</option>`));

const sum = k => POSTS.reduce((a,p) => a + (p[k]||0), 0);
const pub = POSTS.filter(p => p.is_public).length;
$("stats").innerHTML = [
  [POSTS.length, "Posts"], [sum("likes").toLocaleString(), "Likes"],
  [sum("comments").toLocaleString(), "Comments"], [pub, "Public"],
  [POSTS.length - pub, "Patrons only"]
].map(([n,l]) => `<div class="stat"><b>${n}</b><span>${l}</span></div>`).join("");

const seriesCount = {};
POSTS.forEach(p => { const k = p.series || "Other"; seriesCount[k] = (seriesCount[k] || 0) + 1; });
const seriesNames = Object.keys(seriesCount).sort((a, b) => seriesCount[b] - seriesCount[a]);
seriesNames.forEach(k => $("series").insertAdjacentHTML("beforeend", `<option value="${esc(k)}">${esc(k)} (${seriesCount[k]})</option>`));
$("chips").innerHTML = seriesNames.filter(k => k !== "Other").slice(0, 8)
  .map(k => `<button class="chip" data-s="${esc(k)}">${esc(k)}<b>${seriesCount[k]}</b></button>`).join("");
if (seriesNames.length < 2) $("series").hidden = true;

if (META.history) {
  const h = META.history;
  $("hist").textContent = `Since last run: ${h.new} new post${h.new === 1 ? "" : "s"} \u00b7 +${h.likes} likes \u00b7 +${h.comments} comments on existing posts` + (h.removed ? ` \u00b7 ${h.removed} removed` : "");
} else {
  $("hist").hidden = true;
  const g = $("gainopt"); if (g) g.remove();
}

function buildChart() {
  const ds = POSTS.map(p => p.published_at ? new Date(p.published_at) : null).filter(Boolean);
  if (!ds.length) { $("chart").textContent = "No dates available"; return; }
  const z = n => String(n).padStart(2, "0");
  const dayKey = d => d.getFullYear() + "-" + z(d.getMonth() + 1) + "-" + z(d.getDate());
  const monKey = d => d.getFullYear() + "-" + z(d.getMonth() + 1);
  const lo = new Date(Math.min(...ds)), hi = new Date(Math.max(...ds));
  const day0 = d => new Date(d.getFullYear(), d.getMonth(), d.getDate());
  const span = Math.round((day0(hi) - day0(lo)) / 864e5) + 1;
  const daily = span <= 75, keyOf = daily ? dayKey : monKey, keys = [];
  if (daily) {
    const d = day0(lo);
    for (let i = 0; i < span; i++) { keys.push(dayKey(d)); d.setDate(d.getDate() + 1); }
  } else {
    const d = new Date(lo.getFullYear(), lo.getMonth(), 1);
    while (d <= hi) { keys.push(monKey(d)); d.setMonth(d.getMonth() + 1); }
  }
  const counts = Object.fromEntries(keys.map(k => [k, 0]));
  ds.forEach(d => { counts[keyOf(d)]++; });
  const vals = keys.map(k => counts[k]), unit = daily ? "day" : "month";
  const W = 560, H = 150, bottom = 22, top = 8, n = vals.length, bw = W / n, mx = Math.max(...vals, 1);
  const bars = vals.map((c, i) => {
    const h = (H - bottom - top) * c / mx;
    return `<rect x="${(i * bw + 1).toFixed(1)}" y="${(H - bottom - h).toFixed(1)}" width="${Math.max(bw - 2, 1).toFixed(1)}" height="${Math.max(h, c ? 2 : 0).toFixed(1)}" rx="2" fill="var(--blue)"><title>${keys[i]}: ${c} post${c === 1 ? "" : "s"}</title></rect>`;
  }).join("");
  $("chart").innerHTML = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Posts per ${unit}">${bars}`
    + `<text x="0" y="${H - 6}" fill="var(--muted)" font-size="11">${keys[0]}</text>`
    + `<text x="${W}" y="${H - 6}" fill="var(--muted)" font-size="11" text-anchor="end">${keys[n - 1]}</text>`
    + `<text x="${W}" y="12" fill="var(--muted)" font-size="11" text-anchor="end">peak ${mx}/${unit}</text></svg>`;
}

function buildHeat() {
  const g = Array.from({length: 7}, () => Array(24).fill(0));
  POSTS.forEach(p => { if (p.published_at) { const d = new Date(p.published_at); g[d.getDay()][d.getHours()]++; } });
  const mx = Math.max(...g.flat(), 1), names = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
  let out = "<div></div>" + Array.from({length: 24}, (_, h) => `<div class="hh">${h % 6 === 0 ? h : ""}</div>`).join("");
  [1, 2, 3, 4, 5, 6, 0].forEach(d => {
    out += `<div class="hl">${names[d]}</div>`;
    for (let h = 0; h < 24; h++) {
      const c = g[d][h];
      const bg = c ? `color-mix(in srgb, var(--purple) ${Math.round(20 + 80 * c / mx)}%, var(--bg))` : "var(--bg)";
      out += `<div class="hc" style="background:${bg}" title="${names[d]} ${z2(h)}:00 - ${c} post${c === 1 ? "" : "s"}"></div>`;
    }
  });
  $("heat").innerHTML = out;
}
const z2 = n => String(n).padStart(2, "0");
buildChart();
buildHeat();

function render() {
  const q = $("q").value.toLowerCase(), t = $("type").value, a = $("access").value, s = $("sort").value, sv = $("series").value;
  let list = POSTS.filter(p =>
    (!q || (p.title + " " + p.teaser).toLowerCase().includes(q)) &&
    (!t || p.type === t) && (!sv || (p.series || "Other") === sv) &&
    (!a || (a === "public") === p.is_public));
  list.sort((x,y) => s === "date"
    ? new Date(y.published_at||0) - new Date(x.published_at||0)
    : (y[s]||0) - (x[s]||0));
  $("grid").innerHTML = list.length ? list.map(p => {
    const tier = p.min_tier_usd ? `$${p.min_tier_usd}+` : "Patrons";
    const badge = p.is_public ? `<span class="badge public">Public</span>` : `<span class="badge locked">${esc(tier)}</span>`;
    const thumb = p.thumbnail
      ? `<div class="thumb" style="background-image:url('${esc(p.thumbnail)}')">${badge}</div>`
      : `<div class="thumb empty">&#9638;${badge}</div>`;
    return `<a class="card" href="${esc(safeUrl(p.url))}" target="_blank" rel="noopener noreferrer">
      ${thumb}
      <div class="body">
        <div class="meta"><span class="type">${p.is_new ? '<span class="new">NEW</span> ' : ""}${esc(p.type.replace(/_/g," "))}</span><span>${fmt(p.published_at)}</span></div>
        <h3>${esc(p.title)}</h3>
        ${p.teaser ? `<p class="teaser">${esc(p.teaser)}</p>` : ""}
        <div class="foot"><span class="l">&#9829; ${p.likes}${p.likes_delta > 0 ? ` <span class="gain">+${p.likes_delta}</span>` : ""}</span><span>&#128172; ${p.comments}${p.comments_delta > 0 ? ` <span class="gain">+${p.comments_delta}</span>` : ""}</span></div>
      </div></a>`;
  }).join("") : `<div class="empty-state">No posts match your filters.</div>`;
}
const FIELDS = ["q", "type", "access", "sort", "series"];
const KEY = "pp_state_" + (META.campaign_id || "default");
try {
  const saved = JSON.parse(localStorage.getItem(KEY) || "{}");
  FIELDS.forEach(id => {
    const el = $(id), v = saved[id];
    if (v === undefined) return;
    if (el.tagName === "SELECT" && ![...el.options].some(o => o.value === v)) return;
    el.value = v;
  });
} catch (e) {}
function saveState() {
  try { const o = {}; FIELDS.forEach(id => { o[id] = $(id).value; }); localStorage.setItem(KEY, JSON.stringify(o)); } catch (e) {}
}
function syncChips() { document.querySelectorAll(".chip").forEach(c => c.classList.toggle("on", c.dataset.s === $("series").value)); }
FIELDS.forEach(id => $(id).addEventListener("input", () => { saveState(); syncChips(); render(); }));
$("chips").addEventListener("click", e => {
  const b = e.target.closest(".chip");
  if (!b) return;
  $("series").value = $("series").value === b.dataset.s ? "" : b.dataset.s;
  saveState(); syncChips(); render();
});
syncChips();
render();
</script>
</body>
</html>
"""


def write_html(posts, name, sub, path, meta=None):
    def js(obj):
        return json.dumps(obj, ensure_ascii=False).replace("</", "<\\/")
    vals = {
        "TITLE": html.escape(name),
        "SUB": html.escape(sub),
        "DATA": js(posts),
        "META": js(meta or {}),
    }
    # single pass, so placeholder-looking text inside titles is never re-substituted
    out = re.sub(r"__(TITLE|SUB|DATA|META)__", lambda m: vals[m.group(1)], HTML_TEMPLATE)
    Path(path).write_text(out, encoding="utf-8")


# --------------------------------------------------------------------------- #

# --------------------------------------------------------------------------- #
# Single post lookup
# --------------------------------------------------------------------------- #

POST_URL_RE = re.compile(r"patreon\.com/(?:[^/?#]+/)*posts/(?:[^/?#]*-)?(\d+)", re.I)


def parse_post_id(target):
    m = POST_URL_RE.search(target)
    return m.group(1) if m else None


def fetch_post(post_id):
    """Fetch one post. Tries a rich request first, then falls back to simpler ones."""
    attempts = [
        {
            "include": "campaign,user,user_defined_tags,attachments_media",
            "fields[post]": POST_FIELDS + ",edited_at,created_at",
            "fields[user_defined_tag]": "value",
            "fields[media]": "file_name,size_bytes,mimetype",
        },
        {"include": "campaign,user", "fields[post]": POST_FIELDS + ",edited_at,created_at"},
        {"include": "campaign,user", "fields[post]": POST_FIELDS},
    ]
    last_err = None
    for extra in attempts:
        params = {
            "fields[user]": "full_name,vanity,url",
            "fields[campaign]": "name,vanity,url",
            "json-api-version": "1.0",
            **extra,
        }
        url = f"{API_POSTS}/{post_id}?" + urllib.parse.urlencode(params)
        try:
            return json.loads(http_get(url))
        except urllib.error.HTTPError as e:
            if e.code in (400, 422):
                last_err = e
                continue
            raise
    raise last_err


def parse_post_detail(payload):
    item = payload["data"]
    a = item.get("attributes", {})
    post = normalize(item)
    inc = payload.get("included", [])
    post["created_at"] = a.get("created_at")
    post["edited_at"] = a.get("edited_at")
    post["can_view"] = a.get("current_user_can_view")
    post["pledge_url"] = a.get("pledge_url")
    users = [i for i in inc if i.get("type") == "user"]
    camps = [i for i in inc if i.get("type") == "campaign"]
    post["creator"] = users[0]["attributes"].get("full_name") if users else None
    post["campaign"] = camps[0]["attributes"].get("name") if camps else None
    post["campaign_url"] = camps[0]["attributes"].get("url") if camps else None
    post["tags"] = [
        i["attributes"].get("value") for i in inc if i.get("type") == "user_defined_tag"
    ]
    post["attachments"] = [
        {
            "name": i["attributes"].get("file_name"),
            "type": i["attributes"].get("mimetype"),
            "size_bytes": i["attributes"].get("size_bytes"),
        }
        for i in inc
        if i.get("type") == "media"
    ]
    dt = parse_dt(a.get("published_at"))
    post["published_local"] = dt.astimezone().strftime("%Y-%m-%d %H:%M:%S %Z") if dt else None
    post["weekday"] = dt.astimezone().strftime("%A") if dt else None
    return post


def rel_time(iso):
    dt = parse_dt(iso)
    if not dt:
        return ""
    secs = int((datetime.now(timezone.utc) - dt).total_seconds())
    if secs < 0:
        return "in the future"
    for unit, n in (("year", 31536000), ("month", 2592000), ("day", 86400), ("hour", 3600), ("minute", 60)):
        if secs >= n:
            v = secs // n
            return f"{v} {unit}{'s' if v != 1 else ''} ago"
    return "just now"


def human_size(n):
    if not n:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def print_post(post):
    cols = max(72, min(shutil.get_terminal_size((100, 24)).columns, 110))
    inner = cols - 2
    d = lambda s: paint(s, "dim")
    kw = 12

    def row(content=""):
        print(d("│") + " " + pad(content, inner - 2) + " " + d("│"))

    def rule(left, right, label=""):
        if label:
            print(d(left + "─") + paint(f" {label} ", "blue", bold=True) + d("─" * (inner - vlen(label) - 3) + right))
        else:
            print(d(left + "─" * inner + right))

    def kv(key, value, color="text", href=False):
        if value in (None, "", []):
            return
        lines = textwrap.wrap(str(value), inner - 2 - kw - 2, break_on_hyphens=not href) or [""]
        url = str(value) if href else None
        row(paint(pad(key, kw), "dim") + "  " + paint(link(lines[0], url), color))
        for extra in lines[1:]:
            row(" " * kw + "  " + paint(link(extra, url), color))

    if post["is_public"]:
        access = paint("● public", "green", bold=True)
    else:
        tier = f"${post['min_tier_usd']:g}+" if post["min_tier_usd"] else "patrons only"
        access = paint("◆ " + tier, "orange", bold=True)

    print()
    rule("╭", "╮")
    for ln in textwrap.wrap(clean_title(post["title"]), inner - 4) or [""]:
        row(paint(ln, "blue", bold=True))
    byline = " · ".join(x for x in (post.get("creator"), post.get("campaign")) if x)
    if byline:
        row(paint(byline, "dim"))
    rule("├", "┤", "Overview")
    kv("Post ID", post["id"], "cyan")
    kv("Type", type_label(post["type"]), type_color(post["type"]))
    row(paint(pad("Access", kw), "dim") + "  " + access)
    kv("Posted", " ".join(x for x in (
        post.get("weekday") and f"{post['weekday']},", post.get("published_local")) if x)
       + (f"  ({rel_time(post['published_at'])})" if post["published_at"] else ""), "cyan")
    if post.get("edited_at") and post["edited_at"] != post["published_at"]:
        kv("Edited", f"{fmt_datetime(post['edited_at'])}  ({rel_time(post['edited_at'])})", "yellow")
    rule("├", "┤", "Engagement")
    row(
        paint(f"♥ {post['likes']:,}", "red", bold=True) + paint(" likes", "dim") + "     "
        + paint(f"✎ {post['comments']:,}", "yellow", bold=True) + paint(" comments", "dim")
    )
    if post.get("teaser"):
        rule("├", "┤", "Teaser")
        for ln in textwrap.wrap(post["teaser"], inner - 2)[:6]:
            row(ln)
    extras = [
        ("Tags", ", ".join(post.get("tags") or [])),
        ("Embed", " · ".join(x for x in (post.get("embed_provider"), post.get("embed_url")) if x)),
    ]
    if post.get("attachments"):
        extras.append(("Attachments", "; ".join(
            f"{x['name']} ({human_size(x['size_bytes'])})".replace(" ()", "")
            for x in post["attachments"] if x.get("name"))))
    if any(v for _, v in extras):
        rule("├", "┤", "Details")
        for k, v in extras:
            kv(k, v)
    rule("├", "┤", "Links")
    kv("Post", post.get("url"), "cyan", href=True)
    kv("Creator page", post.get("campaign_url"), "cyan", href=True)
    rule("╰", "╯")
    print()


def run_posts(post_ids, args):
    posts, seen = [], set()
    for pid in post_ids:
        if pid in seen:
            continue
        seen.add(pid)
        if posts:
            time.sleep(args.delay)
        try:
            posts.append(parse_post_detail(fetch_post(pid)))
        except urllib.error.HTTPError as e:
            msg = "not found (or not publicly visible)" if e.code == 404 else f"HTTP {e.code} ({e.reason})"
            log(f"warning: post {pid}: {msg}")
        except urllib.error.URLError as e:
            log(f"warning: post {pid}: network problem: {e.reason}")
    if not posts:
        sys.exit("error: no posts could be fetched.")
    for post in posts:
        print_post(post)
    if len(posts) > 1:
        print_terminal(posts, "Selected posts")
    if args.json is not None:
        payload = posts[0] if len(posts) == 1 else posts
        default_name = f"post_{posts[0]['id']}.json" if len(posts) == 1 else "posts.json"
        json_path = args.json or default_name
        Path(json_path).write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        log(f"Saved JSON -> {json_path}")
    if args.open:
        for post in posts[:5]:
            if post.get("url"):
                webbrowser.open(post["url"])


def filter_posts(posts, args):
    out = posts
    if args.search:
        q = args.search.lower()
        out = [p for p in out if q in (p["title"] + " " + p["teaser"]).lower()]
    if args.type:
        out = [p for p in out if args.type.lower() in p["type"].replace("_", " ").lower()]
    if args.series:
        q = args.series.lower()
        out = [p for p in out if q in (p.get("series") or "").lower()]
    if args.since:
        out = [p for p in out if (p["published_at"] or "")[:10] >= args.since]
    if args.latest and args.latest > 0:
        # keep only the N most recent posts; the chosen --sort then orders them
        out = sorted(out, key=lambda p: p["published_at"] or "", reverse=True)[: args.latest]
    if args.sort == "likes":
        out = sorted(out, key=lambda p: p["likes"], reverse=True)
    elif args.sort == "comments":
        out = sorted(out, key=lambda p: p["comments"], reverse=True)
    elif args.sort == "gain":
        out = sorted(out, key=lambda p: p.get("likes_delta", 0), reverse=True)
    return out


# --------------------------------------------------------------------------- #
# Interactive screens: creator list and post search (termios + ANSI, stdlib only)
# --------------------------------------------------------------------------- #

SORT_KEYS = {
    "date": lambda p: p["published_at"] or "",
    "likes": lambda p: p["likes"],
    "comments": lambda p: p["comments"],
    "gain": lambda p: p.get("likes_delta", 0),
}
SELECT_BG = "\033[48;2;40;52;87m"

ESC_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|O[ -~]|[^\[O\x1b])")
ESC_KEYS = {
    "\x1b[A": "up", "\x1bOA": "up", "\x1b[B": "down", "\x1bOB": "down",
    "\x1b[C": "right", "\x1bOC": "right", "\x1b[D": "left", "\x1bOD": "left",
    "\x1b[5~": "pgup", "\x1b[6~": "pgdn", "\x1b[Z": "backtab",
    "\x1b[H": "home", "\x1bOH": "home", "\x1b[1~": "home", "\x1b[7~": "home",
    "\x1b[F": "end", "\x1bOF": "end", "\x1b[4~": "end", "\x1b[8~": "end",
}
CTRL_KEYS = {
    "\r": "enter", "\n": "enter", "\t": "tab", "\x7f": "backspace", "\x08": "backspace",
    "\x10": "up", "\x0e": "down", "\x15": "clear", "\x17": "delword", "\x0f": "open",
    "\x12": "retry",
}


def parse_keys(buf):
    """Split terminal input into key names / single characters.
    Returns (keys, rest), where rest is a not-yet-complete escape sequence."""
    keys, i = [], 0
    while i < len(buf):
        ch = buf[i]
        if ch == "\x1b":
            if buf[i + 1:i + 2] == "\x1b":
                keys.append("esc")
                i += 1
                continue
            m = ESC_RE.match(buf, i)
            if not m:
                return keys, buf[i:]
            if m.group() in ESC_KEYS:
                keys.append(ESC_KEYS[m.group()])
            i = m.end()
            continue
        if ch in CTRL_KEYS:
            keys.append(CTRL_KEYS[ch])
        elif ch.isprintable():
            keys.append(ch)
        i += 1
    return keys, ""


def one_line(text):
    """Drop control characters and collapse whitespace, so remote text can't move the cursor."""
    keep = "‍" if KEEP_EMOJI else ""
    return " ".join("".join(c if c.isprintable() or c in keep else " " for c in text).split())


def wrap_cells(text, width):
    """Word-wrap plain text by visible width (handles wide characters and long words)."""
    lines, cur = [], ""
    for word in text.split():
        trial = f"{cur} {word}" if cur else word
        if vlen(trial) <= width:
            cur = trial
            continue
        if cur:
            lines.append(cur)
        cur = ""
        for ch in word:
            if cur and vlen(cur + ch) > width:
                lines.append(cur)
                cur = ""
            cur += ch
    if cur:
        lines.append(cur)
    return lines


def highlight(text, rx, color="text", bold=False):
    """Paint text, with search matches picked out."""
    if not rx:
        return paint(text, color, bold)
    out, last = [], 0
    for m in rx.finditer(text):
        if m.start() > last:
            out.append(paint(text[last:m.start()], color, bold))
        out.append(paint(m.group(), "yellow", bold=True))
        last = m.end()
    if last < len(text):
        out.append(paint(text[last:], color, bold))
    return "".join(out)


def access_label(p):
    if p["is_public"]:
        return "● public", "green"
    return "◆ " + (f"${p['min_tier_usd']:g}+" if p["min_tier_usd"] else "patrons"), "orange"


def open_in_browser(url):
    """Open a post without letting the launcher draw over the screen. Returns a status message."""
    if not url or not re.match(r"https?://", url):
        return "This post has no web link."
    if (sys.platform.startswith(("linux", "freebsd"))
            and not any(os.environ.get(k) for k in ("DISPLAY", "WAYLAND_DISPLAY", "BROWSER"))):
        # a text-mode browser would take over the terminal
        return "No graphical display. Press Enter on the post to see its link."
    sys.stdout.flush()
    saved = os.dup(1), os.dup(2)
    try:
        with open(os.devnull, "wb") as null:
            os.dup2(null.fileno(), 1)
            os.dup2(null.fileno(), 2)
            ok = webbrowser.open(url)
    except (OSError, webbrowser.Error):
        ok = False
    finally:
        for fd, old in zip((1, 2), saved):
            os.dup2(old, fd)
            os.close(old)
    return "Opened in your browser." if ok else "Could not open a browser."


def edit_query(query, key):
    """The query after a text-editing key, or None if the key doesn't edit text."""
    if len(key) == 1:
        return query + key
    if key == "backspace":
        return query[:-1]
    if key == "clear":
        return ""
    if key == "delword":
        return re.sub(r"\S+\s*$", "", query)
    return None


def prompt_line(query, placeholder, status, width):
    """The search box. Returns (line, 1-based cursor column)."""
    space = width - 3 - vlen(status) - 2
    typed = query
    while typed and vlen(typed) > space:  # long query: keep the end visible
        typed = typed[1:]
    field = (paint(typed, "text", bold=True) if query
             else paint(clip(placeholder, space), "muted"))
    line = " " + paint("❯ ", "blue", bold=True) + pad(field, space + 2) + paint(status, "cyan")
    return line, 4 + vlen(typed)


def list_row(line, width, selected):
    """Add the selection marker (and background, when colour is on) to a table row."""
    if not selected:
        return "  " + line
    line = paint("▌ ", "blue", bold=True) + line
    if "\033[" in line:
        line = SELECT_BG + pad(line, width).replace("\033[0m", "\033[0m" + SELECT_BG) + "\033[0m"
    return line


class CreatorPicker:
    """Type a name, choose from the matching creators. Searches run in the background."""

    DELAY = 0.4  # seconds of quiet after typing before a search is sent
    MIN_CHARS = 2

    def __init__(self, query=""):
        self.query = query
        self.results, self.shown_for = [], ""
        self.cache, self.errors, self.running = {}, {}, set()
        self.answers = queue.Queue()
        self.index = self.offset = 0
        self.page = 10
        self.browsed = False  # moved through the list since the last edit
        self.status = ""
        self.result = None
        self.due = time.monotonic() if len(self.term) >= self.MIN_CHARS else None

    @property
    def term(self):
        return " ".join(self.query.split()).casefold()

    @property
    def selected(self):
        return self.results[self.index] if self.results else None

    # -- searching ---------------------------------------------------------- #

    def _show(self, term):
        self.results, self.shown_for = self.cache[term], term
        self.index = self.offset = 0
        self.browsed = False

    def _search(self, term):
        try:
            self.answers.put((term, search_creators(term), None))
        except urllib.error.HTTPError as e:
            self.answers.put((term, None, f"Patreon refused the search (HTTP {e.code})."))
        except ValueError:  # not JSON, or not in the expected shape
            self.answers.put((term, None, "Search failed: unexpected reply from Patreon."))
        except Exception as e:  # a worker thread must always report back
            reason = getattr(e, "reason", e)
            self.answers.put((term, None, f"Search failed: {reason}"))

    def _start(self):
        self.due = None
        term = self.term
        if len(term) < self.MIN_CHARS or term in self.running:
            return
        if term in self.cache:
            self._show(term)
            return
        self.errors.pop(term, None)
        self.running.add(term)
        threading.Thread(target=self._search, args=(term,), daemon=True).start()

    def tick(self):
        """Collect finished searches and send due ones. True if the screen changed."""
        changed = False
        while not self.answers.empty():
            term, found, error = self.answers.get()
            self.running.discard(term)
            if error:
                self.errors[term] = error
            else:
                self.cache[term] = found
                if term == self.term:
                    self._show(term)
            changed = True
        if self.due is not None and time.monotonic() >= self.due:
            self._start()
            changed = True
        return changed

    def _edited(self):
        term = self.term
        self.due, self.browsed = None, False
        if len(term) < self.MIN_CHARS:
            self.results, self.shown_for = [], ""
            self.index = self.offset = 0
        elif term in self.cache:
            self._show(term)
        else:  # keep the old list on screen while the user is still typing
            self.due = time.monotonic() + self.DELAY

    @property
    def exact_name(self):
        """The query, if it could be a creator's exact vanity name."""
        text = self.query.strip().lstrip("@")
        return text if re.fullmatch(r"[\w.-]+", text) else None

    # -- input -------------------------------------------------------------- #

    def handle(self, key):
        """Apply one key press. Returns False once finished; see self.result."""
        self.status = ""
        moves = {"up": -1, "down": 1, "pgup": -self.page, "pgdn": self.page,
                 "home": -len(self.results), "end": len(self.results)}
        if key == "esc":
            if not self.query:
                return False
            self.query = ""
            self._edited()
        elif key in moves:
            if self.results:
                self.index = min(len(self.results) - 1, max(0, self.index + moves[key]))
                self.browsed = True
        elif key == "enter":
            term = self.term
            current = term == self.shown_for
            if self.selected and (current or self.browsed):
                self.result = self.selected
                return False
            if (current or term in self.errors) and self.exact_name:
                # nothing listed: try what was typed as the exact name
                self.result = {"id": self.exact_name if self.exact_name.isdigit() else None,
                               "vanity": None if self.exact_name.isdigit() else self.exact_name,
                               "name": self.exact_name}
                return False
            self._start()  # don't wait for the typing delay; also retries after an error
        elif key == "open" and self.selected:
            self.status = open_in_browser(self.selected["url"])
        else:
            new = edit_query(self.query, key)
            if new is not None and new != self.query:
                self.query = new
                self._edited()
        return True

    # -- drawing ------------------------------------------------------------ #

    def render(self, cols, rows):
        width = cols - 1
        if cols < 40 or rows < 10:
            small = [clip("Terminal too small.", max(1, width)), clip("Esc quits.", max(1, width))]
            return small[:rows], None
        term = self.term
        busy = len(term) >= self.MIN_CHARS and (self.due is not None or term in self.running)
        error = None if busy else self.errors.get(term)
        if busy:
            count = "searching… "
        elif term and term == self.shown_for:
            count = f"{len(self.results)} match{'es' if len(self.results) != 1 else ''} "
        else:
            count = ""
        rule = paint("─" * width, "dim")
        box, column = prompt_line(self.query, "type a creator's name…", count, width)
        lines = [" " + paint("◆ Find a creator", "blue", bold=True)
                 + paint(clip("  ·  Patreon", width - 18), "muted"), rule, box, rule]
        cursor = (3, column)

        show_about = width >= 76
        show_posts = width >= 56
        wp, wn = 9, 6
        free = width - 2 - (wp + 2) - ((wn + 2) if show_posts else 0) - 1
        wname = max(16, free * 2 // 5) if show_about else free
        wabout = free - wname - 2 if show_about else 0

        def columns(name, about, patrons, posts):
            cells = [name] + ([about] if show_about else []) + [patrons]
            return "  ".join(cells + ([posts] if show_posts else []))

        lines.append("  " + paint(columns(
            pad("CREATOR", wname), pad("CREATING", wabout),
            pad("PATRONS", wp, "right"), pad("POSTS", wn, "right")), "muted", bold=True))

        preview = self._preview(width) if rows >= 18 else []
        height = max(1, rows - len(lines) - len(preview) - 1)
        self.page = height
        if self.index < self.offset:
            self.offset = self.index
        elif self.index >= self.offset + height:
            self.offset = self.index - height + 1
        self.offset = max(0, min(self.offset, len(self.results) - height))

        words = sorted(self.query.split(), key=len, reverse=True)
        rx = re.compile("|".join(map(re.escape, words)), re.I) if words else None
        number = lambda n: human(n) if isinstance(n, int) else "-"
        table = []
        for i, c in enumerate(self.results[self.offset:self.offset + height], self.offset):
            badge = "18+ " if c["nsfw"] else ""
            name = clip(one_line(clean_title(c["name"])), wname - len(badge))
            table.append(list_row(columns(
                pad((paint(badge, "orange", bold=True) if badge else "")
                    + highlight(name, rx, bold=i == self.index), wname),
                paint(pad(clip(one_line(clean_title(c["about"])), wabout), wabout), "muted")
                if show_about else "",
                paint(pad(number(c["patrons"]), wp, "right"), "green"),
                paint(pad(number(c["posts"]), wn, "right"), "cyan"),
            ), width, i == self.index))

        note = []
        if error:
            note.append((error, "orange"))
        elif not busy and term == self.shown_for and term and not self.results:
            note.append((f"No creators found for “{self.query.strip()}”.", "orange"))
        elif not self.results:
            note.append(("Searching…" if busy else
                         f"Type at least {self.MIN_CHARS} characters of a name.", "muted"))
        if note and not busy and len(term) >= self.MIN_CHARS:
            if self.exact_name:
                note.append(("Press Enter to try it as the exact creator name.", "muted"))
            elif error:
                note.append(("Press Enter to retry, or start again with the creator's page URL.",
                             "muted"))
        if note:  # messages sit above whatever list is still showing
            table = [""] + ["  " + paint(clip(t, width - 2), c) for t, c in note] + [""] + table
        table = table[:height]
        lines += table + [""] * (height - len(table)) + preview
        text = "↑↓ move · enter select · ^O open · ^U clear · esc clear/quit"
        if self.status:
            lines.append(" " + paint(clip(self.status, width - 1), "green", bold=True))
        else:
            lines.append(" " + paint(clip(text, width - 1), "muted"))
        return lines[:rows], cursor

    def _preview(self, width):
        """Five fixed lines describing the highlighted creator (the first is a divider)."""
        c = self.selected
        lines = [paint("─" * width, "dim")]
        if c:
            inner = width - 2
            title = one_line(clean_title(c["name"]))
            if c["by"] and c["by"] != c["name"]:
                title += f"  ·  by {one_line(clean_title(c['by']))}"
            lines.append(" " + paint(clip(title, inner), "blue", bold=True))
            url = one_line(c["url"])
            lines.append(" " + link(paint(clip(url, inner), "cyan"), url))
            about = wrap_cells(one_line(clean_title(c["about"])), inner)
            if len(about) > 2:
                about = [about[0], clip(about[1] + " …", inner)]
            lines += [" " + paint(w, "text") for w in about]
        return lines + [""] * (5 - len(lines))


class SearchView:
    """State and drawing for the post search screen."""

    def __init__(self, posts, name, history=None, sort="date", top=None,
                 loader=None, process=None, can_go_back=False):
        """With a `loader`, more posts arrive while the screen is open. `process` turns
        everything loaded so far into (posts to search, history)."""
        self.top = top if top and top > 0 else None  # most results to list
        self.can_go_back, self.back = can_go_back, False  # back: return to the creator list
        self.loader, self.process = loader, process
        self.all_posts = list(loader.feed.posts) if loader else []  # before the filters
        self.loading = bool(loader and not loader.feed.done)
        self.exhausted = bool(loader and loader.feed.exhausted)
        self.load_error = self.load_note = ""
        self.stale = False  # posts have arrived that are not on screen yet
        self.cache = {}  # post id -> (series, searchable text)
        self.matches = []
        self.browsed = False  # picked a place in the list since the last search edit
        self._set_posts(posts)
        self.name, self.history, self.sort = one_line(clean_title(name)), history, sort
        self.sorts = ["date", "likes", "comments"]
        if history or sort == "gain":
            self.sorts.append("gain")
        self.query, self.status = "", ""
        self.index = self.offset = self.scroll = 0
        self.page = 10
        self.detail = False
        self.refresh()
        if loader:
            loader.start()

    def _set_posts(self, posts):
        # newest first, so ties under the other sort orders stay in date order
        self.posts = sorted(posts, key=SORT_KEYS["date"], reverse=True)
        self.haystacks = []
        for p in self.posts:
            series, text = self.cache.get(p["id"], (None, None))
            if text is None or series != p.get("series"):
                text = self._haystack(p)
                self.cache[p["id"]] = p.get("series"), text
            self.haystacks.append(text)

    @staticmethod
    def _haystack(p):
        series = p.get("series") if p.get("series") != "Other" else ""
        parts = (p["title"], clean_title(p["title"]), p["teaser"], series or "", type_label(p["type"]))
        return "\n".join(" ".join(x.split()) for x in parts).casefold()

    def refresh(self, keep=None):
        """Re-run the search. Every word must match; `keep` stays selected if still listed."""
        words = self.query.casefold().split()
        found = [p for p, hay in zip(self.posts, self.haystacks) if all(w in hay for w in words)]
        found.sort(key=SORT_KEYS[self.sort], reverse=True)
        found = found[:self.top]  # every post is searched; --top caps what is listed
        self.matches = found
        self.index = next((i for i, p in enumerate(found) if p is keep), 0)
        self.offset = 0
        terms = sorted(self.query.split(), key=len, reverse=True)
        self.rx = re.compile("|".join(map(re.escape, terms)), re.I) if terms else None

    @property
    def selected(self):
        return self.matches[self.index] if self.matches else None

    def collect(self):
        """Take in whatever the loader has sent. True if anything arrived."""
        changed = False
        while self.loader and not self.loader.events.empty():
            kind, value = self.loader.events.get()
            changed = True
            if kind == "posts":
                self.all_posts += value
                self.stale = self.stale or bool(value)
                self.load_note = ""
            elif kind == "retrying":
                self.load_note = value
            elif kind == "error":
                self.loading, self.load_error, self.load_note = False, value, ""
            else:  # done
                self.loading, self.exhausted, self.load_note = False, value, ""
                self.stale = True
        return changed

    def tick(self):
        """Show newly loaded posts. True if the screen changed."""
        changed = self.collect()
        # the list is left alone while a post is open, so it can't change underneath
        if self.stale and not self.detail:
            keep, row = self.selected, self.index - self.offset
            posts, self.history = self.process(self.all_posts, partial=not self.exhausted)
            self._set_posts(posts)
            self.refresh(keep=keep if self.browsed else None)
            if self.browsed:  # hold the selected row where it was on screen
                self.offset = max(0, self.index - row)
            self.stale = False
            changed = True
        return changed

    # -- input -------------------------------------------------------------- #

    def handle(self, key):
        """Apply one key press. Returns False when the user quits."""
        self.status = ""
        last = max(0, len(self.matches) - 1)
        if key == "retry":
            if self.load_error:
                self.load_error, self.loading = "", True
                self.loader.start()
            return True
        if self.detail:
            steps = {"up": -1, "down": 1, "pgup": -self.page, "pgdn": self.page,
                     "home": -10**9, "end": 10**9}
            if key in ("esc", "backspace", "q"):
                self.detail = False
            elif key in ("enter", "open", "o"):
                self.status = open_in_browser(self.selected.get("url"))
            elif key in steps:
                self.scroll = max(0, self.scroll + steps[key])  # upper bound applied when drawn
            elif key in ("left", "right"):
                self.index = min(last, max(0, self.index + (1 if key == "right" else -1)))
                self.scroll = 0
            return True

        moves = {"up": -1, "down": 1, "pgup": -self.page, "pgdn": self.page,
                 "home": -len(self.matches), "end": len(self.matches)}
        before = self.query
        if key == "esc":
            if not self.query:
                self.back = self.can_go_back
                return False
            self.query = ""
        elif key in moves:
            self.index = min(last, max(0, self.index + moves[key]))
            self.browsed = self.index > 0
        elif key in ("tab", "backtab"):
            step = 1 if key == "tab" else -1
            self.sort = self.sorts[(self.sorts.index(self.sort) + step) % len(self.sorts)]
            self.refresh(keep=self.selected)
        elif key == "enter" and self.matches:
            self.detail, self.scroll, self.browsed = True, 0, True
        elif key == "open" and self.matches:
            self.status = open_in_browser(self.selected.get("url"))
        else:
            new = edit_query(self.query, key)
            if new is not None:
                self.query = new
        if self.query != before:
            self.browsed = False
            self.refresh()
        return True

    # -- drawing ------------------------------------------------------------ #

    def render(self, cols, rows):
        """Return (lines, cursor) for a cols x rows terminal; cursor is (row, col) or None."""
        width = cols - 1  # leave the last column free so clearing to end of line is safe
        if cols < 40 or rows < 10:
            small = [clip("Terminal too small.", max(1, width)), clip("Esc quits.", max(1, width))]
            return small[:rows], None
        if self.detail:
            return self._render_detail(width, rows), None
        return self._render_list(width, rows)

    def _footer(self, text, width):
        if self.status:
            return " " + paint(clip(self.status, width - 1), "green", bold=True)
        return " " + paint(clip(text, width - 1), "muted")

    def _render_list(self, width, rows):
        rule = paint("─" * width, "dim")
        name = clip(self.name, width - 4)
        dates = sorted(p["published_at"][:10] for p in self.posts if p["published_at"])
        info = f"  ·  {len(self.posts):,} posts loaded"
        if self.loading:
            info += "  ·  loading older…"
        elif self.loader and not self.load_error:
            info += "  ·  complete" if self.exhausted else "  ·  stopped at your limit"
        if dates:
            info += f"  ·  {dates[0]} → {dates[-1]}"
        room = width - 3 - vlen(name)
        lines = [" " + paint("◆ " + name, "blue", bold=True)
                 + (paint(clip(info, room), "muted") if room > 8 else "")]
        if self.history:
            h = self.history
            text = (f"Since last run: +{len(h['new'])} new   ♥ {h['likes']:+,}   "
                    f"✎ {h['comments']:+,}")
            if h["removed"]:
                text += f"   {len(h['removed'])} removed"
            lines.append(" " + paint(clip(text, width - 1), "green"))
        if self.load_error:
            text = f"^R retry  ·  loading stopped: {one_line(self.load_error)}"
            lines.append(" " + paint(clip(text, width - 1), "orange", bold=True))
        elif self.load_note:
            lines.append(" " + paint(clip(one_line(self.load_note), width - 1), "orange"))

        count = f"{len(self.matches):,}/{len(self.posts):,}"
        if self.top and width >= 60:
            count += f"  ·  top {self.top:,}"
        count += f"  ·  sort: {self.sort} "
        box, column = prompt_line(self.query, "type to search…", count, width)
        cursor = (len(lines) + 2, column)  # 1-based; +2 because a rule goes above
        lines += [rule, box, rule]

        wd = 16 if width >= 96 else 10
        wl = wc = 6
        wa = 9
        show_type, show_comments, show_access = width >= 64, width >= 52, width >= 76
        wt = max(5, min(12, max((len(type_label(p["type"])) for p in self.posts), default=5)))
        fixed = 2 + (wd + 2) + (wl + 2) + 1
        fixed += (wt + 2 if show_type else 0) + (wc + 2 if show_comments else 0)
        fixed += wa + 2 if show_access else 0
        wtitle = width - fixed

        def columns(date, ptype, title, likes, comments, access):
            cells = [date] + ([ptype] if show_type else []) + [title, likes]
            cells += ([comments] if show_comments else []) + ([access] if show_access else [])
            return "  ".join(cells)

        lines.append("  " + paint(columns(
            pad("POSTED", wd), pad("TYPE", wt), pad("TITLE", wtitle),
            pad("♥", wl, "right"), pad("✎", wc, "right"), pad("ACCESS", wa)), "muted", bold=True))

        preview = self._preview(width) if rows >= 18 else []
        height = max(1, rows - len(lines) - len(preview) - 1)
        self.page = height
        if self.index < self.offset:
            self.offset = self.index
        elif self.index >= self.offset + height:
            self.offset = self.index - height + 1
        self.offset = max(0, min(self.offset, len(self.matches) - height))

        table = []
        for i, p in enumerate(self.matches[self.offset:self.offset + height], self.offset):
            when = fmt_datetime(p["published_at"])[:wd]
            ptype = type_label(p["type"])
            badge = "NEW " if p.get("is_new") else ""
            title = clip(one_line(clean_title(p["title"])), wtitle - len(badge))
            access, access_color = access_label(p)
            line = columns(
                paint(pad(when, wd), "cyan"),
                paint(pad(clip(ptype, wt), wt), type_color(p["type"])),
                pad((paint(badge, "green", bold=True) if badge else "")
                    + highlight(title, self.rx, bold=i == self.index), wtitle),
                paint(pad(human(p["likes"]), wl, "right"), "red"),
                paint(pad(human(p["comments"]), wc, "right"), "yellow"),
                paint(pad(clip(access, wa), wa), access_color),
            )
            table.append(list_row(line, width, i == self.index))
        if not self.matches:
            what = f"“{self.query}”" if self.query else "your filters"
            yet = " yet" if self.loading else ""
            table = ["", "  " + paint(clip(f"No posts match {what}{yet}.", width - 2), "orange")]
            if self.loading:
                hint = "Still loading older posts; matches will appear as they arrive."
            elif self.load_error:
                hint = "Only loaded posts are searched; press Ctrl-R to load the rest."
            elif self.exhausted:
                hint = "All of this creator's public posts were searched."
            elif self.loader:
                hint = "Only loaded posts are searched; raise or drop --max, --latest or --since."
            else:
                hint = "Only loaded posts are searched; restart with --max 0 to load them all."
            table.append("  " + paint(clip(hint, width - 2), "muted"))
        table = table[:height]
        lines += table + [""] * (height - len(table)) + preview
        lines.append(self._footer(
            "↑↓ move · enter details · ^O open · tab sort · ^U clear · esc clear/"
            + ("back" if self.can_go_back else "quit"), width))
        return lines[:rows], cursor

    def _preview(self, width):
        """Five fixed lines describing the selected post (the first is a divider)."""
        p = self.selected
        lines = [paint("─" * width, "dim")]
        if p:
            inner = width - 2
            lines.append(" " + highlight(clip(one_line(clean_title(p["title"])), inner),
                                         self.rx, "blue", bold=True))
            series = p.get("series") if p.get("series") != "Other" else None
            meta = [series, type_label(p["type"]), access_label(p)[0], rel_time(p["published_at"])]
            if p.get("likes_delta", 0) > 0:
                meta.append(f"+{p['likes_delta']} ♥ since last run")
            lines.append(" " + paint(clip(one_line("  ·  ".join(x for x in meta if x)), inner), "muted"))
            teaser = one_line(p["teaser"])
            m = self.rx.search(teaser) if self.rx else None
            if m and m.start() > inner:  # start the excerpt near the match
                cut = teaser.rfind(" ", 0, m.start() - 30) + 1
                teaser = "…" + teaser[cut:]
            wrapped = wrap_cells(teaser, inner)
            if len(wrapped) > 2:
                wrapped = [wrapped[0], clip(wrapped[1] + " …", inner)]
            lines += [" " + highlight(w, self.rx) for w in wrapped[:2]]
        return lines + [""] * (5 - len(lines))

    def _render_detail(self, width, rows):
        p = self.selected
        inner = width - 2
        kw = 10
        body = [paint(w, "blue", bold=True) for w in wrap_cells(one_line(clean_title(p["title"])), inner)]
        body.append("")

        def kv(key, value, color="text"):
            for n, part in enumerate(wrap_cells(one_line(str(value or "")), inner - kw)):
                body.append(paint(pad(key if n == 0 else "", kw), "muted") + paint(part, color))

        def delta(count, change):
            return f"{count:,}" + (f"  ({change:+,} since last run)" if change else "")

        when = fmt_datetime(p["published_at"])
        if p["published_at"]:
            when = f"{p.get('weekday') or ''} {when}  ({rel_time(p['published_at'])})".strip()
        access, access_color = access_label(p)
        kv("Posted", when, "cyan")
        kv("Type", type_label(p["type"]), type_color(p["type"]))
        kv("Access", access, access_color)
        kv("Series", p.get("series") if p.get("series") != "Other" else "")
        kv("Likes", delta(p["likes"], p.get("likes_delta")), "red")
        kv("Comments", delta(p["comments"], p.get("comments_delta")), "yellow")
        kv("Embed", " · ".join(x for x in (p.get("embed_provider"), p.get("embed_url")) if x))
        kv("Post ID", p["id"], "cyan")
        if p["teaser"]:
            body += ["", paint("Teaser", "blue", bold=True)]
            for para in p["teaser"].splitlines():
                body += [highlight(w, self.rx) for w in wrap_cells(one_line(para), inner)] or [""]
        url = one_line(p.get("url") or "")
        if url:
            body += ["", paint("Link", "blue", bold=True)]
            body += [link(paint(w, "cyan"), url) for w in wrap_cells(url, inner)]

        rule = paint("─" * width, "dim")
        head = f"post {self.index + 1} of {len(self.matches)}"
        title = clip(self.name, max(8, inner - vlen(head) - 7))
        lines = [" " + paint("◆ " + title, "blue", bold=True) + paint("  ·  " + head, "muted"), rule]
        height = rows - 4
        self.page = height
        self.scroll = min(self.scroll, max(0, len(body) - height))
        view = [" " + b for b in body[self.scroll:self.scroll + height]]
        lines += view + [""] * (height - len(view)) + [rule]
        lines.append(self._footer("esc back · enter open · ←→ prev/next · ↑↓ scroll", width))
        return lines


def can_interact():
    return bool(termios and sys.stdin.isatty() and sys.stdout.isatty()
                and os.environ.get("TERM") != "dumb")


def run_interactive(view):
    """Own the terminal (alternate screen, unbuffered keys) until the user quits."""
    fd, out = sys.stdin.fileno(), sys.stdout.fileno()
    saved = termios.tcgetattr(fd)
    dirty = True

    def emit(text):
        data = text.encode(sys.stdout.encoding or "utf-8", "replace")
        while data:
            data = data[os.write(out, data):]

    def enter():
        mode = termios.tcgetattr(fd)
        mode[0] &= ~termios.IXON
        mode[3] &= ~(termios.ICANON | termios.ECHO | termios.IEXTEN)  # Ctrl-C still works
        mode[6][termios.VMIN], mode[6][termios.VTIME] = 1, 0
        termios.tcsetattr(fd, termios.TCSADRAIN, mode)
        emit("\033[?1049h\033[?7l")

    def leave():
        emit("\033[?2026l\033[?7h\033[?25h\033[?1049l")
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)

    def quit_on_signal(signum, _frame):
        sys.exit(128 + signum)

    def suspend(_signum, _frame):  # Ctrl-Z: hand the terminal back, restore on `fg`
        nonlocal dirty
        leave()
        signal.signal(signal.SIGTSTP, signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGTSTP)
        signal.signal(signal.SIGTSTP, suspend)
        enter()
        dirty = True

    handlers = {signal.SIGTERM: quit_on_signal, signal.SIGHUP: quit_on_signal,
                signal.SIGTSTP: suspend}
    previous = {s: signal.signal(s, h) for s, h in handlers.items()}
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    size, pending = None, ""
    try:
        enter()
        while True:
            dirty = view.tick() or dirty
            now = os.get_terminal_size(out)
            if not (now.columns and now.lines):  # some ptys report 0x0
                now = os.terminal_size((80, 24))
            if dirty or now != size:
                size, dirty = now, False
                lines, cursor = view.render(size.columns, size.lines)
                lines += [""] * (size.lines - len(lines))
                frame = "\033[?2026h\033[?25l\033[H" + "\r\n".join(x + "\033[K" for x in lines)
                if cursor:
                    frame += f"\033[{cursor[0]};{cursor[1]}H\033[?25h"
                emit(frame + "\033[?2026l")
            if select.select([fd], [], [], 0.05 if pending else 0.1)[0]:
                data = os.read(fd, 4096)
                if not data:
                    return
                keys, pending = parse_keys(pending + decoder.decode(data))
            elif pending:  # nothing followed, so a lone ESC really was the Esc key
                keys, pending = (["esc"] if pending == "\x1b" else []), ""
            else:
                continue
            for key in keys:
                if not view.handle(key):
                    return
                dirty = True
    finally:
        leave()
        for s, h in previous.items():
            signal.signal(s, h)


def main():
    ap = argparse.ArgumentParser(
        description="Extract post metadata from a public Patreon feed. Run it with no "
                    "target for the interactive interface."
    )
    ap.add_argument("target", nargs="*",
                    help="Creator URL/vanity/campaign ID, or one or more post URLs for per-post "
                         "details. Leave it out to search for a creator interactively")
    ap.add_argument("--post", action="store_true", help="Treat bare numeric targets as post IDs")
    ap.add_argument("--max", type=int, metavar="N",
                    help="Max posts to fetch, 0 for all (default: all in the interactive "
                         "search, otherwise 100)")
    ap.add_argument("--latest", type=int, metavar="N",
                    help="Only show the N most recent posts (applied after filters)")
    ap.add_argument("--json", nargs="?", const="", metavar="FILE", default=None,
                    help="Also write a JSON file (optional path, default <vanity>_posts.json)")
    ap.add_argument("--html", nargs="?", const="", metavar="FILE", default=None,
                    help="Also write the HTML report (optional path, default <vanity>_posts.html)")
    ap.add_argument("--delay", type=float, default=1.0, help="Seconds between requests (default 1.0)")
    ap.add_argument("--open", action="store_true", help="Open the HTML report in your browser (implies --html)")
    view = ap.add_mutually_exclusive_group()
    view.add_argument("-i", "--interactive", action="store_true",
                      help="Use the interactive interface; the target can then be part of a name")
    view.add_argument("--no-table", action="store_true", help="Skip terminal table")
    ap.add_argument("--search", metavar="TEXT", help="Only posts whose title/teaser contains TEXT")
    ap.add_argument("--type", metavar="TYPE", help="Only posts whose type contains TYPE (e.g. video, text, image)")
    ap.add_argument("--since", metavar="YYYY-MM-DD", help="Only posts published on/after this date")
    ap.add_argument("--sort", choices=["date", "likes", "comments", "gain"], default="date", help="Sort order (default: date; 'gain' = likes gained since last run)")
    ap.add_argument("--top", type=int, metavar="N", help="Show only N rows in the terminal table or interactive list")
    ap.add_argument("--csv", metavar="FILE", help="Also write a CSV file")
    ap.add_argument("--series", metavar="NAME", help="Only posts in a series whose name contains NAME")
    ap.add_argument("--series-regex", metavar="REGEX",
                    help="Custom series rule; first capture group is the series name, e.g. '^(.*?) - Part'")
    ap.add_argument("--no-history", action="store_true", help="Don't read/write the change-tracking snapshot")
    ap.add_argument("--emoji", action="store_true", help="Keep emoji in terminal output (may misalign the table)")
    args = ap.parse_args()
    global KEEP_EMOJI
    KEEP_EMOJI = args.emoji

    post_ids = [
        parse_post_id(t) or (t.strip() if args.post and t.strip().isdigit() else None)
        for t in args.target
    ]
    if any(post_ids):
        if not all(post_ids):
            ap.error("can't mix post links with a creator/feed target")
        run_posts(post_ids, args)
        return
    # No target (or -i) means the interactive interface. A target on its own behaves
    # as it always has: straight to that creator's dashboard.
    live = args.interactive or not args.target
    if not args.target and not can_interact():
        ap.error("a target is required when not running in an interactive terminal")
    pick = (live and can_interact()
            and not any(t.strip().isdigit() or "patreon.com" in t for t in args.target))
    if not pick and len(args.target) > 1:
        ap.error("give one creator/feed target, or one or more post links")
    if args.max is not None and args.max < 0:
        ap.error("--max can't be negative")
    custom_rx = None
    if args.series_regex:
        try:
            custom_rx = re.compile(args.series_regex, re.I)
        except re.error as e:
            ap.error(f"bad --series-regex: {e}")

    def show_creator(campaign_id, vanity, chosen_name):
        """Fetch and show one creator. True if the user asked to go back to the list."""
        try:
            if not campaign_id:
                if not vanity:
                    sys.exit("error: could not determine a creator from that input; pass a campaign ID")
                campaign_id = resolve_campaign_id(vanity)
            if not campaign_id:
                sys.exit(
                    "error: could not find the campaign ID automatically.\n"
                    "Open the creator page, view source, search for 'campaign_id', and pass it directly."
                )
            log(f"Campaign ID: {campaign_id}")
            want_json = args.json is not None
            want_html = args.html is not None or args.open
            interactive = live and can_interact() and not args.no_table
            # exports are written from a finished fetch, so only a pure search loads as it goes
            streaming = interactive and not (want_json or want_html or args.csv)
            if args.max is None:
                fetch_limit = None if streaming else 100
            else:
                fetch_limit = args.max or None
            filtered = args.search or args.type or args.since or args.series
            if args.latest and args.latest > 0 and not filtered:
                # no filters: --latest N only needs the N newest posts fetched
                fetch_limit = min(fetch_limit or args.latest, args.latest)

            def enough(loaded):
                """With no limit, stop once older pages can't change the filtered result."""
                if args.since and (loaded[-1]["published_at"] or "9")[:10] < args.since:
                    return True
                return bool(args.latest and args.latest > 0 and not args.series
                            and len(filter_posts(loaded, args)) >= args.latest)

            feed = PostFeed(campaign_id, fetch_limit, args.delay,
                            enough=None if fetch_limit else enough)
            if streaming:
                log("Fetching the newest posts...")
                feed.next_page()
            else:
                fetch_all(feed)
        except urllib.error.HTTPError as e:
            sys.exit(f"error: HTTP {e.code} from Patreon ({e.reason}). "
                     "The endpoint may be rate-limited or behind a bot check.")
        except urllib.error.URLError as e:
            sys.exit(f"error: network problem: {e.reason}")

        if not feed.posts:
            sys.exit("No posts returned.")
        snap = None if args.no_history else snapshot_path(campaign_id)
        prev = load_snapshot(snap) if snap else None

        def process(loaded, partial=False):
            """Series, change tracking and filters over everything loaded so far."""
            annotate_series(loaded, custom_rx)
            history = diff_history(prev, loaded, partial)
            return filter_posts(loaded, args), history

        def remember(loaded, history):
            if snap:
                save_snapshot(snap, loaded, prev, history)
                if prev is None:
                    log("First run for this creator: snapshot saved, changes will show up next time.")

        camp = feed.meta.get("campaign", {})
        user = feed.meta.get("user", {})
        name = camp.get("name") or user.get("full_name") or chosen_name or vanity or f"Campaign {campaign_id}"
        slug = re.sub(r"[^\w-]+", "_", vanity or campaign_id)

        loaded = list(feed.posts)
        posts, history = process(loaded, partial=streaming and not feed.exhausted)
        if streaming and not feed.done:
            view = SearchView(posts, name, history=history, sort=args.sort, top=args.top,
                              loader=BackgroundLoader(feed), process=process,
                              can_go_back=pick)
            try:
                run_interactive(view)
            finally:  # remember whatever was loaded, however the screen was left
                view.loader.stop()
                view.collect()
                remember(view.all_posts,
                         diff_history(prev, view.all_posts, partial=not view.exhausted))
            return view.back
        remember(loaded, history)
        if not posts:
            sys.exit("No posts match your filters.")

        if want_json:
            json_path = args.json or f"{slug}_posts.json"
            Path(json_path).write_text(
                json.dumps(
                    {
                        "creator": name,
                        "campaign_id": campaign_id,
                        "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        "count": len(posts),
                        "history": history_brief(history),
                        "series_summary": series_summary(posts),
                        "posts": posts,
                    },
                    indent=2,
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            log(f"Saved JSON -> {json_path}")

        if want_html:
            html_path = args.html or f"{slug}_posts.html"
            sub = f"{len(posts)} posts · fetched {datetime.now().strftime('%b %d, %Y')}"
            write_html(posts, name, sub, html_path,
                       {"campaign_id": campaign_id, "history": history_brief(history)})
            log(f"Saved HTML -> {html_path}")

        if args.csv:
            fields = ["id", "published_local", "weekday", "type", "title", "likes", "comments",
                      "is_public", "min_tier_usd", "series", "likes_delta", "comments_delta", "url"]
            with open(args.csv, "w", newline="", encoding="utf-8") as fh:
                w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
                w.writeheader()
                w.writerows(posts)
            log(f"Saved CSV  -> {args.csv}")

        if args.interactive and not can_interact():
            log("warning: -i needs an interactive terminal; showing the dashboard instead.")
        if not args.no_table and not interactive:
            print_terminal(posts, name, rows=args.top, history=history)

        if want_html and args.open:
            webbrowser.open(Path(html_path).resolve().as_uri())

        if interactive:
            view = SearchView(posts, name, history=history, sort=args.sort, top=args.top,
                              can_go_back=pick)
            run_interactive(view)
            return view.back

    if not pick:
        campaign_id, vanity = parse_target(args.target[0])
        show_creator(campaign_id, vanity, None)
        return
    picker = CreatorPicker(" ".join(args.target).strip())
    while True:  # Esc in a creator's posts comes back here, with the list as it was
        picker.result = None
        run_interactive(picker)
        if not picker.result:
            return
        log(f"Selected: {one_line(picker.result['name'])}")
        if not show_creator(picker.result["id"], picker.result["vanity"], picker.result["name"]):
            return

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
