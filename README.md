<div align="center">

# 🎨 Patreon Posts

**Pull post metadata from any creator's public Patreon feed and explore it as a polished terminal dashboard or an interactive search, with opt-in HTML report, JSON, and CSV exports.**

![Python](https://img.shields.io/badge/python-3.9%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)
![Dependencies](https://img.shields.io/badge/dependencies-none-9ece6a?style=for-the-badge)
![Single file](https://img.shields.io/badge/single-file-7aa2f7?style=for-the-badge)
![Metadata only](https://img.shields.io/badge/metadata-only-bb9af7?style=for-the-badge)

[Features](#-features) · [Quick start](#-quick-start) · [Interactive interface](#-interactive-interface) · [Screenshots](#-screenshots) · [Usage](#-usage) · [Options](#-options) · [Output files](#-output-files) · [Troubleshooting](#-troubleshooting)

<br>

<img src="docs/screenshots/terminal-feed.png" alt="Terminal dashboard showing stats, activity, posting pattern, top posts, series and a post table" width="900">

</div>

<br>

## ✨ Features

- ⌨️ **Interactive interface** where you type part of a creator's name, pick them from a list, and filter their posts as you type, while older posts keep loading in the background.
- 📊 **Terminal dashboard** with totals, a posts-per-day sparkline, a posting-pattern view by hour and weekday, the most-liked posts, and a full post table, all in a Tokyo Night colour scheme.
- 🌐 **Modern HTML report** (opt-in with `--html`) that is a single self-contained file with search, filters, sorting, a posting-activity chart, an hour-by-weekday heatmap, and clickable series chips.
- 🔎 **Single post lookup** that prints a detail panel for one post, or for several at once, including tags, attachments, teaser, embed info and edit time.
- 🗂️ **Series grouping** that detects shows like "Midnight Garden Devlog" from episode-style titles and reports post counts and average likes and comments for each.
- 📈 **Change tracking** that remembers the previous run and shows new posts, likes and comments gained, and removed posts.
- 🕒 **Post times in your local timezone**, plus the original UTC timestamp and weekday in the JSON.
- 🧰 **Filter, sort and export** with `--latest`, `--search`, `--type`, `--since`, `--series`, `--sort`, `--top`, `--json`, and `--csv`.
- 🪶 **Zero dependencies** because it only uses the Python standard library, and the whole tool is one file.
- 🎯 **Terminal-friendly details** such as clickable links in supporting terminals, aligned columns at any width, `NO_COLOR` support, and clean output when piped.

## 🚀 Quick start

```bash
git clone https://github.com/Lunatic16/patreon-posts-metadata.git
cd patreon-posts-metadata
python3 patreon_posts.py <creator>
```

The `<creator>` can be a vanity name such as `studioaurora`, a full creator URL, or a numeric campaign ID.

Run it with no creator to open the [interactive interface](#-interactive-interface):

```bash
python3 patreon_posts.py
```

```bash
# Dashboard in the terminal only - no files are written by default
python3 patreon_posts.py studioaurora

# Show just the latest 25 posts
python3 patreon_posts.py studioaurora --latest 25

# Fetch more posts, write the HTML report and open it when finished
python3 patreon_posts.py https://www.patreon.com/studioaurora --max 250 --html --open
```

> [!NOTE]
> By default the script writes nothing and only prints to the terminal; pass `--json`, `--html` or `--csv` to export files. It only reads metadata that Patreon exposes publicly, such as titles, dates, like and comment counts, tier gating and teaser text. It never fetches or bypasses paywalled content.

## ⌨️ Interactive interface

```bash
# Find a creator, then search their posts
python3 patreon_posts.py

# The same, with the creator name already filled in
python3 patreon_posts.py -i studio aurora

# Go straight to the post search for a known creator
python3 patreon_posts.py -i https://www.patreon.com/studioaurora
```

Commands that name a creator without `-i` work as before and print the dashboard.

### Finding a creator

Run the tool with no target, or with `-i` and a name, and a list of matching creators appears with what they make and, where Patreon provides them, patron and post counts. It updates shortly after you stop typing.

| Key | Action |
| --- | --- |
| Any text | Search for that name (at least 2 characters) |
| `↑` `↓` `PgUp` `PgDn` `Home` `End` | Move through the matches |
| `Enter` | Open the highlighted creator's posts |
| `Ctrl-O` | Open the creator's page in your browser |
| `Backspace` `Ctrl-W` `Ctrl-U` | Delete a character, a word, everything |
| `Esc` | Clear the name, or quit if it is empty |

A creator whose name matches exactly is listed first. If nothing is found, or the search itself fails, a single-word name can still be tried as an exact creator name by pressing `Enter`.

With `-i`, passing a creator URL or a campaign ID skips the list.

### Searching posts

A full-screen search opens as soon as the newest posts arrive. Results update with every keystroke, and the selected post is previewed below the list.

Older posts keep loading in the background, one page at a time, until the whole public feed is in. The header shows the running count, and your search, sort order and selected post carry over as new posts arrive. While a post's details are open, the list updates when you go back.

If loading fails partway, for example from rate limiting, the posts already loaded stay searchable and `Ctrl-R` resumes from where it stopped. With `--json`, `--html`, `--csv` or `--open`, everything is fetched before the search opens (100 posts unless you set `--max`).

- Matching ignores case and looks at the title, teaser, series name and post type.
- Several words narrow the results, and every word has to match, in any order. For example, `devlog rain` finds posts mentioning both.
- Only loaded posts are searched. There is no limit by default; use `--max N` to stop after the newest N.
- Filters such as `--type`, `--since` or `--latest` narrow what appears in the search. `--since` and `--latest` also stop the loading early once older posts can't match.
- `--top N` lists only the first N results in the current sort order. All loaded posts are still searched, so `--sort likes --top 10` shows the 10 most-liked matches.

| Key | In the list | In the details view |
| --- | --- | --- |
| Any text | Filter posts | `q` goes back, `o` opens the post |
| `↑` `↓` (or `Ctrl-P` `Ctrl-N`) | Move the selection | Scroll |
| `PgUp` `PgDn` `Home` `End` | Jump through the list | Scroll faster |
| `←` `→` | | Previous or next result |
| `Enter` | Show details | Open in your browser |
| `Ctrl-O` | Open in your browser | Open in your browser |
| `Tab` / `Shift-Tab` | Cycle sort: date, likes, comments, gain | |
| `Backspace` `Ctrl-W` `Ctrl-U` | Delete a character, a word, everything | `Backspace` goes back |
| `Esc` | Clear the search, then go back to the creator list (or quit, if you gave a creator URL or ID) | Go back |
| `Ctrl-R` | Retry if loading failed | Retry if loading failed |
| `Ctrl-C` | Quit | Quit |

The `gain` sort appears once there is a previous run to compare against.

The interactive interface needs a terminal and `termios`, so it is not available when piping, when `TERM=dumb`, or on native Windows. There, `-i` with an exact creator name prints the dashboard with a warning, and running with no target is an error.

## 📸 Screenshots

The screenshots below use generated sample data for fictional creators.

### Find a creator

Run the script with no creator, or with `-i` and part of a name, then pick from the matches.

<p align="center">
  <img src="docs/screenshots/creator-search.png" alt="Creator search listing matches for a name, with what each creator makes, patron counts and post counts" width="860">
</p>

### Search their posts

After you pick a creator, type to filter their posts. The selected post is previewed below the list.

<p align="center">
  <img src="docs/screenshots/interactive-search.png" alt="Live post search filtered to devlog posts, with matches highlighted and a preview of the selected post" width="860">
</p>

### Single post details

Paste a post link to get a focused panel with timing, engagement, tags, attachments and links.

<p align="center">
  <img src="docs/screenshots/terminal-post.png" alt="Detail panel for a single post" width="860">
</p>

### HTML report

Pass `--html` to also write a standalone page you can open in any browser, with a posting-activity chart, an hour-by-weekday heatmap, series chips, and live filters that are remembered between visits.

<p align="center">
  <img src="docs/screenshots/html-report.png" alt="HTML report with stats, activity chart, heatmap and post cards" width="860">
</p>

### Filter by series and use it on mobile

<table align="center">
  <tr>
    <td align="center" valign="top"><img src="docs/screenshots/html-report-filtered.png" alt="HTML report filtered to one series" width="560"></td>
    <td align="center" valign="top"><img src="docs/screenshots/html-report-mobile.png" alt="HTML report on a phone-sized screen" width="220"></td>
  </tr>
  <tr>
    <td align="center"><sub>Click a series chip to filter the cards</sub></td>
    <td align="center"><sub>Responsive down to phone width</sub></td>
  </tr>
</table>

## 🧭 Usage

```bash
# Search, filter and sort, then show the top 20 rows in the terminal
python3 patreon_posts.py studioaurora --search devlog --since 2026-10-15 --sort likes --top 20

# Only one series, exported to CSV
python3 patreon_posts.py studioaurora --series synthwave --csv synthwave.csv

# Which posts gained the most likes since the last run?
python3 patreon_posts.py studioaurora --sort gain --top 10

# Details for one post (quote the link so your shell doesn't treat & as a command separator)
python3 patreon_posts.py 'https://www.patreon.com/studioaurora/posts/some-title-170000111'

# Compare several posts, using bare post IDs, and save them as JSON
python3 patreon_posts.py 170000111 170000148 --post --json compare.json
```

### Series grouping

Posts are grouped into a series when their titles follow an episode-style pattern, and a name that appears only once is folded into "Other" so one-off posts don't clutter the view.

| Title | Detected series |
| --- | --- |
| `Midnight Garden Devlog EP. 14: Rain system` | Midnight Garden Devlog |
| `Midnight Garden Devlog EPISODE 14` | Midnight Garden Devlog |
| `Pixel Tales 1x5 REACTION!` | Pixel Tales |
| `Synthwave Sessions EP. 8 🎹` | Synthwave Sessions |
| `Q&A: ask me anything 💬` | *(none, goes to Other)* |

If your creator uses a different naming style, pass your own rule with `--series-regex`, where the first capture group is the series name.

```bash
python3 patreon_posts.py studioaurora --series-regex '^(.*?) - Part \d+'
```

### Change tracking

Each run saves a small snapshot of like and comment counts, and the next run compares against it to show new posts, likes and comments gained on existing posts, and posts that disappeared. New posts also get a **NEW** badge in the HTML report, and `--sort gain` ranks posts by likes gained.

The snapshot lives at `${XDG_DATA_HOME:-~/.local/share}/patreon_posts/<campaign_id>.json`, so delete that file to reset the history or pass `--no-history` to skip it for a single run. The first run for a creator only saves the snapshot, so changes appear from the second run onward. In the interactive search the snapshot is saved when you quit and covers the posts loaded by then. Posts older than anything seen before are not counted as new.

## ⚙️ Options

| Option | Description |
| --- | --- |
| `target` | A creator URL, vanity name or campaign ID, or one or more post URLs for per-post details. Leave it out to open the interactive interface |
| `-i`, `--interactive` | Use the interactive interface; the target can then be part of a creator's name |
| `--post` | Treat bare numeric targets as post IDs |
| `--max N` | Maximum number of posts to fetch, `0` for all (default: all in the interactive search, otherwise `100`) |
| `--latest N` | Show only the N most recent posts (applied after filters) |
| `--delay SECONDS` | Pause between requests (default `1.0`) |
| `--search TEXT` | Only posts whose title or teaser contains the text |
| `--type TYPE` | Only posts whose type contains the text, such as `video`, `text` or `image` |
| `--series NAME` | Only posts in a series whose name contains the text |
| `--series-regex REGEX` | Custom series rule where the first capture group is the series name |
| `--since YYYY-MM-DD` | Only posts published on or after this date |
| `--sort {date,likes,comments,gain}` | Sort order (default `date`, and `gain` means likes gained since the last run) |
| `--top N` | Show only N rows in the terminal table or interactive list |
| `--json [FILE]` | Also write a JSON file (optional path, default `<creator>_posts.json`) |
| `--html [FILE]` | Also write the HTML report (optional path, default `<creator>_posts.html`) |
| `--csv FILE` | Also write a CSV file |
| `--open` | Open the HTML report, or the post pages in single-post mode, in your browser (implies `--html`) |
| `--no-table` | Skip the terminal dashboard |
| `--no-history` | Don't read or write the change-tracking snapshot |
| `--emoji` | Keep emoji in terminal output, which may misalign the table |

## 📦 Output files

Nothing is written unless you ask for it: pass `--json`, `--html` or `--csv` to produce these.

| File | Contents |
| --- | --- |
| `<creator>_posts.json` | Full structured data for every post, plus a series summary and change-tracking totals |
| `<creator>_posts.html` | Self-contained report with search, filters, chart, heatmap and post cards |
| `--csv FILE` | A spreadsheet-friendly subset with id, local time, weekday, type, title, likes, comments, access, tier, series, deltas and URL |

<details>
<summary><b>Example JSON for one post</b></summary>

```json
{
  "id": "170000000",
  "title": "Midnight Garden Devlog EP. 28: Lantern puzzle 🌱",
  "type": "video_embed",
  "published_at": "2026-11-21T21:01:00.000+00:00",
  "published_local": "2026-11-21 16:01 EST",
  "weekday": "Saturday",
  "url": "https://www.patreon.com/posts/post-170000000",
  "likes": 259,
  "comments": 52,
  "is_public": false,
  "is_paid": false,
  "min_tier_usd": 5.0,
  "teaser": "A look at what we've been building this week, plus a few early clips for patrons.",
  "thumbnail": "https://…",
  "embed_provider": null,
  "embed_url": null,
  "series": "Midnight Garden Devlog",
  "is_new": true,
  "likes_delta": 0,
  "comments_delta": 0
}
```

</details>

## 🔧 How it works

The script finds the creator's campaign ID from the creator you pick in the interactive list (using Patreon's public search endpoint), from the number you pass, or by looking up the vanity name and falling back to reading the public creator page. It then pages through Patreon's public posts endpoint newest first, with a polite delay between requests and automatic retries when it is rate limited. The interactive search does this on a background thread after the first page. Everything else, including series detection, change tracking and the charts, is computed locally from the metadata it collected.

Terminal output follows a few conventions so it stays easy to script. Progress and warnings go to stderr, results go to stdout and files, colours switch off when output is piped or when `NO_COLOR` is set, and emoji are removed from terminal titles because they render at inconsistent widths and break the table alignment (the JSON and HTML keep the original titles).

## 🩺 Troubleshooting

<details>
<summary><b>My shell printed <code>[1] 12345</code> and the wrong thing ran</b></summary>

Post links often contain `&` characters in their tracking parameters, which most shells treat as "run in the background". Wrap the link in single quotes, for example `'https://www.patreon.com/studioaurora/posts/some-title-170000111?utm_source=copyLink&utm_medium=share'`.

</details>

<details>
<summary><b>The creator search fails or lists nothing</b></summary>

Patreon may be rate limiting you, showing a bot check, or may have changed its search endpoint. Pass the creator's page URL on the command line instead, which skips the search.

</details>

<details>
<summary><b>It couldn't find the campaign ID</b></summary>

Open the creator's page in your browser, view the page source, search for `campaign_id`, and pass that number directly as the target.

</details>

<details>
<summary><b>I get an HTTP 403 or 429 error</b></summary>

Patreon may be rate limiting you or showing a bot check. Wait a few minutes, increase `--delay`, and lower `--max`. In the interactive search, press `Ctrl-R` to resume loading.

</details>

<details>
<summary><b>The table borders look misaligned</b></summary>

Use a monospace font that includes box-drawing characters, and avoid `--emoji` because emoji widths vary between terminals.

</details>

<details>
<summary><b>A post says "not found"</b></summary>

The post may have been deleted, or it may not be publicly visible. Only public metadata is available.

</details>

## ⚠️ Disclaimer

This is an unofficial tool that is not affiliated with or endorsed by Patreon. It relies on a public endpoint that Patreon can change or restrict at any time, so some fields may be missing or stop working. Please use it responsibly for personal purposes, respect Patreon's terms of service, and support the creators you follow.
