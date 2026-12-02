#!/usr/bin/env python3
"""Event-sourced character sheets.

A character is resolved, not stored: a ledger of dated events
(``history/*.json``), folded up to a date, against a rules pack.

    sheet.py resolve SHEET [--at D] [--gm|--player] [--provenance on|off] [--compact]
                     [--summary] [--section NAME ...]
    sheet.py export SHEET [--at D] [--provenance on|off] [--key NAME]
    sheet.py validate SHEET [--at D] [--strict] [--ticks] [--json]
    sheet.py quote SHEET KEY [--by N] [--at D] [--json]
    sheet.py add SHEET KEY [--by N] [--cost N | --no-cost] --date D --source S ...
    sheet.py set SHEET KEY --to V [--cost N | --no-cost] --date D --source S ...
    sheet.py gain SHEET list.NAME --id ID [--name S] [--text S] [--set k=v ...] --date D --source S ...
    sheet.py edit SHEET TARGET [--id ID] --set k=v ... [--unset k ...] --date D --source S ...
    sheet.py retire SHEET TARGET [--id ID] --date D --source S ...
    sheet.py event SHEET --file PATH|- --source S [--date D]
    sheet.py tick SHEET --id ID [--from D] --to D [--occur NAME@D[:k=v]] [--itinerary F]
                 [--checkpoint day|week|month|skip] [--dry-run] [--json]
    sheet.py undo SHEET --after D [--source S ...] [--dry-run]
    sheet.py report SHEET [--inline|--lean|--md] [--at D] [--since TICKID] [--thread TEXT ...]
    sheet.py history SHEET [KEY] [--at D] [--json]
    sheet.py diff SHEET --from D --to D [--player] [--json]

SHEET is a sheet.json or its directory. stdout carries the artifact only;
warnings go to stderr. Exit 0 ok, 1 validate --strict with warnings, 2 fatal.
Guide: references/sheet-guide.md
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from sheetlib import (SheetError, export_js, load_sheet, quote, resolve_full,  # noqa: E402
                      run_fold, to_json)
from sheetlib import dates  # noqa: E402
from sheetlib.expr import normalise  # noqa: E402
from sheetlib.fold import NullSink, check_event  # noqa: E402
from sheetlib.loader import json_loads  # noqa: E402
from sheetlib import writer  # noqa: E402


# ------------------------------------------------------------------ io

def out(text):
    if not text.endswith("\n"):
        text += "\n"
    sys.stdout.buffer.write(text.encode("utf-8"))
    sys.stdout.buffer.flush()


def err(text):
    sys.stderr.buffer.write((text + "\n").encode("utf-8"))
    sys.stderr.buffer.flush()


def emit_warnings(warnings, quiet):
    if quiet:
        return
    for w in warnings:
        line = "sheet: warning [%s] %s" % (w["code"], w["message"])
        if w.get("ref"):
            line += " (%s)" % w["ref"]
        err(line)


def fmt(v):
    v = normalise(v)
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)
    if v is None:
        return "-"
    return str(v)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        err("sheet: error: %s" % message)
        err(self.format_usage().rstrip())
        sys.exit(2)


def date_arg(value):
    if not dates.is_valid(value):
        raise argparse.ArgumentTypeError(
            "invalid date %r (use YYYY, YYYY-MM or YYYY-MM-DD; prose dates are not accepted)"
            % value)
    return value


def number_arg(value):
    try:
        v = json_loads(value)
    except ValueError:
        v = None
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise argparse.ArgumentTypeError("not a number: %r" % value)
    return v


def kv_arg(value):
    if "=" not in value:
        raise argparse.ArgumentTypeError("expected k=v, got %r" % value)
    k, v = value.split("=", 1)
    try:
        v = json_loads(v)
    except ValueError:
        pass
    return k, v


def value_arg(value):
    try:
        return json_loads(value)
    except ValueError:
        return value


def rel(path):
    try:
        return os.path.relpath(path).replace(os.sep, "/")
    except ValueError:
        return path


# ------------------------------------------------------------------ commands

def cmd_resolve(a):
    from sheetlib.output import select_sections, summary
    sheet = load_sheet(a.sheet)
    view = "player" if a.player else "gm"
    doc, res = resolve_full(sheet, at=a.at, view=view, provenance=a.provenance == "on")
    if a.section:
        doc = select_sections(doc, a.section)
    out(summary(doc) if a.summary else to_json(doc, compact=a.compact))
    emit_warnings(res.warnings, a.quiet)
    return 0


def cmd_export(a):
    sheet = load_sheet(a.sheet)
    doc, res = resolve_full(sheet, at=a.at, view="player", provenance=a.provenance == "on")
    out(export_js(doc, a.sheet, at=a.at, key=a.key))
    emit_warnings(res.warnings, a.quiet)
    return 0


def cmd_validate(a):
    sheet = load_sheet(a.sheet)
    doc, res = resolve_full(sheet, at=a.at, view="gm")
    if a.ticks:
        from sheetlib.tick import check_ticks
        doc["warnings"].extend(check_ticks(sheet))
    anchors = doc["anchors"]
    if a.json:
        out(json.dumps({"at": a.at, "warnings": doc["warnings"], "anchors": anchors,
                        "notices": doc["notices"]}, ensure_ascii=False, indent=2))
    else:
        lines = ["%s at %s" % (sheet.id, a.at or "latest")]
        lines.append("warnings: %d" % len(doc["warnings"]))
        for w in doc["warnings"]:
            lines.append("  [%s] %s%s" % (w["code"], w["message"],
                                          " (%s)" % w["ref"] if w.get("ref") else ""))
        lines.append("anchors: %d" % len(anchors))
        for an in anchors:
            op = [k for k in ("at_least", "at_most", "is", "has") if k in an][0]
            lines.append("  [%s] %s %s %s %s (folded %s; %s %s)"
                         % ("ok" if an["satisfied"] else "UNSATISFIED", an["id"], an["key"], op,
                            fmt(an[op]), fmt(an["folded"]), an["date"],
                            (an.get("from") or [""])[0]))
        lines.append("notices: %d" % len(doc["notices"]))
        for n in doc["notices"]:
            lines.append("  [%s] %s%s" % (n["code"], n["message"],
                                          " (span %s)" % n["span"] if n.get("span") else ""))
        out("\n".join(lines))
    if a.strict and doc["warnings"]:
        return 1
    return 0


def cmd_quote(a):
    sheet = load_sheet(a.sheet)
    q = quote(sheet, a.key, by=a.by, at=a.at)
    if a.json:
        out(json.dumps(q, ensure_ascii=False, indent=2))
    elif not q["priced"]:
        out("%s %s→%s: no cost defined" % (q["key"], fmt(q["from"]), fmt(q["to"])))
    else:
        costs = [fmt(s["cost"]) for s in q["steps"]] or ["0"]
        out("%s %s→%s: %s = %s %s" % (q["key"], fmt(q["from"]), fmt(q["to"]),
                                       " + ".join(costs), fmt(q["total"]), q["currency"]))
    return 0


def _write(a, sheet, effects):
    path, _ = writer.glob_guard(sheet, a.source)
    ev = writer.make_event(a.date, a.source, effects, when=a.when, note=a.note, seq=a.seq,
                           gm_only=a.gm_only, free=a.free)
    fatal, probs = check_event(ev)
    if fatal or probs:
        raise SheetError("malformed event: %s" % "; ".join([fatal] if fatal else probs))
    if getattr(a, "autocost", True):
        ev = writer.autofill_cost(sheet, path, a.source, ev,
                                  cost=getattr(a, "cost", None),
                                  no_cost=getattr(a, "no_cost", False))
    return _finish(a, sheet, path, [ev])


def _finish(a, sheet, path, events):
    path, relpath, final = writer.append(sheet, a.source, events, dry_run=a.dry_run)
    head = ("DRY RUN " if a.dry_run else "") + rel(path)
    body = final[0] if len(final) == 1 else final
    out(head + "\n" + json.dumps(body, ensure_ascii=False, indent=2))
    after = writer.with_appended(sheet, path, final) if a.dry_run else load_sheet(a.sheet)
    res = run_fold(after)
    emit_warnings(res.warnings, a.quiet)
    return 0


def _meta(a):
    m = {}
    if getattr(a, "name", None):
        m["name"] = a.name
    if getattr(a, "group", None):
        m["group"] = a.group
    return m


def cmd_add(a):
    sheet = load_sheet(a.sheet)
    eff = {"add": a.key, "by": a.by}
    eff.update(_meta(a))
    return _write(a, sheet, [eff])


def cmd_set(a):
    sheet = load_sheet(a.sheet)
    eff = {"set": a.key, "to": a.to}
    eff.update(_meta(a))
    return _write(a, sheet, [eff])


def cmd_gain(a):
    sheet = load_sheet(a.sheet)
    if not a.target.startswith("list."):
        raise SheetError("gain needs a list.NAME target")
    entry = {}
    if a.name:
        entry["name"] = a.name
    if a.text:
        entry["text"] = a.text
    for k, v in a.set or []:
        entry[k] = v
    return _write(a, sheet, [{"gain": a.target, "id": a.id, "entry": entry}])


def cmd_edit(a):
    sheet = load_sheet(a.sheet)
    fields = {k: v for k, v in (a.set or [])}
    for k in a.unset or []:
        fields[k] = None
    if not fields:
        raise SheetError("edit needs --set or --unset")
    eff = {"edit": a.target}
    if a.id:
        eff["id"] = a.id
    eff["fields"] = fields
    a.autocost = False
    return _write(a, sheet, [eff])


def cmd_retire(a):
    sheet = load_sheet(a.sheet)
    eff = {"retire": a.target}
    if a.id:
        eff["id"] = a.id
    a.autocost = False
    return _write(a, sheet, [eff])


def cmd_event(a):
    sheet = load_sheet(a.sheet)
    writer.glob_guard(sheet, a.source)
    try:
        if a.file == "-":
            text = sys.stdin.buffer.read().decode("utf-8-sig")
        else:
            with open(a.file, encoding="utf-8-sig") as fh:
                text = fh.read()
        data = json_loads(text)
    except (OSError, ValueError) as exc:
        raise SheetError("cannot read events from %s: %s" % (a.file, exc))
    if isinstance(data, dict) and "events" in data:
        events = data["events"]
    elif isinstance(data, list):
        events = data
    else:
        events = [data]
    if not isinstance(events, list) or not events:
        raise SheetError("no events in %s" % a.file)
    problems = []
    final = []
    for i, ev in enumerate(events):
        if isinstance(ev, dict):
            ev = dict(ev)
            if "date" not in ev and a.date:
                ev["date"] = a.date
            ev.setdefault("source", a.source)
            for flag, key in ((a.when, "when"), (a.note, "note")):
                if flag and key not in ev:
                    ev[key] = flag
            if a.gm_only and "gm_only" not in ev:
                ev["gm_only"] = True
            if a.free and "free" not in ev:
                ev["free"] = a.free
            if a.seq is not None and "seq" not in ev:
                ev["seq"] = a.seq
        fatal, probs = check_event(ev)
        for p in ([fatal] if fatal else probs):
            problems.append("event %d: %s" % (i + 1, p))
        final.append(ev)
    if problems:
        raise SheetError("malformed events, nothing written:\n  " + "\n  ".join(problems))
    path, _ = writer.target_path(sheet, a.source)
    return _finish(a, sheet, path, final)


def _occurrences(a):
    from sheetlib.tick import TickError, parse_occur
    occ = [parse_occur(x) for x in a.occur or []]
    if a.itinerary:
        try:
            with open(a.itinerary, encoding="utf-8-sig") as fh:
                data = json_loads(fh.read())
        except (OSError, ValueError) as exc:
            raise SheetError("cannot read itinerary %s: %s" % (a.itinerary, exc))
        items = data.get("occurrences") if isinstance(data, dict) else data
        if not isinstance(items, list):
            raise SheetError("itinerary must be a list (or {\"occurrences\": [...]})")
        for i, it in enumerate(items):
            if not isinstance(it, dict) or not isinstance(it.get("occur"), str) \
                    or not dates.is_valid(it.get("date")):
                raise TickError("itinerary item %d needs occur and a date" % (i + 1))
            params = it.get("params") or {}
            if not isinstance(params, dict):
                raise TickError("itinerary item %d: params must be an object" % (i + 1))
            occ.append((it["occur"], it["date"], params))
    for name, date, _ in occ:
        if not dates.is_valid(date):
            raise TickError("occurrence %s: invalid date %r" % (name, date))
    return occ


def _tick_events(path, what):
    try:
        with open(path, encoding="utf-8-sig") as fh:
            data = json_loads(fh.read())
    except (OSError, ValueError) as exc:
        raise SheetError("%s: cannot read %s (%s)" % (what, rel(path), exc))
    evs = data.get("events") if isinstance(data, dict) else None
    if not isinstance(evs, list) or not all(isinstance(e, dict) for e in evs):
        raise SheetError("%s: %s is not a history file (an object with an events array)"
                         % (what, rel(path)))
    out_ = []
    for e in evs:  # a hand-edited tick file: odd metadata is shown as none, not a traceback
        t = e.get("tick")
        if t is not None:
            e = dict(e)
            if isinstance(t, dict):
                t = dict(t)
                for k in ("owed", "stopped"):
                    if k in t:
                        t[k] = [o for o in t[k] if isinstance(o, dict)] \
                            if isinstance(t[k], list) else []
                e["tick"] = t
            else:
                del e["tick"]
        out_.append(e)
    return out_


def _tick_resume(a, sheet):
    """--resume: the tick already exists → show what it wrote, change nothing."""
    path = os.path.join(sheet.dir, "history", "tick-%s.json" % a.id)
    if not os.path.exists(path):
        return None
    evs = _tick_events(path, "--resume")
    end = next((e["tick"] for e in reversed(evs) if isinstance(e.get("tick"), dict)
                and e["tick"].get("end")), {})
    if a.json:
        out(json.dumps({"tick": a.id, "resumed": True, "from": end.get("from"),
                        "through": end.get("through"), "file": rel(path),
                        "stopped": end.get("stopped", []), "requested": end.get("requested"),
                        "transitions": [e for e in evs if isinstance(e.get("tick"), dict)
                                        and e["tick"].get("kind") == "transition"],
                        "owed": end.get("owed", [])}, ensure_ascii=False, indent=2))
        return 0
    L = ["tick %s already written: %s → %s (%d events in %s)" % (
        a.id, end.get("from", "?"), end.get("through", "?"), len(evs), rel(path))]
    if end.get("stopped"):
        L.append("stopped early (asked for %s): %s" % (end.get("requested"), "; ".join(
            "%s%s" % (o.get("roll"), " [%s]" % o["entry"] if o.get("entry") else "")
            for o in end["stopped"])))
    for e in evs:
        if isinstance(e.get("tick"), dict) and e["tick"].get("kind") == "transition":
            L.append("  %s  %s" % (e["date"], e.get("when", "")))
    if end.get("owed"):
        L.append("rolls owed:")
        for o in end["owed"]:
            L.append("  %s  %s%s: %s" % (o.get("date"), o.get("roll"),
                                         " [%s]" % o["entry"] if o.get("entry") else "",
                                         o.get("message")))
    out("\n".join(L))
    return 0


def cmd_tick(a):
    from sheetlib.tick import Tick
    sheet = load_sheet(a.sheet)
    if a.resume:
        done = _tick_resume(a, sheet)
        if done is not None:
            return done
    t = Tick(sheet, a.id, a.to, start=a.from_, occurrences=_occurrences(a),
             checkpoint=a.checkpoint, stops=not a.no_stop)
    rep = t.run()
    plans = t.plan_writes()
    if not a.dry_run:
        t.write()
    if a.json:
        out(json.dumps({"tick": a.id, "from": t.cal.date(t.start), "through": t.cal.date(t.end),
                        "dry_run": a.dry_run, "files": [rel(p) for _, p, _ in plans],
                        "events": {s.name: s.out for s, _, _ in plans},
                        "flows": rep.flows, "overflow": rep.overflow,
                        "transitions": rep.transitions, "owed": rep.owed,
                        "hours": rep.hours, "assignments": rep.assignments,
                        "stocks": rep.stocks, "warnings": rep.warnings,
                        "stopped": t.stops, "requested": t.cal.date(t.requested),
                        "dropped_occurrences": getattr(rep, "dropped_occurrences", [])},
                       ensure_ascii=False, indent=2))
    else:
        out(_tick_text(a, t, rep, plans))
    emit_warnings(rep.warnings, a.quiet)
    return 0


def _tick_text(a, t, rep, plans):
    L = ["%stick %s: %s → %s (%d days)" % ("DRY RUN " if a.dry_run else "", a.id,
                                            t.cal.display(t.start), t.cal.display(t.end),
                                            t.end - t.start + 1)]
    for sim, path, _ in plans:
        L.append("  %s %s (%d events)" % ("would write" if a.dry_run else "wrote", rel(path),
                                         len(sim.out)))
    for name, stocks in rep.stocks.items():
        if stocks:
            L.append("stocks [%s]: %s" % (name, ", ".join("%s %s" % (k, fmt(v))
                                                         for k, v in stocks.items())))
    for name, flows in rep.flows.items():
        short = {f: s for f, s in flows.items() if s["short_days"] > 1e-9}
        if short:
            L.append("short [%s]: %s" % (name, ", ".join(
                "%s %s of %d runs" % (f, fmt(round(s["short_days"], 2)), s["runs"])
                for f, s in short.items())))
    for name, ov in rep.overflow.items():
        L.append("overflow [%s]: %s" % (name, ", ".join(
            "%s %s" % (k, fmt(round(v, 2))) for k, v in ov.items())))
    for name, caps in rep.hours.items():
        for cap, provs in caps.items():
            L.append("hours [%s] %s: %s" % (name, cap, "; ".join(
                "%s %s" % (p, ", ".join("%s %s" % (f, fmt(round(h, 2))) for f, h in per.items()))
                for p, per in provs.items())))
    for tr in rep.transitions:
        L.append("  %s  %s/%s %s" % (tr["date"], tr["list"], tr["entry"], tr["transition"]))
    if t.stops:
        L.append("STOPPED at %s (asked for %s): a decision is due. Decide, write it dated %s "
                 "or later, then tick again." % (t.cal.date(t.end), t.cal.date(t.requested),
                                                  t.cal.date(t.end + 1)))
        for o in t.stops:
            L.append("  %s%s: %s" % (o["roll"], " [%s]" % o["entry"] if o.get("entry") else "",
                                     o["message"]))
    for o in getattr(rep, "dropped_occurrences", []):
        L.append("not reached (tick again to fire it): %s@%s" % (o[0], o[1]))
    if rep.owed:
        L.append("rolls owed (roll these now):")
        for o in rep.owed:
            L.append("  %s  %s%s: %s" % (o["date"], o["roll"],
                                         " [%s]" % o["entry"] if o.get("entry") else "",
                                         o["message"]))
    return "\n".join(L)


def cmd_report(a):
    from sheetlib.report import render, render_lean, render_md
    sheet = load_sheet(a.sheet)
    doc, res = resolve_full(sheet, at=a.at, view="gm")
    since = None
    if a.since:
        path = os.path.join(sheet.dir, "history", "tick-%s.json" % a.since)
        since = _tick_events(path, "--since %s" % a.since)
    threads = a.thread or []
    if a.md:
        out(render_md(res, since=since, threads=threads).rstrip("\n"))
    elif a.lean:
        out(render_lean(res, since=since, threads=threads))
    else:
        out(render(res, inline=a.inline, since=since, threads=threads))
    emit_warnings(res.warnings, a.quiet)
    return 0


def cmd_undo(a):
    from sheetlib import undo
    sheet = load_sheet(a.sheet)
    p = undo.plan(sheet, a.after, a.source)
    head = "DRY RUN " if a.dry_run else ""
    L = ["%sundo after %s: %d tick file(s), %d event(s) from %s" % (
        head, a.after, len(p["files"]), sum(len(f["drop"]) for f in p["events"]),
        ", ".join(a.source) or "no sources")]
    for f in p["files"]:
        L.append("tick file %s (%d events):" % (rel(f["path"]), len(f["events"])))
        L.extend("  " + json.dumps(e, ensure_ascii=False) for e in f["events"])
    for f in p["events"]:
        L.append("from %s:" % rel(f["path"]))
        L.extend("  " + json.dumps(e, ensure_ascii=False) for e in f["drop"])
    if not p["files"] and not p["events"]:
        L.append("(nothing to remove)")
    out("\n".join(L))  # printed before anything is removed: the transcript is the backup
    if not a.dry_run:
        undo.apply_plan(p)
    return 0


def _touches(eff, key):
    for op in ("set", "add", "gain", "edit", "retire", "anchor"):
        t = eff.get(op)
        if isinstance(t, str) and (t == key or t.startswith(key + ".") or key.startswith(t + ".")):
            return True
    for op in ("start", "end"):
        if eff.get(op) == key or eff.get("id") == key and op in eff:
            return True
    return False


def cmd_history(a):
    sheet = load_sheet(a.sheet)
    res = run_fold(sheet, at=a.at, sink=NullSink())
    rows = []
    for e in res.events:
        effs = e.effects
        if a.key and not any(_touches(x, a.key) for x in effs):
            continue
        rows.append(e)
    if a.json:
        items = []
        for e in rows:
            item = {"ref": e.ref}
            item.update(e.raw)
            items.append(item)
        out(json.dumps(items, ensure_ascii=False, indent=2))
    else:
        lines = []
        for e in rows:
            effs = "; ".join(json.dumps(x, ensure_ascii=False) for x in e.effects)
            lines.append("%s  %s  %s  %s" % (e.date, e.ref, e.when or "-", effs))
        out("\n".join(lines) if lines else "(no events)")
    return 0


def cmd_diff(a):
    sheet = load_sheet(a.sheet)
    view = "player" if a.player else "gm"
    d1, _ = resolve_full(sheet, at=a.from_, view=view)
    d2, _ = resolve_full(sheet, at=a.to, view=view)
    v1, v2 = d1["values"], d2["values"]
    changed = {k: [v1[k], v2[k]] for k in v2 if k in v1 and v1[k] != v2[k]}
    added = {k: v2[k] for k in v2 if k not in v1}
    removed = {k: v1[k] for k in v1 if k not in v2}
    dchanged = {k: [d1["derived"].get(k), v] for k, v in d2["derived"].items()
                if d1["derived"].get(k) != v}
    lists = {}
    for name in list(dict.fromkeys(list(d1["lists"]) + list(d2["lists"]))):
        ids1 = [e["id"] for e in d1["lists"].get(name, [])]
        ids2 = [e["id"] for e in d2["lists"].get(name, [])]
        g = [i for i in ids2 if i not in ids1]
        r = [i for i in ids1 if i not in ids2]
        if g or r:
            lists[name] = {"gained": g, "retired": r}
    s1 = {s["id"]: s for s in d1["spans"]}
    started = [s["id"] for s in d2["spans"] if s["id"] not in s1]
    ended = [s["id"] for s in d2["spans"] if not s["open"]
             and (s["id"] not in s1 or s1[s["id"]]["open"])]
    report = {"from": a.from_, "to": a.to, "view": view,
              "values": {"changed": changed, "added": added, "removed": removed},
              "derived": dchanged, "lists": lists,
              "spans": {"started": started, "ended": ended}}
    if a.json:
        out(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    lines = ["diff %s → %s (%s view)" % (a.from_, a.to, view)]
    if changed or added or removed:
        lines.append("values:")
        for k, (x, y) in changed.items():
            lines.append("  ~ %s: %s → %s" % (k, fmt(x), fmt(y)))
        for k, v in added.items():
            lines.append("  + %s: %s" % (k, fmt(v)))
        for k, v in removed.items():
            lines.append("  - %s (was %s)" % (k, fmt(v)))
    if dchanged:
        lines.append("derived:")
        for k, (x, y) in dchanged.items():
            lines.append("  ~ %s: %s → %s" % (k, fmt(x), fmt(y)))
    if lists:
        lines.append("lists:")
        for name, ch in lists.items():
            for i in ch["gained"]:
                lines.append("  + %s/%s" % (name, i))
            for i in ch["retired"]:
                lines.append("  - %s/%s" % (name, i))
    if started or ended:
        lines.append("spans:")
        for i in started:
            lines.append("  started %s" % i)
        for i in ended:
            lines.append("  ended %s" % i)
    if len(lines) == 1:
        lines.append("(no changes)")
    out("\n".join(lines))
    return 0


# ------------------------------------------------------------------ parser

def build_parser():
    p = Parser(prog="sheet.py", description="Event-sourced character sheets "
               "(guide: references/sheet-guide.md)")
    sub = p.add_subparsers(dest="cmd", parser_class=Parser)
    sub.required = True

    def base(name, help_):
        sp = sub.add_parser(name, help=help_)
        sp.add_argument("sheet", metavar="SHEET", help="sheet.json or its directory")
        sp.add_argument("--quiet", action="store_true", help="suppress warnings on stderr")
        return sp

    def writer_flags(sp, date_required=True):
        sp.add_argument("--date", type=date_arg, required=date_required,
                        help="event date (YYYY[-MM[-DD]])")
        sp.add_argument("--source", required=True, help="history file stem (s03 → history/s03.json)")
        sp.add_argument("--when", help="freeform in-world label")
        sp.add_argument("--note")
        sp.add_argument("--seq", type=int)
        sp.add_argument("--gm-only", action="store_true")
        sp.add_argument("--free", metavar="REASON", help="reason no cost is paid")
        sp.add_argument("--dry-run", action="store_true")

    def cost_flags(sp):
        g = sp.add_mutually_exclusive_group()
        g.add_argument("--cost", type=number_arg, help="override the auto-filled cost")
        g.add_argument("--no-cost", action="store_true", help="append no payment")

    sp = base("resolve", "resolved JSON to stdout")
    sp.add_argument("--at", type=date_arg)
    g = sp.add_mutually_exclusive_group()
    g.add_argument("--gm", action="store_true", help="GM view (default)")
    g.add_argument("--player", action="store_true", help="player view (gm_only stripped)")
    sp.add_argument("--provenance", choices=("on", "off"), default="on")
    sp.add_argument("--compact", action="store_true")
    sp.add_argument("--summary", action="store_true", help="short human-readable text instead of JSON")
    sp.add_argument("--section", action="append", metavar="NAME",
                    help="only this part (repeatable): a shape group/section, a list, values, "
                         "derived, spans, mounts, notices, warnings")
    sp.set_defaults(func=cmd_resolve)

    sp = base("export", "player-view JS fragment (DATA.sheet = ...)")
    sp.add_argument("--at", type=date_arg)
    sp.add_argument("--provenance", choices=("on", "off"), default="on")
    sp.add_argument("--key", help="assign DATA.sheets[KEY] instead of DATA.sheet")
    sp.set_defaults(func=cmd_export)

    sp = base("validate", "warnings, anchors and notices")
    sp.add_argument("--at", type=date_arg)
    sp.add_argument("--strict", action="store_true", help="exit 1 if any warning")
    sp.add_argument("--ticks", action="store_true",
                    help="also replay every tick and warn tick-drift where flows changed")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_validate)

    sp = base("quote", "cost of raising a trait")
    sp.add_argument("key", metavar="KEY")
    sp.add_argument("--by", type=int, default=1)
    sp.add_argument("--at", type=date_arg)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_quote)

    sp = base("add", "append an add event (cost auto-filled)")
    sp.add_argument("key", metavar="KEY")
    sp.add_argument("--by", type=number_arg, default=1)
    sp.add_argument("--name")
    sp.add_argument("--group")
    cost_flags(sp)
    writer_flags(sp)
    sp.set_defaults(func=cmd_add)

    sp = base("set", "append a set event (cost auto-filled for raises)")
    sp.add_argument("key", metavar="KEY")
    sp.add_argument("--to", type=value_arg, required=True,
                    help="new value (JSON: 3, \"text\", {...}; bare words are text)")
    sp.add_argument("--name")
    sp.add_argument("--group")
    cost_flags(sp)
    writer_flags(sp)
    sp.set_defaults(func=cmd_set)

    sp = base("gain", "append a list gain event")
    sp.add_argument("target", metavar="list.NAME")
    sp.add_argument("--id", required=True)
    sp.add_argument("--name")
    sp.add_argument("--text")
    sp.add_argument("--set", type=kv_arg, action="append", metavar="k=v")
    cost_flags(sp)
    writer_flags(sp)
    sp.set_defaults(func=cmd_gain)

    sp = base("edit", "append an edit event")
    sp.add_argument("target", metavar="TARGET")
    sp.add_argument("--id")
    sp.add_argument("--set", type=kv_arg, action="append", metavar="k=v")
    sp.add_argument("--unset", action="append", metavar="k")
    writer_flags(sp)
    sp.set_defaults(func=cmd_edit)

    sp = base("retire", "append a retire event")
    sp.add_argument("target", metavar="TARGET")
    sp.add_argument("--id")
    writer_flags(sp)
    sp.set_defaults(func=cmd_retire)

    sp = base("event", "append event(s) from a JSON file or stdin")
    sp.add_argument("--file", required=True, metavar="PATH|-")
    writer_flags(sp, date_required=False)
    sp.set_defaults(func=cmd_event)

    sp = base("tick", "advance time: run flows, write checkpoints to history/tick-ID.json")
    sp.add_argument("--id", required=True, help="tick id (file history/tick-ID.json)")
    sp.add_argument("--from", dest="from_", type=date_arg,
                    help="first day (default: the day after the last tick)")
    sp.add_argument("--to", type=date_arg, required=True, help="last day (a month = its last day)")
    sp.add_argument("--occur", action="append", metavar="NAME@DATE[:k=v,...]")
    sp.add_argument("--itinerary", metavar="FILE", help="JSON list of {occur, date, params}")
    sp.add_argument("--checkpoint", choices=("day", "week", "month", "skip"), default="month")
    sp.add_argument("--resume", action="store_true",
                    help="if tick-ID already exists, show what it wrote instead of refusing")
    sp.add_argument("--no-stop", action="store_true",
                    help="run through rolls/transitions marked stop (still listed as owed)")
    sp.add_argument("--dry-run", action="store_true")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_tick)

    sp = base("report", "HTML status page declared by the pack's shape report block")
    mode = sp.add_mutually_exclusive_group()
    mode.add_argument("--inline", action="store_true",
                      help="the full HTML fragment for a chat widget host (banner and all art)")
    mode.add_argument("--lean", action="store_true",
                      help="a small widget fragment: no banner, divider, meter or column art")
    mode.add_argument("--md", action="store_true",
                      help="short markdown for a chat reply (no HTML, no art)")
    sp.add_argument("--at", type=date_arg)
    sp.add_argument("--since", metavar="TICKID", help="add what that tick owed and did")
    sp.add_argument("--thread", action="append", metavar="TEXT", help="an open thread to list")
    sp.set_defaults(func=cmd_report)

    sp = base("undo", "remove events written after a date (rerolled turns), across the tree")
    sp.add_argument("--after", type=date_arg, required=True, metavar="D")
    sp.add_argument("--source", action="append", default=[], metavar="S",
                    help="history file stem whose later events go (repeatable); ticks that "
                         "started after D always go")
    sp.add_argument("--dry-run", action="store_true")
    sp.set_defaults(func=cmd_undo)

    sp = base("history", "fold-ordered events")
    sp.add_argument("key", metavar="KEY", nargs="?")
    sp.add_argument("--at", type=date_arg)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_history)

    sp = base("diff", "changes between two dates")
    sp.add_argument("--from", dest="from_", type=date_arg, required=True)
    sp.add_argument("--to", type=date_arg, required=True)
    sp.add_argument("--player", action="store_true")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_diff)
    return p


def main(argv=None):
    parser = build_parser()
    a = parser.parse_args(argv)
    try:
        return a.func(a)
    except SheetError as exc:
        err("sheet: error: %s" % exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())
