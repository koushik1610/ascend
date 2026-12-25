"""Stale packs: which open packs a changed master entry reaches. Every name and bullet is invented.

Run: python3 -m unittest tests/test_stale_packs.py -v
"""

import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

E1 = "Built a bakery order tracker in Python that cut missed orders from 9 a week to 2."
E2 = "Set up nightly backups for the shop's sales database and tested a restore each month."
E3 = "Wrote the runbook the weekend staff follow when the card reader drops offline."

MASTER = f"""# MASTER RESUME, Sam Example

## §3 METRICS BANK
| # | Metric | Value |
|---|---|---|
| M1 | Missed orders a week | 9 to 2 |

## §5 EXPERIENCE

#### E1, Order tracker
- **(a) Standard:** Built a bakery order tracker in Python that cut missed orders from 9 a week
  to 2 (M1).
- **(b) Expanded:** Interviewed the counter staff, then built the tracker.
- **Variants:** "Owned the bakery's order tracker."
- **(c) Tags:** [python]

#### E2, Backups
- **(a) Standard:** {E2}

#### E3, Runbook
- **(a) Standard:** {E3}

## §6 PROJECTS
### P1, Till importer
- **One-liner:** A script that loads till exports into one sheet.
"""


def resume(ids, bullets, extra=""):
    return (f"<!--\nDELTA LOG, selection record\n- Date: {date.today().isoformat()}\n"
            f"- Master entries selected, in order: {ids}\n{extra}-->\n\n# Sam Example\n\n## Experience\n"
            + "".join(f"- {b}\n" for b in bullets))


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name) / "workspace" / "sam"
        self.ws.mkdir(parents=True)
        self.master(MASTER)
        self.pack("01-acme-bakery", resume("E1 → E2", [f"{E1} *(E1)*", f"{E2} *(E2)*"]))
        self.pack("02-acme-cafe", resume("E2, E3", [f"{E2} *(E2)*", f"{E3} *(E3)*"]))
        self.pack("03-acme-deli", resume("E1", [f"{E1} *(E1)*"]))

    def master(self, text):
        (self.ws / "master-resume.md").write_text(text, encoding="utf-8")

    def pack(self, slug, text, status="queued"):
        job = self.ws / "jobs" / slug
        job.mkdir(parents=True, exist_ok=True)
        if text is not None:
            (job / "resume.md").write_text(text, encoding="utf-8")
        (job / "application-log.md").write_text(f"```ascend-state\nstatus: {status}\n```\n", encoding="utf-8")

    def run_tool(self, *args):
        return subprocess.run([sys.executable, str(REPO / "tools/stale_packs.py"), *(args or [str(self.ws)])],
                              capture_output=True, text=True)

    def report(self):
        """{section: {slug: rest of the line}}"""
        r = self.run_tool()
        self.assertEqual(r.returncode, 0, r.stderr)
        out, head = {}, None
        for line in r.stdout.splitlines()[:-1]:        # the last line is the count
            if line.startswith("  "):
                slug, _, rest = line.strip().partition("  ")
                out[head][slug] = rest.strip()
            else:
                head = line.split(" (")[0]
                out[head] = {}
        return out


class Report(Base):
    def test_unchanged_master_lists_none(self):
        r = self.run_tool()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "No stale packs. 3 of 3 open pack(s) compared, 0 could not be fully checked.")

    def test_one_changed_bullet_lists_exactly_the_citing_packs(self):
        self.master(MASTER.replace("9 a week\n  to 2", "9 a week\n  to 1"))
        self.assertEqual(self.report(), {"Stale": {"01-acme-bakery": "differs: E1", "03-acme-deli": "differs: E1"}})

    def test_removed_entry_is_gone(self):
        self.master(MASTER.replace("#### E3, Runbook", "#### E9, Runbook"))
        self.assertEqual(self.report(), {"Stale": {"02-acme-cafe": "gone: E3"}})

    def test_a_change_to_wording_the_pack_did_not_use_is_not_stale(self):
        self.master(MASTER.replace("Interviewed the counter staff", "Shadowed the counter staff"))
        self.assertIn("No stale packs", self.run_tool().stdout)

    def test_variant_wording_and_public_value_are_current_text(self):
        self.master(MASTER.replace(E2, 'Restored [INTERNAL: 41 → PUBLIC: "40+"] tills.'))
        for job in ("01-acme-bakery", "02-acme-cafe"):
            (self.ws / "jobs" / job / "resume.md").unlink()
        self.pack("01-acme-bakery", resume("E2", ["Restored 40+ tills. *(E2)*"]))
        self.pack("02-acme-cafe", resume("E1", ["Owned the bakery's order tracker. *(E1)*"]))
        self.assertIn("No stale packs", self.run_tool().stdout)

    def test_omitted_ids_are_not_selected(self):
        self.pack("03-acme-deli", resume("E1", [f"{E1} *(E1)*"], "- Projects: P1/E3 omitted to fit one page\n"))
        self.master(MASTER.replace(E3, "Rewritten runbook.").replace("one sheet", "two sheets"))
        self.assertEqual(self.report(), {"Stale": {"02-acme-cafe": "differs: E3"}})

    def test_untagged_exact_bullet_is_fresh_and_untagged_mismatch_cannot_tell(self):
        self.pack("03-acme-deli", resume("E1", [E1]))
        self.assertIn("No stale packs", self.run_tool().stdout)
        self.master(MASTER.replace("9 a week\n  to 2", "9 a week\n  to 1"))
        self.assertEqual(self.report()["Cannot tell"], {"03-acme-deli": "E1"})

    def test_cannot_tell_is_never_fresh(self):
        self.pack("04-merged", resume("E2, E3", ["Backups and a runbook. *(E2, E3)*"]))
        self.pack("05-no-resume", None)
        self.pack("06-no-log", "# Sam Example\n- A bullet.\n")
        got = self.report()["Cannot tell"]
        self.assertEqual(got, {"04-merged": "E2, E3", "05-no-resume": "no resume.md",
                               "06-no-log": "no master entry IDs in a DELTA LOG"})

    def last_line(self):
        return self.run_tool().stdout.strip().splitlines()[-1]

    def test_all_cannot_tell_does_not_read_as_clean(self):
        for slug in ("01-acme-bakery", "02-acme-cafe", "03-acme-deli"):
            self.pack(slug, "# Sam Example\n- A bullet with no record of what it came from.\n")
        self.assertEqual(self.last_line(),
                         "Not a clean result: 0 of 3 open pack(s) compared, 3 could not be fully checked.")
        self.assertNotIn("No stale", self.run_tool().stdout)

    def test_the_last_line_counts_unchecked_packs_beside_stale_ones(self):
        self.pack("04-no-resume", None)
        self.master(MASTER.replace("9 a week\n  to 2", "9 a week\n  to 1"))
        self.assertEqual(self.last_line(),
                         "Not a clean result: 3 of 4 open pack(s) compared, 1 could not be fully checked.")

    def test_closed_packs_are_left_out(self):
        self.pack("01-acme-bakery", resume("E1", [f"{E1} *(E1)*"]), status="rejected")
        self.pack("03-acme-deli", resume("E1", [f"{E1} *(E1)*"]), status="move-on")
        self.master(MASTER.replace("9 a week\n  to 2", "9 a week\n  to 1"))
        self.assertIn("No stale packs. 1 of 1 open pack(s) compared, 0 could not be fully checked.", self.run_tool().stdout)

    def test_the_tool_changes_no_file(self):
        self.master(MASTER.replace("9 a week\n  to 2", "9 a week\n  to 1"))

        def snapshot():
            return {str(p.relative_to(self.ws)): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                    for p in self.ws.rglob("*")}

        before = snapshot()
        self.assertIn("differs: E1", self.run_tool().stdout)
        self.assertEqual(snapshot(), before)

    def test_usage_errors(self):
        self.assertEqual(self.run_tool(str(self.ws / "nowhere")).returncode, 2)
        (self.ws / "master-resume.md").unlink()
        r = self.run_tool()
        self.assertEqual(r.returncode, 2)
        self.assertIn("master-resume.md", r.stderr)


if __name__ == "__main__":
    unittest.main()
