"""Tick stops, roll baselines (K), guarded/held transitions that gain rows, rerolls
(identical gains, --resume, undo), bit builtins and the summary view.
Synthetic packs only."""
import json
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


if __name__ == "__main__":
    unittest.main()
