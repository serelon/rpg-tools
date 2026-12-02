"""Undo: take back what was written after a date (rerolled turns).

``plan(sheet, after, sources)`` covers the sheet and every sheet ever mounted under it:

* events of the named sources (``history/<source>.json``) dated after ``after``
  (an event's date counts from the start of its period: ``0005-03`` is the 1st);
* whole tick files whose tick started after ``after``.

Anything it can't be sure of is a **conflict**, and a conflict removes nothing anywhere:
a tick that started on or before ``after`` but ran past it; a tick file without a readable
end event; a tick that another sheet ran (undo it from there, so the whole tick goes);
a mounted sheet that fails to load. A source no sheet in the tree has is an error.

``apply_plan`` stages every rewritten file first, then swaps them all in and removes the
tick files, so a failure while staging changes nothing. Print the plan before applying:
it is the backup. This is the one deliberate exception to "writers only append".
"""
import os

from . import dates
from .expr import SheetError


def tree(sheet):
    """The sheet and every sheet mounted under it at any date (each once). A mounted
    sheet that can't be loaded is a conflict: undo must see the whole tree."""
    from .loader import load_sheet
    out, seen, todo, problems = [], set(), [sheet], []
    while todo:
        s = todo.pop(0)
        real = os.path.realpath(s.path)  # a symlinked alias is the same ledger
        if real in seen:
            continue
        seen.add(real)
        out.append(s)
        for hf in s.history:
            for raw in hf.events:
                for eff in (raw.get("effects") or []) if isinstance(raw, dict) else []:
                    if isinstance(eff, dict) and "mount" in eff and isinstance(eff.get("ref"), str):
                        p = os.path.normpath(os.path.join(s.dir, eff["ref"]))
                        if os.path.isdir(p):
                            p = os.path.join(p, "sheet.json")
                        p = os.path.abspath(p)
                        if os.path.realpath(p) in seen or any(
                                os.path.realpath(t.path) == os.path.realpath(p) for t in todo):
                            continue
                        try:
                            todo.append(load_sheet(p))
                        except SheetError as exc:
                            problems.append("%s mounts %s, which can't be loaded (%s)"
                                            % (s.id, eff["ref"], exc))
    return out, problems


def _end(hf):
    for raw in reversed(hf.events):
        t = raw.get("tick") if isinstance(raw, dict) else None
        if isinstance(t, dict) and t.get("end") and dates.is_valid(t.get("from")) \
                and dates.is_valid(t.get("through")):
            return t
    return None


def plan(sheet, after, sources=()):
    if not dates.is_valid(after):
        raise SheetError("undo: invalid date %r" % (after,))
    cal = sheet.calendar
    cut = cal.day(after, end=True)
    sheets, conflicts = tree(sheet)
    out = {"after": after, "files": [], "events": [], "conflicts": conflicts}
    from .loader import unreadable
    for s in sheets:
        for m in unreadable(s):
            conflicts.append("%s: %s (undo can't see what it holds)" % (s.id, m))
    found = set()
    for s in sheets:
        for hf in s.history:
            if hf.stem.startswith("tick-"):
                t = _end(hf)
                if t is None:
                    out["conflicts"].append("%s: %s has no readable end event (can't tell its "
                                            "span; check it by hand)" % (s.id, hf.rel))
                    continue
                if cal.day(t["from"]) <= cut:
                    if cal.day(t["through"], end=True) > cut:
                        out["conflicts"].append("%s: %s ran %s to %s, across %s (undo to "
                                                "before its start)" % (s.id, hf.rel, t["from"],
                                                                       t["through"], after))
                    continue
                root = t.get("root")
                if root is None:  # written before ticks recorded their root sheet
                    if s.path == sheet.path:
                        root = "."  # shortcut: assume own; undo old tree ticks from the top
                    elif any(h.stem == hf.stem for h in sheet.history):
                        root = os.path.relpath(sheet.dir, s.dir)  # the undo sheet ran it too
                    else:
                        out["conflicts"].append("%s: %s predates root tracking and the sheet "
                                                "undo runs on has no part of it; undo from the "
                                                "sheet that ran it" % (s.id, hf.rel))
                        continue
                ran_by = os.path.realpath(os.path.join(s.dir, root))
                # a stored path goes stale when a folder moves: the undo sheet's own part of
                # the same tick, run from itself, settles who ran it
                own = root not in (None, ".") and any(h.stem == hf.stem and (_end(h) or {}).get("root") in (None, ".")
                          for h in sheet.history)
                if ran_by != os.path.realpath(sheet.dir) and not own:
                    out["conflicts"].append("%s: %s was run from %s; undo from there so the "
                                            "whole tick goes" % (s.id, hf.rel, root))
                    continue
                out["files"].append({"sheet": s.id, "path": hf.path, "events": list(hf.events)})
            elif hf.stem in sources:
                found.add(hf.stem)
                keep, drop = [], []
                for raw in hf.events:
                    d = raw.get("date") if isinstance(raw, dict) else None
                    (drop if dates.is_valid(d) and cal.day(d) > cut else keep).append(raw)
                if drop:
                    out["events"].append({"sheet": s.id, "path": hf.path, "keep": keep,
                                          "drop": drop})
    ticks = [x for x in sources if x.startswith("tick-")]
    if ticks:
        raise SheetError("undo: %s: tick files aren't sources; a tick goes whole by --after alone "
                         "(undo after the day before it started)" % ", ".join(ticks))
    missing = [x for x in sources if x not in found]
    if missing:
        raise SheetError("undo: no history file %s in this sheet or its mounts"
                         % ", ".join("%s.json" % m for m in missing))
    if out["conflicts"]:
        raise SheetError("undo refused, nothing removed:\n  " + "\n  ".join(out["conflicts"]))
    return out


def apply_plan(p):
    import json
    from .loader import json_load
    staged = []
    try:
        for f in p["events"]:
            with open(f["path"], encoding="utf-8-sig") as fh:
                data = json_load(fh)
            data["events"] = f["keep"]
            tmp = f["path"] + ".undo-tmp"
            with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            staged.append((tmp, f["path"]))
    except (OSError, ValueError) as exc:
        for tmp, _ in staged:
            try:
                os.remove(tmp)
            except OSError:
                pass
        raise SheetError("undo: nothing changed, staging failed: %s" % exc)
    for tmp, path in staged:
        os.replace(tmp, path)
    for f in p["files"]:
        os.remove(f["path"])
