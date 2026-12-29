// The ten fail-closed checks from the launch plan, plus the two-player lock-in race,
// run against a running copy of the game. Each player is its own Playwright API
// client (separate cookies and headers, like separate browsers), and every check
// calls the server directly, the way an attacker would, not through the page.
//
//   npm install            (once, for Playwright)
//   node --test tests/fail_closed.mjs              (uses http://127.0.0.1:5055)
//   Q21_URL=http://127.0.0.1:8787 node --test tests/fail_closed.mjs
//
// Start the server version with tests/test_server.py so the per-visitor limit
// doesn't stop the run part way (see the README). Checks for things the game
// doesn't have yet are listed as skipped, with the reason.
import { test } from "node:test";
import assert from "node:assert/strict";
import { webcrypto } from "node:crypto";
import { request } from "playwright";
import { FakePhone } from "./fake_phone.mjs";

const BASE = (process.env.Q21_URL || "http://127.0.0.1:5055").replace(/\/$/, "");
const ORIGIN = new URL(BASE).origin;
const CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789";
const randomCode = () => Array.from(webcrypto.getRandomValues(new Uint8Array(6)), (b) => CODE_ALPHABET[b % CODE_ALPHABET.length]).join("");
const randomToken = () => Buffer.from(webcrypto.getRandomValues(new Uint8Array(16))).toString("base64url");
const secret = (label) => `${label}-${randomToken()}`; // Unique text that must never leak

class Client {
  static async open(token = "") {
    const c = new Client();
    c.ctx = await request.newContext({ baseURL: BASE });
    c.token = token;
    return c;
  }
  async call(method, path, body) {
    const headers = { "Content-Type": "application/json" };
    if (this.token) headers["X-Player-Token"] = this.token;
    if (this.accountToken) headers["X-Account-Token"] = this.accountToken;
    const res = await this.ctx.fetch(path, { method, headers, data: body === undefined ? undefined : JSON.stringify(body) });
    const text = await res.text();
    let json = null;
    try { json = JSON.parse(text); } catch { /* not JSON */ }
    return { status: res.status(), text, json };
  }
  post(path, body = {}) { return this.call("POST", path, body); }
  get(path) { return this.call("GET", path); }
  close() { return this.ctx.dispose(); }
}

const clients = [];
async function client(token) { const c = await Client.open(token); clients.push(c); return c; }
test.after(async () => { await Promise.all(clients.map((c) => c.close())); });

/** A room with two players in it; returns the room path and both players' clients. */
async function room() {
  const a = await client();
  const made = await a.post("/api/rooms", { name: "Ana", pack_id: "icebreakers" });
  assert.equal(made.status, 201, made.text);
  a.token = made.json.token;
  const code = made.json.state.code;
  const b = await client();
  const joined = await b.post(`/api/rooms/${code}/join`, { name: "Ben" });
  assert.equal(joined.status, 200, joined.text);
  b.token = joined.json.token;
  return { code, path: `/api/rooms/${code}`, a, b };
}

// Every room route, with a body that would change something if it were accepted.
const ROOM_ROUTES = (qid) => [
  ["GET", "/state"],
  ["POST", "/answer", { answer: "intruder" }],
  ["POST", "/favorite", { id: qid }],
  ["POST", "/react", { id: qid, emoji: "🔥" }],
  ["POST", "/recap", {}],
  ["POST", "/restart", {}],
  ["POST", "/custom", { text: "Intruder question?" }],
  ["POST", "/draw", { skip: true }],
  ["POST", "/pack", { pack_id: "deep", draw_now: true }],
];

async function notFoundReply() {
  // What a room code that was never made looks like. Everything else must match it.
  const c = await client(randomToken());
  return c.get(`/api/rooms/${randomCode()}/state`);
}
function sameAs(actual, expected, label) {
  assert.equal(actual.status, expected.status, `${label}: status ${actual.status}, body ${actual.text}`);
  assert.deepEqual(actual.json, expected.json, `${label}: body differs`);
}
function stripVolatile(state) {
  const s = structuredClone(state);
  delete s.code; delete s.updated_at;
  if (s.current) for (const k of ["id", "text", "pack_name", "num"]) delete s.current[k];
  return s;
}

test("1. a partner's answer can't be fetched before the reveal", async () => {
  const { path, a, b } = await room();
  const before = (await b.get(path + "/state")).json;
  const hidden = secret("pre-reveal");
  assert.equal((await a.post(path + "/answer", { answer: hidden })).status, 200);
  const qid = before.current.id;
  const third = await client(randomToken());
  // Every route the partner (or anyone) can call before revealing must leave the text out.
  for (const [who, c] of [["partner", b], ["third client", third]]) {
    for (const [method, route, body] of [
      ["GET", "/state"], ["POST", "/favorite", { id: qid }], ["POST", "/favorite", { id: qid }],
      ["POST", "/pack", { pack_id: before.pack_id, draw_now: false }], ["POST", "/react", { id: qid, emoji: "🔥" }],
    ]) {
      const r = await c.call(method, path + route, body);
      assert(!r.text.includes(hidden), `${who} ${route} leaked the answer`);
    }
  }
  // "Partner locked" carries no content: the partner's view changes in that one flag only.
  const after = (await b.get(path + "/state")).json;
  assert.equal(after.current.partner_submitted, true);
  assert.equal(after.current.partner_answer, null);
  const strip = (s) => { const o = structuredClone(s); delete o.updated_at; delete o.current.partner_submitted; return o; };
  assert.deepEqual(strip(after), strip(before));
});

test("2. a third client can't follow a room's updates", async () => {
  const { code, path, a } = await room();
  const missing = await notFoundReply();
  const other = await room(); // A real token, but for a different room
  const cases = [
    ["no token", await client("")],
    ["made-up token", await client(randomToken())],
    ["another room's token", await client(other.a.token)],
  ];
  await a.post(path + "/answer", { answer: secret("updates") });
  for (const [label, c] of cases) sameAs(await c.get(path + "/state"), missing, label);
  // Knowing the code doesn't let a third person in, and gives the same answer as a wrong code.
  sameAs(await (await client()).post(`/api/rooms/${code}/join`, { name: "Eve" }), missing, "join a full room");
});

test.skip("3. reading an unmatched vibe-check tag (no vibe check yet; the matched-only rule is tested in tests/access_test.py and tests/round_rules_test.py)");

test.skip("4. expired or altered voice-note link (no voice notes yet; they will need private storage with short-lived signed links)");

test("5. one room's token can't read or change another room", async () => {
  const one = await room();
  const two = await room();
  const theirs = secret("cross-room");
  await two.a.post(two.path + "/answer", { answer: theirs });
  const twoBefore = (await two.b.get(two.path + "/state")).json;
  const missing = await notFoundReply();
  for (const intruder of [one.a, one.b]) {
    for (const [method, route, body] of ROOM_ROUTES(twoBefore.current.id)) {
      const r = await intruder.call(method, two.path + route, body);
      sameAs(r, missing, `${method} ${route}`);
      assert(!r.text.includes(theirs));
    }
  }
  // Nothing in the other room changed.
  assert.deepEqual((await two.b.get(two.path + "/state")).json, twoBefore);
});

test("6. deleting an account removes its sign-in, passkey and saved rounds", async (t) => {
  const phone = await new FakePhone(-7, ORIGIN).init();
  const c = await client();
  const opts = await c.post("/api/account/register/options", { name: "Del" });
  assert.equal(opts.status, 200, opts.text);
  const reg = await c.post("/api/account/register", phone.register(opts.json));
  assert.equal(reg.status, 201, reg.text);
  c.accountToken = reg.json.token;
  const kept = secret("saved");
  const saved = await c.post("/api/account/games", { code: "K7M9PQ", round: 1, partner: "Jo", items: [{ text: "Q?", my_answer: kept, partner_answer: "theirs" }] });
  assert.equal(saved.status, 200, saved.text);
  const gameId = saved.json.id;
  assert.equal((await c.post("/api/account/delete", {})).status, 200);
  assert.equal((await c.get("/api/account")).status, 401, "session still works");
  const game = await c.get(`/api/account/games/${gameId}`);
  assert.notEqual(game.status, 200);
  assert(!game.text.includes(kept));
  // The passkey is gone: signing in with it looks exactly like a passkey never seen here.
  const tryLogin = async (p) => {
    const o = await (await client()).post("/api/account/login/options", {});
    return (await client()).post("/api/account/login", await p.login(o.json));
  };
  const stranger = await new FakePhone(-7, ORIGIN).init();
  stranger.userHandle = phone.userHandle;
  sameAs(await tryLogin(phone), await tryLogin(stranger), "deleted passkey");
  t.diagnostic("Room rows, logs and analytics are checked in tests/access_test.py. Not built yet: a 'deleted by partner' mark on a partner's saved copy (plan Phase 2).");
});

test.skip("7. a blocked user in a match, invite, nudge or room (no blocking, matching, invites to strangers or nudges yet)");

test("8. one player skipping looks exactly like both skipping", async () => {
  // Room X: Ana locks an answer, then Ben skips. Room Y: nobody answers, Ben skips.
  const x = await room();
  const y = await room();
  const dropped = secret("skipped");
  await x.a.post(x.path + "/answer", { answer: dropped });
  const xSkip = await x.b.post(x.path + "/draw", { skip: true });
  const ySkip = await y.b.post(y.path + "/draw", { skip: true });
  assert.equal(xSkip.status, 200); assert.equal(ySkip.status, 200);
  assert.deepEqual(stripVolatile(xSkip.json), stripVolatile(ySkip.json), "skipper's reply differs");
  for (const who of ["a", "b"]) {
    const sx = await x[who].get(x.path + "/state");
    const sy = await y[who].get(y.path + "/state");
    assert(!sx.text.includes(dropped), `${who} still sees the skipped answer`);
    assert.deepEqual(stripVolatile(sx.json), stripVolatile(sy.json), `${who}'s view differs`);
  }
});

test("9. answers don't reveal which room codes or passkeys exist", async () => {
  const { code, a } = await room();
  const missing = await notFoundReply();
  const c = await client(randomToken());
  sameAs(await c.get(`/api/rooms/${code}/state`), missing, "real code, wrong token");
  sameAs(await c.get(`/api/rooms/${code.toLowerCase()}/state`), missing, "real code in lower case, wrong token");
  sameAs(await c.get("/api/rooms/BAD!!/state"), missing, "malformed code");
  const missingJoin = await (await client()).post(`/api/rooms/${randomCode()}/join`, { name: "Eve" });
  assert.equal(missingJoin.status, 404);
  sameAs(await (await client()).post(`/api/rooms/${code}/join`, { name: "Eve" }), missingJoin, "join a full room");
  sameAs(await (await client()).post("/api/rooms/BAD!!/join", { name: "Eve" }), missingJoin, "join a malformed code");
  assert.equal((await a.get(`/api/rooms/${code}/state`)).status, 200, "the real player still gets in");
  // Passkeys: one we know with a broken signature vs one never seen.
  const known = await new FakePhone(-7, ORIGIN).init();
  const reg = await client();
  const o = await reg.post("/api/account/register/options", { name: "Known" });
  assert.equal((await reg.post("/api/account/register", known.register(o.json))).status, 201);
  const loginWith = async (p, over) => {
    const lo = await (await client()).post("/api/account/login/options", {});
    return (await client()).post("/api/account/login", await p.login(lo.json, over));
  };
  const unknown = await new FakePhone(-7, ORIGIN).init();
  unknown.userHandle = known.userHandle;
  sameAs(await loginWith(known, { tamper: true }), await loginWith(unknown), "known passkey, bad signature");
});

test("10. a third client can't read a revealed answer", async () => {
  const { path, a, b } = await room();
  const fromA = secret("revealed-a"), fromB = secret("revealed-b");
  await a.post(path + "/answer", { answer: fromA });
  const reveal = await b.post(path + "/answer", { answer: fromB });
  assert.equal(reveal.json.current.revealed, true);
  assert.equal(reveal.json.current.partner_answer, fromA);
  const missing = await notFoundReply();
  const other = await room();
  for (const [label, c] of [["no token", await client("")], ["made-up token", await client(randomToken())], ["another room's token", await client(other.b.token)]]) {
    const r = await c.get(path + "/state");
    sameAs(r, missing, label);
    assert(!r.text.includes(fromA) && !r.text.includes(fromB));
  }
  // The answers stay out of the history for outsiders too, after the next draw.
  await a.post(path + "/draw", {});
  const r = await (await client(other.a.token)).get(path + "/state");
  sameAs(r, missing, "after the draw");
});

test("two players locking at the same moment: no answer lost, one reveal, locked answers stay put", async () => {
  const { path, a, b } = await room();
  for (let n = 0; n < 10; n++) {
    const ansA = `a${n}-${randomToken()}`, ansB = `b${n}-${randomToken()}`;
    // Each player locks twice at once (a double tap), and both players at the same moment.
    const results = await Promise.all([
      a.post(path + "/answer", { answer: ansA }), b.post(path + "/answer", { answer: ansB }),
      a.post(path + "/answer", { answer: ansA }), b.post(path + "/answer", { answer: ansB }),
    ]);
    for (const r of results) assert.equal(r.status, 200, r.text);
    const sa = (await a.get(path + "/state")).json.current, sb = (await b.get(path + "/state")).json.current;
    assert.equal(sa.revealed, true); assert.equal(sb.revealed, true);
    assert.deepEqual([sa.my_answer, sa.partner_answer], [ansA, ansB]);
    assert.deepEqual([sb.my_answer, sb.partner_answer], [ansB, ansA]);
    // A different answer after locking is refused, and the locked one stays.
    assert.equal((await a.post(path + "/answer", { answer: "changed my mind" })).status, 409);
    assert.equal((await b.get(path + "/state")).json.current.partner_answer, ansA);
    assert.equal((await a.post(path + "/draw", {})).status, 200);
  }
});

test("a locked answer can't be changed before the reveal", async () => {
  const { path, a, b } = await room();
  const first = secret("first");
  assert.equal((await a.post(path + "/answer", { answer: first })).status, 200);
  const change = await a.post(path + "/answer", { answer: "something else" });
  assert.equal(change.status, 409, change.text);
  assert.equal((await a.post(path + "/answer", { answer: first })).status, 200, "sending the same answer again is fine");
  await b.post(path + "/answer", { answer: "b" });
  assert.equal((await b.get(path + "/state")).json.current.partner_answer, first);
});
