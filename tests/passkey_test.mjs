// Passkey sign-in test: plays a fake phone against a running copy of the game.
// Usage: node tests/passkey_test.mjs http://localhost:5000
import assert from "node:assert";
import { FakePhone, b64u } from "./fake_phone.mjs";
const BASE = process.argv[2] || "http://localhost:5055";
const origin = new URL(BASE).origin, rpId = new URL(BASE).hostname;

async function call(path, body, token, method = "POST") {
  const headers = { "Content-Type": "application/json" };
  if (token) headers["X-Account-Token"] = token;
  const res = await fetch(BASE + path, { method, headers, body: method === "GET" ? undefined : JSON.stringify(body || {}) });
  if (res.status === 429) {
    // The game allows 20 sign-in starts a minute per visitor; this test needs more, so wait.
    console.log("  (waiting a minute for the per-visitor limit)");
    await new Promise((r) => setTimeout(r, 61000));
    return call(path, body, token, method);
  }
  return { status: res.status, data: await res.json().catch(() => ({})) };
}

async function registered(alg, name) {
  const phone = await new FakePhone(alg, origin).init();
  const o = await call("/api/account/register/options", { name });
  assert.strictEqual(o.status, 200, JSON.stringify(o.data));
  assert.strictEqual(o.data.rp.id, rpId);
  const r = await call("/api/account/register", phone.register(o.data));
  assert.strictEqual(r.status, 201, JSON.stringify(r.data));
  assert.strictEqual(r.data.account.name, name);
  return { phone, token: r.data.token };
}
async function tryLogin(phone, over) {
  const o = await call("/api/account/login/options", {});
  assert.strictEqual(o.status, 200);
  return call("/api/account/login", await phone.login(o.data, over));
}

for (const alg of [-7, -257]) {
  const { phone, token } = await registered(alg, alg === -7 ? "Alex" : "Win");
  let me = await call("/api/account", null, token, "GET");
  assert.strictEqual(me.status, 200); assert.deepStrictEqual(me.data.games, []);
  // Log out, then sign back in with the passkey
  assert.strictEqual((await call("/api/account/logout", {}, token)).status, 200);
  assert.strictEqual((await call("/api/account", null, token, "GET")).status, 401, "logged-out token must fail");
  const li = await tryLogin(phone);
  assert.strictEqual(li.status, 200, JSON.stringify(li.data));
  // Refusals
  assert.strictEqual((await tryLogin(phone, { tamper: true })).status, 400, "tampered signature");
  assert.strictEqual((await tryLogin(phone, { origin: "https://evil.example" })).status, 400, "wrong origin");
  assert.strictEqual((await tryLogin(phone, { flags: 0x01 })).status, 400, "not verified");
  assert.strictEqual((await tryLogin(phone, { count: 1 })).status, 400, "counter went backwards");
  assert.strictEqual((await tryLogin(phone, { userHandle: b64u(Buffer.alloc(16, 7)) })).status, 400, "wrong user handle");
  // Replaying a used challenge fails
  const o = await call("/api/account/login/options", {});
  const body = await phone.login(o.data);
  assert.strictEqual((await call("/api/account/login", body)).status, 200);
  assert.strictEqual((await call("/api/account/login", body)).status, 400, "replay");
  console.log(`alg ${alg}: register, sign in, and 6 refusals OK`);
}

// Registration refusals
{
  const phone = await new FakePhone(-7, origin).init();
  let o = await call("/api/account/register/options", { name: "Eve" });
  assert.strictEqual((await call("/api/account/register", phone.register(o.data, { origin: "https://evil.example" }))).status, 400);
  o = await call("/api/account/register/options", { name: "Eve" });
  assert.strictEqual((await call("/api/account/register", phone.register(o.data, { rpId: "evil.example" }))).status, 400);
  o = await call("/api/account/register/options", { name: "Eve" });
  assert.strictEqual((await call("/api/account/register", phone.register(o.data, { flags: 0x41 }))).status, 400, "no UV");
  o = await call("/api/account/register/options", { name: "" });
  assert.strictEqual(o.status, 400, "empty name");
  // Same passkey twice
  o = await call("/api/account/register/options", { name: "Dup" });
  assert.strictEqual((await call("/api/account/register", phone.register(o.data))).status, 201);
  o = await call("/api/account/register/options", { name: "Dup" });
  assert.strictEqual((await call("/api/account/register", phone.register(o.data))).status, 400, "duplicate passkey");
  console.log("registration refusals OK");
}

// Saved games, room memory, deletion
{
  const { phone, token } = await registered(-7, "Sam");
  const items = Array.from({ length: 21 }, (_, i) => ({ text: `Question ${i}?`, my_answer: "a".repeat(500), partner_answer: "b".repeat(500), favorite: i === 3 }));
  let r = await call("/api/account/games", { code: "K7M9PQ", round: 1, me: "Sam", partner: "Jo", items }, token);
  assert.strictEqual(r.status, 200, JSON.stringify(r.data));
  assert.strictEqual(r.data.account.games.length, 1);
  assert.strictEqual(r.data.account.games[0].count, 21);
  assert.strictEqual(r.data.account.games[0].favorites, 1);
  // Saving the same round again replaces it
  items[5].favorite = true;
  r = await call("/api/account/games", { code: "K7M9PQ", round: 1, partner: "Jo", items }, token);
  assert.strictEqual(r.data.account.games.length, 1); assert.strictEqual(r.data.account.games[0].favorites, 2);
  const id = r.data.id;
  const g = await call(`/api/account/games/${id}`, null, token, "GET");
  assert.strictEqual(g.status, 200); assert.strictEqual(g.data.items.length, 21); assert.strictEqual(g.data.partner, "Jo");
  // Another account can't read it
  const other = await registered(-7, "Other");
  assert.strictEqual((await call(`/api/account/games/${id}`, null, other.token, "GET")).status, 404);
  assert.strictEqual((await call("/api/account/games", { code: "X", items }, null)).status, 401);
  // Room memory
  await call("/api/account/room", { code: "k7m9pq", token: "tok123" }, token);
  let me = await call("/api/account", null, token, "GET");
  assert.deepStrictEqual(me.data.room, { code: "K7M9PQ", token: "tok123" });
  await call("/api/account/room", {}, token);
  me = await call("/api/account", null, token, "GET");
  assert.strictEqual(me.data.room, null);
  // Delete a game, then the account
  r = await call(`/api/account/games/${id}/delete`, {}, token);
  assert.strictEqual(r.data.games.length, 0);
  assert.strictEqual((await call("/api/account/delete", {}, token)).status, 200);
  assert.strictEqual((await call("/api/account", null, token, "GET")).status, 401);
  assert.strictEqual((await tryLogin(phone)).status, 400, "deleted account can't sign in");
  console.log("saved games, room memory and deletion OK");
}
// Link preview tags
{
  const html = await (await fetch(BASE + "/")).text();
  assert(html.includes(`<meta property="og:image" content="${origin}/og.png" />`), "og:image");
  const png = await fetch(BASE + "/og.png");
  assert.strictEqual(png.headers.get("content-type"), "image/png");
  assert.strictEqual(Buffer.from(await png.arrayBuffer()).subarray(1, 4).toString(), "PNG");
  console.log("link preview OK");
}
console.log("PASSKEY E2E PASS");
