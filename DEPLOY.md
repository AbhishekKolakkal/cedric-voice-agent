# Deploying the Cedric agent (Docker, one Linux server)

The agent worker runs in one container on the server. It only connects out to
LiveKit Cloud, Anthropic, AssemblyAI and the EspoCRM demo, so no ports are
opened. The visitor page (`web/`) is deployed separately on Vercel: see `web/DEPLOY-VERCEL.md`.

Tested with Docker 27 and Compose v2. The server needs about 4 vCPU and 8 GB
of memory. The container may use up to 6 GB and runs at most 2 sessions at once.

## 1. Copy the project to the server

From your machine (replace `user@server`):

```bash
rsync -av --delete \
  --exclude .venv --exclude .env --exclude .env.production --exclude .crendetials --exclude logs --exclude raw \
  --exclude web/node_modules --exclude web/.next \
  ./ user@server:~/cedric-voice-agent/
```

Or with git: `git clone <repo> ~/cedric-voice-agent`. The image needs only
`app/`, `knowledge/` (including `knowledge/software.json`), `config*.yaml`,
`requirements.txt`, `Dockerfile` and `docker-compose.yml`.

## 2. Create `.env.production` on the server

```bash
cd ~/cedric-voice-agent
cp .env.production.example .env.production
nano .env.production          # fill in every key
chmod 600 .env.production
```

| Variable | What |
|---|---|
| `LIVEKIT_URL` | `wss://<project>.livekit.cloud` |
| `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET` | LiveKit Cloud project keys |
| `ANTHROPIC_API_KEY` | Claude |
| `ASSEMBLYAI_API_KEY` | speech-to-text and text-to-speech |
| `CEDRIC_VIDEO` | optional; `off` stops the CRM video (no DevTools port, no video process) |

The file is never copied into the image (`.dockerignore`) and must never be committed.

## 3. Start

```bash
docker compose up -d --build
docker compose ps             # STATUS should become "healthy" after about 30-60 s
```

On start, the worker registers with LiveKit Cloud and prewarms two processes
(imports plus the Silero VAD model) in about 15 s. It is then ready for
visitors.

Production settings come from `config.production.yaml`, which is merged over
`config.yaml` because the image sets `CEDRIC_ENV=production`:
- a headless Chromium;
- saving on (every save rule still applies);
- `max_sessions: 2`;
- no audio recording in LiveKit observability. Transcripts and traces follow
  the LiveKit project's setting.

## 4. Logs

```bash
docker compose logs -f agent                 # worker output (JSON lines)
docker compose exec agent ls -t logs | head  # per-session logs (voice-<time>.jsonl / .events.jsonl)
docker compose cp agent:/app/logs ./logs-from-server   # copy them out
```

Session logs are kept in the named volume `cedric-voice-agent_cedric-logs`, so
they survive restarts and updates. Container output is rotated (5 × 20 MB).

## 5. Restart and stop

```bash
docker compose restart agent   # waits for running sessions to finish (up to 11 min)
docker compose stop            # same, then stops
docker compose up -d           # start again
```

On stop, the worker drains: it accepts no new visitors and lets running
sessions end, which takes at most 10 minutes. Add `-t 30` to `restart` or
`stop` to cut sessions off after 30 s.

## 6. Update to a new version

```bash
cd ~/cedric-voice-agent
# copy the new files (step 1) or: git pull
docker compose build
docker compose up -d --force-recreate
docker image prune -f          # remove the old image
```

`--force-recreate` matters with older Compose versions, which can keep the old
container running after a build. Restarting ends running sessions; check
`docker compose logs --since 10m agent | grep -c "received job request"` first if
someone may be using it.

## Measuring a session

The CRM video runs in its own process per session (`app.voice.video_process`),
next to the agent's job process. While a session runs:

```bash
# event-loop stalls in the agent's processes (LiveKit's loop monitor)
docker compose logs --since 30m agent | grep -c "event loop blocked"
docker compose logs --since 30m agent | grep -o "event loop blocked for [0-9]*ms"
# CPU per process (agent job, video, chromium, driver, worker) for 3 minutes
docker compose exec agent python -m app.diag.proc_cpu --seconds 180
# video fps: one video_stats line every 5 s per session
docker compose exec agent sh -c 'ls -t logs/*.events.jsonl | head -1 | xargs grep video_stats | tail -5'
docker compose exec agent sh -c 'ls -t logs/*.events.jsonl | head -1 | xargs grep video_state'
```

To produce a repeatable session from your own machine (needs the LiveKit keys in
`.env`), start a second worker with `CEDRIC_AGENT_NAME=cedric-diag` so real
visitors never reach it, then run
`.venv/bin/python -m app.diag.test_session --agent-name cedric-diag`. It prints
the replies plus video frames, fps and the largest gap.

## Checks

- `docker compose ps` shows the agent as healthy. The health check calls the
  worker's HTTP endpoint inside the container.
- `docker stats cedric-voice-agent-agent-1` shows about 0.9 GB idle and about
  1.4 GB with one session.
- In the LiveKit Cloud dashboard, the worker appears under Agents.
