"""Guided pacing: the warm-up -> values -> deep arc for one round, as pure functions.

Nothing here reads a clock, a database or the network, and no function changes
what it is given. A guided room plans its full 21-question arc up front:

    segment 1 (Q1-7)    Warm-up             light, playful, low-pressure
    segment 2 (Q8-14)   Values & lifestyle  outlook, habits, plans
    segment 3 (Q15-21)  Deep                vulnerability and emotional weight

Rules:
- The plan is drawn once, at room creation, from the curated packs, seven
  questions per segment, no repeats across the whole round.
- A reroll or skip advances to the next planned question: the arc keeps its
  shape even when a prompt does not land.
- When the plan runs out (after rerolls exhaust it, or a custom question takes
  the slot), the normal draw logic takes back over; pacing degrades, never breaks.
- Switching topic packs mid-round leaves the guided arc behind (the room
  returns to shuffle pacing). app.py owns that decision; this module stays pure.
"""

from typing import Dict, List

SEGMENT_SIZES = (7, 7, 7)
SEGMENT_LABELS = ("Warm-up", "Values & lifestyle", "Deep")
TOTAL_QUESTIONS = sum(SEGMENT_SIZES)

# Which curated packs feed each segment, in preference order. A segment draws
# from all of its packs' unseen prompts.
GUIDED_PACK_ARC = (
    ("icebreakers", "rather"),          # Warm-up
    ("future", "childhood", "flirty"),  # Values & lifestyle
    ("deep", "research"),               # Deep
)


class PlanRefused(Exception):
    """A guided plan that must not be built. `reason` is a short fixed code."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def segment_for(num):
    """The 1-based segment a question number sits in, or 0 outside the arc."""
    if not isinstance(num, int) or isinstance(num, bool) or num < 1 or num > TOTAL_QUESTIONS:
        return 0
    seen = 0
    for index, size in enumerate(SEGMENT_SIZES, start=1):
        seen += size
        if num <= seen:
            return index
    return 0


def segment_label(num):
    """The display label for a question number, or "" outside the arc."""
    index = segment_for(num)
    return SEGMENT_LABELS[index - 1] if index else ""


def build_guided_plan(packs, pack_names, pick):
    """Plan the full arc: SEGMENT_SIZES questions per segment, no repeats.

    `packs` maps pack id -> list of question texts. `pack_names` maps pack
    id -> display name. `pick(list)` chooses one element; pass secrets.choice
    in app code or a fixed chooser in tests. Raises PlanRefused("pool_too_small")
    if some segment cannot fill its quota from its packs, PlanRefused for a
    picker that misbehaves, and never returns a plan with duplicates.
    """
    if not callable(pick):
        raise PlanRefused("pick_not_callable")
    plan: List[dict] = []
    claimed = set()
    for segment_index, size in enumerate(SEGMENT_SIZES, start=1):
        pool_ids = GUIDED_PACK_ARC[segment_index - 1]
        text_pack: Dict[str, str] = {}
        for pack_id in pool_ids:
            for text in packs.get(pack_id, []):
                if not isinstance(text, str) or not text:
                    continue
                text_pack.setdefault(text, pack_names.get(pack_id, pack_id))
        pool = [text for text in text_pack if text not in claimed]
        if len(pool) < size:
            raise PlanRefused("pool_too_small")
        chosen = []
        while len(chosen) < size:
            remaining = [text for text in pool if text not in chosen]
            text = pick(remaining)
            if text not in remaining:
                raise PlanRefused("pick_out_of_pool")
            chosen.append(text)
            claimed.add(text)
        for text in chosen:
            plan.append(
                {
                    "text": text,
                    "pack_name": text_pack[text],
                    "segment": segment_index,
                }
            )
    return plan


def next_from_plan(plan, used_texts):
    """The first planned question not yet seen, or None when the arc is spent.

    `used_texts` is every prompt already drawn this round, guided or not.
    Malformed entries are skipped, never crashed on.
    """
    used = set(used_texts)
    for entry in plan or []:
        text = entry.get("text")
        if isinstance(text, str) and text and text not in used:
            return entry
    return None
