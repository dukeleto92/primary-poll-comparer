# 2028 Primary Polls

A one-page tracker for the 2028 Democratic and Republican presidential primaries.
It shows each party's national polling average, how it has moved, and how past
front-runners fared at the same distance from Election Day.

Open `index.html` directly, or serve the folder (e.g. GitHub Pages). It has no
build step and no dependencies.

## What's on the page

- **Where the race stands**: today's average for every candidate polling ≥ 2%,
  with the change over the last 30 days and the polls behind it.
- **Trend**: the top five candidates over the past year (or the whole cycle).
  "Compare with" overlays any past race, aligned by days to Election Day, so
  you can see what happened next in that race.
- **At this point in past races**: who led each contested primary since 2008 at
  this many days out, and whether they became the nominee. Races from 1980–2004
  join the table once 2028 is within about a year of the election, which is
  when their polling data begins.
- **Latest polls**: every poll, with dates, sample size, population and a link
  to the source.

## Keeping it current

`.github/workflows/update-polls.yml` runs every 3 hours (and on demand from the
Actions tab). It runs the tests, fetches new polls, rebuilds `data.js`, and
commits only when a poll was added or changed (plus one daily rebuild so the
average reaches today's date). An open page re-checks `data.js` every 10
minutes and redraws when it changes. The page shows when data was last refreshed,
and the status turns red if that was more than 48 hours ago.

The site is hosted on Vercel, which redeploys production on every push to `main`, including the scheduled data commits. Vercel Web Analytics is enabled through the script tag in `index.html`.

## Data and method

| Data | Source |
|---|---|
| 2028 polls | Wikipedia national polling tables for the [Democratic](https://en.wikipedia.org/wiki/Nationwide_opinion_polling_for_the_2028_Democratic_Party_presidential_primaries) and [Republican](https://en.wikipedia.org/wiki/Nationwide_opinion_polling_for_the_2028_Republican_Party_presidential_primaries) primaries, plus the [VoteHub](https://votehub.com/polls/) API for polls not yet on Wikipedia |
| Past polls, 2008–2024 | Archived Wikipedia national polling pages for every contested primary |
| Past averages, 1980–2024 | [FiveThirtyEight](https://github.com/fivethirtyeight/data/tree/master/polls) national primary averages |

**Average.** For each day it takes polls that finished fieldwork in the last 30
days (90 when fewer than three pollsters are active) and keeps only each
pollster's latest survey. Each poll is weighted by √sample size and by recency
(a 14-day half-life). A candidate is averaged only over polls that included them,
and shown only if at least half did. The daily figure is smoothed over 7 days.
Past races use the same method on archived polls until FiveThirtyEight's average
begins (about a year out), then FiveThirtyEight's average.

**Accuracy checks.** Built into every run:

- **Comparison with FiveThirtyEight:** where both averages exist (2008–2024), this method lands within 0.9–1.6 points of FiveThirtyEight's published averages. The figure is printed each run and shown on the page.
- **Poll validation:** polls dated in the future or after the election, field periods over 60 days, results summing over 115%, and wiki markup in pollster names are all rejected and logged.
- **Multi-version polls:** when a poll asked the question twice (open-ended and closed-ended), only the standard closed-ended list is kept.
- **Collapse guard:** a run fails, publishing nothing, if either party's 2028 poll count drops by more than 20% from the previous run. That usually means the source page changed layout.

## Files

- `index.html`: the app.
- `data.js`: the generated data the app loads (`window.POLL_DATA`).
- `data/polls.csv`: every individual poll result, all cycles.
- `data/fte_averages.csv`: compact FiveThirtyEight national averages.
- `scripts/update_polls.py`: fetches, validates, averages and writes the files above. Standard library only.
- `tests/`: parser and averaging tests (`python3 -m unittest discover tests`).

```bash
python3 scripts/update_polls.py                    # refresh 2028 polls
```

```bash
python3 scripts/update_polls.py --refresh-history  # also re-scrape the 2008–2024 pages
```

`?today=YYYY-MM-DD` in the page URL previews the page as of another date.
