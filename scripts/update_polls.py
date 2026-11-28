#!/usr/bin/env python3
"""Build the data behind the primary poll comparer.

Pipeline
--------
1. 2028 polls (refreshed every run)
     Wikipedia  — "Nationwide opinion polling for the 2028 {Democratic,Republican}
                  Party presidential primaries" (every individual-poll table)
     VoteHub    — api.votehub.com polls API (adds polls Wikipedia hasn't listed)
2. Past-cycle polls (static; re-fetched only with --refresh-history)
     Wikipedia nationwide polling pages for every contested primary 2008–2024.
     These reach back well before FiveThirtyEight's averages begin, which is
     what makes "this far out" comparisons possible early in a cycle.
3. FiveThirtyEight national averages 1980–2024 (static; compacted into
   data/fte_averages.csv, re-downloaded only with --refresh-fte).
4. Every poll is validated (dates, percentages, markup leakage). Bad rows are
   dropped and reported; the run aborts if a 2028 source collapses.
5. One averaging method is applied to every cycle (see `average_series`).
6. Outputs:
     data/polls.csv        — every individual poll result, all cycles
     data/fte_averages.csv — compact FiveThirtyEight national averages
     data.js               — the app payload (window.POLL_DATA = {...})

Standard library only.

Usage
-----
  python3 scripts/update_polls.py                     # normal refresh (2028 only)
  python3 scripts/update_polls.py --refresh-history   # also re-scrape 2008–2024 pages
  python3 scripts/update_polls.py --refresh-fte       # also re-download 538 files
  python3 scripts/update_polls.py --offline           # use raw/ caches, no network
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import html
import json
import math
import re
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "raw"
DATA = ROOT / "data"
USER_AGENT = (
    "primary-poll-comparer/3.0 (+https://github.com/dukeleto92/primary-poll-comparer) "
    "python-urllib"
)
WIKI_API = "https://en.wikipedia.org/w/api.php"
VOTEHUB_API = "https://api.votehub.com/polls?poll_type=presidential-primary"
VOTEHUB_SUBJECTS = {"2028 Democratic": "D", "2028 Republican": "R"}

FTE_SOURCES = {
    "pres_primary_avgs_1980-2016.csv": "https://raw.githubusercontent.com/fivethirtyeight/data/master/polls/pres_primary_avgs_1980-2016.csv",
    "presidential_primary_averages_2024.csv": "https://raw.githubusercontent.com/fivethirtyeight/data/master/polls/2024-averages/presidential_primary_averages_2024.csv",
}

ELECTION_DAY = {
    1980: "1980-11-04", 1984: "1984-11-06", 1988: "1988-11-08", 1992: "1992-11-03",
    1996: "1996-11-05", 2000: "2000-11-07", 2004: "2004-11-02", 2008: "2008-11-04",
    2012: "2012-11-06", 2016: "2016-11-08", 2020: "2020-11-03", 2024: "2024-11-05",
    2028: "2028-11-07",
}

# Contested races (uncontested incumbent renominations are omitted).
# nominee = eventual nominee; note = context shown in the app.
RACES = {
    "1980-D": {"nominee": "Carter"},
    "1980-R": {"nominee": "Reagan"},
    "1984-D": {"nominee": "Mondale"},
    "1988-D": {"nominee": "Dukakis"},
    "1988-R": {"nominee": "Bush"},
    "1992-D": {"nominee": "Clinton"},
    "1996-R": {"nominee": "Dole"},
    "2000-D": {"nominee": "Gore"},
    "2000-R": {"nominee": "Bush"},
    "2004-D": {"nominee": "Kerry"},
    "2008-D": {"nominee": "Obama"},
    "2008-R": {"nominee": "McCain"},
    "2012-R": {"nominee": "Romney"},
    "2016-D": {"nominee": "Clinton"},
    "2016-R": {"nominee": "Trump"},
    "2020-D": {"nominee": "Biden"},
    "2024-D": {"nominee": "Biden", "note": "Biden won the primaries, then withdrew; Harris was nominated at the convention."},
    "2024-R": {"nominee": "Trump"},
}

# Wikipedia pages for past cycles. `skip` = section headings (regex) whose
# tables are scenario/head-to-head/aggregate tables rather than the main
# multi-candidate question.
HISTORY_PAGES = {
    "2008-D": {"title": "Nationwide opinion polling for the 2008 Democratic Party presidential primaries"},
    "2008-R": {"title": "Nationwide opinion polling for the 2008 Republican Party presidential primaries"},
    "2012-R": {"title": "Nationwide opinion polling for the 2012 Republican Party presidential primaries"},
    "2016-D": {"title": "Nationwide opinion polling for the 2016 Democratic Party presidential primaries"},
    "2016-R": {"title": "Nationwide opinion polling for the 2016 Republican Party presidential primaries"},
    "2020-D": {"title": "Nationwide opinion polling for the 2020 Democratic Party presidential primaries"},
    "2024-D": {"title": "Opinion polling for the 2024 Democratic Party presidential primaries"},
    "2024-R": {"title": "Nationwide opinion polling for the 2024 Republican Party presidential primaries"},
}
CURRENT_PAGES = {
    "2028-D": {"title": "Nationwide opinion polling for the 2028 Democratic Party presidential primaries"},
    "2028-R": {"title": "Nationwide opinion polling for the 2028 Republican Party presidential primaries"},
}
SKIP_SECTIONS = re.compile(
    r"head.to.head|two.way|three.way|one.on.one|favou?rab|acceptab|statewide|state primary|"
    r"state polls|candidate qualities|ideology|aggregat|graphical|including hillary clinton and michelle|"
    r"without|see also|notes|references|external",
    re.I,
)

# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


def http_get(url: str, timeout: int = 90, attempts: int = 6) -> bytes:
    """GET with exponential backoff on 429 / 5xx / network errors."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    delay = 3.0
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            if not (exc.code == 429 or exc.code >= 500) or attempt == attempts:
                raise RuntimeError(f"HTTP {exc.code} fetching {url}") from exc
            ra = exc.headers.get("Retry-After") if exc.headers else None
            wait = float(ra) if ra and ra.isdigit() else delay
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt == attempts:
                raise RuntimeError(f"network error fetching {url}: {exc}") from exc
            wait = delay
        print(f"  retry in {wait:.0f}s ({attempt}/{attempts - 1})", file=sys.stderr)
        time.sleep(wait)
        delay *= 2
    raise RuntimeError(f"failed fetching {url}")


def fetch_wikitext(title: str) -> tuple[str, int]:
    """Return (wikitext, revision id)."""
    q = urllib.parse.urlencode({
        "action": "query", "prop": "revisions", "titles": title,
        "rvprop": "content|ids", "rvslots": "main", "format": "json",
        "formatversion": "2", "redirects": "1", "maxlag": "5",
    })
    payload = json.loads(http_get(f"{WIKI_API}?{q}"))
    pages = payload.get("query", {}).get("pages", [])
    if not pages or pages[0].get("missing"):
        raise RuntimeError(f"Wikipedia page not found: {title}")
    rev = pages[0]["revisions"][0]
    return rev["slots"]["main"]["content"], rev.get("revid", 0)


def cached_wikitext(key: str, title: str, refresh: bool, offline: bool, warnings: list[str]) -> str | None:
    path = RAW / "wiki" / f"{key}.wiki"
    if offline or (not refresh and path.exists()):
        if path.exists():
            return path.read_text(encoding="utf-8")
        warnings.append(f"{key}: no cached page and offline")
        return None
    try:
        text, _ = fetch_wikitext(title)
    except RuntimeError as exc:
        if path.exists():
            warnings.append(f"{key}: fetch failed ({exc}); using cache")
            return path.read_text(encoding="utf-8")
        warnings.append(f"{key}: fetch failed ({exc}); skipped")
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    time.sleep(1.5)  # be polite to the API
    return text


# ---------------------------------------------------------------------------
# Poll model
# ---------------------------------------------------------------------------


@dataclass
class Poll:
    race: str            # e.g. "2028-D"
    pollster: str
    start: str           # ISO date, first day in the field
    end: str             # ISO date, last day in the field
    sample: int | None
    population: str      # LV / RV / A / V / ""
    url: str
    provider: str        # wikipedia / votehub
    results: dict[str, float] = field(default_factory=dict)

    @property
    def key(self) -> tuple:
        return (self.race, pollster_key(self.pollster), self.end)


def pollster_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", name.lower())


# ---------------------------------------------------------------------------
# Wikitext helpers
# ---------------------------------------------------------------------------

REF_RE = re.compile(r"<ref\b[^>/]*>.*?</ref>|<ref\b[^>]*/>", re.I | re.S)
COMMENT_RE = re.compile(r"<!--.*?-->", re.S)


def first_url(text: str) -> str:
    m = re.search(r"\|\s*url\s*=\s*(https?://[^\s|}]+)", text) or re.search(r"\[(https?://[^\s\]]+)", text)
    return m.group(1).strip() if m else ""


def strip_templates(text: str) -> str:
    # {{vert header|...|Name}} and {{nowrap|x}} keep their last argument.
    text = re.sub(r"\{\{\s*(?:vert header|nowrap|small|nobold|abbr)\s*\|([^{}]*)\}\}",
                  lambda m: m.group(1).split("|")[-1].split("=")[-1], text, flags=re.I)
    while True:
        new = re.sub(r"\{\{[^{}]*\}\}", "", text)
        if new == text:
            return text
        text = new


def clean(text: str) -> str:
    text = COMMENT_RE.sub("", text)
    text = REF_RE.sub("", text)
    text = strip_templates(text)
    text = re.sub(r"<br\s*/?>", " ", text, flags=re.I)
    text = re.sub(r"'''?", "", text)
    text = re.sub(r"\[\[(?:File|Image):[^\]]*\]\]", "", text, flags=re.I)
    text = re.sub(r"\[\[[^|\]]*\|([^\]]*)\]\]", r"\1", text)
    text = re.sub(r"\[\[([^\]]*)\]\]", r"\1", text)
    text = re.sub(r"\[https?://\S+\s+([^\]]*)\]", r"\1", text)
    text = re.sub(r"\[https?://\S+\]", "", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text).replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


def split_rows(table: str) -> list[str]:
    """Split a wikitable into rows. Multi-line <ref>s are flattened first so a
    citation spanning lines can't break a row apart."""
    table = REF_RE.sub(lambda m: m.group(0).replace("\n", " "), table)
    table = COMMENT_RE.sub("", table)
    rows, cur = [], []
    for line in table.splitlines()[1:]:
        if line.startswith("|-") or line.startswith("|}"):
            if cur:
                rows.append(cur)
            cur = []
            continue
        if line.startswith("|+"):
            continue
        if line[:1] and line[0] in "|!":
            cur.append(line)
        elif cur:
            cur[-1] += " " + line
    if cur:
        rows.append(cur)
    return rows


def split_cells(lines: list[str]) -> list[tuple[str, bool]]:
    """Return [(raw cell text, is_header)] handling || and !! separators while
    respecting [[links]] and {{templates}}."""
    out: list[tuple[str, bool]] = []
    for line in lines:
        is_head = line.startswith("!")
        body = line[1:]
        if body.startswith(line[0]):  # "||cell" at line start is still one cell
            body = body[1:]
        sep = "!!" if is_head else "||"
        parts, buf, depth_t, depth_l, i = [], [], 0, 0, 0
        while i < len(body):
            two = body[i:i + 2]
            if two == "{{":
                depth_t += 1; buf.append(two); i += 2; continue
            if two == "}}" and depth_t:
                depth_t -= 1; buf.append(two); i += 2; continue
            if two == "[[":
                depth_l += 1; buf.append(two); i += 2; continue
            if two == "]]" and depth_l:
                depth_l -= 1; buf.append(two); i += 2; continue
            if (two == sep or (is_head and two == "||")) and not depth_t and not depth_l:
                parts.append("".join(buf)); buf = []; i += 2; continue
            buf.append(body[i]); i += 1
        parts.append("".join(buf))
        out.extend((p, is_head) for p in parts)
    return out


ATTR_RE = re.compile(r"^\s*((?:[a-z-]+\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s|]+)\s*)+)\|(?!\|)", re.I)


def cell_attrs(cell: str) -> tuple[dict[str, str], str]:
    """Split 'rowspan="2" style=".."| value' into ({rowspan: 2, ...}, value)."""
    # Party shading template acts as an attribute prefix: "{{party shading/X}} | 36%"
    cell = re.sub(r"^\s*\{\{\s*party shading[^}]*\}\}\s*\|?", "", cell, flags=re.I)
    m = ATTR_RE.match(cell)
    attrs: dict[str, str] = {}
    if m and "[[" not in m.group(1) and "{{" not in m.group(1):
        for k, v1, v2 in re.findall(r"([a-z-]+)\s*=\s*(?:\"([^\"]*)\"|'[^']*'|([^\s|]+))", m.group(1), re.I):
            attrs[k.lower()] = v1 or v2
        cell = cell[m.end():]
    elif "|" in cell and "[[" not in cell.split("|", 1)[0] and "{{" not in cell.split("|", 1)[0]:
        before, after = cell.split("|", 1)
        if re.search(r"\b(style|class|align|valign|rowspan|colspan|data-sort-value)\s*=", before, re.I):
            for k, v in re.findall(r"(rowspan|colspan)\s*=\s*\"?(\d+)", before, re.I):
                attrs[k.lower()] = v
            cell = after
    return attrs, cell


MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
MONTH_RE = r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?"


def parse_dates(text: str, fallback_year: int | None) -> tuple[str, str] | None:
    """Parse 'Oct 30 – Nov 2, 2026', 'November 14–16, 2026', 'Dec 28, 2025 – Jan 3, 2026'.
    Returns (start, end) ISO dates."""
    t = clean(text)
    t = re.sub(r"\([^)]*\)", " ", t).replace("–", "-").replace("—", "-").replace("−", "-")
    tokens = re.findall(rf"{MONTH_RE}\s*(\d{{1,2}})?|(\d{{4}})|(\d{{1,2}})", t, flags=re.I)
    seq: list[list] = []   # [month, day, year]
    month = None
    for mon, mday, year, bare in tokens:
        if mon:
            month = MONTHS[mon[:3].lower()]
            seq.append([month, int(mday) if mday else None, None])
        elif year:
            y = int(year)
            for item in seq:
                if item[2] is None:
                    item[2] = y
        elif bare and month is not None:
            seq.append([month, int(bare), None])
    seq = [s for s in seq if s[1] is not None]
    if not seq:
        return None
    for s in seq:
        if s[2] is None:
            s[2] = fallback_year
    if any(s[2] is None for s in seq):
        return None
    # A range written "Dec 28 - Jan 3, 2026" gives the first part the same year;
    # fix the wrap-around.
    first, last = seq[0], seq[-1]
    if (first[2], first[0]) > (last[2], last[0]):
        first[2] = last[2] - 1
    try:
        start = dt.date(first[2], first[0], first[1])
        end = dt.date(last[2], last[0], last[1])
    except ValueError:
        return None
    if end < start:
        end = start
    return start.isoformat(), end.isoformat()


def parse_pct(text: str) -> float | None:
    t = clean(text)
    if not t or t in {"-", "–", "—", "N/A", "n/a", "?"}:
        return None
    if re.fullmatch(r"[<*]?\s*1?\s*\*?\s*%?", t) and "*" in t:
        return 0.0
    if t.startswith("<"):
        return 0.0
    m = re.match(r"^\s*(\d{1,3}(?:\.\d+)?)\s*%?", t)
    if not m:
        return None
    v = float(m.group(1))
    return v if 0 <= v <= 100 else None


def parse_sample(text: str) -> tuple[int | None, str]:
    t = clean(text)
    pop = ""
    pm = re.search(r"\b(LV|RV|A|V)\b", t)
    if pm:
        pop = pm.group(1)
    m = re.search(r"(\d{1,3}(?:,\d{3})+|\d{2,6})", t)
    return (int(m.group(1).replace(",", "")) if m else None), pop


SKIP_HEADER = re.compile(
    r"^(others?|undecided.*|unsure|not sure|don.?t know|none.*|no one|no opinion|someone else|"
    r"another candidate|would not vote|wouldn.?t vote|refused|lead|margin.*|spread|moe|"
    r"sample.*|poll.*|date.*|source.*|method|updated|other ?/ ?undecided|other.*|n/a)$",
    re.I,
)

ALIASES = {
    "Alexandria Ocasio-Cortez": "Ocasio-Cortez", "Alexandria Ocasio Cortez": "Ocasio-Cortez",
    "AOC": "Ocasio-Cortez", "Robert F. Kennedy Jr.": "Kennedy", "RFK Jr.": "Kennedy",
    "Robert F. Kennedy": "Kennedy", "Donald Trump Jr.": "Trump Jr.", "Vivek Ramswamy": "Ramaswamy",
    "Stephen A. Smith": "S. A. Smith", "Hillary Rodham Clinton": "Clinton", "Pete du Pont": "du Pont",
    "Beto O'Rourke": "O'Rourke", "Michelle Obama": "M. Obama", "Jeb Bush": "Bush",
    "John Ellis Bush": "Bush", "Ted Cruz": "Cruz", "Rand Paul": "Paul", "Ron Paul": "Paul",
    "Sarah Huckabee Sanders": "Huckabee Sanders", "Liz Cheney": "Cheney", "Dick Cheney": "Cheney",
    "Julian Castro": "Castro", "Julián Castro": "Castro", "Mark Kelly": "Kelly", "Eric Trump": "E. Trump",
    "Ivanka Trump": "I. Trump", "Michael Bloomberg": "Bloomberg", "Mike Bloomberg": "Bloomberg",
    "Tim Scott": "Scott", "Rick Scott": "R. Scott", "Phil Murphy": "P. Murphy",
}
SUFFIXES = {"Jr.", "Jr", "Sr.", "Sr", "II", "III", "IV"}


def normalize_candidate(raw: str) -> str | None:
    name = clean(raw)
    name = re.sub(r"\s*\(.*?\)\s*", " ", name).strip(" *†‡")
    if not name or len(name) > 40 or re.search(r"\d", name):
        return None
    if SKIP_HEADER.match(name):
        return None
    if name in ALIASES:
        return ALIASES[name]
    parts = [p for p in name.replace(",", " ").split() if p not in SUFFIXES]
    if not parts:
        return None
    last = parts[-1]
    if len(parts) >= 2 and parts[-2].lower() in {"de", "du", "van", "von", "o'"}:
        last = f"{parts[-2]} {last}"
    return last


def table_is_poll_table(header_text: str) -> bool:
    h = header_text.lower()
    if re.search(r"aggregat|aggregator|source of aggregate", h):
        return False
    return bool(re.search(r"poll(ing)? (source|firm)|pollster|poll source", h)) and "date" in h


def parse_tables(race: str, wikitext: str, provider: str = "wikipedia") -> tuple[list[Poll], list[str]]:
    """Extract every individual multi-candidate poll from a Wikipedia page."""
    year = int(race[:4])
    polls: list[Poll] = []
    rejected: list[str] = []

    # Map offsets to the active heading chain so we can skip scenario sections
    # and supply a fallback year.
    headings = [(m.start(), len(m.group(1)), m.group(2).strip())
                for m in re.finditer(r"^(=+)\s*(.+?)\s*=+\s*$", wikitext, flags=re.M)]

    def context(offset: int) -> tuple[list[str], int | None]:
        chain: list[tuple[int, str]] = []
        for pos, level, title in headings:
            if pos > offset:
                break
            chain = [c for c in chain if c[0] < level] + [(level, title)]
        titles = [t for _, t in chain]
        fy = None
        for t in titles:
            m = re.search(r"\b(19|20)\d{2}\b", t)
            if m:
                fy = int(m.group(0))
        return titles, fy

    for tm in re.finditer(r"^\{\|.*?^\|\}", wikitext, flags=re.S | re.M):
        table = tm.group(0)
        titles, fallback_year = context(tm.start())
        if any(SKIP_SECTIONS.search(t) for t in titles):
            continue
        caption = re.search(r"^\|\+(.*)$", table, flags=re.M)
        if caption and SKIP_SECTIONS.search(clean(caption.group(1))):
            continue
        rows = split_rows(table)
        header: list[str] | None = None
        header_raw: list[str] = []
        col_date = col_sample = col_source = None
        cand_cols: list[tuple[int, str]] = []
        carry: dict[int, tuple[int, str]] = {}  # col -> (rows remaining, raw)
        last_open_idx: int | None = None
        for row in rows:
            cells = split_cells(row)
            texts = [clean(cell_attrs(c)[1]) for c, _ in cells]
            joined = " ".join(texts).lower()
            is_header_row = cells and (all(h for _, h in cells) or table_is_poll_table(joined)) and header is None
            if is_header_row or (header is not None and all(h for _, h in cells) and table_is_poll_table(joined)):
                if not table_is_poll_table(joined):
                    continue
                header = []
                header_raw = []
                for c, _ in cells:
                    attrs, body = cell_attrs(c)
                    span = int(attrs.get("colspan", 1) or 1)
                    for _ in range(span):
                        header.append(clean(body))
                        header_raw.append(body)
                col_date = next((i for i, h in enumerate(header) if re.search(r"date", h, re.I)), None)
                col_sample = next((i for i, h in enumerate(header) if re.search(r"sample", h, re.I)), None)
                col_source = next((i for i, h in enumerate(header) if re.search(r"poll|source|firm", h, re.I)), 0)
                cand_cols = []
                for i, raw in enumerate(header_raw):
                    if i in (col_date, col_sample, col_source):
                        continue
                    name = normalize_candidate(raw)
                    if name:
                        cand_cols.append((i, name))
                carry = {}
                continue
            if header is None or col_date is None or not cand_cols:
                continue
            # Expand this row honoring rowspans carried from previous rows.
            expanded: list[str] = []
            src = [c for c, _ in cells]
            si = 0
            col = 0
            new_carry: dict[int, tuple[int, str]] = {}
            while col < len(header) and (si < len(src) or col in carry):
                if col in carry:
                    remaining, raw = carry[col]
                    expanded.append(raw)
                    if remaining > 1:
                        new_carry[col] = (remaining - 1, raw)
                    col += 1
                    continue
                attrs, body = cell_attrs(src[si])
                si += 1
                span = int(attrs.get("colspan", 1) or 1)
                rspan = int(attrs.get("rowspan", 1) or 1)
                for k in range(span):
                    expanded.append(body)
                    if rspan > 1:
                        new_carry[col + k] = (rspan - 1, body)
                col += span
            continuation = bool(carry) and col_source in carry
            carry = new_carry
            open_ended = bool(re.search(r"open[- ]ended|unprompted", " ".join(row), re.I))
            if continuation:
                # Second line of a multi-question poll (e.g. open- vs closed-ended
                # versions of the same survey). Keep one version per poll: the
                # standard closed-ended list where the first line was open-ended.
                if last_open_idx is None or last_open_idx != len(polls) - 1 or open_ended:
                    continue
                polls.pop()
            last_open_idx = None
            if len(expanded) <= max(col_date, *(i for i, _ in cand_cols)) // 2:
                continue
            expanded += [""] * (len(header) - len(expanded))
            raw_source = expanded[col_source]
            pollster = clean(raw_source)
            pollster = re.sub(r"\s*\[.*?\]\s*", "", pollster).strip()
            if not pollster or re.search(r"average|aggregate|^rcp|realclear|270 ?to ?win|fivethirtyeight|huffpost pollster|decision desk|silver bulletin|race to the wh", pollster, re.I):
                continue
            dates = parse_dates(expanded[col_date], fallback_year)
            if not dates:
                continue
            n, pop = parse_sample(expanded[col_sample]) if col_sample is not None else (None, "")
            results: dict[str, float] = {}
            for i, name in cand_cols:
                v = parse_pct(expanded[i]) if i < len(expanded) else None
                if v is not None:
                    results[name] = max(results.get(name, 0.0), v)
            if len(results) < 2:
                continue
            poll = Poll(race, pollster, dates[0], dates[1], n, pop, first_url(raw_source), provider, results)
            problem = validate_poll(poll)
            if problem:
                rejected.append(f"{race} {pollster[:40]} {dates[1]}: {problem}")
                continue
            polls.append(poll)
            if open_ended:
                last_open_idx = len(polls) - 1
    return polls, rejected


def validate_poll(p: Poll, today: dt.date | None = None) -> str | None:
    today = today or dt.date.today()
    year = int(p.race[:4])
    try:
        start, end = dt.date.fromisoformat(p.start), dt.date.fromisoformat(p.end)
    except ValueError:
        return "bad date"
    if end > today + dt.timedelta(days=1):
        return f"date in the future ({p.end})"
    if end > dt.date.fromisoformat(ELECTION_DAY[year]):
        return "after election day"
    if start.year < year - 6:
        return f"implausibly early ({p.start})"
    if (end - start).days > 60:
        return f"field period {(end - start).days} days"
    if re.search(r"[{}|=<>]|cite web", p.pollster):
        return "markup in pollster name"
    total = sum(p.results.values())
    if total > 115:
        return f"results sum to {total:.0f}%"
    if p.sample is not None and p.sample < 50:
        p.sample = None
    return None


# ---------------------------------------------------------------------------
# VoteHub
# ---------------------------------------------------------------------------


def load_votehub(offline: bool, warnings: list[str]) -> list[Poll]:
    path = RAW / "votehub.json"
    payload = None
    if not offline:
        try:
            payload = json.loads(http_get(VOTEHUB_API))
            if not isinstance(payload, list):
                raise RuntimeError("unexpected payload")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload), encoding="utf-8")
        except (RuntimeError, json.JSONDecodeError) as exc:
            warnings.append(f"VoteHub fetch failed ({exc}); using cache")
    if payload is None:
        if not path.exists():
            warnings.append("VoteHub: no data")
            return []
        payload = json.loads(path.read_text(encoding="utf-8"))
    polls = []
    for item in payload:
        party = VOTEHUB_SUBJECTS.get((item.get("subject") or "").strip())
        if not party:
            continue
        start, end = item.get("start_date") or "", item.get("end_date") or item.get("start_date") or ""
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", start or "") or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", end or ""):
            continue
        results = {}
        for ans in item.get("answers") or []:
            name = normalize_candidate(str(ans.get("choice") or ""))
            try:
                v = float(ans.get("pct"))
            except (TypeError, ValueError):
                continue
            if name and 0 <= v <= 100:
                results[name] = v
        if len(results) < 2:
            continue
        n = item.get("sample_size")
        pop = (item.get("population") or "").upper()
        poll = Poll(f"2028-{party}", (item.get("pollster") or "").strip(), start, end,
                    int(n) if isinstance(n, (int, float)) and n else None,
                    {"LV": "LV", "RV": "RV", "A": "A"}.get(pop, ""), item.get("url") or "", "votehub", results)
        if validate_poll(poll) is None and poll.pollster:
            polls.append(poll)
    return polls


def merge(primary: list[Poll], extra: list[Poll], fuzz: int = 3) -> list[Poll]:
    """Add polls from `extra` that aren't already in `primary` (same race,
    overlapping pollster name, end dates within `fuzz` days)."""
    seen: dict[str, list[tuple[dt.date, str]]] = {}
    for p in primary:
        seen.setdefault(p.race, []).append((dt.date.fromisoformat(p.end), pollster_key(p.pollster)))
    out = list(primary)
    for p in extra:
        k, d = pollster_key(p.pollster), dt.date.fromisoformat(p.end)
        if any(abs((d - sd).days) <= fuzz and (k in sk or sk in k) for sd, sk in seen.get(p.race, [])):
            continue
        out.append(p)
        seen.setdefault(p.race, []).append((d, k))
    return out


def dedupe(polls: list[Poll]) -> list[Poll]:
    """Wikipedia sometimes lists the same poll in two tables; keep one."""
    by_key: dict[tuple, Poll] = {}
    for p in polls:
        k = p.key
        if k not in by_key or len(p.results) > len(by_key[k].results):
            by_key[k] = p
    return list(by_key.values())


# ---------------------------------------------------------------------------
# FiveThirtyEight
# ---------------------------------------------------------------------------

FTE_SHORT = {
    "Pete du Pont": "du Pont", "Robert F. Kennedy": "Kennedy", "Hillary Rodham Clinton": "Clinton",
}


def build_fte(refresh: bool, offline: bool) -> list[dict]:
    """Return compact 538 rows [{race, candidate, date, pct}] (national only)."""
    out_path = DATA / "fte_averages.csv"
    if out_path.exists() and not refresh:
        with out_path.open(newline="", encoding="utf-8") as f:
            return [dict(r, pct=float(r["pct"])) for r in csv.DictReader(f)]
    RAW.mkdir(exist_ok=True)
    for fname, url in FTE_SOURCES.items():
        path = RAW / fname
        if (refresh and not offline) or not path.exists():
            if offline:
                raise RuntimeError(f"raw/{fname} missing and --offline set")
            print(f"downloading {fname}")
            path.write_bytes(http_get(url, timeout=300))
    rows = []
    with (RAW / "pres_primary_avgs_1980-2016.csv").open(newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            race = f"{r['race'][:4]}-{r['race'][4:]}"
            if r["state"] != "National" or race not in RACES:
                continue
            name = r["candidate_name"]
            rows.append({"race": race, "candidate": FTE_SHORT.get(name) or normalize_candidate(name) or name,
                         "date": r["modeldate"], "pct": float(r["pct_estimate"])})
    with (RAW / "presidential_primary_averages_2024.csv").open(newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            party = {"DEM": "D", "REP": "R"}.get(r["party"])
            race = f"{r['cycle']}-{party}"
            if r["state"] != "National" or race not in RACES:
                continue
            name = r["candidate"]
            rows.append({"race": race, "candidate": FTE_SHORT.get(name) or normalize_candidate(name) or name,
                         "date": r["date"], "pct": float(r["pct_estimate"])})
    # The 1980–2016 file stores dates as M/D/YYYY in some rows; normalize.
    for r in rows:
        if "/" in r["date"]:
            m, d, y = r["date"].split("/")
            r["date"] = f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
    # Collapse duplicate (race, candidate, date) rows.
    uniq: dict[tuple, dict] = {}
    for r in rows:
        uniq[(r["race"], r["candidate"], r["date"])] = r
    rows = sorted(uniq.values(), key=lambda r: (r["race"], r["date"], r["candidate"]))
    DATA.mkdir(exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["race", "candidate", "date", "pct"], lineterminator="\n")
        w.writeheader()
        for r in rows:
            w.writerow({**r, "pct": f"{r['pct']:.2f}"})
    return rows


# ---------------------------------------------------------------------------
# Averaging
# ---------------------------------------------------------------------------

WINDOW_DAYS = 30        # polls whose field period ended in the last 30 days…
SPARSE_WINDOW_DAYS = 90  # …or the last 90 when fewer than 3 pollsters are active
HALF_LIFE_DAYS = 14     # recency weight halves every two weeks
MIN_SHARE = 0.5         # candidate must appear in ≥ half the polls in the window
MAX_GAP_DAYS = 120      # no poll in this long → no average (shown as a gap)


def average_series(polls: list[Poll], election: dt.date, until: dt.date) -> dict[str, dict[int, float]]:
    """Daily polling average per candidate, keyed by days-before-election.

    For each day: take polls that finished fieldwork in the trailing 30 days
    (90 if fewer than three pollsters were active); keep only each pollster's
    most recent poll; weight each by sqrt(sample size) × recency (14-day
    half-life). A candidate's average uses only polls that asked about them,
    and is reported only if at least half those polls did.
    """
    if not polls:
        return {}
    polls = sorted(polls, key=lambda p: p.end)
    ends = [dt.date.fromisoformat(p.end) for p in polls]
    samples = [p.sample for p in polls if p.sample]
    default_n = statistics.median(samples) if samples else 800
    first = ends[0]
    last_day = min(until, election)
    out: dict[str, dict[int, float]] = {}
    day = first
    lo = 0
    while day <= last_day:
        def window(days: int) -> list[int]:
            start = day - dt.timedelta(days=days)
            return [i for i in range(len(polls)) if start < ends[i] <= day]
        idx = window(WINDOW_DAYS)
        if len({pollster_key(polls[i].pollster) for i in idx}) < 3:
            idx = window(SPARSE_WINDOW_DAYS)
        if not idx:
            # Report nothing during long droughts.
            recent = [e for e in ends if e <= day]
            if not recent or (day - recent[-1]).days > MAX_GAP_DAYS:
                day += dt.timedelta(days=1)
                continue
            idx = [i for i in range(len(polls)) if ends[i] == recent[-1]]
        latest: dict[str, int] = {}
        for i in idx:
            k = pollster_key(polls[i].pollster)
            if k not in latest or ends[i] >= ends[latest[k]]:
                latest[k] = i
        chosen = list(latest.values())
        weights = {}
        for i in chosen:
            n = min(polls[i].sample or default_n, 5000)
            age = (day - ends[i]).days
            weights[i] = math.sqrt(n) * 0.5 ** (age / HALF_LIFE_DAYS)
        cands: dict[str, list[tuple[float, float]]] = {}
        for i in chosen:
            for name, v in polls[i].results.items():
                cands.setdefault(name, []).append((v, weights[i]))
        days_out = (election - day).days
        for name, vals in cands.items():
            if len(vals) < MIN_SHARE * len(chosen):
                continue
            wsum = sum(w for _, w in vals)
            out.setdefault(name, {})[days_out] = sum(v * w for v, w in vals) / wsum
        day += dt.timedelta(days=1)
    return {name: smooth(series) for name, series in out.items()}


SMOOTH_DAYS = 7  # final trailing mean, so a single pollster entering or leaving the window doesn't jolt the line


def smooth(series: dict[int, float], days: int = SMOOTH_DAYS) -> dict[int, float]:
    out = {}
    for d in series:
        vals = [series[k] for k in range(d, d + days) if k in series]
        out[d] = sum(vals) / len(vals)
    return out


# ---------------------------------------------------------------------------
# Payload
# ---------------------------------------------------------------------------


def compact(series: dict[int, float], step: int = 1) -> list[list]:
    """[[days_out, pct], ...] sorted from earliest to latest, rounded."""
    items = sorted(series.items(), reverse=True)
    if step > 1:
        keep = [kv for kv in items if kv[0] % step == 0]
        if items and items[-1] not in keep:
            keep.append(items[-1])
        items = keep
    return [[d, round(v, 1)] for d, v in items]


def fte_series(rows: list[dict], race: str) -> dict[str, dict[int, float]]:
    election = dt.date.fromisoformat(ELECTION_DAY[int(race[:4])])
    out: dict[str, dict[int, float]] = {}
    for r in rows:
        if r["race"] != race:
            continue
        d = (election - dt.date.fromisoformat(r["date"])).days
        out.setdefault(r["candidate"], {})[d] = r["pct"]
    return out


def agreement(ours: dict[str, dict[int, float]], fte: dict[str, dict[int, float]]) -> dict | None:
    """Mean absolute difference between our average and 538's, over days and
    candidates where both exist and 538 has the candidate above 5%."""
    diffs = []
    for name, s in fte.items():
        o = ours.get(name)
        if not o:
            continue
        for d, v in s.items():
            if v >= 5 and d in o:
                diffs.append(abs(o[d] - v))
    if len(diffs) < 30:
        return None
    return {"mean_abs_diff": round(statistics.mean(diffs), 2), "points": len(diffs)}


def build_payload(polls: list[Poll], fte_rows: list[dict], today: dt.date, sources: dict) -> dict:
    races_out = {}
    for race in sorted({*RACES, "2028-D", "2028-R"}):
        year = int(race[:4])
        election = dt.date.fromisoformat(ELECTION_DAY[year])
        rp = [p for p in polls if p.race == race]
        ours = average_series(rp, election, today)
        fte = fte_series(fte_rows, race)
        entry = {"election": ELECTION_DAY[year], **RACES.get(race, {})}
        if year == 2028:
            entry["average"] = {k: compact(v) for k, v in ours.items()}
            entry["polls"] = [
                {"pollster": p.pollster, "start": p.start, "end": p.end, "n": p.sample,
                 "pop": p.population, "url": p.url, "via": p.provider,
                 "results": dict(sorted(p.results.items(), key=lambda kv: -kv[1]))}
                for p in sorted(rp, key=lambda p: (p.end, p.pollster), reverse=True)
            ]
        else:
            # Use our poll-based average where 538 has no data (early cycle),
            # and 538's published average from the day it begins.
            fte_start = max((d for s in fte.values() for d in s), default=-1)
            blended: dict[str, dict[int, float]] = {}
            for name, s in ours.items():
                for d, v in s.items():
                    if d > fte_start:
                        blended.setdefault(name, {})[d] = v
            for name, s in fte.items():
                for d, v in s.items():
                    blended.setdefault(name, {})[d] = v
            # Downsample to every 3rd day to keep the payload small.
            entry["average"] = {k: compact(v, step=3) for k, v in blended.items() if max(v.values()) >= 3}
            entry["fte_start"] = fte_start if fte_start >= 0 else None
            entry["poll_count"] = len(rp)
            entry["check"] = agreement(ours, fte)
        races_out[race] = entry
    return {
        "generated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "method": {
            "window_days": WINDOW_DAYS, "sparse_window_days": SPARSE_WINDOW_DAYS,
            "half_life_days": HALF_LIFE_DAYS, "min_share": MIN_SHARE, "smooth_days": SMOOTH_DAYS,
        },
        "sources": sources,
        "races": races_out,
    }


def write_polls_csv(polls: list[Poll]) -> None:
    DATA.mkdir(exist_ok=True)
    with (DATA / "polls.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["race", "pollster", "start", "end", "sample", "population", "candidate", "pct", "source_url", "via"])
        for p in sorted(polls, key=lambda p: (p.race, p.end, p.pollster)):
            for name, v in sorted(p.results.items(), key=lambda kv: -kv[1]):
                w.writerow([p.race, p.pollster, p.start, p.end, p.sample or "", p.population, name, f"{v:g}", p.url, p.provider])


def read_polls_csv(races: set[str]) -> list[Poll]:
    path = DATA / "polls.csv"
    if not path.exists():
        return []
    by: dict[tuple, Poll] = {}
    with path.open(newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if r["race"] not in races:
                continue
            k = (r["race"], r["pollster"], r["start"], r["end"])
            if k not in by:
                by[k] = Poll(r["race"], r["pollster"], r["start"], r["end"],
                             int(r["sample"]) if r["sample"] else None, r["population"],
                             r["source_url"], r["via"], {})
            by[k].results[r["candidate"]] = float(r["pct"])
    return list(by.values())


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--offline", action="store_true", help="use cached raw/ files only")
    ap.add_argument("--refresh-history", action="store_true", help="re-scrape 2008–2024 Wikipedia pages")
    ap.add_argument("--refresh-fte", action="store_true", help="re-download FiveThirtyEight files")
    ap.add_argument("--only-if-changed", action="store_true",
                    help="skip rewriting data.js when no poll changed and it was already built today")
    ap.add_argument("--today", help="override today's date (YYYY-MM-DD), for testing")
    args = ap.parse_args()
    today = dt.date.fromisoformat(args.today) if args.today else dt.date.today()
    warnings: list[str] = []
    rejected: list[str] = []

    # Past cycles: re-scrape only on request; otherwise reuse data/polls.csv.
    history: list[Poll] = []
    if args.refresh_history or not read_polls_csv(set(HISTORY_PAGES)):
        for race, cfg in HISTORY_PAGES.items():
            text = cached_wikitext(race, cfg["title"], refresh=True, offline=args.offline, warnings=warnings)
            if text:
                ps, rej = parse_tables(race, text)
                history += ps
                rejected += rej
                print(f"[history {race}] {len(ps)} polls")
    else:
        history = read_polls_csv(set(HISTORY_PAGES))
        print(f"[history] reusing {len(history)} polls from data/polls.csv")

    # 2028: always refresh.
    current: list[Poll] = []
    for race, cfg in CURRENT_PAGES.items():
        text = cached_wikitext(race, cfg["title"], refresh=True, offline=args.offline, warnings=warnings)
        if text:
            ps, rej = parse_tables(race, text)
            current += ps
            rejected += rej
            print(f"[wikipedia {race}] {len(ps)} polls")
    wiki_count = len(current)
    vh = load_votehub(args.offline, warnings)
    current = merge(dedupe(current), vh)
    print(f"[votehub] {len(vh)} polls, {len(current) - wiki_count} not on Wikipedia")

    # Guard rails: never publish a collapsed dataset.
    previous = read_polls_csv({"2028-D", "2028-R"})
    for race in ("2028-D", "2028-R"):
        now_n = sum(p.race == race for p in current)
        before_n = sum(p.race == race for p in previous)
        if now_n == 0 or (before_n and now_n < 0.8 * before_n):
            raise RuntimeError(f"{race}: only {now_n} polls parsed (previously {before_n}); refusing to overwrite")

    polls = dedupe(history) + current
    fte_rows = build_fte(args.refresh_fte, args.offline)
    newest = {r: max((p.end for p in current if p.race == r), default=None) for r in ("2028-D", "2028-R")}
    sources = {
        "wikipedia_2028": {r: f"https://en.wikipedia.org/wiki/{urllib.parse.quote(c['title'].replace(' ', '_'))}" for r, c in CURRENT_PAGES.items()},
        "votehub": "https://votehub.com/polls/",
        "fivethirtyeight": "https://github.com/fivethirtyeight/data/tree/master/polls",
        "newest_poll": newest,
        "poll_counts": {r: sum(p.race == r for p in current) for r in ("2028-D", "2028-R")},
        "rejected_rows": len(rejected),
    }
    payload = build_payload(polls, fte_rows, today, sources)

    before_csv = (DATA / "polls.csv").read_text(encoding="utf-8") if (DATA / "polls.csv").exists() else ""
    write_polls_csv(polls)
    changed = (DATA / "polls.csv").read_text(encoding="utf-8") != before_csv
    js = "window.POLL_DATA = " + json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + ";\n"
    js_path = ROOT / "data.js"
    previous_day = None
    if js_path.exists():
        m = re.search(r'"generated":"(\d{4}-\d{2}-\d{2})', js_path.read_text(encoding="utf-8")[:200])
        previous_day = m.group(1) if m else None
    if args.only_if_changed and not changed and previous_day == today.isoformat():
        # Nothing new: leave data.js alone so the scheduled job doesn't commit noise.
        print("no new polls; data.js unchanged")
    else:
        js_path.write_text(js, encoding="utf-8")
        print(f"polls {'changed' if changed else 'unchanged'}; wrote data.js")

    for w in warnings:
        print(f"warning: {w}", file=sys.stderr)
    if rejected:
        print(f"{len(rejected)} rows rejected by validation:", file=sys.stderr)
        for r in rejected[:40]:
            print(f"  - {r}", file=sys.stderr)
    print(f"2028 polls: D={sources['poll_counts']['2028-D']} (newest {newest['2028-D']}), "
          f"R={sources['poll_counts']['2028-R']} (newest {newest['2028-R']})")
    for race, e in payload["races"].items():
        if e.get("check"):
            print(f"  {race}: our average vs 538 — mean abs diff {e['check']['mean_abs_diff']} pts over {e['check']['points']} points")
    print(f"payload {len(js):,} bytes")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:  # noqa: BLE001
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)
