// Creates a fresh LiveKit room + access token for each visitor, after the
// checks in lib/gate.ts (access code, Turnstile, per-IP rate limit).
// Every setting comes from process.env: on Vercel from the project's
// Environment Variables; locally from web/.env.local (or the repo's ../.env,
// loaded by next.config.mjs outside Vercel). The browser only gets a
// short-lived token, never a key.
import { AccessToken } from "livekit-server-sdk";
import { NextResponse } from "next/server";
import { randomUUID } from "node:crypto";
import { checkRequest, clientIp, gateConfig, memoryLimiter, upstashLimiter, type FetchLike, type Limiter } from "@/lib/gate";

const fetchImpl = fetch as unknown as FetchLike;
const memory = memoryLimiter();          // per instance; only used without Upstash
let warned = false;

function limiter(cfg: ReturnType<typeof gateConfig>): Limiter {
  if (cfg.redis) return upstashLimiter(cfg.redis.url, cfg.redis.token, fetchImpl);
  if (cfg.onVercel && !warned) {
    warned = true;
    console.warn("token: no Upstash Redis configured; the rate limit is per serverless instance only");
  }
  return memory;
}

const noStore = { "Cache-Control": "no-store" };

export async function POST(request: Request) {
  const { LIVEKIT_URL, LIVEKIT_API_KEY, LIVEKIT_API_SECRET } = process.env;
  if (!LIVEKIT_URL || !LIVEKIT_API_KEY || !LIVEKIT_API_SECRET) {
    return NextResponse.json({ error: "LiveKit is not configured on the server" }, { status: 500, headers: noStore });
  }
  let body: { accessCode?: unknown; turnstileToken?: unknown } = {};
  try {
    const raw = await request.text();
    if (raw.length > 4096) throw new Error("too large");
    body = raw ? JSON.parse(raw) : {};
    if (typeof body !== "object" || body === null) body = {};
  } catch {
    return NextResponse.json({ error: "Bad request" }, { status: 400, headers: noStore });
  }
  const cfg = gateConfig(process.env);
  const ip = clientIp(request.headers);
  const decision = await checkRequest(body, ip, cfg, {
    limiter: limiter(cfg), fetchImpl, log: (m) => console.warn(`token: ${m}`),
  });
  if (!decision.ok) {
    return NextResponse.json({ error: decision.error, code: decision.code },
                             { status: decision.status, headers: noStore });
  }
  const id = randomUUID().slice(0, 8);
  const roomName = `cedric-${id}`;
  const token = new AccessToken(LIVEKIT_API_KEY, LIVEKIT_API_SECRET, {
    identity: `visitor-${id}`,
    name: "Visitor",
    ttl: "15m", // the session itself ends after 10 minutes
  });
  token.addGrant({ room: roomName, roomJoin: true, canPublish: true, canSubscribe: true, canPublishData: true });
  return NextResponse.json(
    { serverUrl: LIVEKIT_URL, roomName, participantToken: await token.toJwt() },
    { headers: noStore },
  );
}
