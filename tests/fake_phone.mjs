// A pretend phone that makes and uses passkeys, for tests. No real authenticator needed.
import { webcrypto as c, createHash } from "node:crypto";
const sha = (b) => createHash("sha256").update(b).digest();
export const b64u = (b) => Buffer.from(b).toString("base64url");

export function cbor(v) {
  const head = (major, n) => n < 24 ? Buffer.from([major << 5 | n]) : n < 256 ? Buffer.from([major << 5 | 24, n])
    : n < 65536 ? Buffer.from([major << 5 | 25, n >> 8, n & 255]) : Buffer.concat([Buffer.from([major << 5 | 26]), Buffer.from([n >>> 24, n >> 16 & 255, n >> 8 & 255, n & 255])]);
  if (typeof v === "number") return v >= 0 ? head(0, v) : head(1, -1 - v);
  if (Buffer.isBuffer(v) || v instanceof Uint8Array) return Buffer.concat([head(2, v.length), Buffer.from(v)]);
  if (typeof v === "string") { const b = Buffer.from(v); return Buffer.concat([head(3, b.length), b]); }
  if (v instanceof Map) return Buffer.concat([head(5, v.size), ...[...v].flatMap(([k, x]) => [cbor(k), cbor(x)])]);
  throw new Error("cbor type");
}
function der(raw) {
  const enc = (b) => { let i = 0; while (i < b.length - 1 && b[i] === 0) i++; b = b.slice(i); if (b[0] & 0x80) b = Buffer.concat([Buffer.from([0]), b]); return Buffer.concat([Buffer.from([2, b.length]), b]); };
  const r = enc(Buffer.from(raw.slice(0, 32))), s = enc(Buffer.from(raw.slice(32)));
  return Buffer.concat([Buffer.from([0x30, r.length + s.length]), r, s]);
}
export class FakePhone {
  constructor(alg, origin) { this.alg = alg; this.origin = origin; this.count = 0; }
  async init() {
    this.credId = c.getRandomValues(new Uint8Array(32));
    if (this.alg === -7) {
      this.keys = await c.subtle.generateKey({ name: "ECDSA", namedCurve: "P-256" }, true, ["sign"]);
      const j = await c.subtle.exportKey("jwk", this.keys.publicKey);
      this.cose = new Map([[1, 2], [3, -7], [-1, 1], [-2, Buffer.from(j.x, "base64url")], [-3, Buffer.from(j.y, "base64url")]]);
    } else {
      this.keys = await c.subtle.generateKey({ name: "RSASSA-PKCS1-v1_5", modulusLength: 2048, publicExponent: new Uint8Array([1, 0, 1]), hash: "SHA-256" }, true, ["sign"]);
      const j = await c.subtle.exportKey("jwk", this.keys.publicKey);
      this.cose = new Map([[1, 3], [3, -257], [-1, Buffer.from(j.n, "base64url")], [-2, Buffer.from(j.e, "base64url")]]);
    }
    return this;
  }
  register(opts, over = {}) {
    this.userHandle = opts.user.id;
    const cdj = Buffer.from(JSON.stringify({ type: "webauthn.create", challenge: opts.challenge, origin: over.origin || this.origin }));
    const flags = over.flags ?? 0x45;
    const auth = Buffer.concat([sha(over.rpId || opts.rp.id), Buffer.from([flags]), Buffer.alloc(4), Buffer.alloc(16),
      Buffer.from([0, this.credId.length]), this.credId, cbor(this.cose)]);
    const att = cbor(new Map([["fmt", "none"], ["attStmt", new Map()], ["authData", auth]]));
    return { challenge: opts.challenge, credential: { id: b64u(this.credId), clientDataJSON: b64u(cdj), attestationObject: b64u(att) } };
  }
  async login(opts, over = {}) {
    this.count += over.countStep ?? 1;
    const cdj = Buffer.from(JSON.stringify({ type: "webauthn.get", challenge: opts.challenge, origin: over.origin || this.origin }));
    const cnt = Buffer.alloc(4); cnt.writeUInt32BE(over.count ?? this.count);
    const auth = Buffer.concat([sha(opts.rpId), Buffer.from([over.flags ?? 0x05]), cnt]);
    const msg = Buffer.concat([auth, sha(cdj)]);
    let sig;
    if (this.alg === -7) sig = der(new Uint8Array(await c.subtle.sign({ name: "ECDSA", hash: "SHA-256" }, this.keys.privateKey, msg)));
    else sig = Buffer.from(await c.subtle.sign({ name: "RSASSA-PKCS1-v1_5" }, this.keys.privateKey, msg));
    if (over.tamper) sig[sig.length - 1] ^= 1;
    return { challenge: opts.challenge, credential: { id: b64u(this.credId), clientDataJSON: b64u(cdj), authenticatorData: b64u(auth), signature: b64u(sig), userHandle: over.userHandle ?? this.userHandle } };
  }
}
