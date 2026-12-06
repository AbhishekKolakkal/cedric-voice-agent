// node --experimental-strip-types --test lib/gate.test.ts
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  TURNSTILE_VERIFY, checkRequest, clientIp, codeMatches, gateConfig, memoryLimiter, publicConfig,
  upstashLimiter, verifyTurnstile, type FetchLike,
} from "./gate.ts";

const IP = "203.0.113.7";
const noFetch: FetchLike = async () => { throw new Error("no network in tests"); };

function turnstileFetch(pass: boolean, seen: string[] = []): FetchLike {
  return async (url, init) => {
    seen.push(`${url} ${init.body}`);
    return { ok: true, status: 200, json: async () => ({ success: pass }) };
  };
}

test("config: unset = open; publicConfig never exposes secrets", () => {
  const open = gateConfig({});
  assert.equal(open.accessCode, null);
  assert.equal(open.turnstileSecret, null);
  assert.equal(open.redis, null);
  assert.equal(open.sessionsPerHour, 5);
  assert.deepEqual(publicConfig(open), { needsCode: false, turnstileSiteKey: null });
  const full = gateConfig({ DEMO_ACCESS_CODE: " s3cret ", TURNSTILE_SITE_KEY: "site", TURNSTILE_SECRET_KEY: "sec",
                            KV_REST_API_URL: "https://x.upstash.io/", KV_REST_API_TOKEN: "t",
                            RATE_LIMIT_SESSIONS_PER_HOUR: "3", VERCEL: "1" });
  assert.equal(full.accessCode, "s3cret");
  assert.deepEqual(full.redis, { url: "https://x.upstash.io", token: "t" });
  assert.equal(full.sessionsPerHour, 3);
  const pub = publicConfig(full);
  assert.deepEqual(pub, { needsCode: true, turnstileSiteKey: "site" });
  assert.ok(!JSON.stringify(pub).includes("s3cret") && !JSON.stringify(pub).includes("sec\""));
  // a site key without its secret is not shown (the server could not verify it)
  assert.equal(publicConfig(gateConfig({ TURNSTILE_SITE_KEY: "site" })).turnstileSiteKey, null);
  assert.equal(gateConfig({ RATE_LIMIT_SESSIONS_PER_HOUR: "0" }).sessionsPerHour, Infinity);   // off
  assert.equal(gateConfig({ RATE_LIMIT_SESSIONS_PER_HOUR: "" }).sessionsPerHour, 5);
  assert.equal(gateConfig({ RATE_LIMIT_SESSIONS_PER_HOUR: "lots" }).sessionsPerHour, 5);
});

test("access code: exact match only, any type/length safe", () => {
  assert.ok(codeMatches("s3cret", "s3cret"));
  assert.ok(codeMatches("  s3cret ", "s3cret"));            // pasted with spaces
  assert.ok(!codeMatches("S3cret", "s3cret"));
  assert.ok(!codeMatches("s3cret-and-more", "s3cret"));
  assert.ok(!codeMatches("", "s3cret"));
  assert.ok(!codeMatches(undefined, "s3cret"));
  assert.ok(!codeMatches(12345, "12345"));
});

test("turnstile: posts secret, token and IP; any failure is a no", async () => {
  const seen: string[] = [];
  assert.equal(await verifyTurnstile("tok", "sec", IP, turnstileFetch(true, seen)), true);
  assert.ok(seen[0].startsWith(TURNSTILE_VERIFY));
  assert.match(seen[0], /secret=sec&response=tok&remoteip=203\.0\.113\.7/);
  assert.equal(await verifyTurnstile("tok", "sec", IP, turnstileFetch(false)), false);
  assert.equal(await verifyTurnstile("", "sec", IP, turnstileFetch(true)), false);
  assert.equal(await verifyTurnstile(undefined, "sec", IP, turnstileFetch(true)), false);
  assert.equal(await verifyTurnstile("tok", "sec", IP, noFetch), false);          // Cloudflare unreachable
});

test("clientIp prefers x-real-ip, then the first x-forwarded-for", () => {
  const h = (o: Record<string, string>) => ({ get: (n: string) => o[n] ?? null });
  assert.equal(clientIp(h({ "x-real-ip": "1.1.1.1", "x-forwarded-for": "2.2.2.2" })), "1.1.1.1");
  assert.equal(clientIp(h({ "x-forwarded-for": "2.2.2.2, 10.0.0.1" })), "2.2.2.2");
  assert.equal(clientIp(h({})), "unknown");
});

test("no settings: every request passes", async () => {
  const d = await checkRequest({}, IP, gateConfig({}), { limiter: memoryLimiter(), fetchImpl: noFetch });
  assert.deepEqual(d, { ok: true });
});

test("access code required, wrong and right", async () => {
  const cfg = gateConfig({ DEMO_ACCESS_CODE: "open-sesame" });
  const deps = { limiter: memoryLimiter(), fetchImpl: noFetch };
  assert.deepEqual(await checkRequest({}, IP, cfg, deps),
                   { ok: false, status: 401, error: "Please enter the access code.", code: "code" });
  const wrong = await checkRequest({ accessCode: "nope" }, IP, cfg, deps);
  assert.equal(wrong.ok, false);
  assert.equal(!wrong.ok && wrong.status, 403);
  assert.deepEqual(await checkRequest({ accessCode: "open-sesame" }, IP, cfg, deps), { ok: true });
});

test("bot check required when the secret is set", async () => {
  const cfg = gateConfig({ TURNSTILE_SECRET_KEY: "sec", TURNSTILE_SITE_KEY: "site" });
  const bad = await checkRequest({ turnstileToken: "t" }, IP, cfg, { limiter: memoryLimiter(), fetchImpl: turnstileFetch(false) });
  assert.equal(!bad.ok && bad.code, "bot");
  const good = await checkRequest({ turnstileToken: "t" }, IP, cfg, { limiter: memoryLimiter(), fetchImpl: turnstileFetch(true) });
  assert.deepEqual(good, { ok: true });
});

test("5 sessions per IP and hour; the next hour is free again; other IPs unaffected", async () => {
  let now = Date.UTC(2026, 11, 6, 10, 0, 0);
  const limiter = memoryLimiter(() => now);
  const cfg = gateConfig({});
  const deps = { limiter, fetchImpl: noFetch };
  const results = [];
  for (let i = 0; i < 7; i++) results.push((await checkRequest({}, IP, cfg, deps)).ok);
  assert.deepEqual(results, [true, true, true, true, true, false, false]);
  const d = await checkRequest({}, IP, cfg, deps);
  assert.equal(!d.ok && d.status, 429);
  assert.equal((await checkRequest({}, "198.51.100.1", cfg, deps)).ok, true);
  now += 3600 * 1000;
  assert.equal((await checkRequest({}, IP, cfg, deps)).ok, true);
});

test("wrong codes are limited separately and don't use up sessions", async () => {
  const cfg = gateConfig({ DEMO_ACCESS_CODE: "right" });
  const deps = { limiter: memoryLimiter(), fetchImpl: noFetch };
  for (let i = 0; i < 4; i++) assert.equal((await checkRequest({ accessCode: "x" }, IP, cfg, deps)).ok, false);
  assert.equal((await checkRequest({ accessCode: "right" }, IP, cfg, deps)).ok, true);   // still allowed
  for (let i = 0; i < 6; i++) await checkRequest({ accessCode: "x" }, IP, cfg, deps);
  const blocked = await checkRequest({ accessCode: "right" }, IP, cfg, deps);           // 10 failures: locked out
  assert.equal(!blocked.ok && blocked.code, "tooManyFailures");
});

test("upstash limiter: INCR + EXPIRE in one pipeline, per hour key", async () => {
  const calls: { url: string; auth: string; body: unknown }[] = [];
  let n = 0;
  const fake: FetchLike = async (url, init) => {
    const body = JSON.parse(init.body);
    calls.push({ url, auth: init.headers.Authorization, body });
    const result = body[0][0] === "INCR" ? [{ result: ++n }, { result: 1 }] : [{ result: n ? String(n) : null }];
    return { ok: true, status: 200, json: async () => result };
  };
  const now = Date.UTC(2026, 11, 6, 10, 30, 0);
  const lim = upstashLimiter("https://x.upstash.io", "tok", fake, () => now);
  assert.equal(await lim.peek("session:1.2.3.4"), 0);
  assert.equal(await lim.hit("session:1.2.3.4"), 1);
  assert.equal(await lim.peek("session:1.2.3.4"), 1);
  const slot = Math.floor(now / 1000 / 3600);
  assert.equal(calls[1].url, "https://x.upstash.io/pipeline");
  assert.equal(calls[1].auth, "Bearer tok");
  assert.deepEqual(calls[1].body, [["INCR", `cedric:rl:session:1.2.3.4:${slot}`],
                                   ["EXPIRE", `cedric:rl:session:1.2.3.4:${slot}`, 3660]]);
});

test("the rate-limit store being down never blocks the demo (code still checked)", async () => {
  const down = upstashLimiter("https://x.upstash.io", "tok", noFetch);
  const logs: string[] = [];
  const cfg = gateConfig({ DEMO_ACCESS_CODE: "right" });
  assert.equal((await checkRequest({ accessCode: "right" }, IP, cfg, { limiter: down, fetchImpl: noFetch, log: (m) => logs.push(m) })).ok, true);
  assert.equal((await checkRequest({ accessCode: "wrong" }, IP, cfg, { limiter: down, fetchImpl: noFetch, log: (m) => logs.push(m) })).ok, false);
  assert.ok(logs.length >= 2);
});
