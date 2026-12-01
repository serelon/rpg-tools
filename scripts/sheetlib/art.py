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
_BAD_VALUE = re.compile(r"javascript:|expression\s*\(|@import|url\(\s*['\"]?(?!#)", re.I)
_REF = re.compile(r"url\(\s*#([A-Za-z_][\w.-]*)\s*\)")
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
    if _local(root.tag) != "svg":
        raise SheetError("%s: art must have an <svg> root" % site)
    _clean(root)
    return root


def _clean(el):
    for child in list(el):
        if not isinstance(child.tag, str) or _local(child.tag) not in ALLOWED:
            el.remove(child)
        else:
            _clean(child)
    for k in list(el.attrib):
        name = _local(k).lower()
        v = el.attrib[k]
        if name.startswith("on") or _BAD_VALUE.search(v):
            del el.attrib[k]
        elif name == "href" and not v.startswith("#"):
            del el.attrib[k]


def render(root, prefix, vars_=None, width=None, height=None):
    """One inline <svg> for one use: ids prefixed, ``{var}`` placeholders filled."""
    el = copy.deepcopy(root)
    ids = {n.get("id") for n in el.iter() if n.get("id")}
    vals = {k: _fmt(v) for k, v in (vars_ or {}).items()}

    def fill(s):
        s = _VAR.sub(lambda m: vals.get(m.group(1), m.group(0)), s)
        s = _REF.sub(lambda m: "url(#%s-%s)" % (prefix, m.group(1))
                     if m.group(1) in ids else m.group(0), s)
        return s
    for n in el.iter():
        for k, v in list(n.attrib.items()):
            name = _local(k)
            if name == "id":
                n.set(k, "%s-%s" % (prefix, v))
            elif name == "href" and v[1:] in ids:
                n.set(k, "#%s-%s" % (prefix, v[1:]))
            else:
                v2 = fill(v)
                if v2 != v and (_BAD_VALUE.search(v2) or
                                (name == "href" and not v2.startswith("#"))):
                    del n.attrib[k]  # a filled-in value may not smuggle in a URL
                else:
                    n.set(k, v2)
        if n.text:
            n.text = fill(n.text)
        if n.tail:
            n.tail = fill(n.tail)
    if width is not None:
        el.set("width", str(width))
    if height is not None:
        el.set("height", str(height))
    el.set("aria-hidden", "true")
    return ET.tostring(el, encoding="unicode")


def _fmt(v):
    v = normalise(v)
    if v is None:
        return ""
    if isinstance(v, bool):
        return "1" if v else "0"
    if is_number(v):
        return ("%.2f" % v).rstrip("0").rstrip(".") if isinstance(v, float) else str(v)
    return str(v)
