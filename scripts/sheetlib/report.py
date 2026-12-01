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
import json

from .expr import SheetError, compile_slot, is_number, normalise

TONES = ("success", "warning", "danger", "accent")
_CARD = ("label", "value", "sub", "tone")
_METER = ("label", "value", "max", "color", "text", "marks")
_MARK = ("at", "label", "tone", "style")
_COLUMN = ("title", "icon", "list", "where", "order", "limit", "text", "badge", "tone", "owed")


def _keys(d, allowed, site):
    if not isinstance(d, dict):
        raise SheetError("%s must be an object" % site)
    bad = [k for k in d if k not in allowed]
    if bad:
        raise SheetError("%s: unknown key(s) %s" % (site, ", ".join(sorted(bad))))


def compile_report(r, model):
    """Validate + compile ``shape.report`` (fatal on bad input, like the rest of a pack)."""
    site = "shape.report"
    _keys(r, ("summary", "header", "cards", "meters", "columns", "since", "buttons"), site)
    out = {"summary": compile_slot(r.get("summary"), site + ".summary"),
           "header": compile_slot(r.get("header"), site + ".header"),
           "since": bool(r.get("since")), "cards": [], "meters": [], "columns": [],
           "buttons": []}
    for i, c in enumerate(r.get("cards") or []):
        s = "%s.cards[%d]" % (site, i)
        _keys(c, _CARD, s)
        out["cards"].append({"label": str(c.get("label", "")),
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
        v = int(round(v))
    return "" if v is None else str(v)


class Ctx:
    def __init__(self, res):
        self.res = res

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
    c = Ctx(res)
    owed = []
    if since:
        end = next((e["tick"] for e in reversed(since) if isinstance(e.get("tick"), dict)
                    and e["tick"].get("end")), {})
        owed = list(end.get("owed") or [])
    parts = []
    summ = c.ev(rep["summary"], site="report.summary")
    parts.append('<h2 class="sr-only">%s</h2>' % esc(summ))
    head = c.ev(rep["header"], site="report.header")
    if head not in (None, ""):
        parts.append('<p style="margin:0 0 12px;font-size:13px;color:var(--text-secondary)">%s</p>'
                     % esc(head))
    cards = []
    for i, cd in enumerate(rep["cards"]):
        v = c.ev(cd["value"], site="report.cards[%d].value" % i)
        if v is None:
            continue
        sub = c.ev(cd["sub"], site="report.cards[%d].sub" % i)
        tone = _tone(c.ev(cd["tone"], site="report.cards[%d].tone" % i))
        col = "var(--text-%s)" % tone if tone else "var(--text-primary)"
        cards.append(
            '<div style="background:var(--bg-neutral);border-radius:12px;padding:10px 12px">'
            '<div style="font-size:13px;color:var(--text-secondary)">%s</div>'
            '<div style="font-size:24px;font-weight:500;color:%s">%s</div>%s</div>'
            % (esc(cd["label"]), col, esc(_txt(v)),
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
                marks.append('<div style="position:absolute;top:16px;left:%.1f%%;transform:'
                              'translateX(-50%%);font-size:11px;color:var(--text-muted);'
                              'white-space:nowrap">%s</div>' % (pct(at), esc(lab)))
        text = c.ev(m["text"], site=s + ".text")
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
    body = ('<div style="background:transparent;color:var(--text-primary);max-width:680px;'
            'font-size:14px;line-height:1.45">%s</div>' % "".join(parts))
    return body if inline else _page(body, esc(summ))


def _list_rows(c, col, i):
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
        out.append('<div style="display:flex;justify-content:space-between;gap:8px;font-size:13px;'
                   'padding:2px 0"><span>%s</span>%s</div>'
                   % (esc(text), _badge(badge, tone) if badge not in (None, "") else ""))
    return out


def _owed_rows(c, res, owed, threads):
    out = []
    for o in owed:
        out.append('<div style="font-size:13px;padding:2px 0">%s %s%s</div>' % (
            _badge("roll", "warning"), esc(o.get("message")),
            (" · " + esc(o["entry"])) if o.get("entry") else ""))
    for rid, rd in res.model.tick.rolls.items():  # sheet-wide rolls true right now: bells
        if rd["scope"] == "sheet" and c.ev(rd["when"], site="rolls.%s.when" % rid):
            out.append('<div style="font-size:13px;padding:2px 0">%s %s</div>'
                       % (_badge("bell", "danger"), esc(rd["message"])))
    for t in threads:
        out.append('<div style="font-size:13px;padding:2px 0">%s %s</div>'
                   % (_badge("thread", "accent"), esc(t)))
    return out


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
