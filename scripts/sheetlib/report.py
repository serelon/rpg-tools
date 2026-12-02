"""``sheet.py report``: a status page whose content the pack declares in its shape
(``"report": {...}``) and the engine renders, generically.

    "report": {
      "summary": EXPR,                       # one sentence; the hidden h2 screen readers get
      "header": EXPR,
      "cards":  [{"label": TEXT, "value": EXPR, "sub": EXPR, "tone": EXPR}],
      "meters": [{"label": TEXT, "value": EXPR, "max": EXPR, "color": "#1baf7a", "text": EXPR,
                  "marks": [{"at": EXPR, "label": EXPR, "tone": EXPR, "style": "dashed"}]}],
      "columns": [{"title": TEXT, "icon": NAME, "list": LIST, "where": EXPR, "order": EXPR,
                   "limit": N, "text": EXPR, "badge": EXPR, "tone": EXPR},
                  {"title": TEXT, "icon": NAME, "owed": true}],
      "since": true,
      "buttons": [{"label": TEXT, "prompt": TEXT}]}

A card or meter whose value is ``null`` is left out. Tones: success, warning, danger,
accent (anything else is plain). ``--inline`` gives an HTML fragment for a chat widget
host (its CSS variables, no document wrapper); without it, a whole page with defaults.
Every value is HTML-escaped.
"""
import html
import secrets
import json
import os

from . import art as artlib
from .expr import SheetError, compile_slot, is_number, normalise, round_half

TONES = ("success", "warning", "danger", "accent")
_CARD = ("label", "value", "sub", "tone", "art")
_METER = ("label", "value", "max", "color", "text", "marks", "art")
_MARK = ("at", "label", "tone", "style")
_COLUMN = ("title", "icon", "list", "where", "order", "limit", "text", "badge", "tone", "owed",
           "art")


def _keys(d, allowed, site):
    if not isinstance(d, dict):
        raise SheetError("%s must be an object" % site)
    bad = [k for k in d if k not in allowed]
    if bad:
        raise SheetError("%s: unknown key(s) %s" % (site, ", ".join(sorted(bad))))


def compile_report(r, model):
    """Validate + compile ``shape.report`` (fatal on bad input, like the rest of a pack)."""
    site = "shape.report"
    _keys(r, ("summary", "header", "cards", "meters", "columns", "since", "buttons", "art",
              "banner", "divider"), site)
    names = r.get("art") or {}
    if not isinstance(names, dict) or not all(isinstance(v, str) for v in names.values()):
        raise SheetError("%s.art must map names to SVG text or .svg paths" % site)
    ref = lambda v, s: _art_ref(v, s, names)  # noqa: E731
    out = {"art": dict(names), "banner": ref(r.get("banner"), site + ".banner"),
           "divider": ref(r.get("divider"), site + ".divider"),
           "summary": compile_slot(r.get("summary"), site + ".summary"),
           "header": compile_slot(r.get("header"), site + ".header"),
           "since": bool(r.get("since")), "cards": [], "meters": [], "columns": [],
           "buttons": []}
    for i, c in enumerate(r.get("cards") or []):
        s = "%s.cards[%d]" % (site, i)
        _keys(c, _CARD, s)
        out["cards"].append({"label": str(c.get("label", "")), "art": ref(c.get("art"), s + ".art"),
                             **{k: compile_slot(c.get(k), "%s.%s" % (s, k))
                                for k in ("value", "sub", "tone")}})
    for i, m in enumerate(r.get("meters") or []):
        s = "%s.meters[%d]" % (site, i)
        _keys(m, _METER, s)
        marks = []
        for j, mk in enumerate(m.get("marks") or []):
            s2 = "%s.marks[%d]" % (s, j)
            _keys(mk, _MARK, s2)
            if mk.get("style", "solid") not in ("solid", "dashed"):
                raise SheetError("%s.style must be solid or dashed" % s2)
            marks.append({"style": mk.get("style", "solid"),
                          **{k: compile_slot(mk.get(k), "%s.%s" % (s2, k))
                             for k in ("at", "label", "tone")}})
        out["meters"].append({"label": str(m.get("label", "")), "color": _color(m.get("color"), s),
                              "art": ref(m.get("art"), s + ".art"),
                              "marks": marks,
                              **{k: compile_slot(m.get(k), "%s.%s" % (s, k))
                                 for k in ("value", "max", "text")}})
    for i, c in enumerate(r.get("columns") or []):
        s = "%s.columns[%d]" % (site, i)
        _keys(c, _COLUMN, s)
        if not c.get("owed") and c.get("list") not in model.lists:
            raise SheetError("%s needs owed: true or a declared list" % s)
        lim = c.get("limit", 6)
        if isinstance(lim, bool) or not isinstance(lim, int) or lim < 1:
            raise SheetError("%s.limit must be a positive whole number" % s)
        out["columns"].append({"title": str(c.get("title", "")), "icon": _icon(c.get("icon"), s),
                               "art": ref(c.get("art"), s + ".art"),
                               "list": c.get("list"), "owed": bool(c.get("owed")), "limit": lim,
                               **{k: compile_slot(c.get(k), "%s.%s" % (s, k))
                                  for k in ("where", "order", "text", "badge", "tone")}})
    for i, b in enumerate(r.get("buttons") or []):
        s = "%s.buttons[%d]" % (site, i)
        _keys(b, ("label", "prompt"), s)
        if not isinstance(b.get("label"), str) or not isinstance(b.get("prompt"), str):
            raise SheetError("%s needs label and prompt text" % s)
        out["buttons"].append({"label": b["label"], "prompt": b["prompt"]})
    return out


def _art_ref(v, site, names):
    """``"name"`` or ``{"use": name, "vars": {k: EXPR}, "width": N, "height": N}``."""
    if v is None:
        return None
    if isinstance(v, str):
        v = {"use": v}
    if not isinstance(v, dict):
        raise SheetError("%s must be an art name or {use, vars, width, height}" % site)
    _keys(v, ("use", "vars", "width", "height"), site)
    if v.get("use") not in names:
        raise SheetError("%s: no art named %r in report.art" % (site, v.get("use")))
    for k in ("width", "height"):
        if k in v and (isinstance(v[k], bool) or not is_number(v[k]) or v[k] <= 0):
            raise SheetError("%s.%s must be a positive number" % (site, k))
    vs = v.get("vars") or {}
    if not isinstance(vs, dict):
        raise SheetError("%s.vars must be an object" % site)
    bad = [k for k in vs if not artlib._VAR.fullmatch("{%s}" % k)]
    if bad:  # the art's {name} placeholders are lowercase: these could never fill
        raise SheetError("%s.vars: %s: names are lowercase letters, digits and _"
                         % (site, ", ".join(sorted(map(str, bad)))))
    return {"use": v["use"], "width": v.get("width"), "height": v.get("height"),
            "vars": {k: compile_slot(x, "%s.vars.%s" % (site, k)) for k, x in vs.items()}}


def load_art(report, shape_files):
    """Resolve report.art (inline SVG or a path relative to the shape file declaring it)
    into sanitised roots. Called by the loader, which knows the shape files."""
    from .loader import read_json
    roots = {}
    for name, val in report["art"].items():
        site = "shape.report.art.%s" % name
        if val.lstrip().startswith("<"):
            text = val
        else:
            base = None
            for p in reversed(shape_files):
                if name in ((read_json(p, "shape").get("report") or {}).get("art") or {}):
                    base = os.path.dirname(p)
                    break
            path = os.path.normpath(os.path.join(base or ".", val))
            try:
                with open(path, encoding="utf-8-sig") as fh:
                    text = fh.read(artlib.MAX_BYTES + 1)
            except (OSError, ValueError) as exc:  # missing, or not UTF-8
                raise SheetError("%s: cannot read %s (%s)" % (site, path, exc))
        roots[name] = artlib.sanitise(text, site)
    report["art_roots"] = roots


def _color(c, site):
    if c is None:
        return "#1baf7a"
    if not (isinstance(c, str) and len(c) in (4, 7) and c[0] == "#"
            and all(ch in "0123456789abcdefABCDEF" for ch in c[1:])):
        raise SheetError("%s.color must be a hex colour like #1baf7a" % site)
    return c


def _icon(name, site):
    if name is None:
        return None
    if not isinstance(name, str) or not name.replace("-", "").isalnum() or name.endswith("-filled"):
        raise SheetError("%s.icon must be a Tabler outline icon name" % site)
    return name


# ------------------------------------------------------------------ render

def esc(v):
    return html.escape("" if v is None else str(v), quote=True)


def _txt(v):
    v = normalise(v)
    if isinstance(v, float):
        v = round_half(v)
    return "" if v is None else str(v)


class Ctx:
    def __init__(self, res, salt=""):
        self.res = res
        # random per render: two reports of one sheet on one page (before and after a
        # tick, say) must never share ids, or one's url(#...) paints with the other's defs
        self.prefix = "sr" + secrets.token_hex(4)
        self.uses = 0

    def art(self, ref, extra=None, height=None, site="report.art"):
        """Inline SVG for one use of a pack art piece (or "")."""
        if not ref:
            return ""
        roots = self.res.model.report.get("art_roots") or {}
        vals = dict(extra or {})
        for k, slot in ref["vars"].items():
            vals[k] = self.ev(slot, site="%s.vars.%s" % (site, k))
        self.uses += 1
        return artlib.render(roots[ref["use"]], "%s-%d" % (self.prefix, self.uses), vals,
                             ref.get("width"), ref.get("height") or height)

    def ev(self, slot, local=None, site="report"):
        if slot is None:
            return None
        return self.res.engine.ev(self.res.aenv, slot, local or {}, site)


def _tone(t):
    return t if t in TONES else None


def _badge(text, tone):
    t = _tone(tone)
    bg = "var(--bg-%s)" % t if t else "var(--bg-neutral)"
    fg = "var(--text-%s)" % t if t else "var(--text-secondary)"
    return ('<span style="font-size:11px;padding:1px 7px;border-radius:var(--radius);'
            'background:%s;color:%s;white-space:nowrap">%s</span>' % (bg, fg, esc(text)))


def render(res, inline=True, since=None, threads=()):
    """``since``: the events of the --since tick file (its owed rolls, transitions)."""
    rep = res.model.report
    if rep is None:
        raise SheetError("this pack's shape has no report block")
    c = Ctx(res, salt=json.dumps([since and len(since), list(threads)]))
    owed = []
    if since:
        end = next((e["tick"] for e in reversed(since) if isinstance(e.get("tick"), dict)
                    and e["tick"].get("end")), {})
        owed = list(end.get("owed") or [])
    parts = []
    summ = c.ev(rep["summary"], site="report.summary")
    parts.append('<h2 class="sr-only">%s</h2>' % esc(summ))
    banner = c.art(rep["banner"], site="report.banner")
    if banner:
        parts.append('<div style="margin-bottom:8px">%s</div>' % banner)
    head = c.ev(rep["header"], site="report.header")
    if head not in (None, ""):
        parts.append('<p style="margin:0 0 12px;font-size:13px;color:var(--text-secondary)">%s</p>'
                     % esc(head))
    head_n = len(parts)
    cards = []
    for i, cd in enumerate(rep["cards"]):
        v = c.ev(cd["value"], site="report.cards[%d].value" % i)
        if v is None:
            continue
        sub = c.ev(cd["sub"], site="report.cards[%d].sub" % i)
        tone = _tone(c.ev(cd["tone"], site="report.cards[%d].tone" % i))
        col = "var(--text-%s)" % tone if tone else "var(--text-primary)"
        fig = c.art(cd["art"], {"value": v}, height=28, site="report.cards[%d].art" % i)
        cards.append(
            '<div style="background:var(--bg-neutral);border-radius:12px;padding:10px 12px">%s'
            '<div style="font-size:13px;color:var(--text-secondary)">%s</div>'
            '<div style="font-size:24px;font-weight:500;color:%s">%s</div>%s</div>'
            % ('<div style="float:right">%s</div>' % fig if fig else "",
               esc(cd["label"]), col, esc(_txt(v)),
               '<div style="font-size:12px;color:var(--text-muted)">%s</div>' % esc(sub)
               if sub not in (None, "") else ""))
    if cards:
        parts.append('<div style="display:grid;grid-template-columns:repeat(auto-fit,'
                     'minmax(140px,1fr));gap:8px;margin-bottom:12px">%s</div>' % "".join(cards))
    for i, m in enumerate(rep["meters"]):
        s = "report.meters[%d]" % i
        v, mx = c.ev(m["value"], site=s + ".value"), c.ev(m["max"], site=s + ".max")
        if v is None:
            continue
        if not (is_number(v) and is_number(mx) and mx > 0):
            res.sink.expr_error(s, "meter needs a number value and a positive max")
            continue
        pct = lambda x: max(0.0, min(100.0, 100.0 * x / mx))  # noqa: E731
        marks = []
        labelled = False
        for j, mk in enumerate(m["marks"]):
            at = c.ev(mk["at"], site="%s.marks[%d].at" % (s, j))
            if not is_number(at):
                continue
            tone = _tone(c.ev(mk["tone"], site="%s.marks[%d].tone" % (s, j)))
            col = "var(--text-%s)" % tone if tone else "var(--text-primary)"
            lab = c.ev(mk["label"], site="%s.marks[%d].label" % (s, j))
            marks.append('<div title="%s" style="position:absolute;top:-3px;bottom:-3px;left:%.1f%%;'
                          'border-left:2px %s %s"></div>'
                          % (esc(lab), pct(at), mk["style"], col))
            if lab not in (None, ""):
                labelled = True
                marks.append('<div style="position:absolute;top:calc(100%% + 6px);left:%.1f%%;transform:'
                              'translateX(-50%%);font-size:11px;color:var(--text-muted);'
                              'white-space:nowrap">%s</div>' % (pct(at), esc(lab)))
        text = c.ev(m["text"], site=s + ".text")
        if m["art"]:  # the pack's shape fills instead of a bar: {value} {max} {pct}
            # (the marks still draw, over the art, at the same share of its width)
            parts.append('<div style="margin:4px 0 %spx"><div style="font-size:13px;'
                         'color:var(--text-secondary);margin-bottom:4px">%s%s</div>'
                         '<div style="position:relative;display:inline-block;line-height:0">%s%s</div></div>'
                         % (30 if labelled else 12, esc(m["label"]),
                            (" · " + esc(text)) if text not in (None, "") else "",
                            c.art(m["art"], {"value": v, "max": mx, "pct": pct(v)},
                                  site=s + ".art"), "".join(marks)))
            continue
        parts.append(
            '<div style="margin:4px 0 %spx"><div style="font-size:13px;color:var(--text-secondary);'
            'margin-bottom:4px">%s%s</div><div style="position:relative;height:10px;'
            'background:var(--bg-neutral);border-radius:var(--radius)"><div style="width:%.1f%%;'
            'height:100%%;background:%s;border-radius:var(--radius)"></div>%s</div></div>'
            % (30 if labelled else 12, esc(m["label"]),
               (" · " + esc(text)) if text not in (None, "") else "", pct(v), m["color"], "".join(marks)))
    cols = []
    for i, col in enumerate(rep["columns"]):
        rows = (_owed_rows(c, res, owed, threads) if col["owed"]
                else _list_rows(c, col, i))
        more = len(rows) - col["limit"]
        items = "".join(rows[:col["limit"]]) or \
            '<div style="font-size:13px;color:var(--text-muted)">nothing</div>'
        if more > 0:
            items += '<div style="font-size:12px;color:var(--text-muted)">and %d more</div>' % more
        icon = '<i class="ti ti-%s" aria-hidden="true"></i> ' % col["icon"] if col["icon"] else ""
        if col["art"]:
            icon = '<span style="vertical-align:middle">%s</span> ' % c.art(
                col["art"], height=16, site="report.columns[%d].art" % i)
        cols.append('<div style="border:0.5px solid var(--border);border-radius:12px;'
                    'padding:10px 12px;min-width:0"><div style="font-size:13px;font-weight:500;'
                    'margin-bottom:6px">%s%s</div>%s</div>' % (icon, esc(col["title"]), items))
    if cols:
        parts.append('<div style="display:grid;grid-template-columns:repeat(%d,minmax(0,1fr));'
                     'gap:8px;margin:8px 0">%s</div>' % (min(2, len(cols)), "".join(cols)))
    if rep["since"] and since:
        groups = {}
        for o in owed:
            groups.setdefault(o.get("roll"), []).append(o.get("entry") or o.get("date"))
        trs = [e for e in since if (e.get("tick") or {}).get("kind") == "transition"]
        lines = ["%s: %s" % (k, ", ".join(str(x) for x in v)) for k, v in groups.items()]
        lines += ["%s %s" % (e.get("date"), e.get("when", "")) for e in trs]
        if lines:
            parts.append('<div style="font-size:12px;color:var(--text-secondary);border-top:0.5px '
                         'solid var(--border);padding-top:6px;margin-top:4px">'
                         '<span style="font-weight:500">Since last skip</span><br>%s</div>'
                         % "<br>".join(esc(x) for x in lines))
    if rep["buttons"]:
        parts.append('<div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:10px">%s</div>'
                     % "".join(
                         '<button onclick="sendPrompt(%s)" style="font-size:12px;padding:4px 10px;'
                         'border:0.5px solid var(--border);border-radius:var(--radius);'
                         'background:transparent;color:var(--text-primary)">%s ↗</button>'
                         % (esc(json.dumps(b["prompt"])), esc(b["label"]))
                         for b in rep["buttons"]))
    if rep["divider"]:
        blocks, parts = parts[head_n:], parts[:head_n]
        for j, b in enumerate(blocks):
            if j:
                parts.append('<div style="margin:6px 0">%s</div>'
                             % c.art(rep["divider"], site="report.divider"))
            parts.append(b)
    body = ('<div style="background:transparent;color:var(--text-primary);max-width:680px;'
            'font-size:14px;line-height:1.45">%s</div>' % "".join(parts))
    return body if inline else _page(body, esc(summ))


def _list_rows(c, col, i):
    return ['<div style="display:flex;justify-content:space-between;gap:8px;font-size:13px;'
            'padding:2px 0"><span>%s</span>%s</div>'
            % (esc(text), _badge(badge, tone) if badge not in (None, "") else "")
            for text, badge, tone in _list_data(c, col, i)]


def _list_data(c, col, i):
    """[(text, badge, tone)] for one list column, filtered and ordered."""
    rows = (c.res.aenv.list_view() or {}).get(col["list"], [])
    s = "report.columns[%d]" % i
    if col["where"] is not None:
        rows = [r for r in rows if c.ev(col["where"], {"entry": r}, s + ".where")]
    if col["order"] is not None:
        keyed = []
        for r in rows:
            k = c.ev(col["order"], {"entry": r}, s + ".order")
            keyed.append(((0, k) if is_number(k) else (1, str(k)), r["id"], r))
        keyed.sort(key=lambda t: (t[0], t[1]))
        rows = [t[2] for t in keyed]
    out = []
    for r in rows:
        text = c.ev(col["text"], {"entry": r}, s + ".text") if col["text"] is not None else r["id"]
        badge = c.ev(col["badge"], {"entry": r}, s + ".badge")
        tone = c.ev(col["tone"], {"entry": r}, s + ".tone")
        out.append((text, badge, tone))
    return out


def _owed_rows(c, res, owed, threads):
    return ['<div style="font-size:13px;padding:2px 0">%s %s</div>' % (_badge(b, t), esc(text))
            for b, t, text in _owed_data(c, res, owed, threads)]


def _owed_data(c, res, owed, threads):
    """[(badge, tone, text)]: bells and threads first (what is true or asked for now; the
    owed rolls, listed again under "Since last skip", must not push them past the limit)."""
    out = []
    for rid, rd in res.model.tick.rolls.items():  # sheet-wide rolls true right now: bells
        if rd["scope"] == "sheet" and c.ev(rd["when"], site="rolls.%s.when" % rid):
            out.append(("bell", "danger", rd["message"]))
    for t in threads:
        out.append(("thread", "accent", t))
    for o in owed:
        out.append(("roll", "warning", "%s%s%s" % (
            o.get("message") or "", (" · %s" % o["entry"]) if o.get("entry") else "",
            (" · %s" % o["date"]) if o.get("date") else "")))
    return out


def _owed_of(since):
    if not since:
        return []
    end = next((e["tick"] for e in reversed(since) if isinstance(e.get("tick"), dict)
                and e["tick"].get("end")), {})
    return list(end.get("owed") or [])


def _since_lines(rep, since, owed):
    if not (rep["since"] and since):
        return []
    groups = {}
    for o in owed:
        groups.setdefault(o.get("roll"), []).append(o.get("entry") or o.get("date"))
    trs = [e for e in since if (e.get("tick") or {}).get("kind") == "transition"]
    lines = ["%s: %s" % (k, ", ".join(str(x) for x in v)) for k, v in groups.items()]
    return lines + ["%s %s" % (e.get("date"), e.get("when", "")) for e in trs]


def gather(c, res, since=None, threads=()):
    """The report's content as plain data (no markup): what the lean widget and the
    markdown view print. The full widget (``render``) predates it and keeps its own pass."""
    rep = res.model.report
    owed = _owed_of(since)
    d = {"summary": c.ev(rep["summary"], site="report.summary"),
         "header": c.ev(rep["header"], site="report.header"),
         "cards": [], "meters": [], "columns": [], "since": _since_lines(rep, since, owed)}
    for i, cd in enumerate(rep["cards"]):
        s = "report.cards[%d]" % i
        v = c.ev(cd["value"], site=s + ".value")
        if v is None:
            continue
        d["cards"].append({"label": cd["label"], "value": v, "art": cd["art"],
                           "sub": c.ev(cd["sub"], site=s + ".sub"),
                           "tone": _tone(c.ev(cd["tone"], site=s + ".tone"))})
    for i, m in enumerate(rep["meters"]):
        s = "report.meters[%d]" % i
        v, mx = c.ev(m["value"], site=s + ".value"), c.ev(m["max"], site=s + ".max")
        if v is None:
            continue
        if not (is_number(v) and is_number(mx) and mx > 0):
            res.sink.expr_error(s, "meter needs a number value and a positive max")
            continue
        marks = []
        for j, mk in enumerate(m["marks"]):
            at = c.ev(mk["at"], site="%s.marks[%d].at" % (s, j))
            if is_number(at):
                marks.append({"at": at, "style": mk["style"],
                              "label": c.ev(mk["label"], site="%s.marks[%d].label" % (s, j)),
                              "tone": _tone(c.ev(mk["tone"], site="%s.marks[%d].tone" % (s, j)))})
        d["meters"].append({"label": m["label"], "value": v, "max": mx, "color": m["color"],
                            "text": c.ev(m["text"], site=s + ".text"), "marks": marks})
    for i, col in enumerate(rep["columns"]):
        if col["owed"]:
            rows = [(text, b, t) for b, t, text in _owed_data(c, res, owed, threads)]
        else:
            rows = _list_data(c, col, i)
        d["columns"].append({"title": col["title"], "owed": col["owed"],
                             "rows": rows[:col["limit"]],
                             "more": max(0, len(rows) - col["limit"])})
    return d


_LEAN_CSS = (".shr{max-width:680px;font-size:14px;line-height:1.45;color:var(--text-primary)}"
             ".shr .g{display:grid;gap:8px;margin-bottom:10px;"
             "grid-template-columns:repeat(auto-fit,minmax(140px,1fr))}"
             ".shr .cd{background:var(--bg-neutral);border-radius:12px;padding:8px 12px}"
             ".shr .l,.shr .h{font-size:13px;color:var(--text-secondary)}"
             ".shr .v{font-size:22px;font-weight:500}.shr .s{font-size:12px;color:var(--text-muted)}"
             ".shr .f{float:right}.shr .bar{position:relative;height:10px;margin:4px 0 12px;"
             "background:var(--bg-neutral);border-radius:var(--radius)}"
             ".shr .bar>i{position:absolute;top:0;bottom:0;left:0;border-radius:var(--radius)}"
             ".shr .bar>b{position:absolute;top:-3px;bottom:-3px}"
             ".shr .cl{border:0.5px solid var(--border);border-radius:12px;padding:8px 12px;min-width:0}"
             ".shr .t{font-size:13px;font-weight:500;margin-bottom:4px}"
             ".shr .r{display:flex;justify-content:space-between;gap:8px;font-size:13px}"
             ".shr .m{font-size:12px;color:var(--text-muted)}"
             ".shr .k{font-size:11px;padding:1px 7px;border-radius:var(--radius);white-space:nowrap;"
             "background:var(--bg-neutral);color:var(--text-secondary)}"
             + "".join(".shr .k.%s{background:var(--bg-%s);color:var(--text-%s)}"
                       ".shr .%s{color:var(--text-%s)}" % (t, t, t, t[0] + "t", t) for t in TONES))


def render_lean(res, since=None, threads=()):
    """A small widget fragment: cards (one art piece each at most), meters as bars, the
    columns, "since last skip". No banner, no divider, no meter or column art; repeated
    styling lives once in a <style> block."""
    if res.model.report is None:
        raise SheetError("this pack's shape has no report block")
    c = Ctx(res)
    d = gather(c, res, since, threads)
    k = lambda text, tone: '<span class="k%s">%s</span>' % (  # noqa: E731
        " " + tone if _tone(tone) else "", esc(text))
    P = ['<style>%s</style><div class="shr"><h2 class="sr-only">%s</h2>'
         % (_LEAN_CSS, esc(d["summary"]))]
    if d["header"] not in (None, ""):
        P.append('<p class="h" style="margin:0 0 8px">%s</p>' % esc(d["header"]))
    if d["cards"]:
        P.append('<div class="g">%s</div>' % "".join(
            '<div class="cd">%s<div class="l">%s</div><div class="v%s">%s</div>%s</div>' % (
                '<span class="f">%s</span>' % c.art(cd["art"], {"value": cd["value"]}, height=24,
                                                    site="report.cards.art") if cd["art"] else "",
                esc(cd["label"]), " %st" % cd["tone"][0] if cd["tone"] else "",
                esc(_txt(cd["value"])),
                '<div class="s">%s</div>' % esc(cd["sub"]) if cd["sub"] not in (None, "") else "")
            for cd in d["cards"]))
    for m in d["meters"]:
        pct = lambda x: max(0.0, min(100.0, 100.0 * x / m["max"]))  # noqa: E731
        marks = "".join('<b title="%s" style="left:%.1f%%;border-left:2px %s var(--text-%s)"></b>'
                        % (esc(mk["label"]), pct(mk["at"]), mk["style"], mk["tone"] or "primary")
                        for mk in m["marks"])
        P.append('<div class="l">%s%s</div><div class="bar"><i style="width:%.1f%%;background:%s">'
                 '</i>%s</div>' % (esc(m["label"]), " · " + esc(m["text"])
                                  if m["text"] not in (None, "") else "",
                                  pct(m["value"]), m["color"], marks))
    cols = []
    for col in d["columns"]:
        if col["owed"]:
            rows = ['<div class="r"><span>%s %s</span></div>' % (k(b, t), esc(text))
                    for text, b, t in col["rows"]]
        else:
            rows = ['<div class="r"><span>%s</span>%s</div>' % (
                esc(text), k(b, t) if b not in (None, "") else "") for text, b, t in col["rows"]]
        if not rows:
            rows = ['<div class="m">nothing</div>']
        if col["more"]:
            rows.append('<div class="m">and %d more</div>' % col["more"])
        cols.append('<div class="cl"><div class="t">%s</div>%s</div>' % (esc(col["title"]),
                                                                          "".join(rows)))
    if cols:
        P.append('<div class="g" style="grid-template-columns:repeat(%d,minmax(0,1fr))">%s</div>'
                 % (min(2, len(cols)), "".join(cols)))
    if d["since"]:
        P.append('<div class="m"><b>Since last skip</b><br>%s</div>'
                 % "<br>".join(esc(x) for x in d["since"]))
    P.append("</div>")
    return "".join(P)


def _md(v):
    """Markdown-safe text: the characters that would format, escaped."""
    s = _txt(v) if is_number(v) and not isinstance(v, bool) else ("" if v is None else str(v))
    s = " ".join(s.split())
    return "".join("\\" + ch if ch in "\\`*_[]<>|#~" else ch for ch in s)


def render_md(res, since=None, threads=()):
    """The report as short markdown for a chat reply (no HTML, no art)."""
    if res.model.report is None:
        raise SheetError("this pack's shape has no report block")
    d = gather(Ctx(res), res, since, threads)
    L = []
    if d["header"] not in (None, ""):
        L.append("**%s**" % _md(d["header"]))
    elif d["summary"] not in (None, ""):
        L.append("**%s**" % _md(d["summary"]))
    if d["cards"]:
        L.append("")
        L.extend("- **%s** %s%s" % (_md(cd["label"]), _md(cd["value"]),
                                    " · %s" % _md(cd["sub"]) if cd["sub"] not in (None, "") else "")
                 for cd in d["cards"])
    for m in d["meters"]:
        L.append("- **%s** %s of %s%s" % (_md(m["label"]), _md(m["value"]), _md(m["max"]),
                                          " · %s" % _md(m["text"]) if m["text"] not in (None, "") else ""))
    for col in d["columns"]:
        L += ["", "**%s**" % _md(col["title"])]
        rows = ["- %s%s" % (("%s: " % _md(b)) if col["owed"] else "", _md(text))
                + ("" if col["owed"] or b in (None, "") else " (%s)" % _md(b))
                for text, b, t in col["rows"]] or ["- nothing"]
        if col["more"]:
            rows.append("- and %d more" % col["more"])
        L.extend(rows)
    if d["since"]:
        L += ["", "**Since last skip**"] + ["- %s" % _md(x) for x in d["since"]]
    return "\n".join(L) + "\n"


_DEFAULTS = """:root{--text-primary:#1f2328;--text-secondary:#4b5563;--text-muted:#6b7280;
--text-success:#1a7f37;--text-warning:#9a6700;--text-danger:#cf222e;--text-accent:#0969da;
--bg-neutral:#f3f4f6;--bg-success:#dafbe1;--bg-warning:#fff8c5;--bg-danger:#ffebe9;
--bg-accent:#ddf4ff;--border:#d0d7de;--radius:6px}
body{font-family:system-ui,sans-serif;margin:24px;background:#fff}
.sr-only{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)}"""


def _page(body, title):
    return ('<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8"><title>%s</title>'
            '<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@tabler/icons-webfont'
            '@3/dist/tabler-icons.min.css"><style>%s</style><script>function sendPrompt(t)'
            '{navigator.clipboard&&navigator.clipboard.writeText(t)}</script></head><body>%s'
            '</body></html>\n' % (title, _DEFAULTS, body))
