"""Exhaustive tests for round_rules.py. Needs only Python: python3 tests/round_rules_test.py"""

import copy
import itertools
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import round_rules as R  # noqa: E402

EMPTY = {"p1": None, "p2": None}
# Every kind of lock: each player with two different answers, an outsider, and junk.
EVENTS = [
    ("p1", "a"), ("p1", "b"), ("p2", "a"), ("p2", "b"),
    ("p3", "a"), ("", "a"), ("p1", ""), ("p2", None), ("p1", 7),
]


def run(events):
    """Apply events in order, the way app.py does. Returns (status, answers, log)."""
    status, answers, log = R.WAITING, dict(EMPTY), []
    for player, answer in events:
        before = copy.deepcopy(answers)
        try:
            res = R.apply_lock(status, answers, player, answer)
        except R.LockRefused as exc:
            assert answers == before, "a refused lock changed its input"
            log.append(("refused", player, answer, exc.reason, status))
            continue
        assert answers == before, "apply_lock changed its input"
        log.append(("ok", player, answer, res, status))
        status, answers = res.next, dict(res.answers)
    return status, answers, log


class Exhaustive(unittest.TestCase):
    def test_every_sequence_up_to_five_events(self):
        count = 0
        for n in range(6):
            for events in itertools.product(EVENTS, repeat=n):
                count += 1
                status, answers, log = run(events)
                self.check_invariants(events, status, answers, log)
        self.assertEqual(count, sum(len(EVENTS) ** n for n in range(6)))

    def check_invariants(self, events, status, answers, log):
        # The state always agrees with the answers.
        self.assertEqual(status, R.status_of(answers))
        first_lock = {}
        for player, answer in events:
            if player in R.PLAYERS and isinstance(answer, str) and answer and player not in first_lock:
                first_lock[player] = answer
        # Each player's stored answer is their first valid lock, forever (immutability).
        for p in R.PLAYERS:
            self.assertEqual(answers[p], first_lock.get(p))
        payloads = [entry[3].reveal_payload for entry in log if entry[0] == "ok" and entry[3].reveal_payload]
        if status == R.REVEALED:
            # Exactly one reveal, carrying exactly the two stored answers.
            self.assertEqual(payloads, [(answers["p1"], answers["p2"])])
        else:
            self.assertEqual(payloads, [])
        prev_rank = 0
        for entry in log:
            if entry[0] == "ok":
                res, before = entry[3], entry[4]
                rank = R.STATES.index(res.next)
                self.assertGreaterEqual(rank, R.STATES.index(before), "state went backwards")
                self.assertGreaterEqual(rank, prev_rank)
                prev_rank = rank
                # The payload appears only on the transition into revealed.
                self.assertEqual(res.reveal_payload is not None, before != R.REVEALED and res.next == R.REVEALED)
                # changed is True exactly when a new answer was stored.
                self.assertEqual(res.changed, R.STATES.index(res.next) > R.STATES.index(before))
            else:
                _, player, answer, reason, before = entry
                if player not in R.PLAYERS:
                    self.assertEqual(reason, "not_a_player")
                elif not isinstance(answer, str) or not answer:
                    self.assertEqual(reason, "empty_answer")
                else:
                    self.assertEqual(reason, "answer_locked")

    def test_order_of_simultaneous_locks_does_not_matter(self):
        # Two locks that arrive together are applied one after the other inside one
        # transaction; either order must end in the same revealed state and payload.
        for a, b in itertools.product(["x", "y", "same"], repeat=2):
            s1, ans1, log1 = run([("p1", a), ("p2", b)])
            s2, ans2, log2 = run([("p2", b), ("p1", a)])
            self.assertEqual((s1, ans1), (s2, ans2))
            self.assertEqual(s1, R.REVEALED)
            self.assertEqual(log1[-1][3].reveal_payload, log2[-1][3].reveal_payload)
            self.assertEqual(log1[-1][3].reveal_payload, (a, b))


class Specific(unittest.TestCase):
    def test_states(self):
        self.assertEqual(R.status_of(EMPTY), R.WAITING)
        self.assertEqual(R.status_of({"p1": "a", "p2": None}), R.ONE_LOCKED)
        self.assertEqual(R.status_of({"p1": None, "p2": "a"}), R.ONE_LOCKED)
        self.assertEqual(R.status_of({"p1": "a", "p2": "b"}), R.REVEALED)
        self.assertEqual(R.status_of({}), R.WAITING)

    def test_replay_is_a_no_op(self):
        r = R.apply_lock(R.WAITING, EMPTY, "p1", "a")
        again = R.apply_lock(r.next, r.answers, "p1", "a")
        self.assertFalse(again.changed)
        self.assertEqual((again.next, dict(again.answers)), (r.next, dict(r.answers)))
        self.assertIsNone(again.reveal_payload)

    def test_locked_answer_cannot_change_before_or_after_reveal(self):
        r = R.apply_lock(R.WAITING, EMPTY, "p1", "a")
        with self.assertRaises(R.LockRefused) as ctx:
            R.apply_lock(r.next, r.answers, "p1", "changed")
        self.assertEqual(ctx.exception.reason, "answer_locked")
        done = R.apply_lock(r.next, r.answers, "p2", "b")
        with self.assertRaises(R.LockRefused):
            R.apply_lock(done.next, done.answers, "p2", "changed")

    def test_already_revealed_is_a_no_op(self):
        done = {"p1": "a", "p2": "b"}
        for player, answer in (("p1", "a"), ("p2", "b")):
            res = R.apply_lock(R.REVEALED, done, player, answer)
            self.assertEqual((res.next, res.changed, res.reveal_payload), (R.REVEALED, False, None))

    def test_damaged_state_is_refused(self):
        for status, answers in (
            (R.REVEALED, EMPTY),
            (R.WAITING, {"p1": "a", "p2": None}),
            ("bogus", EMPTY),
            (R.ONE_LOCKED, {"p1": "a", "p2": "b"}),
        ):
            with self.assertRaises(R.LockRefused) as ctx:
                R.apply_lock(status, answers, "p2", "z")
            self.assertEqual(ctx.exception.reason, "inconsistent_state")

    def test_visibility(self):
        one = {"p1": "secret", "p2": None}
        self.assertEqual(R.visible_answer(R.ONE_LOCKED, one, "p1", "p1"), "secret")
        self.assertIsNone(R.visible_answer(R.ONE_LOCKED, one, "p2", "p1"))
        self.assertIsNone(R.visible_answer(R.ONE_LOCKED, one, "p3", "p1"))
        self.assertIsNone(R.visible_answer(R.ONE_LOCKED, one, "p1", "p3"))
        both = {"p1": "a", "p2": "b"}
        self.assertEqual(R.visible_answer(R.REVEALED, both, "p2", "p1"), "a")
        # Even with both answers stored, a status short of revealed shows nothing.
        self.assertIsNone(R.visible_answer(R.ONE_LOCKED, both, "p2", "p1"))
        self.assertTrue(R.partner_locked(one, "p2"))
        self.assertFalse(R.partner_locked(one, "p1"))

    def test_matched_vibe_tags_only(self):
        tags = {"p1": ["calm", "bold", "calm", "funny"], "p2": ["funny", "calm", "shy"]}
        self.assertEqual(R.matched_vibe_tags(tags, "p1"), ["calm", "funny"])
        self.assertEqual(R.matched_vibe_tags(tags, "p2"), ["funny", "calm"])
        for viewer in ("p1", "p2"):
            out = R.matched_vibe_tags(tags, viewer)
            self.assertNotIn("bold", out)
            self.assertNotIn("shy", out)
        # Nothing at all until both have picked, so one player's picks never leak early.
        self.assertEqual(R.matched_vibe_tags({"p1": ["calm"], "p2": None}, "p2"), [])
        self.assertEqual(R.matched_vibe_tags({"p1": ["calm"]}, "p1"), [])
        self.assertEqual(R.matched_vibe_tags(tags, "p3"), [])


if __name__ == "__main__":
    unittest.main(verbosity=1)
