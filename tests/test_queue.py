"""Ascend 2.0 M7: usage metering, the scored queue, run planning, and the served hub's write channel.

Run: python3 -m unittest tests/test_queue.py -v
"""

import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "tools"))
sys.path.insert(0, str(REPO / "tests"))
from test_pipeline import make_ws  # noqa: E402


def seed_candidates(ws):
    import _data as d
    dd = ws / "data"
    posts = [("greenhouse:a:1", "Acme", "Staff Security Engineer", 0.4, True),
             ("greenhouse:b:2", "Bravo", "Principal Security Engineer", 0.8, True),
             ("greenhouse:c:3", "Charlie", "Security Engineer II", 0.9, False),
             ("greenhouse:d:4", "Delta", "Staff Cloud Security Engineer", 0.6, True)]
    for pid, co, title, ov, ok in posts:
        d.append_jsonl(dd / "postings.jsonl", {"id": pid, "company": co, "title": title, "location": "Remote - US",
                                               "comp_min": None, "comp_max": None, "url": f"https://x.example/{pid}",
                                               "text": "word " * 1000})
        d.append_jsonl(dd / "candidates.jsonl", {"posting_id": pid, "passed": ok, "keyword_overlap": ov,
                                                 "reasons": [], "filters_hash": "h"})
    d.write_json_atomic(dd / "queue.json", {"jobs": [{"posting_id": "greenhouse:d:4", "company": "Delta",
                                                      "title": "Staff Cloud Security Engineer", "state": "matched", "fit": 70}]})


class RoleText(unittest.TestCase):
    def test_role_start_skips_company_boilerplate(self):
        import jobqueue
        t = ("Join us for the opportunity for growth. " * 5 + "As the Principal Platform Security Engineer at Upstart, "
             "you will define the strategy.")
        self.assertTrue(jobqueue.role_text(t).startswith("As the Principal"), jobqueue.role_text(t)[:40])
        self.assertTrue(jobqueue.role_text("Boilerplate. What you do Act as the DRI.").startswith("What you do"))

    def test_candidate_text_includes_requirements(self):
        import jobqueue
        t = "Responsibilities " + "build things. " * 300 + "Requirements: 8+ years of Go and Kubernetes."
        self.assertIn("8+ years of Go", jobqueue.budget_text(t))
        self.assertLessEqual(len(jobqueue.budget_text(t)), jobqueue.TEXT_BUDGET + 10)


class HardRuleGate(unittest.TestCase):
    """The check Phase 5 runs on one posting before it tailors anything. Every posting here is invented."""

    RULES = {"seniority": [r"\b(staff)\b"]}

    def setUp(self):
        import _data as d
        self.td = tempfile.TemporaryDirectory()
        self.ws = make_ws(self.td.name, [])
        d.write_json_atomic(self.ws / "data" / "sources.json", {"filters": self.RULES})

    def tearDown(self):
        self.td.cleanup()

    def posting(self, title, **kw):
        path = self.ws / "data" / "posting.json"
        path.write_text(json.dumps(dict({"company": "Acme", "title": title, "text": "Build things."}, **kw)),
                        encoding="utf-8")
        return str(path)

    def cli(self, *args):
        return subprocess.run([sys.executable, str(REPO / "tools/jobqueue.py"), "check", str(self.ws), *args],
                              capture_output=True, text=True)

    def jobs(self):
        import _data as d
        return d.read_json(self.ws / "data" / "queue.json", {"jobs": []})["jobs"]

    def test_a_senior_title_under_a_staff_rule_stops_and_shows_both(self):
        r = self.cli("--file", self.posting("Senior Platform Engineer"))
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("STOP", r.stdout)
        self.assertIn(r"seniority \b(staff)\b", r.stdout)
        self.assertIn('"Senior Platform Engineer"', r.stdout)
        self.assertEqual((self.jobs()[0]["state"], self.jobs()[0]["gate"]["result"]), ("needs-you", "stop"))

    def test_a_title_with_no_level_asks_the_owner(self):
        for title in ("Platform Engineer", "Member of Technical Staff", "Product Manager", ""):
            r = self.cli("--file", self.posting(title))
            self.assertEqual(r.returncode, 4, f"{title!r}: {r.stdout}{r.stderr}")
            self.assertIn("ASK THE OWNER", r.stdout)
        self.assertEqual(self.jobs(), [])

    def test_a_stated_level_that_matches_passes(self):
        r = self.cli("--file", self.posting("Staff Platform Engineer"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("PASS", r.stdout)

    def test_no_written_rules_asks(self):
        (self.ws / "data" / "sources.json").unlink()
        self.assertEqual(self.cli("--file", self.posting("Staff Platform Engineer")).returncode, 4)

    def test_an_unstated_location_asks_and_a_stated_one_stops(self):
        import _data as d
        d.write_json_atomic(self.ws / "data" / "sources.json", {"filters": {"remote_only": True}})
        self.assertEqual(self.cli("--file", self.posting("Staff Engineer")).returncode, 4)
        r = self.cli("--file", self.posting("Staff Engineer", location="Springfield office"))
        self.assertEqual(r.returncode, 3, r.stdout)
        self.assertIn("Springfield office", r.stdout)

    def test_a_keyword_hit_quotes_the_posting(self):
        import _data as d
        d.write_json_atomic(self.ws / "data" / "sources.json", {"filters": {"exclude_keywords": ["weekend shifts"]}})
        r = self.cli("--file", self.posting("Staff Engineer", text="We ship daily.\nWeekend shifts are required."))
        self.assertEqual(r.returncode, 3, r.stdout)
        self.assertIn("Weekend shifts are required.", r.stdout)

    def test_the_owner_override_lets_the_build_go_on_and_is_recorded(self):
        import jobqueue
        path = self.posting("Senior Platform Engineer")
        self.cli("--file", path)
        pid = self.jobs()[0]["posting_id"]
        jobqueue.override(self.ws, pid, "The team lead says the level is open.", via_hub=True)
        record = self.jobs()[0]["override"]
        self.assertEqual((record["date"], record["reason"]),
                         (date.today().isoformat(), "The team lead says the level is open."))
        r = self.cli("--file", path)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("overridden by you on", r.stdout)
        # A rule the override did not cover still stops.
        import _data as d
        d.write_json_atomic(self.ws / "data" / "sources.json",
                            {"filters": dict(self.RULES, blocklist=["Acme"])})
        self.assertEqual(self.cli("--file", path).returncode, 3)

    def test_no_tool_or_prompt_can_override(self):
        import jobqueue
        self.cli("--file", self.posting("Senior Platform Engineer"))
        pid = self.jobs()[0]["posting_id"]
        with self.assertRaises(ValueError):
            jobqueue.override(self.ws, pid, "reason")
        with self.assertRaises(ValueError):
            jobqueue.override(self.ws, pid, "  ", via_hub=True)
        r = subprocess.run([sys.executable, str(REPO / "tools/jobqueue.py"), "override", str(self.ws), pid, "x"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("override", self.jobs()[0])

    def test_a_stored_posting_is_checked_by_id(self):
        import _data as d
        d.append_jsonl(self.ws / "data" / "postings.jsonl",
                       {"id": "greenhouse:acme:9", "company": "Acme", "title": "Senior Engineer", "text": "x"})
        r = self.cli("greenhouse:acme:9")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(self.jobs()[0]["posting_id"], "greenhouse:acme:9")
        self.assertEqual(self.cli("greenhouse:acme:404").returncode, 2)


class Usage(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.ws = make_ws(self.td.name, [])

    def tearDown(self):
        self.td.cleanup()

    def test_record_converts_characters_and_flags_estimate(self):
        import _data as d
        import usage
        usage.record(self.ws, "score", chars_in=4001, chars_out=800, engine="A", mode="assisted")
        row = d.read_jsonl(self.ws / "data" / "usage.jsonl")[0]
        self.assertEqual((row["input_tokens"], row["output_tokens"], row["estimated"]), (1001, 200, True))

    def test_defaults_match_a_measured_day(self):
        # Rerun 1 measured engine C at ~3.5K tokens for mail and ~500 per scored job; the old defaults said
        # 140K and 3,000 and put 290K a day on the hub.
        import usage
        e = usage.estimate(self.ws, "C", "assisted")
        self.assertEqual(e["jobs"], 5)
        self.assertLess(e["daily"], 100_000)
        self.assertEqual(usage.STAGE_DEFAULT["score"], 600)

    def test_the_first_reads_backfill_is_not_the_daily_base(self):
        import _data as d
        import usage
        for day in ("2026-10-01", "2026-10-02", "2026-10-03"):
            d.append_jsonl(self.ws / "data" / "usage.jsonl", {"stage": "mail", "input_tokens": 3000, "output_tokens": 500,
                                                              "engine": "C", "items": 1, "at": f"{day}T08:00:00"})
        usage.record(self.ws, "mail", chars_in=330000, chars_out=38000, engine="C", backfill=True)
        e = usage.estimate(self.ws, "C", "assisted", jobs=0)
        self.assertEqual(e["daily"], 3500)

    def test_one_record_of_many_items_calibrates(self):
        import usage
        usage.record(self.ws, "score", chars_in=45500, chars_out=4200, engine="C", mode="assisted", items=25)
        e = usage.estimate(self.ws, "C", "assisted")
        self.assertEqual(e["stages"]["score"], "measured")

    def test_estimate_defaults_then_measured(self):
        import usage
        e = usage.estimate(self.ws, "A", "assisted", jobs=20)
        self.assertEqual((e["basis"], e["per_job"]), ("default", sum(usage.STAGE_DEFAULT.values())))
        self.assertEqual(e["daily"], usage.BASE_DAILY["A"] + 20 * e["per_job"])
        for _ in range(3):
            usage.record(self.ws, "score", chars_in=8000, chars_out=0, engine="A", mode="assisted")
            usage.record(self.ws, "tailor", chars_in=12000, chars_out=0, engine="A", mode="assisted")
        e = usage.estimate(self.ws, "A", "assisted", jobs=20)
        self.assertEqual((e["basis"], e["per_job"]), ("partly measured", 5000))   # the daily base is not measured yet

    def test_each_stage_replaces_its_default_on_its_own(self):
        import usage
        for _ in range(3):
            usage.record(self.ws, "score", chars_in=2000, chars_out=200, engine="C", mode="assisted")
        e = usage.estimate(self.ws, "C", "assisted", jobs=20)
        self.assertEqual((e["basis"], e["per_job"]), ("partly measured", 550 + usage.STAGE_DEFAULT["tailor"]))
        self.assertEqual(e["stages"], {"score": "measured", "tailor": "default", "base": "default"})

    def test_the_daily_base_is_measured_from_recorded_days(self):
        import _data as d
        import usage
        for day in ("2026-10-01", "2026-10-02", "2026-10-03"):
            d.append_jsonl(self.ws / "data" / "usage.jsonl", {"stage": "mail", "input_tokens": 9000, "output_tokens": 1000,
                                                              "engine": "C", "items": 1, "at": f"{day}T08:00:00"})
        e = usage.estimate(self.ws, "C", "assisted", jobs=0)
        self.assertEqual((e["daily"], e["stages"]["base"]), (10000, "measured"))


class Queue(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.ws = make_ws(self.td.name, [])
        seed_candidates(self.ws)

    def tearDown(self):
        self.td.cleanup()

    def test_candidates_exclude_queued_sort_and_trim(self):
        import jobqueue as qt
        c = qt.candidates(self.ws)
        self.assertEqual([x["posting_id"] for x in c], ["greenhouse:b:2", "greenhouse:a:1"])
        self.assertLessEqual(len(c[0]["text"]), 1500)

    def test_closed_postings_are_not_candidates(self):
        import _data as d
        import jobqueue as qt
        d.write_json_atomic(self.ws / "data" / "postings-state.json", {"greenhouse:b:2": {"closed": True}})
        self.assertNotIn("greenhouse:b:2", [x["posting_id"] for x in qt.candidates(self.ws)])

    def test_score_adds_then_updates(self):
        import _data as d
        import jobqueue as qt
        qt.score(self.ws, "greenhouse:b:2", 82, "AWS baselines match", ["Kubernetes in production"])
        qt.score(self.ws, "greenhouse:b:2", 85, "rescored", [])
        jobs = [j for j in d.read_json(self.ws / "data" / "queue.json", {})["jobs"] if j["posting_id"] == "greenhouse:b:2"]
        self.assertEqual(len(jobs), 1)
        self.assertEqual((jobs[0]["fit"], jobs[0]["state"], jobs[0]["company"]), (85, "matched", "Bravo"))

    def test_candidate_text_starts_at_the_role_not_the_boilerplate(self):
        import jobqueue as qt
        text = ("At Acme we exist for the moments that matter. " * 40 +
                "About the Role You will own AWS guardrails and detection for every account.")
        self.assertTrue(qt.role_text(text).startswith("About the Role You will own AWS"))
        self.assertEqual(qt.role_text("No markers here."), "No markers here.")

    def test_candidates_skip_a_role_already_queued_under_another_id(self):
        import _data as d
        import jobqueue as qt
        q = d.read_json(self.ws / "data" / "queue.json", {})
        q["jobs"].append({"posting_id": "https://boards.example/bravo/2", "company": "Bravo, Inc.",
                          "title": "Principal Security Engineer", "nn": "05", "state": "matched"})
        d.write_json_atomic(self.ws / "data" / "queue.json", q)
        self.assertEqual([x["posting_id"] for x in qt.candidates(self.ws)], ["greenhouse:a:1"])

    def test_board_slug_company_matches_the_proper_name(self):
        import _data as d
        import jobqueue as qt
        q = d.read_json(self.ws / "data" / "queue.json", {})
        q["jobs"].append({"posting_id": "https://x.example/a", "company": "acmehq", "title": "Staff Security Engineer",
                          "nn": "07", "state": "queued"})
        d.write_json_atomic(self.ws / "data" / "queue.json", q)
        self.assertNotIn("greenhouse:a:1", [x["posting_id"] for x in qt.candidates(self.ws)])
        self.assertTrue(qt.same_company("DoorDash", "doordashusa"))
        self.assertTrue(qt.same_company("Grow Therapy", "grow-therapy"))
        self.assertFalse(qt.same_company("Meta", "Metabase"))

    def test_set_state(self):
        import _data as d
        import jobqueue as qt
        qt.set_state(self.ws, "greenhouse:d:4", "approved", via_hub=True)
        self.assertEqual(d.read_json(self.ws / "data" / "queue.json", {})["jobs"][0]["state"], "approved")
        with self.assertRaises(ValueError):
            qt.set_state(self.ws, "greenhouse:d:4", "teleported")
        with self.assertRaises(KeyError):
            qt.set_state(self.ws, "nope", "approved", via_hub=True)

    def test_a_sent_job_never_moves_back(self):
        import jobqueue as qt
        qt.set_state(self.ws, "greenhouse:d:4", "approved", via_hub=True)
        qt.set_state(self.ws, "greenhouse:d:4", "applied?", via_hub=True)
        for back in ("approved", "matched", "rejected", "needs-you"):
            with self.assertRaises(ValueError):
                qt.set_state(self.ws, "greenhouse:d:4", back, via_hub=True)
        self.assertEqual(qt.set_state(self.ws, "greenhouse:d:4", "applied", via_hub=True)["state"], "applied")
        with self.assertRaises(ValueError):
            qt.set_state(self.ws, "greenhouse:d:4", "approved", via_hub=True)

    def test_cli_cannot_approve_or_mark_applied(self):
        import _data as d
        for state in ("approved", "applied", "applied?", "applying"):
            r = subprocess.run([sys.executable, str(REPO / "tools/jobqueue.py"), "set-state", str(self.ws),
                                "greenhouse:d:4", state], capture_output=True, text=True)
            self.assertEqual(r.returncode, 2, r.stdout)
            self.assertIn("hub", r.stderr)
        self.assertNotIn(d.read_json(self.ws / "data" / "queue.json", {})["jobs"][0]["state"], ("approved", "applied"))
        r = subprocess.run([sys.executable, str(REPO / "tools/jobqueue.py"), "set-state", str(self.ws),
                            "greenhouse:d:4", "rejected"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


def ready_ws(ws):
    """The three files a v2 run needs before it can do anything useful."""
    import _data as d
    (ws / "master-resume.md").write_text("# Master\n", encoding="utf-8")
    d.write_json_atomic(ws / "data" / "sources.json", {"boards": [{"ats": "lever", "slug": "acme"}], "filters": {}})
    d.write_json_atomic(ws / "data" / "profile.json", {"name": "Sam Okafor", "email": "sam@mailbox.test"})
    return ws


class Plan(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.ws = ready_ws(make_ws(self.td.name, []))

    def test_template_placeholders_are_not_a_setup(self):
        import _data as d
        import run
        ws = ready_ws(make_ws(self.td.name + "/tpl", []))
        d.write_json_atomic(ws / "data" / "profile.json", {"name": "Jordan Rivera", "email": "jordan.rivera@example.com"})
        d.write_json_atomic(ws / "data" / "sources.json", {"boards": [{"ats": "lever", "slug": "example-company-two"}]})
        text = " ".join(run.plan(ws, "C")["problems"])
        self.assertIn("profile.json", text)
        self.assertIn("sources.json", text)
        d.write_json_atomic(ws / "data" / "sources.json", {"boards": [{"ats": "lever", "slug": "acme"}],
                                                          "filters": {"title_include": ["\\byour target title words\\b"]}})
        self.assertIn("filters", " ".join(run.plan(ws, "C")["problems"]))

    def test_an_unready_workspace_is_refused_with_the_fix(self):
        import run
        out = run.plan(make_ws(self.td.name + "/fresh", []), "C")
        self.assertFalse(out["ok"])
        text = " ".join(out["problems"])
        for need in ("master-resume.md", "sources.json", "profile.json", "templates/"):
            self.assertIn(need, text)

    def tearDown(self):
        self.td.cleanup()

    def test_engine_a_needs_client_and_token(self):
        import run
        p = run.plan(self.ws, "A", "assisted")
        self.assertFalse(p["ok"])
        self.assertTrue(any("gmail-client.json" in x for x in p["problems"]))

    def test_agent_and_automatic_are_not_in_this_release(self):
        import run
        for mode in ("agent", "automatic"):
            out = run.plan(self.ws, "B", mode)
            self.assertFalse(out["ok"])
            self.assertIn("not in this release", " ".join(out["problems"]))

    def test_assisted_warns_about_tokens_and_ok_saves_defaults(self):
        import _data as d
        import run
        out = run.plan(self.ws, "B", "assisted")
        self.assertTrue(out["ok"], out)
        self.assertIn("tokens", out["warning"])
        state = d.read_json(Path(self.ws) / ".ascend-state.json", {})
        self.assertEqual(state["run_defaults"], {"engine": "B", "mode": "assisted"})

    def test_plan_names_prefilled_fields_and_missing_industry_fit(self):
        import run
        out = run.plan(self.ws, "C")
        self.assertIn("email", out["prefill"])
        self.assertNotIn("work_authorization", out["prefill"])
        self.assertTrue(any("industry-fit.md" in n for n in out["notes"]), out["notes"])

    def test_plan_warns_about_the_first_connector_read(self):
        import run
        notes = " ".join(run.plan(self.ws, "C")["notes"])
        self.assertIn("first Gmail read", notes)
        self.assertNotIn("first Gmail read", " ".join(run.plan(self.ws, "A")["notes"]))

    def test_connector_permission_says_fetches_ask(self):
        import run
        perms = " ".join(run.plan(self.ws, "C")["permissions"])
        self.assertIn("ask you before every web fetch", perms)
        self.assertIn("form-input", perms)

    def test_every_engine_states_the_permissions_it_uses(self):
        import run
        for engine in ("A", "B", "C"):
            perms = " ".join(run.plan(self.ws, engine)["permissions"])
            self.assertIn("never submits", perms)
            self.assertIn("LinkedIn", perms)
        self.assertIn("gmail.readonly", " ".join(run.plan(self.ws, "A")["permissions"]))
        for engine in ("B", "C"):
            perms = " ".join(run.plan(self.ws, engine)["permissions"])
            self.assertIn("claude.ai Gmail connector", perms)
            self.assertIn("denies", perms)

    def test_steps(self):
        import run
        a = run.steps("A")
        self.assertIn("gmail_sync.py sync", a[0])
        self.assertTrue(any(s.startswith("CLAUDE:") for s in a))
        self.assertTrue(all("gmail_sync.py sync" not in s for s in run.steps("C")))   # C never uses the OAuth sync


def free_port():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(port, seconds=10):
    import socket
    end = time.time() + seconds
    while time.time() < end:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
            return
        except OSError:
            time.sleep(0.1)


class Server(unittest.TestCase):
    SLUG = f"v2-queue-test-{os.getpid()}"     # a run of its own, so parallel suites never share it

    @classmethod
    def setUpClass(cls):
        cls.ws = REPO / "workspace" / cls.SLUG
        shutil.rmtree(cls.ws, ignore_errors=True)
        (cls.ws / "data").mkdir(parents=True)
        seed_candidates(cls.ws)
        cls.port = free_port()
        cls.proc = subprocess.Popen([sys.executable, str(REPO / "ui/server.py"), "--port", str(cls.port), "--no-browser"],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        wait_for(cls.port)
        _, body = cls.req("GET", "/")
        cls.token = re.search(r'const TOKEN = "([^"]+)"', body).group(1)

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=5)
        shutil.rmtree(cls.ws, ignore_errors=True)
        (REPO / "ui/.port").unlink(missing_ok=True)

    @classmethod
    def req(cls, method, path, body=None, token=None):
        c = http.client.HTTPConnection("127.0.0.1", cls.port, timeout=5)
        h = {"Host": f"127.0.0.1:{cls.port}"}
        if token:
            h["X-Ascend-Token"] = token
        if body is not None:
            h["Content-Type"] = "application/json"
            h["Origin"] = f"http://127.0.0.1:{cls.port}"
        c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
        r = c.getresponse()
        out = (r.status, r.read().decode("utf-8", "replace"), dict(r.getheaders()))
        c.close()
        return out[:2] if method == "GET" and path == "/" else out

    def test_hub_route_injects_token_and_allows_self_only(self):
        status, body, headers = self.req("GET", f"/hub?slug={self.SLUG}")
        self.assertEqual(status, 200)
        self.assertIn(self.token, body)
        self.assertIn("connect-src 'self'", body)
        self.assertNotIn("connect-src 'none'", body)

    def test_the_owner_overrides_a_stop_from_the_hub(self):
        import _data as d
        import hub
        import jobqueue
        d.write_json_atomic(self.ws / "data" / "sources.json", {"filters": {"seniority": [r"\bstaff\b"]}})
        path = self.ws / "data" / "posting.json"
        path.write_text(json.dumps({"company": "Acme", "title": "Senior Engineer", "text": "x"}), encoding="utf-8")
        pid = jobqueue.check(self.ws, path=path)["posting_id"]
        row = next(r for r in hub.compute(self.ws)["queue"] if r["posting_id"] == pid)
        self.assertIn('"Senior Engineer"', row["stop"][0])
        body = {"slug": self.SLUG, "posting_id": pid, "action": "override"}
        self.assertEqual(self.req("POST", "/api/queue", body, token=self.token)[0], 400)      # no reason
        self.assertEqual(self.req("POST", "/api/queue", dict(body, reason="x"))[0], 403)      # no session token
        status, _, _ = self.req("POST", "/api/queue", dict(body, reason="Level is open."), token=self.token)
        self.assertEqual(status, 200)
        self.assertEqual(jobqueue.check(self.ws, path=path)["result"], "pass")
        row = next(r for r in hub.compute(self.ws)["queue"] if r["posting_id"] == pid)
        self.assertEqual((row["stop"], row["override"]["reason"]), ([], "Level is open."))

    def test_apply_sheet_endpoint_refuses_unapproved_with_reason(self):
        status, body, _ = self.req("POST", "/api/apply", {"slug": self.SLUG, "posting_id": "greenhouse:d:4"},
                                   token=self.token)
        self.assertEqual(status, 409, body)
        self.assertIn("not approved", json.loads(body)["error"])

    def test_hub_queue_actions_are_limited(self):
        for action in ("applying", "applied?", "needs-you", "matched"):
            status, _, _ = self.req("POST", "/api/queue", {"slug": self.SLUG, "posting_id": "greenhouse:d:4",
                                                           "action": action}, token=self.token)
            self.assertEqual(status, 400, action)

    def test_no_apply_control_endpoint(self):
        status, _, _ = self.req("POST", "/api/apply-control", {"slug": self.SLUG, "paused": True}, token=self.token)
        self.assertEqual(status, 404)

    def test_i_submitted_it_logs_the_send(self):
        import _data as d
        q = d.read_json(self.ws / "data" / "queue.json", {})
        q["jobs"].append({"posting_id": "greenhouse:e:5", "company": "Echo", "title": "Staff Engineer", "state": "approved"})
        d.write_json_atomic(self.ws / "data" / "queue.json", q)
        status, body, _ = self.req("POST", "/api/queue", {"slug": self.SLUG, "posting_id": "greenhouse:e:5",
                                                          "action": "applied"}, token=self.token)
        self.assertEqual(status, 200, body)
        log = d.read_jsonl(self.ws / "data" / "apply-log.jsonl")
        self.assertEqual([(r["posting_id"], r["result"]) for r in log], [("greenhouse:e:5", "submitted")])

    def test_queue_action_needs_the_pages_own_origin(self):
        # A local process with the token but no browser Origin cannot approve: confirm() runs only in the page.
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("POST", "/api/queue", body=json.dumps({"slug": self.SLUG, "posting_id": "greenhouse:d:4",
                                                         "action": "rejected"}),
                  headers={"Host": f"127.0.0.1:{self.port}", "X-Ascend-Token": self.token,
                           "Content-Type": "application/json"})
        self.assertEqual(c.getresponse().status, 403)
        c.close()

    def test_queue_action_needs_token(self):
        status, _, _ = self.req("POST", "/api/queue", {"slug": self.SLUG, "posting_id": "greenhouse:d:4", "action": "approved"})
        self.assertEqual(status, 403)
        status, body, _ = self.req("POST", "/api/queue", {"slug": self.SLUG, "posting_id": "greenhouse:d:4",
                                                          "action": "approved"}, token=self.token)
        self.assertEqual(status, 200, body)
        import _data as d
        self.assertEqual(d.read_json(self.ws / "data" / "queue.json", {})["jobs"][0]["state"], "approved")
        status, _, _ = self.req("POST", "/api/queue", {"slug": self.SLUG, "posting_id": "greenhouse:d:4",
                                                       "action": "teleported"}, token=self.token)
        self.assertEqual(status, 400)


if __name__ == "__main__":
    unittest.main()
