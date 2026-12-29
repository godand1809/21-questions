"""Who may see and change what, checked inside the server version.

Covers the rules that need the server's insides to test: expired rooms on every
route, matched-only vibe tags, damaged data, deletion of stored rows, and that
answers never reach the logs. Run: python tests/access_test.py
"""

import io
import json
import logging
import os
import sys
import tempfile
import threading
import time
import unittest

DB_DIR = tempfile.mkdtemp()
os.environ["Q21_DB_PATH"] = os.path.join(DB_DIR, "access.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as A  # noqa: E402
import round_rules as R  # noqa: E402

A.MAX_TRIES_PER_MINUTE = 100000

ROUTES = [
    ("get", "/state", None),
    ("post", "/answer", {"answer": "intruder"}),
    ("post", "/favorite", {"id": "x"}),
    ("post", "/react", {"id": "x", "emoji": "🔥"}),
    ("post", "/recap", {}),
    ("post", "/restart", {}),
    ("post", "/custom", {"text": "Intruder?"}),
    ("post", "/draw", {"skip": True}),
    ("post", "/pack", {"pack_id": "deep", "draw_now": True}),
]


def db_bytes():
    with open(os.environ["Q21_DB_PATH"], "rb") as f:
        return f.read()


def client():
    return A.app.test_client()


def call(c, method, path, token="", body=None):
    headers = {"X-Player-Token": token}
    if method == "get":
        return c.get(path, headers=headers)
    return c.post(path, json=body or {}, headers=headers)


def new_room():
    c = client()
    made = c.post("/api/rooms", json={"name": "Ana"})
    code, t1 = made.json["state"]["code"], made.json["token"]
    t2 = c.post(f"/api/rooms/{code}/join", json={"name": "Ben"}).json["token"]
    return code, t1, t2


def edit_room(code, change):
    with A.default_store.edit(code) as room:
        change(room)


class NotFoundLooksTheSame(unittest.TestCase):
    def missing(self):
        r = client().get("/api/rooms/ZZZZZZ/state", headers={"X-Player-Token": "x"})
        return r.status_code, r.get_json()

    def test_every_route_wrong_token_other_room_and_expired(self):
        code, t1, _ = new_room()
        _, other_token, _ = new_room()
        expected = self.missing()
        self.assertEqual(expected[0], 404)
        c = client()
        for method, route, body in ROUTES:
            for label, token in (("none", ""), ("made up", "nope"), ("other room", other_token)):
                r = call(c, method, f"/api/rooms/{code}{route}", token, body)
                self.assertEqual((r.status_code, r.get_json()), expected, f"{route} {label}")
        # An expired room is filtered on every route even before the sweep erases it.
        A.default_store.conn.execute(
            "UPDATE rooms SET updated_at = ? WHERE code = ?", (time.time() - A.ROOM_TTL_SECONDS - 5, code)
        )
        for method, route, body in ROUTES:
            r = call(c, method, f"/api/rooms/{code}{route}", t1, body)
            self.assertEqual((r.status_code, r.get_json()), expected, f"expired {route}")
        r = c.post(f"/api/rooms/{code}/join", json={"name": "Eve"})
        self.assertEqual((r.status_code, r.get_json()), expected)

    def test_member_check_rejects_expired_rooms_handed_to_it(self):
        room = {"updated_at": time.time() - A.ROOM_TTL_SECONDS - 1, "players": {"p1": None, "p2": None}}
        self.assertIsNone(A._member_role(room, "anything"))
        self.assertIsNone(A._member_role(None, "anything"))


class AnswersAndReveal(unittest.TestCase):
    def test_locked_answer_is_immutable_and_replay_is_harmless(self):
        code, t1, t2 = new_room()
        c = client()
        p = f"/api/rooms/{code}"
        self.assertEqual(call(c, "post", p + "/answer", t1, {"answer": "first"}).status_code, 200)
        before = call(c, "get", p + "/state", t2).get_json()
        self.assertEqual(call(c, "post", p + "/answer", t1, {"answer": "second"}).status_code, 409)
        self.assertEqual(call(c, "post", p + "/answer", t1, {"answer": "first"}).status_code, 200)
        self.assertEqual(call(c, "get", p + "/state", t2).get_json(), before, "a replay changed the room")
        call(c, "post", p + "/answer", t2, {"answer": "b"})
        self.assertEqual(call(c, "get", p + "/state", t2).get_json()["current"]["partner_answer"], "first")
        # After the reveal, locking again is a no-op and a change is still refused.
        self.assertEqual(call(c, "post", p + "/answer", t2, {"answer": "b"}).status_code, 200)
        self.assertEqual(call(c, "post", p + "/answer", t2, {"answer": "c"}).status_code, 409)

    def test_partner_answer_needs_a_revealed_status_everywhere(self):
        code, t1, t2 = new_room()

        def damage(room):
            # Data that claims to be archived but was never revealed, and a current
            # question with both answers but no reveal flag: neither may show a partner answer.
            q = dict(room["current"], answers={"p1": "hidden-1", "p2": None}, revealed=False)
            room["history"].append(dict(q, id="old1"))
            room["current"]["answers"] = {"p1": "hidden-2", "p2": "mine"}
            room["current"]["revealed"] = False

        edit_room(code, damage)
        s = call(client(), "get", f"/api/rooms/{code}/state", t2)
        text = s.get_data(as_text=True)
        self.assertNotIn("hidden-1", text)
        self.assertNotIn("hidden-2", text)
        # Damaged data takes no new locks either.
        r = call(client(), "post", f"/api/rooms/{code}/answer", t2, {"answer": "x"})
        self.assertEqual(r.status_code, 400)
        self.assertNotIn("hidden", r.get_data(as_text=True))

    def test_vibe_tags_only_matched_and_only_after_reveal(self):
        code, t1, t2 = new_room()
        edit_room(code, lambda room: room["current"].update(vibe={"p1": ["calm", "bold"], "p2": ["calm", "shy"]}))
        c = client()
        p = f"/api/rooms/{code}"
        for t in (t1, t2):
            body = call(c, "get", p + "/state", t).get_data(as_text=True)
            for tag in ("calm", "bold", "shy"):
                self.assertNotIn(tag, body, "tags showed before the reveal")
        call(c, "post", p + "/answer", t1, {"answer": "a"})
        call(c, "post", p + "/answer", t2, {"answer": "b"})
        for t in (t1, t2):
            s = call(c, "get", p + "/state", t)
            self.assertEqual(s.get_json()["current"]["vibe_matches"], ["calm"])
            body = s.get_data(as_text=True)
            self.assertNotIn("bold", body)
            self.assertNotIn("shy", body)
        call(c, "post", p + "/draw", t1, {})
        hist = call(c, "get", p + "/state", t2).get_json()["history"][0]
        self.assertEqual(hist["vibe_matches"], ["calm"])

    def test_simultaneous_locks_with_an_observer(self):
        code, t1, t2 = new_room()
        p = f"/api/rooms/{code}"
        seen_partial = []
        stop = threading.Event()

        def watch():
            c = client()
            while not stop.is_set():
                for t in (t1, t2):
                    cur = call(c, "get", p + "/state", t).get_json()["current"]
                    if cur and cur["revealed"] and (cur["partner_answer"] is None or cur["my_answer"] is None):
                        seen_partial.append(cur)

        watcher = threading.Thread(target=watch)
        watcher.start()
        try:
            for n in range(20):
                barrier = threading.Barrier(4)
                out = []

                def lock(token, answer):
                    c = client()
                    barrier.wait()
                    out.append(call(c, "post", p + "/answer", token, {"answer": answer}).status_code)

                threads = [threading.Thread(target=lock, args=a) for a in ((t1, f"a{n}"), (t2, f"b{n}"), (t1, f"a{n}"), (t2, f"b{n}"))]
                [t.start() for t in threads]
                [t.join() for t in threads]
                self.assertEqual(out, [200] * 4)
                cur = call(client(), "get", p + "/state", t1).get_json()["current"]
                self.assertEqual((cur["revealed"], cur["my_answer"], cur["partner_answer"]), (True, f"a{n}", f"b{n}"))
                call(client(), "post", p + "/draw", t1, {})
        finally:
            stop.set()
            watcher.join()
        self.assertEqual(seen_partial, [], "someone saw a half-finished reveal")


class Deletion(unittest.TestCase):
    def test_account_delete_erases_every_row(self):
        now = time.time()
        with A.default_store.account_tx() as q:
            q("INSERT INTO accounts (id, name, created_at) VALUES (?, ?, ?)", "acct1", "Del", now)
            q("INSERT INTO passkeys (id, account_id, public_key, sign_count, created_at) VALUES (?, ?, ?, ?, ?)",
              "pk1", "acct1", "{}", 0, now)
            q("INSERT INTO saved_games (id, account_id, game_key, summary, data, saved_at, expires_at) "
              "VALUES (?, ?, ?, ?, ?, ?, ?)", "g1", "acct1", "K7M9PQ:1", "{}", '{"secret":"kept"}', now, now + 99)
            q("INSERT INTO email_tokens (token_hash, kind, account_id, email, expires_at) VALUES (?, ?, ?, ?, ?)",
              "th1", "recover", "acct1", "del@example.com", now + 99)
            q("INSERT INTO outbox (id, account_id, to_addr, subject, body, created_at) VALUES (?, ?, ?, ?, ?, ?)",
              "o1", "acct1", "del@example.com", "s", "queued-mail-body", now)
            token = A._start_session(q, "acct1")
        c = client()
        self.assertEqual(c.get("/api/account", headers={"X-Account-Token": token}).status_code, 200)
        self.assertEqual(c.post("/api/account/delete", headers={"X-Account-Token": token}).status_code, 200)
        with A.default_store.account_tx() as q:
            for table in ("accounts", "passkeys", "saved_games", "sessions", "email_tokens", "outbox"):
                column = "id" if table == "accounts" else "account_id"
                self.assertEqual(q(f"SELECT COUNT(*) AS n FROM {table} WHERE {column} = ?", "acct1")[0]["n"], 0, table)
        self.assertNotIn(b'"secret":"kept"', db_bytes(), "deleted text is still in the database file")

    def test_expired_room_is_erased_from_the_file(self):
        code, t1, t2 = new_room()
        c = client()
        call(c, "post", f"/api/rooms/{code}/answer", t1, {"answer": "erase-me-please"})
        A.default_store.conn.execute("UPDATE rooms SET updated_at = 0 WHERE code = ?", (code,))
        A.default_store.last_prune = 0  # The next write sweeps
        c.post("/api/rooms", json={"name": "next"})
        self.assertIsNone(A.default_store.conn.execute("SELECT 1 FROM rooms WHERE code = ?", (code,)).fetchone())
        self.assertNotIn(b"erase-me-please", db_bytes())

    def test_answers_never_reach_the_logs(self):
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        root = logging.getLogger()
        old_level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        try:
            code, t1, t2 = new_room()
            c = client()
            call(c, "post", f"/api/rooms/{code}/answer", t1, {"answer": "log-canary-1"})
            call(c, "post", f"/api/rooms/{code}/answer", t2, {"answer": "log-canary-2"})
            call(c, "post", f"/api/rooms/{code}/answer", t2, {"answer": "log-canary-3"})  # Refused change
        finally:
            root.removeHandler(handler)
            root.setLevel(old_level)
        self.assertNotIn("log-canary", stream.getvalue())

    def test_page_loads_nothing_from_other_sites(self):
        # No analytics: the page may only talk to its own address.
        r = client().get("/")
        csp = r.headers["Content-Security-Policy"]
        self.assertIn("default-src 'self'", csp)
        self.assertIn("script-src 'self'", csp)
        for part in csp.split(";"):
            if part.strip().startswith(("connect-src", "script-src", "img-src")):
                self.assertNotIn("http", part, part)



class AccountUpgrade(unittest.TestCase):
    """Databases made before passkey recovery get the new columns, once, without losing rows."""

    def _old_database(self):
        import sqlite3

        conn = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(conn.close)
        for statement in A.ACCOUNT_SCHEMA:  # The tables as first launched
            conn.execute(statement)
        conn.execute("INSERT INTO sessions (token_hash, account_id, created_at, expires_at) VALUES ('h', 'a', 1, 2)")
        return conn, A._sqlite_query(conn)

    def _columns(self, q, table):
        return {row["name"] for row in q(f"PRAGMA table_info({table})")}

    def test_columns_added_once(self):
        conn, q = self._old_database()
        A.ensure_account_columns(q)
        A.ensure_account_columns(q)  # A second start changes nothing
        self.assertLessEqual({"label", "last_used_at", "passkey_id"}, self._columns(q, "sessions"))
        self.assertLessEqual({"label", "last_used_at"}, self._columns(q, "passkeys"))
        self.assertEqual(q("SELECT label, passkey_id FROM sessions")[0], {"label": "", "passkey_id": ""})

    def test_works_where_table_info_is_refused(self):
        # If a storage engine refuses PRAGMA, adding a column that exists must still be harmless.
        conn, q = self._old_database()

        def no_pragma(sql, *params):
            if sql.startswith("PRAGMA"):
                raise RuntimeError("not authorized")
            return q(sql, *params)

        A.ensure_account_columns(no_pragma)
        A.ensure_account_columns(no_pragma)
        self.assertIn("passkey_id", self._columns(q, "sessions"))



class EmailLinks(unittest.TestCase):
    """Recovery links that have run out are refused, and a refused one changes nothing."""

    def test_expired_recovery_link(self):
        now = time.time()
        token = "expired-link-token"
        with A.default_store.account_tx() as q:
            q("INSERT INTO accounts (id, name, created_at) VALUES (?, ?, ?)", "acct-exp", "Exp", now)
            q("INSERT INTO email_tokens (token_hash, kind, account_id, email, expires_at) VALUES (?, ?, ?, ?, ?)",
              A._hash_token(token), "recover", "acct-exp", "exp@example.com", now - 1)
        res = client().post("/api/account/recover/options", json={"token": token})
        self.assertEqual(res.status_code, 400)
        # A confirm link can't be used as a recovery link, nor the other way round.
        with A.default_store.account_tx() as q:
            q("INSERT INTO email_tokens (token_hash, kind, account_id, email, expires_at) VALUES (?, ?, ?, ?, ?)",
              A._hash_token("verify-kind"), "verify", "acct-exp", "exp@example.com", now + 600)
        self.assertEqual(client().post("/api/account/recover/options", json={"token": "verify-kind"}).status_code, 400)

    def test_switched_off_without_a_key(self):
        c = client()
        self.assertEqual(c.get("/api/account/recovery-status").get_json(), {"email": False})
        self.assertEqual(c.post("/api/account/recover", json={"email": "a@example.com"}).status_code, 503)


if __name__ == "__main__":
    unittest.main(verbosity=1)
