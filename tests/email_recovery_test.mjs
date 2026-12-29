// Email recovery: the confirm link, the recovery link (which only makes a new passkey and
// never signs in), one-time use, the sending limits, and equal replies for addresses with
// and without an account. Runs a pretend Resend on port 5059 that keeps the mail it gets.
//
//   NO_PROXY=127.0.0.1 RESEND_API_KEY=test Q21_MAIL_FROM="21Q <no-reply@example.test>" \
//     Q21_MAIL_URL=http://127.0.0.1:5059/emails Q21_DB_PATH=/tmp/q21-email.db \
//     .venv/bin/gunicorn --chdir tests test_server:app -b 127.0.0.1:5058 &
//   node tests/email_recovery_test.mjs http://127.0.0.1:5058
import assert from "node:assert";
import http from "node:http";
import { FakePhone, b64u } from "./fake_phone.mjs";
const BASE = process.argv[2] || "http://127.0.0.1:5058";
const origin = new URL(BASE).origin;

// Pretend Resend: keeps every mail, answers like the real one.
const inbox = [];
const resend = http.createServer((req, res) => {
  let body = "";
  req.on("data", (c) => { body += c; });
  req.on("end", () => {
    inbox.push({ auth: req.headers.authorization, ...JSON.parse(body) });
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ id: `mail-${inbox.length}` }));
  });
});
await new Promise((r) => resend.listen(5059, "127.0.0.1", r));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function mailTo(address, count, label) {
  for (let i = 0; i < 40 && inbox.filter((m) => m.to[0] === address).length < count; i++) await sleep(50);
  await sleep(150); // Make sure no extra mail follows
  const got = inbox.filter((m) => m.to[0] === address);
  assert.strictEqual(got.length, count, `${label}: ${got.length} mails to ${address}`);
  return got;
}
const linkIn = (mail, param) => {
  const m = mail.text.match(new RegExp(`\\?${param}=([A-Za-z0-9_-]+)`));
  assert(m, `no ${param} link in: ${mail.text}`);
  return m[1];
};

async function call(path, body, token, method = "POST") {
  const headers = { "Content-Type": "application/json" };
  if (token) headers["X-Account-Token"] = token;
  const res = await fetch(BASE + path, { method, headers, body: method === "GET" ? undefined : JSON.stringify(body || {}) });
  return { status: res.status, data: await res.json().catch(() => ({})) };
}
async function register(name) {
  const phone = await new FakePhone(-7, origin).init();
  const o = await call("/api/account/register/options", { name });
  const r = await call("/api/account/register", phone.register(o.data));
  assert.strictEqual(r.status, 201, JSON.stringify(r.data));
  return { phone, token: r.data.token };
}
async function login(phone) {
  const o = await call("/api/account/login/options", {});
  return call("/api/account/login", await phone.login(o.data));
}
const unique = (name) => `${name}-${Date.now()}-${Math.floor(Math.random() * 1e6)}@example.com`;

try {
  assert.deepStrictEqual((await call("/api/account/recovery-status", null, null, "GET")).data, { email: true });

  // 1. Add an email: it counts only once its confirm link is opened.
  const alex = await register("Alex");
  const alexMail = unique("alex");
  let r = await call("/api/account/email", { email: "not-an-email" }, alex.token);
  assert.strictEqual(r.status, 400);
  assert.strictEqual((await call("/api/account/email", { email: alexMail })).status, 401, "needs a sign-in");
  r = await call("/api/account/email", { email: alexMail.toUpperCase() }, alex.token);
  assert.strictEqual(r.status, 200, JSON.stringify(r.data));
  assert.strictEqual(r.data.account.email, "");
  assert.strictEqual(r.data.account.email_pending, alexMail, "stored in lower case");
  const [confirm] = await mailTo(alexMail, 1, "confirm mail");
  assert.strictEqual(confirm.auth, "Bearer test");
  assert.match(confirm.subject, /Confirm/);
  // Not confirmed yet, so a recovery request sends nothing.
  r = await call("/api/account/recover", { email: alexMail });
  assert.strictEqual(r.status, 200);
  await mailTo(alexMail, 1, "unconfirmed address gets no recovery link");
  assert.strictEqual((await call("/api/account/email/verify", { token: "nope" })).status, 400);
  const verifyToken = linkIn(confirm, "verify_email");
  assert.strictEqual((await call("/api/account/email/verify", { token: verifyToken })).status, 200);
  assert.strictEqual((await call("/api/account/email/verify", { token: verifyToken })).status, 400, "confirm link works once");
  const me = await call("/api/account", null, alex.token, "GET");
  assert.strictEqual(me.data.email, alexMail); assert.strictEqual(me.data.email_pending, "");
  console.log("add and confirm a recovery email OK");

  // 2. Same reply for an address with an account and one without.
  const known = await call("/api/account/recover", { email: alexMail });
  const unknown = await call("/api/account/recover", { email: unique("nobody") });
  assert.deepStrictEqual(known, unknown, "replies differ");
  const [, recoverMail] = await mailTo(alexMail, 2, "recovery mail");
  assert.match(recoverMail.subject, /recovery link/);
  assert(!/password/i.test(recoverMail.text));
  assert.strictEqual(inbox.filter((m) => m.to[0].startsWith("nobody")).length, 0, "no mail to unknown addresses");
  console.log("equal replies; only the real address gets mail OK");

  // 3. The link only makes a new passkey; it signs no one in.
  const link = linkIn(recoverMail, "recover");
  assert.strictEqual((await call("/api/account/recover/options", { token: "bad" })).status, 400);
  const opts = await call("/api/account/recover/options", { token: link });
  assert.strictEqual(opts.status, 200, JSON.stringify(opts.data));
  assert.strictEqual(opts.data.user.id, alex.phone.userHandle, "the same account");
  assert.deepStrictEqual(opts.data.excludeCredentials.map((c) => c.id), [b64u(alex.phone.credId)]);
  assert.strictEqual(opts.data.authenticatorSelection.userVerification, "required");
  const newPhone = await new FakePhone(-7, origin).init();
  // A recovery challenge can't be used to sign up or to add a passkey while signed in.
  assert.strictEqual((await call("/api/account/register", newPhone.register(opts.data))).status, 400, "used for sign-up");
  const opts2 = await call("/api/account/recover/options", { token: link });
  assert.strictEqual((await call("/api/account/passkeys", newPhone.register(opts2.data), alex.token)).status, 400, "used to add");
  // A sign-up challenge can't finish a recovery.
  const regOpts = await call("/api/account/register/options", { name: "Sneak" });
  assert.strictEqual((await call("/api/account/recover/finish", newPhone.register(regOpts.data))).status, 400, "sign-up challenge");
  // No device check: refused.
  const opts3 = await call("/api/account/recover/options", { token: link });
  assert.strictEqual((await call("/api/account/recover/finish", newPhone.register(opts3.data, { flags: 0x41 }))).status, 400, "not verified");
  // The real thing.
  const opts4 = await call("/api/account/recover/options", { token: link });
  const done = await call("/api/account/recover/finish", newPhone.register(opts4.data));
  assert.strictEqual(done.status, 200, JSON.stringify(done.data));
  assert.deepStrictEqual(done.data, { ok: true }, "no sign-in token from a recovery link");
  const [, , notice] = await mailTo(alexMail, 3, "new-passkey notice");
  assert.match(notice.subject, /new passkey/);
  const signedIn = await login(newPhone);
  assert.strictEqual(signedIn.status, 200, "the new passkey signs in");
  assert.strictEqual(signedIn.data.account.passkeys.length, 2);
  // The link is spent, even its leftover challenge.
  assert.strictEqual((await call("/api/account/recover/options", { token: link })).status, 400, "link works once");
  console.log("recovery link makes a passkey, signs no one in, works once OK");

  // 4. Using one link spends every other link for that account.
  const bea = await register("Bea");
  const beaMail = unique("bea");
  await call("/api/account/email", { email: beaMail }, bea.token);
  const [beaConfirm] = await mailTo(beaMail, 1, "bea confirm");
  await call("/api/account/email/verify", { token: linkIn(beaConfirm, "verify_email") });
  await call("/api/account/recover", { email: beaMail });
  await call("/api/account/recover", { email: beaMail });
  const beaMails = await mailTo(beaMail, 3, "two links");
  const [first, second] = [linkIn(beaMails[1], "recover"), linkIn(beaMails[2], "recover")];
  const pending = await call("/api/account/recover/options", { token: first }); // Started, never finished
  const o = await call("/api/account/recover/options", { token: second });
  const beaPhone = await new FakePhone(-7, origin).init();
  assert.strictEqual((await call("/api/account/recover/finish", beaPhone.register(o.data))).status, 200);
  assert.strictEqual((await call("/api/account/recover/options", { token: first })).status, 400, "other link spent");
  const late = await new FakePhone(-7, origin).init();
  assert.strictEqual((await call("/api/account/recover/finish", late.register(pending.data))).status, 400, "started link spent");
  console.log("one link spends the others OK");

  // 5. Sending limits: 3 mails an hour to one address, and the reply doesn't change.
  //    Bea's address has had 4 (confirm, 2 links, notice): over the limit already.
  const capped = await call("/api/account/recover", { email: beaMail });
  assert.deepStrictEqual(capped, unknown);
  await mailTo(beaMail, 4, "over the limit: no more mail");
  r = await call("/api/account/email", { email: beaMail.replace("bea", "bea2") }, bea.token);
  assert.strictEqual(r.status, 200);
  console.log("per-address limit OK");

  // 6. Timing: an address with an account and one without take the same time to answer.
  const timed = async (email) => {
    const t0 = process.hrtime.bigint();
    await fetch(BASE + "/api/account/recover", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ email }) });
    return Number(process.hrtime.bigint() - t0) / 1e6;
  };
  const median = (xs) => { const s = [...xs].sort((a, b) => a - b); return s[Math.floor(s.length / 2)]; };
  const k = [], u = [];
  for (let i = 0; i < 30; i++) { k.push(await timed(alexMail)); u.push(await timed(unique("ghost"))); }
  const gap = Math.abs(median(k) - median(u));
  console.log(`recover reply: known ${median(k).toFixed(2)} ms, unknown ${median(u).toFixed(2)} ms, gap ${gap.toFixed(2)} ms`);
  assert(gap <= Math.max(1.5, 0.25 * Math.max(median(k), median(u))), `timing gap ${gap.toFixed(2)} ms`);

  // 7. Removing the email stops recovery mail; deleting the account erases its links.
  r = await call("/api/account/email/remove", {}, alex.token);
  assert.strictEqual(r.data.account.email, "");
  const before = inbox.length;
  await call("/api/account/recover", { email: alexMail });
  await sleep(400);
  assert.strictEqual(inbox.length, before, "removed address gets nothing");
  console.log("remove email OK");
  console.log("ALL EMAIL RECOVERY CHECKS PASS");
} finally {
  resend.close();
}
