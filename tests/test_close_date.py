"""Close dates: the parser, the finder that stores them, and the soonest-first report.

Run: python3 -m unittest tests/test_close_date.py -v
"""

import json
import subprocess
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "tools"))
import close_date  # noqa: E402
import finder  # noqa: E402

MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
          "October", "November", "December"]


def ahead(days):
    return date.today() + timedelta(days=days)


def spoken(d):
    """March 3, 2027. Written by hand: %B depends on the locale."""
    return f"{MONTHS[d.month - 1]} {d.day}, {d.year}"


class Parse(unittest.TestCase):
    def test_firm_and_floor_dates_keep_their_kind(self):
        for text, kind in (("Applications close March 3, 2027.", "firm"),
                           ("Apply by 3rd March 2027", "firm"),
                           ("Closing date: Wednesday, Mar 3, 2027", "firm"),
                           ("Application deadline is 2027-03-03", "firm"),
                           ("This role is open at least until March 3, 2027.", "floor"),
                           ("Applications will be accepted until at least March 3, 2027", "floor"),
                           ("The posting will close no earlier than\nMarch 3, 2027", "floor")):
            self.assertEqual(close_date.parse(text), ("2027-03-03", kind), text)

    def test_the_phrase_close_date(self):
        for text in ("Anticipated Position Close Date: January 4, 2027", "Position Close Date: 2027-01-04"):
            self.assertEqual(close_date.parse(text), ("2027-01-04", "firm"), text)

    def test_nothing_is_guessed(self):
        for text in ("", "Position Close Date: 01/04/27","Open until the position is filled.", "Apply by 03/04/2027.",
                     "Applications close March 3.", "Apply by February 30, 2027.",
                     "Founded on March 3, 2017, we ship routers.", "at least 5 years of experience"):
            self.assertIsNone(close_date.parse(text), text)

    def test_a_firm_date_wins_and_the_earliest_one(self):
        text = ("Open at least until January 5, 2027. Applications close April 1, 2027. "
                "Apply by March 3, 2027.")
        self.assertEqual(close_date.parse(text), ("2027-03-03", "firm"))

    def test_command_line_reads_a_text_file(self):
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "posting.txt"
            f.write_text("Open at least until March 3, 2027.", encoding="utf-8")
            r = subprocess.run([sys.executable, str(REPO / "tools/close_date.py"), str(f)],
                               capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "at least until 2027-03-03"))


class Finder(unittest.TestCase):
    def test_the_date_is_read_past_the_stored_text_and_hidden_text_is_ignored(self):
        body = (f"<div style=\"display:none\">Apply by {spoken(ahead(1))}</div>About the role: "
                + "build things. " * 2000 + f"Applications close {spoken(ahead(30))}.")
        p = finder.normalize("greenhouse", "acme", "Acme", {"id": 1, "title": "Engineer", "content": body})
        self.assertNotIn("Applications close", p["text"])
        self.assertEqual((p["close_date"], p["close_kind"]), (str(ahead(30)), "firm"))


class Report(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name) / "workspace" / "sample"
        (self.ws / "data").mkdir(parents=True)

    def pack(self, slug, **state):
        d = self.ws / "jobs" / slug
        d.mkdir(parents=True)
        body = "".join(f"{k}: {v}\n" for k, v in {"status": "queued", **state}.items())
        (d / "application-log.md").write_text(f"# Application Log: Acme, Engineer\n\n```ascend-state\n{body}```\n",
                                              encoding="utf-8")
        return d / "application-log.md"

    def report(self):
        r = subprocess.run([sys.executable, str(REPO / "tools/pipeline.py"), "closes", str(self.ws)],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def line(self, out, slug):
        return next(x for x in out.splitlines() if slug in x)

    def test_soonest_first_with_the_kind_of_each_date(self):
        self.pack("01-later", closes_on=ahead(20), closes_kind="firm")
        self.pack("02-sooner", closes_on=ahead(5), closes_kind="floor")
        out = self.report()
        self.assertLess(out.index("02-sooner"), out.index("01-later"))
        self.assertIn(f"at least until {ahead(5)}", self.line(out, "02-sooner"))
        self.assertIn(f"closes {ahead(20)}", self.line(out, "01-later"))

    def test_no_readable_date_is_listed_as_unknown(self):
        self.pack("01-nothing")
        self.pack("02-garbled", closes_on="soon")
        out = self.report()
        for slug in ("01-nothing", "02-garbled"):
            self.assertIn("date unknown", self.line(out, slug))

    def test_a_passed_date_is_listed_and_changes_no_status(self):
        firm = self.pack("01-firm", closes_on=ahead(-3), closes_kind="firm")
        floor = self.pack("02-floor", closes_on=ahead(-3), closes_kind="floor")
        before = firm.read_text(), floor.read_text()
        out = self.report()
        self.assertIn("Past their date", out)
        self.assertIn("[queued]", self.line(out, "01-firm"))
        self.assertIn("may still be open", self.line(out, "02-floor"))
        self.assertEqual((firm.read_text(), floor.read_text()), before)
        self.assertFalse((self.ws / "data" / "status-log.tsv").exists())

    def test_closed_packs_are_left_out(self):
        self.pack("01-no", status="rejected")
        self.pack("02-turned-down")
        (self.ws / "data" / "queue.json").write_text(
            json.dumps({"jobs": [{"nn": "02", "state": "rejected"}]}), encoding="utf-8")
        self.assertIn("no open packs", self.report())

    def test_the_date_comes_from_the_queued_posting(self):
        self.pack("01-found")          # read by the finder
        self.pack("02-older")          # stored before the finder read close dates
        data = self.ws / "data"
        (data / "queue.json").write_text(json.dumps({"jobs": [
            {"nn": "01", "posting_id": "web:a"}, {"nn": "02", "posting_id": "web:b"}]}), encoding="utf-8")
        (data / "postings-state.json").write_text(json.dumps(
            {"web:a": {"close_date": str(ahead(9)), "close_kind": "firm"}, "web:b": {}}), encoding="utf-8")
        (data / "postings.jsonl").write_text(
            json.dumps({"id": "web:b", "text": f"Apply by {spoken(ahead(4))}."}) + "\n", encoding="utf-8")
        out = self.report()
        self.assertIn(f"closes {ahead(9)}", self.line(out, "01-found"))
        self.assertIn(f"closes {ahead(4)}", self.line(out, "02-older"))


if __name__ == "__main__":
    unittest.main()
