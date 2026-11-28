"""Regression tests for the poll scraper. Run: python3 -m unittest discover tests"""

import datetime as dt
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import update_polls as u  # noqa: E402


TABLE = """== 2026 ==
{| class="wikitable"
|-
! Poll source
! Date(s) administered
! Sample size
! Gavin<br />Newsom
! Kamala<br />Harris
! Other
! Undecided
|-
|rowspan="2"|[https://example.com/emerson Emerson College]
|rowspan="2"|November 14–16, 2026
|rowspan="2"|499 (RV)
|8%{{efn|Open-ended survey question}}
|6%
|20%
|50%
|-
|14%{{efn|Closed-ended survey question}}
|16%
|10%
|10%
|-
|[[Morning Consult]]<ref>{{cite web|date=June 17, 2025|title=Newsom's Support
|url=https://example.com/mc|website=Morning Consult}}</ref>
|Dec 28, 2025 – Jan 3, 2026
|1,203 (LV)
|{{party shading/Democratic}} |'''34%'''
|7%
|5%
|4%
|-
|[[Some Poll]]
|March 3–5, 2099
|800 (A)
|20%
|20%
|5%
|5%
|}

== Head-to-head polling ==
{| class="wikitable"
|-
! Poll source !! Date(s) administered !! Newsom !! Harris
|-
| Ignored Poll || May 1–2, 2026 || 50% || 50%
|}
"""


class ParserTests(unittest.TestCase):
    def setUp(self):
        self.polls, self.rejected = u.parse_tables("2028-D", TABLE)
        self.by = {p.pollster: p for p in self.polls}

    def test_multiline_citation_does_not_split_row(self):
        mc = self.by["Morning Consult"]
        self.assertEqual(mc.results, {"Newsom": 34.0, "Harris": 7.0})
        self.assertEqual((mc.start, mc.end), ("2025-12-28", "2026-01-03"))
        self.assertEqual((mc.sample, mc.population), (1203, "LV"))
        self.assertEqual(mc.url, "https://example.com/mc")

    def test_prefers_closed_ended_version(self):
        em = self.by["Emerson College"]
        self.assertEqual(em.results, {"Newsom": 14.0, "Harris": 16.0})
        self.assertEqual(sum(p.pollster == "Emerson College" for p in self.polls), 1)

    def test_future_dates_rejected(self):
        self.assertNotIn("Some Poll", self.by)
        self.assertTrue(any("future" in r for r in self.rejected))

    def test_head_to_head_section_skipped(self):
        self.assertNotIn("Ignored Poll", self.by)


class DateTests(unittest.TestCase):
    def test_formats(self):
        cases = {
            "November 14–16, 2026": ("2026-11-14", "2026-11-16"),
            "Oct 30 – Nov 2, 2026": ("2026-10-30", "2026-11-02"),
            "Feb. 22–24, 2008": ("2008-02-22", "2008-02-24"),
            "Sept 3, 2025": ("2025-09-03", "2025-09-03"),
        }
        for text, want in cases.items():
            self.assertEqual(u.parse_dates(text, None), want, text)

    def test_fallback_year(self):
        self.assertEqual(u.parse_dates("May 1–3", 2025), ("2025-05-01", "2025-05-03"))


class AverageTests(unittest.TestCase):
    def poll(self, pollster, end, results, n=1000):
        return u.Poll("2028-D", pollster, end, end, n, "LV", "", "test", results)

    def test_one_vote_per_pollster(self):
        polls = [self.poll("Frequent", f"2026-11-{d:02d}", {"A": 50, "B": 10}) for d in range(1, 11)]
        polls.append(self.poll("Rare", "2026-11-01", {"A": 10, "B": 50}))
        election = dt.date(2028, 11, 7)
        avg = u.average_series(polls, election, dt.date(2026, 11, 10))
        d = (election - dt.date(2026, 11, 10)).days
        # Counting all ten "Frequent" polls would put A near 46; one vote per
        # pollster keeps it well below that.
        self.assertLess(avg["A"][d], 40)

    def test_candidate_needs_half_of_polls(self):
        polls = [self.poll(f"P{i}", "2026-11-10", {"A": 30, "B": 20}) for i in range(4)]
        polls.append(self.poll("P9", "2026-11-10", {"A": 30, "B": 20, "C": 40}))
        avg = u.average_series(polls, dt.date(2028, 11, 7), dt.date(2026, 11, 10))
        self.assertNotIn("C", avg)


if __name__ == "__main__":
    unittest.main()
