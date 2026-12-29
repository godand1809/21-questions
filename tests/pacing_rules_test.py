"""Exhaustive pure tests for pacing_rules. Needs only Python: no Flask, no storage.

Run: python3 tests/pacing_rules_test.py
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pacing_rules as pacing

FAILURES = []


def check(name, condition):
    if condition:
        print("  ok  " + name)
    else:
        FAILURES.append(name)
        print(" FAIL " + name)


def refused(name, fn, *args):
    try:
        fn(*args)
    except pacing.PlanRefused as exc:
        check(name, bool(exc.reason))
    except Exception as exc:  # noqa: BLE001
        FAILURES.append(name)
        print(" FAIL " + name + " (wrong exception: %r)" % (exc,))
    else:
        FAILURES.append(name)
        print(" FAIL " + name + " (no exception)")


def fixed_pick(order):
    it = iter(order)

    def pick(pool):
        for wanted in it:
            if wanted in pool:
                return wanted
        return pool[0]

    return pick


# Packs shaped like app.py's: enough prompts everywhere.
PACKS = {
    "icebreakers": ["ice%d" % i for i in range(15)],
    "rather": ["rather%d" % i for i in range(21)],
    "future": ["future%d" % i for i in range(21)],
    "childhood": ["child%d" % i for i in range(21)],
    "flirty": ["flirt%d" % i for i in range(15)],
    "deep": ["deep%d" % i for i in range(15)],
    "research": ["research%d" % i for i in range(15)],
}
NAMES = {pid: pid.title() for pid in PACKS}

print("segment_for")
check("q1 -> segment 1", pacing.segment_for(1) == 1)
check("q7 -> segment 1", pacing.segment_for(7) == 1)
check("q8 -> segment 2", pacing.segment_for(8) == 2)
check("q14 -> segment 2", pacing.segment_for(14) == 2)
check("q15 -> segment 3", pacing.segment_for(15) == 3)
check("q21 -> segment 3", pacing.segment_for(21) == 3)
check("q0 -> outside", pacing.segment_for(0) == 0)
check("q22 -> outside", pacing.segment_for(22) == 0)
check("non-int -> outside", pacing.segment_for("7") == 0)
check("bool is not a question number", pacing.segment_for(True) == 0)
check("label for q1", pacing.segment_label(1) == "Warm-up")
check("label for q15", pacing.segment_label(15) == "Deep")
check("label outside is empty", pacing.segment_label(22) == "")

print("build_guided_plan")
plan = pacing.build_guided_plan(PACKS, NAMES, fixed_pick([]))
check("plan has 21 questions", len(plan) == 21)
check("7 per segment", all(
    sum(1 for e in plan if e["segment"] == s) == 7 for s in (1, 2, 3)
))
texts = [e["text"] for e in plan]
check("no repeats across the arc", len(set(texts)) == 21)
check("segments are ordered blocks", [e["segment"] for e in plan] == [1] * 7 + [2] * 7 + [3] * 7)
check("warm-up only from warm-up packs", all(
    e["text"].startswith(("ice", "rather")) for e in plan if e["segment"] == 1
))
check("deep only from deep packs", all(
    e["text"].startswith(("deep", "research")) for e in plan if e["segment"] == 3
))
check("every entry carries its pack name", all(e["pack_name"] for e in plan))

print("build_guided_plan refusals")
refused("too-small pool is refused",
        lambda: pacing.build_guided_plan(
            dict(PACKS, deep=["only-one"], research=[]), NAMES, fixed_pick([])))
refused("non-callable picker is refused",
        lambda: pacing.build_guided_plan(PACKS, NAMES, "not-callable"))


def out_of_pool_pick(pool):
    return "not-in-pool"


refused("picker outside its pool is refused",
        lambda: pacing.build_guided_plan(PACKS, NAMES, out_of_pool_pick))

print("next_from_plan")
check("fresh plan starts at its first entry", pacing.next_from_plan(plan, []) is plan[0])
check("used texts are skipped", pacing.next_from_plan(plan, {plan[0]["text"]}) is plan[1])
check("exhausted plan yields None", pacing.next_from_plan(plan, set(texts)) is None)
check("empty plan yields None", pacing.next_from_plan([], set()) is None)
check("None plan yields None", pacing.next_from_plan(None, set()) is None)
partial = [{"text": "a", "pack_name": "A", "segment": 1},
           {"text": "b", "pack_name": "A", "segment": 1}]
check("partial plan fully used yields None",
      pacing.next_from_plan(partial, {"a", "b", "c"}) is None)
check("partial plan with one used returns the other",
      pacing.next_from_plan(partial, {"a"}) is partial[1])
check("malformed entries are skipped",
      pacing.next_from_plan([{"text": None}, {"text": ""}, partial[0]], set()) is partial[0])
check("tuple plans work too", pacing.next_from_plan(tuple(partial), {"a"}) is partial[1])

print()
if FAILURES:
    print("%d FAILED: %s" % (len(FAILURES), ", ".join(FAILURES)))
    sys.exit(1)
print("all pacing rules tests passed")
