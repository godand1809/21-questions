// Getting back in after losing a device: more than one passkey per account, the list of
// signed-in devices, signing out one or all of them, and equal answers (and timing) for
// passkeys the game knows and ones it doesn't. Plays fake phones against a running copy.
// Usage: node tests/recovery_test.mjs http://127.0.0.1:5055
import assert from "node:assert";
import { FakePhone, b64u } from "./fake_phone.mjs";
const BASE = process.argv[2] || "http://127.0.0.1:5055";
const origin = new URL(BASE).origin;
const IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_2 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.2 Mobile/15E148 Safari/604.1";
const PIXEL = "Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36";
const MAC = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36";

async function call(path, body, { token, ua, method = "POST" } = {}) {
  const headers = { "Content-Type": "application/json" };
  if (token) headers["X-Account-Token"] = token;
  if (ua) headers["User-Agent"] = ua;
  const res = await fetch(BASE + path, { method, headers, body: method === "GET" ? undefined : JSON.stringify(body || {}) });
  if (res.status === 429) {
    console.log("  (waiting a minute for the per-visitor limit)");
    await new Promise((r) => setTimeout(r, 61000));
    return call(path, body, { token, ua, method });
  }
  return { status: res.status, data: await res.json().catch(() => ({})) };
}
const me = (token) => call("/api/account", null, { token, method: "GET" });

async function register(name, ua = IPHONE) {
  const phone = await new FakePhone(-7, origin).init();
  const o = await call("/api/account/register/options", { name }, { ua });
  assert.strictEqual(o.status, 200, JSON.stringify(o.data));
  const r = await call("/api/account/register", phone.register(o.data), { ua });
  assert.strictEqual(r.status, 201, JSON.stringify(r.data));
  return { phone, token: r.data.token, account: r.data.account };
}
async function login(phone, ua, over) {
  const o = await call("/api/account/login/options", {}, { ua });
  return call("/api/account/login", await phone.login(o.data, over), { ua });
}
async function addPasskey(token, alg = -7, ua = PIXEL, over = {}) {
  const phone = await new FakePhone(alg, origin).init();
  const o = await call("/api/account/passkeys/options", {}, { token, ua });
  if (o.status !== 200) return { phone, res: o };
  // A new passkey for an existing account carries that account's id as its user handle.
  return { phone, opts: o.data, res: await call("/api/account/passkeys", phone.register(o.data, over), { token, ua }) };
}

// 1. One account, then a second passkey on another device.
const alex = await register("Alex", IPHONE);
assert.strictEqual(alex.account.passkeys.length, 1);
assert.strictEqual(alex.account.passkeys[0].label, "Safari on iPhone");
assert.strictEqual(alex.account.sessions.length, 1);
assert.strictEqual(alex.account.sessions[0].this_device, true);
const onlyId = alex.account.passkeys[0].id;
let r = await call("/api/account/passkeys/remove", { id: onlyId }, { token: alex.token });
assert.strictEqual(r.status, 400, "the only passkey can't be removed");
assert.match(r.data.error, /only passkey/);

assert.strictEqual((await call("/api/account/passkeys/options", {})).status, 401, "adding needs a sign-in");
const pixel = await addPasskey(alex.token, -7, PIXEL);
assert.strictEqual(pixel.res.status, 201, JSON.stringify(pixel.res.data));
assert.strictEqual(pixel.opts.user.id, alex.phone.userHandle, "same account id as the first passkey");
assert.deepStrictEqual(pixel.opts.excludeCredentials.map((c) => c.id), [b64u(alex.phone.credId)], "device skips passkeys already saved");
assert.strictEqual(pixel.opts.authenticatorSelection.userVerification, "required");
assert.deepStrictEqual(pixel.res.data.account.passkeys.map((p) => p.label), ["Safari on iPhone", "Chrome on Android phone"]);
const windows = await addPasskey(alex.token, -257, MAC); // An RS256 one too
assert.strictEqual(windows.res.status, 201, JSON.stringify(windows.res.data));
console.log("add a second and third passkey OK");

// 2. Refusals when adding.
{
  // The same passkey twice.
  const o = await call("/api/account/passkeys/options", {}, { token: alex.token });
  r = await call("/api/account/passkeys", pixel.phone.register(o.data), { token: alex.token });
  assert.strictEqual(r.status, 400, "same passkey twice");
  // A challenge made for another account can't add a passkey to this one.
  const bea = await register("Bea");
  const other = await new FakePhone(-7, origin).init();
  const beaOpts = await call("/api/account/passkeys/options", {}, { token: bea.token });
  r = await call("/api/account/passkeys", other.register(beaOpts.data), { token: alex.token });
  assert.strictEqual(r.status, 400, "another account's challenge");
  // A sign-up challenge can't be used to add a passkey.
  const regOpts = await call("/api/account/register/options", { name: "Sneak" });
  r = await call("/api/account/passkeys", other.register(regOpts.data), { token: alex.token });
  assert.strictEqual(r.status, 400, "sign-up challenge");
  // No fingerprint, face or PIN check on the device.
  let a = await addPasskey(alex.token, -7, PIXEL, { flags: 0x41 });
  assert.strictEqual(a.res.status, 400, "not verified");
  a = await addPasskey(alex.token, -7, PIXEL, { origin: "https://evil.example" });
  assert.strictEqual(a.res.status, 400, "wrong site");
  // A used challenge can't be used again.
  const fresh = await new FakePhone(-7, origin).init();
  const o2 = await call("/api/account/passkeys/options", {}, { token: alex.token });
  const body = fresh.register(o2.data);
  assert.strictEqual((await call("/api/account/passkeys", body, { token: alex.token })).status, 201);
  assert.strictEqual((await call("/api/account/passkeys", body, { token: alex.token })).status, 400, "replay");
  // Signed out between start and finish.
  const o3 = await call("/api/account/passkeys/options", {}, { token: bea.token });
  assert.strictEqual((await call("/api/account/passkeys", other.register(o3.data))).status, 401, "no sign-in at finish");
  // Bea can't touch Alex's passkeys or devices.
  const alexNow = (await me(alex.token)).data;
  r = await call("/api/account/passkeys/remove", { id: alexNow.passkeys[1].id }, { token: bea.token });
  assert.strictEqual(r.status, 404, "another account's passkey");
  r = await call("/api/account/sessions/revoke", { id: alexNow.sessions[0].id }, { token: bea.token });
  assert.strictEqual(r.status, 404, "another account's device");
  assert.strictEqual((await me(alex.token)).status, 200);
  console.log("7 add refusals and 2 cross-account refusals OK");
}

// 3. Lost the iPhone: sign in on the Pixel, see the devices, remove the iPhone's passkey.
{
  const pix = await login(pixel.phone, PIXEL);
  assert.strictEqual(pix.status, 200, JSON.stringify(pix.data));
  const devices = pix.data.account.sessions;
  assert.strictEqual(devices.length, 2);
  assert.deepStrictEqual(devices.map((d) => d.this_device), [true, false]);
  assert.deepStrictEqual(devices.map((d) => d.label), ["Chrome on Android phone", "Safari on iPhone"]);
  const iphonePasskey = pix.data.account.passkeys.find((p) => p.label === "Safari on iPhone");
  r = await call("/api/account/passkeys/remove", { id: iphonePasskey.id }, { token: pix.data.token });
  assert.strictEqual(r.status, 200, JSON.stringify(r.data));
  assert.strictEqual(r.data.signed_out, false);
  assert.strictEqual((await me(alex.token)).status, 401, "the lost iPhone is signed out");
  assert.strictEqual((await login(alex.phone, IPHONE)).status, 400, "the removed passkey no longer signs in");
  assert.strictEqual((await me(pix.data.token)).status, 200, "the Pixel stays signed in");
  // Removing the passkey this device signed in with signs this device out too.
  const mac = await login(windows.phone, MAC);
  assert.strictEqual(mac.status, 200, JSON.stringify(mac.data));
  const macPasskey = mac.data.account.passkeys.find((p) => p.label === "Chrome on Mac");
  r = await call("/api/account/passkeys/remove", { id: macPasskey.id }, { token: mac.data.token });
  assert.deepStrictEqual(r.data, { ok: true, signed_out: true });
  assert.strictEqual((await me(mac.data.token)).status, 401);
  console.log("lost device: remove its passkey, it's signed out OK");

  // 4. Sign out one device, every other device, then everywhere.
  const second = await login(pixel.phone, MAC);
  const third = await login(pixel.phone, IPHONE);
  let list = (await me(pix.data.token)).data.sessions;
  assert.strictEqual(list.length, 3);
  const secondId = (await me(second.data.token)).data.sessions.find((d) => d.this_device).id;
  r = await call("/api/account/sessions/revoke", { id: secondId }, { token: pix.data.token });
  assert.strictEqual(r.status, 200); assert.strictEqual(r.data.signed_out, false);
  assert.strictEqual((await me(second.data.token)).status, 401, "one device signed out");
  assert.strictEqual((await me(third.data.token)).status, 200);
  r = await call("/api/account/sessions/revoke", { id: secondId }, { token: pix.data.token });
  assert.strictEqual(r.status, 404, "already signed out");
  r = await call("/api/account/sessions/revoke-all", { keep_this: true }, { token: pix.data.token });
  assert.strictEqual(r.status, 200); assert.strictEqual(r.data.account.sessions.length, 1);
  assert.strictEqual((await me(third.data.token)).status, 401, "every other device signed out");
  assert.strictEqual((await me(pix.data.token)).status, 200, "this device stays");
  r = await call("/api/account/sessions/revoke-all", { keep_this: false }, { token: pix.data.token });
  assert.deepStrictEqual(r.data, { ok: true, signed_out: true });
  assert.strictEqual((await me(pix.data.token)).status, 401, "signed out everywhere");
  // The passkeys still work after signing out everywhere.
  const back = await login(pixel.phone, PIXEL);
  assert.strictEqual(back.status, 200);
  // No full browser string is kept or shown, only the short label.
  assert(!JSON.stringify(back.data).includes("AppleWebKit"));
  console.log("sign out one, everywhere else, everywhere OK");

  // 5. At most 10 passkeys.
  let count = back.data.account.passkeys.length;
  while (count < 10) {
    const a = await addPasskey(back.data.token);
    assert.strictEqual(a.res.status, 201, JSON.stringify(a.res.data));
    count = a.res.data.account.passkeys.length;
  }
  const over = await call("/api/account/passkeys/options", {}, { token: back.data.token });
  assert.strictEqual(over.status, 400, "an 11th passkey");
  console.log("10-passkey limit OK");
}

// 6. A passkey the game knows (bad signature) and one it has never seen: same reply, same time.
{
  const known = await register("Timer");
  const unknown = await new FakePhone(-7, origin).init();
  unknown.userHandle = known.phone.userHandle;
  const a = await login(known.phone, IPHONE, { tamper: true });
  const b = await login(unknown, IPHONE);
  assert.deepStrictEqual([a.status, a.data], [b.status, b.data], "same reply");
  // Time only the final step (the options call is the same for both).
  const timed = async (phone, over) => {
    const o = await call("/api/account/login/options", {});
    const body = JSON.stringify(await phone.login(o.data, over));
    const t0 = process.hrtime.bigint();
    await fetch(BASE + "/api/account/login", { method: "POST", headers: { "Content-Type": "application/json" }, body });
    return Number(process.hrtime.bigint() - t0) / 1e6;
  };
  const median = (xs) => { const s = [...xs].sort((x, y) => x - y); return s[Math.floor(s.length / 2)]; };
  const knownTimes = [], unknownTimes = [];
  for (let i = 0; i < 40; i++) {
    knownTimes.push(await timed(known.phone, { tamper: true }));
    unknownTimes.push(await timed(unknown));
  }
  const mk = median(knownTimes), mu = median(unknownTimes);
  const gap = Math.abs(mk - mu);
  console.log(`refusal time: known passkey ${mk.toFixed(2)} ms, unknown ${mu.toFixed(2)} ms, gap ${gap.toFixed(2)} ms`);
  assert(gap <= Math.max(1.5, 0.25 * Math.max(mk, mu)), `timing gap ${gap.toFixed(2)} ms`);
  console.log("equal reply and timing OK");
}
console.log("ALL RECOVERY CHECKS PASS");
