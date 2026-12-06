# Deploying the visitor page on Vercel

The page (this `web/` folder) runs on Vercel; the agent worker runs on your
server (see `../DEPLOY.md`). Both use the same LiveKit Cloud project. Deploying
from `web/` uploads only this folder, so the repository's `../.env` never
reaches Vercel: every setting comes from Vercel's Environment Variables.

## 1. One-time setup

```bash
npm install -g vercel        # the Vercel CLI
cd web
vercel login
vercel link                  # create or pick the project; framework: Next.js
```

`vercel link` writes `web/.vercel/` (ignored by git).

## 2. Environment variables

Set them for **Production** (and Preview if you use preview deployments),
either in the dashboard (Project → Settings → Environment Variables) or with
the CLI, which asks for the value:

```bash
vercel env add LIVEKIT_URL production
vercel env add LIVEKIT_API_KEY production
vercel env add LIVEKIT_API_SECRET production
vercel env add DEMO_ACCESS_CODE production         # optional
vercel env add TURNSTILE_SITE_KEY production       # optional, with the secret
vercel env add TURNSTILE_SECRET_KEY production
vercel env add RATE_LIMIT_SESSIONS_PER_HOUR production   # optional, default 5
```

| Variable | Needed | What |
|---|---|---|
| `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET` | yes | The LiveKit project the agent worker uses |
| `DEMO_ACCESS_CODE` | no | Start screen asks for it; unset = open |
| `TURNSTILE_SITE_KEY`, `TURNSTILE_SECRET_KEY` | no | Cloudflare Turnstile bot check; set both or neither |
| `RATE_LIMIT_SESSIONS_PER_HOUR` | no | Sessions per IP and hour (default 5, `0` = off) |
| `UPSTASH_REDIS_REST_URL`, `UPSTASH_REDIS_REST_TOKEN` (or `KV_REST_API_URL`, `KV_REST_API_TOKEN`) | recommended | Shared store for the rate limit |

**Turnstile:** Cloudflare dashboard → Turnstile → Add widget. Hostname: your
Vercel domain (e.g. `cedric-demo.vercel.app`, plus any custom domain). Mode:
Managed. Copy the site key and the secret key.

**Upstash:** Vercel dashboard → Storage (Marketplace) → Upstash for Redis →
create a database and connect it to the project; that sets `KV_REST_API_URL`
and `KV_REST_API_TOKEN`. (Or create a database at upstash.com and set
`UPSTASH_REDIS_REST_URL` / `UPSTASH_REDIS_REST_TOKEN` from its REST API
section.) The free tier is plenty: two Redis commands per session request.
Without it the limit only counts per serverless instance, so it is not
reliable on Vercel; the logs then say "no Upstash Redis configured".

## 3. Deploy

```bash
cd web
vercel --prod                # build on Vercel and publish to the production domain
```

`vercel` without `--prod` makes a preview deployment with its own URL.

## 4. Redeploy

- **Code changed:** `cd web && vercel --prod` again.
- **A variable changed:** variables are read when a deployment is built and
  started, so redeploy: `vercel --prod`, or in the dashboard Deployments → ⋯ →
  Redeploy.
- **Roll back:** `vercel rollback` (or promote an older deployment in the dashboard).

## Checks after deploying

- The start screen shows the code field and the Turnstile box if configured.
- A wrong code says "That access code is not right."
- With the worker stopped (or both slots busy), starting shows "All guides
  are busy, please try again in a few minutes." after about 15 seconds.
- `vercel logs <deployment-url>` shows warnings from `/api/token` (e.g. a
  missing rate-limit store).
