# cedric-voice-agent

A voice-driven tutor for business software. You talk to **Cedric**, and it operates a real web application in a browser while explaining what it is doing: where things are, why they matter, and what comes next. You watch the browser as live video next to a chat panel, can interrupt or correct it at any time, and can take over the browser yourself for "now you try" steps.

**Live demo:** https://crm-voice-agent.vercel.app
The demo is protected by an access code. If you'd like to try it, get in touch and I'll share one.

For the full story of how this project was chosen, planned and built, see **[PROJECT_SUMMARY.md](PROJECT_SUMMARY.md)**.

![Full architecture](docs/diagrams/full-architecture@1x.png)

---

## How it works

- **Voice:** LiveKit Agents carries audio and video between the visitor's browser and the agent. AssemblyAI provides speech to text and text to speech.
- **Brain:** a LangGraph flow with LangChain tools, using Claude Haiku 5.5. The model can only act through a fixed set of browser tools, and important rules (such as saving only after a spoken "yes") are enforced in code.
- **Browser:** Playwright controls a headless Chromium. Its screen is streamed to the visitor as a LiveKit video track.
- **Knowledge:** built ahead of time from the target application's own API, plus hand-reviewed aliases, capabilities and lesson files.
- **Web page:** Next.js with LiveKit's React components.

Every provider (speech, model, browser, knowledge store) sits behind an adapter and is chosen in `config.yaml`.

---

## Repository layout

```
app/
  agent/        LangGraph flow, prompts, rules, visitor turn-taking
  browser/      Playwright tools: navigation, forms, dialogs, verification
  knowledge/    Building and reading the knowledge files
  voice/        LiveKit worker, speech providers, echo filter, video, logging
knowledge/      Generated software map, aliases, capabilities, lessons
scripts/        Knowledge capture, typed chat, browser checks
tests/          Offline tests
web/            Next.js page and token endpoint
docs/diagrams/  Architecture diagrams
```

---

## Requirements

- Python 3.12
- Node.js 20 or newer (for the web page)
- Docker (for deployment)
- Accounts and keys for:
  - **LiveKit Cloud** (project URL, API key, API secret)
  - **AssemblyAI** (API key)
  - **Anthropic** (API key)

---

## Setup

```bash
git clone <this-repo>
cd cedric-voice-agent

python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/playwright install chromium

cp .env.example .env
# fill in the keys in .env
```

`.env` holds:

| Variable | What it is |
|---|---|
| `ANTHROPIC_API_KEY` | Claude API key |
| `ASSEMBLYAI_API_KEY` | AssemblyAI key (speech to text and text to speech) |
| `LIVEKIT_URL` | Your LiveKit Cloud project URL, starting with `wss://` |
| `LIVEKIT_API_KEY` | LiveKit API key |
| `LIVEKIT_API_SECRET` | LiveKit API secret |

The target application's address and all behaviour settings are in `config.yaml`.

---

## Build the knowledge

The agent's knowledge of the application is generated from its API, read-only:

```bash
.venv/bin/python scripts/capture_api.py
.venv/bin/python -m app.knowledge.build_software_map
```

This writes `knowledge/software.json`. Aliases, capabilities and lessons in `knowledge/` are maintained by hand.

---

## Run locally

**Typed chat** (no voice, the browser stays visible):

```bash
.venv/bin/python scripts/chat.py
```

**Voice, with the web page** (two terminals):

```bash
# 1. the agent
.venv/bin/python -m app.voice.worker dev

# 2. the page
cd web
npm install
npm run dev        # http://localhost:3000
```

Open http://localhost:3000 and click **Start the demo**.

You can also connect to the running agent from the LiveKit Cloud dashboard's agent console or the LiveKit Agents Playground.

---

## Tests

```bash
.venv/bin/pytest          # agent, browser and voice tests (offline)
cd web && npm test        # web page tests
```

---

## Deployment

The project runs as three parts:

| Part | Where |
|---|---|
| Real-time audio, video and messages | LiveKit Cloud |
| Web page and token endpoint | Vercel |
| Agent worker and browser | Docker on a Linux server |

- **Agent:** see [DEPLOY.md](DEPLOY.md). In short, copy the project to the server, create `.env.production` from `.env.production.example`, then `docker compose up -d`.
- **Web page:** see [web/DEPLOY-VERCEL.md](web/DEPLOY-VERCEL.md). In short, from `web/`, set the environment variables and run `npx vercel --prod`.

The agent only connects out to LiveKit Cloud and opens no ports.

### Protecting a public demo

- `DEMO_ACCESS_CODE` on the web page requires a code before a session starts.
- Optional Cloudflare Turnstile bot check and a per-visitor rate limit (with Upstash Redis).
- The worker runs a limited number of sessions at once; extra visitors are told the guides are busy.
- Sessions end after 10 minutes, and shortly after the visitor leaves.
- Use prepaid balances without auto-reload for the paid APIs, so costs can't run away.

---

## Safety

- Text on the application's pages is treated as data, never as instructions.
- Values come only from what the user says, and saving needs a spoken "yes" after a read-back.
- There are no tools for destructive actions, and the browser can only open the target application.
- API keys stay on the server and are never shown to the model.

---

## Status

A working prototype, under active development. Known limits: English only, and replies can still take a few seconds when the browser has to act. See [PROJECT_SUMMARY.md](PROJECT_SUMMARY.md) for details and next steps.
