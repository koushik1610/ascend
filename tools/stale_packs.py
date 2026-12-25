#!/usr/bin/env python3
"""stale_packs.py — list the open job packs a changed master résumé makes stale (stdlib only).

  python3 tools/stale_packs.py WS

WS is a workspace (workspace/<name>) or a run folder that holds master-resume.md and jobs/.
Report only: it writes no file, rebuilds nothing and changes no status.

A pack keeps its own copy of each bullet it selected. That copy is the only record of the old text, so
the tool compares it with the wording the master declares for the same entry ID today. Version numbers
and dates are not read.

  stale        a cited ID is gone from the master, or a bullet tagged with that one ID, *(E1)*, matches
               no current wording of it (the master changed, or the pack reworded it)
  cannot tell  the pack holds no separate copy of a cited entry: no résumé, no Delta Log, an untagged
               bullet that matches nothing, or one bullet that merges several IDs

"Open" is what `pipeline.py closes` calls open. Exit 0 after a report, 2 when WS cannot be read.
"""

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lint_artifacts as lint  # noqa: E402
import pipeline  # noqa: E402

COMMENT = re.compile(r"<!--.*?-->", re.S)
ITEM = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s+")
LABEL = re.compile(r"^\*\*[^*]{1,30}:\*\*\s*")
METRIC_REFS = re.compile(r"\s*\(M\d+[a-z]?(?:\s*[,–-]\s*M\d+[a-z]?)*\)")
INTERNAL = re.compile(r"\[INTERNAL:[^\]]*?PUBLIC:\s*[\"“]([^\"”]*)[\"”]\s*\]")
TAG = re.compile(r"\s*\*?\(([A-Z]{1,3}\d{1,3}[a-z]?(?:\s*,\s*[A-Z]{1,3}\d{1,3}[a-z]?)*)\)\*?\s*$")


def normalize(text):
    """One line, without bold marks or metric references, with the public value of an internal number."""
    text = METRIC_REFS.sub("", INTERNAL.sub(r"\1", text)).replace("**", "")
    return " ".join(text.split())


def blocks(text):
    """(is_list_item, text) for each list item or paragraph, wrapped lines joined."""
    out, open_block = [], False
    for line in COMMENT.sub("", text).splitlines():
        s = line.strip()
        if not s or s.startswith(("#", "|", "---")):
            open_block = False
        elif ITEM.match(line):
            out.append([True, ITEM.sub("", line).strip()])
            open_block = True
        elif open_block:
            out[-1][1] += " " + s
        else:
            out.append([False, s])
            open_block = True
    return out


def master_wordings(text, prefixes=None):
    """{ID: every current wording of it}, for the three ways a master declares an entry."""
    _, head, row, bullet = lint.id_grammar(prefixes)
    out, current, body = {}, None, []

    def add(cid, piece):
        piece = LABEL.sub("", piece)
        found = out.setdefault(cid, set())
        found.add(normalize(piece))
        found.update(normalize(q) for q in re.findall(r"[\"“]([^\"”]+)[\"”]", piece))

    def flush():
        if current:
            for _, piece in blocks("\n".join(body)):
                add(current, piece)
        body.clear()

    for line in COMMENT.sub("", text).splitlines():
        m, r, b = head.match(line), row.match(line.strip()), bullet.match(line)
        if m or line.startswith("#") or line.startswith("---") or b:
            flush()
            current = m.group(1) if m else None
        if r:
            for cell in line.strip().strip("|").split("|")[1:]:
                add(r.group(1), cell.strip())
        if b:
            current = b.group(1)
            body.append("- " + line[b.end():].lstrip(" :,."))
        elif current and not m:
            body.append(line)
    flush()
    return out


def selected_ids(resume_text, prefixes=None):
    """The entry IDs the Delta Log selected, read with the linter's parser."""
    block = lint.delta_block(resume_text)
    cite = lint.id_grammar(prefixes)[0]
    one = cite.pattern.strip(r"\b")
    # "P2/P3 omitted to keep one page" names what the pack did NOT take.
    block = re.sub(rf"\b{one}(?:\s*[/,&]\s*{one})*\s+(?:(?:was|were)\s+)?(?:omitted|not selected)\b", "", block)
    if prefixes:
        prev = None
        while prev != block:        # "Y4 (C2, ITEM-3)": the parentheses hold sources, as in the linter
            prev, block = block, re.sub(r"\([^()]*\)", " ", block)
    ids = set(cite.findall(block))
    if not prefixes:                # metrics and stories are cited, never selected as résumé entries
        ids = {i for i in ids if i[0] in "EP"}
    return ids


def pack_copies(resume_text, cited):
    """(bullets tagged with exactly one cited ID, every block's text)."""
    tagged, every = {}, set()
    for is_item, raw in blocks(resume_text):
        m = TAG.search(raw)
        ids = [i.strip() for i in m.group(1).split(",")] if m else []
        if ids and set(ids) & cited:
            raw = raw[:m.start()]
        text = normalize(raw)
        every.add(text)
        if is_item and len(ids) == 1:
            tagged.setdefault(ids[0], []).append(text)
    return tagged, every


def natural(cid):
    m = re.match(r"([A-Z]+)(\d+)", cid)
    return m.group(1), int(m.group(2)), cid


def check_pack(job, declared, wordings, prefixes=None):
    """(changed IDs, gone IDs, IDs or a reason it cannot tell)."""
    try:
        text = (job / "resume.md").read_text(encoding="utf-8")
    except FileNotFoundError:
        return [], [], ["no resume.md"]
    except (OSError, UnicodeDecodeError):
        return [], [], ["resume.md is unreadable"]
    cited = selected_ids(text, prefixes)
    if not cited:
        return [], [], ["no master entry IDs in a DELTA LOG"]
    tagged, every = pack_copies(text, cited)
    changed, gone, unknown = [], [], []
    for cid in sorted(cited, key=natural):
        now = wordings.get(cid, set())
        if cid not in declared:
            gone.append(cid)
        elif cid in tagged:
            if any(copy not in now for copy in tagged[cid]):
                changed.append(cid)
        elif not now & every:
            unknown.append(cid)
    return changed, gone, unknown


def main(argv):
    if len(argv) != 2:
        print(__doc__)
        return 2
    ws = Path(argv[1]).resolve()
    master = ws / "master-resume.md"
    try:
        master_text = master.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        print(f"stale_packs: cannot read {master}", file=sys.stderr)
        return 2
    try:
        config = json.loads((ws / "lint-config.json").read_text(encoding="utf-8"))
        prefixes = config.get("id_prefixes")
    except (OSError, ValueError, AttributeError):
        prefixes = None
    declared = lint.parse_master_ids(master, prefixes)
    wordings = master_wordings(master_text, prefixes)

    stale, unknown, total, unchecked = [], [], 0, 0
    for job, *_ in pipeline.open_packs(ws):
        total += 1
        changed, gone, cannot = check_pack(job, declared, wordings, prefixes)
        unchecked += bool(cannot)
        parts = [f"{label}: {', '.join(ids)}" for label, ids in (("differs", changed), ("gone", gone)) if ids]
        if parts:
            if cannot:
                parts.append(f"cannot tell: {', '.join(cannot)}")
            stale.append((job.name, "; ".join(parts)))
        elif cannot:
            unknown.append((job.name, ", ".join(cannot)))

    for head, rows in (("Stale (the pack's copy is not the master's wording today, or the entry is gone)", stale),
                       ("Cannot tell (not shown as fresh)", unknown)):
        if rows:
            print(head)
            for slug, detail in rows:
                print(f"  {slug:<44}  {detail}")
    # Always the last line. A pack with any entry it could not check is not counted as compared.
    verdict = "Not a clean result: " if unchecked else "" if stale else "No stale packs. "
    print(f"{verdict}{total - unchecked} of {total} open pack(s) compared, {unchecked} could not be fully checked.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
