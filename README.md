# 21 Questions — Getting-to-Know-You Mobile PWA (Flask)

A single-file Python/Flask Progressive Web App for private 2-player **21 Questions** (getting-to-know-you & matchmaking) on Android Chrome and iPhone Safari. Players can install it directly to their home screen—no app store required.

## Topic Packs (123 Curated Prompts)

Switch decks before creating a room or anytime during a round:

1. **Icebreakers & Fun** (15) — light, playful, low-pressure warm-ups.
2. **Deep & Meaningful** (15) — values, life outlook, and emotional connection.
3. **Flirty & Playful** (15) — light chemistry, dating vibe, and tasteful tension.
4. **Research-Backed Connection** (15) — inspired by classic interpersonal closeness studies (such as Arthur Aron's 36 Questions paradigm), sequenced from warm-up to deeper self-disclosure unless shuffled.
5. **Would You Rather** (21) — quick either/or picks with a "why" behind them.
6. **Dreams & Future** (21) — hopes, plans, and the life you're building.
7. **Childhood & Nostalgia** (21) — favorite memories and family stories.
8. **Custom / Mix** — shuffle across every prompt or type your own question for both players to answer.

## Core Features

* **Blind "Both Answer" reveal:** Both players write their answer privately; neither can see the other's response until both lock in.
* **Reactions:** After the reveal, tap an emoji on your partner's answer. Tap it again to remove it.
* **Guided Pacing (optional):** Tick "Guided pacing" when creating a room and the 21 questions follow a deliberate arc: seven warm-ups, then seven values and lifestyle prompts, then seven deep ones. Rerolls and skips advance along the arc instead of leaving it, and the question header shows which segment you are in. Switching topic packs mid-round returns the room to shuffle pacing.
* **Skip / Reroll & Favorites:** Swap out prompts without burning one of the 21 slots, and tap the heart to bookmark standout answers.
* **End-of-round Recap:** Side-by-side view of every answered question with a **Favorites Only** filter and one-tap **Play Again**.
* **Print / Save as PDF:** An ink-friendly recap from your browser's own print dialog. It prints what is on screen, so the favorites filter applies.
* **Rooms survive restarts:** Games are stored in a local SQLite file.
* **Share anywhere:** Send a room invite through Telegram, WhatsApp, Signal, Instagram, Snapchat, text or email. Share the game itself on X, Facebook, Threads, Bluesky and Reddit too. Instagram and Signal accept no links from websites, so their buttons open the phone's share menu, and a story picture covers Instagram and Snapchat Stories. Answers are never shared.
* **Optional sign-in with passkeys:** Face ID, a fingerprint or the phone's PIN, with no password. Signed-in players get their name filled in, finished rounds kept for 30 days, and can pick up a game on another device. Guests play exactly as before.

## Passkey Sign-In

A passkey is a key pair made on the player's own device. The game keeps only the public half, which can check a sign-in but can't make one, so there is no password to leak. Nothing needs setting up with Google, Apple or any other company.

* Signing in is optional. Rooms still erase 6 hours after the last move.
* A signed-in player's finished rounds, both players' answers included, are kept in their account for 30 days, then erased. The recap screen tells both players this.
* Players can delete a saved round or their whole account at any time. The passkey itself stays on their phone until they remove it in their password settings.
* Passkeys only work on the address they were made on. Moving the game to a new address means players make new passkeys.
* **Getting back in after losing a phone:** an account can hold up to 10 passkeys (another phone, a computer, a security key). The account card lists them and every signed-in device. Removing a lost device's passkey also signs out every device it signed in, and players can sign out one device or every other device. Passkeys saved to iCloud Keychain or Google Password Manager already come back on a new phone signed in to the same Apple or Google account.
* **Email recovery (optional):** a player can add an email address and confirm it from a link. If they lose every passkey, they ask for a recovery link. The link only lets them make a new passkey on the device they open it on (checked with Face ID, a fingerprint or the device PIN), never signs anyone in by itself, works once, and ends after 15 minutes. The reply is the same, and takes the same time, whether or not the address has an account. A notice goes to the address when a link is used. Mail goes out through [Resend](https://resend.com), which sees the address and the message. At most 3 mails an hour go to one address and 90 a day in all (Resend's free plan allows 100).
* The device list shows only a short name like "Safari on iPhone", never the full browser string or an address.
* A passkey the game has never seen takes as long to refuse, and gets the same words, as a known one with a bad signature, so sign-in can't be used to learn which passkeys have accounts.
* Sign-in data lives in the same place as games: the SQLite file for the server version, and one private storage object in your Cloudflare account for the Cloudflare version.

## Run

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

```bash
.venv/bin/gunicorn app:app --workers 2 --threads 4 --bind 0.0.0.0:5000
```

Put it behind HTTPS for real use. Installing as an app and copying invite links both need it.

## Host It Entirely on Cloudflare

No server needed. The `cloudflare/` folder runs the same `app.py` on Cloudflare Workers, and each room gets its own private storage. Your domain must be active in the same Cloudflare account.

1. In `cloudflare/wrangler.jsonc`, set `pattern` to an address you control, such as `21q.example.com`.
2. In the Cloudflare dashboard, open **Workers & Pages**, choose **Create application**, then **GitHub**, and pick this repository.
3. Use these settings, then save and deploy:

| Setting | Value |
|---|---|
| Project name | `21-questions` |
| Build command | leave empty |
| Deploy command | `uv run pywrangler deploy` |
| Path (under advanced settings) | `cloudflare` |

Every push to `main` then updates the live game. Good to know:

* Creating or joining rooms is limited to 20 tries a minute per visitor.
* A room is erased by a timer 6 hours after its last activity. The settings table below is for the server version only.
* Answers live in your Cloudflare account and are readable by anyone with access to it. Cloudflare may keep recovery history for up to 30 days after a room is erased.

To run it locally (needs [uv](https://docs.astral.sh/uv/) and Node.js 22 or newer), from inside `cloudflare/`:

```bash
uv run pywrangler dev
```

## Host It on Your Own Server

This needs a small always-on Linux server with Docker.

1. In your domain's DNS, add an `A` record named `play` pointing to the server's IP address. If the DNS is on Cloudflare, start with the record set to "DNS only".
2. Allow inbound ports 80 and 443 on the server.
3. On the server, clone this repository, then from inside it:

```bash
cp .env.example .env
```

4. Edit `.env` so `GAME_DOMAIN` is your real subdomain, then start it:

```bash
docker compose up -d --build
```

Caddy fetches the HTTPS certificate automatically. Games live in the `game-data` volume and survive restarts and updates. To update, run `git pull`, then the same `docker compose` command.

Good to know:

* Creating or joining rooms is limited to 20 tries a minute per visitor.
* At most 500 rooms can be live at once. When that is reached, new rooms are refused until old ones expire; live games are never erased to make room.

## Test

```bash
python3 tests/round_rules_test.py        # Lock and reveal rules; needs only Python
python3 tests/pacing_rules_test.py       # Guided pacing arc rules; needs only Python
.venv/bin/python tests/smoke_test.py
.venv/bin/python tests/access_test.py    # Who may see and change what
```

The ten fail-closed checks from the launch plan (see [docs/SECURITY_CONTRACT.md](docs/SECURITY_CONTRACT.md))
run against a running copy with Playwright:

```bash
npm install
Q21_DB_PATH=/tmp/q21-test.db .venv/bin/gunicorn --chdir tests test_server:app --workers 2 --threads 4 -b 127.0.0.1:5055 &
npm run test:fail-closed                 # Or Q21_URL=http://localhost:8787 for the Cloudflare version
```

To play a full game against a running copy of either version:

```bash
python3 tests/http_test.py http://localhost:8787
```

To check passkey sign-in against a running copy (needs Node.js 20 or newer):

```bash
node tests/passkey_test.mjs http://localhost:5000
```

Email recovery, against a copy started with a pretend Resend (the test file's first lines show how):

```bash
node tests/email_recovery_test.mjs http://127.0.0.1:5058
```

And getting back in (extra passkeys, signed-in devices, equal refusal timing):

```bash
node tests/recovery_test.mjs http://localhost:5000
```

## Settings for the Server Version (all optional)

| Variable | Default | What it does |
|---|---|---|
| `Q21_DB_PATH` | `q21.db` beside `app.py` | Where games are stored. `:memory:` writes nothing to disk; use it with `--workers 1`. |
| `Q21_ROOM_TTL_HOURS` | `6` | Idle hours before a room and its answers are erased. |
| `PORT` | `5000` | Port for `python app.py`. |
| `Q21_TRUST_PROXY` | off (on in `compose.yaml`) | Set to `1` only when exactly one reverse proxy, such as Caddy, sits in front. The per-visitor limit then uses the visitor's real address, and passkeys see the real `https` address. Without a proxy, leave it off, or visitors could fake their address. |
| `RESEND_API_KEY` | not set | A Resend API key. Without it, email recovery stays switched off and its buttons are hidden. On Cloudflare, add it as a secret on the Worker. |
| `Q21_MAIL_FROM` | not set (on Cloudflare, set in `wrangler.jsonc`) | The sender, such as `21 Questions <no-reply@mail.example.com>`, on a domain you verified in Resend. |
| `Q21_PUBLIC_URL` | the address in each request | The game's public address, such as `https://play.example.com`. Used for link previews and passkeys. Set it if either shows the wrong address. |
| `FLASK_DEBUG` | off | Local development only. When on, `python app.py` listens on this machine only (127.0.0.1). Never turn it on for a server other people can reach. |

## Your Data (Server Version)

* Answers are stored **unencrypted** in the SQLite file. Anyone with access to the server account can read them. The file is created readable only by that account.
* Player tokens are stored as hashes, not in usable form.
* Expired rooms can no longer be opened. They are erased the next time someone uses the app after expiry (checked at most every 10 minutes).
* Add `q21.db*` to `.gitignore`, and keep the file off any public folder.
* On hosts with temporary disks, point `Q21_DB_PATH` at a persistent volume or games will vanish on redeploy.

