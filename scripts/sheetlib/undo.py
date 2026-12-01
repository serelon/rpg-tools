"""Undo: take back what was written after a date (rerolled turns).

``undo(sheet, after, sources)`` plans, over the sheet and every sheet ever mounted
under it:

* events of the named sources (``history/<source>.json``) dated after ``after``
  (an event's date counts from the start of its period: ``0005-03`` is the 1st);
* whole tick files whose tick started after ``after``.

A tick that started on or before ``after`` but ran past it is a conflict: nothing
is removed anywhere (undo to before its start instead). The plan is returned for
printing in full; ``apply_plan`` writes it. This is the one deliberate exception
to "writers only append": it exists so a discarded turn leaves nothing behind.
"""
import os

from . import dates
from .expr import SheetError


def tree(sheet):
    """The sheet and every sheet mounted under it at any date (each once)."""
    from .loader import load_sheet
    out, seen, todo = [], set(), [sheet]
    while todo:
        s = todo.pop(0)
        if s.path in seen:
            continue
        seen.add(s.path)
        out.append(s)
        for hf in s.history:
            for raw in hf.events:
                for eff in (raw.get("effects") or []) if isinstance(raw, dict) else []:
                    if isinstance(eff, dict) and "mount" in eff and isinstance(eff.get("ref"), str):
                        p = os.path.normpath(os.path.join(s.dir, eff["ref"]))
                        if os.path.isdir(p):
                            p = os.path.join(p, "sheet.json")
                        if os.path.abspath(p) not in seen and os.path.exists(p):
                            try:
                                todo.append(load_sheet(p))
                            except SheetError:
                                pass
    return out


def _tick_span(hf):
    """(from, through) of a tick file, from its end event (or its event dates)."""
    for raw in hf.events:
        t = raw.get("tick") if isinstance(raw, dict) else None
        if isinstance(t, dict) and t.get("end") and dates.is_valid(t.get("from")) \
                and dates.is_valid(t.get("through")):
            return t["from"], t["through"]
    ds = [r.get("date") for r in hf.events if isinstance(r, dict) and dates.is_valid(r.get("date"))]
    return (min(ds, key=dates.sort_key), max(ds, key=dates.sort_key)) if ds else (None, None)


def plan(sheet, after, sources=()):
    if not dates.is_valid(after):
        raise SheetError("undo: invalid date %r" % (after,))
    cal = sheet.calendar
    cut = cal.day(after, end=True)
    out = {"after": after, "files": [], "events": [], "conflicts": []}
    for s in tree(sheet):
        for hf in s.history:
            if hf.stem.startswith("tick-"):
                frm, thr = _tick_span(hf)
                if frm is None:
                    continue
                if cal.day(frm) > cut:
                    out["files"].append({"sheet": s.id, "path": hf.path, "events": list(hf.events)})
                elif cal.day(thr, end=True) > cut:
                    out["conflicts"].append("%s: %s ran %s to %s, across %s" % (
                        s.id, hf.rel, frm, thr, after))
            elif hf.stem in sources:
                keep, drop = [], []
                for raw in hf.events:
                    d = raw.get("date") if isinstance(raw, dict) else None
                    if dates.is_valid(d) and cal.day(d) > cut:
                        drop.append(raw)
                    else:
                        keep.append(raw)
                if drop:
                    out["events"].append({"sheet": s.id, "path": hf.path, "keep": keep,
                                          "drop": drop})
    if out["conflicts"]:
        raise SheetError("undo refused, nothing removed:\n  " + "\n  ".join(out["conflicts"])
                         + "\n  (undo to before that tick's start, or delete it by hand)")
    return out


def apply_plan(p):
    from .loader import json_load
    from .writer import write_atomic
    for f in p["events"]:
        with open(f["path"], encoding="utf-8") as fh:
            data = json_load(fh)
        data["events"] = f["keep"]
        write_atomic(f["path"], data)
    for f in p["files"]:
        os.remove(f["path"])
