#!/usr/bin/env python3
"""close_date.py: read the closing date from a posting's text (stdlib only, no network).

  python3 tools/close_date.py FILE      # FILE is saved posting text, plain UTF-8

Two kinds of date, and the difference matters:
  firm   "Applications close March 3, 2027"
  floor  "open until at least March 3, 2027". Not a hard close: a posting can stay open past it.

A date is read only when it has a year and follows a closing phrase. "03/04/2027" is not read, because
it means two different days. When in doubt the answer is "date unknown": nothing is guessed.
"""

import re
import sys
from datetime import date
from pathlib import Path

LABELS = {"firm": "closes", "floor": "at least until"}

_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
_MONTH = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|"
          r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b\.?")
_DATE = (rf"(?:(?P<m1>{_MONTH})\s*(?P<d1>\d{{1,2}})(?:st|nd|rd|th)?,?\s*(?P<y1>\d{{4}})"
         rf"|(?P<d2>\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?(?P<m2>{_MONTH}),?\s*(?P<y2>\d{{4}})"
         r"|(?P<y3>\d{4})-(?P<m3>\d{2})-(?P<d3>\d{2}))(?!\d)")
# Words that may sit between the phrase and the date: "close on Friday, March 3".
_GAP = (r"(?:[\s:,]|\b(?:date|is|on|of|by|the|will be|midnight|end of day|"
        r"(?:mon|tues|wednes|thurs|fri|satur|sun)day)\b)*")
_FLOOR = (r"(?:at least (?:until|through|till)|(?:until|through|till) at least|"
          r"(?:no(?:t)? (?:close )?(?:earlier than|before)))")
_FIRM = (r"(?:applications? (?:for this (?:role|position|job) )?(?:will )?(?:close[sd]?|closing|(?:are |is )?due)|"
         r"(?:posting|position|job|role) (?:will )?close[sd]?|clos(?:e|ing) date|application deadline|"
         r"deadline (?:to apply|for applications?)|apply (?:by|before|no later than)|"
         r"(?:accept(?:ed|ing) applications|applications? (?:will be |are )?accepted|open) (?:until|through))")


def _find(phrase, text):
    """Every valid date that follows `phrase`."""
    for m in re.finditer(rf"\b{phrase}{_GAP}{_DATE}", text, re.I):
        g = m.groupdict()
        month = g["m1"] or g["m2"]
        try:
            yield date(int(g["y1"] or g["y2"] or g["y3"]),
                       _MONTHS.index(month[:3].lower()) + 1 if month else int(g["m3"]),
                       int(g["d1"] or g["d2"] or g["d3"]))
        except ValueError:          # February 30
            continue


def parse(text):
    """(YYYY-MM-DD, "firm" | "floor"), or None. A firm date wins over a floor date, and the earliest
    firm date wins over later ones: missing a close costs more than applying early."""
    text = re.sub(r"\s+", " ", text or "")
    for kind, phrase in (("firm", _FIRM), ("floor", _FLOOR)):
        found = sorted(_find(phrase, text))
        if found:
            return found[0].isoformat(), kind
    return None


def main(argv):
    if len(argv) != 2 or argv[1].startswith("-"):
        print(__doc__, file=sys.stderr)
        return 2
    try:
        text = Path(argv[1]).read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        print(f"close_date: {e}", file=sys.stderr)
        return 2
    found = parse(text)
    print(f"{LABELS[found[1]]} {found[0]}" if found else "date unknown")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
