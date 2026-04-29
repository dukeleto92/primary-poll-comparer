#!/usr/bin/env python3
"""Refresh 2028 primary polls from Wikipedia and rebuild site data files."""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import html
import json
import re
import sys
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
POLL_FIELDS = ["cycle", "party", "candidate", "pollster", "date", "pct"]
SOURCE_FIELDS = ["party", "pollster", "date", "source_url", "source_label"]
WIKI_API = "https://en.wikipedia.org/w/api.php"
WIKI_PAGES = {
    "D": ("2028 United States presidential election", "Democratic primary"),
    "R": ("2028 United States presidential election", "Republican primary"),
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
        }
    )
    req = urllib.request.Request(
        f"{WIKI_API}?{params}",
        headers={"User-Agent": "primary-poll-compare/1.0 (daily data refresh)"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    pages = payload.get("query", {}).get("pages", [])
    if not pages or pages[0].get("missing"):
        raise RuntimeError(f"Wikipedia page not found: {title}")
    return pages[0]["revisions"][0]["slots"]["main"]["content"]


def strip_refs(text: str) -> str:
    text = re.sub(r"<ref\b[^/>]*/>", "", text, flags=re.I)
    text = re.sub(r"<ref\b[^>]*>.*?</ref>", "", text, flags=re.I | re.S)
    return text


def strip_templates(text: str) -> str:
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


def find_poll_table(wikitext: str) -> str:
    tables = re.findall(r"\{\|[^{}]*?wikitable.*?\n\|\}", wikitext, flags=re.I | re.S)
    if not tables:
        tables = re.findall(r"\{\|.*?\n\|\}", wikitext, flags=re.S)
    for table in tables:
        cleaned = clean_cell(table).lower()
        if "poll source" in cleaned and "date" in cleaned and "undecided" in cleaned:
            return table
    raise RuntimeError("Could not find a nationwide polling wikitable")


def extract_heading_section(wikitext: str, heading: str) -> str:
    pattern = re.compile(rf"^(=+)\s*{re.escape(heading)}\s*\1\s*$", flags=re.M)
    match = pattern.search(wikitext)
    if not match:
        raise RuntimeError(f"Could not find section: {heading}")
    level = len(match.group(1))
    next_match = re.search(rf"^={{1,{level}}}[^=].*?={{1,{level}}}\s*$", wikitext[match.end() :], flags=re.M)
    end = match.end() + next_match.start() if next_match else len(wikitext)
    return wikitext[match.start() : end]


def parse_date(date_text: str, fallback_year: int = 2026) -> str | None:
    text = clean_cell(date_text)
    text = re.sub(r"\([^)]*\)", "", text).strip()
    text = text.replace("–", "-").replace("—", "-")
    year_match = re.search(r"\b(20\d{2})\b", text)
    year = int(year_match.group(1)) if year_match else fallback_year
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
    # Use the first day administered, matching the existing dataset convention.
    day = int(days[0])
    month = dt.datetime.strptime(month_name, "%B").month
    try:
        return dt.date(year, month, day).isoformat()
    except ValueError:
        return None


def parse_pct(cell: str) -> str | None:
    text = clean_cell(cell)
    if not text or text in {"-", "—", "–", "N/A"}:
        return None
    if "*" in text and not re.search(r"\d", text):
        return "0.0"
    match = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*%", text)
    if not match:
        return None
    return f"{float(match.group(1)):.1f}"


def normalize_candidate(header: str) -> str | None:
    name = clean_cell(header)
    if not name:
        return None
    lowered = name.lower()
    if lowered in {"other", "undecided", "sample size", "poll source", "date(s) administered"}:
        return None
    replacements = {
        "Cory Booker": "Booker",
        "Pete Buttigieg": "Buttigieg",
        "Kamala Harris": "Harris",
        "Gavin Newsom": "Newsom",
        "Alexandria Ocasio-Cortez": "Ocasio-Cortez",
        "JB Pritzker": "Pritzker",
        "J. B. Pritzker": "Pritzker",
        "Josh Shapiro": "Shapiro",
        "Tim Walz": "Walz",
        "Ted Cruz": "Cruz",
        "Ron DeSantis": "DeSantis",
        "Nikki Haley": "Haley",
        "Robert F. Kennedy Jr.": "Kennedy Jr.",
        "Vivek Ramaswamy": "Ramaswamy",
        "Marco Rubio": "Rubio",
        "Donald Trump": "Trump",
        "Donald Trump Jr.": "Trump Jr.",
        "JD Vance": "Vance",
        "J. D. Vance": "Vance",
    }
    return replacements.get(name, name)


def parse_party_table(party: str, wikitext: str) -> tuple[list[PollRow], list[SourceRow]]:
    table = find_poll_table(wikitext)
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
        raise RuntimeError(f"No table header found for party {party}")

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
        date = parse_date(cells[1])
        if not pollster or not date:
            continue
        sources.append(SourceRow(party, pollster, date, source_url, source_label or pollster))
        for idx, candidate in candidate_cols:
            if idx >= len(cells):
                continue
            pct = parse_pct(cells[idx])
            if pct is None:
                continue
            polls.append(PollRow("2028", party, candidate, pollster, date, pct))

    polls = sorted(set(polls), key=lambda p: (p.party, p.date, p.pollster, p.candidate), reverse=True)
    sources = sorted(set(sources), key=lambda s: (s.party, s.date, s.pollster), reverse=True)
    return polls, sources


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
    with (raw_dir / "pres_primary_avgs_1980-2016.csv").open(newline="", encoding="utf-8") as f:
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

    with (raw_dir / "presidential_primary_averages_2024.csv").open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if row["state"] != "National":
                continue
            if not ((row["cycle"] == "2020" and row["party"] == "DEM") or (row["cycle"] == "2024" and row["party"] == "REP")):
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


def write_polls(path: Path, rows: list[dict[str, str] | PollRow], include_header_comment: bool) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        if include_header_comment:
            f.write(
                "# ------------------------------------------------------------------\n"
                "# Primary polling data.\n"
                "# Columns: cycle, party (D/R), candidate, pollster, date (YYYY-MM-DD), pct\n"
                "# Lines starting with '#' are comments and are ignored.\n"
                "#\n"
                "# 2028 rows are refreshed from Wikipedia's nationwide primary polling\n"
                "# tables by scripts/update_polls.py. Historical rows are retained from\n"
                "# the shipped data files.\n"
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-fetch", action="store_true", help="parse checked-in raw wiki files")
    parser.add_argument("--update-html", action="store_true", help="refresh embedded DEFAULT_CSV")
    args = parser.parse_args()

    raw_dir = ROOT / "raw"
    all_polls: list[PollRow] = []
    all_sources: list[SourceRow] = []
    for party, (title, section) in WIKI_PAGES.items():
        if args.no_fetch:
            raw_path = raw_dir / f"wiki_2028_{party}_nationwide.wiki"
            wikitext = raw_path.read_text(encoding="utf-8")
        else:
            article = fetch_wikitext(title)
            wikitext = extract_heading_section(article, section)
            (raw_dir / f"wiki_2028_{party}_nationwide.wiki").write_text(wikitext, encoding="utf-8")
        polls, sources = parse_party_table(party, wikitext)
        all_polls.extend(polls)
        all_sources.extend(sources)

    all_polls = sorted(set(all_polls), key=lambda p: (p.party, p.date, p.pollster, p.candidate), reverse=True)
    all_sources = sorted(set(all_sources), key=lambda s: (s.party, s.date, s.pollster), reverse=True)

    raw_polls_path = raw_dir / "polls_2028.csv"
    polls_path = ROOT / "polls.csv"
    write_polls(raw_polls_path, all_polls, include_header_comment=False)
    historical_rows = build_historical_rows(raw_dir)
    write_polls(polls_path, [*historical_rows, *all_polls], include_header_comment=True)
    write_sources(raw_dir / "poll_sources_2028.csv", all_sources)
    if args.update_html:
        refresh_embedded_csv(ROOT / "index.html", polls_path.read_text(encoding="utf-8"))

    print(f"Refreshed {len(all_polls)} 2028 poll rows from {len(all_sources)} source polls.")
    print(f"Updated {raw_polls_path.relative_to(ROOT)}, raw/poll_sources_2028.csv, and {polls_path.relative_to(ROOT)}.")
    if args.update_html:
        print("Updated embedded DEFAULT_CSV in index.html.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
