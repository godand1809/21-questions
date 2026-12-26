import hashlib
import json
import os
import re
import secrets
import string
import threading
import time
from contextlib import contextmanager

from flask import Flask, Response, jsonify, request

app = Flask(__name__)
if os.environ.get("Q21_TRUST_PROXY", "").lower() in ("1", "true"):
    # Behind exactly one reverse proxy (Caddy in compose.yaml): take the visitor's
    # address from the header it sets. Never enable this without a proxy in front.
    from werkzeug.middleware.proxy_fix import ProxyFix

    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1)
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


def _find_question(room, qid):
    if room["current"] and room["current"]["id"] == qid:
        return room["current"]
    return next((item for item in room["history"] if item["id"] == qid), None)


def _draw_question(room, pack_id=None, shuffle=False):
    if pack_id and pack_id in PACK_MAP:
        room["pack_id"] = pack_id
    pid = room["pack_id"]

    used_texts = set(room["seen_texts"])
    if pid == "mix":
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
        "pack_name": source_pack,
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
        revealed = c["revealed"]
        my_ans = c["answers"].get(role)
        partner_ans = c["answers"].get(other)
        current_out = {
            "id": c["id"],
            "num": c["num"],
            "text": c["text"],
            "pack_name": c["pack_name"],
            "is_custom": c["is_custom"],
            "favorite": c["favorite"],
            "revealed": revealed,
            "my_answer": my_ans,
            "partner_submitted": partner_ans is not None,
            # Blind reveal: NEVER send partner's answer until both have answered
            "partner_answer": partner_ans if revealed else None,
            "my_reaction": c["reactions"].get(role),
            "partner_reaction": c["reactions"].get(other),
        }

    history_out = [
        {
            "id": h["id"],
            "num": h["num"],
            "text": h["text"],
            "pack_name": h["pack_name"],
            "is_custom": h["is_custom"],
            "favorite": h["favorite"],
            "my_answer": h["answers"].get(role),
            "partner_answer": h["answers"].get(other),
            "my_reaction": h["reactions"].get(role),
            "partner_reaction": h["reactions"].get(other),
        }
        for h in room["history"]
    ]

    return {
        "code": room["code"],
        "status": room["status"],
        "round": room["round"],
        "role": role,
        "pack_id": room["pack_id"],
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


@app.route("/api/rooms", methods=["POST"])
def create_room():
    if not _visitor_allowed():
        return _too_many_tries()
    data = _json_body()
    name = _clean_text(data.get("name"), MAX_NAME_LEN) or "Player 1"
    pack_id = _clean_text(data.get("pack_id"), 24)
    if pack_id not in PACK_MAP:
        pack_id = "icebreakers"
    now = time.time()

    token = secrets.token_urlsafe(16)

    def build(code):
        return {
            "code": code,
            "status": "waiting",
            "round": 1,
            "pack_id": pack_id,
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
        if not room:
            return jsonify({"error": "Room not found. Double-check the code."}), 404

        existing_role = _identify_role(room, existing_token)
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
            return jsonify({"error": "This room already has 2 players."}), 409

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
    if not room:
        return jsonify({"error": "Room expired or not found."}), 404
    role = _identify_role(room, token)
    if not role:
        return jsonify({"error": "Unauthorized for this room."}), 403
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
        if not room:
            return jsonify({"error": "Room not found."}), 404
        role = _identify_role(room, token)
        if not role:
            return jsonify({"error": "Unauthorized."}), 403
        room["pack_id"] = pack_id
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
        if not room:
            return jsonify({"error": "Room not found."}), 404
        role = _identify_role(room, token)
        if not role:
            return jsonify({"error": "Unauthorized."}), 403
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
        if not room:
            return jsonify({"error": "Room not found."}), 404
        role = _identify_role(room, token)
        if not role:
            return jsonify({"error": "Unauthorized."}), 403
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
        if not room:
            return jsonify({"error": "Room not found."}), 404
        role = _identify_role(room, token)
        if not role:
            return jsonify({"error": "Unauthorized."}), 403
        if room["status"] != "playing" or not room["current"]:
            return jsonify({"error": "No active question right now."}), 400
        if room["current"]["revealed"]:
            return jsonify({"error": "Both answers are already revealed!"}), 400

        room["current"]["answers"][role] = answer
        if room["current"]["answers"]["p1"] is not None and room["current"]["answers"]["p2"] is not None:
            room["current"]["revealed"] = True
        room["updated_at"] = time.time()
        return jsonify(_serialize_room(room, role))


@app.route("/api/rooms/<code>/favorite", methods=["POST"])
def toggle_favorite(code):
    code = _clean_text(code, 12).upper()
    token = _get_player_token()
    data = _json_body()
    qid = _clean_text(data.get("id"), 16)

    with _store().edit(code) as room:
        if not room:
            return jsonify({"error": "Room not found."}), 404
        role = _identify_role(room, token)
        if not role:
            return jsonify({"error": "Unauthorized."}), 403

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
        if not room:
            return jsonify({"error": "Room not found."}), 404
        role = _identify_role(room, token)
        if not role:
            return jsonify({"error": "Unauthorized."}), 403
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
        if not room:
            return jsonify({"error": "Room not found."}), 404
        role = _identify_role(room, token)
        if not role:
            return jsonify({"error": "Unauthorized."}), 403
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
        if not room:
            return jsonify({"error": "Room not found."}), 404
        role = _identify_role(room, token)
        if not role:
            return jsonify({"error": "Unauthorized."}), 403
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

      <p class="hint">Tip: Open Share → Add to Home Screen to install on iPhone or Android.</p>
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
        <button id="copyCodeBtn" class="btn btn-secondary" type="button">Copy Invite Link</button>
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
        <p class="sub print-only" id="printMeta"></p>
        <div class="btn-row no-print" style="margin-bottom:8px;">
          <button id="restartBtn" class="btn btn-primary" type="button">Play Again</button>
          <button id="favFilterBtn" class="btn btn-secondary" type="button">Favorites Only</button>
        </div>
        <button id="printBtn" class="btn btn-ghost" style="margin-bottom:14px;" type="button">Print / Save as PDF</button>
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
      }
      function clearSession() {
        session = null;
        try { localStorage.removeItem(STORAGE_KEY); } catch (_) {}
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
        $("roomView").classList.add("hidden");
        $("livePill").classList.add("hidden");
        $("leaveBtn").classList.add("hidden");
      }

      function renderState(s) {
        latestState = s;
        showError("");
        $("homeView").classList.add("hidden");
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

      async function shareRoom() {
        if (!latestState) return;
        const url = inviteUrl(latestState.code);
        const text = `Join me for 21 Questions! Room code: ${latestState.code}`;
        if (navigator.share) {
          try { await navigator.share({ title: "21 Questions", text, url }); return; } catch (_) {}
        }
        try {
          await navigator.clipboard.writeText(url);
          showToast("Invite link copied!");
        } catch (_) {
          showToast(`Share code: ${latestState.code}`);
        }
      }

      $("shareBtn").addEventListener("click", shareRoom);
      $("copyCodeBtn").addEventListener("click", shareRoom);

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
        } else {
          renderHome();
        }
      }

      init();
    })();
  </script>
</body>
</html>
""".replace("__REACTIONS_JSON__", json.dumps(REACTIONS))

# The script is served as its own file (/app.js) so the page's security policy can
# forbid inline scripts: any injected <script> tag would then be refused by the browser.
_page_head, _page_rest = PAGE_SOURCE.split("  <script>\n", 1)
APP_JS, _page_tail = _page_rest.split("  </script>\n", 1)
INDEX_HTML = _page_head + '  <script src="/app.js"></script>\n' + _page_tail


@app.route("/")
def index():
    return Response(INDEX_HTML, mimetype="text/html; charset=utf-8")


@app.route("/app.js")
def app_js():
    return Response(APP_JS, mimetype="application/javascript")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    debug = os.environ.get("FLASK_DEBUG", "").lower() in ("1", "true")
    # The debugger can run code, so in debug mode listen on this machine only.
    app.run(host="127.0.0.1" if debug else "0.0.0.0", port=port, debug=debug)
