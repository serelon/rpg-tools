"""Pack-supplied SVG art for reports: sanitised at load, rendered inline per use.

An allowlist, not a blocklist: only drawing elements survive (``svg g path rect circle
ellipse line polyline polygon text tspan title desc defs linearGradient radialGradient
stop clipPath mask pattern symbol use marker``); ``script``, ``foreignObject``, ``image``,
``a``, ``style``, ``iframe`` and anything unknown are dropped with their children. Event
attributes (``on*``) go; ``href``/``xlink:href`` survive only as internal ``#id``
references; an attribute or style that mentions ``url(`` to anything but ``#id``,
``javascript:``, ``expression(`` or ``@import`` is dropped. A DOCTYPE or ENTITY is
refused outright (no entity expansion).

At render, every id is prefixed (per report and per use), as are its ``#id`` and
``url(#id)`` references, so two inline reports on one page never collide. ``{name}``
placeholders in attribute values and text take the block's ``vars`` (escaped).
"""
import copy
import re
import xml.etree.ElementTree as ET

from .expr import SheetError, is_number, normalise

SVG = "http://www.w3.org/2000/svg"
XLINK = "http://www.w3.org/1999/xlink"
ET.register_namespace("", SVG)
ET.register_namespace("xlink", XLINK)

ALLOWED = {"svg", "g", "path", "rect", "circle", "ellipse", "line", "polyline", "polygon",
           "text", "tspan", "title", "desc", "defs", "linearGradient", "radialGradient",
           "stop", "clipPath", "mask", "pattern", "symbol", "use", "marker"}
MAX_BYTES = 256 * 1024
MAX_DEPTH = 64
# Values are allowlisted, not blocklisted: the only functions a value may call are these,
# and url() only to an internal #id. No backslashes (CSS escapes), no @, no "javascript:".
FUNCS = {"url", "rgb", "rgba", "hsl", "hsla", "translate", "rotate", "scale", "matrix",
         "skewx", "skewy"}
STYLE_PROPS = {"fill", "fill-opacity", "fill-rule", "stroke", "stroke-width", "stroke-opacity",
               "stroke-linecap", "stroke-linejoin", "stroke-dasharray", "stroke-dashoffset",
               "stroke-miterlimit", "opacity", "stop-color", "stop-opacity", "clip-path",
               "clip-rule", "mask", "font-size", "font-family", "font-weight", "font-style",
               "text-anchor", "dominant-baseline", "letter-spacing", "visibility",
               "paint-order", "vector-effect", "color", "display", "marker-start",
               "marker-mid", "marker-end", "overflow", "baseline-shift", "mix-blend-mode",
               "mask-type", "word-spacing", "text-decoration"}
_FUNC = re.compile(r"(?<![A-Za-z-])([A-Za-z-]*)\s*\(")  # each identifier scanned once
_WS = "[ \\t\\n\\r\\f]*"  # CSS whitespace only (Python's \\s also matches U+00A0 and friends)
_URL = re.compile(r"url\(" + _WS + r"(['\"]?)#[A-Za-z_][\w.-]*\1" + _WS + r"\)", re.I)  # \w as in the href check: ids may be non-ASCII
_REF = re.compile(r"url\(" + _WS + r"(['\"]?)#([A-Za-z_][\w.-]*)\1" + _WS + r"\)", re.I)  # \w as in the href check: ids may be non-ASCII


def safe_value(v):
    """True when an attribute value can't fetch, run or escape anything."""
    # (expression(), behavior: url() and -moz-binding: url() all need a function this
    # allowlist refuses; no substring checks, so an id like "expression-glow" is fine)
    if "\\" in v or "@" in v or re.search(r"javascript:", v, re.I):
        return False
    if any(c.isspace() and c not in " \t\n\r\f" for c in v):
        return False  # non-CSS whitespace: CSS and Python disagree on where url() starts
    for m in _FUNC.finditer(v):
        if m.group(1).lower() not in FUNCS:
            return False
    rest = _URL.sub("", v)
    return not re.search(r"url\s*\(", rest, re.I)


def safe_style(v):
    """Keep only allowlisted properties with safe values (or None if nothing survives)."""
    out = []
    for decl in v.split(";"):
        if ":" not in decl:
            continue
        prop, val = decl.split(":", 1)
        prop = prop.strip().lower()
        if prop in STYLE_PROPS and safe_value(val):
            out.append("%s:%s" % (prop, val.strip()))
    return ";".join(out) or None
_VAR = re.compile(r"\{([a-z_][a-z0-9_]*)\}")


def _local(tag):
    return tag.split("}", 1)[1] if tag.startswith("{") else tag


def sanitise(text, site):
    """SVG text → a clean ElementTree root (raises SheetError if it isn't usable SVG)."""
    if not isinstance(text, str) or not text.strip():
        raise SheetError("%s: art must be SVG text or a path to an .svg file" % site)
    if len(text.encode("utf-8")) > MAX_BYTES:
        raise SheetError("%s: art larger than %d KB" % (site, MAX_BYTES // 1024))
    if re.search(r"<!DOCTYPE|<!ENTITY", text, re.I):
        raise SheetError("%s: art may not carry a DOCTYPE or entities" % site)
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise SheetError("%s: art is not well-formed SVG (%s)" % (site, exc))
    if root.tag not in ("svg", "{%s}svg" % SVG):
        raise SheetError("%s: art must have an <svg> root in the SVG namespace" % site)
    stack = [(root, 1)]
    while stack:  # depth check without recursion (everything after this recurses)
        el, d = stack.pop()
        if d > MAX_DEPTH:
            raise SheetError("%s: art nested deeper than %d" % (site, MAX_DEPTH))
        stack.extend((c, d + 1) for c in el)
    _clean(root)
    return root


def _svg_tag(tag):
    """The local name of an element in the SVG namespace (or none), else None."""
    if not isinstance(tag, str):
        return None
    if tag.startswith("{"):
        return tag[len(SVG) + 2:] if tag.startswith("{%s}" % SVG) else None
    return tag


def _clean(el):
    if _svg_tag(el.tag) in ("title", "desc"):
        for child in list(el):  # text only: no markup inside, nothing for HTML to reparse
            el.remove(child)
    for child in list(el):
        if _svg_tag(child.tag) not in ALLOWED:
            el.remove(child)
        else:
            _clean(child)
    for k in list(el.attrib):
        _check_attr(el, k, el.attrib[k], template=True)


def _check_attr(el, k, v, template=False):
    """Keep, rewrite (style) or drop one attribute. ``template``: at load, ``{name}``
    placeholders are checked as a neutral word (and kept); render checks the filled value."""
    if template and _VAR.search(v):
        probe = _VAR.sub("v", v)
        if probe != v:
            tmp = ET.Element("x", {k: probe})
            _check_attr(tmp, k, probe)
            if tmp.get(k) is None:
                del el.attrib[k]
            return
    local = _local(k)
    name = local.lower()
    if name.startswith("on") or (k.startswith("{") and not k.startswith("{%s}" % XLINK)):
        del el.attrib[k]  # event handlers; foreign namespaces (xml:base, ev:...)
    elif name in ("id", "href", "style") and local != name:
        del el.attrib[k]  # ID=/HREF=: HTML lowercases names, which would skip the id prefix
    elif name == "href":
        if not re.fullmatch(r"#[A-Za-z_][\w.-]*", v):
            del el.attrib[k]
        else:
            el.set(k, v)
    elif name == "style":
        sv = safe_style(v)
        if sv is None:
            del el.attrib[k]
        else:
            el.set(k, sv)
    elif not safe_value(v):
        del el.attrib[k]
    else:
        el.set(k, v)


def render(root, prefix, vars_=None, width=None, height=None):
    """One inline <svg> for one use: ids prefixed, ``{var}`` placeholders filled."""
    el = copy.deepcopy(root)
    ids = {n.get("id") for n in el.iter() if n.get("id")}
    vals = {k: _fmt(v) for k, v in (vars_ or {}).items()}

    def fill(s):
        s = _VAR.sub(lambda m: vals.get(m.group(1), m.group(0)), s)
        s = _REF.sub(lambda m: "url(#%s-%s)" % (prefix, m.group(2))
                     if m.group(2) in ids else m.group(0), s)
        return s
    for n in el.iter():
        for k, v in list(n.attrib.items()):
            name = _local(k)
            if name == "id":
                n.set(k, "%s-%s" % (prefix, v))
            elif name == "href":
                v = fill(v)  # filled first, so href="#{sym}" finds (and prefixes) its symbol
                if v[1:] in ids:
                    n.set(k, "#%s-%s" % (prefix, v[1:]))
                else:
                    _check_attr(n, k, v)
            else:
                _check_attr(n, k, fill(v))  # a filled-in value is checked like pack art
        if n.text:
            n.text = fill(n.text)
        if n.tail:
            n.tail = fill(n.tail)
    if width is not None:
        el.set("width", str(width))
    if height is not None:
        el.set("height", str(height))
    el.set("aria-hidden", "true")
    # never self-closed: an HTML parser ignores "/>" on <title/> and would read on as text
    return ET.tostring(el, encoding="unicode", short_empty_elements=False)


def _fmt(v):
    v = normalise(v)
    if v is None:
        return ""
    if isinstance(v, bool):
        return "1" if v else "0"
    if is_number(v):
        return ("%.2f" % v).rstrip("0").rstrip(".") if isinstance(v, float) else str(v)
    return str(v)
