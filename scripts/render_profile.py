#!/usr/bin/env python3
"""Render the profile README's images in davisbuilds.net's Signal hardware style.

Writes SVGs to profile/, each in a light and a dark variant for the README's
<picture> elements: a masthead, a GitHub readout, and the workshop panels. An SVG
shown as an image can't hold links, so each workshop row and card is its own
image, stacked edge to edge, and the README block that links them is rewritten
from the same project list.

The readout reads the same public contribution calendar GitHub draws on the
profile page, so its totals, streaks, and best day agree with the graph below
it. (The GraphQL contributionsCollection API reports fewer contributions than
that calendar for this account, so it is not used.) Languages and repository
counts come from public, non-fork repositories through the REST API. The
workshop's created and last-signal dates come from the same listing.

GitHub strips CSS and web fonts from READMEs, so each SVG embeds its own fonts,
instanced from the site's variable fonts and subset to the characters it uses.
Motion is CSS inside the SVG too. It sits behind prefers-reduced-motion, and the
markup without it is a complete still, for that and for anything that won't animate.

Needs fontTools and brotli: uv run --with fonttools --with brotli python ...
A calendar that fails its parse control, or a workshop project that isn't a
public repository, exits 1 without writing anything.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import functools
import html
import io
import json
import os
import re
import sys
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from fontTools import subset
from fontTools.ttLib import TTFont
from fontTools.varLib import instancer

ROOT = Path(__file__).resolve().parents[1]
FONTS = ROOT / "assets" / "fonts"
OUT = ROOT / "profile"
README = ROOT / "README.md"
SITE = "https://davisbuilds.net"
USER = "davisbuilds"
CALENDAR_URL = f"https://github.com/users/{USER}/contributions"
API = "https://api.github.com"
# WHY: markup and build files say little about what the code is written in.
IGNORED_LANGUAGES = {"HTML", "CSS", "Shell", "Dockerfile", "Makefile"}
WIDTH = 840

# WHY: copied from davisbuilds.net src/styles/tokens.css so the profile matches the site.
THEMES = {
    "light": {
        "chassis": "#ebe9e3",
        "panel": "#f6f5f1",
        "recess": "#e2dfd7",
        "ink": "#16181a",
        "muted": "#595c63",
        "line": "#d3cfc5",
        "signal": "#c93c11",
        "ok": "#147a52",
        "oled_bg": "#111316",
        "oled_fg": "#eef2ee",
        "oled_muted": "#93a09d",
        "oled_line": "#252a30",
        "oled_ok": "#32d694",
        "oled_signal": "#ff6234",
        "cell_empty": "#e2dfd7",
        "agent": "#f04a18",
        "agent_dark": "#b9360e",
        "agent_hi": "#ffb27a",
    },
    "dark": {
        "chassis": "#151619",
        "panel": "#1d1f23",
        "recess": "#111215",
        "ink": "#eeeff1",
        "muted": "#989da7",
        "line": "#2d3037",
        "signal": "#ff6b3d",
        "ok": "#32d694",
        "oled_bg": "#090b0d",
        "oled_fg": "#eef3ee",
        "oled_muted": "#8a9894",
        "oled_line": "#20242a",
        "oled_ok": "#32d694",
        "oled_signal": "#ff6234",
        "cell_empty": "#282b32",
        "agent": "#ff6234",
        "agent_dark": "#c44a22",
        "agent_hi": "#ffc39a",
    },
}

FACES = {
    "display": ("Bricolage Display", "bricolage-grotesque.woff2", {"wght": 700}),
    "sub": ("Bricolage Sub", "bricolage-grotesque.woff2", {"wght": 500}),
    "mono": ("JetBrains Mono", "jetbrains-mono.woff2", {"wght": 450}),
    "mono-bold": ("JetBrains Mono Bold", "jetbrains-mono.woff2", {"wght": 700}),
    "part": ("Bricolage Part", "bricolage-grotesque.woff2", {"wght": 600}),
    "read": ("Newsreader Read", "newsreader.woff2", {"wght": 400, "opsz": 14}),
}

FOLDER_PATH = "M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7z"


@dataclass
class Day:
    date: dt.date
    count: int
    level: int


@dataclass
class Calendar:
    days: list[Day]
    total: int


def fetch(url: str, token: str | None = None) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": f"{USER}-profile-renderer"})
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read()


def parse_calendar(page: str) -> Calendar:
    """Parse GitHub's contribution calendar fragment.

    Each cell carries data-date, data-level (GitHub's own 0-4 shading) and an
    id that a <tool-tip> names with the day's count. The page also states the
    year's total; a parse whose days don't sum to it is rejected rather than
    rendered, so a markup change can't quietly produce wrong numbers.
    """
    cells = re.findall(
        r'<td[^>]*?data-date="(\d{4}-\d{2}-\d{2})"[^>]*?id="([^"]+)"[^>]*?data-level="(\d)"', page
    )
    tips = dict(re.findall(r'<tool-tip[^>]*?for="([^"]+)"[^>]*>([^<]*)</tool-tip>', page))
    days = []
    for date, cell_id, level in cells:
        match = re.match(r"(\d[\d,]*|No) contributions?", tips.get(cell_id, ""))
        if not match:
            raise ValueError(f"no count for {date}")
        count = 0 if match.group(1) == "No" else int(match.group(1).replace(",", ""))
        days.append(Day(dt.date.fromisoformat(date), count, int(level)))
    days.sort(key=lambda d: d.date)
    stated = re.search(r"([\d,]+)\s+contributions?\s+in the last year", page)
    if not stated:
        raise ValueError("calendar states no yearly total")
    total = int(stated.group(1).replace(",", ""))
    if len(days) < 365:
        raise ValueError(f"calendar has {len(days)} days, expected a year")
    if sum(d.count for d in days) != total:
        raise ValueError(f"days sum to {sum(d.count for d in days)}, calendar states {total}")
    return Calendar(days, total)


@dataclass
class Streak:
    length: int
    start: dt.date | None
    end: dt.date | None


def longest_streak(days: list[Day]) -> Streak:
    best, run, start = Streak(0, None, None), 0, None
    for day in days:
        if day.count:
            run, start = run + 1, start or day.date
            if run > best.length:
                best = Streak(run, start, day.date)
        else:
            run, start = 0, None
    return best


def current_streak(days: list[Day]) -> Streak:
    # WHY: today may simply not have contributions yet, so it doesn't break a streak.
    tail = days[:-1] if days and days[-1].count == 0 else days
    run = 0
    for day in reversed(tail):
        if not day.count:
            break
        run += 1
    if not run:
        return Streak(0, None, None)
    return Streak(run, tail[-run].date, tail[-1].date)


@dataclass
class Repos:
    public: int
    stars: int
    followers: int
    languages: list[tuple[str, float]]
    signals: dict[str, tuple[dt.date, dt.date]]


def list_repos(token: str | None) -> list[dict]:
    repos: list[dict] = []
    page = 1
    while True:
        batch = json.loads(fetch(f"{API}/users/{USER}/repos?type=owner&per_page=100&page={page}", token))
        repos += batch
        if len(batch) < 100:
            return repos
        page += 1


def read_repos(token: str | None) -> Repos:
    user = json.loads(fetch(f"{API}/users/{USER}", token))
    repos = list_repos(token)
    own = [r for r in repos if not r["fork"] and not r["archived"]]
    totals: dict[str, int] = {}
    for repo in own:
        for name, size in json.loads(fetch(repo["languages_url"], token)).items():
            if name not in IGNORED_LANGUAGES:
                totals[name] = totals.get(name, 0) + size
    whole = sum(totals.values()) or 1
    ranked = sorted(totals.items(), key=lambda kv: -kv[1])
    top = [(name, size / whole) for name, size in ranked[:6]]
    rest = 1 - sum(share for _, share in top)
    if rest > 0.0005:
        top.append(("Other", rest))
    return Repos(
        public=len(own),
        stars=sum(r["stargazers_count"] for r in own),
        followers=user["followers"],
        languages=top,
        signals={r["name"]: (dt.date.fromisoformat(r["created_at"][:10]), dt.date.fromisoformat(r["pushed_at"][:10]))
                 for r in repos if not r["private"]},
    )


@functools.cache
def instance(face: str) -> bytes:
    _, source, location = FACES[face]
    # WHY: a recalculated timestamp changes every image's bytes on every run.
    font = TTFont(FONTS / source, recalcTimestamp=False)
    font = instancer.instantiateVariableFont(font, location)
    buffer = io.BytesIO()
    font.flavor = None
    font.save(buffer)
    return buffer.getvalue()


def load(face: str) -> TTFont:
    return TTFont(io.BytesIO(instance(face)), recalcTimestamp=False)


def text_width(text: str, face: str, size: float) -> float:
    font = load(face)
    cmap, metrics = font.getBestCmap(), font["hmtx"]
    return sum(metrics[cmap[ord(c)]][0] for c in text) * size / font["head"].unitsPerEm


def wrap(text: str, face: str, size: float, width: float, limit: int = 2) -> list[str]:
    lines: list[str] = []
    for word in text.split():
        joined = f"{lines[-1]} {word}" if lines else word
        if lines and text_width(joined, face, size) <= width:
            lines[-1] = joined
        else:
            lines.append(word)
    if len(lines) > limit:
        raise ValueError(f"needs more than {limit} lines: {text}")
    return lines


def font_face(face: str, text: str) -> str:
    family = FACES[face][0]
    font = load(face)
    options = subset.Options()
    options.flavor = "woff2"
    options.layout_features = ["kern", "liga", "tnum"]
    options.name_IDs = []
    subsetter = subset.Subsetter(options)
    subsetter.populate(text=text + " ")
    subsetter.subset(font)
    buffer = io.BytesIO()
    font.flavor = "woff2"
    font.save(buffer)
    data = base64.b64encode(buffer.getvalue()).decode()
    return f"@font-face{{font-family:'{family}';src:url(data:font/woff2;base64,{data}) format('woff2');}}"


class Svg:
    """Collects elements and the text each font must cover."""

    def __init__(self, height: int, theme: dict[str, str], title: str, width: int = WIDTH,
                 edges: str = "tblr", top: int = 0):
        self.height, self.t, self.title = height, theme, title
        self.width, self.edges, self.top = width, edges, top
        self.defs: list[str] = []
        self.parts: list[str] = []
        self.css = ""
        self.text: dict[str, str] = {face: "" for face in FACES}

    def add(self, markup: str) -> None:
        self.parts.append(markup)

    def add_def(self, markup: str) -> None:
        self.defs.append(markup)

    def label(self, x: float, y: float, text: str, anchor: str = "start", fill: str | None = None,
              size: float = 10, upper: bool = True) -> None:
        shown = text.upper() if upper else text
        spacing = ' letter-spacing="0.08em"' if upper else ""
        self.add(self.txt(x, y, shown, "mono", size, fill or self.t["muted"], anchor, spacing))

    def txt(self, x: float, y: float, content: str | list[tuple[str, str | None]], face: str, size: float,
            fill: str, anchor: str = "start", extra: str = "") -> str:
        runs = [(content, None)] if isinstance(content, str) else content
        family = FACES[face][0]
        body = ""
        for run, color in runs:
            self.text[face] += run
            escaped = html.escape(run, quote=False)
            body += f'<tspan fill="{color}">{escaped}</tspan>' if color else escaped
        return (f'<text x="{x}" y="{y}" font-family="\'{family}\'" font-size="{size}" fill="{fill}" '
                f'text-anchor="{anchor}"{extra}>{body}</text>')

    def render(self) -> str:
        faces = "".join(font_face(face, text) for face, text in self.text.items() if text)
        t = self.t
        # WHY: a side that continues into the neighbouring image is pushed off canvas,
        # which hides its border and corners.
        x0 = 0.5 if "l" in self.edges else -20
        x1 = self.width - 0.5 if "r" in self.edges else self.width + 20
        y0 = self.top + 0.5 if "t" in self.edges else -20
        y1 = self.height - 0.5 if "b" in self.edges else self.height + 20
        box = f'x="{x0}" y="{y0}" width="{x1 - x0}" height="{y1 - y0}" rx="16"'
        defs_markup = f'<defs><clipPath id="card"><rect {box}/></clipPath>' + "".join(self.defs) + "</defs>"
        return (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{self.width}" height="{self.height}" '
            f'viewBox="0 0 {self.width} {self.height}" role="img" aria-label="{html.escape(self.title)}">'
            f"<title>{html.escape(self.title)}</title><style>{faces}{self.css}</style>"
            f"{defs_markup}"
            f'<rect {box} fill="{t["panel"]}"/>'
            f'<g clip-path="url(#card)">'
            + "".join(self.parts)
            + "</g>"
            f'<rect {box} fill="none" stroke="{t["line"]}" stroke-width="1"/></svg>\n'
        )


def folder_bar(svg: Svg, path: str, right_text: str, right_fill: str | None = None, right_arrow: bool = False) -> None:
    t = svg.t
    color = right_fill or t["muted"]
    svg.add(
        f'<svg x="20" y="13" width="16" height="16" viewBox="0 0 24 24">'
        f'<path d="{FOLDER_PATH}" fill="none" stroke="{t["agent"]}" stroke-width="1.8" '
        f'stroke-linecap="round" stroke-linejoin="round"/></svg>'
    )
    svg.add(svg.txt(44, 25.5, path, "mono", 12.5, t["muted"]))
    text_x = WIDTH - 35 if right_arrow else WIDTH - 20
    svg.add(svg.txt(text_x, 25.5, right_text, "mono", 11.5, color, anchor="end"))
    if right_arrow:
        svg.add(
            f'<svg x="{WIDTH - 31}" y="15.5" width="12" height="12" viewBox="0 0 24 24">'
            f'<path d="M7 17L17 7M9 7h8v8" fill="none" stroke="{color}" stroke-width="2.1" '
            f'stroke-linecap="round" stroke-linejoin="round"/></svg>'
        )
    svg.add(f'<line x1="0" y1="42.5" x2="{WIDTH}" y2="42.5" stroke="{t["line"]}"/>')


# WHY: the pixel crew is copied from davisbuilds.net src/scripts/intro.ts.
WORKER = ["O......O", "O.OOOO.O", ".OHOOOO.", ".OEOOEO.", ".OOOOOO.", "..DDDD..", "..DDDD.."]
LEGS = ["..D..D..", ".D....D."]
FOREMAN = ["..KKKK..", ".KKKKKK.", "KKKKKKKK", ".OOOOOO.", ".OEOOEO.", ".OOOOOO.", "..OOOO..", ".ODDDDO.", "..DDDD..", "..D..D.."]
GEAR = "M16.4 4.41L17.11 1.73A18.5 18.5 0 0 1 22.89 1.73L23.6 4.41A16 16 0 0 1 28.48 6.43L30.87 5.03A18.5 18.5 0 0 1 34.97 9.13L33.57 11.52A16 16 0 0 1 35.59 16.4L38.27 17.11A18.5 18.5 0 0 1 38.27 22.89L35.59 23.6A16 16 0 0 1 33.57 28.48L34.97 30.87A18.5 18.5 0 0 1 30.87 34.97L28.48 33.57A16 16 0 0 1 23.6 35.59L22.89 38.27A18.5 18.5 0 0 1 17.11 38.27L16.4 35.59A16 16 0 0 1 11.52 33.57L9.13 34.97A18.5 18.5 0 0 1 5.03 30.87L6.43 28.48A16 16 0 0 1 4.41 23.6L1.73 22.89A18.5 18.5 0 0 1 1.73 17.11L4.41 16.4A16 16 0 0 1 6.43 11.52L5.03 9.13A18.5 18.5 0 0 1 9.13 5.03L11.52 6.43A16 16 0 0 1 16.4 4.41Z"


def sprite(t: dict[str, str], rows: list[str], x: float, y: float, p: int) -> str:
    # WHY: anchoring at the feet keeps each sprite on the ground as its pose changes.
    colors = {"O": t["agent"], "D": t["agent_dark"], "H": t["agent_hi"], "K": t["agent_hi"], "E": t["ink"]}
    ox, oy = round(x - 4 * p), round(y - len(rows) * p)
    paths: dict[str, str] = {}
    for j, row in enumerate(rows):
        for i, ch in enumerate(row):
            if ch != ".":
                paths[ch] = paths.get(ch, "") + f"M{ox + i * p} {oy + j * p}h{p}v{p}h-{p}z"
    return '<g shape-rendering="crispEdges">' + "".join(f'<path fill="{colors[c]}" d="{d}"/>' for c, d in paths.items()) + "</g>"


def worker(t: dict[str, str], x: float, y: float, legs: int = 0, p: int = 3) -> str:
    return sprite(t, [*WORKER, LEGS[legs]], x, y, p)


def walker(t: dict[str, str], x: float, y: float, phase: int, p: int = 2) -> str:
    """A worker with both leg frames, which LANE_MOTION alternates."""
    body = sprite(t, WORKER, x, y - p, p)
    legs = "".join(f'<g class="step-{"ab"[(i + phase) % 2]}">{sprite(t, [LEGS[i]], x, y, p)}</g>' for i in (0, 1))
    return body + legs


def foreman(t: dict[str, str], x: float, y: float, ticks: int = 4, p: int = 3) -> str:
    ox, oy = round(x - 4 * p), round(y - len(FOREMAN) * p)
    cx, cy = ox + 9 * p, oy + 3 * p
    board = (f'<g shape-rendering="crispEdges"><rect x="{cx + .5}" y="{cy + .5}" width="12" height="16" fill="{t["panel"]}" stroke="{t["ink"]}"/>'
             f'<rect x="{cx + 4}" y="{cy - 1}" width="5" height="2" fill="{t["ink"]}"/>')
    for i in range(ticks):
        board += f'<rect x="{cx + 3}" y="{cy + 3 + i * 3}" width="7" height="1" fill="{t["signal"]}"/>'
    head, rest = FOREMAN[:7], FOREMAN[7:]
    return (f'<g class="nod">{sprite(t, head, x, y - len(rest) * p, p)}</g>' + sprite(t, rest, x, y, p) + board + "</g>")


def tick(t: dict[str, str], x: float, y: float, css: str = "") -> str:
    attr = f' class="{css}"' if css else ""
    return (f'<path{attr} d="M{x - 5} {y}l3.5 4l7.5 -9" fill="none" stroke="{t["ok"]}" stroke-width="2.4" '
            'stroke-linecap="round" stroke-linejoin="round"/>')


SIGN_OFF_MOTION = """@media (prefers-reduced-motion:no-preference){
.gear{transform-origin:20px 20px;animation:gear 8s ease-in-out infinite}
.nod{animation:nod 8s linear infinite}
.check{animation:check 8s ease-out infinite}
@keyframes gear{0%,88%{transform:rotate(0)}100%{transform:rotate(45deg)}}
@keyframes nod{0%,88%,94%,100%{transform:none}91%{transform:translateY(2px)}}
@keyframes check{0%,88%,96%,100%{transform:none}92%{transform:translateY(-5px)}}
}"""

# WHY: without motion only one leg frame shows, so the still reads as the crew
# part way along the bottom rule.
LANE_MOTION = """.step-b{opacity:0}
@media (prefers-reduced-motion:no-preference){
.lane{animation:lane 11s linear infinite}
.step-a,.step-b{animation:step .5s linear infinite}
.step-b{animation-delay:-.25s}
@keyframes lane{0%{transform:translateX(-100px);opacity:0}5%{opacity:1}60%{transform:translateX(120px);opacity:1}60.01%,100%{transform:translateX(120px);opacity:0}}
@keyframes step{0%,49.9%{opacity:1}50%,100%{opacity:0}}
}"""


def gear_stamp(svg: Svg, x: float, y: float, size: float) -> None:
    t = svg.t
    svg.add(f'<svg x="{x}" y="{y}" width="{size}" height="{size}" viewBox="0 0 40 40" overflow="visible">'
            f'<path class="gear" d="{GEAR}" fill="{t["chassis"]}" stroke="{t["ink"]}" stroke-width="1.9"/></svg>')
    svg.add(svg.txt(x + size / 2, y + size / 2 + size * 0.1, "DG", "display", size * 0.28, t["ink"], "middle",
                    ' letter-spacing="-0.02em"'))


def masthead(theme: dict[str, str]) -> str:
    t = theme
    height = 232
    svg = Svg(height, t, "Hi, I'm Davis. Agent-native builder.")
    folder_bar(svg, "~/davis", "davisbuilds.net", right_fill=t["signal"], right_arrow=True)

    svg.add(svg.txt(24, 114, [("Hi, I'm ", None), ("Davis", t["signal"])], "display", 56, t["ink"],
                    extra=' letter-spacing="-0.03em"'))
    svg.add(svg.txt(26, 150, [("Agent-native ", None), ("builder", t["signal"]), (".", None)], "sub", 22, t["ink"],
                    extra=' letter-spacing="-0.015em"'))

    svg.css = SIGN_OFF_MOTION
    gear_stamp(svg, 756, 56, 54)
    px, pw = 562, 108
    svg.add(
        f'<rect x="{px + 0.5}" y="128.5" width="{pw}" height="26" rx="6" fill="{t["recess"]}" stroke="{t["line"]}"/>'
        f'<circle cx="{px + 11}" cy="137.5" r="2.5" fill="{t["agent"]}"/>'
        f'<rect x="{px + 18}" y="136" width="46" height="3" rx="1.5" fill="{t["ink"]}"/>'
        f'<rect x="{px + 10}" y="144" width="76" height="3" rx="1.5" fill="{t["muted"]}" fill-opacity="0.45"/>'
    )
    svg.add(worker(t, px + 26, 184, 0))
    svg.add(worker(t, px + pw - 26, 184, 1))
    svg.add(foreman(t, 730, 184))
    svg.add(tick(t, 732, 140, "check"))

    top = 184
    svg.add(f'<rect x="0" y="{top}" width="{WIDTH}" height="{height - top}" fill="{t["recess"]}" fill-opacity="0.45"/>')
    svg.add(f'<line x1="0" y1="{top + 0.5}" x2="{WIDTH}" y2="{top + 0.5}" stroke="{t["line"]}"/>')
    svg.add(f'<circle cx="28" cy="{top + 24}" r="3.5" fill="{t["ok"]}"/>')
    svg.add(svg.txt(40, top + 28, [
        ("AI infra", t["ink"]),
        ("  ·  ", t["muted"]),
        ("evals", t["ink"]),
        ("  ·  ", t["muted"]),
        ("context engineering", t["ink"]),
    ], "mono", 11.5, t["ink"]))
    svg.add(svg.txt(WIDTH - 24, top + 28, "writing · workshop · oneshots · now", "mono", 11, t["muted"], anchor="end"))
    return svg.render()


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def fmt_range(streak: Streak) -> str:
    if not streak.start or not streak.end:
        return "no streak"
    if streak.start.year == streak.end.year:
        return f"{streak.start:%b} {streak.start.day} - {streak.end:%b} {streak.end.day}, {streak.end.year}"
    return f"{streak.start:%b} {streak.start.day}, '{streak.start:%y} - {streak.end:%b} {streak.end.day}, '{streak.end:%y}"


def readout(theme: dict[str, str], cal: Calendar, repos: Repos, read: dt.date) -> str:
    t = theme
    best_day = max(cal.days, key=lambda d: d.count)
    longest, current = longest_streak(cal.days), current_streak(cal.days)
    height = 482
    svg = Svg(height, t, f"GitHub readout: {cal.total:,} contributions in the last year, "
              f"longest streak {longest.length} days, best day {best_day.count}.")
    folder_bar(svg, "~/github", f"read {read.isoformat()}")

    bezel_x, bezel_y, bezel_w, bezel_h = 20, 56, WIDTH - 40, 114
    oled_x, oled_y, oled_w, oled_h = bezel_x + 8, bezel_y + 8, bezel_w - 16, bezel_h - 16
    svg.add(f'<rect x="{bezel_x + 0.5}" y="{bezel_y + 0.5}" width="{bezel_w - 1}" height="{bezel_h - 1}" rx="12" '
            f'fill="{t["recess"]}" stroke="{t["line"]}"/>')
    svg.add(f'<rect x="{oled_x}" y="{oled_y}" width="{oled_w}" height="{oled_h}" rx="8" fill="{t["oled_bg"]}"/>')

    svg.add(f'<circle cx="{oled_x + 16}" cy="{oled_y + 15}" r="3" fill="{t["oled_ok"]}"/>')
    svg.add(svg.txt(oled_x + 25, oled_y + 18.5, "GITHUB · TRAILING YEAR", "mono", 9.5, t["oled_muted"],
                    extra=' letter-spacing="0.06em"'))
    svg.add(svg.txt(oled_x + oled_w - 14, oled_y + 18.5,
                    f"{plural(repos.public, 'public repo')} · {plural(repos.stars, 'star')} · {plural(repos.followers, 'follower')}",
                    "mono", 10, t["oled_muted"], anchor="end"))
    svg.add(f'<line x1="{oled_x + 12}" y1="{oled_y + 28.5}" x2="{oled_x + oled_w - 12}" y2="{oled_y + 28.5}" '
            f'stroke="{t["oled_line"]}"/>')

    tiles = [
        ("Contributions", f"{cal.total:,}", "last 365 days", t["oled_fg"]),
        ("Longest streak", f"{longest.length} days", fmt_range(longest), t["oled_fg"]),
        ("Current streak", f"{current.length} days",
         f"since {current.start:%b} {current.start.day}" if current.start else "none running",
         t["oled_ok"] if current.length else t["oled_fg"]),
        ("Best day", f"{best_day.count}", f"{best_day.date:%b} {best_day.date.day}, {best_day.date.year}",
         t["oled_signal"]),
    ]
    tile_w = oled_w / 4
    for i, (name, value, note, color) in enumerate(tiles):
        x = oled_x + i * tile_w
        if i:
            svg.add(f'<line x1="{x + 0.5}" y1="{oled_y + 36}" x2="{x + 0.5}" y2="{oled_y + oled_h - 10}" '
                    f'stroke="{t["oled_line"]}"/>')
        svg.label(x + 14, oled_y + 46, name, fill=t["oled_muted"], size=9.5)
        svg.add(svg.txt(x + 14, oled_y + 73, value, "mono-bold", 24, color, extra=' letter-spacing="-0.03em"'))
        svg.label(x + 14, oled_y + 89, note, fill=t["oled_muted"], size=9.5, upper=False)

    svg.label(22, 198, "Contribution calendar · GitHub shading")
    pitch, cell, x0, y0 = 14, 11, 50, 226
    legend_x = WIDTH - 60 - 5 * pitch
    svg.label(legend_x - 8, 198, "Less", anchor="end", size=9.5, upper=False)
    fills = ["", "0.28", "0.5", "0.74", "1"]
    for level in range(5):
        lx = legend_x + level * pitch
        if level:
            svg.add(f'<rect x="{lx}" y="189" width="10" height="10" rx="2.5" fill="{t["signal"]}" '
                    f'fill-opacity="{fills[level]}"/>')
        else:
            svg.add(f'<rect x="{lx}" y="189" width="10" height="10" rx="2.5" fill="{t["cell_empty"]}"/>')
    svg.label(legend_x + 5 * pitch + 4, 198, "More", size=9.5, upper=False)

    first = cal.days[0].date
    start = first - dt.timedelta(days=(first.weekday() + 1) % 7)  # WHY: GitHub's weeks start on Sunday
    month_seen = set()
    for day in cal.days:
        col = (day.date - start).days // 7
        row = (day.date.weekday() + 1) % 7
        x, y = x0 + col * pitch, y0 + row * pitch
        if day.level:
            svg.add(f'<rect x="{x}" y="{y}" width="{cell}" height="{cell}" rx="2.5" fill="{t["signal"]}" '
                    f'fill-opacity="{fills[day.level]}"/>')
        else:
            svg.add(f'<rect x="{x}" y="{y}" width="{cell}" height="{cell}" rx="2.5" fill="{t["cell_empty"]}"/>')
        key = (day.date.year, day.date.month)
        if day.date.day <= 7 and row == 0 and key not in month_seen:
            month_seen.add(key)
            svg.label(x, y0 - 8, f"{day.date:%b}", size=9.5, upper=False)
    for row, name in ((1, "Mon"), (3, "Wed"), (5, "Fri")):
        svg.label(22, y0 + row * pitch + 9.5, name, size=9.5, upper=False)

    today = cal.days[-1].date
    tx = x0 + (today - start).days // 7 * pitch
    ty = y0 + ((today.weekday() + 1) % 7) * pitch
    wx = min(tx + pitch + 12, WIDTH - 20)
    svg.add(f'<rect x="{wx - cell / 2}" y="{ty + cell - 16 - cell}" width="{cell}" height="{cell}" rx="2.5" fill="{t["signal"]}"/>')
    svg.add(worker(t, wx, ty + cell, 0, 2))

    top = 340
    svg.add(f'<line x1="22" y1="{top + 0.5}" x2="{WIDTH - 22}" y2="{top + 0.5}" stroke="{t["line"]}"/>')
    svg.label(22, top + 24, "Languages · public repos, by bytes")
    bar_x, bar_w, bar_y = 22, WIDTH - 44, top + 36
    svg.add_def(f'<clipPath id="lang-bar"><rect x="{bar_x}" y="{bar_y}" width="{bar_w}" height="10" rx="5"/></clipPath>')
    shades = ["1", "0.9", "0.68", "0.48", "0.32", "0.22", "0.14"]
    bar_rects = []
    x = float(bar_x)
    for i, (name, share) in enumerate(repos.languages):
        w = bar_w * share
        color = t["signal"] if i == 0 else (t["ok"] if i == 1 else t["ink"])
        opacity = shades[min(i, len(shades) - 1)]
        bar_rects.append(f'<rect x="{x:.2f}" y="{bar_y}" width="{max(w, 1):.2f}" height="10" fill="{color}" fill-opacity="{opacity}"/>')
        x += w
    svg.add(f'<g clip-path="url(#lang-bar)">{"".join(bar_rects)}</g>')
    col_w = bar_w / 4
    for i, (name, share) in enumerate(repos.languages):
        cx, cy = bar_x + (i % 4) * col_w, bar_y + 30 + (i // 4) * 18
        color = t["signal"] if i == 0 else (t["ok"] if i == 1 else t["ink"])
        opacity = shades[min(i, len(shades) - 1)]
        svg.add(f'<rect x="{cx}" y="{cy - 8}" width="8" height="8" rx="2" fill="{color}" fill-opacity="{opacity}"/>')
        svg.add(svg.txt(cx + 14, cy, f"{name} {share * 100:.1f}%", "mono", 11, t["ink"]))

    footer_y = height - 38
    svg.css = LANE_MOTION
    crew = "".join(walker(t, lx, footer_y, i) for i, lx in enumerate((716, 748, 780)))
    svg.add(f'<g class="lane">{crew}</g>')

    svg.add(f'<rect x="0" y="{footer_y}" width="{WIDTH}" height="{height - footer_y}" fill="{t["recess"]}" fill-opacity="0.45"/>')
    svg.add(f'<line x1="0" y1="{footer_y + 0.5}" x2="{WIDTH}" y2="{footer_y + 0.5}" stroke="{t["line"]}"/>')
    svg.add(svg.txt(22, height - 15, [
        ("SRC ", t["ink"]), ("GitHub contribution calendar + REST API · ", None),
        ("READ ", t["ink"]), (f"{read.isoformat()} · ", None),
        ("SCOPE ", t["ink"]), ("all counted contributions; public repo languages", None),
    ], "mono", 10, t["muted"]))
    return svg.render()


@dataclass
class Project:
    name: str
    function: str
    lang: str
    repo: str = ""
    kind: str = ""

    @property
    def slug(self) -> str:
        return self.repo or self.name

    @property
    def url(self) -> str:
        return f"https://github.com/{USER}/{self.slug}"


# WHY: copied from davisbuilds.net src/data/parts.ts so the profile lists what the site does.
PARTS = [
    Project("agentmonitor", "Local observability for coding agents: sessions, tool calls, costs, search", "TypeScript"),
    Project("dojo", "Cross-harness skills, hooks, generated adapters, contract validation", "Python"),
    Project("engram", "One canonical markdown memory store rendered into Claude Code and Codex", "Go"),
    Project("skilleval", "Agent skills against vanilla setups on the same tasks: quality, tokens, cost, time", "Python"),
    Project("openbench", "Same model, different wrapper: harness benchmark on correctness, speed, cost", "Python"),
    Project("fetchmd", "Token-efficient webpage-to-Markdown CLI for agents", "TypeScript"),
    Project("envdiff", "Deterministic environment-contract analysis for repositories", "Go"),
    Project("oneshots", "Single-file capability demos, each labeled with the model that built it", "Python"),
    Project("mlsearch", "Autoresearch experiment in semantic search over arXiv cs.LG", "Python"),
]
APPS = [
    Project("podsave", "A YouTube URL becomes a curated Obsidian note.", "Python", kind="cli"),
    Project("feed", "Newsletter digest CLI.", "Python", kind="cli"),
    Project("Influence Index", "An illustrated field guide to people who shaped industries, institutions, and culture.",
            "TypeScript", repo="influence-index", kind="live"),
    Project("davisbuilds.net", "The source for davisbuilds.net, a static Astro build.", "TypeScript", kind="web"),
]
SHORT_LANG = {"TypeScript": "TS"}
BARS = 8
COLUMNS = {"Part": 22, "Function": 150, "Lang": 510, "Created": 588, "Last signal": 678}


def arrow(x: float, y: float, color: str) -> str:
    return (f'<svg x="{x}" y="{y}" width="11" height="11" viewBox="0 0 24 24">'
            f'<path d="M7 17L17 7M9 7h8v8" fill="none" stroke="{color}" stroke-width="2.1" '
            f'stroke-linecap="round" stroke-linejoin="round"/></svg>')


def parts_head(theme: dict[str, str], read: dt.date) -> str:
    svg = Svg(73, theme, "Workshop parts. Links to davisbuilds.net/workshop.", edges="tlr")
    folder_bar(svg, "~/workshop/parts", f"freshness bars drain 1/wk · GitHub read {read.isoformat()}",
               right_arrow=True)
    for name, x in COLUMNS.items():
        svg.label(x, 64, name)
    return svg.render()


def part_row(theme: dict[str, str], part: Project, created: dt.date, pushed: dt.date, read: dt.date,
             last: bool) -> str:
    t = theme
    svg = Svg(58, t, f"{part.name}: {part.function}", edges="blr" if last else "lr")
    svg.add(f'<line x1="22" y1="0.5" x2="{WIDTH - 22}" y2="0.5" stroke="{t["line"]}"/>')
    svg.add(svg.txt(COLUMNS["Part"], 34, part.name, "part", 15, t["ink"], extra=' letter-spacing="-0.01em"'))
    lines = wrap(part.function, "read", 14, COLUMNS["Lang"] - COLUMNS["Function"] - 16)
    first = 33.5 - (len(lines) - 1) * 9
    for i, line in enumerate(lines):
        svg.add(svg.txt(COLUMNS["Function"], first + i * 18, line, "read", 14, t["muted"]))
    for x, value in ((COLUMNS["Lang"], part.lang), (COLUMNS["Created"], created.isoformat()),
                     (COLUMNS["Last signal"] + 60, pushed.isoformat())):
        svg.add(svg.txt(x, 33, value, "mono", 11, t["muted"]))
    weeks = max(0, (read - pushed).days // 7)
    for i in range(BARS):
        svg.add(f'<rect x="{COLUMNS["Last signal"] + i * 6.5}" y="24" width="4" height="11" rx="1" '
                f'fill="{t["ok"] if i >= weeks else t["line"]}"/>')
    return svg.render()


def apps_head(theme: dict[str, str]) -> str:
    svg = Svg(57, theme, "Workshop apps: products and experiments. Links to davisbuilds.net/workshop.", edges="tlr")
    folder_bar(svg, "~/workshop/apps", "Products and experiments", right_arrow=True)
    return svg.render()


def app_card(theme: dict[str, str], app: Project, left: bool, last: bool) -> str:
    t = theme
    width, card_h = WIDTH // 2, 112
    svg = Svg(card_h + (20 if last else 12), t, f"{app.name}: {app.function}", width=width,
              edges=("l" if left else "r") + ("b" if last else ""))
    x, w = (20 if left else 6), width - 26
    svg.add(f'<rect x="{x + 0.5}" y="0.5" width="{w - 1}" height="{card_h - 1}" rx="12" '
            f'fill="{t["chassis"]}" stroke="{t["line"]}"/>')
    svg.add(svg.txt(x + 16, 29, app.name, "part", 17, t["ink"], extra=' letter-spacing="-0.02em"'))
    pill = f"{app.kind} · {SHORT_LANG.get(app.lang, app.lang)}"
    color = t["signal"] if app.kind == "live" else t["muted"]
    pill_w = round(text_width(pill, "mono", 10.5)) + 18
    pill_x = x + w - 14 - pill_w
    svg.add(f'<rect x="{pill_x + 0.5}" y="14.5" width="{pill_w}" height="20" rx="10" fill="{t["panel"]}" '
            f'stroke="{color if app.kind == "live" else t["line"]}"/>')
    svg.add(svg.txt(pill_x + 9.5, 28.5, pill, "mono", 10.5, color))
    for i, line in enumerate(wrap(app.function, "read", 14, w - 32)):
        svg.add(svg.txt(x + 16, 54 + i * 18, line, "read", 14, t["muted"]))
    svg.add(svg.txt(x + 16, 96, "Source", "mono", 11.5, t["muted"]))
    svg.add(arrow(x + 16 + text_width("Source", "mono", 11.5) + 5, 87, t["muted"]))
    return svg.render()


def workshop(theme: dict[str, str], repos: Repos, read: dt.date) -> dict[str, str]:
    missing = [p.slug for p in PARTS + APPS if p.slug not in repos.signals]
    if missing:
        raise ValueError(f"not public repositories of {USER}: {', '.join(missing)}")
    images = {"workshop-parts": parts_head(theme, read)}
    for i, part in enumerate(PARTS):
        images[f"workshop-part-{part.slug}"] = part_row(theme, part, *repos.signals[part.slug], read,
                                                        i == len(PARTS) - 1)
    images["workshop-apps"] = apps_head(theme)
    for i, app in enumerate(APPS):
        images[f"workshop-app-{app.slug}"] = app_card(theme, app, i % 2 == 0, i // 2 == (len(APPS) - 1) // 2)
    return images


def picture(name: str, url: str, alt: str, width: str = "100%") -> str:
    return (f'<a href="{url}"><picture><source media="(prefers-color-scheme: dark)" srcset="./profile/{name}-dark.svg">'
            f'<img align="top" width="{width}" alt="{html.escape(alt)}" src="./profile/{name}-light.svg"></picture></a>')


def readme_block() -> str:
    # WHY: any whitespace between these tags shows as a seam or wraps the card pairs.
    parts = picture("workshop-parts", f"{SITE}/workshop", "Workshop parts") + "".join(
        picture(f"workshop-part-{p.slug}", p.url, f"{p.name}: {p.function} ({p.lang})") for p in PARTS)
    apps = picture("workshop-apps", f"{SITE}/workshop", "Workshop apps") + "".join(
        picture(f"workshop-app-{a.slug}", a.url, f"{a.name}: {a.function} ({a.lang})", "50%") for a in APPS)
    return f"<p>{parts}</p>\n<p>{apps}</p>"


def replace_block(readme: str, block: str) -> str:
    pattern = re.compile(r"(<!-- workshop:start -->\n).*?(\n<!-- workshop:end -->)", re.DOTALL)
    updated, count = pattern.subn(lambda m: m.group(1) + block + m.group(2), readme)
    if count != 1:
        raise ValueError("README needs exactly one workshop:start / workshop:end pair")
    return updated


def verify_detectors() -> None:
    """Known-positive and known-negative cases for the parser and streaks."""
    def cell(date: str, n: int, level: int) -> str:
        tip = "No contributions" if n == 0 else f"{n} contribution{'s' if n != 1 else ''}"
        return (f'<td data-date="{date}" id="c-{date}" data-level="{level}"></td>'
                f'<tool-tip for="c-{date}">{tip} on that day.</tool-tip>')
    start = dt.date(2025, 1, 1)
    counts = [1] * 365
    counts[10] = 0
    counts[200] = 0
    counts[-1] = 0
    page = "".join(cell((start + dt.timedelta(days=i)).isoformat(), n, 1 if n else 0)
                   for i, n in enumerate(counts))
    total = sum(counts)
    cal = parse_calendar(page + f"<h2>{total:,} contributions in the last year</h2>")
    assert longest_streak(cal.days).length == 189, longest_streak(cal.days)
    assert current_streak(cal.days).length == 163, current_streak(cal.days)
    try:
        parse_calendar(page + f"<h2>{total + 1:,} contributions in the last year</h2>")
    except ValueError:
        pass
    else:
        raise AssertionError("a calendar whose days don't match its stated total was accepted")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--calendar", type=Path, help="read a saved calendar fragment instead of fetching")
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args()

    verify_detectors()
    page = args.calendar.read_text() if args.calendar else fetch(CALENDAR_URL).decode()
    try:
        cal = parse_calendar(page)
    except ValueError as error:
        print(f"Calendar rejected, nothing written: {error}", file=sys.stderr)
        return 1
    repos = read_repos(os.environ.get("GITHUB_TOKEN"))
    read = dt.datetime.now(dt.timezone.utc).date()

    images: dict[str, str] = {}
    try:
        for name, theme in THEMES.items():
            images[f"masthead-{name}"] = masthead(theme)
            images[f"readout-{name}"] = readout(theme, cal, repos, read)
            images.update({f"{stem}-{name}": svg for stem, svg in workshop(theme, repos, read).items()})
        readme = replace_block(README.read_text(), readme_block())
    except ValueError as error:
        print(f"Workshop rejected, nothing written: {error}", file=sys.stderr)
        return 1

    args.out.mkdir(parents=True, exist_ok=True)
    for name, svg in images.items():
        (args.out / f"{name}.svg").write_text(svg)
    for stale in args.out.glob("workshop-*.svg"):
        if stale.stem not in images:
            stale.unlink()
    if args.out.resolve() == OUT:
        README.write_text(readme)
    longest = longest_streak(cal.days)
    print(f"Rendered {args.out}: {cal.total:,} contributions, longest streak {longest.length} days, "
          f"best day {max(d.count for d in cal.days)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
