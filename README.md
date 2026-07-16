# Primary Poll Comparator

Interactive tool for comparing 2028 Democratic and Republican presidential primary
polling averages to every contested primary since 1980, aligned by **days until
the general election**.

## Quick start

Double-click `index.html` — it opens in your default browser with the embedded dataset.

Or serve the directory so `polls.csv` is reloaded live:

```sh
cd primary-poll-compare
python3 -m http.server 8000
# then open http://localhost:8000
```

Override the "today" date (affects the default snapshot position only):

```
http://localhost:8000/?today=2027-06-15
```

## Controls

- **Baseline cycle** — 2028 D or 2028 R. Drawn solid; dashed lines are historical.
- **Compare against** — check any historical cycles (1980 D/R, 1984 D, 1988 D/R,
  1992 D, 1996 R, 2000 D/R, 2004 D, 2008 D/R, 2012 R, 2016 D/R, 2020 D, 2024 D/R).
- **Candidates shown per cycle** — top N by current polling average in that cycle.
- **Averaging window** — trailing window (days) for the rolling mean. Defaults to 30.
- **Snapshot: days until election** — scrub this to any point in the cycle. The
  vertical marker, chart hover, and snapshot table below all align on this value,
  letting you compare every cycle at the **same days-to-election** number.

## How the averaging works

For each candidate in each cycle:

1. Compute `days_to_election` for every poll (integer, ≥ 0).
2. For each day `D` from the earliest poll through election day:
   - Take all polls with date in `[asof(D) - window, asof(D)]`.
   - Average their `pct` values with equal weight.
   - If the window is empty, **carry forward** the previous day's average.
   - If there are no prior polls, leave it undefined.
3. The tool renders and snapshots these per-day smoothed values.

"Same point in time" comparison uses the `days_to_election` axis, so today's 938-days-out
snapshot for 2028 is compared against 938-days-out for every other cycle — i.e., the
corresponding calendar date in that cycle's run-up.

## Data format (`polls.csv`)

```
cycle,party,candidate,pollster,date,pct
2024,R,Trump,Marist,2024-01-15,64
```

- `cycle` — election year (2000, 2004, …, 2028).
- `party` — `D` or `R`.
- `candidate` — free-form name; must match across rows for the same person.
- `pollster` — free-form; used only for tooltip text.
- `date` — ISO date `YYYY-MM-DD`.
- `pct` — number (0–100).
- Lines starting with `#` and blank lines are ignored.

Replace or extend `polls.csv` with real data, then click **Load CSV…** in the
sidebar (or reload the page if serving via HTTP).

## Daily poll updates

The repo includes a scraper that pulls **current** 2028 primary polls from the
internet and can re-download **historical** FiveThirtyEight averages:

```sh
# Live refresh of 2028 D/R nationwide polls + rebuild polls.csv + embed in HTML
python3 scripts/update_polls.py --update-html

# Also re-download historical 538 CSVs from GitHub, then rebuild everything
python3 scripts/update_polls.py --fetch-historical --update-html

# Offline: parse the checked-in raw wiki dumps only (no network)
python3 scripts/update_polls.py --no-fetch --update-html
```

No third-party Python packages are required (stdlib only).

### What the scraper does

**Current (2028 D/R)** — merged from two independent sources, deduplicated:

1. **Wikipedia** — fetches the dedicated pages
   *Nationwide opinion polling for the 2028 Democratic/Republican Party
   presidential primaries* (with a fallback to the older nested layout on the
   main *2028 United States presidential election* article) and parses **all**
   individual-poll wikitables (year sections 2024 / 2025 / 2026+).
2. **VoteHub** — fetches `api.votehub.com/polls?poll_type=presidential-primary`
   (subjects *2028 Democratic* / *2028 Republican*, national polls with full
   candidate names and decimal precision).
3. Deduplicates across sources: two polls are the same survey when they share a
   party, their first-day-administered dates are within 3 days, and one
   normalized pollster name contains the other. Wikipedia wins ties; VoteHub
   contributes only polls Wikipedia doesn't list.
4. Normalizes candidate names (surnames, alias table for variants/typos),
   dates, and percentages into the six-column schema.
5. Writes:
   - `raw/polls_2028.csv` — normalized, merged 2028 rows
   - `raw/poll_sources_2028.csv` — pollster + source URL + provider per survey
   - `raw/wiki_2028_{D,R}_nationwide.wiki`, `raw/votehub_2028.json` — cached
     responses for offline re-runs
6. Rebuilds `polls.csv` by combining historical averages + fresh 2028 rows.
7. With `--update-html`, refreshes the embedded `DEFAULT_CSV` in `index.html`.

Each source degrades gracefully: if a fetch fails, the cached copy in `raw/`
is parsed instead; a source with neither is skipped with a warning. The run
only fails if *no* 2028 source yields any polls.

Sources evaluated but not used: **RealClearPolling** (Cloudflare-blocked for
non-browser clients, so unusable from GitHub Actions), **270toWin** (poll data
rendered client-side only), **FiveThirtyEight 2028** (shut down March 2025;
`projects.fivethirtyeight.com` archives now redirect to abcnews.com).

**Historical (1980–2024)** — FiveThirtyEight open data on GitHub:

- `--fetch-historical` downloads (or overwrites with `--force-historical`):
  - `raw/pres_primary_avgs_1980-2016.csv`
  - `raw/presidential_primary_averages_2024.csv`
- Every contested **National** race in those files is kept
  (1980 D/R, 1984 D, 1988 D/R, 1992 D, 1996 R, 2000 D/R, 2004 D, 2008 D/R,
  2012 R, 2016 D/R, 2020 D, 2024 D/R).

GitHub Actions runs `python scripts/update_polls.py --update-html` every day at
11:17 UTC via `.github/workflows/update-polls.yml`, then commits any changed
data files. Trigger it manually from the Actions tab with **Run workflow**.

## Data sources

The shipped `polls.csv` has ~29,500 real data rows:

| Cycle                          | Source                                                                                | Type                |
|--------------------------------|----------------------------------------------------------------------------------------|---------------------|
| 1980 D/R, 1984 D, 1988 D/R     | FiveThirtyEight, `pres_primary_avgs_1980-2016.csv` (National rows)                    | Daily smoothed avg  |
| 1992 D, 1996 R                 | same as above                                                                         | Daily smoothed avg  |
| 2000 D/R, 2004 D, 2008 D/R     | same as above                                                                         | Daily smoothed avg  |
| 2012 R, 2016 D/R               | same as above                                                                         | Daily smoothed avg  |
| 2020 D, 2024 D/R               | FiveThirtyEight, `polls/2024-averages/presidential_primary_averages_2024.csv`         | Daily smoothed avg  |
| 2028 D/R                       | Wikipedia nationwide primary polling pages + VoteHub polls API (merged, deduplicated) | Individual polls    |

Sources:
- `github.com/fivethirtyeight/data` (polls/ directory)
- `en.wikipedia.org/wiki/Nationwide_opinion_polling_for_the_2028_Democratic_Party_presidential_primaries`
- `en.wikipedia.org/wiki/Nationwide_opinion_polling_for_the_2028_Republican_Party_presidential_primaries`
- `api.votehub.com/polls?poll_type=presidential-primary`

### Notes on the data

- **538 rows** are already daily-smoothed polling averages (one row per candidate
  per day). The tool's 30-day trailing average re-smooths them slightly. Set the
  averaging window to **1** to see the raw 538 average for historical cycles.
- **2028 rows** are individual polls (pollster = firm name). The 30-day window is
  appropriate for these. The scraper covers every year-section table on the
  nationwide wiki pages (currently 2024–present) plus VoteHub-only polls.
- Historical cycles stay single-source (538 averages only) on purpose: mixing
  sparse individual polls into a cycle built from one-row-per-day averages
  would skew the tool's equal-weight window averaging.
- `raw/poll_sources_2028.csv` records the poll source URLs and provider
  (`wikipedia` / `votehub`) found during the latest scraper run.
- Some 2012 R and 2016 R candidates are missing from 538 very early in the cycle;
  that's genuine absence of tracked polling, not a tool bug.
- 1984 R, 1992 R, 2012 D, and 2020 R are omitted (uncontested incumbent
  renominations — FiveThirtyEight didn't track national averages for them).
  2024 D (Biden vs. Phillips/Williamson) is included since 538 tracked it.
- To regenerate from scratch: `python3 scripts/update_polls.py --fetch-historical --update-html`.
  Or click **Load CSV…** in the sidebar and point at your own file.

## Election dates

| Cycle | Date          |
|-------|---------------|
| 1980  | 1980-11-04    |
| 1984  | 1984-11-06    |
| 1988  | 1988-11-08    |
| 1992  | 1992-11-03    |
| 1996  | 1996-11-05    |
| 2000  | 2000-11-07    |
| 2004  | 2004-11-02    |
| 2008  | 2008-11-04    |
| 2012  | 2012-11-06    |
| 2016  | 2016-11-08    |
| 2020  | 2020-11-03    |
| 2024  | 2024-11-05    |
| 2028  | 2028-11-07    |

(1984 R, 1992 R, 2012 D, and 2020 R are excluded — uncontested incumbent
renominations with no tracked national primary averages.)

## Files

- `index.html` — the app. Single file, embedded data. Chart.js loaded from CDN.
- `polls.csv` — source-of-truth data (historical averages + 2028 individual polls).
- `scripts/update_polls.py` — internet scraper for current + historical polling; rebuilds site data.
- `raw/` — cached wiki dumps, VoteHub JSON, 2028 extract CSVs, and FiveThirtyEight historical source files.
- `.github/workflows/update-polls.yml` — scheduled GitHub Actions refresh.
- `README.md` — this file.
