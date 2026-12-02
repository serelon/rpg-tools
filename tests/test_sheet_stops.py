"""Tick stops, roll baselines (K), guarded/held transitions that gain rows, rerolls
(identical gains, --resume, undo), bit builtins and the summary view.
Synthetic packs only."""
import json
import re
import os
import subprocess
import sys
import unittest

from sheet_helpers import SHEET_PY, write_json  # noqa: E402
from sheetlib import SheetError, load_sheet, resolve_full  # noqa: E402
from sheetlib.tick import Tick, check_ticks  # noqa: E402
from sheetlib import undo  # noqa: E402
from test_sheet_tick import TickCase, num, start  # noqa: E402


def cli(*args):
    p = subprocess.run([sys.executable, SHEET_PY] + list(args), capture_output=True, timeout=60)
    return p.returncode, p.stdout.decode("utf-8"), p.stderr.decode("utf-8")


class TestRollBaseline(TickCase):
    RULES = {"traits": {"n": num()}, "lists": {"brood": {"fields": {
                 "age": "today() - day(entry.laid)",
                 "stage": "if(entry.age >= 10, 'adult', 'young')"}}},
             "rolls": {"emerge": {"scope": "list:brood", "when": "entry.stage == 'adult'",
                                  "message": "emerged"}}}

    def test_change_on_the_first_day_is_owed(self):
        self.pack(self.RULES)
        v = self.sheet("v", start({"gain": "list.brood", "id": "b", "entry": {
            "laid": "1200-01-01"}}))
        t, rep = self.tick(v, "t1", "1200-01-15", start="1200-01-11")  # b turns adult on 01-11
        self.assertEqual([(o["date"], o["entry"]) for o in rep.owed], [("1200-01-11", "b")])

    def test_rows_gained_already_true_are_not_owed(self):
        self.pack(self.RULES)
        v = self.sheet("v", [{"date": "1200-03-01", "effects": [
            {"gain": "list.brood", "id": "old", "entry": {"laid": "1100-01-01"}},
            {"gain": "list.brood", "id": "new", "entry": {"laid": "1200-02-25"}}]}])
        t, rep = self.tick(v, "t1", "1200-03-10", start="1200-03-01")
        self.assertEqual([(o["date"], o["entry"]) for o in rep.owed], [("1200-03-06", "new")])


class TestStops(TickCase):
    def pack_stops(self, stop=True):
        self.pack({"traits": {"hunger": num(), "x": num()},
                   "flows": {"grow": {"produce": {"x": 1, "hunger": 1}}},
                   "rolls": {"bell": {"when": "hunger >= 3", "message": "who sleeps?",
                                      "stop": stop},
                             "late": {"when": "x >= 5", "message": "later bell"}},
                   "occurrences": {"ping": {"flows": {"p": {"produce": {"x": 100}}}}}})

    def test_stop_ends_the_tick_and_the_next_resumes(self):
        self.pack_stops()
        v = self.sheet("v", start({"set": "hunger", "to": 0}))
        t, rep = self.tick(v, "t1", "1200-01-20", start="1200-01-01",
                           occurrences=[("ping", "1200-01-02", {}), ("ping", "1200-01-09", {})])
        self.assertEqual(t.cal.date(t.end), "1200-01-03")
        self.assertEqual([o["roll"] for o in t.stops], ["bell"])
        self.assertEqual(rep.dropped_occurrences, [["ping", "1200-01-09", {}]])
        end = self.tickfile("v", "t1")[-1]["tick"]
        self.assertEqual((end["through"], end["requested"]), ("1200-01-03", "1200-01-20"))
        self.assertEqual(end["occur"], [["ping", "1200-01-02", {}]])
        self.assertEqual(self.values(v)[0]["x"], 103)
        # the decision is written the next day; the next tick runs on past the bell
        self.sheet("v", start({"set": "hunger", "to": 0}) + [
            {"date": "1200-01-04", "effects": [{"set": "hunger", "to": 0}]}])
        t2, rep2 = self.tick(v, "t2", "1200-01-20")
        self.assertEqual(t2.cal.date(t2.start), "1200-01-04")
        self.assertEqual(t2.cal.date(t2.end), "1200-01-06")  # hunger 3 again on the 6th
        self.assertEqual(check_ticks(load_sheet(v)), [])

    def test_no_stop_runs_through(self):
        self.pack_stops()
        v = self.sheet("v", start({"set": "hunger", "to": 0}))
        t = Tick(load_sheet(v), "t1", "1200-01-10", start="1200-01-01", stops=False)
        rep = t.run()
        self.assertEqual(t.cal.date(t.end), "1200-01-10")
        self.assertTrue(rep.owed[0]["stop"])


class TestGuardedTransitions(TickCase):
    RULES = {"traits": {"black": num()},
             "lists": {"projects": {}, "rooms": {}},
             "flows": {"dig": {"for_each": "projects", "produce": {"entry.progress": 10}}},
             "transitions": {"projects": {"cut": {
                 "at": 40, "when": "black >= 300", "blocked": "no black to plant",
                 "roll": "a new farm",
                 "effects": [
                     {"gain": "list.rooms", "id": "farm-{n}",
                      "entry": {"planted": "{_date}", "kind": "farm"}},
                     {"add": "black", "by": -300},
                     {"edit": "list.projects", "id": "{id}", "by": {"n": 1, "progress": -40}}]}}}}

    def test_gain_rows_counter_ids_and_refire(self):
        self.pack(self.RULES)
        v = self.sheet("v", start({"set": "black", "to": 1000},
                                  {"gain": "list.projects", "id": "dig",
                                   "entry": {"progress": 0, "n": 1}}))
        t, rep = self.tick(v, "t1", "1200-01-09", start="1200-01-01")
        _, doc, _ = self.values(v)
        rooms = doc["lists"]["rooms"]
        self.assertEqual([(r["id"], r["fields"]["planted"]) for r in rooms],
                         [("farm-1", "1200-01-04"), ("farm-2", "1200-01-08")])
        self.assertEqual(doc["values"]["black"], 400)
        self.assertEqual(doc["lists"]["projects"][0]["fields"]["progress"], 10)
        self.assertEqual([o["roll"] for o in rep.owed], ["transition:cut"] * 2)

    def test_held_across_a_tick_boundary_then_plants(self):
        self.pack(self.RULES)
        v = self.sheet("v", start({"set": "black", "to": 100},
                                  {"gain": "list.projects", "id": "dig",
                                   "entry": {"progress": 0, "n": 1}}))
        t, rep = self.tick(v, "t1", "1200-01-07", start="1200-01-01")
        _, doc, _ = self.values(v)
        proj = doc["lists"]["projects"][0]["fields"]
        self.assertEqual((proj["progress"], proj["held_cut"]), (40, True))
        self.assertEqual([o["roll"] for o in rep.owed], ["blocked:cut"])  # once per blocked spell
        self.sheet("v", start({"set": "black", "to": 100},
                              {"gain": "list.projects", "id": "dig",
                               "entry": {"progress": 0, "n": 1}}) + [
            {"date": "1200-01-08", "effects": [{"add": "black", "by": 500}]}])
        t, rep = self.tick(v, "t2", "1200-01-08")
        _, doc, _ = self.values(v)
        self.assertEqual([r["id"] for r in doc["lists"]["rooms"]], ["farm-1"])
        proj = doc["lists"]["projects"][0]["fields"]
        self.assertEqual((proj["progress"], proj["held_cut"]), (10, False))
        self.assertEqual(check_ticks(load_sheet(v)), [])

    def test_transition_stop(self):
        rules = json.loads(json.dumps(self.RULES))
        rules["transitions"]["projects"]["cut"]["stop"] = True
        self.pack(rules)
        v = self.sheet("v", start({"set": "black", "to": 1000},
                                  {"gain": "list.projects", "id": "dig",
                                   "entry": {"progress": 0, "n": 1}}))
        t, _ = self.tick(v, "t1", "1200-01-20", start="1200-01-01")
        self.assertEqual(t.cal.date(t.end), "1200-01-04")

    def test_bad_transition_keys(self):
        rules = json.loads(json.dumps(self.RULES))
        rules["transitions"]["projects"]["cut"]["stopp"] = True
        self.pack(rules)
        with self.assertRaises(SheetError):
            load_sheet(self.sheet("v", start()))


class TestRerolls(TickCase):
    def test_identical_gain_is_silent(self):
        self.pack({"lists": {"rooms": {}}})
        g = {"gain": "list.rooms", "id": "f", "entry": {"kind": "farm"}}
        v = self.sheet("v", start(g) + [{"date": "1200-01-02", "effects": [g]},
                                        {"date": "1200-01-03", "effects": [
                                            {"gain": "list.rooms", "id": "f",
                                             "entry": {"kind": "other"}}]}])
        _, doc, res = self.values(v)
        self.assertEqual(len(doc["lists"]["rooms"]), 1)
        self.assertEqual([w["code"] for w in res.warnings], ["invalid-event"])  # only the different one

    def build(self):
        self.pack({"traits": {"x": num()}, "flows": {"grow": {"produce": {"x": 1}}}},
                  name="child")
        self.pack({"traits": {"x": num()}, "mounts": {"pod": {}},
                   "flows": {"grow": {"produce": {"x": 1}}}})
        self.sheet("c", start(), rules="child")
        v = self.sheet("v", start({"mount": "pod", "id": "c", "ref": "../c"}) + [
            {"date": "1200-01-10", "effects": [{"add": "x", "by": 5}]},
            {"date": "1200-01-11", "effects": [{"add": "x", "by": 7}]},
            {"date": "1200-02", "effects": [{"add": "x", "by": 1}]}])
        write_json(self.p("v/history/play.json"), {"source": "play", "events": [
            {"date": "1200-01-10", "effects": [{"add": "x", "by": 100}]},
            {"date": "1200-01-11", "effects": [{"add": "x", "by": 200}]}]})
        m = json.load(open(self.p("v/sheet.json")))
        m["history"].append("history/play.json")
        write_json(self.p("v/sheet.json"), m)
        self.tick(v, "a", "1200-01-10", start="1200-01-01")
        self.tick(v, "b", "1200-01-20")
        return v

    def test_undo_boundary_children_and_dry_run(self):
        v = self.build()
        before = sorted(os.listdir(self.p("v/history")) + os.listdir(self.p("c/history")))
        code, out, err = cli("undo", v, "--after", "1200-01-10", "--source", "play", "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn('"by": 200', out)
        self.assertNotIn('"by": 100', out)
        self.assertEqual(sorted(os.listdir(self.p("v/history")) + os.listdir(self.p("c/history"))),
                         before)
        code, out, err = cli("undo", v, "--after", "1200-01-10", "--source", "play")
        self.assertEqual(code, 0, err)
        self.assertFalse(os.path.exists(self.p("v/history/tick-b.json")))
        self.assertFalse(os.path.exists(self.p("c/history/tick-b.json")))
        self.assertTrue(os.path.exists(self.p("c/history/tick-a.json")))
        play = json.load(open(self.p("v/history/play.json")))["events"]
        self.assertEqual([e["effects"][0]["by"] for e in play], [100])
        s01 = json.load(open(self.p("v/history/s01.json")))["events"]
        self.assertEqual(len(s01), 4)  # not a named source: untouched
        t, _ = self.tick(v, "b2", "1200-01-20")  # ticking resumes cleanly after the undo
        self.assertEqual(t.cal.date(t.start), "1200-01-11")

    def test_undo_refuses_a_tick_spanning_the_date(self):
        v = self.build()
        with self.assertRaises(SheetError):
            undo.plan(load_sheet(v), "1200-01-15", ["play"])
        code, out, err = cli("undo", v, "--after", "1200-01-15", "--source", "play")
        self.assertEqual(code, 2)
        self.assertIn("tick-b", err)
        self.assertTrue(os.path.exists(self.p("v/history/tick-b.json")))
        play = json.load(open(self.p("v/history/play.json")))["events"]
        self.assertEqual(len(play), 2)

    def test_resume_and_hint(self):
        v = self.build()
        code, out, err = cli("tick", v, "--id", "b", "--to", "1200-01-30")
        self.assertEqual(code, 2)
        self.assertIn("ticked through 1200-01-20", err)
        code, out, err = cli("tick", v, "--id", "b", "--to", "1200-01-30", "--resume")
        self.assertEqual(code, 0, err)
        self.assertIn("already written: 1200-01-11 → 1200-01-20", out)


class TestBitsAndSummary(TickCase):
    def test_lowbit_bmissing_teach_flow(self):
        self.pack({"lists": {"nurses": {}},
                   "flows": {"teach": {"active": "today() % 3 == 0", "for_each": "nurses",
                                       "produce": {"entry.sealer":
                                                   "lowbit(bmissing(entry.sealer, 255))"}}}})
        v = self.sheet("v", start({"gain": "list.nurses", "id": "a", "entry": {"sealer": 108}}))
        self.tick(v, "t1", "1200-01-30", start="1200-01-01")
        _, doc, _ = self.values(v)
        self.assertEqual(doc["lists"]["nurses"][0]["fields"]["sealer"], 255)

    def test_summary_and_sections(self):
        self.pack({"traits": {"x": num()}, "lists": {"rooms": {}},
                   "derived": {"y": "x * 2"}})
        v = self.sheet("v", start({"set": "x", "to": 3},
                                  {"gain": "list.rooms", "id": "f", "entry": {"kind": "farm"}}))
        code, out, err = cli("resolve", v, "--summary", "--section", "derived",
                             "--section", "rooms")
        self.assertEqual(code, 0, err)
        self.assertIn("y 6", out)
        self.assertIn("f: kind=farm", out)
        self.assertNotIn("values:", out)
        code, out, err = cli("resolve", v, "--section", "rooms")
        self.assertEqual(sorted(json.loads(out)), ["at", "character", "format", "lists",
                                                   "system", "view"])
        code, out, err = cli("resolve", v, "--section", "nope")
        self.assertEqual(code, 2)


class TestReport(TickCase):
    REPORT = {
        "summary": "fmt('{} folk, margin {}', folk, margin)",
        "header": "fmt('day {}', date(today()))",
        "cards": [{"label": "Folk", "value": "folk", "sub": "fmt('{.1} each', 1.25)",
                   "tone": "if(margin >= 0, 'success', 'danger')"},
                  {"label": "Honey", "value": "if(bees > 0, folk, None)"}],
        "meters": [{"label": "Food", "value": "4", "max": "10", "text": "'<b>'",
                    "marks": [{"at": "6", "label": "'cap'", "tone": "'success'"},
                              {"at": "8", "label": "'soon'", "style": "dashed"}]}],
        "columns": [{"title": "Rooms <all>", "icon": "home", "list": "rooms",
                     "order": "entry.n", "limit": 2, "text": "entry.name", "badge": "entry.kind"},
                    {"title": "Owed", "icon": "bell", "owed": True}],
        "since": True,
        "buttons": [{"label": "More", "prompt": "Say \"hi\" & <go>"}]}

    def make(self, report=None):
        self.pack({"traits": {"folk": num(), "margin": num(), "bees": num()},
                   "lists": {"rooms": {}},
                   "flows": {"grow": {"produce": {"folk": 1}}},
                   "rolls": {"crowd": {"when": "folk >= 2", "message": "crowded"},
                             "always": {"when": "folk >= 0", "message": "a bell <now>"}}})
        write_json(self.p("pack/shape.json"), {"id": "s", "groups": {},
                                               "report": report or self.REPORT})
        rooms = [{"gain": "list.rooms", "id": "r%d" % i,
                  "entry": {"n": i, "name": "<room %d>" % i, "kind": "farm"}} for i in range(5)]
        return self.sheet("v", start({"set": "folk", "to": 0}, *rooms))

    def test_inline_fragment(self):
        v = self.make()
        self.tick(v, "t1", "1200-01-03", start="1200-01-01")
        code, out, err = cli("report", v, "--inline", "--since", "t1", "--thread", "a <thread>")
        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith('<div style="background:transparent'))
        self.assertNotIn("<!DOCTYPE", out)
        self.assertIn('<h2 class="sr-only">3 folk, margin 0</h2>', out)
        self.assertIn("day 1200-01-03", out)
        self.assertIn("1.2 each", out)  # {.1}; banker's rounding of 1.25 is Python's
        self.assertNotIn("Honey", out)  # a null value skips its card
        self.assertIn("dashed", out)
        self.assertIn("&lt;room 0&gt;", out)
        self.assertNotIn("<room", out)
        self.assertIn("and 3 more", out)
        self.assertIn("Rooms &lt;all&gt;", out)
        self.assertIn("crowded", out)       # owed by the --since tick
        self.assertIn("a bell &lt;now&gt;", out)  # a sheet roll true right now
        self.assertIn("a &lt;thread&gt;", out)
        self.assertIn("Since last skip", out)
        self.assertIn('onclick="sendPrompt(&quot;Say \\&quot;hi\\&quot; &amp; &lt;go&gt;&quot;)"', out)
        self.assertNotIn("<b>", out)

    def test_page_and_errors(self):
        v = self.make()
        code, out, err = cli("report", v)
        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith("<!DOCTYPE html>"))
        code, out, err = cli("report", v, "--since", "nope")
        self.assertEqual(code, 2)
        bad = json.loads(json.dumps(self.REPORT))
        bad["meters"][0]["marks"][0]["style"] = "dotted"
        v = self.make(bad)
        code, out, err = cli("report", v)
        self.assertEqual(code, 2)
        self.assertIn("solid or dashed", err)

    def test_fmt_date_and_ordinal_tokens(self):
        from sheetlib.calendar import Calendar
        from sheetlib.expr import DictEnv, Evaluator, ExprError, compile_expr
        ev = lambda src: Evaluator(DictEnv({})).evaluate(compile_expr(src))  # noqa: E731
        self.assertEqual(ev("fmt('{} of {} ({.1})', 3.6, 10, 2.04)"), "4 of 10 (2.0)")
        self.assertEqual(ev("fmt('{}', None)"), "-")
        for bad in ("fmt('{} {}', 1)", "fmt(3)", "fmt('{}', [1])"):
            with self.assertRaises(ExprError, msg=bad):
                ev(bad)
        c = Calendar({"months": [{"name": "m", "days": 30}] * 12,
                      "format": "{d_ord} day ({d_ordw}), {m_ordw} month, {y_ordw} year"})
        self.assertEqual(c.display(c.day("0005-06-26")),
                         "26th day (twenty-sixth), sixth month, fifth year")


EVIL = ('<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
        'viewBox="0 0 100 10" onload="alert(1)">'
        '<defs><linearGradient id="g"><stop offset="0" stop-color="#1baf7a"/></linearGradient>'
        '<clipPath id="c"><rect width="100" height="10"/></clipPath></defs>'
        '<script>alert(2)</script><foreignObject><div>x</div></foreignObject>'
        '<image href="http://evil.example/x.png"/><a href="javascript:alert(3)"><rect/></a>'
        '<rect id="bar" width="{pct}" height="10" fill="url(#g)" clip-path="url(#c)" '
        'style="fill:url(http://evil.example/p)"/>'
        '<use href="#bar"/><use xlink:href="http://evil.example/s.svg#x"/>'
        '<text x="1" y="9" fill="{tint}">{label}</text></svg>')


class TestArt(TickCase):
    def make(self, report, files=None):
        self.pack({"traits": {"x": num()}, "lists": {"rooms": {}}})
        for rel, text in (files or {}).items():
            os.makedirs(os.path.dirname(self.p("pack/" + rel)), exist_ok=True)
            with open(self.p("pack/" + rel), "w") as fh:
                fh.write(text)
        write_json(self.p("pack/shape.json"), {"id": "s", "groups": {}, "report": report})
        return self.sheet("v", start({"set": "x", "to": 3},
                                     {"gain": "list.rooms", "id": "r", "entry": {"n": 1}}))

    def test_sanitised_prefixed_and_filled(self):
        v = self.make({
            "art": {"bar": EVIL, "leaf": "art/leaf.svg"},
            "banner": "leaf", "divider": "leaf",
            "cards": [{"label": "X", "value": "x", "art": {"use": "leaf", "height": 20}}],
            "meters": [{"label": "M", "value": "x", "max": "4",
                        "art": {"use": "bar", "vars": {"label": "fmt('<{}>', x)",
                                                       "tint": "'javascript:alert(4)'"}}}],
            "columns": [{"title": "Rooms", "list": "rooms", "art": "leaf"}]},
            files={"art/leaf.svg": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 4 4">'
                                   '<circle id="dot" r="2"/><use href="#dot"/></svg>'})
        code, out, err = cli("report", v, "--inline")
        self.assertEqual(code, 0, err)
        low = out.lower()
        for bad in ("<script", "foreignobject", "onload", "evil.example", "javascript:",
                    "<image", "<a ", "alert("):
            self.assertNotIn(bad, low, bad)
        self.assertIn('width="75"', out)          # {pct} of 3 / 4
        self.assertIn("&lt;3&gt;", out)          # a filled var is escaped
        ids = re.findall(r'id="([^"]+)"', out)
        self.assertEqual(len(ids), len(set(ids)))  # every use gets its own prefix
        dot_ids = [i for i in ids if i.endswith("-dot")]
        self.assertGreaterEqual(len(dot_ids), 4)  # banner, card, column, dividers
        for i in dot_ids:
            self.assertIn('href="#%s"' % i, out)
        bar_id = [i for i in ids if i.endswith("-bar")][0]
        pre = bar_id[:-len("-bar")]
        self.assertIn('fill="url(#%s-g)"' % pre, out)
        self.assertIn('clip-path="url(#%s-c)"' % pre, out)
        out2 = cli("report", v, "--inline", "--at", "1200-01-01")[1]
        self.assertFalse(set(re.findall(r'id="([^"]+)"', out2)) & set(ids))

    def test_bad_art_fails_at_load(self):
        for rep in ({"art": {"a": "<!DOCTYPE svg><svg/>"}, "banner": "a"},
                    {"art": {"a": "<div/>"}, "banner": "a"},
                    {"art": {"a": "<svg"}, "banner": "a"},
                    {"art": {"a": "missing.svg"}, "banner": "a"},
                    {"art": {"a": "<svg xmlns='http://www.w3.org/2000/svg'/>"}, "banner": "b"}):
            v = self.make(rep)
            code, out, err = cli("report", v)
            self.assertEqual(code, 2, rep)
            self.assertNotIn("Traceback", err)


class TestReviewRound2(TickCase):
    """One test per finding the second adversarial round confirmed."""

    def art_report(self, svg, vars_=None):
        self.pack({"traits": {"x": num(), "tint": {"type": "text"}}})
        write_json(self.p("pack/shape.json"), {"id": "s", "groups": {}, "report": {
            "art": {"a": svg}, "banner": {"use": "a", "vars": vars_ or {}}}})
        return self.sheet("v", start({"set": "x", "to": 1},
                                     {"set": "tint", "to": "red;background:u\\72l(http://e.x/l)"}))

    def test_css_escapes_image_set_and_var_bypass_are_dropped(self):
        svg = ('<svg xmlns="http://www.w3.org/2000/svg" '
               'style="background-image:\\75rl(http://e.x/a);fill:red">'
               '<rect style="fill:u\\72l(http://e.x/b) red;stroke:#000"/>'
               '<circle style="mask-image:image-set(\'http://e.x/c\' 1x)" fill="URL (http://e.x/d)"/>'
               '<rect fill="{t}" style="fill:{t}"/>'
               '<rect transform="translate(2,3)" fill="rgb(1,2,3)" stroke="var(--x)"/></svg>')
        v = self.art_report(svg, {"t": "tint"})
        code, out, err = cli("report", v, "--inline")
        self.assertEqual(code, 0, err)
        svg_out = out[out.index("<svg"):out.index("</svg>")]
        for bad in ("e.x", "\\", "image-set", "var("):
            self.assertNotIn(bad, svg_out, bad)
        self.assertIn('style="fill:red"', out)          # the safe declaration survives
        self.assertIn('style="stroke:#000"', out)
        self.assertIn('transform="translate(2,3)"', out)
        self.assertIn('fill="rgb(1,2,3)"', out)

    def test_quoted_internal_refs_survive_and_are_prefixed(self):
        svg = ('<svg xmlns="http://www.w3.org/2000/svg"><defs><linearGradient id="g"/></defs>'
               '<rect fill="url(\'#g\')" style="fill:url(&quot;#g&quot;)"/></svg>')
        v = self.art_report(svg)
        out = cli("report", v, "--inline")[1]
        gid = re.search(r'id="([^"]+-g)"', out).group(1)
        self.assertIn('fill="url(#%s)"' % gid, out)
        self.assertIn('style="fill:url(#%s)"' % gid, out)

    def test_deep_art_is_a_clean_error_and_ids_differ_per_render(self):
        v = self.art_report('<svg xmlns="http://www.w3.org/2000/svg">' + "<g>" * 1200
                            + "</g>" * 1200 + "</svg>")
        code, out, err = cli("report", v)
        self.assertEqual(code, 2)
        self.assertNotIn("Traceback", err)
        v = self.art_report('<svg xmlns="http://www.w3.org/2000/svg"><g id="k"/></svg>')
        a, b = cli("report", v, "--inline")[1], cli("report", v, "--inline")[1]
        self.assertNotEqual(re.findall(r'id="([^"]+)"', a), re.findall(r'id="([^"]+)"', b))

    def test_guarded_hold_is_seen_by_later_transitions(self):
        self.pack({"traits": {"black": num(), "big": num()}, "lists": {"p": {}},
                   "flows": {"dig": {"for_each": "p", "produce": {"entry.progress": 25}}},
                   "transitions": {"p": {
                       "cut": {"at": 40, "when": "black >= 300", "blocked": "no black",
                               "effects": [{"add": "black", "by": -300}]},
                       "bigcut": {"at": 45, "effects": [{"add": "big", "by": 1}]}}}})
        v = self.sheet("v", start({"gain": "list.p", "id": "d", "entry": {"progress": 0}}))
        t, rep = self.tick(v, "t1", "1200-01-04", start="1200-01-01")
        self.assertEqual(rep.transitions, [])
        self.assertEqual(self.values(v)[0].get("big", 0), 0)

    def old_tree(self, n=""):
        """A tree tick as the engine wrote it before end events recorded the root."""
        v = TestReviewRegressions.tree(self, n)
        for who in ("v" + n, "c" + n):
            for tid in ("a", "b"):
                path = self.p("%s/history/tick-%s.json" % (who, tid))
                data = json.load(open(path))
                for e in data["events"]:
                    (e.get("tick") or {}).pop("root", None)
                write_json(path, data)
        return v

    def test_undo_of_pre_root_tree_ticks_from_the_top(self):
        v = self.old_tree()
        p = undo.plan(load_sheet(v), "1200-01-10")
        self.assertEqual(sorted(os.path.basename(os.path.dirname(os.path.dirname(f["path"])))
                                for f in p["files"]), ["c", "v"])

    def test_undo_symlinked_child_counts_once(self):
        self.pack({"traits": {"x": num()}, "flows": {"g": {"produce": {"x": 1}}}},
                  name="child")
        self.pack({"mounts": {"pod": {}}})
        self.sheet("c", start(), rules="child")
        os.symlink(self.p("c"), self.p("clink"))
        v = self.sheet("v", start({"mount": "pod", "id": "c", "ref": "../c"},
                                  {"mount": "pod", "id": "d", "ref": "../clink"}))
        self.tick(v, "a", "1200-01-05", start="1200-01-02")
        p = undo.plan(load_sheet(v), "1200-01-01")
        self.assertEqual(len(p["files"]), 2)  # v's and c's, not c's twice
        self.assertEqual(self.values(self.p("c"))[0]["x"], 4)  # simulated once, not per alias
        code, out, err = cli("undo", v, "--after", "1200-01-01")
        self.assertEqual(code, 0, err)

    def test_resume_json_with_a_non_dict_tick(self):
        self.pack({"traits": {"x": num()}})
        v = self.sheet("v", start())
        write_json(self.p("v/history/tick-z.json"), {"events": [
            {"date": "1200-01-01", "effects": [], "tick": "x"}]})
        code, out, err = cli("tick", v, "--id", "z", "--to", "1200-02", "--resume", "--json")
        self.assertEqual(code, 0, err)
        self.assertNotIn("Traceback", err)


class TestReviewRound3(TickCase):
    """One test per finding the third adversarial round confirmed."""
    art_report = TestReviewRound2.art_report

    def test_no_self_closed_title_and_svg_namespace_only(self):
        from sheetlib import art
        root = art.sanitise('<svg xmlns="http://www.w3.org/2000/svg"><desc><title/></desc>'
                            '<title/><rect/></svg>', "t")
        out = art.render(root, "p")
        self.assertNotIn("/>", out)
        self.assertIn("<desc></desc>", out)  # title/desc are text only
        for bad in ('<h:svg xmlns:h="http://www.w3.org/1999/xhtml"><rect/></h:svg>',
                    '<svg xmlns="http://www.w3.org/1999/xhtml"/>'):
            with self.assertRaises(SheetError):
                art.sanitise(bad, "t")
        root = art.sanitise('<svg xmlns="http://www.w3.org/2000/svg" xmlns:h="http://www.w3.org/1999/xhtml">'
                            '<h:title/><rect/></svg>', "t")
        self.assertNotIn("title", art.render(root, "p"))

    def test_long_values_are_linear(self):
        import time
        from sheetlib import art
        t0 = time.time()
        art.sanitise('<svg xmlns="http://www.w3.org/2000/svg"><rect fill="%s"/></svg>'
                     % ("a" * 200000), "t")
        self.assertLess(time.time() - t0, 2)

    def test_inkscape_layers_markers_and_expression_ids_survive(self):
        from sheetlib import art
        svg = ('<svg xmlns="http://www.w3.org/2000/svg"><defs>'
               '<marker id="arrow" style="overflow:visible"><path d="M0 0L4 2"/></marker>'
               '<radialGradient id="expression-glow"><stop offset="0"/></radialGradient></defs>'
               '<g style="display:none"><rect width="10" height="10"/></g>'
               '<path d="M0 0H9" style="stroke:#000;marker-end:url(#arrow)"/>'
               '<text>x<tspan style="baseline-shift:super">2</tspan></text>'
               '<circle r="3" fill="url(#expression-glow)"/></svg>')
        out = art.render(art.sanitise(svg, "t"), "p")
        for keep in ('style="display:none"', "marker-end:url(#p-arrow)",
                     'style="overflow:visible"', "baseline-shift:super",
                     'id="p-expression-glow"', 'fill="url(#p-expression-glow)"'):
            self.assertIn(keep, out, keep)

    def held_pack(self, order):
        ts = {"cut": {"at": 40, "when": "black >= 300", "blocked": "no black",
                      "effects": [{"add": "black", "by": -300}]},
              "bigcut": {"at": 45, "effects": [{"add": "big", "by": 1}]}}
        self.pack({"traits": {"black": num(), "big": num()}, "lists": {"p": {}},
                   "flows": {"dig": {"for_each": "p", "produce": {"entry.progress": 25}}},
                   "transitions": {"p": {k: ts[k] for k in order}}})

    def test_hold_reaches_transitions_declared_before_it(self):
        self.held_pack(["bigcut", "cut"])
        v = self.sheet("v", start({"gain": "list.p", "id": "d", "entry": {"progress": 0}}))
        t, rep = self.tick(v, "t1", "1200-01-04", start="1200-01-01")
        self.assertEqual(rep.transitions, [])
        self.assertEqual(self.values(v)[0].get("big", 0), 0)

    def test_two_held_transitions_one_opens(self):
        self.pack({"traits": {"gate": num(), "a": num(), "b": num()}, "lists": {"p": {}},
                   "flows": {"dig": {"for_each": "p", "produce": {"entry.progress": 25}}},
                   "transitions": {"p": {
                       "A": {"at": 40, "when": "gate >= 1", "effects": [
                           {"add": "a", "by": 1},
                           {"edit": "list.p", "id": "{id}", "by": {"progress": -40}}]},
                       "B": {"at": 45, "when": "gate >= 5", "effects": [{"add": "b", "by": 1}]}}}})
        v = self.sheet("v", start({"gain": "list.p", "id": "d", "entry": {"progress": 0}}) + [
            {"date": "1200-01-05", "effects": [{"set": "gate", "to": 1}]}])
        t = Tick(load_sheet(v), "t1", "1200-01-05", start="1200-01-01", stops=False)
        t.run()
        t.write()
        _, doc, _ = self.values(v)
        f = doc["lists"]["p"][0]["fields"]
        self.assertEqual((f["progress"], f.get("held_A"), f.get("held_B")), (25, False, None))
        self.assertEqual(doc["values"]["a"], 1)


class TestReviewRound4(TickCase):
    """One test per finding the fourth adversarial round confirmed."""

    def test_non_css_whitespace_in_url_is_refused(self):
        from sheetlib import art
        root = art.sanitise('<svg xmlns="http://www.w3.org/2000/svg">'
                            '<rect fill="url(\u00a0#nbsp)"/><rect style="fill:url(\u3000#i)"/>'
                            '<rect fill="{t}"/><rect fill="url( #ok)"/></svg>', "t")
        out = art.render(root, "p", {"t": "url(\u0085#nel)"})
        self.assertNotIn("nbsp", out)
        self.assertNotIn("#i", out)
        self.assertNotIn("nel", out)
        self.assertIn('fill="url( #ok)"', out)  # plain spaces are CSS whitespace: fine

    def test_uppercase_id_and_href_are_dropped(self):
        from sheetlib import art
        root = art.sanitise('<svg xmlns="http://www.w3.org/2000/svg" '
                            'xmlns:xlink="http://www.w3.org/1999/xlink"><g ID="shared" id="mine"/>'
                            '<use HREF="#shared"/><use xlink:HREF="#shared"/><g ID="{t}"/></svg>', "t")
        out = art.render(root, "p", {"t": "hostid"})
        self.assertNotIn("shared", out)
        self.assertNotIn("hostid", out)
        self.assertIn('id="p-mine"', out)

    def test_equal_thresholds_ignore_declaration_order(self):
        ts = {"G": {"at": 40, "when": "gate >= 1", "blocked": "no gate", "stop": True,
                    "effects": [{"add": "a", "by": 1}]},
              "U": {"at": 40, "roll": "harvest",
                    "effects": [{"add": "b", "by": 1},
                                {"edit": "list.p", "id": "{id}", "by": {"progress": -40}}]}}
        results = []
        for n, order in enumerate((["G", "U"], ["U", "G"])):
            self.pack({"traits": {"gate": num(), "a": num(), "b": num()}, "lists": {"p": {}},
                       "flows": {"dig": {"for_each": "p", "produce": {"entry.progress": 10}}},
                       "transitions": {"p": {k: ts[k] for k in order}}})
            v = self.sheet("v%d" % n, start({"gain": "list.p", "id": "d", "entry": {"progress": 0}}))
            t, rep = self.tick(v, "t1", "1200-01-10", start="1200-01-01")
            _, doc, _ = self.values(v)
            results.append((t.cal.date(t.end), [o["roll"] for o in rep.owed],
                            doc["lists"]["p"][0]["fields"]))
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0][0], "1200-01-10")  # no blocked stop: nothing is held


class TestReviewRegressions(TickCase):
    """One test per finding the adversarial review confirmed."""

    def test_no_stop_tick_replays_without_drift(self):
        self.pack({"traits": {"hunger": num()}, "flows": {"g": {"produce": {"hunger": 1}}},
                   "rolls": {"bell": {"when": "hunger >= 3", "message": "m", "stop": True}}})
        v = self.sheet("v", start({"set": "hunger", "to": 0}))
        t = Tick(load_sheet(v), "t1", "1200-01-10", start="1200-01-01", stops=False)
        t.run()
        t.write()
        self.assertEqual(check_ticks(load_sheet(v)), [])

    def test_row_gained_false_and_pushed_true_the_same_day_is_owed(self):
        self.pack({"lists": {"eggs": {}},
                   "flows": {"warm": {"for_each": "eggs", "produce": {"entry.heat": 10}}},
                   "rolls": {"hatch": {"scope": "list:eggs", "when": "entry.heat >= 10",
                                       "message": "hatched", "stop": True}}})
        for day in ("1200-01-01", "1200-01-03"):
            name = "v" + day[-1]
            v = self.sheet(name, [{"date": day, "effects": [
                {"gain": "list.eggs", "id": "e1", "entry": {"heat": 0}}]}])
            t, rep = self.tick(v, "t1", "1200-01-10", start="1200-01-01")
            self.assertEqual([(o["date"], o["entry"]) for o in rep.owed], [(day, "e1")])
            self.assertEqual(t.cal.date(t.end), day)

    def test_second_blocked_spell_owes_again(self):
        self.pack({"traits": {"black": num()}, "lists": {"p": {}},
                   "flows": {"dig": {"for_each": "p", "produce": {"entry.progress": 10}}},
                   "transitions": {"p": {"cut": {
                       "at": 40, "when": "black >= 300", "blocked": "no black",
                       "effects": [{"add": "black", "by": -300},
                                   {"edit": "list.p", "id": "{id}", "by": {"progress": -40}}]}}}})
        # held from the 4th; on the 6th the dig is set back below 40 by hand (the spell is
        # over), so reaching 40 again on the 8th is a new blocked spell
        v = self.sheet("v", start({"gain": "list.p", "id": "d", "entry": {"progress": 0}}) + [
            {"date": "1200-01-06", "effects": [{"edit": "list.p", "id": "d",
                                                "fields": {"progress": 10}}]}])
        t, rep = self.tick(v, "t1", "1200-01-20", start="1200-01-01")
        blocked = [o["date"] for o in rep.owed if o["roll"] == "blocked:cut"]
        self.assertEqual(len(blocked), 2, rep.owed)  # once per blocked spell, not once ever

    def test_two_transitions_on_one_field_read_it_once(self):
        self.pack({"traits": {"a": num(), "b": num()}, "lists": {"p": {}},
                   "flows": {"dig": {"for_each": "p", "produce": {"entry.progress": 10}}},
                   "transitions": {"p": {
                       "first": {"at": 10, "effects": [
                           {"add": "a", "by": 1},
                           {"edit": "list.p", "id": "{id}", "by": {"progress": -10}}]},
                       "second": {"at": 10, "effects": [{"add": "b", "by": 1}]}}}})
        v = self.sheet("v", start({"gain": "list.p", "id": "d", "entry": {"progress": 0}}))
        self.tick(v, "t1", "1200-01-01", start="1200-01-01")
        vals = self.values(v)[0]
        self.assertEqual((vals["a"], vals["b"]), (1, 1))  # as the previous engine did

    def tree(self, n=""):
        self.pack({"traits": {"x": num()}, "flows": {"g": {"produce": {"x": 1}}}},
                  name="child")
        self.pack({"traits": {"x": num()}, "mounts": {"pod": {}},
                   "flows": {"g": {"produce": {"x": 1}}}})
        self.sheet("c" + n, start(), rules="child")
        v = self.sheet("v" + n, start({"mount": "pod", "id": "c", "ref": "../c" + n}))
        self.tick(v, "a", "1200-01-10", start="1200-01-01")
        self.tick(v, "b", "1200-01-20")
        return v

    def test_undo_from_a_child_or_another_root_is_refused(self):
        v = self.tree()
        for target in (self.p("c"),):
            with self.assertRaises(SheetError) as cm:
                undo.plan(load_sheet(target), "1200-01-10")
            self.assertIn("run from", str(cm.exception))
        w = self.sheet("w", start({"mount": "pod", "id": "c", "ref": "../c"}))
        with self.assertRaises(SheetError):
            undo.plan(load_sheet(w), "1200-01-10")
        self.assertEqual(len(undo.plan(load_sheet(v), "1200-01-10")["files"]), 2)

    def test_undo_refuses_unloadable_child_unreadable_tick_and_unknown_source(self):
        v = self.tree("1")
        write_json(self.p("c1/sheet.json"), {"broken": True})
        with self.assertRaises(SheetError) as cm:
            undo.plan(load_sheet(v), "1200-01-10")
        self.assertIn("can't be loaded", str(cm.exception))
        v = self.tree("2")
        with open(self.p("v2/history/tick-b.json"), "w") as fh:
            fh.write("{not json")
        with self.assertRaises(SheetError) as cm:
            undo.plan(load_sheet(v), "1200-01-10")
        self.assertIn("no readable end event", str(cm.exception))
        self.assertTrue(os.path.exists(self.p("c2/history/tick-b.json")))
        v = self.tree("3")
        with self.assertRaises(SheetError):
            undo.plan(load_sheet(v), "1200-01-10", ["plya"])

    def test_undo_staging_failure_changes_nothing(self):
        v = self.tree()
        write_json(self.p("v/history/play.json"), {"source": "play", "events": [
            {"date": "1200-01-15", "effects": [{"add": "x", "by": 1}]}]})
        m = json.load(open(self.p("v/sheet.json")))
        m["history"].append("history/play.json")
        write_json(self.p("v/sheet.json"), m)
        p = undo.plan(load_sheet(v), "1200-01-10", ["play"])
        os.remove(self.p("v/history/play.json"))  # vanishes between plan and apply
        with self.assertRaises(SheetError):
            undo.apply_plan(p)
        self.assertTrue(os.path.exists(self.p("v/history/tick-b.json")))
        self.assertFalse(any(n.endswith(".undo-tmp") for n in os.listdir(self.p("v/history"))))

    def test_resume_json_and_malformed_tick_files(self):
        v = self.tree()
        code, out, err = cli("tick", v, "--id", "b", "--to", "1200-01-30", "--resume", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["through"], "1200-01-20")
        with open(self.p("v/history/tick-b.json"), "w") as fh:
            fh.write("[1, 2]")
        for args in (("tick", v, "--id", "b", "--to", "1200-01-30", "--resume"),
                     ("report", v, "--since", "b")):
            code, out, err = cli(*args)
            self.assertEqual(code, 2, args)
            self.assertNotIn("Traceback", err)

    def test_report_shows_zero(self):
        self.pack({"traits": {"x": num()}})
        write_json(self.p("pack/shape.json"), {"id": "s", "groups": {}, "report": {
            "header": "0", "meters": [{"label": "M", "value": "0", "max": "4", "text": "0",
                                       "marks": [{"at": "1", "label": "0"}]}]}})
        v = self.sheet("v", start())
        code, out, err = cli("report", v, "--inline")
        self.assertEqual(code, 0, err)
        self.assertIn(">0</p>", out)
        self.assertIn("M · 0", out)
        self.assertIn('title="0"', out)


if __name__ == "__main__":
    unittest.main()


class TestNightRound1(TickCase):
    """Night review (round 1) regressions, one test per confirmed finding."""
    THIRDS = {"traits": {"done": num()}, "lists": {"p": {}},
              "flows": {"dig": {"for_each": "p", "produce": {"entry.progress": "1/3"}}},
              "transitions": {"p": {"cut": {"field": "progress", "at": 1, "effects": [
                  {"add": "done", "by": 1},
                  {"edit": "list.p", "id": "{id}", "by": {"progress": -1}}]}}}}

    def _cut_dates(self, rep):
        return [x["date"] for x in rep.transitions]

    def test_split_tick_crosses_on_the_same_day_as_one_run(self):
        self.pack(self.THIRDS)
        ev = start({"gain": "list.p", "id": "d", "entry": {"progress": 0}})
        one = self.sheet("one", ev)
        _, rep = self.tick(one, "t1", "1200-01-03", start="1200-01-01")
        split = self.sheet("split", ev)
        self.tick(split, "a", "1200-01-01", start="1200-01-01")  # stores 0.333333
        _, rep2 = self.tick(split, "b", "1200-01-03")
        self.assertEqual(self._cut_dates(rep), ["1200-01-03"])
        self.assertEqual(self._cut_dates(rep2), ["1200-01-03"])

    def test_ledger_jump_past_the_threshold_crosses(self):
        rules = {"lists": {"p": {}}, "traits": {"done": num()},
                 "flows": {"dig": {"for_each": "p", "produce": {"entry.progress": 1}}},
                 "transitions": {"p": {"cut": {"field": "progress", "at": 40, "effects": [
                     {"add": "done", "by": 1}]}}}}
        self.pack(rules)
        for day, jump in (("1200-01-01", 45), ("1200-01-05", 45), ("1200-01-05", 39)):
            name = "v%s%d" % (day[-1], jump)
            v = self.sheet(name, start({"gain": "list.p", "id": "d", "entry": {"progress": 0}},
                                       date="1199-12-01") + [
                {"date": day, "effects": [{"edit": "list.p", "id": "d", "by": {"progress": jump}}]}])
            _, rep = self.tick(v, "t1", "1200-01-10", start="1200-01-01")
            self.assertEqual(self._cut_dates(rep), [day], name)
            self.assertEqual(check_ticks(load_sheet(v)), [])

    def test_threshold_moved_under_the_field_crosses(self):
        self.pack({"lists": {"p": {}}, "traits": {"done": num()},
                   "flows": {"seal": {"for_each": "p", "produce": {"entry.progress": 1}}},
                   "transitions": {"p": {"sealed": {"field": "progress", "at": "entry.target",
                                                    "effects": [{"add": "done", "by": 1}]}}}})
        v = self.sheet("v", start({"gain": "list.p", "id": "d",
                                   "entry": {"progress": 0, "target": 100}}) + [
            {"date": "1200-01-06", "effects": [{"edit": "list.p", "id": "d",
                                                "fields": {"target": 3}}]}])
        _, rep = self.tick(v, "t1", "1200-01-10", start="1200-01-01")
        self.assertEqual(self._cut_dates(rep), ["1200-01-06"])

    def test_list_field_reading_a_derived_that_built_the_view(self):
        self.pack({"lists": {"rooms": {"fields": {"crop": "entry.base * 2"}},
                             "zones": {"fields": {
                                 "crop": "sum(select(list.rooms[*].crop, match(list.rooms[*].zone, entry.id)))",
                                 "share": "entry.crop / rooms_total"}}},
                   "derived": {"rooms_total": "sum(list.rooms[*].crop)"},
                   "notices": {"big": {"scope": "sheet", "when": "rooms_total > 100",
                                       "message": "big"}}})
        v = self.sheet("v", start(
            {"gain": "list.rooms", "id": "a", "entry": {"base": 1, "zone": "q"}},
            {"gain": "list.rooms", "id": "b", "entry": {"base": 3, "zone": "r"}},
            {"gain": "list.zones", "id": "q"}, {"gain": "list.zones", "id": "r"}))
        _, doc, res = self.values(v)
        self.assertEqual([z["fields"]["share"] for z in doc["lists"]["zones"]], [0.25, 0.75])
        self.assertEqual(doc["warnings"], [])

    def _broken(self, stem):
        self.pack({"traits": {"x": num()}, "flows": {"g": {"produce": {"x": 1}}}})
        v = self.sheet("v", start({"set": "x", "to": 0}))
        self.tick(v, "t1", "1200-01-05", start="1200-01-01")
        with open(self.p("v/history/%s.json" % stem), "a") as fh:
            fh.write(",")  # a hand-edit typo
        return v

    def test_tick_refuses_over_an_unreadable_history_file(self):
        v = self._broken("tick-t1")
        with self.assertRaises(SheetError) as cm:
            Tick(load_sheet(v), "t2", "1200-01-10")
        self.assertIn("partial ledger", str(cm.exception))

    def test_undo_refuses_over_an_unreadable_history_file(self):
        v = self._broken("s01")
        with self.assertRaises(SheetError) as cm:
            undo.plan(load_sheet(v), "1200-01-02", ["s01"])
        self.assertIn("unreadable", str(cm.exception))

    def test_undo_naming_a_tick_file_explains(self):
        self.pack({"traits": {"x": num()}, "flows": {"g": {"produce": {"x": 1}}}})
        v = self.sheet("v", start({"set": "x", "to": 0}))
        self.tick(v, "t1", "1200-01-05", start="1200-01-01")
        with self.assertRaises(SheetError) as cm:
            undo.plan(load_sheet(v), "1200-01-02", ["tick-t1"])
        self.assertIn("--after alone", str(cm.exception))

    def test_bom_history_file_reads(self):
        self.pack({"traits": {"x": num()}})
        v = self.sheet("v", start({"set": "x", "to": 7}))
        path = self.p("v/history/s01.json")
        with open(path, "rb") as fh:
            data = fh.read()
        with open(path, "wb") as fh:
            fh.write(b"\xef\xbb\xbf" + data)
        self.assertEqual(self.values(v)[0]["x"], 7)

    def test_validate_ticks_survives_hand_edited_metadata(self):
        self.pack({"traits": {"x": num()}, "flows": {"g": {"produce": {"x": 1}}}})
        v = self.sheet("v", start({"set": "x", "to": 0}))
        self.tick(v, "t1", "1200-01-05", start="1200-01-01")
        path = self.p("v/history/tick-t1.json")
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        del data["events"][-1]["tick"]["from"]
        write_json(path, data)
        out = check_ticks(load_sheet(v))
        self.assertEqual([w["code"] for w in out], ["tick-drift"])

    def test_text_occurrence_amount_warns(self):
        self.pack({"traits": {"ice": num()},
                   "occurrences": {"forage": {"flows": {"f": {"produce": {"ice": "occ.ice"}}}}}})
        v = self.sheet("v", start({"set": "ice", "to": 0}))
        _, rep = self.tick(v, "t1", "1200-01-03", start="1200-01-01", write=False,
                           occurrences=[("forage", "1200-01-02", {"ice": "5O"})])
        self.assertTrue(any("not a number" in w["message"] for w in rep.warnings), rep.warnings)

    def test_summary_shows_a_fields_section(self):
        self.pack({"traits": {"x": num()}})
        write_json(self.p("pack/shape.json"), {"id": "s", "groups": {"g": {"name": "G",
                   "sections": {"food": {"name": "Food", "fields": [{"key": "x", "kind": "scalar"}]}}}}})
        v = self.sheet("v", start({"set": "x", "to": 7}))
        code, out, err = cli("resolve", v, "--summary", "--section", "food")
        self.assertEqual(code, 0, err)
        self.assertIn("x 7", out)

    def test_report_rounds_halves_away_from_zero(self):
        from sheetlib.expr import fmt_text
        from sheetlib.report import _txt
        self.assertEqual((_txt(-5.5), _txt(180.5), _txt(2.5)), ("-6", "181", "3"))
        self.assertEqual(fmt_text("{} {}", [0.5, -0.5]), "1 -1")

    def test_report_bells_and_threads_before_owed_rolls(self):
        self.pack({"traits": {"x": num()}, "flows": {"g": {"produce": {"x": 1}}},
                   "rolls": dict({"r%d" % i: {"when": "x == %d" % i, "message": "owed %d" % i}
                                  for i in (1, 2, 3)},
                                 bell={"when": "x >= 0", "message": "the bell"})})
        write_json(self.p("pack/shape.json"), {"id": "s", "groups": {}, "report": {
            "columns": [{"title": "Owed", "owed": True, "limit": 2}]}})
        v = self.sheet("v", start({"set": "x", "to": 0}))
        self.tick(v, "t1", "1200-01-05", start="1200-01-01")
        code, out, err = cli("report", v, "--inline", "--since", "t1", "--thread", "my thread")
        self.assertEqual(code, 0, err)
        self.assertIn("the bell", out)
        self.assertIn("my thread", out)
        self.assertIn("and 3 more", out)

    def test_meter_art_keeps_its_marks(self):
        self.pack({"traits": {"x": num()}})
        write_json(self.p("pack/shape.json"), {"id": "s", "groups": {}, "report": {
            "art": {"bar": '<svg xmlns="http://www.w3.org/2000/svg"><rect width="{pct}"/></svg>'},
            "meters": [{"label": "M", "value": "x", "max": "10", "art": "bar",
                        "marks": [{"at": "6", "label": "'cap'"}]}]}})
        v = self.sheet("v", start({"set": "x", "to": 3}))
        code, out, err = cli("report", v, "--inline")
        self.assertEqual(code, 0, err)
        self.assertIn('title="cap"', out)

    def test_art_url_to_a_non_ascii_id_is_kept(self):
        from sheetlib import art
        root = art.sanitise('<svg xmlns="http://www.w3.org/2000/svg"><linearGradient id="glöd"/>'
                            '<rect fill="url(#glöd)"/></svg>', "t")
        self.assertIn('fill="url(#P-glöd)"', art.render(root, "P"))


class TestNightRound2(TickCase):
    """Night review (round 2) regressions."""
    DIG = {"lists": {"p": {}}, "traits": {"done": num()},
           "flows": {"dig": {"for_each": "p", "produce": {"entry.progress": 1}}},
           "transitions": {"p": {"cut": {"field": "progress", "at": 5, "effects": [
               {"add": "done", "by": 1}]}}}}

    def _fired(self, rep):
        return [x["date"] for x in rep.transitions]

    def test_ledger_reset_recrossed_the_same_day_fires(self):
        self.pack(self.DIG)
        v = self.sheet("v", start({"gain": "list.p", "id": "d", "entry": {"progress": 0}},
                                  date="1199-12-01") + [
            {"date": "1200-01-08", "effects": [{"edit": "list.p", "id": "d",
                                                "fields": {"progress": 4.5}}]}])
        _, rep = self.tick(v, "t1", "1200-01-12", start="1200-01-01")
        self.assertEqual(self._fired(rep), ["1200-01-05", "1200-01-08"])

    def test_retired_and_gained_again_is_a_new_row(self):
        rules = json.loads(json.dumps(self.DIG))
        rules["transitions"]["p"]["cut"]["effects"].append({"retire": "list.p", "id": "{id}"})
        self.pack(rules)
        v = self.sheet("v", start({"gain": "list.p", "id": "d", "entry": {"progress": 0}},
                                  date="1199-12-01") + [
            {"date": "1200-01-08", "effects": [{"gain": "list.p", "id": "d",
                                                "entry": {"progress": 4.5}}]}])
        _, rep = self.tick(v, "t1", "1200-01-12", start="1200-01-01")
        self.assertEqual(self._fired(rep), ["1200-01-05", "1200-01-08"])

    def test_hand_closed_row_no_flow_works_does_not_fire(self):
        rules = json.loads(json.dumps(self.DIG))
        rules["flows"]["dig"]["where"] = "entry.on"
        self.pack(rules)
        ev = start({"gain": "list.p", "id": "d", "entry": {"progress": 0, "on": True}},
                   date="1199-12-01") + [
            {"date": "1200-01-03", "effects": [{"edit": "list.p", "id": "d",
                                                "fields": {"on": False, "progress": 9}}]},
            {"date": "1200-01-06", "effects": [{"edit": "list.p", "id": "d", "fields": {"on": True}}]}]
        one = self.sheet("one", ev)
        _, rep = self.tick(one, "t1", "1200-01-10", start="1200-01-01")
        split = self.sheet("split", ev)
        _, r1 = self.tick(split, "a", "1200-01-04", start="1200-01-01")
        _, r2 = self.tick(split, "b", "1200-01-10")
        self.assertEqual(self._fired(rep), [])
        self.assertEqual(self._fired(r1) + self._fired(r2), [])

    def test_carry_comes_from_the_latest_tick_by_day(self):
        # "-0101-12-31" sorts after "-0100-01-01" as text: the stale carry came back
        self.pack({"traits": {"x": num(integer=True)}, "flows": {"g": {"produce": {"x": 0.45}}}})
        one = self.sheet("one", start({"set": "x", "to": 0}, date="-0200-01-01"))
        self.tick(one, "t1", "-0100-01-02", start="-0101-12-31")
        v = self.sheet("v", start({"set": "x", "to": 0}, date="-0200-01-01"))
        self.tick(v, "t1", "-0101-12-31", start="-0101-12-31")
        self.tick(v, "t2", "-0100-01-01")
        self.tick(v, "t3", "-0100-01-02")
        self.assertEqual(self.values(v)[0]["x"], self.values(one)[0]["x"])

    def test_emptied_stock_folds_to_zero(self):
        self.pack({"traits": {"black": num()}, "flows": {"eat": {"consume": {"black": 0.1}}}})
        v = self.sheet("v", start({"set": "black", "to": 0.7}))
        self.tick(v, "t1", "1200-01-20", start="1200-01-01", checkpoint="day")
        self.assertEqual(self.values(v)[0]["black"], 0)

    def _tree(self, unmount=None):
        self.pack({"traits": {"x": num()}, "mounts": {"kid": {}},
                   "flows": {"g": {"produce": {"x": 1}}}})
        self.sheet("kid", start({"set": "x", "to": 0}))
        ev = start({"set": "x", "to": 0}, {"mount": "kid", "id": "k", "ref": "../kid"})
        if unmount:
            ev += [{"date": unmount, "effects": [{"unmount": "kid", "id": "k"}]}]
        return self.sheet("mom", ev), self.p("kid")

    def test_tree_tick_refuses_when_a_child_ticked_ahead(self):
        mom, kid = self._tree()
        self.tick(mom, "t1", "1200-01-05", start="1200-01-01")
        self.tick(kid, "solo", "1200-01-08")
        with self.assertRaises(SheetError) as cm:
            Tick(load_sheet(mom), "t2", "1200-01-10")
        self.assertIn("on its own", str(cm.exception))

    def test_validate_ticks_on_trees(self):
        mom, kid = self._tree()
        self.tick(mom, "t1", "1200-01-05", start="1200-01-01")
        self.tick(mom, "t2", "1200-01-10")
        self.tick(kid, "solo", "1200-01-15")
        self.assertEqual(check_ticks(load_sheet(mom)), [])

    def test_validate_ticks_on_a_child_unmounted_mid_tick(self):
        mom, kid = self._tree(unmount="1200-01-04")
        self.tick(mom, "t9", "1200-01-08", start="1200-01-01")
        self.assertEqual(check_ticks(load_sheet(kid)), [])

    def test_transition_on_a_computed_field_is_refused(self):
        rules = json.loads(json.dumps(self.DIG))
        rules["lists"]["p"] = {"fields": {"twice": "entry.progress * 2"}}
        rules["transitions"]["p"]["cut"]["field"] = "twice"
        self.pack(rules)
        with self.assertRaises(SheetError):
            load_sheet(self.sheet("v", start()))

    def test_bom_files_everywhere(self):
        self.pack({"traits": {"x": num()}, "flows": {"g": {"produce": {"x": 1}}}})
        v = self.sheet("v", start({"set": "x", "to": 0}))
        self.tick(v, "t1", "1200-01-05", start="1200-01-01")
        for stem in ("s01", "tick-t1"):
            path = self.p("v/history/%s.json" % stem)
            with open(path, "rb") as fh:
                data = fh.read()
            with open(path, "wb") as fh:
                fh.write(b"\xef\xbb\xbf" + data)
        self.assertEqual(check_ticks(load_sheet(v)), [])
        code, out, err = cli("add", v, "x", "--by", "1", "--no-cost", "--date", "1200-01-06",
                             "--source", "s01")
        self.assertEqual(code, 0, err)

    def test_report_art_not_utf8_is_a_clean_error(self):
        self.pack({"traits": {"x": num()}})
        os.makedirs(self.p("pack/art"))
        with open(self.p("pack/art/a.svg"), "wb") as fh:
            fh.write(b'<svg xmlns="http://www.w3.org/2000/svg"><title>caf\xe9</title></svg>')
        write_json(self.p("pack/shape.json"), {"id": "s", "groups": {}, "report": {
            "art": {"a": "art/a.svg"}, "banner": "a"}})
        v = self.sheet("v", start({"set": "x", "to": 1}))
        code, out, err = cli("report", v)
        self.assertEqual(code, 2, err)
        self.assertNotIn("Traceback", err)

    def test_meter_art_marks_measure_the_art(self):
        self.pack({"traits": {"x": num()}})
        write_json(self.p("pack/shape.json"), {"id": "s", "groups": {}, "report": {
            "art": {"bar": '<svg xmlns="http://www.w3.org/2000/svg" width="300"/>'},
            "meters": [{"label": "M", "value": "x", "max": "10", "art": "bar",
                        "marks": [{"at": "6"}]}]}})
        v = self.sheet("v", start({"set": "x", "to": 3}))
        code, out, err = cli("report", v, "--inline")
        self.assertIn("position:relative;display:inline-block", out)

    def test_summary_section_values_plus_a_derived_group(self):
        self.pack({"traits": {"x": num()}, "derived": {"y": "x * 2"}})
        write_json(self.p("pack/shape.json"), {"id": "s", "groups": {"g": {"name": "G",
                   "sections": {"d": {"name": "D", "fields": [{"key": "y", "kind": "derived"}]}}}}})
        v = self.sheet("v", start({"set": "x", "to": 7}))
        code, out, err = cli("resolve", v, "--summary", "--section", "values", "--section", "g")
        self.assertEqual(code, 0, err)
        self.assertIn("y 14", out)


class TestNightDayCache(TickCase):
    def test_a_no_op_event_does_not_change_a_tick(self):
        # flows read today's derived values (ages), whether or not a ledger event lands
        self.pack({"traits": {"food": num(), "noise": num()},
                   "derived": {"age": "today() - day('1200-01-01')"},
                   "flows": {"eat": {"produce": {"food": "age"}}},
                   "rolls": {"old": {"when": "age > 100", "message": "old"}}})  # reads age at dusk
        a = self.sheet("a", start({"set": "food", "to": 0}))
        b = self.sheet("b", start({"set": "food", "to": 0}) + [
            {"date": "1200-01-0%d" % d, "effects": [{"set": "noise", "to": d}]} for d in (2, 3, 4)])
        self.tick(a, "t1", "1200-01-05", start="1200-01-01")
        self.tick(b, "t1", "1200-01-05", start="1200-01-01")
        self.assertEqual(self.values(a)[0]["food"], 0 + 1 + 2 + 3 + 4)
        self.assertEqual(self.values(b)[0]["food"], 0 + 1 + 2 + 3 + 4)


class TestNightRound3(TickCase):
    """Night review (round 3) regressions."""

    def _tree(self, unmount=None):
        self.pack({"traits": {"x": num()}, "mounts": {"kid": {}},
                   "flows": {"g": {"produce": {"x": 1}}}})
        self.sheet("kid", start({"set": "x", "to": 0}))
        ev = start({"set": "x", "to": 0}, {"mount": "kid", "id": "k", "ref": "../kid"})
        if unmount:
            ev += [{"date": unmount, "effects": [{"unmount": "kid", "id": "k"}]}]
        return self.sheet("mom", ev), self.p("kid")

    def test_root_ticks_on_after_an_unmounted_child_ticked_alone(self):
        mom, kid = self._tree(unmount="1200-01-06")
        self.tick(mom, "t1", "1200-01-05", start="1200-01-01")
        self.tick(kid, "solo", "1200-01-20")
        t, _ = self.tick(mom, "t2", "1200-01-31")
        self.assertEqual(t.cal.date(t.start), "1200-01-06")
        self.assertEqual(self.values(mom)[0]["x"], 31)
        self.assertEqual(check_ticks(load_sheet(mom)), [])

    def test_first_root_tick_never_starts_from_a_childs_tick(self):
        mom, kid = self._tree()
        self.tick(kid, "solo", "1200-01-10", start="1200-01-01")
        with self.assertRaises(SheetError) as cm:
            Tick(load_sheet(mom), "t1", "1200-01-20")
        self.assertIn("give --from", str(cm.exception))
        with self.assertRaises(SheetError) as cm:
            Tick(load_sheet(mom), "t1", "1200-01-20", start="1200-01-01")
        self.assertIn("on its own", str(cm.exception))

    def test_from_after_the_last_tick_leaves_no_gap(self):
        self.pack({"traits": {"x": num()}, "flows": {"g": {"produce": {"x": 1}}}})
        v = self.sheet("v", start({"set": "x", "to": 0}))
        self.tick(v, "t1", "1200-01-05", start="1200-01-01")
        with self.assertRaises(SheetError) as cm:
            Tick(load_sheet(v), "t2", "1200-01-20", start="1200-01-10")
        self.assertIn("unsimulated", str(cm.exception))

    def test_many_short_ticks_cross_on_the_same_day_as_one_run(self):
        self.pack({"traits": {"done": num()}, "lists": {"p": {}},
                   "flows": {"dig": {"for_each": "p", "produce": {"entry.progress": "4/3"}}},
                   "transitions": {"p": {"cut": {"field": "progress", "at": 20, "effects": [
                       {"add": "done", "by": 1}]}}}})
        ev = start({"gain": "list.p", "id": "d", "entry": {"progress": 0}}, date="1199-12-01")
        one = self.sheet("one", ev)
        _, rep = self.tick(one, "t", "1200-01-15", start="1200-01-01")
        many = self.sheet("many", ev)
        fired = []
        for d in range(1, 16):
            _, r = self.tick(many, "t%d" % d, "1200-01-%02d" % d,
                             start="1200-01-01" if d == 1 else None)
            fired += [x["date"] for x in r.transitions]
        self.assertEqual(fired, [x["date"] for x in rep.transitions])
        self.assertEqual(fired, ["1200-01-15"])

    def test_one_sheet_mounted_under_two_ids(self):
        self.pack({"traits": {"x": num()}, "mounts": {"kid": {}},
                   "flows": {"g": {"for_each": "mounts.kid", "where": "entry.id == 'b'",
                                   "produce": {"x": 1}}}})
        self.sheet("kid", start())
        mom = self.sheet("mom", start({"set": "x", "to": 0},
                                      {"mount": "kid", "id": "a", "ref": "../kid"},
                                      {"mount": "kid", "id": "b", "ref": "../kid"}))
        self.tick(mom, "t1", "1200-01-05", start="1200-01-01")
        self.assertEqual(self.values(mom)[0]["x"], 5)

    def test_a_skipped_transition_effect_warns(self):
        self.pack({"traits": {"x": num()}, "lists": {"p": {}, "rooms": {}},
                   "flows": {"g": {"for_each": "p", "produce": {"entry.progress": 1}}},
                   "transitions": {"p": {"done": {"field": "progress", "at": 2, "effects": [
                       {"edit": "list.rooms", "id": "{room}", "fields": {"sealed": True}}]}}}})
        v = self.sheet("v", start({"gain": "list.p", "id": "d", "entry": {"progress": 0,
                                                                         "room": "nusery"}}))
        _, rep = self.tick(v, "t1", "1200-01-05", start="1200-01-01", write=False)
        self.assertTrue(any("nusery" in w["message"] for w in rep.warnings), rep.warnings)

    def test_undo_after_the_root_folder_moved(self):
        self.pack({"traits": {"x": num()}, "mounts": {"kid": {}},
                   "flows": {"g": {"produce": {"x": 1}}}})
        self.sheet("kid", start({"set": "x", "to": 0}))
        mom = self.sheet("mom", start({"set": "x", "to": 0},
                                      {"mount": "kid", "id": "k", "ref": "../kid"}))
        self.tick(mom, "t1", "1200-01-05", start="1200-01-01")
        self.tick(mom, "t2", "1200-01-10")
        os.rename(self.p("mom"), self.p("colony"))
        p = undo.plan(load_sheet(self.p("colony")), "1200-01-05")
        self.assertEqual(sorted(os.path.basename(f["path"]) for f in p["files"]),
                         ["tick-t2.json", "tick-t2.json"])

    def test_match_text_id_against_a_number(self):
        from sheetlib.expr import _key_eq
        self.assertTrue(_key_eq(2, "2"))
        self.assertTrue(_key_eq("2", 2.0))
        self.assertFalse(_key_eq(True, "True"))
        self.assertFalse(_key_eq(2, "02"))

    def test_art_var_names_must_be_fillable(self):
        self.pack({"traits": {"x": num()}})
        write_json(self.p("pack/shape.json"), {"id": "s", "groups": {}, "report": {
            "art": {"a": '<svg xmlns="http://www.w3.org/2000/svg"/>'},
            "cards": [{"label": "X", "value": "x",
                       "art": {"use": "a", "vars": {"fillColour": "'red'"}}}]}})
        with self.assertRaises(SheetError):
            load_sheet(self.sheet("v", start()))

    def test_art_var_inside_an_internal_reference(self):
        from sheetlib import art
        root = art.sanitise('<svg xmlns="http://www.w3.org/2000/svg"><linearGradient id="hot"/>'
                            '<symbol id="cell"/><rect fill="url(#{g})"/><use href="#{s}"/></svg>',
                            "t")
        out = art.render(root, "P", {"g": "hot", "s": "cell"})
        self.assertIn('fill="url(#P-hot)"', out)
        self.assertIn('href="#P-cell"', out)
        out = art.render(root, "P", {"g": "x) url(http://e.example", "s": "javascript:x"})
        self.assertNotIn("e.example", out)
        self.assertNotIn("javascript", out)

    def test_hand_edited_tick_metadata_never_tracebacks(self):
        self.pack({"traits": {"x": num()}, "flows": {"g": {"produce": {"x": 1}}},
                   "rolls": {"r": {"when": "x >= 2", "message": "m"}}})
        write_json(self.p("pack/shape.json"), {"id": "s", "groups": {}, "report": {
            "columns": [{"title": "Owed", "owed": True}], "since": True}})
        v = self.sheet("v", start({"set": "x", "to": 0}))
        self.tick(v, "t1", "1200-01-05", start="1200-01-01", checkpoint="day")
        path = self.p("v/history/tick-t1.json")
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        data["events"][0]["tick"] = "checkpoint"
        data["events"][-1]["tick"]["owed"] = ["r"]
        write_json(path, data)
        for args in (("validate", v, "--ticks"), ("report", v, "--since", "t1"),
                     ("tick", v, "--id", "t1", "--to", "1200-01-09", "--resume")):
            code, out, err = cli(*args)
            self.assertNotIn("Traceback", err, args)
        data["events"].insert(0, "a note")
        write_json(path, data)
        code, out, err = cli("validate", v, "--ticks")
        self.assertNotIn("Traceback", err)

    def test_event_stdin_with_a_bom(self):
        self.pack({"traits": {"x": num()}})
        v = self.sheet("v", start({"set": "x", "to": 0}))
        p = subprocess.run([sys.executable, SHEET_PY, "event", v, "--file", "-", "--source", "s01"],
                           input=b'\xef\xbb\xbf{"date":"1200-01-02","effects":[{"add":"x","by":5}]}',
                           capture_output=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)


class TestNightRound4(TickCase):
    def _pack(self):
        self.pack({"traits": {"x": num()}, "mounts": {"kid": {}},
                   "flows": {"g": {"produce": {"x": 1}}}})

    def test_child_mounted_mid_tick_after_ticking_alone_refuses(self):
        self._pack()
        kid = self.sheet("kid", start({"set": "x", "to": 0}))
        mom = self.sheet("mom", start({"set": "x", "to": 0}) + [{"date": "1200-01-15", "effects": [
            {"mount": "kid", "id": "k", "ref": "../kid"}]}])
        self.tick(mom, "t1", "1200-01-10", start="1200-01-01")
        self.tick(kid, "solo", "1200-01-20", start="1200-01-01")
        with self.assertRaises(SheetError):
            Tick(load_sheet(mom), "t2", "1200-01-31")

    def test_undo_keeps_a_childs_own_same_named_tick(self):
        self._pack()
        kid = self.sheet("kid", start({"set": "x", "to": 0}))
        mom = self.sheet("mom", start({"set": "x", "to": 0}) + [{"date": "1200-03-01", "effects": [
            {"mount": "kid", "id": "k", "ref": "../kid"}]}])
        self.tick(kid, "m2", "1200-02-28", start="1200-02-01")
        self.tick(mom, "m2", "1200-02-28", start="1200-02-01")
        with self.assertRaises(SheetError):
            undo.plan(load_sheet(mom), "1200-01-31")


class TestReportLeanAndMarkdown(TickCase):
    REPORT = TestReport.REPORT
    make = TestReport.make
    ART = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 4 4"><circle r="2"/></svg>'

    def _made(self):
        report = json.loads(json.dumps(self.REPORT))
        report["art"] = {"dot": self.ART}
        report["banner"] = "dot"
        report["divider"] = "dot"
        report["cards"][0]["art"] = "dot"
        report["meters"][0]["art"] = "dot"
        report["columns"][0]["art"] = "dot"
        v = self.make(report)
        self.tick(v, "t1", "1200-01-03", start="1200-01-01")
        return v

    def test_lean_widget(self):
        v = self._made()
        code, out, err = cli("report", v, "--lean", "--since", "t1", "--thread", "a <thread>")
        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith("<style>"))
        self.assertEqual(out.count("<svg"), 1)  # the card's art only: no banner/divider/meter/column art
        self.assertIn("3 folk, margin 0", out)
        self.assertIn("&lt;room 0&gt;", out)
        self.assertNotIn("<room", out)
        self.assertIn("and 3 more", out)
        self.assertIn("a &lt;thread&gt;", out)
        self.assertIn("dashed", out)
        self.assertIn("Since last skip", out)
        self.assertNotIn("<button", out)
        code, full, err = cli("report", v, "--inline", "--since", "t1", "--thread", "a <thread>")
        self.assertLess(len(out), len(full))

    def test_markdown(self):
        v = self._made()
        code, out, err = cli("report", v, "--md", "--since", "t1", "--thread", "a <thread>")
        self.assertEqual(code, 0, err)
        self.assertNotIn("<", out.replace("\\<", ""))
        self.assertNotIn("svg", out)
        self.assertIn("**day 1200-01-03**", out)
        self.assertIn("- **Folk** 3 · 1.2 each", out)
        self.assertNotIn("Honey", out)
        self.assertIn("- **Food** 4 of 10 · \\<b\\>", out)
        self.assertIn("- \\<room 0\\> (farm)", out)
        self.assertIn("- and 3 more", out)
        self.assertIn("- thread: a \\<thread\\>", out)
        self.assertIn("**Since last skip**", out)

    def test_modes_exclude_each_other(self):
        v = self._made()
        code, out, err = cli("report", v, "--md", "--lean")
        self.assertEqual(code, 2)
