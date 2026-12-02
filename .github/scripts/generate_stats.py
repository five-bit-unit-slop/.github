#!/usr/bin/env python3
"""
five-bit-unit-slop — contributor stats README generator            V3.1.0

Pulls commit data from the GitHub REST API and renders a dashboard-style
README out of generated SVG files (banner, stat tiles, leaderboard,
weekly activity, repo cards), with a daily leaderboard
+ an AI disclosure section. All SVG motion is SMIL (CSS keyframes are unreliable in README images); SMIL cannot honour
prefers-reduced-motion, so ambient loops are kept subtle.

V3.0.0 adds a real interactive layer. GitHub strips JavaScript and pointer events from
README images, so the README itself can only link/collapse; the interactive part is a
self-contained dashboard (site/index.html, filled into dashboard.html) deployed to
GitHub Pages by the workflow: filters, hover tooltips, sortable leaderboard, commit feed.

Env:
  GITHUB_TOKEN    token with read access to the repos (needed for private repos
                  that aren't the one the workflow runs in -> use a PAT)
  GITHUB_ORG      default: five-bit-unit-slop
  README_PATH     default: profile/README.md    (org profile page of the .github repo)
  ASSETS_DIR      default: <dir of README>/assets  (-> profile/assets)
  STATS_TZ        timezone for activity analysis, default: Europe/Amsterdam (falls back to UTC)
  ASSET_BASE_URL  optional absolute URL prefix for the SVGs. In GitHub Actions
                  it is derived automatically (raw.githubusercontent.com/...).
  SITE_DIR        output dir of the interactive dashboard, default: site
  DASHBOARD_URL   public URL of the dashboard (linked from the README). Default is
                  https://<owner>.github.io/<repo>/ derived from GITHUB_REPOSITORY.

CLI:
  python generate_stats.py                  normal run (API -> files -> git push if token)
  python generate_stats.py --demo           synthetic data, no API calls, no git
  python generate_stats.py --out preview    write README + assets/ + site/ into ./preview instead
  python generate_stats.py --no-avatars     skip avatar downloads

Versioning: V<major>.<features>.<bugfix>
"""

import argparse
import base64
import hashlib
import json
import math
import os
import random
import re
import subprocess
import sys
import textwrap
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from xml.sax.saxutils import escape

import requests

__version__ = "3.1.0"

# ──────────────────────────────────────────────────────────────────────────────
# Config
# ──────────────────────────────────────────────────────────────────────────────

ORG = os.environ.get("GITHUB_ORG", "five-bit-unit-slop")
TOKEN = os.environ.get("GITHUB_TOKEN")
README_PATH = os.environ.get("README_PATH", "profile/README.md")
ASSETS_DIR = os.environ.get("ASSETS_DIR") or os.path.join(
    os.path.dirname(README_PATH) or ".", "assets"
)
ASSET_BASE_URL = os.environ.get("ASSET_BASE_URL", "").rstrip("/")
STATS_TZ = os.environ.get("STATS_TZ", "Europe/Amsterdam")
SITE_DIR = os.environ.get("SITE_DIR", "site")
TEMPLATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard.html")

# Populated from GitHub each run; only public repos are published by default.
REPOS = []
REPO_META = {}
COMMIT_REFS = defaultdict(list)
COMMIT_MSGS = {}  # (repo, sha) -> first line of the commit message (public data, capped)

# ── EDIT ME: this text is rendered verbatim at the bottom of the README. ──────
# Keep it true. If other repos in the org use AI differently, say so here.
AI_DISCLOSURE = """\
## AI Disclosure

The layout of this page and the script that generates it (`generate_stats.py`) were written with the help of an AI assistant ([Claude](https://claude.ai), made by Anthropic) and are maintained by the team.

- **Numbers:** every figure on this page is pulled from the GitHub REST API by the script. AI does not write, estimate or edit any of the statistics.
- **Scope:** this notice covers this page and its generator only. AI use inside the individual repositories is not described here, check each repository for that.
- **Caveat:** commits and lines of code measure activity, not effort or quality.
"""

MAX_PEOPLE = 8  # people shown in the graphics (everyone stays in the raw tables)

# ──────────────────────────────────────────────────────────────────────────────
# Look & feel (Cloudflare palette: tangerine / mango / ink on dark neutral)
# ──────────────────────────────────────────────────────────────────────────────

W = 900  # width of every SVG

# Cloudflare palette. Official values from cloudflare.com/brand: Tangerine #F6821F, Mango #FBAD41,
# Lemon #FFD43C, Light blue #A8CBFF, Danger #FC3D2E, Ink #404041. The near-black surfaces, the green and
# the lighter purple/blue/grey are derived by me (no official hex for them), tuned for dark backgrounds.
C = {
    "bg": "#141415",
    "bg2": "#2B2118",
    "panel": "#1E1E20",
    "panel2": "#2A2A2D",
    "line": "#404041",
    "accent": "#F6821F",
    "accent2": "#FBAD41",
    "text": "#FFFFFF",
    "muted": "#A8A8AD",
    "good": "#3FD08A",
    "bad": "#FC3D2E",
    "gold": "#FFD43C",
    "silver": "#C9CDD6",
    "bronze": "#C2763F",
    "pink": "#A8CBFF",
}

PERSON_COLORS = [
    "#F6821F", "#A8CBFF", "#FFD43C", "#C77DE8",
    "#3FD08A", "#FCA39C", "#5B9BFF", "#F2D6F4",
]
OTHERS_COLOR = "#5A5A5E"

LANG_COLORS = {
    "Python": "#A8CBFF",
    "JavaScript": "#FFD43C",
    "Documentation": "#FBAD41",
    "Tcl / Python": "#C77DE8",
}

BASE_CSS = """
text{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif}
.m{font-family:ui-monospace,SFMono-Regular,"SF Mono",Menlo,Consolas,"Liberation Mono",monospace}
.b{font-weight:700}
"""

# ── SMIL animation toolkit ────────────────────────────────────────────────────
# GitHub renders README SVGs through <img>: no JS, no hover, and CSS @keyframes are unreliable there.
# SMIL (<animate>/<set>/<animateTransform>/<animateMotion>) is the animation form reported to survive,
# so every motion below is SMIL. Base attribute values are always the *final, visible* state, so if a
# renderer ignores SMIL the picture is simply static, never blank.
# Limitation: SMIL cannot honour prefers-reduced-motion, so ambient loops are kept slow and subtle.

EASE = 'calcMode="spline" keyTimes="0;1" keySplines=".2 .8 .2 1"'
_rng = random.Random(7)


def _hold(attr, val, delay):
    """Keep `attr` at `val` until the real animation starts (so delayed items don't flash first)."""
    return f'<set attributeName="{attr}" to="{val}" begin="0s" dur="{delay:.2f}s"/>' if delay > 0 else ""


def smil(attr, frm, to, delay=0.0, dur=0.8, ease=True):
    return (
        _hold(attr, frm, delay)
        + f'<animate attributeName="{attr}" from="{frm}" to="{to}" begin="{delay:.2f}s" dur="{dur:.2f}s" fill="freeze" {EASE if ease else ""}/>'
    )


def loop(attr, values, dur, begin=0.0, key_times=None):
    kt = f' keyTimes="{key_times}"' if key_times else ""
    return f'<animate attributeName="{attr}" values="{values}"{kt} dur="{dur}s" begin="{begin:.2f}s" repeatCount="indefinite"/>'


def fu(content, delay=0.0):
    """Fade + rise entrance. Wrap only elements that have no transform attribute of their own."""
    return (
        "<g>"
        + smil("opacity", 0, 1, delay, 0.7)
        + f'<animateTransform attributeName="transform" type="translate" from="0 10" to="0 0" begin="{delay:.2f}s" dur="0.70s" fill="freeze" {EASE}/>'
        + content
        + "</g>"
    )


def fade(content, delay=0.0, dur=0.5):
    return "<g>" + smil("opacity", 0, 1, delay, dur, False) + content + "</g>"


def grow_rect(x, y, w, h, rx, fill, delay, extra=""):
    """Bar that grows left -> right."""
    return f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{fill}" {extra}>' + smil("width", 0, f"{w}", delay, 0.9) + "</rect>"


def rise_rect(x, y, w, h, rx, fill, delay, extra="", dur=0.8):
    """Bar that grows bottom -> top."""
    return (
        f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{fill}" {extra}>'
        + smil("height", 0, f"{h}", delay, dur)
        + smil("y", f"{y + h}", f"{y}", delay, dur)
        + "</rect>"
    )


def pop_circle(cx, cy, r, fill, delay, extra=""):
    """Circle that pops in with a small overshoot."""
    return (
        f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="{fill}" {extra}>'
        + _hold("r", 0, delay)
        + f'<animate attributeName="r" values="0;{r * 1.18:.2f};{r}" keyTimes="0;.7;1" begin="{delay:.2f}s" dur="0.55s" fill="freeze"/>'
        + "</circle>"
    )


def ring_pulse(cx, cy, r0, r1, color, dur=2.4, begin=0.0, width=1.5, peak=0.8):
    """Expanding, fading ring that repeats forever."""
    return (
        f'<circle cx="{cx}" cy="{cy}" r="{r0}" fill="none" stroke="{color}" stroke-width="{width}" opacity="0">'
        + loop("r", f"{r0};{r1}", dur, begin)
        + loop("opacity", f"{peak};0", dur, begin)
        + "</circle>"
    )


def shimmer(x, y, w, h, travel, delay=1.8, dur=4.5, rx=0, grad="shineGrad"):
    """Soft highlight sliding across a surface (put it inside a clip-path group)."""
    return (
        f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="url(#{grad})">'
        f'<animateTransform attributeName="transform" type="translate" values="0 0;{travel} 0;{travel} 0" keyTimes="0;.55;1" '
        f'dur="{dur}s" begin="{delay:.2f}s" repeatCount="indefinite"/></rect>'
    )


SHINE_DEF = (
    '<linearGradient id="shineGrad" x1="0" x2="1"><stop offset="0" stop-color="#fff" stop-opacity="0"/>'
    '<stop offset=".5" stop-color="#fff" stop-opacity=".30"/><stop offset="1" stop-color="#fff" stop-opacity="0"/></linearGradient>'
)

# ──────────────────────────────────────────────────────────────────────────────
# GitHub API
# ──────────────────────────────────────────────────────────────────────────────


class RateLimited(RuntimeError):
    pass


SESSION = requests.Session()
SESSION.headers.update(
    {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": f"{ORG}-stats-generator/{__version__}",
    }
)
if TOKEN:
    SESSION.headers["Authorization"] = f"Bearer {TOKEN}"


def fetch(path, retries=0, params=None):
    """GET a GitHub API path. Returns parsed JSON, or None if there is no data.

    Raises RateLimited instead of silently returning partial data.
    """
    url = f"https://api.github.com{path}"
    r = None
    for attempt in range(retries + 1):
        # GET requests are safe to retry. GitHub occasionally closes idle or
        # overloaded connections; retry transient failures before giving up.
        for transient_attempt in range(5):
            try:
                r = SESSION.get(url, params=params, timeout=30)
            except (requests.ConnectionError, requests.Timeout):
                if transient_attempt == 4:
                    raise
                delay = min(2 ** transient_attempt, 16)
                print(f"⚠️  Temporary connection failure on {path}; retrying in {delay}s", file=sys.stderr, flush=True)
                time.sleep(delay)
                continue
            if r.status_code in (429, 500, 502, 503, 504) and transient_attempt < 4:
                delay = min(2 ** transient_attempt, 16)
                retry_after = r.headers.get("Retry-After", "")
                if retry_after.isdigit():
                    delay = min(max(delay, int(retry_after)), 60)
                print(f"⚠️  HTTP {r.status_code} on {path}; retrying in {delay}s", file=sys.stderr, flush=True)
                time.sleep(delay)
                continue
            break
        if r.status_code == 202 and attempt < retries:  # stats still computing
            time.sleep(3)
            continue
        break

    if r.status_code == 403 and (
        "rate limit" in r.text.lower() or r.headers.get("X-RateLimit-Remaining") == "0"
    ):
        raise RateLimited(url)
    if r.status_code == 202:
        return None
    if r.status_code in (204, 404, 409):
        hint = (
            " (private repo? the default GITHUB_TOKEN can't read other private repos, use a PAT)"
            if r.status_code == 404
            else ""
        )
        print(f"⚠️  HTTP {r.status_code} on {path}{hint}", file=sys.stderr)
        return None
    r.raise_for_status()
    return r.json()


def parse_dt(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def discover_repos():
    """Discover this org's public repos, including empty repos and forks.

    Private repo details must not be published accidentally on a public profile.
    """
    repos = []
    page = 1
    while True:
        data = fetch(f"/orgs/{quote(ORG, safe='')}/repos", params={"type": "public", "per_page": 100, "page": page})
        if data is None:
            raise RuntimeError("Cannot list organisation repositories")
        repos.extend(r for r in data if not r.get("private") and r.get("name", "").lower() != ".github" and (r.get("owner") or {}).get("login", "").lower() == ORG.lower())
        if len(data) < 100:
            break
        page += 1
    for r in repos:
        name = r["name"]
        # Languages endpoint uses Linguist and therefore honours .gitattributes.
        langs = fetch(f"/repos/{ORG}/{name}/languages")
        if langs is None:
            raise RuntimeError(f"Cannot obtain languages for {name}")
        language = max(langs, key=langs.get) if langs else "–"
        REPO_META[name] = {"language": language, "desc": r.get("description") or "No description", "empty": r.get("size") == 0, "archived": r.get("archived", False), "default_branch": r.get("default_branch") or "main"}
    return sorted((r["name"] for r in repos), key=str.casefold)


# Source snapshot rules: count non-empty text lines, including comments, in
# recognized source files on each public repo's default branch. This is not a
# semantic LOC analyzer and intentionally does not attribute lines to people.
SOURCE_EXTENSIONS = frozenset({
    ".py", ".pyw", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".java", ".kt", ".kts",
    ".go", ".rs", ".rb", ".php", ".swift", ".sh", ".bash", ".ps1",
    ".sql", ".html", ".css", ".scss", ".sass", ".vue", ".svelte",
    ".lua", ".r", ".pl", ".dart", ".ex", ".exs", ".erl", ".hs",
    ".scala", ".fs", ".fsx", ".vb", ".tcl", ".ino", ".asm", ".s",
})
SOURCE_EXCLUDED_DIRS = frozenset({
    ".git", "node_modules", "vendor", "vendors", "third_party", "third-party",
    "dist", "build", "coverage", "__pycache__", ".venv", "venv", ".next",
    "generated", "gen", "target", "site-packages",
})
MAX_SOURCE_BYTES = 1_000_000
_SOURCE_BLOB_CACHE = {}


def is_source_file(repo, filename):
    parts = filename.split("/")
    lower = filename.lower()
    if excluded_file(repo, filename):
        return False
    if any(part.lower() in SOURCE_EXCLUDED_DIRS for part in parts[:-1]):
        return False
    if lower.endswith((".min.js", ".min.css", ".generated.cs", ".generated.js", ".generated.ts")):
        return False
    return os.path.splitext(lower)[1] in SOURCE_EXTENSIONS


def count_current_source(repo):
    """Current nonblank source lines in repo's default branch.

    Ignore configured dependency/build folders, Azure theme, binary/non-UTF8,
    and individual files over 1 MB. Fail on truncated or inaccessible trees.
    Identical files are cached by SHA but counted in each location/repository.
    """
    if REPO_META[repo].get("empty"):
        return 0
    branch = quote(REPO_META[repo].get("default_branch", "main"), safe="")
    tree = fetch(f"/repos/{ORG}/{repo}/git/trees/{branch}", params={"recursive": "1"})
    if not isinstance(tree, dict) or tree.get("truncated") or "tree" not in tree:
        raise RuntimeError(f"Cannot get a complete source tree for {repo}")
    count = 0
    for item in tree["tree"]:
        if item.get("type") != "blob" or not is_source_file(repo, item.get("path", "")):
            continue
        if item.get("mode") == "120000" or item.get("size", 0) > MAX_SOURCE_BYTES:
            continue
        sha = item["sha"]
        if sha not in _SOURCE_BLOB_CACHE:
            blob = fetch(f"/repos/{ORG}/{repo}/git/blobs/{sha}")
            if not isinstance(blob, dict) or blob.get("encoding") != "base64" or "content" not in blob:
                raise RuntimeError(f"Cannot read source blob {repo}:{item['path']}")
            try:
                raw = base64.b64decode(blob["content"], validate=False)
                text = raw.decode("utf-8-sig")
                lines = 0 if "\x00" in text else sum(bool(line.strip()) for line in text.splitlines())
            except (UnicodeDecodeError, ValueError) as exc:
                if isinstance(exc, UnicodeDecodeError):
                    lines = 0
                else:
                    raise RuntimeError(f"Invalid source blob {repo}:{item['path']}") from exc
            _SOURCE_BLOB_CACHE[sha] = lines
        count += _SOURCE_BLOB_CACHE[sha]
    return count


def get_commits(repo):
    """Commits reachable from any current branch, deduplicated by SHA per repo.

    Deleted branches and unmerged pull requests from external forks are not
    included. Each unique commit is counted once even if shared by branches.
    """
    branches = []
    page = 1
    while True:
        data = fetch(f"/repos/{ORG}/{repo}/branches", params={"per_page": 100, "page": page})
        if data is None:
            raise RuntimeError(f"Could not fetch branches for {repo}")
        branches.extend(data)
        if len(data) < 100:
            break
        page += 1
    seen = set()
    commits = []
    COMMIT_REFS[repo] = []
    for branch in branches:
        page = 1
        while True:
            # A branch tip SHA avoids URL encoding problems with branch names.
            data = fetch(f"/repos/{ORG}/{repo}/commits", params={"sha": branch["commit"]["sha"], "per_page": 100, "page": page})
            if data is None:
                raise RuntimeError(f"Could not fetch commits for {repo} branch {branch['name']}")
            for c in data:
                sha = c["sha"]
                if sha in seen:
                    continue
                seen.add(sha)
                author = c.get("author") or {}
                if author.get("type") == "Bot":
                    continue
                git_author = (c.get("commit") or {}).get("author") or {}
                login = author.get("login") or git_author.get("name") or "unknown"
                first_line = ((c.get("commit") or {}).get("message") or "").strip().split("\n", 1)[0]
                COMMIT_MSGS[(repo, sha)] = first_line[:120]
                when = parse_dt(git_author.get("date") or "1970-01-01T00:00:00Z")
                commits.append((login, when))
                COMMIT_REFS[repo].append((sha, login, when))
            if len(data) < 100:
                break
            page += 1
    return commits


def excluded_file(repo, filename):
    """Known vendored Azure theme paths, including historical deletions/renames.

    This is deliberately scoped to this repository; .gitattributes only affects
    Linguist and does not filter GitHub commit/contributor line statistics.
    """
    return repo.lower() == "tkinter-application" and (
        filename == "azure.tcl" or filename.startswith("theme/")
    )


def get_line_stats(repo):
    """Count file-level changes per commit, excluding the vendored Azure theme.

    GitHub reports diffs against the first parent for merges, binary files as
    zero lines, and at most 3,000 files per commit. Abort rather than publish
    silently truncated results. Paginate because one page can have 300 files.
    """
    stats = defaultdict(lambda: {"added": 0, "deleted": 0})
    daily = defaultdict(lambda: {"added": 0, "deleted": 0})
    today = datetime.now(timezone.utc).date()
    for sha, login, when in COMMIT_REFS[repo]:
        page = 1
        while True:
            data = fetch(f"/repos/{ORG}/{repo}/commits/{sha}", params={"per_page": 100, "page": page})
            if data is None or "files" not in data:
                raise RuntimeError(f"Missing file stats for {repo}@{sha}")
            files = data["files"]
            for f in files:
                # Avoid attributing a rename into or out of the theme to a person.
                if excluded_file(repo, f["filename"]) or excluded_file(repo, f.get("previous_filename", "")):
                    continue
                for key, api_key in (("added", "additions"), ("deleted", "deletions")):
                    value = f.get(api_key, 0)
                    stats[login][key] += value
                    if when.astimezone(timezone.utc).date() == today:
                        daily[login][key] += value
            if len(files) < 100:
                break
            if page >= 30:
                raise RuntimeError(f"Commit {repo}@{sha} reached GitHub's 3,000-file limit")
            page += 1
    return dict(stats), dict(daily)


_AVATAR_CACHE = {}


def get_avatar(login):
    """Avatar as a data URI (so the SVG is self-contained), or None."""
    if login in _AVATAR_CACHE:
        return _AVATAR_CACHE[login]
    uri = None
    try:
        r = requests.get(f"https://github.com/{login}.png?size=96", timeout=10)
        ctype = r.headers.get("content-type", "")
        if r.ok and ctype.startswith("image/") and len(r.content) < 80_000:
            uri = f"data:{ctype.split(';')[0]};base64," + base64.b64encode(r.content).decode()
    except requests.RequestException:
        pass
    _AVATAR_CACHE[login] = uri
    return uri


# ──────────────────────────────────────────────────────────────────────────────
# Demo data (python generate_stats.py --demo)
# ──────────────────────────────────────────────────────────────────────────────


def demo_data():
    matrix = {"demo-project": {"alex": 12, "sam": 5}, "another-project": {"sam": 3}}
    REPOS[:] = list(matrix)
    REPO_META.update({r: {"language": "Python", "desc": "Demo repository"} for r in REPOS})
    rng = random.Random(42)
    now = datetime.now(timezone.utc)
    repo_commits = {}
    for repo, authors in matrix.items():
        lst = []
        for login, n in authors.items():
            for _ in range(n):
                days = int(rng.triangular(0, 75, 6))
                lst.append((login, now - timedelta(days=days, hours=rng.randint(0, 23))))
        repo_commits[repo] = lst
    line_stats = {"demo-project": {"alex": {"added": 120, "deleted": 25}, "sam": {"added": 50, "deleted": 8}}}
    return repo_commits, line_stats


# ──────────────────────────────────────────────────────────────────────────────
# Analysis
# ──────────────────────────────────────────────────────────────────────────────


def get_tz():
    """(tzinfo, label). Falls back to UTC when tz data is unavailable (e.g. Windows without tzdata)."""
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(STATS_TZ), STATS_TZ
    except Exception:
        return timezone.utc, "UTC"


def ago(dt, now=None):
    now = now or datetime.now(timezone.utc)
    s = max(0, int((now - dt).total_seconds()))
    if s < 3600:
        return f"{max(1, s // 60)}m ago"
    if s < 86400:
        return f"{s // 3600}h ago"
    if s < 14 * 86400:
        return f"{s // 86400}d ago"
    return f"{s // (7 * 86400)}w ago"


def week_of(dt):
    d = dt.astimezone(timezone.utc).date()
    return d - timedelta(days=d.weekday())


def build_weekly(dates, max_weeks=40, min_weeks=6):
    end = week_of(datetime.now(timezone.utc))
    first = min((week_of(d) for d in dates), default=end)
    start = min(first, end - timedelta(weeks=min_weeks - 1))
    start = max(start, end - timedelta(weeks=max_weeks - 1))
    counts = Counter(week_of(d) for d in dates)
    weeks, d = [], start
    while d <= end:
        weeks.append((d, counts.get(d, 0)))
        d += timedelta(weeks=1)
    return weeks


def analyse(repo_commits, line_stats, daily_lines=None):
    by_person = Counter()
    repo_rows = defaultdict(dict)
    person_repos = defaultdict(set)
    dates, last_seen, stamps, repo_last = [], {}, [], {}

    for repo, commits in repo_commits.items():
        for login, n in Counter(l for l, _ in commits).items():
            by_person[login] += n
            repo_rows[repo][login] = n
            person_repos[login].add(repo)
        for login, when in commits:
            dates.append(when)
            stamps.append((login, when))
            if repo not in repo_last or when > repo_last[repo]:
                repo_last[repo] = when
            if login not in last_seen or when > last_seen[login]:
                last_seen[login] = when

    added, deleted = Counter(), Counter()
    for stats in line_stats.values():
        for login, s in stats.items():
            added[login] += s["added"]
            deleted[login] += s["deleted"]

    ranked = sorted(by_person.items(), key=lambda kv: (-kv[1], kv[0].lower()))
    names = [n for n, _ in ranked]
    people = names[:MAX_PEOPLE]
    color = {p: PERSON_COLORS[i % len(PERSON_COLORS)] for i, p in enumerate(people)}

    now = datetime.now(timezone.utc)
    today = now.date()
    daily_commits = Counter(login for login, when in stamps if when.astimezone(timezone.utc).date() == today)
    daily_added, daily_deleted = Counter(), Counter()
    for stats in (daily_lines or {}).values():
        for login, values in stats.items():
            daily_added[login] += values["added"]
            daily_deleted[login] += values["deleted"]
    total = sum(by_person.values())
    first = min(dates) if dates else now
    span_weeks = max(1.0, (now - first).days / 7)
    repo_totals = {r: sum(repo_rows.get(r, {}).values()) for r in REPOS}

    tz, tz_label = get_tz()
    weeks_by, punch = defaultdict(Counter), Counter()
    for login, when in stamps:
        weeks_by[week_of(when)][login if login in color else "others"] += 1
        loc = when.astimezone(tz)
        punch[(loc.weekday(), loc.hour)] += 1

    return {
        "raw_commits": repo_commits,
        "line_stats": line_stats,
        "days": Counter(when.astimezone(timezone.utc).date() for _, when in stamps),
        "repo_weeks": {repo: Counter(week_of(when) for _, when in commits) for repo, commits in repo_commits.items()},
        "daily_commits": daily_commits,
        "daily_added": daily_added,
        "daily_deleted": daily_deleted,
        "today": today.isoformat(),
        "weeks_by": weeks_by,
        "punch": punch,
        "tz_label": tz_label,
        "repo_last": repo_last,
        "last_seen": last_seen,
        "last_commit": max(dates) if dates else None,
        "first_commit": min(dates) if dates else None,
        "ranked": ranked,
        "names": names,
        "people": people,
        "color": color,
        "by_person": by_person,
        "repo_rows": repo_rows,
        "repo_totals": repo_totals,
        "person_repos": person_repos,
        "added": added,
        "deleted": deleted,
        "has_lines": bool(added),
        "total_commits": total,
        "avg_week": total / span_weeks,
        "weeks": build_weekly(dates),
        "active30": sum(1 for t in last_seen.values() if now - t <= timedelta(days=30)),
        "top_repo": max(repo_totals, key=repo_totals.get) if repo_totals else "–",
    }


# ──────────────────────────────────────────────────────────────────────────────
# SVG helpers
# ──────────────────────────────────────────────────────────────────────────────


def esc(s):
    return escape(str(s), {'"': "&quot;"})


def fmt(n):
    return f"{n:,}"


def compact(n):
    return f"{n / 1000:.1f}k" if n >= 10_000 else f"{n:,}"


def trunc(s, n):
    return s if len(s) <= n else s[: max(1, n - 1)] + "…"


def initials(name):
    letters = [c for c in name if c.isalnum()]
    return "".join(letters[:2]).upper() or "?"


def T(x, y, s, size=14, fill=None, anchor="start", bold=False, mono=False, extra=""):
    return (
        f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{fill or C["text"]}" '
        f'text-anchor="{anchor}"'
        + (' font-weight="700"' if bold else "")
        + (' font-family="ui-monospace,SFMono-Regular,Menlo,Consolas,monospace"' if mono else "")
        + (f" {extra}" if extra else "")
        + f">{esc(s)}</text>"
    )


def svg_doc(w, h, title, body, defs="", css=""):
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
        f'width="{w}" height="{h}" viewBox="0 0 {w} {h}" role="img" aria-label="{esc(title)}" '
        f'font-family="-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif">'
        f"<title>{esc(title)}</title><defs>{defs}</defs><style>{BASE_CSS}{css}</style>{body}</svg>\n"
    )


def panel(w, h, rx=16):
    return (
        f'<rect x=".5" y=".5" width="{w - 1}" height="{h - 1}" rx="{rx}" '
        f'fill="{C["panel"]}" stroke="{C["line"]}"/>'
    )


def smooth_path(pts):
    d = f"M{pts[0][0]:.1f},{pts[0][1]:.1f}"
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        mx = (x0 + x1) / 2
        d += f" C{mx:.1f},{y0:.1f} {mx:.1f},{y1:.1f} {x1:.1f},{y1:.1f}"
    return d


def nice_axis(peak, ticks=4):
    raw = max(peak, 1) / ticks
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    step = max(1, math.ceil(step))
    return step, step * ticks


# ──────────────────────────────────────────────────────────────────────────────
# SVG: banner
# ──────────────────────────────────────────────────────────────────────────────


def svg_banner(ctx):
    w, h = W, 230
    cx, cy, R = 772, 115, 96
    a = math.radians(-38)
    rings = "".join(
        f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="none" stroke="{C["accent"]}" stroke-opacity="{o}"/>'
        for r, o in ((24, 0.45), (48, 0.32), (72, 0.22), (R, 0.16))
    )
    cross = f'<path d="M{cx - R} {cy}H{cx + R}M{cx} {cy - R}V{cy + R}" stroke="{C["accent"]}" stroke-opacity=".18" fill="none"/>'
    wedge = f"M{cx} {cy}L{cx + R} {cy}A{R} {R} 0 0 0 {cx + R * math.cos(a):.1f} {cy + R * math.sin(a):.1f}Z"
    blips = "".join(
        f'<circle cx="{x}" cy="{y}" r="3.5" fill="{C["accent2"]}" opacity=".15">'
        + loop("opacity", ".15;1;.15", 3, d)
        + "</circle>"
        for x, y, d in ((cx + 44, cy - 40, 0.2), (cx - 54, cy + 24, 1.3))
    )
    ripples = ring_pulse(cx, cy, 6, R, C["accent"], 5, 1, 1.5, 0.5)
    defs = f"""
<linearGradient id="bg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="{C['bg']}"/><stop offset="1" stop-color="{C['bg2']}"/></linearGradient>
<radialGradient id="glow" cx="{cx}" cy="{cy}" r="260" gradientUnits="userSpaceOnUse"><stop offset="0" stop-color="{C['accent']}" stop-opacity=".30"/><stop offset="1" stop-color="{C['accent']}" stop-opacity="0"/></radialGradient>
<radialGradient id="sweepFill" cx="{cx}" cy="{cy}" r="{R}" gradientUnits="userSpaceOnUse"><stop offset="0" stop-color="{C['accent']}" stop-opacity="0"/><stop offset="1" stop-color="{C['accent']}" stop-opacity=".55"/></radialGradient>
<linearGradient id="bar" x1="0" x2="1"><stop offset="0" stop-color="{C['accent']}"/><stop offset="1" stop-color="{C['accent2']}"/></linearGradient>
<pattern id="grid" width="28" height="28" patternUnits="userSpaceOnUse"><path d="M28 0H0V28" fill="none" stroke="{C['accent']}" stroke-opacity=".08"/></pattern>
<clipPath id="round"><rect width="{w}" height="{h}" rx="20"/></clipPath>
<clipPath id="underline"><rect x="44" y="140" width="190" height="4" rx="2"/></clipPath>
{SHINE_DEF}
"""
    status = (
        f'<circle cx="50" cy="194" r="4" fill="{C["good"]}"/>'
        + ring_pulse(50, 194, 4, 13, C["good"], 2.0, 0, 1.5, 0.8)
        + T(
            64, 198,
            f"LAST COMMIT {ago(ctx['last_commit']).upper()}" if ctx.get("last_commit") else "AUTO-UPDATED EVERY 6 HOURS",
            11, C["good"], bold=True, extra='letter-spacing="2"',
        )
    )
    body = (
        f'<g clip-path="url(#round)">'
        f'<rect width="{w}" height="{h}" fill="url(#bg)"/>'
        f'<rect width="{w}" height="{h}" fill="url(#grid)"/>'
        f'<rect width="{w}" height="{h}" fill="url(#glow)"/>'
        f"{rings}{cross}{ripples}"
        f'<g><animateTransform attributeName="transform" type="rotate" from="0 {cx} {cy}" to="360 {cx} {cy}" dur="6s" repeatCount="indefinite"/>'
        f'<path d="{wedge}" fill="url(#sweepFill)"/>'
        f'<path d="M{cx} {cy}L{cx + R} {cy}" stroke="{C["accent"]}" stroke-width="1.5"/></g>'
        f'<circle cx="{cx}" cy="{cy}" r="4" fill="{C["accent"]}"/>{blips}'
        # the title underline: grows in, then a highlight keeps sliding along it
        + grow_rect(44, 140, 190, 4, 2, "url(#bar)", 0.6)
        + "</g>"
        f'<rect x=".5" y=".5" width="{w - 1}" height="{h - 1}" rx="19.5" fill="none" stroke="{C["line"]}"/>'
        + fu(T(44, 70, "SMART HOME SECURITY  ·  COURSE PROJECT", 12, C["accent2"], bold=True, extra='letter-spacing="3"'), 0.10)
        + fu(T(44, 128, ORG, 44, C["text"], bold=True, mono=True), 0.25)
        + fu(
            T(
                44, 172,
                f"{len(REPOS)} repositories  ·  {len(ctx['names'])} contributors  ·  {fmt(ctx['total_commits'])} commits",
                17, C["muted"],
            ),
            0.40,
        )
        + fu(status, 0.55)
    )
    return svg_doc(w, h, f"{ORG} organisation banner", body, defs)


# ──────────────────────────────────────────────────────────────────────────────
# SVG: stat tiles
# ──────────────────────────────────────────────────────────────────────────────


def svg_stats(ctx):
    gap = 16
    tw = (W - 3 * gap) / 4
    h = 112
    added = sum(ctx["added"].values())
    deleted = sum(ctx["deleted"].values())
    tiles = [
        ("COMMITS", fmt(ctx["total_commits"]), f"{ctx['avg_week']:.1f} per week", C["accent"]),
        (
            "SOURCE LINES",
            compact(ctx["source_lines"]) if ctx.get("source_lines") is not None else "–",
            "current · default branches" if ctx.get("source_lines") is not None else "not calculated",
            C["accent2"],
        ),
        ("CONTRIBUTORS", str(len(ctx["names"])), f"{ctx['active30']} active in last 30 days", C["gold"]),
        ("REPOSITORIES", str(len(REPOS)), f"top: {trunc(ctx['top_repo'], 16)}", C["pink"]),
    ]
    body = ""
    defs = SHINE_DEF + "".join(f'<clipPath id="tc{i}"><rect width="{tw:.1f}" height="{h}" rx="16"/></clipPath>' for i in range(len(tiles)))
    defs += "".join(f'<linearGradient id="tile{i}" x1="0" y1="0" x2="1" y2="1"><stop stop-color="{col}" stop-opacity=".18"/><stop offset="1" stop-color="{C["panel"]}" stop-opacity="0"/></linearGradient>' for i, (_, _, _, col) in enumerate(tiles))
    for i, (label, value, sub, col) in enumerate(tiles):
        x = i * (tw + gap)
        inner = (
            f'<rect x=".5" y=".5" width="{tw - 1:.1f}" height="{h - 1}" rx="16" fill="{C["panel"]}" stroke="{C["line"]}"/>'
            f'<rect x="1" y="1" width="{tw - 2:.1f}" height="{h - 2}" rx="15" fill="url(#tile{i})"/>'
            + grow_rect(20, 0, 38, 3.5, 1.75, col, 0.3 + i * 0.08)
            + T(20, 34, label, 11, C["muted"], bold=True, extra='letter-spacing="2"')
            + T(20, 74, value, 36, C["text"], bold=True)
            + T(20, 98, sub, 12, C["muted"])
        )
        body += f'<g transform="translate({x:.1f},0)">{fu(inner, i * 0.08)}</g>'
    return svg_doc(W, h, "Key statistics", body, defs)


# ──────────────────────────────────────────────────────────────────────────────
# SVG: leaderboard
# ──────────────────────────────────────────────────────────────────────────────


def svg_leaderboard(ctx, avatars):
    people = ctx["people"]
    n = len(people)
    row_h, top = 64, 62
    h = top + n * row_h + 10
    mx = max((ctx["by_person"][p] for p in people), default=1) or 1
    bx, bw = 360, 420
    medals = [C["gold"], C["silver"], C["bronze"]]

    defs = SHINE_DEF
    body = panel(W, h)
    body += T(28, 38, "COMMITS BY CONTRIBUTOR", 11, C["muted"], bold=True, extra='letter-spacing="2"')
    body += T(W - 28, 38, f"{fmt(ctx['total_commits'])} total", 12, C["muted"], anchor="end")

    for i, p in enumerate(people):
        y = top + i * row_h
        col = ctx["color"][p]
        cnt = ctx["by_person"][p]
        cy = y + row_h / 2
        d0 = i * 0.08
        defs += (
            f'<linearGradient id="bar{i}" x1="0" x2="1"><stop offset="0" stop-color="{col}" stop-opacity=".45"/>'
            f'<stop offset="1" stop-color="{col}"/></linearGradient>'
            f'<clipPath id="av{i}"><circle cx="90" cy="{cy}" r="22"/></clipPath>'
        )
        row = ""
        if i:
            row += f'<line x1="28" x2="{W - 28}" y1="{y}" y2="{y}" stroke="{C["line"]}" stroke-opacity=".35"/>'

        mc = medals[i] if i < 3 else C["panel2"]
        tc = C["bg"] if i < 3 else C["muted"]
        row += pop_circle(42, cy, 14, mc, d0 + 0.1) + fade(T(42, cy + 5, i + 1, 14, tc, "middle", bold=True), d0 + 0.3, 0.3)

        av = avatars.get(p)
        if av:
            row += f'<image x="68" y="{cy - 22}" width="44" height="44" xlink:href="{av}" clip-path="url(#av{i})"/>'
        else:
            row += (
                f'<circle cx="90" cy="{cy}" r="22" fill="{col}" fill-opacity=".22"/>'
                + T(90, cy + 6, initials(p), 15, col, "middle", bold=True)
            )
        row += f'<circle cx="90" cy="{cy}" r="22.5" fill="none" stroke="{col}" stroke-width="2.5"/>'

        meta = f"{len(ctx['person_repos'][p])}/{len(REPOS)} repos  ·  +{compact(ctx['added'].get(p, 0))} / −{compact(ctx['deleted'].get(p, 0))}"
        row += T(126, cy - 2, trunc(p, 22), 16, C["text"], bold=True)
        row += T(126, cy + 16, meta, 12, C["muted"])

        fw = max(4, bw * cnt / mx)
        row += f'<rect x="{bx}" y="{cy - 6}" width="{bw}" height="12" rx="6" fill="{C["panel2"]}"/>'
        row += grow_rect(bx, cy - 6, f"{fw:.1f}", 12, 6, f"url(#bar{i})", d0 + 0.2)
        row += T(W - 28, cy + 7, fmt(cnt), 20, C["text"], "end", bold=True)
        body += fu(row, d0)

    return svg_doc(W, h, "Commits by contributor", body, defs)


# ──────────────────────────────────────────────────────────────────────────────
# SVG: weekly activity
# ──────────────────────────────────────────────────────────────────────────────


def legend_flow(items, x=0.0, y=0, max_w=W - 56, step=22):
    """Flow-laid legend [(name, colour)] -> (svg, rows_used)."""
    lx, ly, out = float(x), 0, ""
    for name, col in items:
        wi = 22 + 7.0 * len(trunc(name, 18)) + 18
        if lx + wi > x + max_w:
            lx, ly = float(x), ly + step
        out += (
            f'<circle cx="{lx + 5:.1f}" cy="{y + ly + 8}" r="4.5" fill="{col}"/>'
            + T(lx + 16, y + ly + 12, trunc(name, 18), 12, C["muted"], mono=True)
        )
        lx += wi
    return out, ly // step + 1


def svg_activity(ctx):
    """Daily UTC commits for the most recent 28 days, including today."""
    today = datetime.now(timezone.utc).date()
    dates = [today - timedelta(days=i) for i in range(27, -1, -1)]
    counts = [ctx["days"].get(date, 0) for date in dates]
    w, h = W, 300
    x0, x1, y0, y1 = 62, W - 38, 100, 242
    step, ymax = nice_axis(max(counts, default=0) or 1)
    def X(i):
        return x0 + (x1 - x0) * i / 27
    def Y(value):
        return y1 - (y1 - y0) * value / ymax
    body = panel(w, h)
    body += T(28, 32, "ACTIVITY  /  LAST 28 DAYS", 11, C["accent"], bold=True, extra='letter-spacing="2"')
    body += T(28, 56, f"{dates[0].strftime('%d %b')} – {dates[-1].strftime('%d %b %Y')}  ·  UTC", 12, C["muted"])
    metrics = [("TOTAL", fmt(sum(counts)), C["text"]), ("BEST DAY", str(max(counts)), C["accent2"])]
    for i, (label, value, col) in enumerate(metrics):
        x = W - 230 + i * 105
        body += fu(
            f'<rect x="{x}" y="18" width="94" height="54" rx="10" fill="{C["panel2"]}" stroke="{C["line"]}"/>'
            + T(x + 10, 34, label, 8, C["muted"], bold=True, extra='letter-spacing="1"')
            + T(x + 10, 60, value, 20, col, bold=True),
            0.1 + i * 0.1,
        )
    for k in range(5):
        value = step * k
        y = Y(value)
        body += f'<line x1="{x0}" x2="{x1}" y1="{y:.1f}" y2="{y:.1f}" stroke="{C["line"]}" stroke-opacity=".65"/>'
        body += T(x0 - 12, y + 4, f"{value:g}", 10, C["muted"], "end")
    points = [(X(i), Y(count)) for i, count in enumerate(counts)]
    # Smooth horizontal tangents avoid overshooting between observed counts.
    path = f"M{points[0][0]:.2f},{points[0][1]:.2f}"
    for (x_prev, y_prev), (x, y) in zip(points, points[1:]):
        mid = (x_prev + x) / 2
        path += f" C{mid:.2f},{y_prev:.2f} {mid:.2f},{y:.2f} {x:.2f},{y:.2f}"
    fill_path = path + f" L{x1:.2f},{y1:.2f} L{x0:.2f},{y1:.2f} Z"
    defs = f'<linearGradient id="lineGrad" x1="0" x2="1"><stop offset="0" stop-color="{C["accent"]}"/><stop offset="1" stop-color="{C["accent2"]}"/></linearGradient>'
    defs += f'<linearGradient id="activityFill" x1="0" y1="0" x2="0" y2="1"><stop stop-color="{C["accent"]}" stop-opacity=".35"/><stop offset="1" stop-color="{C["accent"]}" stop-opacity="0"/></linearGradient>'
    body += f'<path d="{fill_path}" fill="url(#activityFill)">' + smil("opacity", 0, 1, 1.0, 1.2, False) + "</path>"
    # the line draws itself (pathLength=1 lets one dash value work for any length)
    body += (
        f'<path d="{path}" pathLength="1" stroke-dasharray="1" fill="none" stroke="url(#lineGrad)" stroke-width="3" '
        f'stroke-linejoin="round" stroke-linecap="round">' + smil("stroke-dashoffset", 1, 0, 0.2, 1.8, False) + "</path>"
    )
    for i, (date, count) in enumerate(zip(dates, counts)):
        x, y = points[i]
        color = C["good"] if date == today else C["accent"]
        rr = 5 if date == today else 3
        body += (
            f'<circle cx="{x:.2f}" cy="{y:.2f}" r="{rr}" fill="{color}" stroke="{C["panel"]}" stroke-width="1.5">'
            + _hold("r", 0, 0.5 + i * 0.05)
            + f'<animate attributeName="r" values="0;{rr * 1.5};{rr}" keyTimes="0;.7;1" begin="{0.5 + i * 0.05:.2f}s" dur="0.5s" fill="freeze"/>'
            + f'<title>{date.isoformat()}: {count} {"commit" if count == 1 else "commits"}</title></circle>'
        )
        if date == today or (date.weekday() == 0 and (today - date).days > 2):  # only Mondays and today are labelled
            body += T(x, y1 + 24, date.strftime("%d %b") if date != today else "today", 10, C["good"] if date == today else C["muted"], "middle", bold=date == today)
    return svg_doc(w, h, "Daily commits over the last 28 days, UTC", body, defs)


def svg_daily_podium(ctx, avatars=None):
    """Three top contributors by UTC-day commits; ties broken by login."""
    ranked = sorted(ctx["daily_commits"].items(), key=lambda kv: (-kv[1], kv[0].casefold()))[:3]
    w, h = W, 340
    avatars = avatars or {}
    defs = SHINE_DEF
    body = panel(w, h)
    body += T(28, 34, "DAILY PODIUM", 11, C["muted"], bold=True, extra='letter-spacing="2"')
    body += T(w - 28, 34, ctx["today"] + " · UTC", 12, C["muted"], "end")
    if not ranked:
        body += T(w/2, 170, "No commits yet today", 20, C["muted"], "middle")
        return svg_doc(w, h, "Daily commits podium", body)
    # Visual order: silver, gold, bronze. Empty places are intentionally omitted.
    slots = [(1, 104, 164, C["silver"]), (0, 350, 126, C["gold"]), (2, 596, 192, C["bronze"])]
    for rank_index, x, top, color in slots:
        if rank_index >= len(ranked):
            continue
        name, count = ranked[rank_index]
        bw, bottom = 200, 298
        cx = x + bw/2
        dly = 0.15 + rank_index * 0.25
        body += rise_rect(x, top, bw, bottom - top, 14, C["panel2"], dly, f'stroke="{color}" stroke-opacity=".65"', 0.9)
        body += grow_rect(x, top, bw, 4, 2, color, dly + 0.7)
        part = ""
        avatar = avatars.get(name)
        if avatar:
            clip = f"podium-avatar-{rank_index}"
            defs += f'<clipPath id="{clip}"><circle cx="{cx}" cy="{top-42}" r="19"/></clipPath>'
            part += f'<image x="{cx-19}" y="{top-61}" width="38" height="38" xlink:href="{avatar}" clip-path="url(#{clip})"/>'
        else:
            part += f'<circle cx="{cx}" cy="{top-42}" r="19" fill="{color}" fill-opacity=".18"/>'
            part += T(cx, top-36, initials(name), 12, color, "middle", bold=True)
        part += f'<circle cx="{cx}" cy="{top-42}" r="19.5" fill="none" stroke="{color}" stroke-width="2"/>'
        part += T(cx, top-12, trunc(name, 24), 13, C["text"], "middle", bold=True)
        part += T(cx, top+40, f"#{rank_index+1}", 29, color, "middle", bold=True)
        part += T(cx, top+66, f"{count} {'commit' if count == 1 else 'commits'}", 13, C["text"], "middle")
        part += T(cx, top+86, f"+{fmt(ctx['daily_added'].get(name, 0))}  /  −{fmt(ctx['daily_deleted'].get(name, 0))}", 11, C["muted"], "middle")
        body += fade(part, dly + 0.7, 0.6)
    return svg_doc(w, h, "Daily commits podium", body, defs)



def svg_punchcard(ctx):
    punch = ctx["punch"]
    total = sum(punch.values()) or 1
    mx = max(punch.values(), default=1) or 1
    days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    pad, label_w, top, row_h = 28, 44, 70, 30
    x0, x1 = pad + label_w, W - pad
    colw = (x1 - x0) / 24
    h = top + 7 * row_h + 62

    body = panel(W, h)
    body += T(28, 38, f"WHEN WE COMMIT  ·  {ctx['tz_label']}", 11, C["muted"], bold=True, extra='letter-spacing="2"')
    best = None
    if punch:
        best = max(punch.items(), key=lambda kv: (kv[1], -kv[0][0], -kv[0][1]))
        (bd, bh), bc = best
        body += T(W - 28, 38, f"busiest: {days[bd]} {bh:02d}:00  ·  {bc} commits", 12, C["muted"], "end")

    for d in range(7):
        cy = top + d * row_h + row_h / 2
        body += T(pad, cy + 4, days[d], 12, C["muted"])
        for hr in range(24):
            c = punch.get((d, hr), 0)
            cx = x0 + hr * colw + colw / 2
            if c:
                r = 2.5 + 11 * math.sqrt(c / mx)
                body += pop_circle(f"{cx:.1f}", f"{cy:.1f}", f"{r:.1f}", C["accent"], hr * 0.02 + d * 0.05,
                                   f'fill-opacity="{0.35 + 0.65 * math.sqrt(c / mx):.2f}"')
                if best and (d, hr) == best[0]:  # busiest slot sends out slow pings
                    body += ring_pulse(f"{cx:.1f}", f"{cy:.1f}", f"{r:.1f}", f"{r + 14:.1f}", C["accent2"], 2.4, 1.6, 1.5, 0.9)
                    body += ring_pulse(f"{cx:.1f}", f"{cy:.1f}", f"{r:.1f}", f"{r + 14:.1f}", C["accent2"], 2.4, 2.8, 1.5, 0.9)
            else:
                body += f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="1.6" fill="{C["line"]}"/>'

    ay = top + 7 * row_h + 18
    for hr in range(0, 24, 3):
        body += T(x0 + hr * colw + colw / 2, ay, f"{hr:02d}", 11, C["muted"], "middle")

    late = sum(c for (d, hr), c in punch.items() if hr >= 18 or hr < 6)
    wkend = sum(c for (d, hr), c in punch.items() if d >= 5)
    body += fu(
        T(
            W / 2, h - 16,
            f"{late / total:.0%} of commits between 18:00 and 06:00  ·  {wkend / total:.0%} on weekends",
            12, C["muted"], "middle",
        ),
        1.4,
    )
    return svg_doc(W, h, "Commits by weekday and hour", body)


# ──────────────────────────────────────────────────────────────────────────────
# SVG: contribution heatmap
# ──────────────────────────────────────────────────────────────────────────────


def svg_matrix(ctx):
    people = ctx["people"]
    n = max(len(people), 1)
    pad, label_w, total_w = 28, 200, 84
    colw = min(120.0, (W - 2 * pad - label_w - total_w) / n)
    head_h, row_h, foot_h = 70, 50, 52
    h = head_h + len(REPOS) * row_h + foot_h + 8
    rows = ctx["repo_rows"]
    mx = max((rows.get(r, {}).get(p, 0) for r in REPOS for p in people), default=1) or 1
    gx = pad + label_w
    chars = max(6, int((colw - 8) / 6.6))

    body = panel(W, h)
    body += T(28, 38, "CONTRIBUTION HEATMAP  ·  COMMITS PER REPO", 11, C["muted"], bold=True, extra='letter-spacing="2"')

    for j, p in enumerate(people):
        cx = gx + j * colw + colw / 2
        body += f'<circle cx="{cx:.1f}" cy="{head_h - 22}" r="4" fill="{ctx["color"][p]}"/>'
        body += T(cx, head_h - 4, trunc(p, chars), 11, C["text"], "middle", mono=True)
    body += T(W - pad, head_h - 4, "TOTAL", 10, C["muted"], "end", bold=True, extra='letter-spacing="2"')

    for i, repo in enumerate(REPOS):
        y = head_h + i * row_h
        meta = REPO_META.get(repo, {})
        body += T(pad, y + 22, trunc(repo, 24), 14, C["text"], bold=True, mono=True)
        body += T(pad, y + 38, meta.get("language", ""), 11, C["muted"])
        for j, p in enumerate(people):
            c = rows.get(repo, {}).get(p, 0)
            x = gx + j * colw + 4
            if c:
                op = 0.16 + 0.8 * math.sqrt(c / mx)
                cell = (
                    f'<rect x="{x:.1f}" y="{y + 4}" width="{colw - 8:.1f}" height="{row_h - 8}" rx="9" '
                    f'fill="{ctx["color"][p]}" fill-opacity="{op:.2f}"/>'
                    + T(x + (colw - 8) / 2, y + row_h / 2 + 5, c, 15, C["text"], "middle", bold=True)
                )
            else:
                cell = (
                    f'<rect x="{x:.1f}" y="{y + 4}" width="{colw - 8:.1f}" height="{row_h - 8}" rx="9" '
                    f'fill="{C["panel2"]}" fill-opacity=".5"/>'
                    + T(x + (colw - 8) / 2, y + row_h / 2 + 4, "–", 13, C["line"], "middle")
                )
            body += fu(cell, 0.1 + i * 0.07 + j * 0.04)
        body += T(W - pad, y + row_h / 2 + 5, fmt(ctx["repo_totals"].get(repo, 0)), 16, C["text"], "end", bold=True)

    fy = head_h + len(REPOS) * row_h + 14
    body += f'<line x1="{pad}" x2="{W - pad}" y1="{fy}" y2="{fy}" stroke="{C["line"]}"/>'
    body += T(pad, fy + 26, "TOTAL", 10, C["muted"], bold=True, extra='letter-spacing="2"')
    for j, p in enumerate(people):
        body += T(gx + j * colw + colw / 2, fy + 26, fmt(ctx["by_person"][p]), 13, ctx["color"][p], "middle", bold=True)
    body += T(W - pad, fy + 26, fmt(ctx["total_commits"]), 15, C["accent"], "end", bold=True)

    # a faint scanner line sweeps the grid so the heatmap feels alive
    gh = len(REPOS) * row_h
    body += (
        f'<rect x="{gx}" y="{head_h}" width="3" height="{gh}" rx="1.5" fill="{C["accent2"]}" opacity="0">'
        + f'<animateTransform attributeName="transform" type="translate" values="0 0;{colw * len(people) - 3:.1f} 0" dur="5s" begin="2s" repeatCount="indefinite"/>'
        + loop("opacity", "0;.5;.5;0", 5, 2, "0;.1;.9;1")
        + "</rect>"
    )
    return svg_doc(W, h, "Contribution heatmap: commits per repository and contributor", body)


# ──────────────────────────────────────────────────────────────────────────────
# SVG: repo cards
# ──────────────────────────────────────────────────────────────────────────────


def svg_calendar(ctx):
    """A compact 26-week calendar; UTC matches the daily leaderboard."""
    days = ctx["days"]
    today = datetime.now(timezone.utc).date()
    first = min((d for d in days if d <= today), default=today)
    n = min(26, max(16, (today - first).days // 7 + 2))
    monday = today - timedelta(days=today.weekday())
    start = monday - timedelta(weeks=n - 1)
    x0, top, cell, row = 62, 70, (W - 94) / n, 23
    h = 260
    body = panel(W, h)
    body += T(28, 31, "COMMIT CALENDAR", 11, C["muted"], bold=True, extra='letter-spacing="2"')
    body += T(W - 28, 31, "UTC · current branches", 11, C["muted"], anchor="end")
    max_count = max((v for d, v in days.items() if start <= d <= today), default=1) or 1
    for row_index, label in ((0, "M"), (2, "W"), (4, "F"), (6, "S")):
        body += T(36, top + row_index * row + 12, label, 10, C["muted"], anchor="middle")
    prev_month = None
    for col in range(n):
        week = start + timedelta(weeks=col)
        x = x0 + col * cell
        if week.month != prev_month:
            body += T(x, 55, week.strftime("%b"), 10, C["muted"])
            prev_month = week.month
        for day in range(7):
            date = week + timedelta(days=day)
            if date > today:
                continue
            count = days.get(date, 0)
            color = C["panel2"] if not count else C["accent"]
            op = 1 if not count else 0.25 + 0.75 * math.sqrt(count / max_count)
            dly = col * 0.03 + day * 0.012
            body += (f'<rect x="{x:.1f}" y="{top + day * row}" width="{cell - 4:.1f}" height="18" rx="4" '
                     f'fill="{color}" fill-opacity="{op:.2f}">'
                     + smil("fill-opacity", 0, f"{op:.2f}", dly, 0.5, False)
                     + f"<title>{date}: {count} commits</title></rect>")
            if date == today:  # today is outlined, not blinking
                body += (f'<rect x="{x - 1.5:.1f}" y="{top + day * row - 1.5}" width="{cell - 1:.1f}" height="21" rx="5.5" '
                         f'fill="none" stroke="{C["accent2"]}" stroke-width="1.5"/>')
    body += T(28, 248, "Brighter = more commits", 10, C["muted"])
    return svg_doc(W, h, "UTC commit calendar", body)


def svg_repos(ctx):
    gap = 20
    cw = (W - gap) / 2
    ch = 158
    rows_n = math.ceil(len(REPOS) / 2)
    people = ctx["people"]
    has_others = any(l not in people for r in ctx["repo_rows"].values() for l in r)
    legend_items = [(p, ctx["color"][p]) for p in people] + ([("others", OTHERS_COLOR)] if has_others else [])
    legend, legend_rows = legend_flow(legend_items, x=6, y=0, max_w=W - 6)
    legend_top = rows_n * ch + (rows_n - 1) * gap + 22
    h = legend_top + (legend_rows - 1) * 22 + 26
    now = datetime.now(timezone.utc)

    defs, body = "", ""
    for i, repo in enumerate(REPOS):
        meta = REPO_META.get(repo, {"language": "–", "desc": ""})
        cw = W if i == len(REPOS) - 1 and len(REPOS) % 2 else (W - gap) / 2
        x = (i % 2) * ((W - gap) / 2 + gap)
        y = (i // 2) * (ch + gap)
        lang = meta["language"]
        lcol = LANG_COLORS.get(lang, C["muted"] if lang in ("–", "", None) else C["accent"])
        total = ctx["repo_totals"].get(repo, 0)
        desc = textwrap.wrap(meta["desc"].replace("`", ""), 60) or [""]
        if len(desc) > 2:
            desc = [desc[0], trunc(" ".join(desc[1:]), 60)]

        by = ch - 44
        defs += f'<clipPath id="rc{i}"><rect x="20" y="{by}" width="{cw - 40:.1f}" height="6" rx="3"/></clipPath>'

        last = ctx["repo_last"].get(repo)
        pulse = ""
        if last:
            age = (now - last).days
            dot = C["good"] if age <= 7 else (C["gold"] if age <= 30 else C["muted"])
            last_txt = f"last commit {ago(last, now)}"
            if age <= 7:
                pulse = ""
        else:
            dot, last_txt = C["line"], "no commits"

        inner = (
            f'<rect x=".5" y=".5" width="{cw - 1:.1f}" height="{ch - 1}" rx="16" fill="{C["panel"]}" stroke="{C["line"]}"/>'
            f'<circle cx="26" cy="30" r="5" fill="{lcol}"/>'
            + T(38, 34, "no language data" if lang in ("–", "", None) else lang, 12, C["muted"])
            + T(cw - 20, 34, f"{total} {'commit' if total == 1 else 'commits'}", 12, C["muted"], "end")
            + T(20, 62, trunc(repo, 26), 18, C["text"], bold=True, mono=True)
        )
        for k, line in enumerate(desc):
            inner += T(20, 84 + k * 17, line, 12.5, C["muted"])

        authors = sorted(ctx["repo_rows"].get(repo, {}).items(), key=lambda kv: -kv[1])
        segs, others = [], 0
        for login, c in authors:
            if login in ctx["color"]:
                segs.append((ctx["color"][login], c))
            else:
                others += c
        if others:
            segs.append((OTHERS_COLOR, others))
        inner += f'<rect x="20" y="{by}" width="{cw - 40:.1f}" height="6" rx="3" fill="{C["panel2"]}"/>'
        if total:
            inner += f'<g clip-path="url(#rc{i})">'
            sx, t = 20.0, i * 0.08 + 0.25
            for col, c in segs:  # segments grow one after another, left to right
                sw = (cw - 40) * c / total
                inner += grow_rect(f"{sx:.2f}", by, f"{sw + 0.5:.2f}", 6, 0, col, t)
                t += 0.9 * c / total
                sx += sw
            inner += "</g>"

        series = [ctx["repo_weeks"].get(repo, {}).get(week_of(now) - timedelta(weeks=k), 0) for k in reversed(range(8))]
        peak = max(series) or 1
        for k, value in enumerate(series):
            bh = max(2, 14 * value / peak)
            inner += rise_rect(f"{cw - 93 + k * 9:.1f}", f"{ch - 13 - bh:.1f}", 6, f"{bh:.1f}", 2, C["accent"] if value else C["line"], 0.5 + i * 0.08 + k * 0.05, "", 0.6)
        inner += pulse + f'<circle cx="26" cy="{ch - 18}" r="3.5" fill="{dot}"/>' + T(36, ch - 14, last_txt, 11.5, C["muted"])
        body += f'<g transform="translate({x:.1f},{y:.1f})">{fu(inner, i * 0.08)}</g>'

    body += f'<rect x="0" y="{legend_top - 7}" width="{W}" height="{h - legend_top + 7}" rx="10" fill="{C["panel"]}"/>'
    body += fu(f'<g transform="translate(0,{legend_top})">{legend}</g>', 0.6)
    return svg_doc(W, h, "Repositories", body, defs)


# ──────────────────────────────────────────────────────────────────────────────
# README
# ──────────────────────────────────────────────────────────────────────────────


def shield(label, msg, color, link=None):
    def e(s):
        return quote(s.replace("-", "--").replace("_", "__").replace(" ", "_"), safe="_-")

    url = f"https://img.shields.io/badge/{e(label)}-{e(msg)}-{color}?style=flat-square&labelColor=222222"
    img = f"![{label}: {msg}]({url})"
    return f"[{img}]({link})" if link else img


def asset_url(name, rev):
    base = ASSET_BASE_URL
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not base and os.environ.get("GITHUB_ACTIONS") == "true" and repo:
        rel = os.path.relpath(ASSETS_DIR).replace(os.sep, "/")
        base = f"https://raw.githubusercontent.com/{repo}/{os.environ.get('GITHUB_REF_NAME', 'main')}/{rel}"
    if base:
        return f"{base}/{name}?v={rev}"
    rel = os.path.relpath(ASSETS_DIR, os.path.dirname(os.path.abspath(README_PATH))).replace(os.sep, "/")
    return f"{rel}/{name}"


TS_RE = re.compile(r"^<sub>Last updated:.*$", re.M)


def dashboard_url():
    """Public URL of the Pages dashboard. Override with DASHBOARD_URL if yours differs."""
    explicit = os.environ.get("DASHBOARD_URL", "").strip()
    if explicit:
        return explicit.rstrip("/") + "/"
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" in repo:
        owner, name = repo.split("/", 1)
        return f"https://{owner.lower()}.github.io/{name}/"
    return f"https://{ORG.lower()}.github.io/.github/"


LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")


def person_color(i):
    if i < len(PERSON_COLORS):
        return PERSON_COLORS[i]
    return f"hsl({(i * 137) % 360} 70% 65%)"  # golden-angle hues so extra people stay distinguishable


def build_data(ctx):
    """Everything the interactive dashboard needs, as plain JSON-able data (public repos only)."""
    names = ctx["names"]
    pidx = {n: i for i, n in enumerate(names)}
    ridx = {r: i for i, r in enumerate(REPOS)}
    commits = []
    for repo, lst in ctx["raw_commits"].items():
        if repo not in ridx:
            continue
        refs = COMMIT_REFS.get(repo) or []
        if refs:
            for sha, login, when in refs:
                if login in pidx:
                    commits.append([pidx[login], ridx[repo], int(when.timestamp()), sha, COMMIT_MSGS.get((repo, sha), "")])
        else:  # demo mode / no SHA information
            for login, when in lst:
                if login in pidx:
                    commits.append([pidx[login], ridx[repo], int(when.timestamp()), "", ""])
    commits.sort(key=lambda c: -c[2])
    lines = {}
    for repo, per in ctx["line_stats"].items():
        if repo not in ridx:
            continue
        for login, v in per.items():
            if login in pidx:
                lines.setdefault(str(ridx[repo]), {})[str(pidx[login])] = [v["added"], v["deleted"]]
    return {
        "org": ORG,
        "version": __version__,
        "generated": int(datetime.now(timezone.utc).timestamp()),
        "tz": ctx["tz_label"],
        "source_lines": ctx.get("source_lines"),
        "people": [{"login": n, "color": person_color(i), "commits": ctx["by_person"][n]} for i, n in enumerate(names)],
        "repos": [
            {
                "name": r,
                "desc": REPO_META.get(r, {}).get("desc", ""),
                "language": REPO_META.get(r, {}).get("language", "–"),
                "url": f"https://github.com/{ORG}/{r}",
            }
            for r in REPOS
        ],
        "commits": commits,
        "lines": lines,
    }


def build_dashboard(data):
    with open(TEMPLATE_PATH, encoding="utf-8") as f:
        tpl = f.read()
    marker = "/*__DATA__*/null"
    if marker not in tpl:
        raise RuntimeError("dashboard.html lost its data placeholder")
    # "<" is escaped so commit messages can never close the <script> tag
    blob = json.dumps(data, separators=(",", ":"), ensure_ascii=False).replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    return tpl.replace(marker, blob, 1)


def build_readme(ctx, rev):
    dash = dashboard_url()

    def img(name, alt, link=True):
        tag = f'<img src="{asset_url(name, rev)}" alt="{esc(alt)}" width="100%">'
        return f'<a href="{esc(dash)}" title="Open the interactive dashboard">{tag}</a>' if link else tag

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    badges = " ".join(
        [
            shield("Dashboard", "open interactive version", "F6821F", dash),
            shield("README", "AI-assisted", "FBAD41", "#ai-disclosure"),
        ]
    )

    # accessible / searchable tables
    def user_link(name):
        return f"[{name}](https://github.com/{name})" if LOGIN_RE.match(name) else esc(name)

    lb = "| # | Contributor | Commits | Repos | Added | Deleted | Net |\n|:-:|---|--:|:-:|--:|--:|--:|\n"
    for i, (name, cnt) in enumerate(ctx["ranked"], 1):
        a, d = ctx["added"].get(name, 0), ctx["deleted"].get(name, 0)
        lb += f"| {i} | {user_link(name)} | {cnt} | {len(ctx['person_repos'][name])}/{len(REPOS)} | {a:,} | {d:,} | {a - d:,} |\n"

    names = ctx["names"]
    mt = "| Repository | " + " | ".join(names) + " | Total |\n|---|" + "|".join([":-:"] * len(names)) + "|:-:|\n"
    for repo in REPOS:
        cells = [str(ctx["repo_rows"].get(repo, {}).get(n, 0) or "–") for n in names]
        mt += f"| {repo} | " + " | ".join(cells) + f" | **{ctx['repo_totals'].get(repo, 0)}** |\n"

    daily = "| # | Contributor | Commits | Added | Deleted |\n|:-:|---|--:|--:|--:|\n"
    for i, (name, count) in enumerate(sorted(ctx["daily_commits"].items(), key=lambda x: (-x[1], x[0].lower())), 1):
        daily += f"| {i} | {esc(name)} | {count} | {ctx['daily_added'][name]:,} | {ctx['daily_deleted'][name]:,} |\n"
    if not ctx["daily_commits"]:
        daily += "| – | No commits today | 0 | 0 | 0 |\n"

    links = " · ".join(f"[`{r}`](https://github.com/{ORG}/{r})" for r in REPOS)

    # expandable contributor cards (the most interactivity a README allows: <details>)
    total = max(1, ctx["total_commits"])
    now_dt = datetime.now(timezone.utc)
    cards = []
    for name, cnt in ctx["ranked"]:
        avatar = f'<img src="https://github.com/{quote(name)}.png?size=40" width="20" height="20" align="absmiddle"> ' if LOGIN_RE.match(name) else ""
        repos_in = ", ".join(f"`{r}` ({ctx['repo_rows'][r][name]})" for r in REPOS if ctx["repo_rows"].get(r, {}).get(name)) or "–"
        last = ago(ctx["last_seen"][name], now_dt) if name in ctx.get("last_seen", {}) else "–"
        a, d = ctx["added"].get(name, 0), ctx["deleted"].get(name, 0)
        cards.append(
            f"<details>\n<summary>{avatar}<b>{esc(name)}</b> · {cnt} commits ({cnt * 100 / total:.0f}%)</summary>\n\n"
            f"- **Repos:** {repos_in}\n- **Last commit:** {last}\n- **Lines (historical):** +{a:,} / −{d:,}\n- **Profile:** {user_link(name)}\n\n</details>"
        )
    contributor_cards = "\n".join(cards)

    repo_cards = []
    for r in REPOS:
        meta = REPO_META.get(r, {})
        rows = sorted(ctx["repo_rows"].get(r, {}).items(), key=lambda kv: (-kv[1], kv[0].lower()))[:3]
        top = ", ".join(f"{esc(n)} ({c})" for n, c in rows) or "–"
        last = ago(ctx["repo_last"][r], now_dt) if r in ctx["repo_last"] else "no commits"
        base = f"https://github.com/{ORG}/{r}"
        repo_cards.append(
            f"<details>\n<summary><b>{esc(r)}</b> · {esc(meta.get('language', '–'))} · {ctx['repo_totals'].get(r, 0)} commits · last {last}</summary>\n\n"
            f"{esc(meta.get('desc', ''))}\n\n- **Top contributors:** {top}\n- **Links:** [code]({base}) · [commits]({base}/commits) · [issues]({base}/issues) · [pull requests]({base}/pulls)\n\n</details>"
        )
    repo_card_block = "\n".join(repo_cards)

    return f"""<div align="center">

{img("banner.svg", f"{ORG} — smart home security course project", link=False)}

{badges}

</div>

<br>

{img("stats.svg", "Key statistics")}

> Charts here are static images (GitHub strips scripts from READMEs). For filters, tooltips and search, open the **[interactive dashboard]({dash})**.

## Contributors

{img("leaderboard.svg", "Commits by contributor")}

<details>
<summary>Contributor details</summary>

<br>

{contributor_cards}

</details>

## Activity

{img("activity.svg", "Daily commits over the last 28 days, UTC")}

## Repositories

{img("repos.svg", "Repository overview")}

<details>
<summary>Repository details</summary>

<br>

Public repositories of this organization are discovered automatically (the .github profile repo is excluded). Commits on all current branches count once per repository; deleted branches and external forks are excluded.

{links}

<br>

{repo_card_block}

</details>

<details>
<summary>Raw numbers (text version of the charts above)</summary>

<br>

### Daily leaderboard

UTC day: {ctx["today"]}. Ranked by commits; added/deleted figures are historical changes, not current source lines, and exclude the bundled Azure theme.
Updated every 6 hours. Commit author dates and first-parent diffs are used.

{daily}

**Current source lines:** {fmt(ctx["source_lines"]) if ctx.get("source_lines") is not None else "not calculated"} nonblank lines in recognized source files on the public repositories’ default branches. This includes comments, counts each file location, and excludes the `.github` repo, Azure theme files, common dependency/build/generated folders, minified files, binaries, non-UTF-8 files and files over 1 MB.

**Added / Deleted / Net below are historical commit changes**, not the current source-line count. They exclude `azure.tcl` and `theme/` in TKinter-application and can include repeated edits and merge diffs.

{lb}
{mt}
</details>

---

{AI_DISCLOSURE.rstrip()}

---

<sub>Last updated: {now} · auto-generated every 6 hours by a GitHub Action · generator V{__version__}</sub>
"""


# ──────────────────────────────────────────────────────────────────────────────
# Output
# ──────────────────────────────────────────────────────────────────────────────


def write_if_changed(path, content, ignore=None):
    """Write file unless nothing but the ignored part changed. Returns True if written."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            old = f.read()
        norm = (lambda s: ignore.sub("", s)) if ignore else (lambda s: s)
        if norm(old) == norm(content):
            return False
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)
    return True


def render_all(ctx, use_avatars=True):
    avatars = {}
    if use_avatars:
        daily_top = sorted(ctx["daily_commits"], key=lambda p: (-ctx["daily_commits"][p], p.casefold()))[:3]
        for p in dict.fromkeys(ctx["people"] + daily_top):
            avatars[p] = get_avatar(p)
        print(f"🖼️  avatars: {sum(1 for v in avatars.values() if v)}/{len(avatars)} fetched")

    files = {
        "banner.svg": svg_banner(ctx),
        "stats.svg": svg_stats(ctx),
        "leaderboard.svg": svg_leaderboard(ctx, avatars),
        "activity.svg": svg_activity(ctx),
        "repos.svg": svg_repos(ctx),
    }
    rev = hashlib.sha1("".join(files[k] for k in sorted(files)).encode()).hexdigest()[:8]

    changed = False
    for name, content in files.items():
        changed |= write_if_changed(os.path.join(ASSETS_DIR, name), content)
    changed |= write_if_changed(README_PATH, build_readme(ctx, rev), ignore=TS_RE)
    # Interactive dashboard: not committed, the workflow publishes SITE_DIR to GitHub Pages.
    data = build_data(ctx)
    os.makedirs(SITE_DIR, exist_ok=True)
    with open(os.path.join(SITE_DIR, "index.html"), "w", encoding="utf-8", newline="\n") as f:
        f.write(build_dashboard(data))
    open(os.path.join(SITE_DIR, ".nojekyll"), "w").close()
    print(f"🧭 Dashboard written to {SITE_DIR}/index.html ({len(data['commits'])} commits)")
    print("✅ Wrote README + SVGs" if changed else "ℹ️  Nothing changed besides the timestamp, left files untouched.")
    return changed


def commit_changes():
    def run(*cmd):
        subprocess.run(cmd, check=True)

    run("git", "config", "user.name", "github-actions[bot]")
    run("git", "config", "user.email", "github-actions[bot]@users.noreply.github.com")
    run("git", "add", README_PATH, ASSETS_DIR)
    if subprocess.run(["git", "diff", "--cached", "--quiet"]).returncode == 0:
        print("ℹ️  No changes to commit.")
        return
    run("git", "commit", "-m", f"docs: update contributor stats (generator V{__version__}) [skip ci]")
    run("git", "pull", "--rebase", "--autostash")  # a push-triggered run may race a scheduled one
    run("git", "push")
    print("✅ Pushed changes.")


def main():
    global README_PATH, ASSETS_DIR, SITE_DIR

    ap = argparse.ArgumentParser(description="Generate the org stats README.")
    ap.add_argument("--demo", action="store_true", help="use synthetic data, no API calls, no git")
    ap.add_argument("--out", help="output directory (README.md + assets/)")
    ap.add_argument("--no-avatars", action="store_true", help="skip avatar downloads")
    args = ap.parse_args()

    if args.out:
        README_PATH = os.path.join(args.out, "README.md")
        ASSETS_DIR = os.path.join(args.out, "assets")
        SITE_DIR = os.path.join(args.out, "site")

    daily_lines = {}
    source_lines = 0
    if args.demo:
        repo_commits, line_stats = demo_data()
        source_lines = 184  # synthetic example, not an actual repository count
    else:
        repo_commits, line_stats = {}, {}
        try:
            REPOS[:] = discover_repos()
            for repo in REPOS:
                print(f"🔍 Fetching {repo}...")
                commits = [] if REPO_META[repo]["empty"] else get_commits(repo)
                repo_commits[repo] = commits
                print(f"   {len(commits)} commits")
                repo_source = count_current_source(repo)
                source_lines += repo_source
                print(f"   {repo_source} current nonblank source lines")
                ls, daily_ls = get_line_stats(repo)
                line_stats[repo] = ls
                daily_lines[repo] = daily_ls
                print(f"   line stats: {'yes' if ls else 'pending'}")
        except (RateLimited, RuntimeError, requests.RequestException) as e:
            sys.exit(f"❌ Failed to collect complete stats: {e}. Not writing partial stats.")

        if not any(repo_commits.values()):
            sys.exit("❌ Got zero commits from every repo (wrong org/token/permissions?). Not overwriting the README.")

    ctx = analyse(repo_commits, line_stats, daily_lines)
    ctx["source_lines"] = source_lines
    render_all(ctx, use_avatars=not args.no_avatars)

    print("\n🏆 Leaderboard:")
    for i, (name, count) in enumerate(ctx["ranked"], 1):
        print(f"   {i}. {name} — {count} commits")

    if TOKEN and not args.demo:
        commit_changes()
    else:
        print(f"ℹ️  No git push (demo or no GITHUB_TOKEN). Review {README_PATH} manually.")


if __name__ == "__main__":
    main()
