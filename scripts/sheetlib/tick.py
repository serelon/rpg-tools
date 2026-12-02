"""The tick: advance a sheet (and its mounted subtree) through time, day by
day, and write what the flows produced as ordinary ledger events (record
``docs/plans/2026-11-25-sheet-ticks-flows.md``).

Doctrine:
* **Stored as paid.** The written numbers stand; later ledger edits never
  rewrite an old tick.
* **The tick never rolls.** It reports rolls that came due and keeps going.
* **One file per tick per ledger** (``history/tick-<id>.json``); retracting a
  tick is deleting those files.

One day, for the whole tree:
  1. ledger events dated that day are applied (children first);
  2. dawn: capacities reset, providers offer their hours;
  3. occurrences fire (root only), then flows by priority (children's flows
     first). Rates are read from the dawn state; availability from working
     balances, so earlier priorities are served first;
  4. balances are written back; stocks over their ``max`` overflow;
  5. transitions fire where an entry field crossed its threshold;
  6. rolls whose ``when`` turned true are flagged;
  7. on checkpoint days the difference between the simulation and the ledger
     (a shadow fold of the ledger plus everything this tick wrote) is written.

``shortcut: daily stepping only; event-driven jumps (solve for the next change)
are unbuilt. Add them when a benchmark says the stepper is too slow, and keep
the stepper as the reference they must match.``
``shortcut: the simulation folds without anchors (the unanchored state).``
"""
import copy
import math
import os
import re

from . import dates
from .expr import ExprError, SheetError, is_number, normalise
from .flows import Diet
from .fold import Engine, Event, Folder, NullSink, Sink, StateEnv, check_event, collect_events
from .mounts import MountContext, live_mounts, namespace_of

EPS = 1e-9
# thresholds: stored ticks round fractions to 6 places, so a resumed tick may sit 5e-7 under
# a value an unbroken run reaches exactly; compare at that precision (or it fires a day late)
TEPS = 1e-6
PLACES = 9  # tick files store fractions to 9 places (6 before 2026-12-02: compared at 6)
CHECKPOINTS = ("day", "week", "month", "skip")
_TPL = re.compile(r"\{([a-z_][a-z0-9_]*)\}")


class TickError(SheetError):
    pass


def _num(v):
    return v if is_number(v) and not isinstance(v, bool) else 0


class Report:
    def __init__(self):
        self.flows = {}       # sheet -> flow -> {runs, short_days}
        self.overflow = {}    # sheet -> stock -> amount
        self.transitions = []
        self.owed = []
        self.hours = {}       # sheet -> cap -> provider -> flow -> hours
        self.assignments = []
        self.warnings = []
        self.stocks = {}      # sheet -> key -> [start, end]
        self.files = []


# ------------------------------------------------------------------ sim

class Sim:
    """One sheet of the tick tree: a simulated fold and a shadow of the ledger."""

    def __init__(self, sheet, tick, path_stack):
        if tick.ignore:
            sheet = sheet.with_history([hf for hf in sheet.history if hf.stem not in tick.ignore])
        self.sheet = sheet
        self.tick = tick
        self.model = sheet.model
        self.rules = sheet.model.tick
        self.cal = sheet.calendar
        self.name = sheet.id or os.path.basename(sheet.dir)
        quiet = Engine(self.model, NullSink(), self.cal)
        self.loud = Engine(self.model, tick.sink, self.cal)
        events = collect_events(sheet, NullSink())
        creation = [e for e in events if e.kind == "creation"]
        first = creation[0].order() if creation else None
        self.folder = Folder(quiet, first)
        self.shadow = Folder(Engine(self.model, NullSink(), self.cal), first)
        self.env = StateEnv(self.loud, self.folder.state)
        ctx = MountContext(sheet, None, provider=self.child_ns)
        for eng in (quiet, self.loud, self.shadow.e):
            eng.mount_ctx = ctx
        self.events = [(self.cal.day_of_key(e.key), e) for e in events]
        self.ev_i = 0
        self.children = {}  # path -> Sim (shared: one Sim per sheet per tick)
        self.out = []
        self.n_out = 0
        self.was_active = False
        self.tr_prev = {}  # (list, id, transition) -> (field at end of day, at) of the last day seen
        tick.registry[os.path.realpath(sheet.path)] = self  # a symlinked alias is one sheet
        stack = path_stack + [os.path.realpath(sheet.path)]
        for path in self.mount_paths(tick.end):
            real = os.path.realpath(path)
            if real in stack:
                raise TickError("mount cycle: %s" % " -> ".join(stack + [real]))
            if real not in tick.registry:
                from .loader import load_sheet
                Sim(load_sheet(path), tick, stack)
            self.children[path] = tick.registry[real]

    def mount_paths(self, end):
        out = []
        for day, e in self.events:
            if day > end:
                break
            for eff in e.effects:
                if "mount" in eff:
                    p = self.path_of(eff["ref"])
                    if p not in out:
                        out.append(p)
        return out

    def attached(self, sim, day):
        """True when ``sim`` is live-mounted somewhere under this sheet on ``day``
        (by the mount and unmount events up to that day)."""
        live = {}
        for d, e in self.events:
            if d > day:
                break
            for eff in e.effects:
                if "mount" in eff and isinstance(eff.get("ref"), str):
                    live[(eff["mount"], eff.get("id"))] = self.path_of(eff["ref"])
                elif "unmount" in eff:
                    live.pop((eff["unmount"], eff.get("id")), None)
        for path in live.values():
            c = self.children.get(path)
            if c is sim or (c is not None and c is not self and c.attached(sim, day)):
                return True
        return False

    def path_of(self, ref):
        p = os.path.normpath(os.path.join(self.sheet.dir, ref))
        if os.path.isdir(p):
            p = os.path.join(p, "sheet.json")
        return os.path.abspath(p)

    def active(self, seen=None):
        """Post-order over children live-mounted now: children before parents, each once.
        A child that is not mounted anywhere in the tree today does not tick."""
        seen = set() if seen is None else seen
        real = os.path.realpath(self.sheet.path)
        if real in seen:
            return []
        seen.add(real)
        out = []
        for kind in list(self.folder.state.mounts):
            for mt in live_mounts(self.folder.state, kind):
                c = self.child_of(mt)
                if c is not None:
                    out.extend(c.active(seen))
        out.append(self)
        return out

    def child_of(self, mt):
        return self.children.get(self.path_of(mt.ref))

    def child_ns(self, mt):
        c = self.child_of(mt)
        if c is None:
            return None
        st = c.folder.state
        if c._ns is None or c._ns[0] != (st.version, mt.id):  # one sheet may mount twice
            c._ns = ((st.version, mt.id), namespace_of(c.env, c.model, c.sheet.name, mt.id))
        return c._ns[1]

    _ns = None

    # -- ledger
    def apply_until(self, day, both=True):
        while self.ev_i < len(self.events) and self.events[self.ev_i][0] <= day:
            e = self.events[self.ev_i][1]
            self.folder.apply_event(e)
            if both:
                self.shadow.apply_event(e)
            self.ev_i += 1

    def set_today(self, day):
        for eng in (self.folder.e, self.loud, self.shadow.e):
            eng.today = day
        self.folder.state.bump()  # derived values and the list view read today(): a new day
        # is a new state, or a day with no ledger event sees yesterday's ages

    # -- balances
    def dawn(self):
        self.bal = {}
        self.dawn_vals = {}
        self.caps = {}
        self.providers = {}
        for cid, c in self.rules.capacities.items():
            site = "capacities.%s" % cid
            if "providers" not in c:
                self.caps[cid] = max(0, _num(self.ev(c["amount"], {}, site + ".amount")))
                continue
            offers = {}
            for row in self.env.list_view().get(c["providers"], []):
                loc = {"entry": row}
                budget = max(0, _num(self.ev(c["amount"], loc, site + ".amount")))
                keys = self.ev(c["keys"], loc, site + ".keys") if c.get("keys") else None
                if isinstance(keys, list):
                    keys = {k: 1 for k in keys if isinstance(k, str)}
                elif isinstance(keys, dict):
                    keys = {k: v for k, v in keys.items() if is_number(v) and v > 0}
                else:
                    keys = {}
                offers[row["id"]] = [budget, keys]
            self.providers[cid] = offers

    def ev(self, slot, local, site):
        return self.loud.ev(self.env, slot, local, site)

    def _read(self, bk):
        st = self.folder.state
        if bk[0] == "t":
            v = st.values.get(bk[1])
            if v is None:
                v = self.folder.e.default(self.folder.env, bk[1])
            return v
        e = (st.lists.get(bk[1]) or {}).get(bk[2])
        return None if e is None else e.data.get(bk[3])

    def get(self, bk):
        if bk not in self.bal:
            v = self._read(bk)
            self.bal[bk] = v
            self.dawn_vals[bk] = v
        return self.bal[bk]

    def add(self, bk, d):
        self.bal[bk] = _num(self.get(bk)) + d

    def write_back(self):
        st = self.folder.state
        for bk, v in self.bal.items():
            if v == self.dawn_vals.get(bk) and bk in self.dawn_vals:
                continue
            if bk[0] == "t":
                st.values[bk[1]] = v
                st.retired.discard(bk[1])
            else:
                e = (st.lists.get(bk[1]) or {}).get(bk[2])
                if e is not None and not e.retired:
                    e.data[bk[3]] = v
        st.bump()

    def overflow(self, report):
        for bk in list(self.bal):
            if bk[0] != "t":
                continue
            td = self.model.tdef(bk[1])
            if "max" not in td.d:
                continue
            lo, hi = self.folder.e.bounds(self.folder.env, bk[1])
            v = self.bal[bk]
            if not is_number(hi) or not is_number(v) or v <= hi + EPS:
                continue
            excess = v - hi
            self.bal[bk] = hi
            ov = report.overflow.setdefault(self.name, {})
            ov[bk[1]] = ov.get(bk[1], 0) + excess
            dest = td.get("overflow", "lost")
            if dest != "lost":
                self.add(("t", dest), excess)
                td2 = self.model.tdef(dest)
                if "max" in td2.d:
                    _, hi2 = self.folder.e.bounds(self.folder.env, dest)
                    if is_number(hi2) and self.bal[("t", dest)] > hi2:
                        spill = self.bal[("t", dest)] - hi2
                        self.bal[("t", dest)] = hi2
                        ov[dest] = ov.get(dest, 0) + spill

    # -- synthetic events
    def write_event(self, raw, apply_sim=True):
        fatal, probs = check_event(raw)
        if fatal or probs:
            self.tick.sink.warn("invalid-event", "%s: tick event skipped: %s"
                                % (self.name, "; ".join([fatal] if fatal else probs)))
            return False
        self.n_out += 1
        e = _event(raw, "tick-%s#%d" % (self.tick.id, self.n_out), 10 ** 6, self.n_out)
        if apply_sim:
            # the fold skips an effect it can't apply (an edit on a row that isn't live, a
            # gain on an id already live): say so now, not at the next validate
            f = self.folder
            saved, f.sink = f.sink, Sink()
            try:
                f.apply_event(e)
            finally:
                got, f.sink = f.sink, saved
            for w in got.warnings:
                if w["code"] != "expr-error":
                    self.tick.sink.warn(w["code"], "%s: %s" % (self.name, w["message"]))
        self.shadow.apply_event(e)
        self.out.append(raw)
        return True


def _event(raw, ref, file_index, idx):
    from . import dates
    e = Event()
    e.ref = ref
    e.date = raw["date"]
    e.key = dates.sort_key(raw["date"])
    e.seq = None
    e.file_index = file_index
    e.event_index = idx
    e.raw = raw
    e.effects = list(raw["effects"])
    e.kind = None
    e.gm_only = bool(raw.get("gm_only"))
    e.free = raw.get("free")
    e.satisfies = None
    e.when = raw.get("when")
    e.note = raw.get("note")
    e.source = raw.get("source")
    e.has_anchor = False
    e.pos = 0
    return e


# ------------------------------------------------------------------ the tick

class Tick:
    def __init__(self, sheet, tick_id, end, start=None, occurrences=(), checkpoint="month",
                 ignore=(), stops=True):
        if not isinstance(tick_id, str) or not re.match(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$", tick_id):
            raise TickError("invalid tick id %r" % (tick_id,))
        if checkpoint not in CHECKPOINTS:
            raise TickError("checkpoint must be one of %s" % ", ".join(CHECKPOINTS))
        self.id = tick_id
        self.cal = sheet.calendar
        self.end = self.cal.day(end, end=True)
        self.checkpoint = checkpoint
        self.ignore = set(ignore)  # history stems left out (re-running a tick for drift)
        self.stops_on = stops      # honour "stop": true on rolls and transitions
        self.stops = []            # what stopped this tick (on its last day)
        self.requested = self.end
        self.occ_raw = [[n, d, dict(p or {})] for n, d, p in occurrences]
        self.sink = Sink()
        self._amt_warned = set()
        self.report = Report()
        self.registry = {}
        self.root = Sim(sheet, self, [])
        self.sims = list(self.registry.values())
        from .loader import unreadable
        bad = ["%s: %s" % (s.name, m) for s in self.sims for m in unreadable(s.sheet)]
        if bad:
            raise TickError("can't tick over a partial ledger (fix the file first):\n  "
                            + "\n  ".join(bad))
        per = self._guard()
        last = per.get(self.root)  # this sheet's own last tick sets the start
        if start is None:
            if last is None:
                raise TickError("first tick of this sheet: give --from")
            self.start = last + 1
        else:
            self.start = self.cal.day(start)
        if self.start > self.end:
            raise TickError("nothing to tick: starts %s, after %s"
                            % (self.cal.date(self.start), self.cal.date(self.end)))
        if last is not None and self.start <= last:
            raise TickError("overlaps an earlier tick (ticked through %s)" % self.cal.date(last))
        if last is not None and self.start > last + 1:
            raise TickError("--from %s leaves %s to %s unsimulated (ticked through %s): leave "
                            "out --from to go on from there" % (
                                self.cal.date(self.start), self.cal.date(last + 1),
                                self.cal.date(self.start - 1), self.cal.date(last)))
        # a mounted sheet that ticked on its own past our start would be ticked twice; one
        # that is unmounted by then is a free sheet and sits the tree tick out
        ahead = [(sim, d) for sim, d in per.items() if sim is not self.root
                 and d >= self.start and any(self.root.attached(sim, day)
                                             for day in range(self.start, min(d, self.end) + 1))]
        if ahead:
            raise TickError("%s ticked on its own through %s, past %s's start %s: undo that "
                            "tick from %s first" % (
                                ", ".join(s.name for s, _ in ahead),
                                self.cal.date(max(d for _, d in ahead)), self.root.name,
                                self.cal.date(self.start), ", ".join(s.name for s, _ in ahead)))
        self.occ = {}
        for name, date, params in occurrences:
            if name not in self.root.rules.occurrences:
                raise TickError("unknown occurrence %r" % name)
            d = self.cal.day(date)
            if not self.start <= d <= self.end:
                raise TickError("occurrence %s@%s is outside the tick" % (name, date))
            self.occ.setdefault(d, []).append((name, dict(params or {})))

    def _guard(self):
        """Each sheet's latest ticked-through day (Sim -> day); refuses a reused id."""
        per = {}
        for sim in self.sims:
            for hf in sim.sheet.history:
                if hf.stem == "tick-%s" % self.id:
                    thr = [r["tick"].get("through") for r in hf.events if isinstance(r, dict)
                           and isinstance(r.get("tick"), dict) and r["tick"].get("end")]
                    raise TickError("%s already has history/tick-%s.json (ticked through %s): "
                                    "--resume shows what it wrote; `sheet.py undo` retracts it"
                                    % (sim.name, self.id, thr[-1] if thr else "?"))
                for raw in hf.events:
                    t = raw.get("tick") if isinstance(raw, dict) else None
                    if isinstance(t, dict) and dates.is_valid(t.get("through")):
                        d = self.cal.day(t["through"])
                        per[sim] = max(per.get(sim, d), d)
        return per

    # -- run
    def run(self):
        for sim in self.sims:
            sim.set_today(self.start - 1)
            sim.apply_until(self.start - 1)
            self._carry_in(sim)
            sim.start_vals = {}
            self._tr_seed(sim)
        self.prev_rolls = {}
        for sim in self.sims:  # what was already true at the end of the day before the tick
            self._rolls(sim, self.start - 1, baseline=True)
        day = self.start
        while day <= self.end:
            self._day(day)
            day += 1
        dropped = [o for o in self.occ_raw if self.cal.day(o[1]) > self.end]
        if dropped:
            self.occ_raw = [o for o in self.occ_raw if self.cal.day(o[1]) <= self.end]
            self.report.dropped_occurrences = dropped
        self._finish()
        return self.report

    def _carry_in(self, sim):
        # the carry of the latest tick (by day, not by text: "-0101" sorts after "-0100"),
        # and none when that tick ended on whole numbers, not an older tick's
        best, best_d = None, None
        for hf in sim.sheet.history:
            for raw in hf.events:
                t = raw.get("tick") if isinstance(raw, dict) else None
                if isinstance(t, dict) and t.get("end") and dates.is_valid(t.get("through")):
                    d = self.cal.day(t["through"], end=True)
                    if d < self.start and (best_d is None or d > best_d):
                        best, best_d = t, d
        if best and isinstance(best.get("carry"), dict):
            st = sim.folder.state
            for k, v in best["carry"].items():
                if is_number(v) and is_number(st.values.get(k)):
                    st.values[k] = st.values[k] + v
            st.bump()

    def _day(self, day):
        for sim in self.sims:
            sim.set_today(day)
            sim.apply_until(day)
        act = self.root.active()
        for sim in act:
            sim.was_active = True
            self._seed_rolls(sim)
            sim.dawn()
        for name, params in self.occ.get(day, []):
            od = self.root.rules.occurrences[name]
            for flow in od["flows"]:
                self._flow(self.root, flow, {"occ": params})
            if od.get("roll"):
                self._owe(self.root, day, "occurrence:%s" % name, od["roll"], None)
        for sim in act:
            for flow in sim.rules.flows:
                self._flow(sim, flow, {})
        for sim in act:
            sim.overflow(self.report)
            fields = self._watched(sim)
            sim.write_back()
            self._transitions(sim, day, fields)
            self._rolls(sim, day)
        if self.stops and day < self.end:
            self.end = day  # a decision is due: the whole tree finishes the day, then stops
        if self._is_checkpoint(day):
            for sim in self.sims:
                if sim.was_active:
                    self._checkpoint(sim, day, final=day == self.end)

    def _is_checkpoint(self, day):
        if day == self.end or self.checkpoint == "day":
            return True
        if self.checkpoint == "week":
            return (day - self.start + 1) % 7 == 0
        if self.checkpoint == "month":
            return self.cal.date(day)[:-3] != self.cal.date(day + 1)[:-3]
        return False

    # -- flows
    def _flow(self, sim, flow, base_local):
        if flow.each is None:
            insts = [(dict(base_local), None)]
        elif flow.each[0] == "list":
            rows = sim.env.list_view().get(flow.each[1], [])
            insts = [(dict(base_local, entry=r), r["id"]) for r in rows]
        else:
            insts = []
            for mt in live_mounts(sim.folder.state, flow.each[1]):
                ns = sim.child_ns(mt)
                if ns is not None:
                    insts.append((dict(base_local, entry=ns), mt))
        if flow.where is not None:
            insts = [i for i in insts if sim.ev(flow.where, i[0], flow.site + ".where")]
        if flow.order is not None:
            keyed = []
            for i in insts:
                k = sim.ev(flow.order, i[0], flow.site + ".order")
                keyed.append(((0, k) if is_number(k) else (1, str(k)), _iid(i[1]), i))
            keyed.sort(key=lambda t: (t[0], t[1]))
            insts = [t[2] for t in keyed]
        for local, inst in insts:
            self._instance(sim, flow, local, inst)

    def _bk(self, sim, t, inst, flow):
        """Target → (sim, balance key) or None."""
        if t.kind == "trait":
            return sim, ("t", t.key)
        if t.kind == "entry":
            return sim, ("e", flow.each[1], inst, t.key)
        if t.kind == "capacity":
            return sim, ("c", t.key)
        s = sim.child_of(inst) if t.kind == "child" else sim
        for kind, mid in t.mount or ():
            if s is None:
                return None
            mt = (s.folder.state.mounts.get(kind) or {}).get(mid)
            s = None if mt is None or mt.retired else s.child_of(mt)
        return (s, ("t", t.key)) if s is not None else None

    def _avail(self, sim, t, inst, flow):
        loc = self._bk(sim, t, inst, flow)
        if loc is None:
            return 0
        s, bk = loc
        if bk[0] == "c":
            return s.caps.get(bk[1], 0)
        return max(0, _num(s.get(bk)))

    def _take(self, sim, t, inst, flow, amount):
        loc = self._bk(sim, t, inst, flow)
        if loc is None:
            return
        s, bk = loc
        if bk[0] == "c":
            s.caps[bk[1]] = s.caps.get(bk[1], 0) - amount
        else:
            s.add(bk, -amount)

    def _put(self, sim, t, inst, flow, amount):
        loc = self._bk(sim, t, inst, flow)
        if loc is None:
            self.sink.warn("tick", "%s: %s has no live target %s" % (sim.name, flow.site, t.src))
            return
        s, bk = loc
        s.add(bk, amount)

    def _amt(self, sim, args):
        """A flow amount: a number, or 0 with one warning per site (a typo'd --occur value is
        text, and silently hauling nothing is worse than a line on stderr)."""
        slot, local, site = args
        v = sim.ev(slot, local, site)
        if v is not None and not (is_number(v) and not isinstance(v, bool)):
            if (sim.name, site) not in self._amt_warned:
                self._amt_warned.add((sim.name, site))
                self.sink.warn("tick", "%s: %s is not a number (%r); counted as 0"
                               % (sim.name, site, v))
            return 0
        return _num(v)

    def _instance(self, sim, flow, local, inst):
        site = flow.site
        if flow.active is not None and not sim.ev(flow.active, local, site + ".active"):
            return
        achs = []
        simple = []
        diets = []
        for c in flow.consume:
            if isinstance(c, Diet):
                need = max(0, self._amt(sim, (c.need, local, site + ".consume.%s.need" % c.label)))
                srcs = []
                fill = 0
                for t, ratio, above in c.sources:
                    r = self._amt(sim, (ratio, local, site + ".ratio")) if not is_number(ratio) else ratio
                    if r <= 0:
                        continue
                    floor_ = self._amt(sim, (above, local, site + ".above")) if above is not None else 0
                    av = max(0, self._avail(sim, t, inst, flow) - floor_)
                    srcs.append((t, r, av))
                    fill += av / r
                diets.append((need, srcs))
                if need > EPS:
                    achs.append(min(1, fill / need))
            else:
                amt = max(0, self._amt(sim, (c.amount, local, site + ".consume.%s" % c.target.src)))
                simple.append((c.target, amt))
                if amt > EPS:
                    achs.append(min(1, self._avail(sim, c.target, inst, flow) / amt))
        plans = []
        for nd in flow.needs:
            amt = max(0, self._amt(sim, (nd.amount, local, site + ".needs.%s.amount" % nd.cap)))
            key = sim.ev(nd.key, local, site + ".needs.%s.key" % nd.cap) if nd.key else None
            plan, work, chosen = self._plan(sim, nd, key, amt, local)
            plans.append((nd, amt, plan, chosen))
            if amt > EPS:
                achs.append(min(1, work / amt))
        f = min(achs) if achs else 1
        f = max(0, f)
        for t, amt in simple:
            self._take(sim, t, inst, flow, f * amt)
        sub = 0
        need_total = 0
        for need, srcs in diets:
            remaining = f * need
            need_total += need
            for i, (t, r, av) in enumerate(srcs):
                take = min(remaining, av / r)
                if take <= 0:
                    continue
                self._take(sim, t, inst, flow, take * r)
                remaining -= take
                if i > 0:
                    sub += take
        for nd, amt, plan, chosen in plans:
            self._spend(sim, nd, plan, f * amt, flow, inst, chosen, local)
        for p in flow.produce:
            amt = self._amt(sim, (p.amount, local, site + ".produce.%s" % p.target.src))
            if amt:
                self._put(sim, p.target, inst, flow, f * amt)
        if flow.short is not None and f < 1 - EPS:
            self._put(sim, flow.short, inst, flow, 1 - f)
        if flow.substituted is not None and need_total > EPS and sub > EPS:
            self._put(sim, flow.substituted, inst, flow, sub / need_total)
        st = self.report.flows.setdefault(sim.name, {}).setdefault(
            flow.id, {"runs": 0, "short_days": 0})
        st["runs"] += 1
        st["short_days"] += 1 - f

    # -- providers
    def _plan(self, sim, nd, key, amount, local):
        offers = sim.providers.get(nd.cap, {})

        def rate(pid):
            return offers[pid][1].get(key, 0) if key is not None else 1

        def flex(pid):
            return (len(offers[pid][1]), -offers[pid][0], pid)
        cands = [p for p in offers if rate(p) > 0]
        if nd.assign == "sticky":
            cur = (local.get("entry") or {}).get(nd.field)
            chosen = cur if cur in offers and rate(cur) > 0 else None
            if chosen is None:
                free = [p for p in cands if offers[p][0] > EPS]
                # shortcut: greedy least-flexible-first; switch to max-flow if a pack shows a
                # wrong starve (every shortfall is reported, so a misallocation is visible)
                chosen = min(free, key=flex) if free else None
            if chosen is None:
                return [], 0, None
            work = min(amount, offers[chosen][0] * rate(chosen))
            return [(chosen, rate(chosen))], work, chosen
        plan, work = [], 0
        for p in sorted(cands, key=flex):
            if work >= amount - EPS:
                break
            w = min(amount - work, offers[p][0] * rate(p))
            if w > EPS:
                plan.append((p, rate(p)))
                work += w
        return plan, work, None

    def _spend(self, sim, nd, plan, work, flow, inst, chosen, local):
        offers = sim.providers.get(nd.cap, {})
        hours = self.report.hours.setdefault(sim.name, {}).setdefault(nd.cap, {})
        for pid, r in plan:
            if work <= EPS:
                break
            w = min(work, offers[pid][0] * r)
            h = w / r
            offers[pid][0] -= h
            work -= w
            per = hours.setdefault(pid, {})
            per[flow.id] = per.get(flow.id, 0) + h
        if nd.assign == "sticky" and chosen is not None:
            cur = (local.get("entry") or {}).get(nd.field)
            if cur != chosen:
                bk = ("e", flow.each[1], inst, nd.field)
                sim.get(bk)
                sim.bal[bk] = chosen
                self.report.assignments.append({"sheet": sim.name, "date": self.cal.date(
                    sim.folder.e.today), "entry": inst, "capacity": nd.cap,
                    "from": cur, "to": chosen})

    # -- transitions, rolls
    def _watched(self, sim):
        """Every live row's transition fields → (value at dawn, live). Live rows can fire: the
        day's flows moved them, or they are held. The rest only refresh yesterday's value (so
        a split tick equals one run): a hand edit on a row no flow works is the GM's own
        resolution (s04: "status done, progress 40"), not a crossing."""
        out = {}
        for lname, ts in sim.rules.transitions.items():
            fields = {t["field"] for t in ts}
            for bk, v in sim.bal.items():
                if bk[0] == "e" and bk[1] == lname and bk[3] in fields:
                    out[bk] = (sim.dawn_vals.get(bk), True)
            for e in sim.folder.state.live_entries(lname):
                held = any(e.data.get("held_%s" % t["id"]) for t in ts)
                for f in fields:
                    out.setdefault(("e", lname, e.data["id"], f), (e.data.get(f), held))
        return out

    def _tr_seed(self, sim):
        """Each watched row's field and threshold at the end of the day before the tick, so a
        ledger event on the first day that jumps a field past its threshold still crosses."""
        st = sim.folder.state
        for lname, ts in sim.rules.transitions.items():
            for row in sim.env.list_view().get(lname, []):
                e = (st.lists.get(lname) or {}).get(row["id"])
                for t in ts:
                    at = sim.ev(t["at"], {"entry": dict(row)}, "transitions.%s.%s.at" % (lname, t["id"]))
                    if is_number(at) and e is not None:
                        sim.tr_prev[(lname, row["id"], t["id"])] = (row.get(t["field"]), at, e)

    def _transitions(self, sim, day, watched):
        for (_, lname, eid, field), (before, live) in watched.items():
            e = (sim.folder.state.lists.get(lname) or {}).get(eid)
            if e is None or e.retired:
                continue
            after = e.data.get(field)  # read once, as stored ticks were made (replay stays equal)
            ts = [t for t in sim.rules.transitions[lname] if t["field"] == field]
            guarded = any(t.get("when") is not None for t in ts)
            if guarded:
                # with guards the order matters: lowest threshold first, each reading the
                # live value, so a hold (or a fired reset) is what the next one sees
                base = next((dict(r) for r in sim.env.list_view().get(lname, [])
                             if r["id"] == eid), dict(e.data))
                keyed = []
                for n, t in enumerate(ts):
                    at0 = sim.ev(t["at"], {"entry": base}, "transitions.%s.%s.at" % (lname, t["id"]))
                    # ties: unguarded first, so a hold never blocks (or owes) on a value an
                    # equal-threshold sibling consumes the same day
                    keyed.append((at0 if is_number(at0) else float("inf"),
                                  1 if t.get("when") is not None else 0, n, t))
                ts = [k[3] for k in sorted(keyed, key=lambda k: k[:3])]
            seen = {}
            for t in ts:
                if guarded:
                    if e.retired:
                        break
                    after = e.data.get(field)
                hk = "held_%s" % t["id"]
                held = bool(e.data.get(hk))
                # the list-view row: stored fields plus computed list fields
                row = next((dict(r) for r in sim.env.list_view().get(lname, [])
                            if r["id"] == eid), dict(e.data))
                row["_date"] = self.cal.date(day)
                at = sim.ev(t["at"], {"entry": row}, "transitions.%s.%s.at" % (lname, t["id"]))
                if not is_number(at):
                    continue
                seen[t["id"]] = at
                # crossed: below the threshold at the end of yesterday (field and threshold as
                # they were then), at or past it now. Measured against yesterday's end, not
                # today's dawn, so a ledger event that jumps the field (or moves the threshold
                # under it) still counts.
                if not live:
                    continue
                prev = sim.tr_prev.get((lname, eid, t["id"]))
                if prev is not None and prev[2] is not e:
                    prev = None  # retired and gained again: a new row, not yesterday's
                # (or below at dawn: a ledger reset the day's flows carried back past it)
                was_below = (prev is not None and _num(prev[0]) + TEPS < prev[1]) \
                    or _num(before) + TEPS < at
                crossed = was_below and at <= _num(after) + TEPS
                if held and _num(after) < at - TEPS:  # fell back below: the blocked spell is over
                    e.data[hk] = False
                    sim.folder.state.bump()
                    held = False
                if not (crossed or (held and _num(after) >= at - TEPS)):
                    continue
                if t.get("when") is not None and not sim.ev(
                        t["when"], {"entry": row}, "transitions.%s.%s.when" % (lname, t["id"])):
                    e.data[field] = normalise(at)  # held at the threshold until the guard opens
                    after = at  # later transitions on this field see the held value
                    if not held:
                        e.data[hk] = True
                        if t.get("blocked"):
                            self._owe(sim, day, "blocked:%s" % t["id"], t["blocked"], eid,
                                      stop=t.get("stop"))
                    sim.folder.state.bump()
                    continue
                if held:
                    e.data[hk] = False
                    sim.folder.state.bump()
                effects = [self._template(sim, x, row, lname, t["id"]) for x in t["effects"]]
                raw = {"date": self.cal.date(day),
                       "when": "tick %s: %s %s" % (self.id, t["id"], eid),
                       "source": "tick-%s" % self.id, "effects": effects, "free": "tick",
                       "tick": {"id": self.id, "kind": "transition"}}
                if sim.write_event(raw):
                    self.report.transitions.append({"sheet": sim.name, "date": raw["date"],
                                                    "list": lname, "entry": eid,
                                                    "transition": t["id"]})
                if t.get("roll") or t.get("stop"):
                    self._owe(sim, day, "transition:%s" % t["id"], t.get("roll") or t["id"], eid,
                              stop=t.get("stop"))
            cur = (sim.folder.state.lists.get(lname) or {}).get(eid)  # after any effects
            end = (cur or e).data.get(field)
            for tid, at in seen.items():
                sim.tr_prev[(lname, eid, tid)] = (end, at, cur or e)

    def _template(self, sim, eff, row, lname, tid):
        out = {}
        for k, v in eff.items():
            if k in ("by_expr", "to_expr"):
                val = sim.ev(v, {"entry": row}, "transitions.%s.%s.%s" % (lname, tid, k))
                out["by" if k == "by_expr" else "to"] = normalise(val)
            else:
                out[k] = _subst(v, row)
        return out

    def _owe(self, sim, day, rid, message, entry, stop=False):
        o = {"sheet": sim.name, "date": self.cal.date(day), "roll": rid, "message": message}
        if entry is not None:
            o["entry"] = entry
        if stop:
            o["stop"] = True
            if self.stops_on:
                self.stops.append(o)
        self.report.owed.append(o)

    def _seed_rolls(self, sim):
        """Rows new today (ledger gains) take their baseline before the day's flows, so a
        row gained false and pushed true by today's flows is a change; one gained already
        true is not."""
        for rid, rd in sim.rules.rolls.items():
            if rd["scope"] == "sheet":
                continue
            for r in sim.env.list_view().get(rd["scope"][5:], []):
                k = (sim.name, rid, r["id"])
                if k not in self.prev_rolls:
                    self.prev_rolls[k] = bool(sim.ev(rd["when"], {"entry": r},
                                                     "rolls.%s.when" % rid))

    def _rolls(self, sim, day, baseline=False):
        sim.set_today(day)
        for rid, rd in sim.rules.rolls.items():
            if rd["scope"] == "sheet":
                items = [(None, {})]
            else:
                items = [(r["id"], {"entry": r})
                         for r in sim.env.list_view().get(rd["scope"][5:], [])]
            for eid, loc in items:
                now = bool(sim.ev(rd["when"], loc, "rolls.%s.when" % rid))
                k = (sim.name, rid, eid)
                # a row first seen with its condition already true is not a change
                was = self.prev_rolls.get(k, now if eid is not None else False)
                if not baseline and now and not was:
                    self._owe(sim, day, rid, rd["message"], eid, stop=rd.get("stop"))
                self.prev_rolls[k] = now

    # -- checkpoints
    def _checkpoint(self, sim, day, final):
        effects = _diff(sim)
        if not effects and not final:
            return
        t = {"id": self.id, "kind": "checkpoint", "from": self.cal.date(self.start),
             "through": self.cal.date(day)}
        if final:
            t["end"] = True
            t["checkpoint"] = self.checkpoint
            # the sheet that ran the tick, from this ledger's dir (undo retracts whole ticks)
            t["root"] = os.path.relpath(self.root.sheet.dir, sim.sheet.dir).replace(os.sep, "/")
            if self.occ_raw:
                t["occur"] = [o for o in self.occ_raw if self.cal.day(o[1]) <= day]
            if self.stops:
                t["stopped"] = [dict(o) for o in self.stops]
                t["requested"] = self.cal.date(self.requested)
            carry = {}
            for k, v in sim.folder.state.values.items():
                if _integer(sim.model, k) and is_number(v):
                    c = v - _round(v)
                    if abs(c) > EPS:
                        carry[k] = round(c, 6)
            if carry:
                t["carry"] = carry
            owed = [o for o in self.report.owed if o["sheet"] == sim.name]
            if owed:
                t["owed"] = owed
        raw = {"date": self.cal.date(day), "when": "tick %s: %s" % (
            self.id, "end" if final else "checkpoint"), "source": "tick-%s" % self.id,
            "effects": effects, "free": "tick", "tick": t}
        sim.write_event(raw, apply_sim=False)

    def _finish(self):
        self.report.warnings = list(self.sink.warnings)
        for sim in self.sims:
            stocks = {}
            for k, v in sim.folder.state.values.items():
                if is_number(v):
                    stocks[k] = normalise(round(v, 6))
            self.report.stocks[sim.name] = stocks

    # -- writing
    def plan_writes(self):
        from . import writer
        out = []
        for sim in self.sims:
            if not sim.out:
                continue
            path, rel = writer.glob_guard(sim.sheet, "tick-%s" % self.id)
            out.append((sim, path, rel))
        return out

    def write(self):
        from . import writer
        plans = self.plan_writes()  # guards every ledger before touching any
        for sim, path, rel in plans:
            writer.write_atomic(path, {"source": "tick-%s" % self.id,
                                       "events": [writer.order_event(e) for e in sim.out]})
            self.report.files.append(path)
        return plans


def check_ticks(sheet):
    """Re-run every tick of ``sheet`` (and its subtree) → ``tick-drift`` warnings.

    Each tick is replayed from its recorded start, occurrences and checkpoint mode
    over the ledger without its own file and without any later tick, and its
    written events are compared with what the flows give now."""
    ends, out = [], []
    for hf in sheet.history:
        for raw in hf.events:
            t = raw.get("tick") if isinstance(raw, dict) else None
            if isinstance(t, dict) and t.get("end") and hf.stem == "tick-%s" % t.get("id"):
                if not (dates.is_valid(t.get("from")) and dates.is_valid(t.get("through"))):
                    out.append({"code": "tick-drift", "ref": hf.stem,
                                "message": "tick %s cannot be replayed: its end event has no "
                                "valid from/through (hand-edited?)" % t.get("id")})
                    continue
                ends.append((sheet.calendar.day(t["through"]), t))
    ends.sort(key=lambda x: x[0])
    stems = ["tick-%s" % t["id"] for _, t in ends]
    # every tick in the tree (a mounted sheet may have ticked on its own): a replay leaves
    # out each one that ran on or after its start, not only this sheet's later ones
    from .undo import tree
    tree_ticks = []
    for s in tree(sheet)[0]:
        for hf in s.history:
            for raw in hf.events:
                t = raw.get("tick") if isinstance(raw, dict) else None
                if isinstance(t, dict) and t.get("end") and dates.is_valid(t.get("through")):
                    tree_ticks.append((hf.stem, s.calendar.day(t["through"], end=True)))
    for i, (_, t) in enumerate(ends):
        root = t.get("root")
        if root not in (None, ".") and os.path.realpath(os.path.join(sheet.dir, str(root))) \
                != os.path.realpath(sheet.dir):
            continue  # run from an ancestor (this sheet may have been unmounted mid-tick): check it there
        start_d = sheet.calendar.day(t["from"])
        ignore = set(stems[i:]) | {st for st, d in tree_ticks if d >= start_d}
        try:
            # stops off: the recorded `through` is where it ended (a stop, or --no-stop)
            tk = Tick(sheet, t["id"], t["through"], start=t["from"],
                      occurrences=[tuple(o) for o in t.get("occur") or []],
                      checkpoint=t.get("checkpoint", "month"), ignore=ignore, stops=False)
            tk.run()
        except (SheetError, KeyError, TypeError, ValueError) as exc:  # hand-edited metadata
            out.append({"code": "tick-drift", "message": "tick %s cannot be replayed: %s"
                        % (t["id"], exc)})
            continue
        for sim in tk.sims:
            stored = _stored(sim.sheet.path, stems[i])
            now = [_comparable(e) for e in sim.out]
            if not _same([_comparable(e) for e in stored], now):
                out.append({"code": "tick-drift", "message": "tick %s on %s: the flows now give "
                            "different results than were written (re-tick, or let it stand)"
                            % (t["id"], sim.name), "ref": stems[i]})
    return out


def _stored(sheet_path, stem):
    """The events a tick wrote into one ledger (none if it wrote nothing there)."""
    from .loader import json_load
    p = os.path.join(os.path.dirname(sheet_path), "history", stem + ".json")
    if not os.path.exists(p):
        return []
    try:
        with open(p, encoding="utf-8-sig") as fh:
            data = json_load(fh)
    except (OSError, ValueError):
        return [{"unreadable": p}]  # compares unequal: reported as drift, not a traceback
    return data.get("events", []) if isinstance(data, dict) else []


def _comparable(e):
    if not isinstance(e, dict):
        return ("not an event", repr(e))
    t = dict(e["tick"]) if isinstance(e.get("tick"), dict) else {}
    t.pop("owed", None)
    return (e.get("date"), normalise(e.get("effects")), t.get("kind"), t.get("carry"))


def _same(a, b):
    """Equal, numbers to within 2e-6: ticks written before 2026-12-02 stored 6 places."""
    if is_number(a) and is_number(b) and not isinstance(a, bool) and not isinstance(b, bool):
        return abs(a - b) <= 2e-6
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    return a == b


def _iid(inst):
    if inst is None:
        return ""
    return inst if isinstance(inst, str) else inst.id


def _subst(v, row):
    if isinstance(v, str):
        return _TPL.sub(lambda m: str(normalise(row.get(m.group(1), ""))), v)
    if isinstance(v, dict):
        return {k: _subst(x, row) for k, x in v.items()}
    if isinstance(v, list):
        return [_subst(x, row) for x in v]
    return copy.deepcopy(v)


def _integer(model, key):
    td = model.tdef(key)
    return bool(td.get("integer")) or td.type == "rating"


def _round(v):
    return math.floor(v + 0.5)


def _diff(sim):
    """Effects that bring the shadow (the ledger) to the simulation."""
    m = sim.model
    a = sim.folder.state
    b = sim.shadow.state
    effects = []
    for k, v in a.values.items():
        s = b.values.get(k)
        if is_number(v) and not isinstance(v, bool):
            target = _round(v) if _integer(m, k) else round(v, PLACES)
            if k not in b.values:
                s = sim.shadow._current(k)  # a never-set stock folds from its default
            base = s if is_number(s) else 0
            d = target - base
            if abs(d) > EPS:
                effects.append({"add": k, "by": normalise(round(d, PLACES))})
        elif v != s and k in b.values:
            effects.append({"set": k, "to": copy.deepcopy(v)})
    for lname, entries in a.lists.items():
        for eid, e in entries.items():
            if e.retired:
                continue
            se = (b.lists.get(lname) or {}).get(eid)
            if se is None or se.retired:
                continue
            adds, sets = {}, {}
            for f, v in e.data.items():
                s = se.data.get(f)
                if is_number(v) and not isinstance(v, bool) and (s is None or is_number(s)):
                    d = round(v, PLACES) - (s or 0)
                    if abs(d) > EPS:
                        adds[f] = normalise(round(d, PLACES))
                elif v != s:
                    sets[f] = copy.deepcopy(v)
            if adds or sets:
                eff = {"edit": "list.%s" % lname, "id": eid}
                if sets:
                    eff["fields"] = sets
                if adds:
                    eff["by"] = adds
                effects.append(eff)
    return effects


def parse_occur(text):
    """``name@DATE[:k=v,k=v]`` → (name, date, params)."""
    from .loader import json_loads
    m = re.match(r"^([a-z_][a-z0-9_]*)@([^:]+)(?::(.*))?$", text or "")
    if not m:
        raise TickError("bad --occur %r (use name@DATE[:k=v,...])" % text)
    params = {}
    for kv in filter(None, (m.group(3) or "").split(",")):
        if "=" not in kv:
            raise TickError("bad --occur parameter %r" % kv)
        k, v = kv.split("=", 1)
        try:
            v = json_loads(v)
        except ValueError:
            pass
        params[k.strip()] = v
    return m.group(1), m.group(2), params
