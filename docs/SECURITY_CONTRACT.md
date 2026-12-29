# The locked box: what the server guarantees

This is the contract that every later feature builds on. The launch plan was written
for Postgres row-level security, Supabase-style realtime channels and storage buckets.
The game runs on a different stack, so each rule below keeps the plan's guarantee with
the mechanism the game actually has.

## The stack

| Plan assumes | Game actually uses |
|---|---|
| Postgres tables `rooms`, `room_members`, `answers` | One JSON record per room: a SQLite row (server version) or the room's own Durable Object (Cloudflare) |
| `auth.uid()` and room membership | A random per-room player token; only its hash is stored. Signing in with a passkey is optional and separate |
| RLS policies and `SECURITY DEFINER` functions | One server-side check, `_member_role`, that every room route goes through. Clients never touch storage |
| Realtime channel per room | Each phone asks `GET /api/rooms/<code>/state` every few seconds with its token |
| Storage bucket, signed URLs | Nothing yet: the game stores no files |
| Soft delete (`deleted_at`) | Hard delete: rooms are erased 6 hours after the last move, accounts on request |

## Lock and reveal (`round_rules.py`)

Pure Python with no clock, storage or network. Same code on both versions.

- States: `waiting` → `one_locked` → `revealed`, never backwards.
- Locking your own answer again is a no-op. A different answer once locked is refused (409).
- Locking on a revealed question changes nothing.
- The reveal payload only exists in the result of the lock that causes it. A partner's
  answer is sent only when the stored state is `revealed`; clients never work it out.
- Simultaneous locks: each lock runs inside one storage transaction (SQLite
  `BEGIN IMMEDIATE`, or the room's Durable Object, which runs one request at a time),
  so two locks at the same moment apply one after the other: no lost answer, one reveal.
- Data that doesn't add up (a reveal flag that disagrees with the answers) shows no
  partner answer and takes no lock.

Tests: `tests/round_rules_test.py` tries every sequence of up to five locks, about 66,000.

## Access (`app.py`)

| Plan rule | How the game keeps it |
|---|---|
| `is_room_member(room)` | `_member_role(room, token)`: an open room and one of its two player tokens, or nothing |
| Answers: own always, partner's only after reveal | `round_rules.visible_answer`, used for the current question and the history |
| Updates rejected once locked | `round_rules.apply_lock` refuses a changed answer |
| Vibe tags only through `matched_vibe_tags` | `round_rules.matched_vibe_tags`: nothing until both pick, then only shared tags. The vibe check itself isn't built yet |
| Join through a server function, no `SELECT WHERE code = ?` | Joining is only `POST /api/rooms/<code>/join`; storage is never reachable from a phone |
| Soft-delete filter on every policy | Both stores ignore a room past its lifetime on every read, before it is erased |
| No enumeration oracle | Unknown code, malformed code, wrong token, another room's token, expired room and full room all get the same 404 and the same words. Unknown and failed passkeys get the same refusal |

## Live updates and files

- Only the two players' tokens can read a room's updates; anyone else gets the same 404 as a wrong code.
- Before the reveal, a partner's answer appears only as `partner_submitted: true`. No text, length or hash.
- The reveal is written in the same transaction as the second lock, so a poll sees either no reveal or the whole reveal.
- Voice notes (plan phase 2) will need private storage (for example a private R2 bucket)
  with short-lived signed links made only after the reveal. That is a new piece of
  storage, not a change to the rules above.

## The ten fail-closed checks (`tests/fail_closed.mjs`)

| # | Check | Status |
|---|---|---|
| 1 | Partner's answer fetched directly before the reveal | Tested |
| 2 | Third client following a room's updates | Tested |
| 3 | Reading an unmatched vibe tag | Rule tested in-process; no vibe check screen or route yet |
| 4 | Expired or altered voice-note link | Skipped: no voice notes yet |
| 5 | One room's token used on another room | Tested on every room route |
| 6 | Deletion cascade | Account, passkey, sessions, saved rounds, room rows, database file and logs tested. Not built: a "deleted by partner" mark on a partner's saved copy, backups horizon (plan phase 2) |
| 7 | Blocked user in match, invite, nudge or room | Skipped: no blocking, matching, stranger invites or nudges yet |
| 8 | One-sided skip looks like a mutual skip | Tested |
| 9 | Enumeration of room codes and passkeys | Tested by status and words here, and passkey refusal timing in tests/recovery_test.mjs (an unknown passkey is checked against a stand-in key, so it takes as long as a known one with a bad signature). Email recovery gives the same reply and timing for addresses with and without an account (tests/email_recovery_test.mjs); every request writes the same rows, and mail is sent after the reply |
| 10 | Third client reading a revealed answer | Tested |
