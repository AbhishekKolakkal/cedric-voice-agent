// Server-only checks in front of the token endpoint: access code, Cloudflare
// Turnstile and a per-IP rate limit. Pure functions with injected fetch/clock so
// they run under `npm test` (node --experimental-strip-types) without Next.
// Keep this file free of relative imports (node needs explicit .ts extensions).
import { createHash, timingSafeEqual } from "node:crypto";

export type Env = Record<string, string | undefined>;
export type FetchLike = (url: string, init: { method: string; headers: Record<string, string>; body: string }) =>
  Promise<{ ok: boolean; status: number; json(): Promise<unknown> }>;

// ------------------------------------------------------------------ settings

export type GateConfig = {
  accessCode: string | null;          // DEMO_ACCESS_CODE; null = no code needed
  turnstileSecret: string | null;     // TURNSTILE_SECRET_KEY; null = no bot check
  turnstileSiteKey: string | null;    // TURNSTILE_SITE_KEY (sent to the page)
  sessionsPerHour: number;            // RATE_LIMIT_SESSIONS_PER_HOUR (default 5)
  failuresPerHour: number;            // wrong codes / failed bot checks per IP and hour
  redis: { url: string; token: string } | null;   // Upstash REST
  onVercel: boolean;
};

const blank = (v: string | undefined) => (v && v.trim() ? v.trim() : null);

export function gateConfig(env: Env): GateConfig {
  const url = blank(env.UPSTASH_REDIS_REST_URL) ?? blank(env.KV_REST_API_URL);
  const token = blank(env.UPSTASH_REDIS_REST_TOKEN) ?? blank(env.KV_REST_API_TOKEN);
  const raw = blank(env.RATE_LIMIT_SESSIONS_PER_HOUR);
  const n = raw === null ? NaN : Number(raw);       // "0" turns the session limit off
  return {
    accessCode: blank(env.DEMO_ACCESS_CODE),
    turnstileSecret: blank(env.TURNSTILE_SECRET_KEY),
    turnstileSiteKey: blank(env.TURNSTILE_SITE_KEY),
    sessionsPerHour: Number.isFinite(n) && n >= 0 ? (n === 0 ? Infinity : Math.floor(n)) : 5,
    failuresPerHour: 10,
    redis: url && token ? { url: url.replace(/\/+$/, ""), token } : null,
    onVercel: Boolean(env.VERCEL),
  };
}

/** What the start screen needs to know (no secrets). */
export function publicConfig(cfg: GateConfig) {
  return { needsCode: cfg.accessCode !== null, turnstileSiteKey: cfg.turnstileSecret ? cfg.turnstileSiteKey : null };
}

// --------------------------------------------------------------- access code

/** Constant-time comparison: both sides are hashed first, so length leaks nothing either. */
export function codeMatches(given: unknown, expected: string): boolean {
  if (typeof given !== "string") return false;
  const a = createHash("sha256").update(given.trim()).digest();
  const b = createHash("sha256").update(expected).digest();
  return timingSafeEqual(a, b);
}

// ----------------------------------------------------------------- Turnstile

export const TURNSTILE_VERIFY = "https://challenges.cloudflare.com/turnstile/v0/siteverify";

export async function verifyTurnstile(token: unknown, secret: string, ip: string | null,
                                      fetchImpl: FetchLike): Promise<boolean> {
  if (typeof token !== "string" || !token || token.length > 2048) return false;
  const body = new URLSearchParams({ secret, response: token, ...(ip ? { remoteip: ip } : {}) });
  try {
    const res = await fetchImpl(TURNSTILE_VERIFY, {
      method: "POST", headers: { "Content-Type": "application/x-www-form-urlencoded" }, body: body.toString(),
    });
    if (!res.ok) return false;
    const data = (await res.json()) as { success?: boolean };
    return data?.success === true;
  } catch {
    return false;                              // Cloudflare unreachable: no token
  }
}

// ---------------------------------------------------------------- rate limit

export type Limiter = {
  /** Count one hit for `key`; returns how many hits this hour (window) including this one. */
  hit(key: string): Promise<number>;
  /** Current count without counting. */
  peek(key: string): Promise<number>;
  kind: "upstash" | "memory";
};

const WINDOW_S = 3600;

/** Fixed one-hour windows in Upstash Redis over its REST API (works on every serverless instance). */
export function upstashLimiter(url: string, token: string, fetchImpl: FetchLike,
                               now: () => number = Date.now): Limiter {
  const call = async (cmds: (string | number)[][]) => {
    const res = await fetchImpl(`${url}/pipeline`, {
      method: "POST", headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
      body: JSON.stringify(cmds),
    });
    if (!res.ok) throw new Error(`upstash ${res.status}`);
    return (await res.json()) as { result?: unknown; error?: string }[];
  };
  const slot = (key: string) => `cedric:rl:${key}:${Math.floor(now() / 1000 / WINDOW_S)}`;
  return {
    kind: "upstash",
    async hit(key) {
      const k = slot(key);
      const out = await call([["INCR", k], ["EXPIRE", k, WINDOW_S + 60]]);
      return Number(out[0]?.result ?? 0);
    },
    async peek(key) {
      const out = await call([["GET", slot(key)]]);
      return Number(out[0]?.result ?? 0);
    },
  };
}

/** One process only: fine for local dev, NOT reliable on Vercel (instances don't share memory). */
export function memoryLimiter(now: () => number = Date.now): Limiter {
  const counts = new Map<string, number>();
  const slot = (key: string) => `${key}:${Math.floor(now() / 1000 / WINDOW_S)}`;
  return {
    kind: "memory",
    async hit(key) {
      const k = slot(key);
      const n = (counts.get(k) ?? 0) + 1;
      counts.set(k, n);
      if (counts.size > 10000) counts.clear();
      return n;
    },
    async peek(key) {
      return counts.get(slot(key)) ?? 0;
    },
  };
}

/** The visitor's IP. On Vercel x-real-ip / x-forwarded-for are set by Vercel's proxy (not spoofable there). */
export function clientIp(headers: { get(name: string): string | null }): string {
  const real = headers.get("x-real-ip");
  if (real) return real.trim();
  const fwd = headers.get("x-forwarded-for");
  if (fwd) return fwd.split(",")[0].trim();
  return "unknown";
}

// ------------------------------------------------------------- the decision

export type Decision = { ok: true } | { ok: false; status: number; error: string; code: string };

export const MESSAGES = {
  code: "Please enter the access code.",
  wrongCode: "That access code is not right.",
  bot: "Please complete the check that you're human.",
  limited: "You've started the demo a few times in the last hour. Please try again later.",
  tooManyFailures: "Too many attempts. Please try again later.",
};

/**
 * Decide whether to hand out a session token. Order: failure limit, session
 * limit, access code, bot check. Wrong codes and failed bot checks count
 * against a separate, larger per-IP limit (stops code guessing); only issued
 * tokens count against the session limit.
 */
export async function checkRequest(
  body: { accessCode?: unknown; turnstileToken?: unknown },
  ip: string,
  cfg: GateConfig,
  deps: { limiter: Limiter; fetchImpl: FetchLike; log?: (msg: string) => void },
): Promise<Decision> {
  const { limiter, fetchImpl, log = () => {} } = deps;
  const fail = async (status: number, code: keyof typeof MESSAGES): Promise<Decision> => {
    if (status === 401 || status === 403) {
      try {
        await limiter.hit(`fail:${ip}`);
      } catch (e) {
        log(`rate limit store failed: ${e}`);
      }
    }
    return { ok: false, status, error: MESSAGES[code], code };
  };
  try {
    if ((await limiter.peek(`fail:${ip}`)) >= cfg.failuresPerHour) return fail(429, "tooManyFailures");
    if ((await limiter.peek(`session:${ip}`)) >= cfg.sessionsPerHour) return fail(429, "limited");
  } catch (e) {
    // The store is down: keep the demo up (the code and bot check still apply).
    log(`rate limit store failed, allowing: ${e}`);
  }
  if (cfg.accessCode !== null) {
    if (typeof body.accessCode !== "string" || !body.accessCode.trim()) return fail(401, "code");
    if (!codeMatches(body.accessCode, cfg.accessCode)) return fail(403, "wrongCode");
  }
  if (cfg.turnstileSecret !== null) {
    if (!(await verifyTurnstile(body.turnstileToken, cfg.turnstileSecret, ip === "unknown" ? null : ip, fetchImpl))) {
      return fail(403, "bot");
    }
  }
  try {
    const n = await limiter.hit(`session:${ip}`);
    if (n > cfg.sessionsPerHour) return fail(429, "limited");     // a parallel request got there first
  } catch (e) {
    log(`rate limit store failed, allowing: ${e}`);
  }
  return { ok: true };
}
