#!/usr/bin/env python3
"""Scrape primary polling data (current + historical) and rebuild site data files.

Sources
-------
Current (2028 D/R nationwide individual polls)
  Wikipedia:
    - Nationwide opinion polling for the 2028 Democratic Party presidential primaries
    - Nationwide opinion polling for the 2028 Republican Party presidential primaries

Historical (daily smoothed averages, National only)
  FiveThirtyEight open data on GitHub:
    - polls/pres_primary_avgs_1980-2016.csv  (2000–2016 cycles)
    - polls/2024-averages/presidential_primary_averages_2024.csv  (2020 D, 2024 R)

Usage
-----
  # Live refresh of 2028 polls + rebuild polls.csv and embedded HTML data
  python3 scripts/update_polls.py --update-html

  # Also re-download historical 538 CSVs, then rebuild everything
  python3 scripts/update_polls.py --fetch-historical --update-html

  # Offline: parse checked-in raw wiki files only
  python3 scripts/update_polls.py --no-fetch
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import html
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RAW_DIR = ROOT / "raw"
POLL_FIELDS = ["cycle", "party", "candidate", "pollster", "date", "pct"]
SOURCE_FIELDS = ["party", "pollster", "date", "source_url", "source_label"]
USER_AGENT = "primary-poll-compare/2.0 (local data refresh; educational)"

WIKI_API = "https://en.wikipedia.org/w/api.php"

# Dedicated nationwide polling pages (tables live here as of mid-2026).
WIKI_NATIONWIDE = {
    "D": "Nationwide opinion polling for the 2028 Democratic Party presidential primaries",
    "R": "Nationwide opinion polling for the 2028 Republican Party presidential primaries",
}

# Fallback: older layout nested under the main election article.
WIKI_FALLBACK_SECTIONS = {
    "D": ("2028 United States presidential election", "Democratic primary"),
    "R": ("2028 United States presidential election", "Republican primary"),
}

# FiveThirtyEight open-data CSVs (historical averages).
FTE_SOURCES = {
    "pres_primary_avgs_1980-2016.csv": (
        "https://raw.githubusercontent.com/fivethirtyeight/data/master/"
        "polls/pres_primary_avgs_1980-2016.csv"
    ),
    "presidential_primary_averages_2024.csv": (
        "https://raw.githubusercontent.com/fivethirtyeight/data/master/"
        "polls/2024-averages/presidential_primary_averages_2024.csv"
    ),
}


@dataclass(frozen=True)
class PollRow:
    cycle: str
    party: str
    candidate: str
    pollster: str
    date: str
    pct: str


@dataclass(frozen=True)
class SourceRow:
    party: str
    pollster: str
    date: str
    source_url: str
    source_label: str


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def http_get(url: str, timeout: int = 60) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} fetching {url}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Network error fetching {url}: {exc.reason}") from exc


def fetch_wikitext(title: str) -> str:
    params = urllib.parse.urlencode(
        {
            "action": "query",
            "prop": "revisions",
            "titles": title,
            "rvprop": "content",
            "rvslots": "main",
            "format": "json",
            "formatversion": "2",
            "redirects": "1",
        }
    )
    payload = json.loads(http_get(f"{WIKI_API}?{params}").decode("utf-8"))
    pages = payload.get("query", {}).get("pages", [])
    if not pages or pages[0].get("missing"):
        raise RuntimeError(f"Wikipedia page not found: {title}")
    return pages[0]["revisions"][0]["slots"]["main"]["content"]


def fetch_historical_csvs(raw_dir: Path, force: bool = False) -> list[str]:
    """Download FiveThirtyEight historical average CSVs into raw/.

    Returns a list of status messages.
    """
    messages: list[str] = []
    raw_dir.mkdir(parents=True, exist_ok=True)
    for filename, url in FTE_SOURCES.items():
        dest = raw_dir / filename
        if dest.exists() and not force:
            messages.append(f"kept existing {dest.relative_to(ROOT)} ({dest.stat().st_size:,} bytes)")
            continue
        print(f"Downloading {filename} …")
        data = http_get(url, timeout=180)
        if not data or data[:1] == b"<":
            raise RuntimeError(f"Unexpected response (not CSV) from {url}")
        dest.write_bytes(data)
        messages.append(f"wrote {dest.relative_to(ROOT)} ({len(data):,} bytes)")
    return messages


# ---------------------------------------------------------------------------
# Wikitext cleaning / table parsing
# ---------------------------------------------------------------------------


def strip_refs(text: str) -> str:
    text = re.sub(r"<ref\b[^/>]*/>", "", text, flags=re.I)
    text = re.sub(r"<ref\b[^>]*>.*?</ref>", "", text, flags=re.I | re.S)
    # Footnotes used for "other" breakdowns: {{efn|...}} / {{Efn|...}}
    text = re.sub(r"\{\{[Ee]fn\|[^{}]*\}\}", "", text)
    return text


def strip_templates(text: str) -> str:
    # Peel nested templates from the inside out.
    while "{{" in text and "}}" in text:
        new = re.sub(r"\{\{[^{}]*\}\}", "", text)
        if new == text:
            break
        text = new
    return text


def clean_cell(text: str) -> str:
    text = strip_refs(text)
    text = strip_templates(text)
    text = re.sub(r"<br\s*/?>", " ", text, flags=re.I)
    text = re.sub(r"'''?", "", text)
    text = re.sub(r"\[\[([^|\]]+)\|([^\]]+)\]\]", r"\2", text)
    text = re.sub(r"\[\[([^\]]+)\]\]", r"\1", text)
    text = re.sub(r"\[https?://[^\s\]]+\s+([^\]]+)\]", r"\1", text)
    text = re.sub(r"\[[^\]]+\]", "", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = text.replace("&nbsp;", " ")
    text = re.sub(r"\s+", " ", text).strip()
    return text


def source_from_cell(text: str) -> tuple[str, str]:
    match = re.search(r"\[(https?://[^\s\]]+)\s+([^\]]+)\]", text)
    if match:
        return match.group(1), clean_cell(match.group(2))
    return "", clean_cell(text)


def split_wiki_rows(table: str) -> list[str]:
    rows: list[str] = []
    current: list[str] = []
    for line in table.splitlines():
        if line.startswith("|-"):
            if current:
                rows.append("\n".join(current))
                current = []
            continue
        if line.startswith("|") or line.startswith("!"):
            current.append(line)
    if current:
        rows.append("\n".join(current))
    return rows


def split_cells(row: str) -> list[str]:
    cells: list[str] = []
    buf: list[str] = []
    depth_template = 0
    depth_link = 0
    i = 0
    text = row.strip()
    while i < len(text):
        ch = text[i]
        nxt = text[i : i + 2]
        if nxt == "{{":
            depth_template += 1
            buf.append(nxt)
            i += 2
            continue
        if nxt == "}}" and depth_template:
            depth_template -= 1
            buf.append(nxt)
            i += 2
            continue
        if nxt == "[[":
            depth_link += 1
            buf.append(nxt)
            i += 2
            continue
        if nxt == "]]" and depth_link:
            depth_link -= 1
            buf.append(nxt)
            i += 2
            continue
        if ch == "\n" and i + 1 < len(text) and text[i + 1] in "|!":
            cells.append("".join(buf).strip())
            buf = []
            i += 2
            continue
        if nxt in ("||", "!!") and depth_template == 0 and depth_link == 0:
            cells.append("".join(buf).strip())
            buf = []
            i += 2
            continue
        buf.append(ch)
        i += 1
    if buf:
        cells.append("".join(buf).strip())
    return [re.sub(r"^[!|]\s*", "", c).strip() for c in cells if c.strip()]


def remove_cell_attrs(cell: str) -> str:
    if "|" in cell:
        before, after = cell.split("|", 1)
        if re.search(r"\b(rowspan|colspan|style|class|align|valign)\s*=", before, re.I):
            return after.strip()
    return cell.strip()


def extract_heading_section(wikitext: str, heading: str) -> str:
    pattern = re.compile(rf"^(=+)\s*{re.escape(heading)}\s*\1\s*$", flags=re.M)
    match = pattern.search(wikitext)
    if not match:
        raise RuntimeError(f"Could not find section: {heading}")
    level = len(match.group(1))
    next_match = re.search(
        rf"^={{1,{level}}}[^=].*?={{1,{level}}}\s*$",
        wikitext[match.end() :],
        flags=re.M,
    )
    end = match.end() + next_match.start() if next_match else len(wikitext)
    return wikitext[match.start() : end]


def find_all_poll_tables(wikitext: str) -> list[str]:
    """Return every wikitable that looks like an individual-poll table."""
    tables = re.findall(r"\{\|.*?\n\|\}", wikitext, flags=re.S)
    out: list[str] = []
    for table in tables:
        cleaned = clean_cell(table).lower()
        if "poll source" not in cleaned or "date" not in cleaned:
            continue
        # Require sample-size or undecided so we skip aggregator-only tables.
        if "sample size" in cleaned or "undecided" in cleaned:
            out.append(table)
    return out


def parse_date(date_text: str, fallback_year: int | None = None) -> str | None:
    text = clean_cell(date_text)
    text = re.sub(r"\([^)]*\)", "", text).strip()
    text = text.replace("–", "-").replace("—", "-")
    year_match = re.search(r"\b(20\d{2})\b", text)
    if year_match:
        year = int(year_match.group(1))
    elif fallback_year is not None:
        year = fallback_year
    else:
        return None
    month_match = re.search(
        r"\b(January|February|March|April|May|June|July|August|September|October|November|December)\b",
        text,
        flags=re.I,
    )
    if not month_match:
        return None
    month_name = month_match.group(1).title()
    after_month = text[month_match.end() :]
    days = re.findall(r"\b([0-3]?\d)\b", after_month)
    if not days:
        return None
    # First day administered — matches the existing dataset convention.
    day = int(days[0])
    month = dt.datetime.strptime(month_name, "%B").month
    try:
        return dt.date(year, month, day).isoformat()
    except ValueError:
        return None


def parse_pct(cell: str) -> str | None:
    text = clean_cell(cell)
    if not text or text in {"-", "—", "–", "N/A", "n/a"}:
        return None
    # Asterisk-only cells mean ~0% / less than 0.5%.
    if "*" in text and not re.search(r"\d", text):
        return "0.0"
    match = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*%?", text)
    if not match:
        return None
    # Guard against sample-size style numbers that snuck into wrong columns.
    value = float(match.group(1))
    if value > 100:
        return None
    return f"{value:.1f}"


# Last-name (or preferred short name) for chart labels.
CANDIDATE_ALIASES = {
    "Cory Booker": "Booker",
    "Pete Buttigieg": "Buttigieg",
    "Kamala Harris": "Harris",
    "Gavin Newsom": "Newsom",
    "Alexandria Ocasio-Cortez": "Ocasio-Cortez",
    "AOC": "Ocasio-Cortez",
    "JB Pritzker": "Pritzker",
    "J. B. Pritzker": "Pritzker",
    "J.B. Pritzker": "Pritzker",
    "Josh Shapiro": "Shapiro",
    "Tim Walz": "Walz",
    "Andy Beshear": "Beshear",
    "Mark Kelly": "Kelly",
    "Gretchen Whitmer": "Whitmer",
    "Wes Moore": "Moore",
    "Jon Ossoff": "Ossoff",
    "Raphael Warnock": "Warnock",
    "Stephen A. Smith": "Smith",
    "Ro Khanna": "Khanna",
    "Rahm Emanuel": "Emanuel",
    "Ruben Gallego": "Gallego",
    "Elissa Slotkin": "Slotkin",
    "Chris Murphy": "Murphy",
    "Ted Cruz": "Cruz",
    "Ron DeSantis": "DeSantis",
    "Nikki Haley": "Haley",
    "Robert F. Kennedy Jr.": "Kennedy Jr.",
    "RFK Jr.": "Kennedy Jr.",
    "Vivek Ramaswamy": "Ramaswamy",
    "Marco Rubio": "Rubio",
    "Donald Trump": "Trump",
    "Donald Trump Jr.": "Trump Jr.",
    "JD Vance": "Vance",
    "J. D. Vance": "Vance",
    "J.D. Vance": "Vance",
    "Sarah Huckabee Sanders": "Sanders",
    "Brian Kemp": "Kemp",
    "Rand Paul": "Paul",
    "Tulsi Gabbard": "Gabbard",
}


SKIP_HEADERS = {
    "other",
    "undecided",
    "sample size",
    "poll source",
    "date(s) administered",
    "date",
    "lead",
    "spread",
    "margin",
    "moe",
    "margin of error",
    "aggregator",
    "updated",
}


def normalize_candidate(header: str) -> str | None:
    name = clean_cell(header)
    if not name:
        return None
    lowered = name.lower().rstrip(".")
    if lowered in SKIP_HEADERS:
        return None
    if name in CANDIDATE_ALIASES:
        return CANDIDATE_ALIASES[name]
    # Already a short last name used as a header? Keep it.
    if " " not in name and name[:1].isupper():
        return name
    return CANDIDATE_ALIASES.get(name, name)


def parse_poll_table(party: str, table: str, fallback_year: int | None = None) -> tuple[list[PollRow], list[SourceRow]]:
    rows = split_wiki_rows(table)
    header_cells: list[str] = []
    data_rows: list[list[str]] = []
    for row in rows:
        cells = [remove_cell_attrs(c) for c in split_cells(row)]
        if not cells:
            continue
        cleaned = [clean_cell(c) for c in cells]
        if any(c.lower() == "poll source" for c in cleaned):
            header_cells = cleaned
            continue
        if header_cells and len(cells) >= 4:
            data_rows.append(cells)
    if not header_cells:
        return [], []

    candidate_cols: list[tuple[int, str]] = []
    for idx, header in enumerate(header_cells):
        candidate = normalize_candidate(header)
        if candidate:
            candidate_cols.append((idx, candidate))

    polls: list[PollRow] = []
    sources: list[SourceRow] = []
    for cells in data_rows:
        if len(cells) < len(header_cells):
            cells = cells + [""] * (len(header_cells) - len(cells))
        source_url, source_label = source_from_cell(cells[0])
        pollster = clean_cell(cells[0])
        # Skip aggregate / blank / non-poll rows.
        if not pollster:
            continue
        lowered = pollster.lower()
        if lowered in {"aggregate", "average", "rcp average", "polling average"}:
            continue
        date = parse_date(cells[1], fallback_year=fallback_year)
        if not date:
            continue
        sources.append(SourceRow(party, pollster, date, source_url, source_label or pollster))
        for idx, candidate in candidate_cols:
            if idx >= len(cells):
                continue
            pct = parse_pct(cells[idx])
            if pct is None:
                continue
            polls.append(PollRow("2028", party, candidate, pollster, date, pct))
    return polls, sources


def section_year_hint(section_heading: str) -> int | None:
    match = re.search(r"\b(20\d{2})\b", section_heading)
    return int(match.group(1)) if match else None


def parse_party_wikitext(party: str, wikitext: str) -> tuple[list[PollRow], list[SourceRow]]:
    """Parse all individual-poll tables on a nationwide wiki page.

    Year-section headings (e.g. ``== 2025 ==``) supply a fallback year when a
    date cell omits one.
    """
    # Build (start_offset -> year) map from top-level year sections.
    year_at: list[tuple[int, int | None]] = [(0, None)]
    for match in re.finditer(r"^(=+)\s*(.+?)\s*\1\s*$", wikitext, flags=re.M):
        year = section_year_hint(match.group(2))
        if year is not None:
            year_at.append((match.start(), year))

    def year_for_offset(offset: int) -> int | None:
        current: int | None = None
        for pos, year in year_at:
            if pos > offset:
                break
            current = year
        return current

    tables = find_all_poll_tables(wikitext)
    if not tables:
        raise RuntimeError(f"No nationwide poll tables found for party {party}")

    all_polls: list[PollRow] = []
    all_sources: list[SourceRow] = []
    for table in tables:
        offset = wikitext.find(table)
        polls, sources = parse_poll_table(party, table, fallback_year=year_for_offset(offset))
        all_polls.extend(polls)
        all_sources.extend(sources)

    all_polls = sorted(set(all_polls), key=lambda p: (p.party, p.date, p.pollster, p.candidate), reverse=True)
    all_sources = sorted(set(all_sources), key=lambda s: (s.party, s.date, s.pollster), reverse=True)
    return all_polls, all_sources


def load_2028_from_wikipedia(raw_dir: Path, no_fetch: bool) -> tuple[list[PollRow], list[SourceRow]]:
    all_polls: list[PollRow] = []
    all_sources: list[SourceRow] = []
    for party, title in WIKI_NATIONWIDE.items():
        cache_path = raw_dir / f"wiki_2028_{party}_nationwide.wiki"
        if no_fetch:
            if not cache_path.exists():
                raise RuntimeError(f"--no-fetch set but missing {cache_path}")
            wikitext = cache_path.read_text(encoding="utf-8")
            print(f"[{party}] reading cached {cache_path.name}")
        else:
            print(f"[{party}] fetching Wikipedia: {title}")
            try:
                wikitext = fetch_wikitext(title)
            except RuntimeError as primary_err:
                # Fall back to older nested-section layout on the main article.
                fb_title, fb_section = WIKI_FALLBACK_SECTIONS[party]
                print(f"[{party}] primary page failed ({primary_err}); trying fallback section on main article")
                article = fetch_wikitext(fb_title)
                wikitext = extract_heading_section(article, fb_section)
            cache_path.write_text(wikitext, encoding="utf-8")

        polls, sources = parse_party_wikitext(party, wikitext)
        print(f"[{party}] {len(polls)} candidate-rows from {len(sources)} source polls")
        all_polls.extend(polls)
        all_sources.extend(sources)

    all_polls = sorted(set(all_polls), key=lambda p: (p.party, p.date, p.pollster, p.candidate), reverse=True)
    all_sources = sorted(set(all_sources), key=lambda s: (s.party, s.date, s.pollster), reverse=True)
    return all_polls, all_sources


# ---------------------------------------------------------------------------
# Historical (FiveThirtyEight averages)
# ---------------------------------------------------------------------------


def short_candidate_name(name: str) -> str:
    explicit = {
        "Al Gore": "Gore",
        "George W. Bush": "Bush",
        "Gary L. Bauer": "Bauer",
        "Orrin G. Hatch": "Hatch",
        "Al Sharpton Jr.": "Sharpton",
        "Carol Moseley-Braun": "Moseley-Braun",
        "Dennis J. Kucinich": "Kucinich",
        "Joseph I. Lieberman": "Lieberman",
        "Richard A. Gephardt": "Gephardt",
        "Christopher J. Dodd": "Dodd",
        "Hillary Rodham Clinton": "Clinton",
        "Joseph R. Biden Jr.": "Biden",
        "Rudolph W. Giuliani": "Giuliani",
        "Jon M. Huntsman, Jr.": "Huntsman",
        "Bernard Sanders": "Sanders",
        "Benjamin S. Carson": "Carson",
        "James S. Gilmore III": "Gilmore",
        "John Richard Kasich": "Kasich",
        "Piyush Amrit Jindal": "Jindal",
        "Cory A. Booker": "Booker",
        "Jay Robert Inslee": "Inslee",
        "John K. Delaney": "Delaney",
        "Kamala D. Harris": "Harris",
        "Michael F. Bennet": "Bennet",
    }
    if name in explicit:
        return explicit[name]
    cleaned = name.replace(",", "")
    parts = [p for p in cleaned.split() if p not in {"Jr.", "Jr", "III", "II"}]
    return parts[-1] if parts else name


def build_historical_rows(raw_dir: Path) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    wanted_538 = {
        "2000D": ("2000", "D"),
        "2000R": ("2000", "R"),
        "2004D": ("2004", "D"),
        "2008D": ("2008", "D"),
        "2008R": ("2008", "R"),
        "2012R": ("2012", "R"),
        "2016D": ("2016", "D"),
        "2016R": ("2016", "R"),
    }
    path_1980 = raw_dir / "pres_primary_avgs_1980-2016.csv"
    path_2024 = raw_dir / "presidential_primary_averages_2024.csv"
    if not path_1980.exists() or not path_2024.exists():
        raise RuntimeError(
            "Historical 538 CSVs missing under raw/. "
            "Re-run with --fetch-historical to download them."
        )

    with path_1980.open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if row["state"] != "National" or row["race"] not in wanted_538:
                continue
            cycle, party = wanted_538[row["race"]]
            rows.append(
                {
                    "cycle": cycle,
                    "party": party,
                    "candidate": short_candidate_name(row["candidate_name"]),
                    "pollster": "538_avg",
                    "date": row["modeldate"],
                    "pct": row["pct_estimate"],
                }
            )

    with path_2024.open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if row["state"] != "National":
                continue
            if not (
                (row["cycle"] == "2020" and row["party"] == "DEM")
                or (row["cycle"] == "2024" and row["party"] == "REP")
            ):
                continue
            rows.append(
                {
                    "cycle": row["cycle"],
                    "party": "D" if row["party"] == "DEM" else "R",
                    "candidate": short_candidate_name(row["candidate"]),
                    "pollster": "538_avg",
                    "date": row["date"],
                    "pct": row["pct_estimate"],
                }
            )

    return sorted(rows, key=lambda r: (r["cycle"], r["party"], r["date"], r["candidate"]))


# ---------------------------------------------------------------------------
# Writers
# ---------------------------------------------------------------------------


def write_polls(path: Path, rows: list[dict[str, str] | PollRow], include_header_comment: bool) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        if include_header_comment:
            f.write(
                "# ------------------------------------------------------------------\n"
                "# Primary polling data.\n"
                "# Columns: cycle, party (D/R), candidate, pollster, date (YYYY-MM-DD), pct\n"
                "# Lines starting with '#' are comments and are ignored.\n"
                "#\n"
                "# 2028 rows are refreshed from Wikipedia nationwide primary polling\n"
                "# tables by scripts/update_polls.py. Historical rows come from\n"
                "# FiveThirtyEight open data (National averages).\n"
                f"# Last refreshed: {dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')}\n"
                "# ------------------------------------------------------------------\n\n"
            )
        writer = csv.DictWriter(f, fieldnames=POLL_FIELDS, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            if isinstance(row, PollRow):
                writer.writerow(row.__dict__)
            else:
                writer.writerow(row)


def write_sources(path: Path, rows: list[SourceRow]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=SOURCE_FIELDS, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow(row.__dict__)


def refresh_embedded_csv(index_path: Path, csv_text: str) -> None:
    text = index_path.read_text(encoding="utf-8")
    escaped = csv_text.replace("\\", "\\\\").replace("`", "\\`").replace("${", "\\${")
    pattern = re.compile(
        r"(// ---------------- Default data \(embedded copy of polls\.csv\) ----------------\n"
        r"const DEFAULT_CSV = `)(.*?)(`;)",
        flags=re.S,
    )
    new_text, count = pattern.subn(rf"\1{escaped}\3", text, count=1)
    if count != 1:
        raise RuntimeError("Could not replace DEFAULT_CSV in index.html")
    index_path.write_text(new_text, encoding="utf-8")


def summarize(polls: list[PollRow], sources: list[SourceRow]) -> None:
    if not sources:
        print("No 2028 sources found.")
        return
    by_party: dict[str, list[SourceRow]] = {"D": [], "R": []}
    for s in sources:
        by_party.setdefault(s.party, []).append(s)
    for party in ("D", "R"):
        ss = by_party.get(party, [])
        if not ss:
            print(f"  {party}: no sources")
            continue
        dates = [s.date for s in ss]
        print(
            f"  {party}: {len(ss)} polls, "
            f"{sum(1 for p in polls if p.party == party)} rows, "
            f"date range {min(dates)} → {max(dates)}"
        )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--no-fetch",
        action="store_true",
        help="parse checked-in raw wiki files (no network for Wikipedia)",
    )
    parser.add_argument(
        "--fetch-historical",
        action="store_true",
        help="re-download FiveThirtyEight historical average CSVs into raw/",
    )
    parser.add_argument(
        "--force-historical",
        action="store_true",
        help="with --fetch-historical, overwrite existing historical CSVs",
    )
    parser.add_argument(
        "--update-html",
        action="store_true",
        help="refresh embedded DEFAULT_CSV inside index.html",
    )
    parser.add_argument(
        "--historical-only",
        action="store_true",
        help="skip 2028 Wikipedia scrape; rebuild polls.csv from existing raw/polls_2028.csv + historical",
    )
    args = parser.parse_args()

    raw_dir = RAW_DIR
    raw_dir.mkdir(parents=True, exist_ok=True)

    if args.fetch_historical or args.force_historical:
        for msg in fetch_historical_csvs(raw_dir, force=args.force_historical or args.fetch_historical):
            print(msg)

    if args.historical_only:
        raw_polls_path = raw_dir / "polls_2028.csv"
        if not raw_polls_path.exists():
            raise SystemExit("raw/polls_2028.csv missing; run a full scrape first")
        all_polls: list[PollRow] = []
        with raw_polls_path.open(newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                all_polls.append(PollRow(**{k: row[k] for k in POLL_FIELDS}))
        all_sources: list[SourceRow] = []
        sources_path = raw_dir / "poll_sources_2028.csv"
        if sources_path.exists():
            with sources_path.open(newline="", encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    all_sources.append(SourceRow(**{k: row[k] for k in SOURCE_FIELDS}))
        print(f"Loaded {len(all_polls)} existing 2028 rows from {raw_polls_path.name}")
    else:
        all_polls, all_sources = load_2028_from_wikipedia(raw_dir, no_fetch=args.no_fetch)
        write_polls(raw_dir / "polls_2028.csv", all_polls, include_header_comment=False)
        write_sources(raw_dir / "poll_sources_2028.csv", all_sources)

    historical_rows = build_historical_rows(raw_dir)
    polls_path = ROOT / "polls.csv"
    write_polls(polls_path, [*historical_rows, *all_polls], include_header_comment=True)

    if args.update_html:
        refresh_embedded_csv(ROOT / "index.html", polls_path.read_text(encoding="utf-8"))

    print()
    print(f"Refreshed {len(all_polls)} 2028 poll rows from {len(all_sources)} source polls.")
    summarize(all_polls, all_sources)
    print(f"Historical average rows: {len(historical_rows)}")
    print(f"Wrote {polls_path.relative_to(ROOT)} ({polls_path.stat().st_size:,} bytes)")
    if not args.historical_only:
        print("Wrote raw/polls_2028.csv, raw/poll_sources_2028.csv, raw/wiki_2028_{D,R}_nationwide.wiki")
    if args.update_html:
        print("Updated embedded DEFAULT_CSV in index.html.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        sys.exit(130)
    except Exception as exc:  # noqa: BLE001 — top-level CLI error surface
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)
