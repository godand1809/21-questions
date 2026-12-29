"""The blind lock-in and reveal rules for one question, as pure functions.

Nothing here reads a clock, a database or the network, and no function changes
what it is given: each one returns a new value. app.py applies these rules inside
one storage transaction (a SQLite write transaction on the server, or the room's
own Durable Object on Cloudflare), so two players locking at the same moment are
applied one after the other and can never both be lost or both trigger a reveal.

A question moves through three states and never back:

    waiting     nobody has locked an answer
    one_locked  exactly one player has locked an answer
    revealed    both have locked; from here on both answers can be shown

Rules:
- A lock is idempotent: sending your own locked answer again changes nothing.
- A locked answer is immutable: sending a different one is refused.
- Locking on a revealed question changes nothing.
- The reveal payload exists only in the result of the lock that causes the
  reveal. Clients never work it out themselves: the server sends a partner's
  answer only once the stored state says "revealed".
"""

from dataclasses import dataclass
from typing import Mapping, Optional, Tuple

WAITING = "waiting"
ONE_LOCKED = "one_locked"
REVEALED = "revealed"
STATES = (WAITING, ONE_LOCKED, REVEALED)
PLAYERS = ("p1", "p2")


class LockRefused(Exception):
    """A lock that must not be applied. `reason` is a short fixed code."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class LockResult:
    next: str  # One of STATES
    answers: Mapping[str, Optional[str]]  # A new mapping; the input is never changed
    changed: bool  # False for a replay or a lock on a revealed question
    reveal_payload: Optional[Tuple[str, str]] = None  # (p1, p2), only on the revealing lock


def other(player):
    return "p2" if player == "p1" else "p1"


def status_of(answers):
    """The state that a set of locked answers is in."""
    locked = sum(1 for p in PLAYERS if answers.get(p) is not None)
    return (WAITING, ONE_LOCKED, REVEALED)[locked]


def apply_lock(status, answers, player, answer):
    """Apply one player's lock to a question and return the new state.

    `status` must agree with `answers`; a mismatch means the stored data is damaged,
    so the lock is refused rather than guessed at.
    """
    if status not in STATES or status != status_of(answers):
        raise LockRefused("inconsistent_state")
    if player not in PLAYERS:
        raise LockRefused("not_a_player")
    if not isinstance(answer, str) or not answer:
        raise LockRefused("empty_answer")

    mine = answers.get(player)
    if mine is not None:
        if mine == answer:
            return LockResult(status, dict(answers), changed=False)  # Replay
        raise LockRefused("answer_locked")  # Immutable once locked, revealed or not
    if status == REVEALED:  # Unreachable while status agrees with answers; kept as a guard
        return LockResult(status, dict(answers), changed=False)

    new_answers = {p: answers.get(p) for p in PLAYERS}
    new_answers[player] = answer
    nxt = status_of(new_answers)
    payload = (new_answers["p1"], new_answers["p2"]) if nxt == REVEALED else None
    return LockResult(nxt, new_answers, changed=True, reveal_payload=payload)


def visible_answer(status, answers, viewer, whose):
    """What `viewer` may see of `whose` answer: their own always, a partner's only once revealed."""
    if viewer not in PLAYERS or whose not in PLAYERS:
        return None
    if whose == viewer:
        return answers.get(whose)
    return answers.get(whose) if status == REVEALED else None


def partner_locked(answers, viewer):
    """The only thing a player learns about a partner's answer before the reveal: whether it exists."""
    return answers.get(other(viewer)) is not None


def matched_vibe_tags(tags, viewer):
    """Tags both players picked, and nothing else, once both have picked.

    `tags` maps each player to the tags they chose (or None before they choose).
    A tag only one of them picked is never returned to anyone, not even later.
    """
    if viewer not in PLAYERS:
        return []
    mine, theirs = tags.get(viewer), tags.get(other(viewer))
    if mine is None or theirs is None:
        return []
    theirs_set = set(theirs)
    seen = set()
    out = []
    for tag in mine:  # Keep the viewer's own order, drop duplicates
        if tag in theirs_set and tag not in seen:
            seen.add(tag)
            out.append(tag)
    return out
