// Server-side environment. On Vercel every variable comes from the project's
// Environment Variables. Locally Next.js loads web/.env.local itself; as a
// fallback for local dev the agent's ../.env is read too (LIVEKIT_URL,
// LIVEKIT_API_KEY, LIVEKIT_API_SECRET). It never overrides a variable that is
// already set and is skipped on Vercel. Nothing is prefixed NEXT_PUBLIC_, so
// none of it is bundled into the browser.
import { config as loadEnv } from "dotenv";
import { existsSync } from "node:fs";
import { fileURLToPath } from "node:url";
import path from "node:path";

const here = path.dirname(fileURLToPath(import.meta.url));
const repoEnv = path.join(here, "..", ".env");
if (!process.env.VERCEL && existsSync(repoEnv)) {
  loadEnv({ path: repoEnv, quiet: true, override: false });
}

/** @type {import('next').NextConfig} */
const nextConfig = { reactStrictMode: true };
export default nextConfig;
