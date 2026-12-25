#!/usr/bin/env python3
"""prefilter.py: hard rules over found postings, at zero tokens (Ascend 2.0, M5).

  python3 tools/prefilter.py run WS [--json]

The same rules check one posting before a pack is built: `gate` below, run by
`python3 tools/jobqueue.py check`.

Applies the filters in workspace/<name>/data/sources.json to every posting the finder has stored and
appends one row per posting to data/candidates.jsonl: passed or not, why, and the share of the user's
keywords the posting mentions. Only survivors are worth a model's time (Phase 27 scores them), so this
is where most of Ascend 2.0's token savings come from.

Incremental: a posting already judged under the same filters is skipped. Change the filters and every
posting is judged again. A closed posting never passes.
"""

import hashlib
import json
import re
import sys
from datetime import datetime
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
import _data as d  # noqa: E402
import pipeline  # noqa: E402
from _paths import PathOutsideWorkspace  # noqa: E402
from classify import company_tokens  # noqa: E402


# Bump when the rules themselves change, so postings judged by older rules are judged again.
RULES_VERSION = 2


def _any(patterns, text):
    return next((p for p in patterns or [] if re.search(p, text or "", re.I)), None)


UNPLACED = re.compile(r"\b(remote|anywhere|hybrid|work from home|wfh|flexible|friendly|travel|required)\b|[-,()/|&;.]",
                      re.I)
# "United States" as boards actually write it. A job titled "Remote - California" is a US job.
US_STATES = ["alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut", "delaware",
             "florida", "georgia", "hawaii", "idaho", "illinois", "indiana", "iowa", "kansas", "kentucky",
             "louisiana", "maine", "maryland", "massachusetts", "michigan", "minnesota", "mississippi", "missouri",
             "montana", "nebraska", "nevada", "new hampshire", "new jersey", "new mexico", "new york",
             "north carolina", "north dakota", "ohio", "oklahoma", "oregon", "pennsylvania", "rhode island",
             "south carolina", "south dakota", "tennessee", "texas", "utah", "vermont", "virginia", "washington",
             "west virginia", "wisconsin", "wyoming", "district of columbia"]
US_PLACES = ["u s", "u s a", "united states of america", "north america", "nyc", "sf", "bay area", "silicon valley", "seattle", "san francisco",
             "los angeles", "san jose", "boston", "austin", "dallas", "houston", "denver", "chicago", "atlanta",
             "miami", "phoenix", "portland", "salt lake", "dc", "d c", "raleigh", "pittsburgh", "philadelphia",
             "san diego", "minneapolis", "nashville", "detroit", "columbus"]
US_ALIASES = {"united states", "us", "usa", "u.s.", "u.s.a."}
REMOTE_IN_TEXT = re.compile(r"\b(this (role|position) is (fully )?remote|remote[- ](first|eligible|friendly)|"
                            r"work (fully )?remote(ly)?|remote within|100% remote|fully remote)\b", re.I)


def location_ok(loc, allowed):
    """"Remote" says nothing about country. A location passes when it names an allowed region (whole
    words, so "us" never matches inside "Australia"), or when it names no region at all."""
    regions = [a.lower() for a in allowed if not UNPLACED.fullmatch(a.strip())]
    if US_ALIASES & set(regions):
        regions += US_STATES + US_PLACES
    plain = re.sub(r"\s+", " ", re.sub(r"[.]", " ", loc.lower()))
    if not UNPLACED.sub(" ", plain).strip():
        return True
    return any(re.search(r"\b" + re.escape(r.replace(".", " ").strip()) + r"\b", plain) for r in regions)


def company_key(name):
    return "".join(company_tokens(name))


def evaluate(posting, filters, applied):
    """applied: (company_key, normalized_title) pairs already sent."""
    title, text = posting.get("title", ""), posting.get("text", "")
    loc = (posting.get("location") or "").lower()
    reasons, hits, ok = [], [], True

    def fail(why, rule, setting, broken_by):
        """broken_by is the posting's own text that breaks the rule."""
        nonlocal ok
        ok = False
        reasons.append(why)
        hits.append({"rule": rule, "setting": setting, "text": str(broken_by), "why": why})

    if filters.get("title_include") and not _any(filters["title_include"], title):
        fail("title does not match your target titles", "title_include", ", ".join(filters["title_include"]), title)
    hit = _any(filters.get("title_exclude"), title)
    if hit:
        fail(f"excluded title ({hit})", "title_exclude", hit, title)
    if filters.get("seniority") and not _any(filters["seniority"], title):
        fail("seniority not in your targets", "seniority", ", ".join(filters["seniority"]), title)
    if filters.get("remote_only"):
        remote = posting.get("remote")
        if remote is None and "remote" not in loc and REMOTE_IN_TEXT.search(text[:4000]):
            reasons.append("remote per the description (the board does not flag it)")
        elif remote is False or (remote is None and "remote" not in loc):
            fail(f"not remote ({posting.get('location') or 'location not stated'})", "remote_only", "true",
                 posting.get("location") or ("the board marks it not remote" if remote is False else ""))
    if filters.get("locations") and not location_ok(loc, filters["locations"]):
        fail(f"location outside your list ({posting.get('location') or 'not stated'})", "locations",
             ", ".join(filters["locations"]), posting.get("location") or "")
    floor = filters.get("comp_floor")
    if floor:
        top = posting.get("comp_max") or posting.get("comp_min")
        if top is None:
            reasons.append("comp unknown")
        elif top < floor:
            fail(f"pay below your floor (tops out at {top:,})", "comp_floor", f"{floor:,}", f"pay tops out at {top:,}")
    blob = f"{title}\n{text}".lower()
    kw = next((k for k in filters.get("exclude_keywords", []) or [] if k.lower() in blob), None)
    if kw:
        line = next((x for x in f"{title}\n{text}".splitlines() if kw.lower() in x.lower()), kw)
        at = line.lower().find(kw.lower())
        fail(f"excluded keyword: {kw}", "exclude_keywords", kw, line[max(0, at - 80):at + len(kw) + 80].strip())
    blocked = next((b for b in filters.get("blocklist", []) or []
                    if pipeline._same_company_key(company_key(posting.get("company")), company_key(b))), None)
    if blocked:
        fail("company on your blocklist", "blocklist", blocked, posting.get("company"))
    key, ntitle = company_key(posting.get("company")), pipeline.normalize_title(title)
    if any(t == ntitle and pipeline._same_company_key(key, c) for c, t in applied):
        fail("already applied", "already_applied", "one application per role", f"{posting.get('company')}, {title}")
    keywords = [k.lower() for k in filters.get("keywords", []) or []]
    overlap = round(sum(1 for k in keywords if k in blob) / len(keywords), 3) if keywords else 0.0
    return {"passed": ok, "reasons": reasons, "keyword_overlap": overlap, "hits": hits}


# A word or a grade in a title that states a level. A role name such as "Product Manager" states none.
NOT_A_LEVEL = re.compile(r"\b(member of (the )?technical staff|(product|program|project|account) manager)\b", re.I)
LEVEL = re.compile(r"\b(intern|internship|apprentice|trainee|graduate|new grad|entry[- ]level|junior|jr|associate|"
                   r"mid[- ]?level|senior|sr|staff|principal|distinguished|fellow|lead|manager|mgr|director|head|"
                   r"vp|vice president|chief|i{1,3}|iv|v|vi|(l|ic|e|sde|swe|level)[- ]?[1-9])\b|"
                   r"\s[1-6](?=\s*($|[,(|-]))", re.I)


def gate(posting, filters, applied):
    """One posting against the user's hard rules, by `evaluate`: "pass", "stop" or "ask" (the owner).

    A rule the posting is silent about is a question, never a stop: there is no text that breaks it.
    With no rules written, nothing was checked, so that asks too."""
    rules = ("title_include", "title_exclude", "seniority", "remote_only", "locations", "comp_floor",
             "exclude_keywords", "blocklist")
    r = evaluate(posting, filters, applied)
    title = (posting.get("title") or "").strip()
    stop, ask = [], []
    if not any(filters.get(k) for k in rules):
        ask.append("no hard rules are written in data/sources.json, so only past applications were checked")
    for h in r["hits"]:
        if h["rule"] == "seniority" and not LEVEL.search(NOT_A_LEVEL.sub(" ", title)):
            ask.append(f'the title "{title}" states no level, and your seniority rule is {h["setting"]}')
        elif not h["text"].strip():
            ask.append(f"the posting does not say enough to judge your {h['rule']} rule ({h['setting']})")
        else:
            stop.append(h)
    rule = filters.get("seniority")
    bare = NOT_A_LEVEL.sub(" ", title)
    if rule and _any(rule, title) and not _any(rule, bare) and not LEVEL.search(bare):
        # "Member of Technical Staff" matches a staff rule by its wording only.
        ask.append(f'the title "{title}" states no level, and your seniority rule is {", ".join(rule)}')
    notes = [x for x in r["reasons"] if x not in {h["why"] for h in r["hits"]}]
    return {"result": "stop" if stop else "ask" if ask else "pass", "hits": stop, "questions": ask, "notes": notes}


def run(ws):
    dd = d.data_dir(ws)
    filters = d.read_json(dd / "sources.json", {}).get("filters", {})
    fhash = hashlib.sha1(json.dumps([RULES_VERSION, filters], sort_keys=True).encode()).hexdigest()[:12]
    done = {c.get("posting_id") for c in d.read_jsonl(dd / "candidates.jsonl") if c.get("filters_hash") == fhash}
    state = d.read_json(dd / "postings-state.json", {})
    applied = [(rco, rtitle) for _, rco, rtitle, _ in pipeline._applied_records(Path(ws))]
    now = datetime.now().isoformat(timespec="seconds")
    out = {"evaluated": 0, "passed": 0}
    # One role posted in several locations is one role: only its first passing posting goes forward,
    # so it is scored (and paid for) once.
    passing = {}
    for c in d.read_jsonl(dd / "candidates.jsonl"):
        if c.get("filters_hash") == fhash and c.get("passed") and c.get("role_key"):
            passing.setdefault(c["role_key"], c["posting_id"])
    for p in d.read_jsonl(dd / "postings.jsonl"):
        if p.get("id") in done:
            continue
        done.add(p.get("id"))
        if state.get(p.get("id"), {}).get("closed"):
            r = {"passed": False, "reasons": ["closed: no longer on the company's board"], "keyword_overlap": 0.0}
        else:
            r = evaluate(p, filters, applied)
        role = f"{company_key(p.get('company'))}|{pipeline.normalize_title(p.get('title'))}"
        if r["passed"] and role in passing:
            r = dict(r, passed=False, reasons=[f"same role as {passing[role]} (another location)"] + r["reasons"])
        elif r["passed"]:
            passing[role] = p.get("id")
        r.pop("hits", None)                     # for `gate`; a stored row keeps the reasons only
        d.append_jsonl(dd / "candidates.jsonl",
                       dict(r, posting_id=p.get("id"), role_key=role, filters_hash=fhash, evaluated_at=now))
        out["evaluated"] += 1
        out["passed"] += r["passed"]
    return out


def main(argv):
    if len(argv) < 3 or argv[1] != "run" or argv[2].startswith("--"):
        print(__doc__, file=sys.stderr)
        return 2
    try:
        out = run(argv[2])
    except PathOutsideWorkspace as e:
        print(f"prefilter: {e}", file=sys.stderr)
        return 2
    print(json.dumps(out) if "--json" in argv else f"judged {out['evaluated']} posting(s), {out['passed']} passed")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
