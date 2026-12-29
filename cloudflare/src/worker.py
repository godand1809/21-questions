"""Cloudflare version of the game: runs app.py unchanged on Workers.

Each room lives in its own Durable Object (a tiny private server with its own
storage), so rooms cannot affect each other, and an alarm erases a room when it
expires. Optional passkey accounts live together in one more Durable Object.
The Worker in front only routes requests.
"""

import json
import time
from contextlib import contextmanager
from urllib.parse import urlsplit

import app as game
from workers import DurableObject, Response, WorkerEntrypoint, wsgi

ROOM_KEY = "room"
NEW_ROOM_ATTEMPTS = 5
ACCOUNTS_NAME = "accounts"
ACCOUNT_SWEEP_SECONDS = 24 * 60 * 60
LIMITED_PATHS = (
    "/join",
    "/api/account/register/options",
    "/api/account/login/options",
    "/api/account/passkeys/options",
)


def _json_error(message, status):
    return Response.json(
        {"error": message}, status=status, headers={"Cache-Control": "no-store"}
    )


def _room_code(path):
    """Return the room code in /api/rooms/<code>/..., or None if it is not a valid one."""
    parts = path.split("/")
    code = parts[3].upper() if len(parts) > 3 else ""
    valid = len(code) == game.CODE_LEN and all(c in game.CODE_ALPHABET for c in code)
    return code if valid else None


class RoomStore:
    """The store interface from app.py, backed by one Durable Object's storage."""

    def __init__(self, kv, code):
        self.kv = kv
        self.code = code

    def raw(self):
        return self.kv.get(ROOM_KEY) or None

    def _load(self, code):
        raw = self.raw() if code == self.code else None
        room = json.loads(raw) if raw else None
        if room is None or game.is_expired(room, time.time()):
            return None, None
        return raw, room

    def read(self, code):
        return self._load(code)[1]

    @contextmanager
    def edit(self, code):
        before, room = self._load(code)
        yield room
        if room is not None:
            after = json.dumps(room)
            if after != before:
                self.kv.put(ROOM_KEY, after)

    def create(self, build):
        room = build(self.code)
        self.kv.put(ROOM_KEY, json.dumps(room))
        return room


class Room(DurableObject):
    async def fetch(self, request):
        store = RoomStore(self.ctx.storage.kv, self.ctx.id.name)
        creating = urlsplit(request.url).path == "/api/rooms"
        if creating and store.raw():
            return Response("", status=409)  # Code already taken: the Worker picks another

        def bound_app(environ, start_response):
            environ["q21.store"] = store
            environ["wsgi.input_terminated"] = True  # The body stream always ends
            return game.app(environ, start_response)

        response = await wsgi.fetch(bound_app, request, self.env)
        if creating and response.status == 201:
            await self._set_alarm(time.time() + game.ROOM_TTL_SECONDS)
        return response

    async def _set_alarm(self, when):
        await self.ctx.storage.setAlarm(int(when * 1000) + 1000)

    async def alarm(self, *_):
        raw = self.ctx.storage.kv.get(ROOM_KEY)
        room = json.loads(raw) if raw else None
        if room and not game.is_expired(room, time.time()):
            await self._set_alarm(room["updated_at"] + game.ROOM_TTL_SECONDS)
        else:
            await self.ctx.storage.deleteAll()


class Accounts(DurableObject):
    """All passkey accounts, in this object's private SQLite database."""

    def _query(self, sql, *params):
        rows = []
        for row in self.ctx.storage.sql.exec(sql, *params):
            # Each row is only valid until the next one is read, so copy it right away.
            rows.append(row.to_py() if hasattr(row, "to_py") else dict(row))
        return rows

    def _ensure_schema(self):
        if not getattr(self, "schema_ready", False):
            for statement in game.ACCOUNT_SCHEMA:
                self.ctx.storage.sql.exec(statement)
            game.ensure_account_columns(self._query)  # Columns added since launch
            self.schema_ready = True

    async def fetch(self, request):
        self._ensure_schema()

        @contextmanager
        def account_tx():
            yield self._query  # Requests run one at a time here, so no locking is needed

        def bound_app(environ, start_response):
            environ["q21.account_tx"] = account_tx
            environ["q21.visitor_checked"] = True  # The Worker in front applies the limit
            environ["wsgi.input_terminated"] = True
            return game.app(environ, start_response)

        response = await wsgi.fetch(bound_app, request, self.env)
        if not await self.ctx.storage.getAlarm():  # No daily clean-up planned yet
            await self.ctx.storage.setAlarm(int((time.time() + ACCOUNT_SWEEP_SECONDS) * 1000))
        return response

    async def alarm(self, *_):
        """Once a day: erase old sessions, unused sign-in attempts and saved games past 30 days."""
        self._ensure_schema()
        game.delete_expired_account_data(self._query, time.time())
        await self.ctx.storage.setAlarm(int((time.time() + ACCOUNT_SWEEP_SECONDS) * 1000))


class Default(WorkerEntrypoint):
    async def fetch(self, request):
        path = urlsplit(request.url).path
        if path.endswith(LIMITED_PATHS) and not await self._allowed(request):
            return _json_error("Too many tries. Wait a minute and try again.", 429)
        if path == "/api/account" or path.startswith("/api/account/"):
            accounts = self.env.ACCOUNTS.getByName(ACCOUNTS_NAME)
            return await accounts.fetch(request.js_object)
        if not path.startswith("/api/rooms"):
            return await wsgi.fetch(game.app, request, self.env)  # Page, icon, deck list

        creating = path == "/api/rooms"
        if creating and str(getattr(request.method, "value", request.method)) != "POST":
            return _json_error("Method not allowed.", 405)
        if creating and not await self._allowed(request):
            return _json_error("Too many tries. Wait a minute and try again.", 429)

        if not creating:
            code = _room_code(path)
            if not code:  # Same answer as any other room you can't open
                return _json_error(game.ROOM_NOT_FOUND, 404)
            return await self.env.ROOMS.getByName(code).fetch(request.js_object)

        for _ in range(NEW_ROOM_ATTEMPTS):
            room = self.env.ROOMS.getByName(game.random_code())
            response = await room.fetch(request.js_object.clone())
            if response.status != 409:
                return response
        return _json_error("Couldn't create a room. Please try again.", 503)

    async def _allowed(self, request):
        """Each visitor may create or join rooms, or start a sign-in, 20 times a minute."""
        visitor = request.headers.get("CF-Connecting-IP") or "local"
        result = await self.env.JOIN_LIMITER.limit(key=visitor)
        return result.success
