"""Play a full game over HTTP against a running copy (either version).

    python tests/http_test.py http://localhost:8787
"""

import json
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://localhost:8787"
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def call(path, token="", body=None):
    data = None if body is None else json.dumps(body).encode()
    headers = {"Content-Type": "application/json", "X-Player-Token": token}
    try:
        with opener.open(urllib.request.Request(BASE + path, data, headers), timeout=30) as res:
            return res.status, json.loads(res.read()), res.headers
    except urllib.error.HTTPError as err:
        raw = err.read()
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = {}
        return err.code, parsed, err.headers


status, created, headers = call("/api/rooms", body={"name": "Zoë <b>", "pack_id": "rather"})
assert status == 201, (status, created)
assert headers["Cache-Control"] == "no-store" and headers["Content-Security-Policy"]
code, t1 = created["state"]["code"], created["token"]
room = f"/api/rooms/{code}"
assert created["state"]["players"]["me"] == "Zoë <b>"
status, joined, _ = call(f"/api/rooms/{code.lower()}/join", body={"name": "Sam"})
assert status == 200, joined
t2 = joined["token"]
assert call(room + "/join", body={})[0] == 404  # A full room looks like a wrong code
assert call(room + "/join", body={"token": t2})[1]["role"] == "p2"
assert call(room + "/state", "wrong")[0] == 404
assert call("/api/rooms/ZZZZZZ/state", t1)[0] == 404
assert call("/api/rooms/bad!/state", t1)[0] == 404
assert call(room + "/custom", t1, {"text": "x" * 20000})[0] == 413

for n in range(21):
    qid = call(room + "/state", t1)[1]["current"]["id"]
    if n == 0:
        call(room + "/answer", t1, {"answer": "secret"})
        hidden = call(room + "/state", t2)[1]["current"]
        assert hidden["partner_submitted"] and "secret" not in json.dumps(hidden)
        assert call(room + "/react", t1, {"id": qid, "emoji": "🔥"})[0] == 400
        call(room + "/answer", t2, {"answer": "mine"})
    else:  # Both players answer at the same moment: neither answer may be lost
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda t: call(room + "/answer", t, {"answer": "ok"}), (t1, t2)))
    state = call(room + "/react", t1, {"id": qid, "emoji": "❤️"})[1]
    assert state["current"]["revealed"], state
    assert call(room + "/state", t2)[1]["current"]["partner_reaction"] == "❤️"
    state = call(room + "/draw", t1, {})[1]
assert state["status"] == "recap" and len({h["text"] for h in state["history"]}) == 21
assert call(room + "/favorite", t2, {"id": qid})[1]["favorites_count"] == 1
print("HTTP PASS", code, t1)
