#!/usr/bin/env python3
"""
patreon_posts.py - Extract post metadata from a creator's public Patreon feed
and show it as a terminal dashboard. JSON, HTML and CSV exports are opt-in.

Only metadata that Patreon's public endpoint exposes is collected (titles, dates,
type, like/comment counts, tier gating, teaser text, thumbnails, URLs).
Paywalled content is NOT fetched or bypassed.

Usage:
    ./patreon_posts.py <creator-url | vanity | campaign_id> [options]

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

More:
    - Latest-N view: --latest 25 keeps only the 25 most recent posts
    - Series grouping (e.g. "ONE PIECE", "DRAGON BALL") with per-series averages
    - Change tracking between runs (new posts, likes/comments gained) via a local
      snapshot in ~/.local/share/patreon_posts/ (disable with --no-history)
    - Several post links at once, clickable links in supporting terminals

Dependency-free (stdlib only). Progress goes to stderr, results to stdout/files.
"""

import argparse
import csv
import html
import json
import os
import re
import shutil
import sys
import textwrap
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

API_POSTS = "https://www.patreon.com/api/posts"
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


def http_get(url, retries=3):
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
                log(f"  HTTP {e.code}, retrying in {wait}s...")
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


def fetch_all(campaign_id, limit, delay):
    posts, cursor, meta = [], None, {}
    while len(posts) < limit:
        payload = json.loads(http_get(build_url(campaign_id, cursor)))
        for inc in payload.get("included", []):
            if inc.get("type") == "campaign" and "campaign" not in meta:
                meta["campaign"] = inc.get("attributes", {})
            if inc.get("type") == "user" and "user" not in meta:
                meta["user"] = inc.get("attributes", {})
        batch = payload.get("data", [])
        if not batch:
            break
        posts.extend(normalize(p) for p in batch)
        progress(min(len(posts), limit), limit)
        cursor = (
            payload.get("meta", {}).get("pagination", {}).get("cursors", {}).get("next")
        )
        if not cursor:
            break
        time.sleep(delay)
    if posts and len(posts) < limit and sys.stderr.isatty():
        print(file=sys.stderr)
    return posts[:limit], meta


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


def diff_history(prev, posts):
    """Compare against the previous snapshot; annotates posts with deltas."""
    if not prev or not isinstance(prev.get("posts"), dict):
        return None
    old = prev["posts"]
    cur_ids = {p["id"] for p in posts}
    dates = [p["published_at"] for p in posts if p["published_at"]]
    cutoff = min(dates) if dates else ""
    d = {"since": prev.get("fetched_at"), "new": [], "removed": [], "likes": 0, "comments": 0}
    for p in posts:
        o = old.get(p["id"])
        if o is None:
            p["is_new"], p["likes_delta"], p["comments_delta"] = True, 0, 0
            d["new"].append(p["id"])
            continue
        dl, dc = p["likes"] - o.get("likes", 0), p["comments"] - o.get("comments", 0)
        p["is_new"], p["likes_delta"], p["comments_delta"] = False, dl, dc
        d["likes"] += dl
        d["comments"] += dc
    for pid, o in old.items():
        # only call a post "removed" if it falls inside the window we just fetched
        if pid not in cur_ids and (o.get("published_at") or "") >= cutoff:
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


def main():
    ap = argparse.ArgumentParser(
        description="Extract post metadata from a public Patreon feed."
    )
    ap.add_argument("target", nargs="+",
                    help="Creator URL/vanity/campaign ID, or one or more post URLs for per-post details")
    ap.add_argument("--post", action="store_true", help="Treat bare numeric targets as post IDs")
    ap.add_argument("--max", type=int, default=100, help="Max posts to fetch (default 100)")
    ap.add_argument("--latest", type=int, metavar="N",
                    help="Only show the N most recent posts (applied after filters)")
    ap.add_argument("--json", nargs="?", const="", metavar="FILE", default=None,
                    help="Also write a JSON file (optional path, default <vanity>_posts.json)")
    ap.add_argument("--html", nargs="?", const="", metavar="FILE", default=None,
                    help="Also write the HTML report (optional path, default <vanity>_posts.html)")
    ap.add_argument("--delay", type=float, default=1.0, help="Seconds between requests (default 1.0)")
    ap.add_argument("--open", action="store_true", help="Open the HTML report in your browser (implies --html)")
    ap.add_argument("--no-table", action="store_true", help="Skip terminal table")
    ap.add_argument("--search", metavar="TEXT", help="Only posts whose title/teaser contains TEXT")
    ap.add_argument("--type", metavar="TYPE", help="Only posts whose type contains TYPE (e.g. video, text, image)")
    ap.add_argument("--since", metavar="YYYY-MM-DD", help="Only posts published on/after this date")
    ap.add_argument("--sort", choices=["date", "likes", "comments", "gain"], default="date", help="Sort order (default: date; 'gain' = likes gained since last run)")
    ap.add_argument("--top", type=int, metavar="N", help="Show only N rows in the terminal table")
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
    if len(args.target) > 1:
        ap.error("give one creator/feed target, or one or more post links")
    custom_rx = None
    if args.series_regex:
        try:
            custom_rx = re.compile(args.series_regex, re.I)
        except re.error as e:
            ap.error(f"bad --series-regex: {e}")

    campaign_id, vanity = parse_target(args.target[0])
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
        fetch_limit = args.max
        if (args.latest and args.latest > 0
                and not (args.search or args.type or args.since or args.series)):
            # no filters: --latest N only needs the N newest posts fetched
            fetch_limit = min(fetch_limit, args.latest)
        posts, meta = fetch_all(campaign_id, fetch_limit, args.delay)
    except urllib.error.HTTPError as e:
        sys.exit(f"error: HTTP {e.code} from Patreon ({e.reason}). "
                 "The endpoint may be rate-limited or behind a bot check.")
    except urllib.error.URLError as e:
        sys.exit(f"error: network problem: {e.reason}")

    if not posts:
        sys.exit("No posts returned.")
    annotate_series(posts, custom_rx)
    history = None
    if not args.no_history:
        snap = snapshot_path(campaign_id)
        prev = load_snapshot(snap)
        history = diff_history(prev, posts)
        save_snapshot(snap, posts, prev, history)
        if prev is None:
            log("First run for this creator: snapshot saved, changes will show up next time.")
    posts = filter_posts(posts, args)
    if not posts:
        sys.exit("No posts match your filters.")

    camp = meta.get("campaign", {})
    user = meta.get("user", {})
    name = camp.get("name") or user.get("full_name") or vanity or f"Campaign {campaign_id}"
    slug = re.sub(r"[^\w-]+", "_", vanity or campaign_id)

    want_json = args.json is not None
    want_html = args.html is not None or args.open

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

    if not args.no_table:
        print_terminal(posts, name, rows=args.top, history=history)

    if want_html and args.open:
        webbrowser.open(Path(html_path).resolve().as_uri())


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
