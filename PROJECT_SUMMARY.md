# cedric-voice-agent: Project Summary

This document explains the whole project from start to finish: the goal, how the approach was chosen, how it was planned, how it was built step by step, what went wrong along the way, and where it stands now.

---

## 1. What it is

**cedric-voice-agent** is a voice-driven tutor for business software. You talk to an agent called Cedric, and it operates a real web application (a CRM) in a browser while explaining what it is doing. The visitor watches the browser as live video next to a chat panel, and can take over the browser for "now you try" steps.

It is meant for **onboarding**: teaching a new user how to complete real workflows, rather than only doing the task for them.

The goals set at the start were:

1. **Talk to it:** ask the agent to guide you through a workflow and watch it navigate the application as it speaks.
2. **Complete the task:** give it real details and check the result on screen; a saved record must really exist.
3. **Interrupt it:** correct a value before it saves, or ask a question halfway, and see that it understands, asks when unclear, and reports honestly what it did.

### Architecture at a glance

The full architecture in one view. Each area has its own detailed diagram in the sections below.

![Full architecture](docs/diagrams/full-architecture@1x.png)


---

## 2. Choosing the scope

### Depth before breadth

The first decision was to make **one workflow work very well** before adding more. Candidate workflows were compared on how much room they leave for corrections, how easily the result can be verified, how much they depend on existing data, and how hard they are to operate in the browser.

Going deep first (corrections at any time, questions mid-task, spelled names, honest verification) produced a reliable core. New workflows were added only once that core held up in live testing.

### Studying an existing product

Before building, an existing voice-onboarding demo was tried and its behaviour noted:

- **Strong points:** understood casual speech, kept replies short, moved through the interface while talking, and was honest about its limits.
- **Weak points:** it appeared largely scripted, and broke down when asked to go off the expected path.

That set the bar: work with the visitor's own input, handle changes of mind, verify results, and explain the whole application, not just a script.

---

## 3. Planning before building

The project was planned as if it were a real product, not only a prototype. Architecture diagrams were drawn for each part before any code was written.

### Where should the agent act?

| Option | How it works | Trade-off |
|---|---|---|
| **A browser on a server, shown as video** | The agent controls its own browser; visitors watch a live stream | Nothing to install; visitors watch rather than click (later solved with turn-taking) |
| **A browser extension** | The agent works in the user's own tab, with a side panel | Works on the real account, but requires installing an extension |
| **A script inside the application** | The software vendor adds the agent to its own app | Best long-term product, but needs the vendor's code |

For a demo that anyone can open from a link, **a server browser shown as video** was chosen. The browser layer sits behind an adapter, so an extension or in-app version can replace it later.

### Core design rules

- **The model never clicks freely.** It can only call a small set of fixed tools (open page, fill field, save, verify…), and each tool returns what is actually on screen.
- **Know from the API, act on the screen.** Structure comes from the application's own metadata; actions happen in the real interface.
- **Every provider is swappable.** Speech to text, text to speech, the language model, the browser layer and the knowledge store each sit behind an adapter chosen in configuration.
- **Rules that matter are enforced in code**, not only in the prompt: saving, navigation, safety.

![Swappable providers through adapters](docs/diagrams/swappable-providers.png)


---

## 4. Choosing the technology

Each choice was researched, compared, and where possible tested before committing.

### Browser automation: Playwright

Compared: Playwright, Selenium, Puppeteer, and AI browser frameworks (Browser Use, Stagehand). The AI frameworks give the model more freedom, which means more delay and less predictable behaviour. For known workflows, **Playwright with fixed, well-defined tools** is faster, more reliable and easier to debug.

### Voice framework: LiveKit Agents

Compared: LiveKit Agents and Pipecat. LiveKit was chosen because it carries live audio and video over WebRTC between a visitor's browser and the server, and handles turn-taking, interruptions and provider plugins. A public demo needs that transport layer, and the plugin system doubles as the adapter layer for speech providers.

### Speech to text: AssemblyAI

Public benchmarks were reviewed (many published by vendors, so treated with caution), then **four providers were tested live by voice** (AssemblyAI, ElevenLabs, Deepgram, Gladia) with a prepared list of about 30 tricky sentences: names, spelling, emails, phone numbers, dates, corrections, filler words, background noise and German names.

AssemblyAI performed best on what matters here, and supports **key terms** (page and field names from the application) to improve recognition. Weak spots found in testing (dropped house numbers, a lost leading zero, spelled umlauts) were handled in code rather than by switching provider.

### Language model: Claude Haiku 5.5

The brain needs fast first words, reliable tool calling, and strict rule-following. A small, fast model was chosen as the starting point, with a plan to compare models on the same set of test conversations (correct tool use, zero rule breaks, time to first word, cost) and swap if needed.

### Agent framework: LangGraph and LangChain

LangGraph runs the conversation as an explicit flow with shared state (draft values, phase, pending confirmation); LangChain provides the model connection and tool definitions. LiveKit's LangChain plugin connects the graph to the voice pipeline.

How the voice framework, speech provider and agent framework fit together:

![How LiveKit, AssemblyAI, LangGraph and LangChain connect](docs/diagrams/how-the-parts-connect.png)


### Text to speech: AssemblyAI

Several options were reviewed (including ElevenLabs Flash and Cartesia). AssemblyAI's text to speech was chosen to keep a single speech provider, with a LiveKit plugin, word timings (to know how much of a sentence the user heard before interrupting), and support for several European languages. A fallback provider can be added through the adapter.

### No wake word

A wake word was considered and dropped. Like a phone call, the session listens continuously between **Start** and **End**, with a **Pause** button. Turn detection decides when the user has finished speaking.

---

## 5. How the agent knows the application

The agent's knowledge is built **ahead of time** and stored in files, not learned by the model. It comes from four sources:

| Part | Built from | Gives the agent |
|---|---|---|
| **Software map** | The application's own API: menu settings, metadata, form layouts, translations | Every page, record type, form field, field type, required flag, dropdown options, links, defaults, permissions |
| **Screen facts** | Visiting pages with the browser, read-only | Buttons, dialogs, list columns, "+" controls |
| **Documentation** | The application's public documentation | What things are for (planned, partly used) |
| **Our own layer** | Written and reviewed by hand | Spoken aliases ("deals" → Opportunities), capabilities ("can do" vs "can explain"), and lesson files |

At startup the agent gets only a short instruction to use its knowledge tools; details are looked up when needed (`list_pages`, `get_page_info`, `get_field_info`). New fields added to the application are picked up by rebuilding the map, not by changing code.

![How the knowledge is built](docs/diagrams/knowledge.png)


---

## 6. How the agent works

### The conversation flow

```
Transcript → Understand → Route → (Answer | Navigate | Fill or correct | Confirm and save | Lesson step) → Reply
                                   ↕
                         Shared state: draft values, phase, last field, current page, lesson progress
```

![Inside the agent](docs/diagrams/inside-the-agent.png)


### Browser tools

A fixed set of tools, each returning the real screen state: navigating, reading the screen, working with forms and dialogs, saving, and verifying.

### Corrections and interruptions

- The agent keeps a **draft**, but the **page is the source of truth**: it re-reads the form every turn.
- A correction without a field name ("no, Rohan") goes to the most similar recently filled value; if unclear, it asks.
- **Spelled letters always win**, including "u umlaut", "double L" and "capital".
- Talking over the agent stops its speech immediately; a browser step already running finishes, but nothing queued runs.
- Leaving a form with unsaved data asks first.

### The save rule

1. Read everything back.
2. Wait for a clear "yes"; any change or interruption cancels the pending save.
3. Save.
4. Verify through the address, the page and the API before saying "saved".

### Tutorial mode

Lessons are defined in files: each step has where it is on screen, why it matters, what to ask, and a common mistake. Progress is tracked in code. The agent proposes the next step, answers questions without losing its place, offers "now you try" steps where the visitor takes over the browser, and ends with a short recap. A quick mode skips the explanations.

### Narration

Step lines ("Opening a new contact") come from templates driven by real tool results, so the agent never describes something that didn't happen. A claim check rejects replies that say "saved" without a successful verification, or deny an action that did succeed.

---

## 7. Safety

- **Page content is data, never instructions.** Text on the page (for example in a shared record) is labelled and filtered before the model sees it.
- **Values come only from the user's speech**, and saving needs a spoken yes.
- **No destructive tools exist**: no delete, mass update, export or sending emails.
- **Domain lock:** the browser may only open the target application.
- **Edits are limited** to records created in the same session.
- **During the visitor's turn**, dangerous buttons are blocked in the page and input is rate-limited.
- **Secrets stay on the server**; the model never sees API keys.

![Safety against prompt injection](docs/diagrams/safety.png)


---

## 8. Observability and cost control

- Every turn is logged: what was heard, decided, done and said, with timings.
- Checks flag hallucinations: claims without matching tool results, unknown page or field names, and saved values that differ from what was confirmed.
- Cost controls: prepaid provider balances without auto-reload, a session time limit, ending sessions shortly after the visitor leaves, a cap on concurrent sessions, and an access code for the public demo.

![Observability and cost control](docs/diagrams/observability.png)


---

## 9. How it was built

The code was written with an AI coding assistant, in **small steps**, each with a clear "done when" condition, offline tests, and a report that was reviewed before the next step. Testing by voice after each step drove most of the fixes.

| Step | What was built |
|---|---|
| 1 | Project setup and browser control, completing a first workflow from code |
| 2 | Software map from the application's API (read-only) |
| 3 | Browser tools that handle the application's field types |
| 4 | The agent brain with typed chat, save rules enforced in code |
| 5 | Voice: LiveKit, speech to text, text to speech, interruptions |
| 6 | Fixes from voice testing: echo, turn-taking, spelling, corrections |
| 7 | Knowledge tools, aliases and capabilities |
| 8 | Live video of the browser, then the web page with the chat panel |
| 9–10 | Broader form and dialog handling, driven by voice testing |
| 11 | Tutorial mode, then the visitor taking turns in the browser |
| 12 | Docker image, deployment, and protection for the public demo |

By the end there were over 500 automated tests for the agent and browser layer, plus tests for the web page.

---

## 10. Problems found and how they were solved

| Problem | Cause | Fix |
|---|---|---|
| The agent replied to things nobody said | It heard its own voice through the speakers | Testing in the browser (with built-in echo cancellation), plus an echo filter that drops transcripts matching what the agent is saying |
| Speech paused mid-sentence | The echo triggered false interruptions | Same echo fixes, and interruptions require at least one transcribed word |
| A real "stop" was ignored while the agent spoke | The default interruption detector judged it not to be an interruption | Simpler voice-activity-based interruptions, ignoring only "mm-hmm" style words |
| The voice worker crashed at start | Plugins must be registered on the main thread | Import all plugins at module level |
| A spelled umlaut became extra letters | The streaming model spelled the word "umlaut" out as letters | A spelling decoder in code, plus a letter-by-letter read-back |
| "No, Rohan" changed the wrong record | A correction fell back to an old draft | Corrections only apply to the previous turn's values, and answers to the agent's own yes/no questions are treated as unclear |
| Many "timeout" messages | The application's own background polling showed a timeout alert | Close such alerts before each action and report them separately from real errors |
| The agent said a list was empty | It read the page before the rows had loaded | Wait for the rows, and read lists explicitly |
| The video was unreadable | The lowest video quality layer was being sent | Publish a single full-resolution layer |
| A session kept running after the visitor left | Nothing ended the job when the room emptied | End the session 15 seconds after the last visitor leaves |
| A very high number of model input tokens | Large context resent on every call | Prompt caching, trimmed tool results, fewer calls per turn (in progress) |

---

## 11. Deployment

```
Visitor's browser ──► Web page on Vercel (Next.js, token endpoint, access code)
        │
        ▼
LiveKit Cloud (audio, video and messages) ◄──► Agent worker in Docker on a VPS
                                                (voice pipeline, agent brain, headless browser)
```

- The **web page** only serves the interface and issues short-lived tokens; API keys never reach the browser.
- The **agent** keeps an outgoing connection to LiveKit Cloud and opens no ports.

![How the demo reaches a visitor](docs/diagrams/deployment.png)

- Measured during development: about **1.4 GB of memory per session**, a **1.5 GB Docker image**, and the browser video at about **12 frames per second** while the agent works.

---

## 12. Current limits and next steps

**Known limits**
- Replies can still take several seconds when the browser has to act; the first greeting is slow while the browser logs in.
- English only for now.
- The demo application is shared and public, so its data can change at any time.

**Next steps**
- Speed: speak as soon as an action starts, fewer model calls per turn, keep a logged-in browser ready.
- Complete the screen map and documentation knowledge base.
- More languages, starting with German.
- A browser extension or in-app version so it works inside a user's real account.
- More workflows and deeper lessons.

---

## 13. Lessons learned

- **Plan the architecture first**, but let live testing decide the details. Most important fixes came from talking to the agent, not from reading code.
- **Keep the model on rails.** Fixed tools, a page that is always re-read, and rules enforced in code made the agent honest and predictable.
- **Voice is mostly about timing:** echo, turn detection and interruptions mattered as much as understanding words.
- **Swappable parts pay off quickly:** several providers and settings changed during the project without touching the rest of the system.
- **Small steps with clear "done when" checks** made it possible to build a large system quickly while keeping it testable.
