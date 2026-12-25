#!/usr/bin/env python3
"""finder.py: pull open roles from public ATS job boards at zero tokens (Ascend 2.0, M5).

  python3 tools/finder.py run WS [--json]
  python3 tools/finder.py add WS --source web|linkedin --file workspace/<name>/data/<rows>.json   # rows Claude found
  python3 tools/finder.py probe "Company Name" [...]     # which boards answer for a company (setup)

Reads the board list from workspace/<name>/data/sources.json and calls each board's public JSON API:
Greenhouse, Ashby, Lever, Workable and SmartRecruiters. No login, no scraping, no model.

New postings append to data/postings.jsonl. data/postings-state.json keeps first and last seen dates and
whether a posting has closed. A posting is closed only when its board answered successfully without it:
a board that is down for a day must not close every job on it.

Posting text is untrusted data (reference/untrusted-content-policy.md). It is stored and matched against,
never followed.
"""

import hashlib
import html
import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, urlopen

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
import _data as d  # noqa: E402
import _untrusted  # noqa: E402
import close_date  # noqa: E402
from _paths import PathOutsideWorkspace, resolve_out  # noqa: E402

ENDPOINTS = {
    "greenhouse": ("https://boards-api.greenhouse.io", "/v1/boards/{slug}/jobs?content=true"),
    "ashby": ("https://api.ashbyhq.com", "/posting-api/job-board/{slug}?includeCompensation=true"),
    "lever": ("https://api.lever.co", "/v0/postings/{slug}?mode=json"),
    "workable": ("https://apply.workable.com", "/api/v1/widget/accounts/{slug}"),
    "smartrecruiters": ("https://api.smartrecruiters.com", "/v1/companies/{slug}/postings"),
}
TEXT_LIMIT = 8000
UA = {"User-Agent": "Ascend/2.0 (job search; public board API)"}


def _url(ats, slug):
    host, path = ENDPOINTS[ats]
    override = os.environ.get("ASCEND_ATS_BASE", "")      # tests only, and only on this machine
    if urlparse(override).hostname in ("127.0.0.1", "localhost"):
        host = override.rstrip("/")
    return host + path.format(slug=slug)


def fetch_board(ats, slug):
    """The board's raw job list, or None when the board could not be read."""
    try:
        with urlopen(Request(_url(ats, slug), headers=UA), timeout=20) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return None
    # An answer without the job list (maintenance page, error object) is a failed read, not an empty
    # board: treating it as empty would close every posting on the board.
    if ats == "lever":
        return data if isinstance(data, list) else None
    key = "content" if ats == "smartrecruiters" else "jobs"
    jobs = data.get(key) if isinstance(data, dict) else None
    return jobs if isinstance(jobs, list) else None


# Most postings open with paragraphs about the company. Stored text and the scorer's budget start at the
# first heading that introduces the role instead. Found on real runs: the first 1,500 characters of Affirm's,
# Twilio's, Upstart's and GitLab's postings were company boilerplate, and 40 of 50 survivors were cut at
# 6,000 characters before their requirements.
ROLE_START = re.compile(r"(about the role|about this role|role overview|the role\b|in this role|what you('|’)ll do|"
                        r"what you will do|what you do\b|responsibilities|your impact|you will:|"
                        r"the opportunity(?! for)|\bas (a|an|the) [^.]{3,90}?, you will)", re.I)


def role_text(text):
    m = ROLE_START.search(text or "")
    return (text or "")[m.start():] if m else (text or "")


def _plain(s, findings=None):
    """The whole posting as plain text, hidden content removed. See clean()."""
    s = html.unescape(s or "")
    s, f = _untrusted.clean_untrusted(s, is_html=True)
    if findings is not None:
        findings.extend(f)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def _closes(raw):
    """close_date and close_kind, read from the WHOLE posting: clean() drops the opening and cuts the
    end, and a closing date usually sits in one of them. Always both keys, so "none" is recorded too."""
    found = close_date.parse(_plain(raw))
    return {"close_date": found and found[0], "close_kind": found and found[1]}


def clean(s, limit=TEXT_LIMIT, findings=None):
    """Board HTML -> plain text, with hidden content REMOVED rather than laundered.

    The old order was the bug: `html.unescape` turned `&#8203;` into a real zero-width space and
    `re.sub(r"<[^>]+>")` deleted the `style="display:none"` wrapper while keeping its text, so a
    hidden payload came out indistinguishable from the visible job description. Hidden-element
    removal now runs first, and invisible code points are stripped before the TEXT_LIMIT slice
    (a smuggled run is one invisible character per letter, so trimming first lets it keep eating
    the budget). See tools/_untrusted.py.
    """
    return role_text(_plain(s, findings))[:limit]


def _money(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _remote_from_text(loc):
    return True if "remote" in (loc or "").lower() else None


def _posted(*values):
    """The board's own publish date as YYYY-MM-DD, or None. First parseable value wins.

    Every one of the five boards returns this and the finder threw all of them away, so the only
    date in the system was `first_seen` — the day ASCEND looked. On a workspace's first run that
    makes every posting one day old, including a 90-day-old requisition with 400 applicants already
    in it. `reference/ats-and-keywords.md` says recruiters review in arrival order and to apply
    early; arrival order is unknowable without this field, and `prompts/14-ats-aggregation.md`
    already named these exact keys before the deterministic path replaced it and dropped them.
    """
    for v in values:
        if not v:
            continue
        s = str(v).strip()
        if s.isdigit() and len(s) >= 10:          # epoch millis (Lever) or seconds
            try:
                ts = int(s) / (1000 if len(s) > 10 else 1)
                return datetime.fromtimestamp(ts, timezone.utc).date().isoformat()
            except (ValueError, OverflowError, OSError):
                continue
        try:                                       # ISO 8601, with or without a Z / offset
            return datetime.fromisoformat(s.replace("Z", "+00:00")).date().isoformat()
        except ValueError:
            pass
        try:
            return date.fromisoformat(s[:10]).isoformat()
        except ValueError:
            continue
    return None


def normalize(ats, slug, company, j):
    raw = ""
    if ats == "greenhouse":
        raw = j.get("content")
        loc = (j.get("location") or {}).get("name", "")
        p = dict(native=j["id"], title=j.get("title", ""), location=loc, remote=_remote_from_text(loc),
                 url=j.get("absolute_url"), apply_url=f"https://job-boards.greenhouse.io/{slug}/jobs/{j['id']}",
                 text=clean(j.get("content")),
                 comp_min=None, comp_max=None,
                 posted_on=_posted(j.get("first_published"), j.get("updated_at")))
    elif ats == "ashby":
        raw = j.get("descriptionPlain")
        comp = next((c for c in (j.get("compensation") or {}).get("summaryComponents", []) or []
                     if c.get("compensationType") == "Salary"), {})
        # workplaceType first: Ashby sets isRemote on hybrid jobs too.
        wp = (j.get("workplaceType") or "").lower()
        p = dict(native=j["id"], title=j.get("title", ""), location=j.get("location", ""),
                 remote=True if wp == "remote" else False if wp in ("hybrid", "onsite", "on-site") else
                 j.get("isRemote") if isinstance(j.get("isRemote"), bool) else _remote_from_text(j.get("location")),
                 url=j.get("jobUrl"), apply_url=j.get("applyUrl") or j.get("jobUrl"),
                 text=clean(j.get("descriptionPlain")), comp_min=_money(comp.get("minValue")),
                 comp_max=_money(comp.get("maxValue")),
                 posted_on=_posted(j.get("publishedAt"), j.get("updatedAt")))
    elif ats == "lever":
        wp = (j.get("workplaceType") or "").lower()
        loc = (j.get("categories") or {}).get("location", "")
        sal = j.get("salaryRange") or {}
        text = " ".join([j.get("descriptionPlain", "")] + [l.get("content", "") for l in j.get("lists", []) or []])
        raw = f"{text} {j.get('additionalPlain') or ''}"
        p = dict(native=j["id"], title=j.get("text", ""), location=loc,
                 remote=True if wp == "remote" else False if wp in ("onsite", "on-site", "hybrid") else _remote_from_text(loc),
                 url=j.get("hostedUrl"), apply_url=j.get("applyUrl") or j.get("hostedUrl"), text=clean(text),
                 comp_min=_money(sal.get("min")), comp_max=_money(sal.get("max")),
                 posted_on=_posted(j.get("createdAt")))
    elif ats == "workable":
        raw = j.get("description")
        loc = ", ".join(x for x in (j.get("city"), j.get("country")) if x)
        p = dict(native=j["shortcode"], title=j.get("title", ""), location=loc,
                 remote=bool(j["telecommuting"]) if "telecommuting" in j else _remote_from_text(loc),
                 url=j.get("url"), apply_url=j.get("application_url") or j.get("url"),
                 text=clean(j.get("description")), comp_min=None, comp_max=None,
                 posted_on=_posted(j.get("published_on"), j.get("created_at")))
    elif ats == "smartrecruiters":
        l = j.get("location") or {}
        loc = ", ".join(x for x in (l.get("city"), l.get("country")) if x)
        url = f"https://jobs.smartrecruiters.com/{slug}/{j['id']}"
        p = dict(native=j["id"], title=j.get("name", ""), location=loc,
                 remote=l.get("remote") if isinstance(l.get("remote"), bool) else _remote_from_text(loc),
                 url=url, apply_url=url, text="", comp_min=None, comp_max=None,
                 posted_on=_posted(j.get("releasedDate"), j.get("createdOn")))
    else:
        raise ValueError(f"unknown ats {ats!r}")
    native = p.pop("native")
    p.update(_closes(raw), id=f"{ats}:{slug}:{native}", ats=ats, company=company or slug,
             text_hash=hashlib.sha1((p["title"] + "\n" + p["text"]).encode()).hexdigest())
    return p


def run(ws, today=None):
    today = today or date.today().isoformat()
    dd = d.data_dir(ws)
    boards = d.read_json(dd / "sources.json", {}).get("boards", [])
    with ThreadPoolExecutor(16) as ex:
        results = list(ex.map(lambda b: (b, fetch_board(b["ats"], b["slug"])), boards))
    out = {"boards": len(boards), "failed": [], "empty": [], "new": 0, "seen": 0, "closed": 0}
    d.update_json(dd / "postings-state.json", {}, lambda state: _merge(dd, results, state, out, today))
    # The hub shows these: a wrong slug otherwise fails quietly every day.
    d.write_json_atomic(dd / "board-health.json", {"checked": today, "boards": len(boards),
                                                   "failed": out["failed"], "empty": out["empty"]})
    return out


def probe(company):
    """Boards on the five supported ATSs that answer for a company name, with their job count and, for
    Greenhouse, the board's own display name. For setup: a wrong slug is the commonest first-run problem."""
    words = re.findall(r"[a-z0-9]+", (company or "").lower())
    if not words:
        return []
    base = "".join(words)
    stems = [base] + ([words[0]] if len(words) > 1 and len(words[0]) >= 4 else [])
    slugs = list(dict.fromkeys([base, "-".join(words)] + [st + x for st in stems for x in ("", "hq", "inc", "usa", "jobs", "careers")]))
    tries = [(ats, slug) for ats in ENDPOINTS for slug in slugs]
    with ThreadPoolExecutor(16) as ex:
        found = list(ex.map(lambda t: (t, fetch_board(*t)), tries))
    hits = []
    for (ats, slug), jobs in found:
        if not jobs:            # SmartRecruiters and Workable answer with an empty list for any name at all
            continue
        name = None
        if ats == "greenhouse":
            try:
                with urlopen(Request(_url("greenhouse", slug).split("/jobs?")[0], headers=UA), timeout=20) as r:
                    name = json.loads(r.read().decode("utf-8", "replace")).get("name")
            except Exception:
                name = None
        hits.append({"ats": ats, "slug": slug, "jobs": len(jobs), "name": name})
    return hits


def _merge(dd, results, state, out, today):
    """Fold the fetched boards into postings-state, under its lock (finder.add may run at the same time)."""
    for board, raw in results:
        where = f"{board['ats']}:{board['slug']}"
        if raw is None:
            out["failed"].append(where)
            continue
        if not raw:
            out["empty"].append(where)
        current = set()
        for j in raw:
            try:
                p = normalize(board["ats"], board["slug"], board.get("company"), j)
            except (KeyError, TypeError, ValueError):
                continue
            current.add(p["id"])
            closes = {k: p[k] for k in ("close_date", "close_kind")}     # re-read each run: boards extend dates
            if p["id"] in state:
                state[p["id"]].update(closes, last_seen=today, closed=False)
                out["seen"] += 1
            else:
                d.append_jsonl(dd / "postings.jsonl", dict(p, first_seen=today))
                state[p["id"]] = {"first_seen": today, "last_seen": today, "closed": False, **closes}
                out["new"] += 1
        if raw and not current:         # every job failed to read: the ATS changed its format, not the board
            out["failed"].append(where)
            continue
        prefix = f"{board['ats']}:{board['slug']}:"
        for pid, st in state.items():
            if pid.startswith(prefix) and pid not in current and not st.get("closed"):
                st.update(closed=True, closed_on=today)
                out["closed"] += 1


ATS_URL = [("greenhouse", re.compile(r"https://(?:job-)?boards\.greenhouse\.io/([\w-]+)/jobs/(\d+)")),
           ("lever", re.compile(r"https://jobs\.lever\.co/([\w-]+)/([0-9a-f-]{8,})")),
           ("ashby", re.compile(r"https://jobs\.ashbyhq\.com/([\w-]+)/([0-9a-f-]{8,})"))]


def board_names(ws):
    """{"ats:slug": company} from sources.json: the board's current name, which wins over the name a posting
    was first stored with (renaming a board fixes every posting on it)."""
    return {f"{b.get('ats')}:{b.get('slug')}": b.get("company") for b in
            d.read_json(Path(ws) / "data" / "sources.json", {}).get("boards", []) if b.get("company")}


def company_of(posting, names):
    return names.get(str(posting.get("id", "")).rsplit(":", 1)[0]) or posting.get("company")


def ats_id(url):
    """greenhouse:acme:123 for a posting URL on a board this finder knows how to poll, else None."""
    for ats, rx in ATS_URL:
        m = rx.match(url or "")
        if m:
            return f"{ats}:{m.group(1)}:{m.group(2)}"
    return None


def add(ws, rows, source):
    """Postings found by Claude (engine B's web search, LinkedIn search): validated and normalized
    exactly like board postings, so the prefilter and everything after cannot tell the difference."""
    if source not in ("web", "linkedin"):
        raise ValueError("source is web or linkedin")
    dd = d.data_dir(ws)
    stored = d.read_jsonl(dd / "postings.jsonl")
    known = {p.get("url") for p in stored} | {p.get("id") for p in stored}
    polled = {f"{b['ats']}:{b['slug']}:" for b in d.read_json(dd / "sources.json", {}).get("boards", [])}
    today = date.today().isoformat()
    out = {"added": 0, "skipped": 0}
    d.update_json(dd / "postings-state.json", {}, lambda state: _add_rows(dd, rows, source, state, known, polled, today, out))
    return out


def _add_rows(dd, rows, source, state, known, polled, today, out):
    for r in rows:
        url = (r.get("url") or "").strip()
        board_id = ats_id(url)
        if not (url.startswith("https://") and r.get("company") and r.get("title")) or url in known or (board_id and board_id in known):
            out["skipped"] += 1
            continue
        # A search result can be months old. If its board is one we poll and the board did not list it
        # on the last run, the posting has closed: keep it for the record, closed, so it never passes.
        prefix = board_id.rsplit(":", 1)[0] + ":" if board_id else None
        closed = bool(prefix in polled and any(k.startswith(prefix) for k in state) and board_id not in state)
        loc = r.get("location", "") or ""
        text = clean(r.get("text", ""))
        p = {"id": board_id or f"{source}:{hashlib.sha1(url.encode()).hexdigest()[:12]}", "ats": source, "source": source,
             "company": r["company"], "title": r["title"], "location": loc,
             "remote": r["remote"] if isinstance(r.get("remote"), bool) else _remote_from_text(loc),
             "comp_min": _money(r.get("comp_min")), "comp_max": _money(r.get("comp_max")), "url": url,
             "apply_url": r.get("apply_url") or url, "text": text, "first_seen": today,
             "text_hash": hashlib.sha1((r["title"] + "\n" + text).encode()).hexdigest(), **_closes(r.get("text"))}
        d.append_jsonl(dd / "postings.jsonl", p)
        state[p["id"]] = {"first_seen": today, "last_seen": today, "closed": closed,
                          "close_date": p["close_date"], "close_kind": p["close_kind"]}
        known |= {url, p["id"]}
        out["added"] += 1


def main(argv):
    if len(argv) >= 3 and argv[1] == "add" and not argv[2].startswith("--"):
        src = argv[argv.index("--source") + 1] if "--source" in argv else "web"
        try:
            if "--file" in argv:        # rows Claude wrote under the workspace: no posting text on the command line
                rows = json.loads(resolve_out(argv[argv.index("--file") + 1]).read_text(encoding="utf-8"))
            elif "--json" in argv:
                rows = json.loads(argv[argv.index("--json") + 1])
            else:
                rows = json.load(sys.stdin)
            print(json.dumps(add(argv[2], rows, src)))
        except (ValueError, PathOutsideWorkspace) as e:
            print(f"finder: {e}", file=sys.stderr)
            return 2
        return 0
    if len(argv) >= 3 and argv[1] == "probe":
        for name in argv[2:]:
            hits = probe(name)
            print(f"{name}: " + ("; ".join(f"{h['ats']}:{h['slug']} ({h['jobs']} jobs"
                                            + (f", board name {h['name']!r}" if h["name"] else "") + ")" for h in hits)
                                 or "no board on Greenhouse, Ashby, Lever, Workable or SmartRecruiters"))
        return 0
    if len(argv) < 3 or argv[1] != "run" or argv[2].startswith("--"):
        print(__doc__, file=sys.stderr)
        return 2
    try:
        out = run(argv[2])
    except PathOutsideWorkspace as e:
        print(f"finder: {e}", file=sys.stderr)
        return 2
    if "--json" in argv:
        print(json.dumps(out))
    else:
        print(f"{out['boards']} board(s): {out['new']} new, {out['seen']} still open, {out['closed']} closed"
              + (f", unreachable: {', '.join(out['failed'])}" if out["failed"] else "")
              + (f", no jobs listed: {', '.join(out['empty'])}" if out["empty"] else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
