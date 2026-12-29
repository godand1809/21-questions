import base64
import hashlib
import html
import json
import os
import re
import secrets
import string
import threading
import time
from contextlib import contextmanager
from urllib.parse import urlsplit

from flask import Flask, Response, has_request_context, jsonify, request

import round_rules as rules
import pacing_rules as pacing

app = Flask(__name__)
if os.environ.get("Q21_TRUST_PROXY", "").lower() in ("1", "true"):
    # Behind exactly one reverse proxy (Caddy in compose.yaml): take the visitor's
    # address from the header it sets. Never enable this without a proxy in front.
    from werkzeug.middleware.proxy_fix import ProxyFix

    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024  # Largest legitimate request is well under 16 KB

# ---- Configuration & limits ----
MAX_ROOMS = 500  # When this many rooms are live, new ones are refused (never erased)
# Each visitor may create or join at most this many rooms a minute.
MAX_TRIES_PER_MINUTE = 20
# Idle rooms (and every answer in them) are erased after this long. Default: 6 hours.
ROOM_TTL_SECONDS = float(os.environ.get("Q21_ROOM_TTL_HOURS", "6")) * 60 * 60
PRUNE_INTERVAL_SECONDS = 10 * 60
# SQLite file location. Set to ":memory:" to keep nothing on disk (single worker only).
DB_PATH = os.environ.get("Q21_DB_PATH") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "q21.db"
)
MAX_QUESTIONS = 21

MAX_NAME_LEN = 24
MAX_QUESTION_LEN = 220
MAX_ANSWER_LEN = 500

# Unambiguous room code alphabet (no 0/O/1/I/L)
CODE_ALPHABET = "".join(
    ch for ch in (string.ascii_uppercase + string.digits) if ch not in "0O1IL"
)
CODE_LEN = 6

# Only these exact values are ever accepted or stored as a reaction.
REACTIONS = [
    {"emoji": "❤️", "label": "Love"},
    {"emoji": "😂", "label": "Funny"},
    {"emoji": "😮", "label": "Surprised"},
    {"emoji": "🥰", "label": "Sweet"},
    {"emoji": "🔥", "label": "Fire"},
    {"emoji": "👏", "label": "Applause"},
]
REACTION_SET = {r["emoji"] for r in REACTIONS}

# ---- Curated Topic Packs (7 built-in packs + Mix/Custom) ----
PACKS = [
    {
        "id": "icebreakers",
        "name": "Icebreakers & Fun",
        "short": "Icebreakers",
        "tagline": "Light, playful, low-pressure warm-ups.",
        "attribution": "Curated conversation starters",
        "questions": [
            "What's a small, everyday thing that instantly puts you in a better mood?",
            "If you had a completely free Saturday with zero obligations, what would your ideal day look like?",
            "What's your go-to comfort meal or takeout order when you don't feel like cooking?",
            "What's a movie, show, or video game you could rewatch or replay forever?",
            "Are you more of a spontaneous last-minute planner or a spreadsheet-and-itinerary person?",
            "What's the most surprisingly fun rabbit hole or hobby you've fallen into?",
            "If we were stuck in traffic for two hours, what playlist or podcast are you putting on?",
            "What's a harmless hill you will happily die on?",
            "Early bird who loves quiet mornings, or night owl who gets a second wind at 10 PM?",
            "What's the best trip or weekend getaway you've ever taken—and what made it great?",
            "If you could instantly master one random skill just for fun, what would you pick?",
            "What's a compliment you got years ago that still sticks with you?",
            "Coffee shop, bookstore, park bench, or cozy couch—where do you feel most in your element?",
            "What's a trend or popular thing you actually think lives up to the hype?",
            "If your friends had to describe your vibe in three words, what do you think they'd say?",
        ],
    },
    {
        "id": "deep",
        "name": "Deep & Meaningful",
        "short": "Deep",
        "tagline": "Values, life outlook, and emotional connection.",
        "attribution": "Values & reflection prompts",
        "questions": [
            "What's a value you refuse to compromise on, even when it makes life harder?",
            "How has your definition of 'a good life' changed over the last five years?",
            "When you're genuinely stressed or overwhelmed, what kind of support helps you most?",
            "What's a lesson you learned the hard way that you're actually grateful for now?",
            "What does feeling truly 'at home' with someone mean to you?",
            "What's something you're currently working to unlearn or do differently?",
            "In friendships or relationships, what's a green flag you appreciate more as you get older?",
            "What kind of legacy or ripple effect do you hope to leave with the people around you?",
            "What's a dream or goal you haven't talked about much yet because it feels big or personal?",
            "When do you feel most like your truest, unfiltered self?",
            "What's something most people misunderstand about you until they know you well?",
            "How do you usually handle conflict—do you like to talk it out right away or take a breather first?",
            "What's a moment that quietly reshaped the direction of your life?",
            "What do you think matters more in a long-term connection: shared hobbies or shared outlook?",
            "If you could give your younger self one piece of honest advice, what would it be?",
        ],
    },
    {
        "id": "flirty",
        "name": "Flirty & Playful",
        "short": "Flirty",
        "tagline": "Light chemistry, dating vibe, and tasteful tension.",
        "attribution": "Playful dating & chemistry prompts",
        "questions": [
            "What's the quickest way for someone to earn a smile from you on a first date?",
            "What's a tiny, non-obvious trait or habit that you find unexpectedly attractive?",
            "Ideal first date energy: playful competition, long walk-and-talk, or cozy dinner across the table?",
            "Are you more of a teasing-banter person or a sincere-compliments person?",
            "What's the best date you've ever been on—or the one you still want to try?",
            "What song instantly gives you 'main character / late-night drive' energy?",
            "Slow burn where you build tension, or instant spark where you both just know?",
            "What's a flirty move that works way better on you than people realize?",
            "If I planned a surprise Friday night for us, what clue would make you most excited?",
            "What's your love language in practice—what actually makes you feel wanted?",
            "Texting style when you're into someone: rapid-fire banter, voice notes, or thoughtful essays?",
            "What's a subtle green flag that tells you the chemistry is real?",
            "Dressed up for a night out or matching hoodies on the couch—which wins tonight?",
            "What's a playful question you secretly love being asked on a date?",
            "What kind of adventure would make a memorable third date?",
        ],
    },
    {
        "id": "research",
        "name": "Research-Backed Connection",
        "short": "Connection",
        "tagline": "Gradual self-disclosure from warm-up to closeness.",
        "attribution": "Inspired by classic interpersonal closeness research (e.g., Arthur Aron's 36 Questions paradigm) — sequenced warm-up → personal → vulnerable.",
        "questions": [
            "Given the choice of anyone in the world, whom would you want as a dinner guest?",
            "Before making a phone call, do you ever rehearse what you're going to say—and why?",
            "For you, what would constitute a 'perfect' day from morning to night?",
            "When did you last sing to yourself, or to someone else?",
            "If you could wake up tomorrow having gained one quality or ability, what would it be?",
            "What's something you're deeply grateful for in your life right now?",
            "If you could change anything about the way you were raised, what would it be?",
            "Is there something you've dreamed of doing for a long time? Why haven't you done it yet?",
            "What is the greatest accomplishment of your life so far?",
            "What do you value most in a close friendship or partnership?",
            "What is your most treasured memory—one that still feels vivid?",
            "How close and warm is your family? Do you feel your childhood was happier than most?",
            "If you knew we were going to become close, what's one important thing I should know about you?",
            "Share a moment in your life when you felt genuinely proud of who you were being.",
            "Complete this sentence thoughtfully: 'I wish I had someone with whom I could share…'",
        ],
    },
    {
        "id": "rather",
        "name": "Would You Rather",
        "short": "Rather",
        "tagline": "Quick either/or picks with a \"why\" behind them.",
        "attribution": "Curated either/or prompts",
        "questions": [
            "Would you rather always know when someone is lying, or always get away with a harmless fib?",
            "Would you rather live by the ocean with no mountains, or in the mountains with no ocean?",
            "Would you rather relive one perfect day once a year, or get a preview of one future day?",
            "Would you rather cook every meal at home, or eat out for every meal—for a whole year?",
            "Would you rather have a personal chef or a personal driver?",
            "Would you rather be the funniest person in the room, or the wisest?",
            "Would you rather take one epic trip a year, or a small getaway every month?",
            "Would you rather speak every language fluently, or play every instrument beautifully?",
            "Would you rather have two extra hours every day, or one extra day every week?",
            "Would you rather explore the deep ocean or outer space?",
            "Would you rather give up music or give up movies and TV?",
            "Would you rather host the party or be the guest who gets to leave early?",
            "Would you rather have a rewind button or a pause button for your life?",
            "Would you rather live in a tiny home in your dream city, or a huge home somewhere quiet?",
            "Would you rather read the book first or watch the movie first?",
            "Would you rather lose your phone for a week or your bed for a week?",
            "Would you rather be famous for something silly, or do something important nobody hears about?",
            "Would you rather get a surprise party or a surprise day entirely alone?",
            "Would you rather have dinner with your great-great-grandparents or your great-great-grandchildren?",
            "Would you rather always be ten minutes early or always be twenty minutes late?",
            "Would you rather receive a handwritten letter or an unexpected phone call?",
        ],
    },
    {
        "id": "future",
        "name": "Dreams & Future",
        "short": "Future",
        "tagline": "Hopes, plans, and the life you're building.",
        "attribution": "Goals & imagination prompts",
        "questions": [
            "What does an ordinary Tuesday look like in the life you're hoping to build?",
            "If money were completely handled, how would you spend your time?",
            "What's one thing you'd love to be able to say you did a year from now?",
            "Where in the world could you see yourself living, even just for a year?",
            "What's a skill you want to be known for ten years from now?",
            "What's a big risk you're glad you took—or one you're still considering?",
            "What would you start tomorrow if you knew it couldn't fail?",
            "What does success mean to you right now, in one sentence?",
            "What tradition would you love to start?",
            "What's something you hope never changes about you?",
            "If you opened a small business just for joy, what would it be?",
            "What's on your list of things to do before your next big birthday?",
            "What kind of home do you picture—what does it sound, smell, and feel like?",
            "What's a cause you'd love to give more of your time to?",
            "What's a dream you've outgrown, and what replaced it?",
            "What would you want to be asked about in an interview when you're 80?",
            "Which part of the future makes you most curious?",
            "What's one habit that future-you would thank you for starting?",
            "If you took a six-month sabbatical, what would you do with it?",
            "What's something you'd love to build, write, or make someday?",
            "Who do you want cheering beside you when something big goes right?",
        ],
    },
    {
        "id": "nostalgia",
        "name": "Childhood & Nostalgia",
        "short": "Nostalgia",
        "tagline": "Favorite memories, family stories, and simpler days.",
        "attribution": "Memory & storytelling prompts",
        "questions": [
            "What smell or sound instantly takes you back to being a kid?",
            "What did you want to be when you grew up, and what drew you to it?",
            "What was your favorite thing to do on a summer day as a kid?",
            "What cartoon, show, or movie did you watch over and over?",
            "What's a family story that gets retold every single time?",
            "What toy or object did you treasure most growing up?",
            "What was your bedroom like when you were a teenager?",
            "Who was a grown-up outside your family who made a difference to you?",
            "What song takes you straight back to a specific moment?",
            "What's the most trouble you ever got into at school?",
            "What meal tastes like home to you?",
            "What was your first job, and what did it teach you?",
            "What fashion choice from your past do you still think about?",
            "What's a rule from your childhood that you'd keep—or happily toss?",
            "What game did you and your friends make up?",
            "What were you surprisingly good at as a kid?",
            "What did you believe as a child that makes you laugh now?",
            "What's the best gift you remember receiving when you were young?",
            "What place from your childhood would you visit again if it were unchanged?",
            "Who was your first close friend, and what made you click?",
            "What part of kid-you is still alive and well today?",
        ],
    },
    {
        "id": "mix",
        "name": "Custom / Mix",
        "short": "Mix & Custom",
        "tagline": "Shuffle across all decks or write your own questions.",
        "attribution": "Every curated prompt + your custom questions",
        "questions": [],
    },
]

PACK_MAP = {p["id"]: p for p in PACKS}
ALL_CURATED = [
    {"pack_id": p["id"], "pack_name": p["short"], "text": q}
    for p in PACKS
    if p["id"] != "mix"
    for q in p["questions"]
]


# ---- Storage ----
# Rooms are plain dicts. A "store" loads and saves them and offers three methods:
#   read(code)    -> room dict or None
#   edit(code)    -> context manager yielding a room (or None); changes are saved on exit
#   create(build) -> picks a free code, saves build(code), returns the room
# SqliteStore below is the default. cloudflare/src/worker.py supplies one for Cloudflare.
def is_expired(room, now):
    return now - room["updated_at"] > ROOM_TTL_SECONDS


def random_code():
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LEN))


class RoomsFull(Exception):
    """Raised instead of erasing live games when MAX_ROOMS rooms already exist."""


class SqliteStore:
    """One JSON document per room in SQLite.

    SQLite is the single source of truth, so rooms survive restarts and several
    gunicorn workers can share them.
    """

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.conn = None
        self.pid = None
        self.last_prune = 0.0

    def _connect(self):
        """Return this process's connection, opening it on first use (safe after a fork)."""
        import sqlite3  # Imported here because Cloudflare's Python does not need it

        if self.conn is not None and self.pid == os.getpid():
            return self.conn
        if self.path != ":memory:":
            # Create the file ourselves so only this OS user can read the answers.
            os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        conn = sqlite3.connect(
            self.path, timeout=10, isolation_level=None, check_same_thread=False
        )
        conn.execute("PRAGMA secure_delete = ON")  # Overwrite erased answers with zeros
        conn.execute(
            "CREATE TABLE IF NOT EXISTS rooms ("
            "code TEXT PRIMARY KEY, data TEXT NOT NULL, updated_at REAL NOT NULL)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS rooms_updated ON rooms (updated_at)")
        # Recent create/join tries, kept one minute, for the per-visitor limit.
        conn.execute(
            "CREATE TABLE IF NOT EXISTS tries (visitor TEXT NOT NULL, ts REAL NOT NULL)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS tries_visitor ON tries (visitor, ts)")
        for statement in ACCOUNT_SCHEMA:  # Optional passkey sign-in
            conn.execute(statement)
        ensure_account_columns(_sqlite_query(conn))
        self.conn, self.pid, self.last_prune = conn, os.getpid(), 0.0
        return conn

    @contextmanager
    def _write_tx(self):
        """Exclusive write transaction: commits on success, rolls back on any error."""
        with self.lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                now = time.time()
                if now - self.last_prune > PRUNE_INTERVAL_SECONDS:
                    self._delete_expired(conn, now)
                    self.last_prune = now
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    @staticmethod
    def _load(conn, code):
        row = conn.execute(
            "SELECT data FROM rooms WHERE code = ? AND updated_at >= ?",
            (code, time.time() - ROOM_TTL_SECONDS),
        ).fetchone()
        return row[0] if row else None

    @staticmethod
    def _delete_expired(conn, now):
        conn.execute("DELETE FROM rooms WHERE updated_at < ?", (now - ROOM_TTL_SECONDS,))
        delete_expired_account_data(_sqlite_query(conn), now)

    @contextmanager
    def account_tx(self):
        """A write transaction for sign-in data, as a query function returning dict rows."""
        with self._write_tx() as conn:
            yield _sqlite_query(conn)

    def read(self, code):
        """Used by polling; never takes the write lock."""
        with self.lock:
            data = self._load(self._connect(), code)
        return json.loads(data) if data else None

    @contextmanager
    def edit(self, code):
        with self._write_tx() as conn:
            before = self._load(conn, code)
            room = json.loads(before) if before else None
            yield room
            if room is not None:
                after = json.dumps(room)
                if after != before:
                    conn.execute(
                        "UPDATE rooms SET data = ?, updated_at = ? WHERE code = ?",
                        (after, room["updated_at"], code),
                    )

    def allow(self, visitor):
        """Count one create or join try; False once the visitor is over the limit."""
        with self._write_tx() as conn:
            now = time.time()
            conn.execute("DELETE FROM tries WHERE ts < ?", (now - 60,))
            used = conn.execute(
                "SELECT COUNT(*) FROM tries WHERE visitor = ?", (visitor,)
            ).fetchone()[0]
            if used >= MAX_TRIES_PER_MINUTE:
                return False
            conn.execute("INSERT INTO tries (visitor, ts) VALUES (?, ?)", (visitor, now))
            return True

    def create(self, build):
        with self._write_tx() as conn:
            self._delete_expired(conn, time.time())
            count = conn.execute("SELECT COUNT(*) FROM rooms").fetchone()[0]
            if count >= MAX_ROOMS:
                raise RoomsFull()  # Refuse rather than erase someone's live game
            code = random_code()
            while conn.execute("SELECT 1 FROM rooms WHERE code = ?", (code,)).fetchone():
                code = random_code()
            room = build(code)
            conn.execute(
                "INSERT INTO rooms (code, data, updated_at) VALUES (?, ?, ?)",
                (code, json.dumps(room), room["updated_at"]),
            )
            return room


def _sqlite_query(conn):
    def q(sql, *params):
        cursor = conn.execute(sql, params)
        if cursor.description is None:
            return []
        columns = [col[0] for col in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]

    return q


default_store = SqliteStore(DB_PATH)


def _store():
    return request.environ.get("q21.store") or default_store


# ---- Helpers ----
def _clean_text(value, max_len):
    if not isinstance(value, str):
        return ""
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+", " ", value).strip()
    return cleaned[:max_len]


def _json_body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _hash_token(token):
    # Tokens are 128-bit random values, so a plain fast hash is sufficient here.
    return hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()


def _get_player_token():
    # Header only: a token in the address could end up in logs or browser history.
    return request.headers.get("X-Player-Token", "").strip()


def _visitor_allowed():
    """Per-visitor limit on creating and joining rooms (server version)."""
    if request.environ.get("q21.visitor_checked"):
        return True  # The Cloudflare version already counted this try in worker.py
    allow = getattr(_store(), "allow", None)
    if allow is None:
        return True  # The Cloudflare version enforces its own limit in worker.py
    address = request.remote_addr or "unknown"
    # Only a hash of the address is kept, and only for a minute.
    return allow(hashlib.sha256(address.encode("utf-8", "replace")).hexdigest())


def _too_many_tries():
    return jsonify({"error": "Too many tries. Wait a minute and try again."}), 429


def _identify_role(room, token):
    if not token:
        return None
    token_hash = _hash_token(token)
    for role in ("p1", "p2"):
        player = room["players"].get(role)
        if player and secrets.compare_digest(player["token_hash"], token_hash):
            return role
    return None


ROOM_NOT_FOUND = "Room not found. Check the code, and note that each room holds two players."


def _room_not_found():
    """The one answer for an unknown, expired, full or someone else's room.

    Wrong code, wrong token and a room you aren't in all look exactly alike, so
    nobody can use the answers to find out which room codes exist.
    """
    return jsonify({"error": ROOM_NOT_FOUND}), 404


def _room_is_open(room):
    """False for a missing room and for one past its lifetime, even before it is erased."""
    return bool(room) and not is_expired(room, time.time())


def _member_role(room, token):
    """The room membership check every room route goes through.

    Returns "p1" or "p2" only for an open room and the token of one of its two
    players; None otherwise. Tokens belong to one room, so a token from another
    room never matches.
    """
    if not _room_is_open(room):
        return None
    return _identify_role(room, token)


def _question_status(question):
    """The lock state of a stored question, read through the rules module."""
    status = rules.status_of(question["answers"])
    if question["revealed"] != (status == rules.REVEALED):
        return "inconsistent"  # Damaged data: show no partner answer, take no lock
    return status


def _find_question(room, qid):
    if room["current"] and room["current"]["id"] == qid:
        return room["current"]
    return next((item for item in room["history"] if item["id"] == qid), None)


def _draw_question(room, pack_id=None, shuffle=False):
    if pack_id and pack_id in PACK_MAP:
        room["pack_id"] = pack_id
    pid = room["pack_id"]

    used_texts = set(room["seen_texts"])

    # Guided pacing: follow the planned warm-up -> values -> deep arc. Rerolls
    # and skips advance to the next planned question; when the plan runs out,
    # the normal draw logic takes back over. Custom questions bypass this.
    guided_entry = None
    if room.get("pacing") == "guided":
        guided_entry = pacing.next_from_plan(room.get("guided_plan") or [], used_texts)

    if guided_entry:
        text = guided_entry["text"]
        source_pack = guided_entry["pack_name"]
    elif pid == "mix":
        pool = [item for item in ALL_CURATED if item["text"] not in used_texts]
        if not pool:
            pool = list(ALL_CURATED)
            room["seen_texts"] = []
        chosen = secrets.choice(pool)
        text = chosen["text"]
        source_pack = chosen["pack_name"]
    else:
        pack = PACK_MAP[pid]
        candidates = [q for q in pack["questions"] if q not in used_texts]
        if not candidates:
            # All prompts in this pack used—reset tracking for this pack so players never get stuck
            room["seen_texts"] = [t for t in room["seen_texts"] if t not in pack["questions"]]
            candidates = list(pack["questions"])
        # Research-backed pack defaults to sequential warm-up -> vulnerability order unless shuffled
        if pid == "research" and not shuffle:
            text = candidates[0]
        else:
            text = secrets.choice(candidates)
        source_pack = pack["short"]

    room["seen_texts"].append(text)
    current = {
        "id": secrets.token_hex(4),
        "num": len(room["history"]) + 1,
        "text": text,
        "pack_name": (
            source_pack
            if not guided_entry
            else source_pack + " \u00b7 " + pacing.SEGMENT_LABELS[guided_entry["segment"] - 1]
        ),
        "segment": guided_entry["segment"] if guided_entry else None,
        "is_custom": False,
        "favorite": False,
        "answers": {"p1": None, "p2": None},
        "reactions": {"p1": None, "p2": None},  # Each player's reaction to the other's answer
        "revealed": False,
        "ts": int(time.time()),
    }
    room["current"] = current
    if room["players"].get("p2") is not None:
        room["status"] = "playing"
    room["updated_at"] = time.time()


def _serialize_room(room, role):
    other = "p2" if role == "p1" else "p1"
    p1 = room["players"].get("p1")
    p2 = room["players"].get("p2")

    current_out = None
    if room["current"]:
        c = room["current"]
        status = _question_status(c)
        revealed = status == rules.REVEALED
        current_out = {
            "id": c["id"],
            "num": c["num"],
            "text": c["text"],
            "pack_name": c["pack_name"],
            "is_custom": c["is_custom"],
            "favorite": c["favorite"],
            "revealed": revealed,
            "my_answer": rules.visible_answer(status, c["answers"], role, role),
            # Before the reveal a partner's answer is a bare yes/no: no text, length or hash
            "partner_submitted": rules.partner_locked(c["answers"], role),
            # Blind reveal: NEVER send partner's answer until both have answered
            "partner_answer": rules.visible_answer(status, c["answers"], role, other),
            "my_reaction": c["reactions"].get(role),
            "partner_reaction": c["reactions"].get(other),
        }
        if revealed and c.get("vibe"):
            current_out["vibe_matches"] = rules.matched_vibe_tags(c["vibe"], role)

    history_out = []
    for h in room["history"]:
        h_status = _question_status(h)
        item = {
            "id": h["id"],
            "num": h["num"],
            "text": h["text"],
            "pack_name": h["pack_name"],
            "is_custom": h["is_custom"],
            "favorite": h["favorite"],
            "my_answer": rules.visible_answer(h_status, h["answers"], role, role),
            # Only revealed questions are ever archived; this check keeps it that way.
            "partner_answer": rules.visible_answer(h_status, h["answers"], role, other),
            "my_reaction": h["reactions"].get(role),
            "partner_reaction": h["reactions"].get(other),
        }
        if h_status == rules.REVEALED and h.get("vibe"):
            item["vibe_matches"] = rules.matched_vibe_tags(h["vibe"], role)
        history_out.append(item)

    return {
        "code": room["code"],
        "status": room["status"],
        "round": room["round"],
        "role": role,
        "pack_id": room["pack_id"],
        "pacing": room.get("pacing", "shuffle"),
        "players": {
            "p1": p1["name"] if p1 else None,
            "p2": p2["name"] if p2 else None,
            "me": room["players"][role]["name"],
            "partner": room["players"][other]["name"] if room["players"].get(other) else None,
        },
        "answered_count": len(room["history"]),
        "max_questions": MAX_QUESTIONS,
        "current": current_out,
        "history": history_out,
        "favorites_count": sum(1 for h in room["history"] if h["favorite"]),
        "updated_at": room["updated_at"],
    }


@app.after_request
def _add_security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; "  # No inline scripts: the page's script is /app.js
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "form-action 'self'; "
        "frame-ancestors 'none';"
    )
    # Browsers only honor this over HTTPS, so it is harmless on plain-HTTP local runs.
    response.headers["Strict-Transport-Security"] = "max-age=31536000"
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"  # Private answers never hit a cache
    return response


# ---- PWA assets ----
ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
  <rect width="512" height="512" rx="112" fill="#171316"/>
  <rect x="28" y="28" width="456" height="456" rx="92" fill="none" stroke="#f59e0b" stroke-opacity="0.38" stroke-width="10"/>
  <text x="256" y="278" text-anchor="middle" font-family="-apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif" font-size="200" font-weight="800" fill="#f59e0b">21</text>
  <text x="256" y="376" text-anchor="middle" font-family="-apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif" font-size="54" font-weight="700" letter-spacing="8" fill="#f5efe9">SPARK</text>
</svg>"""

MANIFEST_JSON = """{
  "name": "21 Questions — Connect",
  "short_name": "21Q",
  "description": "Private 2-player getting-to-know-you 21 Questions game with curated topic decks and blind answer reveal.",
  "start_url": "/",
  "display": "standalone",
  "background_color": "#141114",
  "theme_color": "#141114",
  "orientation": "portrait",
  "icons": [
    {
      "src": "/icon.svg",
      "sizes": "any",
      "type": "image/svg+xml",
      "purpose": "any maskable"
    }
  ]
}"""

# Link-preview picture (1200x630 PNG) shown when the game is shared on social apps.
OG_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAABLAAAAJ2CAMAAAB4notuAAAAkFBMVEX17+nv6eTd19LYzNTSzMjVytDRxszJv8PB"
    "uL27sba2rLKvp6mnoKH1ngumnqLynAvvmgvikgy7j0zTiQyWjpHHgQ2xeSCFfoKdbSKNXRCAVBB6VBBybG9hXF5k"
    "UTdTTlFiRh5XOxJIQ0dFQEM+ODY8LyI2KRwsKCsrIRshHR4eGR4gGRQcGRwaFxkWExUUERSNlkBrAAAyeElEQVR4"
    "2u2deVuyShxA0zK3tHzEyDd4yOVGmuL3/3ZXUPaZYUAr0XP+uLd8YRZkTrP8GO52AAA14Y5LAAAICwAAYQEAwgIA"
    "QFgAAAgLABAWAADCAgBAWACAsAAAEBYAAMICAIQFAICwAAAQFgAgLAAAhAUAgLAAAGEBACAsAACEBQAICwAAYQEA"
    "ICwAQFgAAAgLAABhAQDCAgBAWACAsAAAEBYAAMICAIQFAICwAAAQFgAgLAAAhAUAgLAAAGEBACAsAACEBQAICwAA"
    "YQEAICwAQFgAAAgLAABhAQDCAgBAWAAACAsAEBYAAMICAEBYAICwAAAQFgAAwgIAhAUAgLAAAGEBACAsAACEBQAI"
    "CwAAYQEAICwAQFgAAAgLAABhAQDCAgBAWAAACAsAEBYAAMICAEBYAICwAAAQFgAAwgIAhAUAgLAAABAWACAsAACE"
    "BQCAsAAAYQEAICwAAIQFAAgLAABhAQDCAgBAWAAACAsAEBYAAMICAEBYAICwAAAQFgAAwgIAhAUAgLAAABAWACAs"
    "AACEBQCAsAAAYQEAICwAAIQFAAgLAABhAQAgLABAWAAACAsAAGEBAMICAEBYAAAICwAQFgAAwgIAhAUAgLAAABAW"
    "ACAsAACEBQCAsAAAYQEAICwAAIQFAAgLAABhAQAgLABAWAAACAsAAGEBAMICAEBYAAAICwAQFgAAwgIAQFgAgLAA"
    "ABAWAADCAgCEBQCAsAAAEBYAICwAAIQFAAgLAABhAQAgLABAWAAACAsAAGEBAMICAEBYAAAICwAQ1u/yfg1wVwFc"
    "u7Derw3uLYDrFNb7tcL9BXBlwnq/brjFAK5GWO+3AHcZwBUI6/124EYDqLewhA17fQ2gLIArE9aVukplLW42gHoK"
    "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"
)

SW_JS = """self.addEventListener('install', (event) => {
  self.skipWaiting();
});
self.addEventListener('activate', (event) => {
  event.waitUntil(self.clients.claim());
});
self.addEventListener('fetch', (event) => {
  event.respondWith(fetch(event.request));
});
"""


@app.route("/icon.svg")
def icon_svg():
    return Response(ICON_SVG, mimetype="image/svg+xml")


@app.route("/manifest.json")
def manifest_json():
    return Response(MANIFEST_JSON, mimetype="application/manifest+json")


@app.route("/og.png")
def og_png():
    response = Response(OG_PNG, mimetype="image/png")
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response


@app.route("/sw.js")
def sw_js():
    return Response(SW_JS, mimetype="application/javascript")


# ---- API routes ----
@app.route("/api/packs", methods=["GET"])
def list_packs():
    return jsonify(
        [
            {
                "id": p["id"],
                "name": p["name"],
                "short": p["short"],
                "tagline": p["tagline"],
                "attribution": p["attribution"],
                "count": len(ALL_CURATED) if p["id"] == "mix" else len(p["questions"]),
            }
            for p in PACKS
        ]
    )


def _build_guided_plan():
    """The full 21-question guided arc for a new room, drawn from the curated packs."""
    packs = {p["id"]: list(p["questions"]) for p in PACKS if p["id"] != "mix"}
    names = {p["id"]: p["short"] for p in PACKS}
    return pacing.build_guided_plan(packs, names, secrets.choice)


@app.route("/api/rooms", methods=["POST"])
def create_room():
    if not _visitor_allowed():
        return _too_many_tries()
    data = _json_body()
    name = _clean_text(data.get("name"), MAX_NAME_LEN) or "Player 1"
    pack_id = _clean_text(data.get("pack_id"), 24)
    if pack_id not in PACK_MAP:
        pack_id = "icebreakers"
    pacing_mode = "guided" if _clean_text(data.get("pacing"), 8) == "guided" else "shuffle"
    now = time.time()

    token = secrets.token_urlsafe(16)

    def build(code):
        return {
            "code": code,
            "status": "waiting",
            "round": 1,
            "pack_id": pack_id,
            "pacing": pacing_mode,
            "guided_plan": _build_guided_plan() if pacing_mode == "guided" else [],
            "players": {
                # Only a hash of the token is stored, never the token itself.
                "p1": {"name": name, "token_hash": _hash_token(token)},
                "p2": None,
            },
            "seen_texts": [],
            "current": None,
            "history": [],
            "created_at": now,
            "updated_at": now,
        }

    try:
        room = _store().create(build)
    except RoomsFull:
        return jsonify({"error": "The game is full right now. Try again a little later."}), 503
    return jsonify(
        {"token": token, "role": "p1", "state": _serialize_room(room, "p1")}
    ), 201


@app.route("/api/rooms/<code>/join", methods=["POST"])
def join_room(code):
    if not _visitor_allowed():
        return _too_many_tries()
    code = _clean_text(code, 12).upper()
    data = _json_body()
    name = _clean_text(data.get("name"), MAX_NAME_LEN) or "Player 2"
    existing_token = _clean_text(data.get("token"), 64) or _get_player_token()
    now = time.time()

    with _store().edit(code) as room:
        if not _room_is_open(room):
            return _room_not_found()

        existing_role = _member_role(room, existing_token)
        if existing_role:
            room["updated_at"] = now
            return jsonify(
                {
                    "token": existing_token,
                    "role": existing_role,
                    "state": _serialize_room(room, existing_role),
                }
            )

        if room["players"].get("p2") is not None:
            return _room_not_found()  # Same answer as a wrong code, so codes can't be probed

        token = secrets.token_urlsafe(16)
        room["players"]["p2"] = {"name": name, "token_hash": _hash_token(token)}
        if room["status"] == "waiting":
            _draw_question(room, room["pack_id"], shuffle=False)
        room["updated_at"] = now
        return jsonify(
            {
                "token": token,
                "role": "p2",
                "state": _serialize_room(room, "p2"),
            }
        )


@app.route("/api/rooms/<code>/state", methods=["GET"])
def room_state(code):
    code = _clean_text(code, 12).upper()
    token = _get_player_token()
    room = _store().read(code)
    role = _member_role(room, token)
    if not role:
        return _room_not_found()
    return jsonify(_serialize_room(room, role))


@app.route("/api/rooms/<code>/pack", methods=["POST"])
def change_pack(code):
    code = _clean_text(code, 12).upper()
    token = _get_player_token()
    data = _json_body()
    pack_id = _clean_text(data.get("pack_id"), 24)
    draw_now = bool(data.get("draw_now", False))
    if pack_id not in PACK_MAP:
        return jsonify({"error": "Invalid topic pack."}), 400

    with _store().edit(code) as room:
        role = _member_role(room, token)
        if not role:
            return _room_not_found()
        room["pack_id"] = pack_id
        # Switching decks leaves the guided arc behind: the planned arc belongs
        # to the packs it was drawn from.
        room["pacing"] = "shuffle"
        room["guided_plan"] = []
        # If explicitly requested and current question hasn't been answered/revealed yet, swap prompt
        if draw_now and room["status"] == "playing" and (
            not room["current"]
            or (
                not room["current"]["revealed"]
                and room["current"]["answers"]["p1"] is None
                and room["current"]["answers"]["p2"] is None
            )
        ):
            _draw_question(room, pack_id, shuffle=False)
        room["updated_at"] = time.time()
        return jsonify(_serialize_room(room, role))


@app.route("/api/rooms/<code>/draw", methods=["POST"])
def draw_next(code):
    code = _clean_text(code, 12).upper()
    token = _get_player_token()
    data = _json_body()
    shuffle = bool(data.get("shuffle", False))
    skip_current = bool(data.get("skip", False))

    with _store().edit(code) as room:
        role = _member_role(room, token)
        if not role:
            return _room_not_found()
        if room["players"].get("p2") is None:
            return jsonify({"error": "Wait for Player 2 to join first."}), 400
        if room["status"] == "recap":
            return jsonify({"error": "This round is finished. Start a new round to keep playing!"}), 400

        # If current question was revealed, archive it before drawing next
        if room["current"] and room["current"]["revealed"]:
            room["history"].append(room["current"])
            room["current"] = None
            if len(room["history"]) >= MAX_QUESTIONS:
                room["status"] = "recap"
                room["updated_at"] = time.time()
                return jsonify(_serialize_room(room, role))
        elif room["current"] and not skip_current and not shuffle:
            return jsonify({"error": "Finish answering or tap Skip/Reroll to draw a new prompt."}), 400

        _draw_question(room, room["pack_id"], shuffle=shuffle)
        return jsonify(_serialize_room(room, role))


@app.route("/api/rooms/<code>/custom", methods=["POST"])
def set_custom_question(code):
    code = _clean_text(code, 12).upper()
    token = _get_player_token()
    data = _json_body()
    text = _clean_text(data.get("text"), MAX_QUESTION_LEN)
    if not text:
        return jsonify({"error": "Type a question first."}), 400

    with _store().edit(code) as room:
        role = _member_role(room, token)
        if not role:
            return _room_not_found()
        if room["status"] == "recap":
            return jsonify({"error": "Start a new round to ask another question."}), 400

        if room["current"] and room["current"]["revealed"]:
            room["history"].append(room["current"])
            if len(room["history"]) >= MAX_QUESTIONS:
                room["current"] = None
                room["status"] = "recap"
                room["updated_at"] = time.time()
                return jsonify(_serialize_room(room, role))

        room["current"] = {
            "id": secrets.token_hex(4),
            "num": len(room["history"]) + 1,
            "text": text,
            "pack_name": f"Custom by {room['players'][role]['name']}",
            "is_custom": True,
            "favorite": False,
            "answers": {"p1": None, "p2": None},
            "reactions": {"p1": None, "p2": None},  # Each player's reaction to the other's answer
            "revealed": False,
            "ts": int(time.time()),
        }
        if room["players"].get("p2") is not None:
            room["status"] = "playing"
        room["updated_at"] = time.time()
        return jsonify(_serialize_room(room, role))


@app.route("/api/rooms/<code>/answer", methods=["POST"])
def submit_answer(code):
    code = _clean_text(code, 12).upper()
    token = _get_player_token()
    data = _json_body()
    answer = _clean_text(data.get("answer"), MAX_ANSWER_LEN)
    if not answer:
        return jsonify({"error": "Write your answer before locking it in."}), 400

    with _store().edit(code) as room:
        role = _member_role(room, token)
        if not role:
            return _room_not_found()
        if room["status"] != "playing" or not room["current"]:
            return jsonify({"error": "No active question right now."}), 400
        current = room["current"]
        try:
            # The whole lock, and the reveal it may cause, happens inside this one
            # storage transaction, so two players locking at once can't race.
            result = rules.apply_lock(_question_status(current), current["answers"], role, answer)
        except rules.LockRefused as exc:
            if exc.reason == "answer_locked":
                return jsonify({"error": "Your answer is locked in and can't be changed."}), 409
            return jsonify({"error": "This question can't take answers right now."}), 400
        if result.changed:
            current["answers"] = dict(result.answers)
            current["revealed"] = result.next == rules.REVEALED
            room["updated_at"] = time.time()
        return jsonify(_serialize_room(room, role))


@app.route("/api/rooms/<code>/favorite", methods=["POST"])
def toggle_favorite(code):
    code = _clean_text(code, 12).upper()
    token = _get_player_token()
    data = _json_body()
    qid = _clean_text(data.get("id"), 16)

    with _store().edit(code) as room:
        role = _member_role(room, token)
        if not role:
            return _room_not_found()

        item = _find_question(room, qid)
        if not item:
            return jsonify({"error": "Question not found."}), 404
        item["favorite"] = not item["favorite"]

        room["updated_at"] = time.time()
        return jsonify(_serialize_room(room, role))


@app.route("/api/rooms/<code>/react", methods=["POST"])
def set_reaction(code):
    """Set (or clear, with an empty emoji) your reaction to your partner's answer."""
    code = _clean_text(code, 12).upper()
    token = _get_player_token()
    data = _json_body()
    qid = _clean_text(data.get("id"), 16)
    emoji = _clean_text(data.get("emoji"), 8)
    if emoji and emoji not in REACTION_SET:
        return jsonify({"error": "That reaction isn't available."}), 400

    with _store().edit(code) as room:
        role = _member_role(room, token)
        if not role:
            return _room_not_found()
        item = _find_question(room, qid)
        if not item:
            return jsonify({"error": "Question not found."}), 404
        if not item["revealed"]:
            return jsonify({"error": "You can react once both answers are revealed."}), 400
        item["reactions"][role] = emoji or None
        room["updated_at"] = time.time()
        return jsonify(_serialize_room(room, role))


@app.route("/api/rooms/<code>/recap", methods=["POST"])
def end_to_recap(code):
    code = _clean_text(code, 12).upper()
    token = _get_player_token()

    with _store().edit(code) as room:
        role = _member_role(room, token)
        if not role:
            return _room_not_found()
        if room["current"] and room["current"]["revealed"]:
            room["history"].append(room["current"])
        room["current"] = None
        room["status"] = "recap"
        room["updated_at"] = time.time()
        return jsonify(_serialize_room(room, role))


@app.route("/api/rooms/<code>/restart", methods=["POST"])
def restart_round(code):
    code = _clean_text(code, 12).upper()
    token = _get_player_token()
    data = _json_body()
    pack_id = _clean_text(data.get("pack_id"), 24)

    with _store().edit(code) as room:
        role = _member_role(room, token)
        if not role:
            return _room_not_found()
        if pack_id in PACK_MAP:
            room["pack_id"] = pack_id
        room["history"] = []
        room["current"] = None
        room["round"] += 1
        if room["players"].get("p2") is not None:
            _draw_question(room, room["pack_id"], shuffle=False)
        else:
            room["status"] = "waiting"
        room["updated_at"] = time.time()
        return jsonify(_serialize_room(room, role))


# ---- Optional sign-in with passkeys ----
# A passkey is a key pair made on the player's own device (unlocked with Face ID, a
# fingerprint or the phone's PIN). The game stores only the public half, which can
# check a sign-in but cannot make one, so there is no password to leak.
# Everything below uses the standard library only, so both versions run it as is.
SESSION_DAYS = 30
SAVED_GAME_DAYS = 30
MAX_SAVED_GAMES = 50
MAX_SESSIONS_PER_ACCOUNT = 10
MAX_PASSKEYS_PER_ACCOUNT = 10
SESSION_TOUCH_SECONDS = 60 * 60  # How often "last used" is updated
# Email recovery: a link that only lets someone make a new passkey, never signs in.
RECOVER_LINK_MINUTES = 15
VERIFY_LINK_HOURS = 24
MAX_MAILS_PER_ADDRESS_PER_HOUR = 3
MAX_MAILS_PER_DAY = 90  # Resend's free plan sends 100 a day
MAX_RECOVER_ASKS_PER_HOUR = 10  # Per address, whether or not it has an account
MAX_EMAIL_LEN = 254
RESEND_URL = "https://api.resend.com/emails"
MAX_LIVE_CHALLENGES = 1000
CHALLENGE_SECONDS = 5 * 60
MAX_SAVED_GAME_BYTES = 64 * 1024
ALG_ES256 = -7
ALG_RS256 = -257

ACCOUNT_SCHEMA = [
    "CREATE TABLE IF NOT EXISTS accounts (id TEXT PRIMARY KEY, name TEXT NOT NULL, "
    "created_at REAL NOT NULL, room_code TEXT NOT NULL DEFAULT '', "
    "room_token TEXT NOT NULL DEFAULT '', room_until REAL NOT NULL DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS passkeys (id TEXT PRIMARY KEY, account_id TEXT NOT NULL, "
    "public_key TEXT NOT NULL, sign_count INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL)",
    "CREATE INDEX IF NOT EXISTS passkeys_account ON passkeys (account_id)",
    "CREATE TABLE IF NOT EXISTS sessions (token_hash TEXT PRIMARY KEY, account_id TEXT NOT NULL, "
    "created_at REAL NOT NULL, expires_at REAL NOT NULL)",
    "CREATE INDEX IF NOT EXISTS sessions_account ON sessions (account_id)",
    "CREATE INDEX IF NOT EXISTS sessions_expiry ON sessions (expires_at)",
    "CREATE TABLE IF NOT EXISTS challenges (challenge TEXT PRIMARY KEY, kind TEXT NOT NULL, "
    "account_id TEXT NOT NULL DEFAULT '', name TEXT NOT NULL DEFAULT '', expires_at REAL NOT NULL)",
    "CREATE INDEX IF NOT EXISTS challenges_expiry ON challenges (expires_at)",
    "CREATE TABLE IF NOT EXISTS saved_games (id TEXT PRIMARY KEY, account_id TEXT NOT NULL, "
    "game_key TEXT NOT NULL, summary TEXT NOT NULL, data TEXT NOT NULL, saved_at REAL NOT NULL, "
    "expires_at REAL NOT NULL, UNIQUE (account_id, game_key))",
    "CREATE INDEX IF NOT EXISTS saved_games_account ON saved_games (account_id, saved_at)",
    "CREATE INDEX IF NOT EXISTS saved_games_expiry ON saved_games (expires_at)",
    # One-time email links (confirm an address, or recover an account). Only hashes are kept.
    "CREATE TABLE IF NOT EXISTS email_tokens (token_hash TEXT PRIMARY KEY, kind TEXT NOT NULL, "
    "account_id TEXT NOT NULL, email TEXT NOT NULL, expires_at REAL NOT NULL)",
    "CREATE INDEX IF NOT EXISTS email_tokens_account ON email_tokens (account_id)",
    # Mail waiting to be sent; each row is erased as it is handed to the mail service.
    "CREATE TABLE IF NOT EXISTS outbox (id TEXT PRIMARY KEY, account_id TEXT NOT NULL, "
    "to_addr TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL, created_at REAL NOT NULL)",
    # When mail went out, keyed by a hash of the address, for the sending limits. Kept a day.
    "CREATE TABLE IF NOT EXISTS mail_log (address_hash TEXT NOT NULL, ts REAL NOT NULL)",
    "CREATE INDEX IF NOT EXISTS mail_log_address ON mail_log (address_hash, ts)",
    # Every recovery request, with or without an account, by a hash of the address. Kept a day.
    "CREATE TABLE IF NOT EXISTS recover_asks (address_hash TEXT NOT NULL, ts REAL NOT NULL)",
    "CREATE INDEX IF NOT EXISTS recover_asks_address ON recover_asks (address_hash, ts)",
]

# Columns added after the first launch. Live databases already have the tables above,
# so these are added one by one when missing (see ensure_account_columns).
ACCOUNT_COLUMNS = [
    ("sessions", "label", "TEXT NOT NULL DEFAULT ''"),  # e.g. "Safari on iPhone", never the full browser string
    ("sessions", "last_used_at", "REAL NOT NULL DEFAULT 0"),
    ("sessions", "passkey_id", "TEXT NOT NULL DEFAULT ''"),  # The passkey that started it
    ("passkeys", "label", "TEXT NOT NULL DEFAULT ''"),  # The device it was made on
    ("passkeys", "last_used_at", "REAL NOT NULL DEFAULT 0"),
    ("accounts", "email", "TEXT NOT NULL DEFAULT ''"),  # Confirmed recovery address
    ("accounts", "email_pending", "TEXT NOT NULL DEFAULT ''"),  # Waiting for its confirm link
]
# Indexes on the added columns, made once the columns exist.
ACCOUNT_INDEXES = ["CREATE INDEX IF NOT EXISTS accounts_email ON accounts (email)"]


def ensure_account_columns(q):
    """Add any missing column from ACCOUNT_COLUMNS. Safe to run on every start."""
    for table, column, kind in ACCOUNT_COLUMNS:
        try:
            have = {row["name"] for row in q(f"PRAGMA table_info({table})")}
        except Exception:  # noqa: BLE001 - fall back to trying the change itself
            have = None
        if have is not None and column in have:
            continue
        try:
            q(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
        except Exception as exc:  # noqa: BLE001
            if "duplicate column" not in str(exc).lower():
                raise
    for statement in ACCOUNT_INDEXES:
        q(statement)


def delete_expired_account_data(q, now):
    """Erase finished sign-in attempts, old sessions and saved games past 30 days."""
    q("DELETE FROM challenges WHERE expires_at < ?", now)
    q("DELETE FROM sessions WHERE expires_at < ?", now)
    q("DELETE FROM saved_games WHERE expires_at < ?", now)
    q("DELETE FROM email_tokens WHERE expires_at < ?", now)
    q("DELETE FROM mail_log WHERE ts < ?", now - 86400)
    q("DELETE FROM recover_asks WHERE ts < ?", now - 86400)
    q("DELETE FROM outbox WHERE created_at < ?", now - 86400)  # Never sent: give up


# Unknown passkeys and failed checks get the same answer, so it can't be used to
# learn which passkeys have accounts here.
PASSKEY_REFUSED = "That passkey couldn't be used here. If you deleted your account, make a new one."


class PasskeyError(Exception):
    """A sign-in or account creation that must be refused. The message is shown."""


def b64url_encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text, max_len=4096):
    if not isinstance(text, str) or len(text) > max_len or not re.fullmatch(r"[A-Za-z0-9_-]*", text):
        raise PasskeyError("The passkey reply was malformed.")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def cbor_decode(data, pos=0, depth=0):
    """Decode one CBOR item (the compact binary format passkeys use). Returns (item, next_pos)."""
    if depth > 8 or pos >= len(data):
        raise PasskeyError("The passkey reply was malformed.")
    head = data[pos]
    major, info = head >> 5, head & 0x1F
    pos += 1
    if info < 24:
        value = info
    elif info in (24, 25, 26, 27):
        size = 1 << (info - 24)
        if pos + size > len(data):
            raise PasskeyError("The passkey reply was malformed.")
        value = int.from_bytes(data[pos:pos + size], "big")
        pos += size
    else:
        raise PasskeyError("The passkey reply was malformed.")  # Indefinite lengths are not used
    if major == 0:
        return value, pos
    if major == 1:
        return -1 - value, pos
    if major in (2, 3):
        if pos + value > len(data):
            raise PasskeyError("The passkey reply was malformed.")
        chunk = bytes(data[pos:pos + value])
        return (chunk if major == 2 else chunk.decode("utf-8")), pos + value
    if major in (4, 5):
        if value > 64:
            raise PasskeyError("The passkey reply was malformed.")
        if major == 4:
            items = []
            for _ in range(value):
                item, pos = cbor_decode(data, pos, depth + 1)
                items.append(item)
            return items, pos
        mapping = {}
        for _ in range(value):
            key, pos = cbor_decode(data, pos, depth + 1)
            if not isinstance(key, (int, str)):
                raise PasskeyError("The passkey reply was malformed.")
            mapping[key], pos = cbor_decode(data, pos, depth + 1)
        return mapping, pos
    if major == 7 and info in (20, 21, 22):
        return {20: False, 21: True, 22: None}[info], pos
    raise PasskeyError("The passkey reply was malformed.")


# P-256 curve (NIST FIPS 186-4), used by almost every passkey.
_P256_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_P256_A = _P256_P - 3
_P256_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
_P256_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
_P256_G = (
    0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
    0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5,
)


def _p256_on_curve(point):
    x, y = point
    p = _P256_P
    return 0 <= x < p and 0 <= y < p and (y * y - (x * x * x + _P256_A * x + _P256_B)) % p == 0


def _p256_double(pt):
    """Point doubling in Jacobian coordinates (X, Y, Z), which avoids slow divisions."""
    x, y, z = pt
    if y == 0:
        return (0, 1, 0)
    p = _P256_P
    yy = y * y % p
    s = 4 * x * yy % p
    zz = z * z % p
    m = 3 * (x - zz) * (x + zz) % p  # Uses a = -3
    x3 = (m * m - 2 * s) % p
    return x3, (m * (s - x3) - 8 * yy * yy) % p, 2 * y * z % p


def _p256_add(p1, p2):
    """Point addition in Jacobian coordinates. Z = 0 means the point at infinity."""
    if p1[2] == 0:
        return p2
    if p2[2] == 0:
        return p1
    p = _P256_P
    x1, y1, z1 = p1
    x2, y2, z2 = p2
    z1z1, z2z2 = z1 * z1 % p, z2 * z2 % p
    u1, u2 = x1 * z2z2 % p, x2 * z1z1 % p
    s1, s2 = y1 * z2 * z2z2 % p, y2 * z1 * z1z1 % p
    if u1 == u2:
        return _p256_double(p1) if s1 == s2 else (0, 1, 0)
    h, r = (u2 - u1) % p, (s2 - s1) % p
    hh = h * h % p
    hhh = h * hh % p
    v = u1 * hh % p
    x3 = (r * r - hhh - 2 * v) % p
    return x3, (r * (v - x3) - s1 * hhh) % p, h * z1 * z2 % p


def _p256_double_mul(u1, point_a, u2, point_b):
    """u1*A + u2*B in one pass (Shamir's trick). Returns the affine x, or None at infinity."""
    a, b = (point_a[0], point_a[1], 1), (point_b[0], point_b[1], 1)
    both = _p256_add(a, b)
    result = (0, 1, 0)
    for bit in range(max(u1.bit_length(), u2.bit_length()) - 1, -1, -1):
        result = _p256_double(result)
        pick = ((u1 >> bit) & 1, (u2 >> bit) & 1)
        if pick == (1, 1):
            result = _p256_add(result, both)
        elif pick == (1, 0):
            result = _p256_add(result, a)
        elif pick == (0, 1):
            result = _p256_add(result, b)
    if result[2] == 0:
        return None
    z_inv = pow(result[2], -1, _P256_P)
    return result[0] * z_inv * z_inv % _P256_P


def _der_ecdsa_signature(sig):
    """Split an ECDSA signature (ASN.1 DER: SEQUENCE of two INTEGERs) into r and s."""
    def read_int(pos):
        if pos + 2 > len(sig) or sig[pos] != 0x02:
            raise PasskeyError("The passkey signature was malformed.")
        size = sig[pos + 1]
        if size == 0 or size > 33 or pos + 2 + size > len(sig):
            raise PasskeyError("The passkey signature was malformed.")
        return int.from_bytes(sig[pos + 2:pos + 2 + size], "big"), pos + 2 + size

    if len(sig) < 8 or sig[0] != 0x30 or sig[1] != len(sig) - 2:
        raise PasskeyError("The passkey signature was malformed.")
    r, pos = read_int(2)
    s, pos = read_int(pos)
    if pos != len(sig):
        raise PasskeyError("The passkey signature was malformed.")
    return r, s


def verify_es256(key, message, signature):
    """ECDSA P-256 with SHA-256: True only for a valid signature by this key."""
    point = (key["x"], key["y"])
    if not _p256_on_curve(point):
        return False
    try:
        r, s = _der_ecdsa_signature(signature)
    except PasskeyError:
        return False
    n = _P256_N
    if not (1 <= r < n and 1 <= s < n):
        return False
    e = int.from_bytes(hashlib.sha256(message).digest(), "big")
    w = pow(s, -1, n)
    x = _p256_double_mul(e * w % n, _P256_G, r * w % n, point)
    return x is not None and x % n == r


_SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")


def verify_rs256(key, message, signature):
    """RSA PKCS#1 v1.5 with SHA-256 (used by some Windows computers)."""
    n, e = key["n"], key["e"]
    size = (n.bit_length() + 7) // 8
    if n.bit_length() < 2048 or e < 3 or len(signature) != size:
        return False
    s = int.from_bytes(signature, "big")
    if s >= n:
        return False
    padded = pow(s, e, n).to_bytes(size, "big")
    tail = _SHA256_DIGEST_INFO + hashlib.sha256(message).digest()
    expected = b"\x00\x01" + b"\xff" * (size - len(tail) - 3) + b"\x00" + tail
    return secrets.compare_digest(padded, expected)


def parse_cose_key(cose):
    """Turn the passkey's public key (COSE format) into a small JSON-safe dict."""
    if not isinstance(cose, dict):
        raise PasskeyError("This passkey type isn't supported.")
    kty, alg = cose.get(1), cose.get(3)
    if kty == 2 and alg == ALG_ES256 and cose.get(-1) == 1:
        x, y = cose.get(-2), cose.get(-3)
        if not (isinstance(x, bytes) and isinstance(y, bytes) and len(x) == 32 and len(y) == 32):
            raise PasskeyError("This passkey type isn't supported.")
        key = {"alg": ALG_ES256, "x": int.from_bytes(x, "big"), "y": int.from_bytes(y, "big")}
        if not _p256_on_curve((key["x"], key["y"])):
            raise PasskeyError("This passkey type isn't supported.")
        return key
    if kty == 3 and alg == ALG_RS256:
        n, e = cose.get(-1), cose.get(-2)
        if not (isinstance(n, bytes) and isinstance(e, bytes) and len(n) >= 256 and 0 < len(e) <= 8):
            raise PasskeyError("This passkey type isn't supported.")
        return {"alg": ALG_RS256, "n": int.from_bytes(n, "big"), "e": int.from_bytes(e, "big")}
    raise PasskeyError("This passkey type isn't supported.")


def verify_signature(key, message, signature):
    if key.get("alg") == ALG_ES256:
        return verify_es256(key, message, signature)
    if key.get("alg") == ALG_RS256:
        return verify_rs256(key, message, signature)
    return False


def _key_to_json(key):
    return json.dumps({k: (str(v) if k != "alg" else v) for k, v in key.items()})


def _key_from_json(text):
    data = json.loads(text)
    return {k: (int(v) if k != "alg" else v) for k, v in data.items()}


def _relying_party():
    """The site's own address: passkeys only work for the site they were made on."""
    parts = urlsplit(_public_url())
    return f"{parts.scheme}://{parts.netloc}", parts.hostname or ""


def _check_client_data(client_data_raw, kind, challenge):
    try:
        client_data = json.loads(client_data_raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise PasskeyError("The passkey reply was malformed.")
    origin, _ = _relying_party()
    if not isinstance(client_data, dict) or client_data.get("type") != kind:
        raise PasskeyError("The passkey reply was malformed.")
    if not secrets.compare_digest(str(client_data.get("challenge", "")), challenge):
        raise PasskeyError("That sign-in attempt expired. Please try again.")
    if client_data.get("origin") != origin:
        raise PasskeyError("This passkey belongs to a different site.")


def _check_authenticator_data(auth_data):
    """Check the device's report: right site, player present and verified. Returns flags."""
    _, rp_id = _relying_party()
    if len(auth_data) < 37:
        raise PasskeyError("The passkey reply was malformed.")
    if not secrets.compare_digest(auth_data[:32], hashlib.sha256(rp_id.encode()).digest()):
        raise PasskeyError("This passkey belongs to a different site.")
    flags = auth_data[32]
    if not flags & 0x01 or not flags & 0x04:  # User present, user verified
        raise PasskeyError("Your device didn't confirm it was you. Please try again.")
    return flags


def _take_challenge(challenge, kind):
    """Use a challenge exactly once, in its own transaction, so even a failed try spends it."""
    with _account_tx() as q:
        rows = q(
            "SELECT kind, account_id, name, expires_at FROM challenges WHERE challenge = ?",
            challenge,
        )
        q("DELETE FROM challenges WHERE challenge = ?", challenge)
    if not rows or rows[0]["kind"] != kind or float(rows[0]["expires_at"]) < time.time():
        raise PasskeyError("That sign-in attempt expired. Please try again.")
    return rows[0]


def _new_challenge(q, kind, account_id="", name=""):
    now = time.time()
    delete_expired_account_data(q, now)
    live = q("SELECT COUNT(*) AS c FROM challenges")[0]["c"]
    if int(live) >= MAX_LIVE_CHALLENGES:
        return None
    challenge = b64url_encode(secrets.token_bytes(32))
    q(
        "INSERT INTO challenges (challenge, kind, account_id, name, expires_at) VALUES (?, ?, ?, ?, ?)",
        challenge, kind, account_id, name, now + CHALLENGE_SECONDS,
    )
    return challenge


def _device_label():
    """A short, coarse name for this device, like "Safari on iPhone". Nothing more is kept."""
    ua = request.headers.get("User-Agent", "")[:512] if has_request_context() else ""
    if "iPhone" in ua:
        device = "iPhone"
    elif "iPad" in ua:
        device = "iPad"
    elif "Android" in ua:
        device = "Android phone" if "Mobile" in ua else "Android tablet"
    elif "CrOS" in ua:
        device = "Chromebook"
    elif "Macintosh" in ua:
        device = "Mac"
    elif "Windows" in ua:
        device = "Windows PC"
    elif "Linux" in ua:
        device = "Linux computer"
    else:
        device = "Unknown device"
    for marker, browser in (
        ("Edg", "Edge"), ("SamsungBrowser", "Samsung Internet"), ("Firefox/", "Firefox"),
        ("FxiOS", "Firefox"), ("CriOS", "Chrome"), ("Chrome/", "Chrome"), ("Safari/", "Safari"),
    ):
        if marker in ua:
            return f"{browser} on {device}"
    return device


def _public_id(kind, private_id):
    """A short stand-in id for a passkey or session, safe to show in the page."""
    return hashlib.sha256(f"{kind}:{private_id}".encode()).hexdigest()[:20]


def _start_session(q, account_id, passkey_id=""):
    """Make a sign-in token for this device. Only its hash is stored."""
    now = time.time()
    token = secrets.token_urlsafe(24)
    q(
        "INSERT INTO sessions (token_hash, account_id, created_at, expires_at, label, last_used_at, "
        "passkey_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
        _hash_token(token), account_id, now, now + SESSION_DAYS * 86400, _device_label(), now,
        passkey_id,
    )
    old = q(
        "SELECT token_hash FROM sessions WHERE account_id = ? ORDER BY created_at DESC",
        account_id,
    )[MAX_SESSIONS_PER_ACCOUNT:]
    for row in old:
        q("DELETE FROM sessions WHERE token_hash = ?", row["token_hash"])
    return token


def _account_tx():
    """Account storage: Cloudflare passes its own; the server version uses the SQLite file."""
    factory = request.environ.get("q21.account_tx")
    return factory() if factory else default_store.account_tx()


def _signed_in_account(q):
    token = request.headers.get("X-Account-Token", "").strip()
    if not token or len(token) > 128:
        return None
    now = time.time()
    rows = q(
        "SELECT a.id, a.name, a.created_at, a.room_code, a.room_token, a.room_until, a.email, "
        "a.email_pending, s.token_hash, s.last_used_at FROM sessions s JOIN accounts a ON a.id = s.account_id "
        "WHERE s.token_hash = ? AND s.expires_at >= ?",
        _hash_token(token), now,
    )
    if not rows:
        return None
    if now - float(rows[0]["last_used_at"] or 0) > SESSION_TOUCH_SECONDS:
        q("UPDATE sessions SET last_used_at = ? WHERE token_hash = ?", now, rows[0]["token_hash"])
    return rows[0]


def _not_signed_in():
    return jsonify({"error": "Please sign in again."}), 401


def _account_out(q, account, current_hash=None):
    current_hash = current_hash or account.get("token_hash", "")
    games = q(
        "SELECT id, summary, saved_at FROM saved_games WHERE account_id = ? AND expires_at >= ? "
        "ORDER BY saved_at DESC",
        account["id"], time.time(),
    )
    room = None
    if account["room_code"] and float(account["room_until"]) >= time.time():
        room = {"code": account["room_code"], "token": account["room_token"]}
    return {
        "name": account["name"],
        "games": [
            dict(json.loads(g["summary"]), id=g["id"], saved_at=float(g["saved_at"])) for g in games
        ],
        "room": room,
        "saved_game_days": SAVED_GAME_DAYS,
        "passkeys": [
            {
                "id": _public_id("passkey", p["id"]),
                "label": p["label"] or "A device",
                "created_at": float(p["created_at"]),
                "last_used_at": float(p["last_used_at"] or 0) or None,
            }
            for p in q(
                "SELECT id, label, created_at, last_used_at FROM passkeys WHERE account_id = ? "
                "ORDER BY created_at",
                account["id"],
            )
        ],
        "sessions": [
            {
                "id": _public_id("session", row["token_hash"]),
                "label": row["label"] or "A device",
                "created_at": float(row["created_at"]),
                "last_used_at": float(row["last_used_at"] or 0) or float(row["created_at"]),
                "this_device": row["token_hash"] == current_hash,
            }
            for row in q(
                "SELECT token_hash, label, created_at, last_used_at FROM sessions "
                "WHERE account_id = ? AND expires_at >= ? ORDER BY created_at DESC",
                account["id"], time.time(),
            )
        ],
        "max_passkeys": MAX_PASSKEYS_PER_ACCOUNT,
        "email": account.get("email") or "",
        "email_pending": account.get("email_pending") or "",
        "email_recovery": _mail_ready(),
    }


@app.route("/api/account/register/options", methods=["POST"])
def passkey_register_options():
    if not _visitor_allowed():
        return _too_many_tries()
    name = _clean_text(_json_body().get("name"), MAX_NAME_LEN)
    if not name:
        return jsonify({"error": "Type a name first."}), 400
    account_id = b64url_encode(secrets.token_bytes(16))
    with _account_tx() as q:
        challenge = _new_challenge(q, "register", account_id, name)
    if not challenge:
        return jsonify({"error": "Sign-in is busy right now. Try again in a few minutes."}), 503
    _, rp_id = _relying_party()
    return jsonify(
        {
            "challenge": challenge,
            "rp": {"name": "21 Questions", "id": rp_id},
            "user": {"id": account_id, "name": name, "displayName": name},
            "pubKeyCredParams": [
                {"type": "public-key", "alg": ALG_ES256},
                {"type": "public-key", "alg": ALG_RS256},
            ],
            "authenticatorSelection": {
                "residentKey": "required",
                "requireResidentKey": True,
                "userVerification": "required",
            },
            "attestation": "none",
            "timeout": 120000,
        }
    )


def _read_new_passkey(cred, challenge):
    """Check a new passkey's reply against the challenge. Returns (passkey_id, key, sign_count)."""
    client_data_raw = b64url_decode(cred.get("clientDataJSON"))
    attestation = b64url_decode(cred.get("attestationObject"), 8192)
    _check_client_data(client_data_raw, "webauthn.create", challenge)
    att, _ = cbor_decode(attestation)
    auth_data = att.get("authData") if isinstance(att, dict) else None
    if not isinstance(auth_data, bytes):
        raise PasskeyError("The passkey reply was malformed.")
    flags = _check_authenticator_data(auth_data)
    if not flags & 0x40 or len(auth_data) < 55:  # Must carry the new public key
        raise PasskeyError("The passkey reply was malformed.")
    id_len = int.from_bytes(auth_data[53:55], "big")
    cred_id = auth_data[55:55 + id_len]
    if not 16 <= id_len <= 1023 or len(cred_id) != id_len:
        raise PasskeyError("The passkey reply was malformed.")
    if b64url_encode(cred_id) != cred.get("id"):
        raise PasskeyError("The passkey reply was malformed.")
    cose, _ = cbor_decode(auth_data, 55 + id_len)
    key = parse_cose_key(cose)
    return b64url_encode(cred_id), key, int.from_bytes(auth_data[33:37], "big")


def _save_passkey(q, passkey_id, account_id, key, sign_count, now):
    q(
        "INSERT INTO passkeys (id, account_id, public_key, sign_count, created_at, label, last_used_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        passkey_id, account_id, _key_to_json(key), sign_count, now, _device_label(), now,
    )


@app.route("/api/account/register", methods=["POST"])
def passkey_register():
    data = _json_body()
    cred = data.get("credential") if isinstance(data.get("credential"), dict) else {}
    try:
        challenge = str(data.get("challenge", ""))[:64]
        b64url_decode(cred.get("clientDataJSON"))  # Refuse a malformed reply before spending the try
        b64url_decode(cred.get("attestationObject"), 8192)
        pending = _take_challenge(challenge, "register")
        with _account_tx() as q:
            passkey_id, key, sign_count = _read_new_passkey(cred, challenge)
            if q("SELECT 1 AS x FROM passkeys WHERE id = ?", passkey_id):
                raise PasskeyError("This passkey already has an account. Tap Sign In instead.")
            now = time.time()
            account_id, name = pending["account_id"], pending["name"]
            q("INSERT INTO accounts (id, name, created_at) VALUES (?, ?, ?)", account_id, name, now)
            _save_passkey(q, passkey_id, account_id, key, sign_count, now)
            token = _start_session(q, account_id, passkey_id)
            account = q("SELECT * FROM accounts WHERE id = ?", account_id)[0]
            return jsonify(
                {"token": token, "account": _account_out(q, account, _hash_token(token))}
            ), 201
    except PasskeyError as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/account/login/options", methods=["POST"])
def passkey_login_options():
    if not _visitor_allowed():
        return _too_many_tries()
    with _account_tx() as q:
        challenge = _new_challenge(q, "login")
    if not challenge:
        return jsonify({"error": "Sign-in is busy right now. Try again in a few minutes."}), 503
    _, rp_id = _relying_party()
    return jsonify(
        {"challenge": challenge, "rpId": rp_id, "userVerification": "required", "timeout": 120000}
    )


# Stand-in keys checked when a passkey isn't known here, so an unknown passkey takes as
# long to refuse as a known one with a bad signature (no timing hint either way).
_DUMMY_ES256 = {"alg": ALG_ES256, "x": _P256_G[0], "y": _P256_G[1]}
_DUMMY_RS256 = {"alg": ALG_RS256, "n": (1 << 2048) - 159, "e": 65537}


def _stand_in_key(signature):
    return _DUMMY_ES256 if signature[:1] == b"\x30" and len(signature) < 80 else _DUMMY_RS256


@app.route("/api/account/login", methods=["POST"])
def passkey_login():
    data = _json_body()
    cred = data.get("credential") if isinstance(data.get("credential"), dict) else {}
    try:
        challenge = str(data.get("challenge", ""))[:64]
        passkey_id = str(cred.get("id", ""))[:1400]
        client_data_raw = b64url_decode(cred.get("clientDataJSON"))
        auth_data = b64url_decode(cred.get("authenticatorData"))
        signature = b64url_decode(cred.get("signature"), 1024)
        user_handle = b64url_decode(cred.get("userHandle") or "", 128)
        _take_challenge(challenge, "login")
        with _account_tx() as q:
            _check_client_data(client_data_raw, "webauthn.get", challenge)
            _check_authenticator_data(auth_data)
            rows = q(
                "SELECT account_id, public_key, sign_count FROM passkeys WHERE id = ?", passkey_id
            )
            row = rows[0] if rows else None
            # Always check a signature, even for an unknown passkey, so both take the same time.
            key = _key_from_json(row["public_key"]) if row else _stand_in_key(signature)
            message = auth_data + hashlib.sha256(client_data_raw).digest()
            good = verify_signature(key, message, signature)
            if not row or not good:
                raise PasskeyError(PASSKEY_REFUSED)
            if user_handle and b64url_encode(user_handle) != row["account_id"]:
                raise PasskeyError(PASSKEY_REFUSED)
            count, stored = int.from_bytes(auth_data[33:37], "big"), int(row["sign_count"])
            if (count or stored) and count <= stored:
                # A counter that goes backwards can mean a copied key, so refuse it.
                raise PasskeyError(PASSKEY_REFUSED)
            q(
                "UPDATE passkeys SET sign_count = ?, last_used_at = ? WHERE id = ?",
                count, time.time(), passkey_id,
            )
            token = _start_session(q, row["account_id"], passkey_id)
            account = q("SELECT * FROM accounts WHERE id = ?", row["account_id"])[0]
            return jsonify({"token": token, "account": _account_out(q, account, _hash_token(token))})
    except PasskeyError as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/account", methods=["GET"])
def account_info():
    with _account_tx() as q:
        account = _signed_in_account(q)
        if not account:
            return _not_signed_in()
        return jsonify(_account_out(q, account))


@app.route("/api/account/logout", methods=["POST"])
def account_logout():
    token = request.headers.get("X-Account-Token", "").strip()
    with _account_tx() as q:
        if token:
            q("DELETE FROM sessions WHERE token_hash = ?", _hash_token(token))
    return jsonify({"ok": True})


@app.route("/api/account/delete", methods=["POST"])
def account_delete():
    with _account_tx() as q:
        account = _signed_in_account(q)
        if not account:
            return _not_signed_in()
        for table in ("saved_games", "sessions", "passkeys", "email_tokens", "outbox"):
            q(f"DELETE FROM {table} WHERE account_id = ?", account["id"])
        q("DELETE FROM accounts WHERE id = ?", account["id"])
    return jsonify({"ok": True})


# ---- Getting back in: more passkeys, and the devices signed in ----
# Lost phone? Sign in with another passkey (a second phone, a computer or a security
# key added here), remove the lost one, and every device it signed in is signed out.


@app.route("/api/account/passkeys/options", methods=["POST"])
def passkey_add_options():
    """Start adding another passkey to the signed-in account."""
    if not _visitor_allowed():
        return _too_many_tries()
    with _account_tx() as q:
        account = _signed_in_account(q)
        if not account:
            return _not_signed_in()
        have = q("SELECT id FROM passkeys WHERE account_id = ?", account["id"])
        if len(have) >= MAX_PASSKEYS_PER_ACCOUNT:
            return jsonify(
                {"error": f"You have {MAX_PASSKEYS_PER_ACCOUNT} passkeys, the most allowed. Remove one first."}
            ), 400
        challenge = _new_challenge(q, "add", account["id"])
    if not challenge:
        return jsonify({"error": "Sign-in is busy right now. Try again in a few minutes."}), 503
    _, rp_id = _relying_party()
    return jsonify(
        {
            "challenge": challenge,
            "rp": {"name": "21 Questions", "id": rp_id},
            "user": {"id": account["id"], "name": account["name"], "displayName": account["name"]},
            "pubKeyCredParams": [
                {"type": "public-key", "alg": ALG_ES256},
                {"type": "public-key", "alg": ALG_RS256},
            ],
            # The device skips passkeys this account already has.
            "excludeCredentials": [{"type": "public-key", "id": row["id"]} for row in have],
            "authenticatorSelection": {
                "residentKey": "required",
                "requireResidentKey": True,
                "userVerification": "required",
            },
            "attestation": "none",
            "timeout": 120000,
        }
    )


@app.route("/api/account/passkeys", methods=["POST"])
def passkey_add():
    data = _json_body()
    cred = data.get("credential") if isinstance(data.get("credential"), dict) else {}
    try:
        challenge = str(data.get("challenge", ""))[:64]
        b64url_decode(cred.get("clientDataJSON"))
        b64url_decode(cred.get("attestationObject"), 8192)
        pending = _take_challenge(challenge, "add")
        with _account_tx() as q:
            account = _signed_in_account(q)
            if not account:
                return _not_signed_in()
            if not secrets.compare_digest(str(pending["account_id"]), str(account["id"])):
                raise PasskeyError("That sign-in attempt expired. Please try again.")
            passkey_id, key, sign_count = _read_new_passkey(cred, challenge)
            if q("SELECT 1 AS x FROM passkeys WHERE id = ?", passkey_id):
                raise PasskeyError("That passkey is already saved. Try another device or a security key.")
            if len(q("SELECT id FROM passkeys WHERE account_id = ?", account["id"])) >= MAX_PASSKEYS_PER_ACCOUNT:
                raise PasskeyError(f"You have {MAX_PASSKEYS_PER_ACCOUNT} passkeys, the most allowed. Remove one first.")
            _save_passkey(q, passkey_id, account["id"], key, sign_count, time.time())
            return jsonify({"account": _account_out(q, account)}), 201
    except PasskeyError as exc:
        return jsonify({"error": str(exc)}), 400


def _find_by_public_id(rows, kind, column, public_id):
    public_id = str(public_id or "")[:40]
    for row in rows:
        if secrets.compare_digest(_public_id(kind, row[column]), public_id):
            return row
    return None


@app.route("/api/account/passkeys/remove", methods=["POST"])
def passkey_remove():
    """Remove a passkey and sign out every device it signed in."""
    data = _json_body()
    with _account_tx() as q:
        account = _signed_in_account(q)
        if not account:
            return _not_signed_in()
        rows = q("SELECT id FROM passkeys WHERE account_id = ?", account["id"])
        row = _find_by_public_id(rows, "passkey", "id", data.get("id"))
        if not row:
            return jsonify({"error": "That passkey isn't on your account any more."}), 404
        if len(rows) == 1:
            return jsonify(
                {"error": "This is your only passkey. Add another one first, or delete your account."}
            ), 400
        q("DELETE FROM passkeys WHERE id = ? AND account_id = ?", row["id"], account["id"])
        q("DELETE FROM sessions WHERE passkey_id = ? AND account_id = ?", row["id"], account["id"])
        still_in = q("SELECT 1 AS x FROM sessions WHERE token_hash = ?", account["token_hash"])
        if not still_in:  # This device was signed in with the passkey just removed
            return jsonify({"ok": True, "signed_out": True})
        return jsonify({"ok": True, "signed_out": False, "account": _account_out(q, account)})


@app.route("/api/account/sessions/revoke", methods=["POST"])
def session_revoke():
    """Sign out one device."""
    data = _json_body()
    with _account_tx() as q:
        account = _signed_in_account(q)
        if not account:
            return _not_signed_in()
        rows = q("SELECT token_hash FROM sessions WHERE account_id = ?", account["id"])
        row = _find_by_public_id(rows, "session", "token_hash", data.get("id"))
        if not row:
            return jsonify({"error": "That device is already signed out."}), 404
        q("DELETE FROM sessions WHERE token_hash = ?", row["token_hash"])
        if row["token_hash"] == account["token_hash"]:
            return jsonify({"ok": True, "signed_out": True})
        return jsonify({"ok": True, "signed_out": False, "account": _account_out(q, account)})


@app.route("/api/account/sessions/revoke-all", methods=["POST"])
def session_revoke_all():
    """Sign out every other device, or every device including this one."""
    keep_this = _json_body().get("keep_this") is not False
    with _account_tx() as q:
        account = _signed_in_account(q)
        if not account:
            return _not_signed_in()
        if keep_this:
            q(
                "DELETE FROM sessions WHERE account_id = ? AND token_hash != ?",
                account["id"], account["token_hash"],
            )
            return jsonify({"ok": True, "signed_out": False, "account": _account_out(q, account)})
        q("DELETE FROM sessions WHERE account_id = ?", account["id"])
    return jsonify({"ok": True, "signed_out": True})


# ---- Email recovery ----
# A player can add an email address to their account. If they lose every passkey, they
# ask for a link, which only lets them make a new passkey (checked with Face ID, a
# fingerprint or the device PIN). The link never signs anyone in by itself, works once,
# and ends after 15 minutes. Mail goes out through Resend after the reply is sent, and
# the reply is the same whether or not the address has an account.
RECOVER_SENT = (
    "If that email is on a 21 Questions account, a link is on its way. "
    f"It works once, for {RECOVER_LINK_MINUTES} minutes."
)
_EMAIL_RE = re.compile(r"[^@\s]{1,64}@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+")


def _mail_config():
    """Where mail goes: Cloudflare passes its secret in; the server version reads settings."""
    cfg = request.environ.get("q21.mail") if has_request_context() else None
    if cfg is None:
        cfg = {
            "key": os.environ.get("RESEND_API_KEY", ""),
            "from": os.environ.get("Q21_MAIL_FROM", ""),
            "url": os.environ.get("Q21_MAIL_URL", "") or RESEND_URL,
        }
    return cfg


def _mail_ready():
    cfg = _mail_config()
    return bool(cfg.get("key") and cfg.get("from"))


def _clean_email(value):
    email = str(value or "").strip().lower()
    if len(email) > MAX_EMAIL_LEN or not _EMAIL_RE.fullmatch(email):
        return ""
    return email


def _queue_mail(q, account_id, to_addr, subject, body, per_address_limit=True):
    """Queue one mail if the sending limits allow it. Returns True if queued.

    The notice after a recovery skips the per-address limit (it can't be asked for, only
    caused by using a link), but still counts toward the daily total.
    """
    now = time.time()
    address_hash = hashlib.sha256(f"mail:{to_addr}".encode()).hexdigest()
    recent = q(
        "SELECT COUNT(*) AS n FROM mail_log WHERE address_hash = ? AND ts >= ?",
        address_hash, now - 3600,
    )[0]["n"]
    today = q("SELECT COUNT(*) AS n FROM mail_log WHERE ts >= ?", now - 86400)[0]["n"]
    if (per_address_limit and int(recent) >= MAX_MAILS_PER_ADDRESS_PER_HOUR) or int(today) >= MAX_MAILS_PER_DAY:
        return False
    q("INSERT INTO mail_log (address_hash, ts) VALUES (?, ?)", address_hash, now)
    q(
        "INSERT INTO outbox (id, account_id, to_addr, subject, body, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        secrets.token_hex(12), account_id, to_addr, subject, body, now,
    )
    return True


def _new_email_token(q, kind, account_id, email, seconds):
    token = secrets.token_urlsafe(32)
    q(
        "INSERT INTO email_tokens (token_hash, kind, account_id, email, expires_at) VALUES (?, ?, ?, ?, ?)",
        _hash_token(token), kind, account_id, email, time.time() + seconds,
    )
    return token


def _find_email_token(q, token, kind):
    token = str(token or "")[:128]
    if not token:
        return None
    rows = q(
        "SELECT token_hash, account_id, email, expires_at FROM email_tokens "
        "WHERE token_hash = ? AND kind = ?",
        _hash_token(token), kind,
    )
    if not rows or float(rows[0]["expires_at"]) < time.time():
        return None
    return rows[0]


def take_outbox(q, limit=20):
    """Hand over mail waiting to be sent, erasing it as it goes (each mail is tried once)."""
    rows = q("SELECT id, to_addr, subject, body FROM outbox ORDER BY created_at LIMIT ?", limit)
    for row in rows:
        q("DELETE FROM outbox WHERE id = ?", row["id"])
    return rows


def resend_payload(cfg, row):
    """The request to Resend for one queued mail: (url, headers, json body)."""
    headers = {"Authorization": f"Bearer {cfg['key']}", "Content-Type": "application/json"}
    body = {"from": cfg["from"], "to": [row["to_addr"]], "subject": row["subject"], "text": row["body"]}
    return cfg.get("url") or RESEND_URL, headers, json.dumps(body)


def _send_outbox_now(cfg):
    """Server version: send queued mail from a background thread, after the reply."""
    import urllib.request

    with default_store.account_tx() as q:
        rows = take_outbox(q)
    for row in rows:
        url, headers, body = resend_payload(cfg, row)
        try:
            req = urllib.request.Request(url, data=body.encode(), headers=headers, method="POST")
            urllib.request.urlopen(req, timeout=15).close()
        except Exception:  # noqa: BLE001 - never log the address or the link
            app.logger.warning("A recovery email couldn't be sent.")


def _mail_soon():
    """Send queued mail once this reply is out. Called on both paths, so timing matches."""
    flag = request.environ.get("q21.mail_flag")
    if flag is not None:
        flag["pending"] = True  # Cloudflare sends from the accounts object's alarm
        return
    if request.environ.get("q21.account_tx"):
        return
    cfg = _mail_config()
    if cfg.get("key") and cfg.get("from"):
        threading.Thread(target=_send_outbox_now, args=(cfg,), daemon=True).start()


def _site_link(param, token):
    return f"{_public_url()}?{param}={token}"


def _mail_off():
    return jsonify({"error": "Email recovery isn't switched on yet."}), 503


@app.route("/api/account/recovery-status", methods=["GET"])
def recovery_status():
    return jsonify({"email": _mail_ready()})


@app.route("/api/account/email", methods=["POST"])
def account_set_email():
    """Add or change the recovery email. It counts only once the confirm link is used."""
    if not _mail_ready():
        return _mail_off()
    email = _clean_email(_json_body().get("email"))
    if not email:
        return jsonify({"error": "That doesn't look like an email address."}), 400
    with _account_tx() as q:
        account = _signed_in_account(q)
        if not account:
            return _not_signed_in()
        if email == account.get("email"):
            return jsonify({"account": _account_out(q, account)})
        q("DELETE FROM email_tokens WHERE account_id = ? AND kind = 'verify'", account["id"])
        token = _new_email_token(q, "verify", account["id"], email, VERIFY_LINK_HOURS * 3600)
        queued = _queue_mail(
            q, account["id"], email, "Confirm your 21 Questions recovery email",
            f"Hi {account['name']},\n\n"
            "Open this link to use this address for getting back into your 21 Questions account "
            f"if you ever lose your passkeys:\n\n{_site_link('verify_email', token)}\n\n"
            f"The link works once, for {VERIFY_LINK_HOURS} hours. If you didn't ask for this, "
            "you can ignore this email and nothing changes.\n",
        )
        if not queued:
            return jsonify({"error": "Too many emails to that address. Try again in an hour."}), 429
        q("UPDATE accounts SET email_pending = ? WHERE id = ?", email, account["id"])
        account = dict(account, email_pending=email)
        out = _account_out(q, account)
    _mail_soon()
    return jsonify({"account": out})


@app.route("/api/account/email/verify", methods=["POST"])
def account_verify_email():
    """Confirm an address from its link. Works on any device and signs no one in."""
    with _account_tx() as q:
        row = _find_email_token(q, _json_body().get("token"), "verify")
        if row:
            q("DELETE FROM email_tokens WHERE token_hash = ?", row["token_hash"])
            changed = q(
                "SELECT 1 AS x FROM accounts WHERE id = ? AND email_pending = ?",
                row["account_id"], row["email"],
            )
            if changed:
                q(
                    "UPDATE accounts SET email = ?, email_pending = '' WHERE id = ?",
                    row["email"], row["account_id"],
                )
                return jsonify({"ok": True})
    return jsonify({"error": "That link has expired or was already used."}), 400


@app.route("/api/account/email/remove", methods=["POST"])
def account_remove_email():
    with _account_tx() as q:
        account = _signed_in_account(q)
        if not account:
            return _not_signed_in()
        q("UPDATE accounts SET email = '', email_pending = '' WHERE id = ?", account["id"])
        q("DELETE FROM email_tokens WHERE account_id = ?", account["id"])
        return jsonify({"account": _account_out(q, dict(account, email="", email_pending=""))})


@app.route("/api/account/recover", methods=["POST"])
def account_recover_request():
    """Mail a recovery link. The reply never says whether the address has an account."""
    if not _visitor_allowed():
        return _too_many_tries()
    if not _mail_ready():
        return _mail_off()
    email = _clean_email(_json_body().get("email"))
    if not email:
        return jsonify({"error": "That doesn't look like an email address."}), 400
    with _account_tx() as q:
        # Every request writes and counts the same way, with or without an account, so
        # neither the reply nor its timing says which (a write is the slow part).
        now = time.time()
        address_hash = hashlib.sha256(f"ask:{email}".encode()).hexdigest()
        q("INSERT INTO recover_asks (address_hash, ts) VALUES (?, ?)", address_hash, now)
        asks = q(
            "SELECT COUNT(*) AS n FROM recover_asks WHERE address_hash = ? AND ts >= ?",
            address_hash, now - 3600,
        )[0]["n"]
        accounts = q("SELECT id, name FROM accounts WHERE email = ? LIMIT 3", email)
        if int(asks) > MAX_RECOVER_ASKS_PER_HOUR:
            accounts = []
        for account in accounts:
            token = _new_email_token(q, "recover", account["id"], email, RECOVER_LINK_MINUTES * 60)
            _queue_mail(
                q, account["id"], email, "Your 21 Questions recovery link",
                f"Hi {account['name']},\n\n"
                "Someone asked for a link to make a new passkey for your 21 Questions account.\n\n"
                f"Open this link on the device you want to use, within {RECOVER_LINK_MINUTES} minutes:\n\n"
                f"{_site_link('recover', token)}\n\n"
                "The link doesn't sign you in by itself. Your device asks for Face ID, a fingerprint "
                "or its PIN to make the new passkey.\n\n"
                "If you didn't ask for this, ignore this email. Nothing changes unless the link is used.\n",
            )
    _mail_soon()
    return jsonify({"ok": True, "message": RECOVER_SENT})


@app.route("/api/account/recover/options", methods=["POST"])
def account_recover_options():
    """Start making a new passkey from a recovery link. Spends nothing yet."""
    if not _visitor_allowed():
        return _too_many_tries()
    with _account_tx() as q:
        row = _find_email_token(q, _json_body().get("token"), "recover")
        accounts = q("SELECT id, name FROM accounts WHERE id = ?", row["account_id"]) if row else []
        if not accounts:
            return jsonify({"error": "That link has expired or was already used. Ask for a new one."}), 400
        account = accounts[0]
        have = q("SELECT id FROM passkeys WHERE account_id = ?", account["id"])
        if len(have) >= MAX_PASSKEYS_PER_ACCOUNT:
            return jsonify({"error": f"This account already has {MAX_PASSKEYS_PER_ACCOUNT} passkeys, the most allowed."}), 400
        # The challenge remembers which link it came from, so finishing can spend the link.
        challenge = _new_challenge(q, "recover", account["id"], row["token_hash"])
    if not challenge:
        return jsonify({"error": "Sign-in is busy right now. Try again in a few minutes."}), 503
    _, rp_id = _relying_party()
    return jsonify(
        {
            "challenge": challenge,
            "rp": {"name": "21 Questions", "id": rp_id},
            "user": {"id": account["id"], "name": account["name"], "displayName": account["name"]},
            "pubKeyCredParams": [
                {"type": "public-key", "alg": ALG_ES256},
                {"type": "public-key", "alg": ALG_RS256},
            ],
            "excludeCredentials": [{"type": "public-key", "id": r["id"]} for r in have],
            "authenticatorSelection": {
                "residentKey": "required",
                "requireResidentKey": True,
                "userVerification": "required",
            },
            "attestation": "none",
            "timeout": 120000,
        }
    )


@app.route("/api/account/recover/finish", methods=["POST"])
def account_recover_finish():
    """Save the new passkey and spend the link. Makes no sign-in: the player signs in next."""
    data = _json_body()
    cred = data.get("credential") if isinstance(data.get("credential"), dict) else {}
    try:
        challenge = str(data.get("challenge", ""))[:64]
        b64url_decode(cred.get("clientDataJSON"))
        b64url_decode(cred.get("attestationObject"), 8192)
        pending = _take_challenge(challenge, "recover")
        with _account_tx() as q:
            link = q(
                "SELECT account_id, email FROM email_tokens WHERE token_hash = ? AND kind = 'recover' "
                "AND expires_at >= ?",
                pending["name"], time.time(),
            )
            if not link or link[0]["account_id"] != pending["account_id"]:
                raise PasskeyError("That link has expired or was already used. Ask for a new one.")
            passkey_id, key, sign_count = _read_new_passkey(cred, challenge)
            if q("SELECT 1 AS x FROM passkeys WHERE id = ?", passkey_id):
                raise PasskeyError("That passkey is already saved. Tap Sign In instead.")
            account_id = pending["account_id"]
            # Every recovery link for this account is spent, not just this one.
            q("DELETE FROM email_tokens WHERE account_id = ? AND kind = 'recover'", account_id)
            _save_passkey(q, passkey_id, account_id, key, sign_count, time.time())
            account = q("SELECT name, email FROM accounts WHERE id = ?", account_id)
            if account and account[0]["email"]:
                _queue_mail(
                    q, account_id, account[0]["email"], "A new passkey was added to your account",
                    f"Hi {account[0]['name']},\n\n"
                    "A new passkey was just added to your 21 Questions account with an email "
                    "recovery link.\n\nIf this was you, you're all set. If it wasn't, sign in with "
                    "one of your passkeys and remove the new one under Getting back in, then "
                    "tap Sign Out Everywhere Else.\n",
                    per_address_limit=False,
                )
    except PasskeyError as exc:
        return jsonify({"error": str(exc)}), 400
    _mail_soon()
    return jsonify({"ok": True})


@app.route("/api/account/room", methods=["POST"])
def account_set_room():
    """Remember the room this player is in, so another signed-in device can rejoin it."""
    data = _json_body()
    code = _clean_text(data.get("code"), 12).upper()
    token = _clean_text(data.get("token"), 64)
    with _account_tx() as q:
        account = _signed_in_account(q)
        if not account:
            return _not_signed_in()
        until = time.time() + ROOM_TTL_SECONDS if code and token else 0
        q(
            "UPDATE accounts SET room_code = ?, room_token = ?, room_until = ? WHERE id = ?",
            code if until else "", token if until else "", until, account["id"],
        )
    return jsonify({"ok": True})


def _clean_round(value):
    try:
        return max(1, min(int(value), 100000))
    except (TypeError, ValueError):
        return 1


def _clean_saved_game(data):
    items = data.get("items") if isinstance(data.get("items"), list) else []
    clean_items = []
    for item in items[: MAX_QUESTIONS + 9]:
        if not isinstance(item, dict):
            continue
        text = _clean_text(item.get("text"), MAX_QUESTION_LEN)
        if text:
            clean_items.append(
                {
                    "text": text,
                    "my_answer": _clean_text(item.get("my_answer"), MAX_ANSWER_LEN),
                    "partner_answer": _clean_text(item.get("partner_answer"), MAX_ANSWER_LEN),
                    "favorite": bool(item.get("favorite")),
                }
            )
    return {
        "code": _clean_text(data.get("code"), 12).upper(),
        "round": _clean_round(data.get("round")),
        "me": _clean_text(data.get("me"), MAX_NAME_LEN),
        "partner": _clean_text(data.get("partner"), MAX_NAME_LEN),
        "items": clean_items,
    }


@app.route("/api/account/games", methods=["POST"])
def account_save_game():
    request.max_content_length = MAX_SAVED_GAME_BYTES  # A full round is larger than other requests
    game = _clean_saved_game(_json_body())
    if not game["code"] or not game["items"]:
        return jsonify({"error": "Nothing to save yet."}), 400
    with _account_tx() as q:
        account = _signed_in_account(q)
        if not account:
            return _not_signed_in()
        now = time.time()
        summary = {
            "partner": game["partner"],
            "count": len(game["items"]),
            "favorites": sum(1 for item in game["items"] if item["favorite"]),
        }
        game_key = f"{game['code']}:{game['round']}"
        existing = q(
            "SELECT id FROM saved_games WHERE account_id = ? AND game_key = ?", account["id"], game_key
        )
        game_id = existing[0]["id"] if existing else secrets.token_hex(8)
        q("DELETE FROM saved_games WHERE id = ?", game_id)
        q(
            "INSERT INTO saved_games (id, account_id, game_key, summary, data, saved_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            game_id, account["id"], game_key, json.dumps(summary), json.dumps(game), now,
            now + SAVED_GAME_DAYS * 86400,
        )
        extra = q(
            "SELECT id FROM saved_games WHERE account_id = ? ORDER BY saved_at DESC",
            account["id"],
        )[MAX_SAVED_GAMES:]
        for row in extra:
            q("DELETE FROM saved_games WHERE id = ?", row["id"])
        return jsonify({"id": game_id, "account": _account_out(q, account)})


@app.route("/api/account/games/<game_id>", methods=["GET"])
def account_get_game(game_id):
    with _account_tx() as q:
        account = _signed_in_account(q)
        if not account:
            return _not_signed_in()
        rows = q(
            "SELECT data, saved_at FROM saved_games WHERE id = ? AND account_id = ? AND expires_at >= ?",
            _clean_text(game_id, 32), account["id"], time.time(),
        )
        if not rows:
            return jsonify({"error": "That saved game is gone."}), 404
        return jsonify(dict(json.loads(rows[0]["data"]), saved_at=float(rows[0]["saved_at"])))


@app.route("/api/account/games/<game_id>/delete", methods=["POST"])
def account_delete_game(game_id):
    with _account_tx() as q:
        account = _signed_in_account(q)
        if not account:
            return _not_signed_in()
        q(
            "DELETE FROM saved_games WHERE id = ? AND account_id = ?",
            _clean_text(game_id, 32), account["id"],
        )
        return jsonify(_account_out(q, account))


# ---- Frontend (single-file mobile-first PWA) ----
PAGE_SOURCE = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <title>21 Questions — Connect</title>
  <meta name="theme-color" content="#141114" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />
  <meta name="apple-mobile-web-app-title" content="21Q" />
  <meta name="mobile-web-app-capable" content="yes" />
  <meta name="description" content="A private getting-to-know-you game for two. Answer 21 questions, then reveal together." />
  <meta property="og:type" content="website" />
  <meta property="og:site_name" content="21 Questions" />
  <meta property="og:title" content="21 Questions: get to know someone" />
  <meta property="og:description" content="A private game for two. You both answer, then reveal together. Free, no app store needed." />
  <meta property="og:url" content="__PUBLIC_URL__" />
  <meta property="og:image" content="__PUBLIC_URL__og.png" />
  <meta property="og:image:width" content="1200" />
  <meta property="og:image:height" content="630" />
  <meta property="og:image:alt" content="21 Questions: get to know someone, one honest answer at a time." />
  <meta name="twitter:card" content="summary_large_image" />
  <link rel="manifest" href="/manifest.json" />
  <link rel="icon" type="image/svg+xml" href="/icon.svg" />
  <link rel="apple-touch-icon" href="/icon.svg" />
  <style>
    :root {
      --bg: #141114;
      --surface: #1e191e;
      --surface-2: #292229;
      --border: #3d333d;
      --text: #f5efe9;
      --muted: #b5a7b2;
      --accent: #f59e0b;
      --accent-soft: rgba(245, 158, 11, 0.14);
      --rose: #fb7185;
      --rose-soft: rgba(251, 113, 133, 0.14);
      --sage: #34d399;
      --radius: 18px;
    }

    * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }

    html, body {
      margin: 0;
      padding: 0;
      min-height: 100dvh;
      background:
        radial-gradient(circle at top left, rgba(251, 113, 133, 0.08), transparent 45%),
        radial-gradient(circle at top right, rgba(245, 158, 11, 0.09), transparent 45%),
        var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      line-height: 1.45;
    }

    body {
      padding: max(14px, env(safe-area-inset-top)) 16px max(28px, env(safe-area-inset-bottom));
      display: flex;
      justify-content: center;
    }

    .app {
      width: 100%;
      max-width: 500px;
      display: flex;
      flex-direction: column;
      gap: 14px;
    }

    .topbar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 2px 2px 4px;
    }

    .brand {
      display: flex;
      align-items: center;
      gap: 10px;
      font-weight: 800;
      font-size: 1.16rem;
      letter-spacing: -0.02em;
    }

    .brand-badge {
      width: 34px;
      height: 34px;
      border-radius: 10px;
      background: var(--surface-2);
      border: 1px solid rgba(245, 158, 11, 0.42);
      color: var(--accent);
      display: grid;
      place-items: center;
      font-size: 0.92rem;
      font-weight: 800;
    }

    .row { display: flex; gap: 8px; align-items: center; }

    .pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-size: 0.76rem;
      font-weight: 600;
      color: var(--muted);
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 999px;
      padding: 5px 10px;
    }

    .dot { width: 7px; height: 7px; border-radius: 50%; background: var(--sage); }

    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 18px;
      box-shadow: 0 12px 32px rgba(0, 0, 0, 0.3);
    }

    .card h2 { margin: 0 0 6px; font-size: 1.16rem; letter-spacing: -0.01em; }
    .sub { margin: 0 0 14px; color: var(--muted); font-size: 0.9rem; }

    label {
      display: block;
      font-size: 0.82rem;
      font-weight: 600;
      color: var(--muted);
      margin-bottom: 6px;
    }

    input[type="text"], textarea, select {
      width: 100%;
      background: var(--bg);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 13px 14px;
      font-size: 16px; /* Prevents iOS Safari auto-zoom */
      font-family: inherit;
      outline: none;
      margin-bottom: 12px;
      transition: border-color 0.15s ease;
    }

    input[type="text"]:focus, textarea:focus, select:focus {
      border-color: var(--accent);
    }

    textarea { resize: vertical; min-height: 92px; }

    .btn {
      width: 100%;
      min-height: 50px;
      border: none;
      border-radius: 14px;
      font-size: 0.98rem;
      font-weight: 700;
      font-family: inherit;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 7px;
      transition: transform 0.08s ease, opacity 0.15s ease;
    }

    .btn:active { transform: scale(0.98); }
    .btn:disabled { opacity: 0.45; cursor: not-allowed; }

    .btn-primary {
      background: linear-gradient(180deg, #fbbf24 0%, var(--accent) 100%);
      color: #171316;
    }

    .btn-secondary {
      background: var(--surface-2);
      color: var(--text);
      border: 1px solid var(--border);
    }

    .btn-ghost {
      background: transparent;
      color: var(--muted);
      border: 1px dashed var(--border);
    }

    .btn-sm {
      width: auto;
      min-height: 36px;
      padding: 0 12px;
      font-size: 0.84rem;
      border-radius: 10px;
    }

    .tabs {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 6px;
      background: var(--bg);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 4px;
      margin-bottom: 16px;
    }

    .tab {
      border: none;
      background: transparent;
      color: var(--muted);
      font-weight: 700;
      font-size: 0.94rem;
      min-height: 42px;
      border-radius: 10px;
      cursor: pointer;
    }

    .tab.active {
      background: var(--surface-2);
      color: var(--text);
      border: 1px solid var(--border);
    }

    /* Topic Deck selector chips */
    .pack-grid {
      display: grid;
      grid-template-columns: 1fr;
      gap: 8px;
      margin-bottom: 14px;
    }

    .pack-option {
      text-align: left;
      width: 100%;
      background: var(--bg);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 12px 14px;
      color: var(--text);
      cursor: pointer;
      transition: border-color 0.15s ease, background 0.15s ease;
    }

    .pack-option.selected {
      border-color: var(--accent);
      background: var(--accent-soft);
    }

    .pack-title-row {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      font-weight: 700;
      font-size: 0.95rem;
    }

    .pack-count {
      font-size: 0.74rem;
      color: var(--accent);
      font-weight: 700;
      background: rgba(245, 158, 11, 0.15);
      padding: 2px 8px;
      border-radius: 999px;
    }

    .pack-desc {
      font-size: 0.82rem;
      color: var(--muted);
      margin-top: 3px;
    }

    .chip-strip {
      display: flex;
      gap: 6px;
      overflow-x: auto;
      padding-bottom: 4px;
      scrollbar-width: none;
    }
    .chip-strip::-webkit-scrollbar { display: none; }

    .deck-chip {
      flex: 0 0 auto;
      border: 1px solid var(--border);
      background: var(--bg);
      color: var(--muted);
      font-size: 0.8rem;
      font-weight: 700;
      padding: 7px 12px;
      border-radius: 999px;
      cursor: pointer;
      white-space: nowrap;
    }

    .deck-chip.active {
      border-color: var(--accent);
      background: var(--accent-soft);
      color: #fde68a;
    }

    .code-box {
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 1.5rem;
      font-weight: 800;
      letter-spacing: 0.18em;
      color: var(--accent);
      background: var(--bg);
      border: 1px dashed rgba(245, 158, 11, 0.5);
      border-radius: 14px;
      padding: 12px;
      text-align: center;
      margin: 10px 0 12px;
    }

    .progress-wrap {
      background: var(--bg);
      border-radius: 999px;
      height: 9px;
      overflow: hidden;
      border: 1px solid var(--border);
      margin: 8px 0 6px;
    }

    .progress-fill {
      height: 100%;
      background: linear-gradient(90deg, var(--rose) 0%, var(--accent) 100%);
      transition: width 0.25s ease;
    }

    .meta-label {
      font-size: 0.72rem;
      text-transform: uppercase;
      letter-spacing: 0.06em;
      color: var(--muted);
      font-weight: 700;
    }

    .prompt-card {
      background: linear-gradient(160deg, rgba(245, 158, 11, 0.08), rgba(251, 113, 133, 0.06));
      border: 1px solid rgba(245, 158, 11, 0.35);
      border-radius: 16px;
      padding: 16px;
      margin-bottom: 14px;
    }

    .prompt-top {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      margin-bottom: 8px;
    }

    .prompt-text {
      font-size: 1.2rem;
      font-weight: 750;
      line-height: 1.38;
      letter-spacing: -0.01em;
      color: #fffaf3;
      word-break: break-word;
    }

    .fav-btn {
      background: var(--bg);
      border: 1px solid var(--border);
      color: var(--muted);
      border-radius: 999px;
      min-width: 38px;
      height: 38px;
      display: grid;
      place-items: center;
      font-size: 1.05rem;
      cursor: pointer;
    }

    .fav-btn.active {
      border-color: var(--rose);
      background: var(--rose-soft);
      color: var(--rose);
    }

    .reveal-grid {
      display: grid;
      grid-template-columns: 1fr;
      gap: 10px;
      margin-bottom: 14px;
    }

    @media (min-width: 440px) {
      .reveal-grid { grid-template-columns: 1fr 1fr; }
    }

    .answer-box {
      background: var(--bg);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 12px 13px;
    }

    .answer-box.me { border-color: rgba(245, 158, 11, 0.35); }
    .answer-box.partner { border-color: rgba(251, 113, 133, 0.35); }

    .answer-who {
      font-size: 0.74rem;
      font-weight: 800;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      color: var(--muted);
      margin-bottom: 5px;
    }

    .answer-body {
      font-size: 0.96rem;
      white-space: pre-wrap;
      word-break: break-word;
    }

    .reactions { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 10px; }

    .react-btn {
      width: 40px;
      height: 40px;
      padding: 0;
      border: 1px solid transparent;
      border-radius: 999px;
      background: transparent;
      font-size: 1.15rem;
      line-height: 1;
      opacity: 0.6;
      cursor: pointer;
      touch-action: manipulation;
    }

    .react-btn.active {
      opacity: 1;
      border-color: var(--rose);
      background: var(--rose-soft);
    }

    .reaction-note { margin-top: 10px; font-size: 0.82rem; color: var(--muted); }

    .status-strip {
      display: flex;
      gap: 8px;
      margin-bottom: 12px;
      flex-wrap: wrap;
    }

    .status-tag {
      font-size: 0.78rem;
      font-weight: 700;
      padding: 5px 10px;
      border-radius: 999px;
      background: var(--bg);
      border: 1px solid var(--border);
      color: var(--muted);
    }

    .status-tag.done {
      border-color: rgba(52, 211, 153, 0.4);
      background: rgba(52, 211, 153, 0.12);
      color: #6ee7b7;
    }

    .btn-row {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 8px;
    }

    .history-list {
      display: flex;
      flex-direction: column;
      gap: 10px;
    }

    .history-item {
      background: var(--bg);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 12px;
    }

    .history-item.favorited {
      border-color: rgba(251, 113, 133, 0.45);
    }

    .error-box {
      background: rgba(239, 68, 68, 0.14);
      border: 1px solid rgba(239, 68, 68, 0.4);
      color: #fecaca;
      border-radius: 12px;
      padding: 10px 12px;
      font-size: 0.88rem;
    }

    .toast {
      position: fixed;
      left: 50%;
      bottom: max(20px, env(safe-area-inset-bottom));
      transform: translateX(-50%);
      background: #2f262e;
      color: var(--text);
      border: 1px solid var(--border);
      padding: 10px 16px;
      border-radius: 999px;
      font-size: 0.88rem;
      font-weight: 600;
      box-shadow: 0 10px 24px rgba(0, 0, 0, 0.45);
      z-index: 50;
    }

    .hint { font-size: 0.78rem; color: var(--muted); text-align: center; margin: 6px 0 0; }
    .share-overlay {
      position: fixed;
      inset: 0;
      background: rgba(0, 0, 0, 0.6);
      display: flex;
      align-items: flex-end;
      justify-content: center;
      padding: 12px;
      padding-bottom: max(12px, env(safe-area-inset-bottom));
      z-index: 40;
    }
    .share-sheet {
      width: 100%;
      max-width: 520px;
      max-height: 90vh;
      overflow-y: auto;
    }
    .share-grid {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 8px;
      margin-bottom: 10px;
    }
    .share-app {
      display: flex;
      align-items: center;
      justify-content: center;
      min-height: 48px;
      padding: 6px;
      border-radius: 12px;
      border: 1px solid var(--border);
      background: var(--surface-2);
      color: var(--text);
      font: inherit;
      font-size: 0.86rem;
      font-weight: 700;
      text-align: center;
      text-decoration: none;
      cursor: pointer;
    }
    .share-app:active { transform: scale(0.98); }
    .share-app:focus-visible, .share-sheet .btn:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
    .share-app.priority { border-color: var(--accent); background: var(--accent-soft); }

    .hidden { display: none !important; }
    .print-only { display: none; }

    /* Printable recap: ink-friendly, controls removed, questions never split across pages */
    @media print {
      @page { margin: 14mm; }
      :root {
        --bg: #fff; --surface: #fff; --surface-2: #fff; --border: #bbb;
        --text: #111; --muted: #555;
      }
      html, body { background: #fff; min-height: 0; padding: 0; }
      body, .app, #roomView { display: block !important; max-width: none; }
      #homeView.hidden, #roomView.hidden { display: none !important; }
      .topbar, .toast, .error-box, .no-print, .btn, .fav-btn { display: none !important; }
      .print-only { display: block; }
      .card { border: 0; box-shadow: none; padding: 0; }
      .history-list { display: block; }
      .history-item { break-inside: avoid; margin-bottom: 10px; }
      .reveal-grid { grid-template-columns: 1fr 1fr; }
      .react-btn { display: none; }
      .react-btn.active { display: block; border: 0; background: none; width: auto; height: auto; }
    }
  </style>
</head>
<body>
  <main class="app">
    <header class="topbar">
      <div class="brand">
        <span class="brand-badge">21</span>
        <span>21 Questions</span>
      </div>
      <div class="row">
        <span id="livePill" class="pill hidden"><span class="dot"></span>Live</span>
        <button id="leaveBtn" class="btn btn-secondary btn-sm hidden" type="button">Leave</button>
      </div>
    </header>

    <div id="errorBox" class="error-box hidden" role="alert"></div>

    <!-- HOME / CREATE OR JOIN -->
    <section id="homeView" class="card">
      <div class="tabs">
        <button id="tabCreate" class="tab active" type="button">Start Room</button>
        <button id="tabJoin" class="tab" type="button">Join Room</button>
      </div>

      <form id="createForm">
        <h2>Get to know each other</h2>
        <p class="sub">Pick a topic deck and invite one person. You both answer privately and reveal together.</p>
        <label for="createName">Your name</label>
        <input id="createName" type="text" maxlength="24" placeholder="e.g. Alex" autocomplete="nickname" />
        <label>Starting topic pack</label>
        <div id="homePackGrid" class="pack-grid"></div>
        <div style="margin-top:8px;">
          <label for="guidedPacing"><input id="guidedPacing" type="checkbox" /> Guided pacing: warm-up, then values, then deep</label>
        </div>
        <button class="btn btn-primary" type="submit">Create Private Room</button>
      </form>

      <form id="joinForm" class="hidden">
        <h2>Join a room</h2>
        <p class="sub">Enter the 6-character code your match or friend shared.</p>
        <label for="joinCode">Room code</label>
        <input id="joinCode" type="text" maxlength="10" placeholder="K7M9PQ" autocapitalize="characters" autocomplete="off" />
        <label for="joinName">Your name</label>
        <input id="joinName" type="text" maxlength="24" placeholder="e.g. Sam" autocomplete="nickname" />
        <button class="btn btn-primary" type="submit">Join Room</button>
      </form>

      <button id="homeShareBtn" class="btn btn-ghost" style="margin-top:12px;" type="button">Tell a Friend About the Game</button>
      <p class="hint">Tip: Open Share → Add to Home Screen to install on iPhone or Android.</p>
    </section>

    <!-- RECOVERY LINK: make a new passkey -->
    <section id="recoverView" class="card hidden">
      <h2>Make a new passkey</h2>
      <p class="sub">This link lets you make a new passkey for your account on this device. Your device will ask for Face ID, a fingerprint or its PIN. Then you sign in with the new passkey.</p>
      <div class="btn-row">
        <button id="recoverMakeBtn" class="btn btn-primary" type="button">Make My New Passkey</button>
        <button id="recoverCancelBtn" class="btn btn-ghost" type="button">Not Now</button>
      </div>
    </section>

    <!-- OPTIONAL ACCOUNT (passkeys) -->
    <section id="accountView" class="card hidden">
      <div id="accountSignedOut">
        <h2>Your account (optional)</h2>
        <p class="sub">Sign in with a passkey: Face ID, a fingerprint or your phone's PIN, with no password. Your name fills in, finished rounds are kept for 30 days, and you can pick up a game on another device.</p>
        <div class="btn-row">
          <button id="signInBtn" class="btn btn-secondary" type="button">Sign In</button>
          <button id="showCreateAccountBtn" class="btn btn-secondary" type="button">Create Account</button>
        </div>
        <form id="createAccountForm" class="hidden" style="margin-top:12px;">
          <label for="accountName">Your name</label>
          <input id="accountName" type="text" maxlength="24" placeholder="e.g. Alex" autocomplete="nickname" />
          <button class="btn btn-primary" type="submit">Make My Passkey</button>
        </form>
        <button id="showRecoverBtn" class="btn btn-ghost btn-sm hidden" style="margin-top:10px;" type="button">Lost your passkey?</button>
        <form id="recoverForm" class="hidden" style="margin-top:12px;">
          <label for="recoverEmail">The recovery email on your account</label>
          <input id="recoverEmail" type="email" maxlength="254" placeholder="you@example.com" autocomplete="email" />
          <button class="btn btn-primary" type="submit">Email Me a Link</button>
          <p class="hint">The link lets you make a new passkey. It works once, for 15 minutes. Only an email you confirmed on your account gets one.</p>
        </form>
      </div>
      <div id="accountSignedIn" class="hidden">
        <div class="row" style="justify-content:space-between;">
          <h2 style="margin:0;">Hi, <span id="accountNameLabel"></span></h2>
          <button id="signOutBtn" class="btn btn-ghost btn-sm" type="button">Sign Out</button>
        </div>
        <p class="sub" id="savedGamesNote" style="margin-top:8px;"></p>
        <div id="savedGamesList" class="history-list"></div>

        <h3 style="margin:18px 0 4px;">Getting back in</h3>
        <p class="sub" id="passkeysNote" style="margin-top:0;"></p>
        <div id="passkeysList" class="history-list"></div>
        <button id="addPasskeyBtn" class="btn btn-secondary" style="margin-top:8px;" type="button">Add a Passkey</button>
        <p class="hint">To add one on a computer or another phone, sign in there first (your browser can use this phone's passkey with a QR code), then tap Add a Passkey there. A security key works too.</p>
        <div id="emailRecoveryBox" class="hidden" style="margin-top:12px;">
          <p class="sub" id="emailStatus" style="margin:0 0 6px;"></p>
          <form id="emailForm">
            <label for="recoveryEmail">Recovery email</label>
            <input id="recoveryEmail" type="email" maxlength="254" placeholder="you@example.com" autocomplete="email" />
            <button id="emailSaveBtn" class="btn btn-secondary" type="submit">Save Email</button>
          </form>
          <button id="emailRemoveBtn" class="btn btn-ghost btn-sm hidden" style="margin-top:8px;" type="button">Remove Email</button>
          <p class="hint">Used only to send you a link for making a new passkey if you lose them all. The link never signs you in by itself. Emails go out through our email service, Resend.</p>
        </div>

        <h3 style="margin:18px 0 4px;">Signed-in devices</h3>
        <div id="sessionsList" class="history-list"></div>
        <button id="signOutOthersBtn" class="btn btn-ghost" style="margin-top:8px;" type="button">Sign Out Everywhere Else</button>
        <button id="deleteAccountBtn" class="btn btn-ghost" style="margin-top:12px;" type="button">Delete My Account</button>
      </div>
    </section>

    <!-- A SAVED ROUND -->
    <section id="savedGameView" class="card hidden">
      <div class="row" style="justify-content:space-between;margin-bottom:6px;">
        <h2 style="margin:0;" id="savedGameTitle">Saved round</h2>
        <button id="savedGameBackBtn" class="btn btn-ghost btn-sm" type="button">Back</button>
      </div>
      <p class="sub" id="savedGameSub"></p>
      <div id="savedGameList" class="history-list"></div>
    </section>

    <!-- ACTIVE ROOM -->
    <section id="roomView" class="hidden" style="display:flex;flex-direction:column;gap:14px;">
      <!-- Header & Progress -->
      <div class="card no-print">
        <div class="row" style="justify-content:space-between;margin-bottom:8px;">
          <div>
            <span class="meta-label">Room <span id="roomCodeLabel"></span> · Round <span id="roundLabel">1</span></span>
            <div style="font-weight:800;font-size:1.02rem;" id="pairNamesLabel">Waiting for Player 2…</div>
          </div>
          <button id="shareBtn" class="btn btn-secondary btn-sm" type="button">Share</button>
        </div>

        <div style="display:flex;justify-content:space-between;align-items:center;font-size:0.84rem;">
          <strong id="progressLabel">Question 0 of 21</strong>
          <span style="color:var(--muted);" id="favCountLabel">0 favorites</span>
        </div>
        <div class="progress-wrap"><div id="progressFill" class="progress-fill" style="width:0%"></div></div>

        <div class="meta-label" style="margin:10px 0 6px;">Topic deck (switch anytime)</div>
        <div id="roomPackChips" class="chip-strip"></div>
        <div id="packAttribution" style="font-size:0.74rem;color:var(--muted);margin-top:6px;"></div>
      </div>

      <!-- WAITING FOR PLAYER 2 -->
      <div id="waitingCard" class="card no-print hidden">
        <h2>Invite your match or friend</h2>
        <p class="sub">Share this code or tap Share above. The first question drops as soon as they join.</p>
        <div class="code-box" id="waitingCodeBox">------</div>
        <div class="btn-row">
          <button id="inviteBtn" class="btn btn-primary" type="button">Send Invite</button>
          <button id="copyCodeBtn" class="btn btn-secondary" type="button">Copy Invite Link</button>
        </div>
      </div>

      <!-- ACTIVE QUESTION CARD -->
      <div id="playCard" class="card no-print hidden">
        <div class="prompt-card">
          <div class="prompt-top">
            <span class="meta-label" id="promptMeta">Question #1 · Icebreakers</span>
            <button id="favCurrentBtn" class="fav-btn" type="button" aria-label="Favorite question">♡</button>
          </div>
          <div class="prompt-text" id="promptText"></div>
        </div>

        <div class="status-strip">
          <span id="myStatusTag" class="status-tag">You: writing…</span>
          <span id="partnerStatusTag" class="status-tag">Partner: writing…</span>
        </div>

        <!-- Answer Form (hidden after reveal) -->
        <form id="answerForm">
          <label for="answerInput">Your private answer (hidden until you both submit)</label>
          <textarea id="answerInput" maxlength="500" placeholder="Be honest, playful, or brief…"></textarea>
          <button id="submitAnswerBtn" class="btn btn-primary" type="submit">Lock In My Answer</button>
        </form>

        <!-- Waiting After Submitting -->
        <div id="lockedBox" class="hidden" style="margin-bottom:12px;">
          <div class="answer-box me" style="margin-bottom:10px;">
            <div class="answer-who">Your locked answer</div>
            <div class="answer-body" id="lockedMyAnswer"></div>
          </div>
          <p class="sub" id="lockedWaitMsg" style="margin:0;">Waiting for your partner to lock in their answer…</p>
        </div>

        <!-- Revealed Both Answers -->
        <div id="revealedBox" class="hidden">
          <div class="reveal-grid">
            <div class="answer-box me">
              <div class="answer-who" id="revealMeName">You</div>
              <div class="answer-body" id="revealMeAnswer"></div>
              <div id="revealMeReaction"></div>
            </div>
            <div class="answer-box partner">
              <div class="answer-who" id="revealPartnerName">Partner</div>
              <div class="answer-body" id="revealPartnerAnswer"></div>
              <div id="revealPartnerReactions"></div>
            </div>
          </div>
          <div class="btn-row">
            <button id="nextBtn" class="btn btn-primary" type="button">Draw Next Question</button>
            <button id="shuffleNextBtn" class="btn btn-secondary" type="button">Shuffle Next</button>
          </div>
        </div>

        <!-- Deck Controls -->
        <div id="deckControls" class="btn-row" style="margin-top:10px;">
          <button id="skipBtn" class="btn btn-ghost btn-sm" style="width:100%;min-height:42px;" type="button">Skip / Reroll</button>
          <button id="toggleCustomBtn" class="btn btn-ghost btn-sm" style="width:100%;min-height:42px;" type="button">Ask Custom</button>
        </div>

        <!-- Custom Question Drawer -->
        <form id="customForm" class="hidden" style="margin-top:12px;border-top:1px solid var(--border);padding-top:12px;">
          <label for="customInput">Write your own question for both of you</label>
          <input id="customInput" type="text" maxlength="220" placeholder="e.g. What's a tiny ritual you want to keep forever?" />
          <div class="btn-row">
            <button class="btn btn-primary btn-sm" style="width:100%;min-height:44px;" type="submit">Put on Table</button>
            <button id="cancelCustomBtn" class="btn btn-secondary btn-sm" style="width:100%;min-height:44px;" type="button">Cancel</button>
          </div>
        </form>

        <div style="margin-top:12px;text-align:center;">
          <button id="endEarlyBtn" class="btn btn-ghost btn-sm hidden" type="button">End Early &amp; View Recap</button>
        </div>
      </div>

      <!-- RECAP VIEW -->
      <div id="recapCard" class="card hidden">
        <h2 style="font-size:1.35rem;">Round Recap</h2>
        <p class="sub" id="recapSub"></p>
        <p class="sub no-print" id="recapSaveNote"></p>
        <p class="sub print-only" id="printMeta"></p>
        <div class="btn-row no-print" style="margin-bottom:8px;">
          <button id="restartBtn" class="btn btn-primary" type="button">Play Again</button>
          <button id="favFilterBtn" class="btn btn-secondary" type="button">Favorites Only</button>
        </div>
        <div class="btn-row no-print" style="margin-bottom:14px;">
          <button id="recapShareBtn" class="btn btn-secondary" type="button">Share the Game</button>
          <button id="printBtn" class="btn btn-ghost" type="button">Print / Save as PDF</button>
        </div>
        <div id="recapList" class="history-list"></div>
      </div>

      <!-- RECENT REVEALED HISTORY (during active play) -->
      <div id="historyCard" class="card hidden">
        <div class="row" style="justify-content:space-between;margin-bottom:10px;">
          <h2 style="margin:0;font-size:1rem;">Answered Together</h2>
          <span style="font-size:0.78rem;color:var(--muted);" id="historyCount">0</span>
        </div>
        <div id="historyList" class="history-list"></div>
      </div>
    </section>
  </main>

  <!-- SHARE PANEL -->
  <div id="sharePanel" class="share-overlay no-print hidden">
    <div class="card share-sheet" role="dialog" aria-modal="true" aria-labelledby="shareTitle">
      <div class="row" style="justify-content:space-between;margin-bottom:6px;">
        <h2 id="shareTitle" style="margin:0;">Share</h2>
        <button id="shareCloseBtn" class="btn btn-ghost btn-sm" type="button">Close</button>
      </div>
      <p class="sub" id="shareNote"></p>
      <div id="shareGrid" class="share-grid"></div>
      <div class="btn-row">
        <button id="shareCopyBtn" class="btn btn-secondary" type="button">Copy Link</button>
        <button id="shareMoreBtn" class="btn btn-secondary" type="button">More Apps</button>
      </div>
      <button id="storyBtn" class="btn btn-ghost" style="margin-top:8px;" type="button">Story Picture for Instagram or Snapchat</button>
    </div>
  </div>

  <div id="toast" class="toast hidden"></div>

  <script>
    (() => {
      const POLL_MS = 1800;
      const REACTIONS = __REACTIONS_JSON__;
      const STORAGE_KEY = "q21_connect_v2";
      const $ = (id) => document.getElementById(id);

      let packs = [];
      let selectedHomePack = "icebreakers";
      let session = null; // { code, token }
      let pollTimer = null;
      let latestState = null;
      let lastRenderedQuestionId = null;
      let showFavsOnly = false;

      function escapeHtml(str) {
        return String(str ?? "")
          .replace(/&/g, "&amp;")
          .replace(/</g, "&lt;")
          .replace(/>/g, "&gt;")
          .replace(/"/g, "&quot;")
          .replace(/'/g, "&#39;");
      }

      let toastTimer = null;
      function showToast(msg) {
        const el = $("toast");
        el.textContent = msg;
        el.classList.remove("hidden");
        clearTimeout(toastTimer);
        toastTimer = setTimeout(() => el.classList.add("hidden"), 2200);
      }

      function showError(msg) {
        const el = $("errorBox");
        if (!msg) {
          el.classList.add("hidden");
          el.textContent = "";
          return;
        }
        el.textContent = msg;
        el.classList.remove("hidden");
      }

      function saveSession(code, token) {
        session = { code, token };
        try { localStorage.setItem(STORAGE_KEY, JSON.stringify(session)); } catch (_) {}
        rememberRoom(code, token);
      }
      function clearSession() {
        session = null;
        try { localStorage.removeItem(STORAGE_KEY); } catch (_) {}
        rememberRoom(null);
      }
      function loadSession() {
        try {
          const raw = localStorage.getItem(STORAGE_KEY);
          if (raw) return JSON.parse(raw);
        } catch (_) {}
        return null;
      }

      async function api(path, options = {}) {
        const headers = Object.assign({ "Content-Type": "application/json" }, options.headers || {});
        if (session && session.token) headers["X-Player-Token"] = session.token;
        const res = await fetch(path, Object.assign({}, options, { headers }));
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          const err = new Error(data.error || "Something went wrong.");
          err.status = res.status;
          throw err;
        }
        return data;
      }

      function inviteUrl(code) {
        return `${window.location.origin}/?room=${encodeURIComponent(code)}`;
      }

      function renderHomePacks() {
        const grid = $("homePackGrid");
        grid.innerHTML = packs.map((p) => `
          <button type="button" class="pack-option ${p.id === selectedHomePack ? "selected" : ""}" data-pack="${escapeHtml(p.id)}">
            <div class="pack-title-row">
              <span>${escapeHtml(p.name)}</span>
              <span class="pack-count">${p.count} Qs</span>
            </div>
            <div class="pack-desc">${escapeHtml(p.tagline)}</div>
          </button>
        `).join("");

        grid.querySelectorAll("[data-pack]").forEach((btn) => {
          btn.addEventListener("click", () => {
            selectedHomePack = btn.dataset.pack;
            renderHomePacks();
          });
        });
      }

      // Your reaction goes on your partner's answer; theirs appears under yours.
      function reactionPicker(item) {
        return `<div class="reactions" role="group" aria-label="React to this answer">${REACTIONS.map((r) => {
          const on = item.my_reaction === r.emoji;
          return `<button type="button" class="react-btn ${on ? "active" : ""}" data-react="${escapeHtml(item.id)}" data-emoji="${on ? "" : escapeHtml(r.emoji)}" aria-label="${escapeHtml(r.label)}" aria-pressed="${on}">${escapeHtml(r.emoji)}</button>`;
        }).join("")}</div>`;
      }

      function reactionNote(item, players) {
        return item.partner_reaction
          ? `<div class="reaction-note">${escapeHtml(players.partner || "Partner")} reacted ${escapeHtml(item.partner_reaction)}</div>`
          : "";
      }

      function bindReactionButtons(container) {
        container.querySelectorAll("[data-react]").forEach((btn) => {
          btn.addEventListener("click", async () => {
            try {
              const state = await api(`/api/rooms/${encodeURIComponent(session.code)}/react`, {
                method: "POST",
                body: JSON.stringify({ id: btn.dataset.react, emoji: btn.dataset.emoji }),
              });
              renderState(state);
            } catch (err) {
              showError(err.message);
            }
          });
        });
      }

      function renderHistoryItem(item, players) {
        return `
          <div class="history-item ${item.favorite ? "favorited" : ""}">
            <div class="prompt-top" style="margin-bottom:6px;">
              <span class="meta-label">Q${item.num} · ${escapeHtml(item.pack_name)}</span>
              <button class="fav-btn" style="min-width:32px;height:32px;font-size:0.95rem;" type="button" data-fav="${escapeHtml(item.id)}" aria-label="Toggle favorite">${item.favorite ? "♥" : "♡"}</button>
            </div>
            <div style="font-weight:700;font-size:0.98rem;margin-bottom:8px;">${escapeHtml(item.text)}</div>
            <div class="reveal-grid" style="margin-bottom:0;">
              <div class="answer-box me">
                <div class="answer-who">${escapeHtml(players.me || "You")}</div>
                <div class="answer-body">${escapeHtml(item.my_answer || "—")}</div>
                ${reactionNote(item, players)}
              </div>
              <div class="answer-box partner">
                <div class="answer-who">${escapeHtml(players.partner || "Partner")}</div>
                <div class="answer-body">${escapeHtml(item.partner_answer || "—")}</div>
                ${reactionPicker(item)}
              </div>
            </div>
          </div>
        `;
      }

      function bindFavButtons(container) {
        container.querySelectorAll("[data-fav]").forEach((btn) => {
          btn.addEventListener("click", async () => {
            try {
              const state = await api(`/api/rooms/${encodeURIComponent(session.code)}/favorite`, {
                method: "POST",
                body: JSON.stringify({ id: btn.dataset.fav }),
              });
              renderState(state);
            } catch (err) {
              showError(err.message);
            }
          });
        });
      }

      function setTab(mode) {
        const isCreate = mode === "create";
        $("tabCreate").classList.toggle("active", isCreate);
        $("tabJoin").classList.toggle("active", !isCreate);
        $("createForm").classList.toggle("hidden", !isCreate);
        $("joinForm").classList.toggle("hidden", isCreate);
        showError("");
      }

      function renderHome() {
        $("homeView").classList.remove("hidden");
        $("savedGameView").classList.add("hidden");
        renderAccount();
        $("roomView").classList.add("hidden");
        $("livePill").classList.add("hidden");
        $("leaveBtn").classList.add("hidden");
      }

      function renderState(s) {
        latestState = s;
        showError("");
        $("homeView").classList.add("hidden");
        $("accountView").classList.add("hidden");
        $("savedGameView").classList.add("hidden");
        $("roomView").classList.remove("hidden");
        $("livePill").classList.remove("hidden");
        $("leaveBtn").classList.remove("hidden");

        $("roomCodeLabel").textContent = s.code;
        $("roundLabel").textContent = s.round;
        $("pairNamesLabel").textContent = s.players.partner
          ? `${s.players.me} & ${s.players.partner}`
          : `${s.players.me} (waiting for partner…)`;

        const currentDone = s.current && s.current.revealed ? 1 : 0;
        const shownNum = s.status === "recap"
          ? s.answered_count
          : Math.min(s.max_questions, s.answered_count + (s.current ? 1 : 0));
        $("progressLabel").textContent = s.status === "recap"
          ? `${s.answered_count} of ${s.max_questions} answered`
          : `Question ${shownNum} of ${s.max_questions}`;
        $("favCountLabel").textContent = `${s.favorites_count} ${s.favorites_count === 1 ? "favorite" : "favorites"}`;
        $("progressFill").style.width = `${Math.min(100, ((s.answered_count + currentDone) / s.max_questions) * 100)}%`;

        // Room pack switcher chips
        const chips = $("roomPackChips");
        chips.innerHTML = packs.map((p) => `
          <button type="button" class="deck-chip ${p.id === s.pack_id ? "active" : ""}" data-rpack="${escapeHtml(p.id)}">${escapeHtml(p.short)}</button>
        `).join("");
        chips.querySelectorAll("[data-rpack]").forEach((btn) => {
          btn.addEventListener("click", async () => {
            try {
              const state = await api(`/api/rooms/${encodeURIComponent(session.code)}/pack`, {
                method: "POST",
                body: JSON.stringify({ pack_id: btn.dataset.rpack, draw_now: true }),
              });
              showToast("Topic deck updated");
              renderState(state);
            } catch (err) {
              showError(err.message);
            }
          });
        });
        const activePack = packs.find((p) => p.id === s.pack_id);
        $("packAttribution").textContent = activePack ? activePack.attribution : "";

        $("waitingCard").classList.add("hidden");
        $("playCard").classList.add("hidden");
        $("recapCard").classList.add("hidden");
        $("historyCard").classList.add("hidden");

        if (s.status === "waiting") {
          $("waitingCard").classList.remove("hidden");
          $("waitingCodeBox").textContent = s.code;
          return;
        }

        if (s.status === "recap") {
          $("recapCard").classList.remove("hidden");
          $("recapSaveNote").textContent = recapSaveNote();
          saveFinishedRound(s);
          $("recapSub").textContent = `You answered ${s.answered_count} ${s.answered_count === 1 ? "question" : "questions"} together (${s.favorites_count} favorited).`;
          $("printMeta").textContent = `${s.players.me} & ${s.players.partner || "Partner"} · Round ${s.round} · ${new Date().toLocaleDateString()}`;
          $("favFilterBtn").textContent = showFavsOnly ? "Show All" : "Favorites Only";
          const items = showFavsOnly ? s.history.filter((h) => h.favorite) : s.history;
          const recapList = $("recapList");
          if (!items.length) {
            recapList.innerHTML = `<p class="sub" style="margin:0;">${showFavsOnly ? "No favorites starred in this round." : "No questions answered yet."}</p>`;
          } else {
            recapList.innerHTML = items.map((h) => renderHistoryItem(h, s.players)).join("");
            bindFavButtons(recapList);
            bindReactionButtons(recapList);
          }
          return;
        }

        // Playing state
        $("playCard").classList.remove("hidden");
        const c = s.current;
        if (c) {
          if (c.id !== lastRenderedQuestionId) {
            $("answerInput").value = "";
            lastRenderedQuestionId = c.id;
          }
          $("promptMeta").textContent = `Question #${c.num} · ${c.pack_name}`;
          $("promptText").textContent = c.text;
          $("favCurrentBtn").textContent = c.favorite ? "♥" : "♡";
          $("favCurrentBtn").classList.toggle("active", Boolean(c.favorite));

          const myDone = c.my_answer !== null;
          const pDone = c.partner_submitted;
          const myTag = $("myStatusTag");
          const pTag = $("partnerStatusTag");
          myTag.textContent = myDone ? "You: locked in ✓" : "You: writing…";
          myTag.classList.toggle("done", myDone);
          pTag.textContent = pDone ? `${s.players.partner || "Partner"}: locked in ✓` : `${s.players.partner || "Partner"}: writing…`;
          pTag.classList.toggle("done", pDone);

          $("answerForm").classList.toggle("hidden", myDone || c.revealed);
          $("lockedBox").classList.toggle("hidden", !myDone || c.revealed);
          $("revealedBox").classList.toggle("hidden", !c.revealed);
          $("deckControls").classList.toggle("hidden", c.revealed);

          if (myDone && !c.revealed) {
            $("lockedMyAnswer").textContent = c.my_answer;
            $("lockedWaitMsg").textContent = `Waiting for ${s.players.partner || "your partner"} to lock in their answer…`;
          }
          if (c.revealed) {
            $("revealMeName").textContent = s.players.me;
            $("revealMeAnswer").textContent = c.my_answer || "";
            $("revealPartnerName").textContent = s.players.partner || "Partner";
            $("revealPartnerAnswer").textContent = c.partner_answer || "";
            $("revealMeReaction").innerHTML = reactionNote(c, s.players);
            $("revealPartnerReactions").innerHTML = reactionPicker(c);
            bindReactionButtons($("revealPartnerReactions"));
            const isLast = s.answered_count + 1 >= s.max_questions;
            $("nextBtn").textContent = isLast ? "Finish & View Recap" : "Draw Next Question";
          }
        }

        $("endEarlyBtn").classList.toggle("hidden", s.answered_count === 0 && !(c && c.revealed));

        if (s.history.length > 0) {
          $("historyCard").classList.remove("hidden");
          $("historyCount").textContent = `${s.history.length} saved`;
          const list = $("historyList");
          list.innerHTML = s.history.slice().reverse().map((h) => renderHistoryItem(h, s.players)).join("");
          bindFavButtons(list);
          bindReactionButtons(list);
        }
      }

      function stopPolling() {
        if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
      }

      async function pollOnce() {
        if (!session) return;
        try {
          const state = await api(`/api/rooms/${encodeURIComponent(session.code)}/state`);
          if (!session || state.code !== session.code) return; // Left while this was in flight
          // Skip unchanged (or stale) polls so buttons aren't rebuilt under a finger mid-tap
          if (latestState && latestState.code === state.code && state.updated_at <= latestState.updated_at) return;
          renderState(state);
        } catch (err) {
          if (err.status === 403 || err.status === 404) {
            stopPolling();
            clearSession();
            renderHome();
            showError("That room has expired. Start a new one!");
          }
        }
      }

      function startPolling() {
        stopPolling();
        pollOnce();
        pollTimer = setInterval(pollOnce, POLL_MS);
      }

      // Bindings
      $("tabCreate").addEventListener("click", () => setTab("create"));
      $("tabJoin").addEventListener("click", () => setTab("join"));

      $("createForm").addEventListener("submit", async (e) => {
        e.preventDefault();
        showError("");
        try {
          const res = await api("/api/rooms", {
            method: "POST",
            body: JSON.stringify({
              name: $("createName").value.trim(),
              pack_id: selectedHomePack,
              pacing: $("guidedPacing") && $("guidedPacing").checked ? "guided" : "shuffle",
            }),
          });
          saveSession(res.state.code, res.token);
          renderState(res.state);
          startPolling();
        } catch (err) {
          showError(err.message);
        }
      });

      $("joinForm").addEventListener("submit", async (e) => {
        e.preventDefault();
        showError("");
        const code = $("joinCode").value.trim().toUpperCase();
        if (!code) { showError("Enter a room code first."); return; }
        try {
          const res = await api(`/api/rooms/${encodeURIComponent(code)}/join`, {
            method: "POST",
            body: JSON.stringify({ name: $("joinName").value.trim() }),
          });
          saveSession(res.state.code, res.token);
          renderState(res.state);
          startPolling();
        } catch (err) {
          showError(err.message);
        }
      });

      $("answerForm").addEventListener("submit", async (e) => {
        e.preventDefault();
        showError("");
        const answer = $("answerInput").value.trim();
        if (!answer) { showError("Type your answer first."); return; }
        try {
          const state = await api(`/api/rooms/${encodeURIComponent(session.code)}/answer`, {
            method: "POST",
            body: JSON.stringify({ answer }),
          });
          renderState(state);
        } catch (err) {
          showError(err.message);
        }
      });

      $("favCurrentBtn").addEventListener("click", async () => {
        if (!latestState || !latestState.current) return;
        try {
          const state = await api(`/api/rooms/${encodeURIComponent(session.code)}/favorite`, {
            method: "POST",
            body: JSON.stringify({ id: latestState.current.id }),
          });
          renderState(state);
        } catch (err) {
          showError(err.message);
        }
      });

      $("nextBtn").addEventListener("click", async () => {
        try {
          const state = await api(`/api/rooms/${encodeURIComponent(session.code)}/draw`, {
            method: "POST",
            body: JSON.stringify({ shuffle: false }),
          });
          renderState(state);
        } catch (err) {
          showError(err.message);
        }
      });

      $("shuffleNextBtn").addEventListener("click", async () => {
        try {
          const state = await api(`/api/rooms/${encodeURIComponent(session.code)}/draw`, {
            method: "POST",
            body: JSON.stringify({ shuffle: true }),
          });
          renderState(state);
        } catch (err) {
          showError(err.message);
        }
      });

      $("skipBtn").addEventListener("click", async () => {
        try {
          const state = await api(`/api/rooms/${encodeURIComponent(session.code)}/draw`, {
            method: "POST",
            body: JSON.stringify({ shuffle: true, skip: true }),
          });
          showToast("New prompt drawn");
          renderState(state);
        } catch (err) {
          showError(err.message);
        }
      });

      $("toggleCustomBtn").addEventListener("click", () => {
        $("customForm").classList.toggle("hidden");
        if (!$("customForm").classList.contains("hidden")) $("customInput").focus();
      });
      $("cancelCustomBtn").addEventListener("click", () => $("customForm").classList.add("hidden"));

      $("customForm").addEventListener("submit", async (e) => {
        e.preventDefault();
        const text = $("customInput").value.trim();
        if (!text) return;
        try {
          const state = await api(`/api/rooms/${encodeURIComponent(session.code)}/custom`, {
            method: "POST",
            body: JSON.stringify({ text }),
          });
          $("customInput").value = "";
          $("customForm").classList.add("hidden");
          renderState(state);
        } catch (err) {
          showError(err.message);
        }
      });

      $("endEarlyBtn").addEventListener("click", async () => {
        try {
          const state = await api(`/api/rooms/${encodeURIComponent(session.code)}/recap`, {
            method: "POST",
            body: JSON.stringify({}),
          });
          showFavsOnly = false;
          renderState(state);
        } catch (err) {
          showError(err.message);
        }
      });

      $("restartBtn").addEventListener("click", async () => {
        try {
          const state = await api(`/api/rooms/${encodeURIComponent(session.code)}/restart`, {
            method: "POST",
            body: JSON.stringify({ pack_id: latestState ? latestState.pack_id : "icebreakers" }),
          });
          showFavsOnly = false;
          lastRenderedQuestionId = null;
          renderState(state);
        } catch (err) {
          showError(err.message);
        }
      });

      $("favFilterBtn").addEventListener("click", () => {
        showFavsOnly = !showFavsOnly;
        if (latestState) renderState(latestState);
      });

      $("printBtn").addEventListener("click", () => window.print());

      // ---- Optional passkey sign-in ----
      const ACCOUNT_KEY = "q21_account_v1";
      const passkeysSupported = !!(window.PublicKeyCredential && navigator.credentials
        && navigator.credentials.create && navigator.credentials.get);
      let account = null; // { name, games, room, saved_game_days }
      let accountToken = null;
      const savedRounds = new Set();

      function fromB64u(text) {
        const b64 = String(text).replace(/-/g, "+").replace(/_/g, "/");
        const bin = atob(b64 + "=".repeat((4 - (b64.length % 4)) % 4));
        return Uint8Array.from(bin, (ch) => ch.charCodeAt(0)).buffer;
      }

      function toB64u(buffer) {
        let bin = "";
        new Uint8Array(buffer).forEach((byte) => { bin += String.fromCharCode(byte); });
        return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
      }

      async function accountApi(path, options = {}) {
        const headers = Object.assign({ "Content-Type": "application/json" }, options.headers || {});
        if (accountToken) headers["X-Account-Token"] = accountToken;
        const res = await fetch(path, Object.assign({}, options, { headers }));
        const data = await res.json().catch(() => ({}));
        if (res.status === 401 && accountToken) {
          forgetAccount(); // The sign-in expired or was removed
        }
        if (!res.ok) {
          const err = new Error(data.error || "Something went wrong.");
          err.status = res.status;
          throw err;
        }
        return data;
      }

      function forgetAccount() {
        account = null;
        accountToken = null;
        try { localStorage.removeItem(ACCOUNT_KEY); } catch (_) {}
        renderAccount();
      }

      function useAccount(token, info) {
        accountToken = token || accountToken;
        account = info;
        try { localStorage.setItem(ACCOUNT_KEY, accountToken); } catch (_) {}
        renderAccount();
        // Remember the room this device is in, so another signed-in device can rejoin it.
        if (session) rememberRoom(session.code, session.token);
      }

      function rememberRoom(code, token) {
        if (!accountToken) return;
        accountApi("/api/account/room", {
          method: "POST",
          body: JSON.stringify(code ? { code, token } : {}),
        }).catch(() => {});
      }

      function passkeyErrorMessage(err) {
        if (err && (err.name === "NotAllowedError" || err.name === "AbortError")) {
          return "The passkey step was canceled or timed out. Try again when you're ready.";
        }
        if (err && err.name === "InvalidStateError") {
          return "This device already has a passkey for 21 Questions. Tap Sign In instead.";
        }
        return (err && err.status && err.message) || "Your device couldn't use a passkey here.";
      }

      async function createAccount(name) {
        const opts = await accountApi("/api/account/register/options", {
          method: "POST",
          body: JSON.stringify({ name }),
        });
        const publicKey = Object.assign({}, opts, {
          challenge: fromB64u(opts.challenge),
          user: Object.assign({}, opts.user, { id: fromB64u(opts.user.id) }),
        });
        const cred = await navigator.credentials.create({ publicKey });
        const res = await accountApi("/api/account/register", {
          method: "POST",
          body: JSON.stringify({
            challenge: opts.challenge,
            credential: {
              id: toB64u(cred.rawId),
              clientDataJSON: toB64u(cred.response.clientDataJSON),
              attestationObject: toB64u(cred.response.attestationObject),
            },
          }),
        });
        useAccount(res.token, res.account);
        showToast(`Signed in as ${res.account.name}`);
      }

      async function signIn() {
        const opts = await accountApi("/api/account/login/options", { method: "POST", body: "{}" });
        const cred = await navigator.credentials.get({
          publicKey: Object.assign({}, opts, { challenge: fromB64u(opts.challenge) }),
        });
        const r = cred.response;
        const res = await accountApi("/api/account/login", {
          method: "POST",
          body: JSON.stringify({
            challenge: opts.challenge,
            credential: {
              id: toB64u(cred.rawId),
              clientDataJSON: toB64u(r.clientDataJSON),
              authenticatorData: toB64u(r.authenticatorData),
              signature: toB64u(r.signature),
              userHandle: r.userHandle ? toB64u(r.userHandle) : "",
            },
          }),
        });
        useAccount(res.token, res.account);
        showToast(`Signed in as ${res.account.name}`);
        resumeAccountRoom();
      }

      function resumeAccountRoom() {
        if (session || !account || !account.room) return;
        saveSession(account.room.code, account.room.token);
        startPolling();
      }

      function formatDay(seconds) {
        return new Date(seconds * 1000).toLocaleDateString(undefined, { month: "short", day: "numeric" });
      }

      function listRow(text, buttonText, ariaLabel, onClick) {
        const row = document.createElement("div");
        row.className = "history-item row";
        row.style.justifyContent = "space-between";
        const label = document.createElement("div");
        label.style.fontSize = "0.88rem";
        label.textContent = text;
        row.appendChild(label);
        if (buttonText) {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "btn btn-ghost btn-sm";
          btn.textContent = buttonText;
          btn.setAttribute("aria-label", ariaLabel);
          btn.addEventListener("click", onClick);
          row.appendChild(btn);
        }
        return row;
      }

      function renderRecovery() {
        const passkeys = account.passkeys || [];
        $("passkeysNote").textContent = passkeys.length > 1
          ? `You have ${passkeys.length} passkeys. If you lose a device, sign in with another one and remove the lost one here. That also signs the lost device out.`
          : "You have one passkey. Add another on a second device or a security key, so you can still get in if you lose this one.";
        const plist = $("passkeysList");
        plist.textContent = "";
        passkeys.forEach((pk) => {
          const used = pk.last_used_at ? `, last used ${formatDay(pk.last_used_at)}` : "";
          const text = `Made on ${pk.label}, added ${formatDay(pk.created_at)}${used}`;
          plist.appendChild(listRow(text, passkeys.length > 1 ? "Remove" : "",
            `Remove passkey: ${text}`, () => removePasskey(pk.id)));
        });
        $("addPasskeyBtn").classList.toggle("hidden", passkeys.length >= (account.max_passkeys || 10));
        const slist = $("sessionsList");
        slist.textContent = "";
        const sessions = account.sessions || [];
        sessions.forEach((sn) => {
          const text = `${sn.label}${sn.this_device ? " (this device)" : ""}, last used ${formatDay(sn.last_used_at)}`;
          slist.appendChild(listRow(text, "Sign Out", `Sign out: ${text}`, () => revokeSession(sn.id)));
        });
        $("signOutOthersBtn").classList.toggle("hidden", sessions.length < 2);
        $("emailRecoveryBox").classList.toggle("hidden", !account.email_recovery);
        let status = "Add an email so you can get back in if you lose every passkey.";
        if (account.email && account.email_pending) {
          status = `Recovery email: ${account.email}. Check ${account.email_pending} for a link to confirm the new one.`;
        } else if (account.email) {
          status = `Recovery email: ${account.email} (confirmed).`;
        } else if (account.email_pending) {
          status = `Check ${account.email_pending} for a link to confirm it. It counts once you open the link.`;
        }
        $("emailStatus").textContent = status;
        $("emailSaveBtn").textContent = account.email ? "Change Email" : "Save Email";
        $("emailRemoveBtn").classList.toggle("hidden", !account.email && !account.email_pending);
      }

      let recoverToken = null;
      async function loadRecoveryStatus() {
        try {
          const res = await accountApi("/api/account/recovery-status");
          $("showRecoverBtn").classList.toggle("hidden", !res.email);
        } catch (_) {
          $("showRecoverBtn").classList.add("hidden");
        }
      }

      async function makeRecoveredPasskey() {
        const opts = await accountApi("/api/account/recover/options", {
          method: "POST", body: JSON.stringify({ token: recoverToken }),
        });
        const publicKey = Object.assign({}, opts, {
          challenge: fromB64u(opts.challenge),
          user: Object.assign({}, opts.user, { id: fromB64u(opts.user.id) }),
          excludeCredentials: (opts.excludeCredentials || []).map((c) => ({ type: c.type, id: fromB64u(c.id) })),
        });
        const cred = await navigator.credentials.create({ publicKey });
        await accountApi("/api/account/recover/finish", {
          method: "POST",
          body: JSON.stringify({
            challenge: opts.challenge,
            credential: {
              id: toB64u(cred.rawId),
              clientDataJSON: toB64u(cred.response.clientDataJSON),
              attestationObject: toB64u(cred.response.attestationObject),
            },
          }),
        });
        recoverToken = null;
        $("recoverView").classList.add("hidden");
        showToast("New passkey made. Now sign in with it.");
        try { await signIn(); } catch (err) {
          showError("Your new passkey is saved. Tap Sign In to use it.");
        }
      }

      function takeLinkParams() {
        // Read one-time links from the address, then take them out so they aren't kept in history.
        const params = new URLSearchParams(window.location.search);
        const verify = params.get("verify_email");
        const recover = params.get("recover");
        if (!verify && !recover) return;
        params.delete("verify_email");
        params.delete("recover");
        const rest = params.toString();
        window.history.replaceState(null, "", window.location.pathname + (rest ? `?${rest}` : ""));
        if (verify) {
          accountApi("/api/account/email/verify", { method: "POST", body: JSON.stringify({ token: verify }) })
            .then(() => { showToast("Recovery email confirmed."); return loadAccount(); })
            .catch((err) => showError(err.message));
        }
        if (recover) {
          recoverToken = recover;
          $("recoverView").classList.toggle("hidden", !passkeysSupported);
          if (!passkeysSupported) showError("This browser can't make passkeys. Open the link on a phone or computer that can.");
        }
      }

      function afterRecoveryChange(res, message) {
        if (res.signed_out) {
          forgetAccount();
          showToast("Signed out on this device.");
          return;
        }
        account = res.account;
        renderAccount();
        showToast(message);
      }

      async function addPasskey() {
        const opts = await accountApi("/api/account/passkeys/options", { method: "POST", body: "{}" });
        const publicKey = Object.assign({}, opts, {
          challenge: fromB64u(opts.challenge),
          user: Object.assign({}, opts.user, { id: fromB64u(opts.user.id) }),
          excludeCredentials: (opts.excludeCredentials || []).map((c) => ({ type: c.type, id: fromB64u(c.id) })),
        });
        const cred = await navigator.credentials.create({ publicKey });
        const res = await accountApi("/api/account/passkeys", {
          method: "POST",
          body: JSON.stringify({
            challenge: opts.challenge,
            credential: {
              id: toB64u(cred.rawId),
              clientDataJSON: toB64u(cred.response.clientDataJSON),
              attestationObject: toB64u(cred.response.attestationObject),
            },
          }),
        });
        account = res.account;
        renderAccount();
        showToast("Passkey added. You can now sign in with either one.");
      }

      async function removePasskey(id) {
        if (!window.confirm("Remove this passkey? Any device it signed in will be signed out. Also delete it in that device's password settings if you still have it.")) return;
        try {
          const res = await accountApi("/api/account/passkeys/remove", { method: "POST", body: JSON.stringify({ id }) });
          afterRecoveryChange(res, "Passkey removed.");
        } catch (err) {
          showError(err.message);
        }
      }

      async function revokeSession(id) {
        try {
          const res = await accountApi("/api/account/sessions/revoke", { method: "POST", body: JSON.stringify({ id }) });
          afterRecoveryChange(res, "That device is signed out.");
        } catch (err) {
          showError(err.message);
        }
      }

      function renderAccount() {
        const onHome = !$("homeView").classList.contains("hidden");
        $("accountView").classList.toggle("hidden", !passkeysSupported || !onHome);
        $("accountSignedOut").classList.toggle("hidden", !!account);
        $("accountSignedIn").classList.toggle("hidden", !account);
        if (!account) return;
        $("accountNameLabel").textContent = account.name;
        if (!$("createName").value) $("createName").value = account.name;
        if (!$("joinName").value) $("joinName").value = account.name;
        const days = account.saved_game_days || 30;
        $("savedGamesNote").textContent = account.games.length
          ? `Your finished rounds, each kept for ${days} days.`
          : `Finished rounds save here by themselves and are kept for ${days} days.`;
        renderRecovery();
        const list = $("savedGamesList");
        list.textContent = "";
        account.games.forEach((game) => {
          const row = document.createElement("div");
          row.className = "history-item row";
          row.style.justifyContent = "space-between";
          const label = document.createElement("div");
          label.style.fontSize = "0.88rem";
          const who = game.partner ? `With ${game.partner}` : "A round";
          label.textContent = `${who} · ${formatDay(game.saved_at)} · ${game.count} ${game.count === 1 ? "question" : "questions"}`;
          const actions = document.createElement("div");
          actions.className = "row";
          const view = document.createElement("button");
          view.type = "button";
          view.className = "btn btn-secondary btn-sm";
          view.textContent = "View";
          view.addEventListener("click", () => openSavedGame(game.id));
          const remove = document.createElement("button");
          remove.type = "button";
          remove.className = "btn btn-ghost btn-sm";
          remove.textContent = "Delete";
          remove.setAttribute("aria-label", `Delete saved game: ${label.textContent}`);
          remove.addEventListener("click", () => deleteSavedGame(game.id));
          actions.append(view, remove);
          row.append(label, actions);
          list.appendChild(row);
        });
      }

      async function openSavedGame(id) {
        showError("");
        try {
          const game = await accountApi(`/api/account/games/${encodeURIComponent(id)}`);
          $("homeView").classList.add("hidden");
          $("accountView").classList.add("hidden");
          $("savedGameView").classList.remove("hidden");
          $("savedGameTitle").textContent = game.partner ? `With ${game.partner}` : "Saved round";
          $("savedGameSub").textContent = `Saved ${formatDay(game.saved_at)}. Erased ${account ? account.saved_game_days : 30} days after saving.`;
          const partner = game.partner || "Partner";
          $("savedGameList").innerHTML = game.items.map((item, i) => `
            <div class="history-item ${item.favorite ? "favorited" : ""}">
              <div class="meta-label">Question ${i + 1}${item.favorite ? " · ♥ Favorite" : ""}</div>
              <div style="font-weight:700;margin:4px 0 8px;">${escapeHtml(item.text)}</div>
              <div class="sub" style="margin:0 0 4px;"><strong>You:</strong> ${escapeHtml(item.my_answer)}</div>
              <div class="sub" style="margin:0;"><strong>${escapeHtml(partner)}:</strong> ${escapeHtml(item.partner_answer)}</div>
            </div>`).join("");
          $("savedGameBackBtn").focus();
        } catch (err) {
          showError(err.message);
        }
      }

      async function deleteSavedGame(id) {
        if (!window.confirm("Delete this saved round? This can't be undone.")) return;
        try {
          account = await accountApi(`/api/account/games/${encodeURIComponent(id)}/delete`, {
            method: "POST", body: "{}",
          });
          renderAccount();
          showToast("Saved round deleted.");
        } catch (err) {
          showError(err.message);
        }
      }

      function saveFinishedRound(s) {
        if (!accountToken || s.status !== "recap" || !s.history.length) return;
        const key = `${s.code}:${s.round}:${s.favorites_count}`; // Save again if favorites change
        if (savedRounds.has(key)) return;
        savedRounds.add(key);
        accountApi("/api/account/games", {
          method: "POST",
          body: JSON.stringify({
            code: s.code,
            round: s.round,
            me: s.players.me,
            partner: s.players.partner || "",
            items: s.history.map((h) => ({
              text: h.text,
              my_answer: h.my_answer || "",
              partner_answer: h.partner_answer || "",
              favorite: !!h.favorite,
            })),
          }),
        }).then((res) => {
          account = res.account;
        }).catch(() => savedRounds.delete(key));
      }

      function recapSaveNote() {
        return accountToken
          ? "Saved to your account for 30 days. If your partner is signed in, it's saved to theirs too."
          : "If your partner is signed in, this recap is saved to their account for 30 days.";
      }

      async function loadAccount() {
        loadRecoveryStatus();
        try { accountToken = localStorage.getItem(ACCOUNT_KEY); } catch (_) { accountToken = null; }
        if (!accountToken) { renderAccount(); return; }
        try {
          account = await accountApi("/api/account");
        } catch (_) {
          account = null; // Offline or signed out: play as a guest
        }
        renderAccount();
      }

      $("signInBtn").addEventListener("click", async () => {
        showError("");
        try { await signIn(); } catch (err) { showError(passkeyErrorMessage(err)); }
      });
      $("showCreateAccountBtn").addEventListener("click", () => {
        $("createAccountForm").classList.toggle("hidden");
        if (!$("createAccountForm").classList.contains("hidden")) {
          $("accountName").value = $("accountName").value || $("createName").value;
          $("accountName").focus();
        }
      });
      $("createAccountForm").addEventListener("submit", async (e) => {
        e.preventDefault();
        showError("");
        const name = $("accountName").value.trim();
        if (!name) { showError("Type your name first."); return; }
        try {
          await createAccount(name);
          $("createAccountForm").classList.add("hidden");
        } catch (err) {
          showError(passkeyErrorMessage(err));
        }
      });
      $("signOutBtn").addEventListener("click", async () => {
        await accountApi("/api/account/logout", { method: "POST", body: "{}" }).catch(() => {});
        forgetAccount();
        showToast("Signed out on this device.");
      });
      $("addPasskeyBtn").addEventListener("click", async () => {
        showError("");
        try { await addPasskey(); } catch (err) {
          showError(err && err.name === "InvalidStateError"
            ? "This device already has a passkey on your account. Try another device or a security key."
            : passkeyErrorMessage(err));
        }
      });
      $("showRecoverBtn").addEventListener("click", () => {
        $("recoverForm").classList.toggle("hidden");
        if (!$("recoverForm").classList.contains("hidden")) $("recoverEmail").focus();
      });
      $("recoverForm").addEventListener("submit", async (e) => {
        e.preventDefault();
        showError("");
        const email = $("recoverEmail").value.trim();
        if (!email) { showError("Type your recovery email first."); return; }
        try {
          const res = await accountApi("/api/account/recover", { method: "POST", body: JSON.stringify({ email }) });
          $("recoverForm").classList.add("hidden");
          showToast(res.message);
          showError(res.message); // Stays on screen longer than the toast
        } catch (err) {
          showError(err.message);
        }
      });
      $("recoverMakeBtn").addEventListener("click", async () => {
        showError("");
        try { await makeRecoveredPasskey(); } catch (err) { showError(passkeyErrorMessage(err)); }
      });
      $("recoverCancelBtn").addEventListener("click", () => {
        recoverToken = null;
        $("recoverView").classList.add("hidden");
      });
      $("emailForm").addEventListener("submit", async (e) => {
        e.preventDefault();
        showError("");
        const email = $("recoveryEmail").value.trim();
        if (!email) { showError("Type an email address first."); return; }
        try {
          const res = await accountApi("/api/account/email", { method: "POST", body: JSON.stringify({ email }) });
          account = res.account;
          $("recoveryEmail").value = "";
          renderAccount();
          showToast(account.email === email.toLowerCase() ? "That's already your recovery email." : "Check your inbox for a link to confirm it.");
        } catch (err) {
          showError(err.message);
        }
      });
      $("emailRemoveBtn").addEventListener("click", async () => {
        if (!window.confirm("Remove your recovery email? You'll only be able to get back in with a passkey.")) return;
        try {
          const res = await accountApi("/api/account/email/remove", { method: "POST", body: "{}" });
          account = res.account;
          renderAccount();
          showToast("Recovery email removed.");
        } catch (err) {
          showError(err.message);
        }
      });
      $("signOutOthersBtn").addEventListener("click", async () => {
        if (!window.confirm("Sign out every other device? You'll stay signed in here.")) return;
        try {
          const res = await accountApi("/api/account/sessions/revoke-all", { method: "POST", body: JSON.stringify({ keep_this: true }) });
          afterRecoveryChange(res, "Every other device is signed out.");
        } catch (err) {
          showError(err.message);
        }
      });
      $("deleteAccountBtn").addEventListener("click", async () => {
        if (!window.confirm("Delete your account and every saved round? This can't be undone.")) return;
        try {
          await accountApi("/api/account/delete", { method: "POST", body: "{}" });
          forgetAccount();
          showToast("Account deleted. You can also remove the passkey in your phone's password settings.");
        } catch (err) {
          showError(err.message);
        }
      });
      $("savedGameBackBtn").addEventListener("click", () => renderHome());

      // ---- Sharing ----
      // Only links and questions are ever shared, never anyone's answers.
      const STORY_QUESTIONS = __STORY_QUESTIONS_JSON__;
      const enc = encodeURIComponent;
      const SHARE_APPS = {
        telegram: { label: "Telegram", priority: true, link: (u, t) => `https://t.me/share/url?url=${enc(u)}&text=${enc(t)}` },
        whatsapp: { label: "WhatsApp", link: (u, t) => `https://wa.me/?text=${enc(`${t} ${u}`)}` },
        signal: { label: "Signal", sheet: "Signal" },
        instagram: { label: "Instagram", sheet: "Instagram" },
        snapchat: { label: "Snapchat", link: (u) => `https://www.snapchat.com/share?link=${enc(u)}` },
        x: { label: "X", link: (u, t) => `https://x.com/intent/tweet?text=${enc(t)}&url=${enc(u)}` },
        facebook: { label: "Facebook", link: (u) => `https://www.facebook.com/sharer/sharer.php?u=${enc(u)}` },
        threads: { label: "Threads", link: (u, t) => `https://www.threads.com/intent/post?text=${enc(t)}&url=${enc(u)}` },
        bluesky: { label: "Bluesky", link: (u, t) => `https://bsky.app/intent/compose?text=${enc(`${t} ${u}`)}` },
        reddit: { label: "Reddit", link: (u, t) => `https://www.reddit.com/submit?url=${enc(u)}&title=${enc(t)}` },
        sms: { label: "Text", link: (u, t) => `sms:?&body=${enc(`${t} ${u}`)}` },
        email: { label: "Email", link: (u, t) => `mailto:?subject=${enc("21 Questions")}&body=${enc(`${t}\n\n${u}`)}` },
      };
      // A room link lets one person in, so it only goes to private chats.
      const INVITE_APPS = ["telegram", "whatsapp", "signal", "instagram", "snapchat", "sms", "email"];
      const GAME_APPS = ["telegram", "whatsapp", "instagram", "snapchat", "x", "facebook",
        "threads", "signal", "bluesky", "reddit", "sms", "email"];

      let shareTarget = null; // { mode, url, text }
      let shareOpener = null;

      function gameUrl() {
        return `${window.location.origin}/`;
      }

      async function copyLink(url, label) {
        try {
          await navigator.clipboard.writeText(url);
          showToast(label ? `Link copied. Paste it in ${label}.` : "Link copied!");
          return true;
        } catch (_) {
          showToast(latestState && shareTarget && shareTarget.mode === "invite"
            ? `Share code: ${latestState.code}` : url);
          return false;
        }
      }

      async function shareWithSheet(label) {
        if (!shareTarget) return;
        const { url, text } = shareTarget;
        if (navigator.share) {
          try {
            await navigator.share({ title: "21 Questions", text, url });
            return;
          } catch (err) {
            if (err && err.name === "AbortError") return; // They closed the share menu
          }
        }
        await copyLink(url, label);
      }

      function renderShareGrid(ids) {
        const grid = $("shareGrid");
        grid.textContent = "";
        ids.forEach((id) => {
          const app = SHARE_APPS[id];
          let el;
          if (app.link) {
            el = document.createElement("a");
            const href = app.link(shareTarget.url, shareTarget.text);
            el.href = href;
            if (href.startsWith("https:")) {
              el.target = "_blank";
              el.rel = "noopener noreferrer";
            }
          } else {
            el = document.createElement("button");
            el.type = "button";
            el.addEventListener("click", () => {
              if (id === "instagram" && shareTarget.mode === "game") {
                shareStoryPicture();
              } else {
                shareWithSheet(app.sheet);
              }
            });
          }
          el.className = app.priority ? "share-app priority" : "share-app";
          el.textContent = app.label;
          grid.appendChild(el);
        });
      }

      function openShare(mode) {
        if (mode === "invite" && !latestState) return;
        shareTarget = mode === "invite"
          ? {
            mode,
            url: inviteUrl(latestState.code),
            text: `Join me for 21 Questions! Room code: ${latestState.code}`,
          }
          : {
            mode,
            url: gameUrl(),
            text: "Try 21 Questions, a private getting-to-know-you game for two.",
          };
        $("shareTitle").textContent = mode === "invite" ? "Send your invite" : "Share the game";
        $("shareNote").textContent = mode === "invite"
          ? "This link opens your private room, and only one person can join. Send it in a private chat, not a public post."
          : "This shares a link to the game. Your answers are never shared.";
        renderShareGrid(mode === "invite" ? INVITE_APPS : GAME_APPS);
        $("storyBtn").classList.toggle("hidden", mode !== "game");
        shareOpener = document.activeElement;
        $("sharePanel").classList.remove("hidden");
        $("shareCloseBtn").focus();
      }

      function closeShare() {
        if ($("sharePanel").classList.contains("hidden")) return;
        $("sharePanel").classList.add("hidden");
        if (shareOpener && typeof shareOpener.focus === "function") shareOpener.focus();
        shareOpener = null;
      }

      function storyQuestion() {
        const answered = (latestState && latestState.history) || [];
        const curated = answered.filter((h) => !h.is_custom); // Typed-in questions stay private
        const pick = curated.find((h) => h.favorite) || curated[curated.length - 1];
        if (pick) return pick.text;
        return STORY_QUESTIONS[Math.floor(Math.random() * STORY_QUESTIONS.length)] || "";
      }

      function wrapLines(ctx, text, maxWidth) {
        const words = String(text).split(/\s+/).filter(Boolean);
        const lines = [];
        let line = "";
        words.forEach((word) => {
          const test = line ? `${line} ${word}` : word;
          if (ctx.measureText(test).width > maxWidth && line) {
            lines.push(line);
            line = word;
          } else {
            line = test;
          }
        });
        if (line) lines.push(line);
        return lines;
      }

      function roundRect(ctx, x, y, w, h, r) {
        ctx.beginPath();
        ctx.moveTo(x + r, y);
        ctx.arcTo(x + w, y, x + w, y + h, r);
        ctx.arcTo(x + w, y + h, x, y + h, r);
        ctx.arcTo(x, y + h, x, y, r);
        ctx.arcTo(x, y, x + w, y, r);
        ctx.closePath();
      }

      function drawStoryPicture() {
        const W = 1080;
        const H = 1920;
        const canvas = document.createElement("canvas");
        canvas.width = W;
        canvas.height = H;
        const ctx = canvas.getContext("2d");
        const font = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif";

        const bg = ctx.createLinearGradient(0, 0, 0, H);
        bg.addColorStop(0, "#1e191e");
        bg.addColorStop(1, "#141114");
        ctx.fillStyle = bg;
        ctx.fillRect(0, 0, W, H);

        // Badge
        roundRect(ctx, W / 2 - 150, 230, 300, 300, 70);
        ctx.fillStyle = "#292229";
        ctx.fill();
        ctx.lineWidth = 8;
        ctx.strokeStyle = "rgba(245, 158, 11, 0.5)";
        ctx.stroke();
        ctx.fillStyle = "#f59e0b";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.font = `800 150px ${font}`;
        ctx.fillText("21", W / 2, 385);

        ctx.fillStyle = "#f5efe9";
        ctx.font = `800 92px ${font}`;
        ctx.fillText("21 Questions", W / 2, 660);
        ctx.fillStyle = "#b5a7b2";
        ctx.font = `500 46px ${font}`;
        ctx.fillText("Get to know someone,", W / 2, 750);
        ctx.fillText("one honest answer at a time.", W / 2, 812);

        // Question card
        ctx.font = `700 60px ${font}`;
        const lines = wrapLines(ctx, storyQuestion(), 820).slice(0, 7);
        const lineH = 78;
        const cardH = 170 + lines.length * lineH;
        const cardY = 930;
        roundRect(ctx, 90, cardY, W - 180, cardH, 48);
        ctx.fillStyle = "#292229";
        ctx.fill();
        ctx.lineWidth = 3;
        ctx.strokeStyle = "#3d333d";
        ctx.stroke();
        ctx.fillStyle = "#f59e0b";
        ctx.font = `700 38px ${font}`;
        ctx.fillText("ASK ME THIS", W / 2, cardY + 80);
        ctx.fillStyle = "#f5efe9";
        ctx.font = `700 60px ${font}`;
        lines.forEach((ln, i) => ctx.fillText(ln, W / 2, cardY + 160 + i * lineH));

        ctx.fillStyle = "#b5a7b2";
        ctx.font = `500 44px ${font}`;
        ctx.fillText("Play free at", W / 2, H - 260);
        ctx.fillStyle = "#f59e0b";
        ctx.font = `800 56px ${font}`;
        ctx.fillText(window.location.host, W / 2, H - 190);
        return canvas;
      }

      async function shareStoryPicture() {
        const canvas = drawStoryPicture();
        const blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/png"));
        if (!blob) {
          showToast("Couldn't make the picture on this device.");
          return;
        }
        const file = new File([blob], "21-questions-story.png", { type: "image/png" });
        if (navigator.canShare && navigator.canShare({ files: [file] })) {
          try {
            await navigator.share({ files: [file], title: "21 Questions" });
            return;
          } catch (err) {
            if (err && err.name === "AbortError") return;
          }
        }
        // No share menu for pictures here: save it so they can post it from the app.
        const link = document.createElement("a");
        link.href = URL.createObjectURL(blob);
        link.download = file.name;
        document.body.appendChild(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(link.href), 10000);
        showToast("Picture saved. Add it to your Instagram or Snapchat story.");
      }

      $("shareBtn").addEventListener("click", () => {
        openShare(latestState && !latestState.players.partner ? "invite" : "game");
      });
      $("inviteBtn").addEventListener("click", () => openShare("invite"));
      $("copyCodeBtn").addEventListener("click", () => {
        if (!latestState) return;
        shareTarget = { mode: "invite", url: inviteUrl(latestState.code), text: "" };
        copyLink(shareTarget.url);
      });
      $("homeShareBtn").addEventListener("click", () => openShare("game"));
      $("recapShareBtn").addEventListener("click", () => openShare("game"));
      $("shareCloseBtn").addEventListener("click", closeShare);
      $("shareCopyBtn").addEventListener("click", () => shareTarget && copyLink(shareTarget.url));
      $("shareMoreBtn").addEventListener("click", () => shareWithSheet());
      $("storyBtn").addEventListener("click", shareStoryPicture);
      $("sharePanel").addEventListener("click", (event) => {
        if (event.target === $("sharePanel")) closeShare();
      });
      document.addEventListener("keydown", (event) => {
        if (event.key === "Escape") closeShare();
      });

      $("leaveBtn").addEventListener("click", () => {
        stopPolling();
        clearSession();
        latestState = null;
        lastRenderedQuestionId = null;
        showError("");
        renderHome();
      });

      if ("serviceWorker" in navigator) {
        navigator.serviceWorker.register("/sw.js").catch(() => {});
      }

      async function init() {
        try {
          packs = await api("/api/packs");
        } catch (_) {
          packs = [];
        }
        renderHomePacks();
        await loadAccount();
        takeLinkParams(); // A recovery or confirm link from an email

        const params = new URLSearchParams(window.location.search);
        const urlRoom = (params.get("room") || "").trim().toUpperCase();
        const saved = loadSession();

        if (urlRoom && (!saved || saved.code !== urlRoom)) {
          setTab("join");
          $("joinCode").value = urlRoom;
          renderHome();
        } else if (saved && saved.code && saved.token) {
          session = saved;
          startPolling();
        } else if (account && account.room) {
          resumeAccountRoom(); // Pick up the game this account is playing on another device
        } else {
          renderHome();
        }
      }

      init();
    })();
  </script>
</body>
</html>
""".replace("__REACTIONS_JSON__", json.dumps(REACTIONS)).replace(
    "__STORY_QUESTIONS_JSON__", json.dumps(PACK_MAP["icebreakers"]["questions"][:10])
)

# The script is served as its own file (/app.js) so the page's security policy can
# forbid inline scripts: any injected <script> tag would then be refused by the browser.
_page_head, _page_rest = PAGE_SOURCE.split("  <script>\n", 1)
APP_JS, _page_tail = _page_rest.split("  </script>\n", 1)
INDEX_HTML = _page_head + '  <script src="/app.js"></script>\n' + _page_tail


def _public_url():
    """The game's own address, for link previews. Q21_PUBLIC_URL wins if set."""
    url = os.environ.get("Q21_PUBLIC_URL", "").strip() or request.url_root
    return url if url.endswith("/") else url + "/"


@app.route("/")
def index():
    page = INDEX_HTML.replace("__PUBLIC_URL__", html.escape(_public_url(), quote=True))
    return Response(page, mimetype="text/html; charset=utf-8")


@app.route("/app.js")
def app_js():
    return Response(APP_JS, mimetype="application/javascript")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    debug = os.environ.get("FLASK_DEBUG", "").lower() in ("1", "true")
    # The debugger can run code, so in debug mode listen on this machine only.
    app.run(host="127.0.0.1" if debug else "0.0.0.0", port=port, debug=debug)


