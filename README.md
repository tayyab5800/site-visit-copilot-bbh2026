# Site Visit Copilot · for Reonic

Big Berlin Hack 2026 · Reonic track. Site Visit Copilot fills Reonic's site-visit checklist from the visit's
photos, the Meeting AI transcript and an optional voice note. Every answer carries its proof (the exact quote
or the photo). It flags conflicts, risks and what is still missing, and it tells each downstream team whether
it can start.

**Demo video (2 min):** https://drive.google.com/drive/folders/14Y1_Auf7aIq4OV1GzOi67LyzyGdRqkFe?usp=sharing

## Problem

Reonic already automates most of a solar and heat-pump sale: lead handling, scheduling, site-visit photos in
the mobile app, Meeting AI transcripts, planning, offers and grid registration. One step is still manual. After
every site visit, the installer fills the site-visit checklist by hand (55 fields in Reonic's example
checklist), re-typing what the photos and a 30-minute conversation already contain.

Until that is done, planning, the offer and the grid registration wait. Anything missed means a phone call or
a second visit, and contradictions in the conversation ("as soon as possible" and later "in four to six months")
slip through unless someone reads the whole transcript.

## Solution

1. **One drop.** The installer drops the visit's photos, the Meeting AI transcript (JSON) and an optional voice
   note into one intake drawer ("Incoming from Reonic Mobile App + Meeting AI").
2. **Read and prove.** Gemini reads every photo and every transcript line. An answer is kept only if it can
   point to an exact quote (with its time) or a photo; quotes that do not match the transcript word for word
   are dropped.
3. **Check.** Reonic's domain rules run on the result: old meter cabinet, asbestos roof, tight access,
   heritage protection, neighbour distance, existing systems, photo quality (glare, blur, too dark), and
   contradictions between statements. Risk flags link a technical source found by Tavily.
4. **Hand off.** The workspace shows six tabs in Reonic's layout: Site documentation (one segment at a time,
   with a "Needs your decision" list), Planning & Existing, Offer & Extras (suggested extra components such as a
   new meter cabinet), Grid registration, Install crew and Homeowner. Each tab says whether its team is ready,
   blocked or warned.
5. **Close the gaps.** For what is missing, Copilot drafts one SMS to the homeowner; a person approves the exact
   text and it is sent with Vonage. Verified data is then ready to sync back to Reonic (a demo preview in this
   build).

Installers can correct any answer; flags, team readiness and the SMS draft update immediately. The rules read
the checklist through a cached Gemini "concept map", so they also work on other checklists in Reonic's format,
not only the example one.

## Architecture

```mermaid
flowchart LR
  photos[Photos from the mobile app] --> intake
  transcript[Meeting AI transcript] --> intake
  voice[Voice note] -->|Gradium speech-to-text| intake
  intake[Intake: one drop] --> triage[Photo triage<br/>Gemini]
  intake --> facts[Transcript facts<br/>Gemini, verbatim quotes]
  concepts[Checklist concept map<br/>Gemini, cached] --> resolve
  triage --> resolve[Resolve + Reonic rules]
  facts --> resolve
  resolve -->|sources for risk flags| tavily[Tavily]
  resolve --> handoff[Handoff: Planning · Offer · Grid · Crew · Homeowner]
  resolve --> analytics[(ClickHouse:<br/>most-missed items)]
  handoff --> sms[Homeowner SMS<br/>approved, sent with Vonage]
  handoff --> sync[Sync to Reonic<br/>demo preview]
```

- **Backend:** Python 3.12, FastAPI, Pydantic, `google-genai`. One process; visits live in memory; Gemini
  results are cached on disk by content hash, so a repeat run is instant.
- **Frontend:** React 19, TypeScript, Vite 6, plain CSS in Reonic's look (Inter, white canvas, blue accents).
  The Vite dev server proxies `/api` to the backend, so the browser only talks to one origin.

## Partner services

| Partner | What we use it for | Where |
|---|---|---|
| Google DeepMind Gemini (`gemini-3.8-flash`, fallback `gemini-3.5-flash-lite`; image model for test photos) | Photo triage, transcript facts with grounded quotes, checklist concept map, generated test visits and photos | `server/pipeline/photos.py`, `transcript.py`, `concepts.py`, `server/eval/` |
| Gradium | Speech-to-text for installer voice notes (English and German); text-to-speech for the test voice notes | `server/pipeline/voice.py` |
| Vonage | SMS to the homeowner for missing items, sent only after a person approves the exact text | `server/sms.py` |
| Tavily | Technical sources linked on risk flags (for example the meter cabinet rule) | `server/pipeline/rules.py` |
| ClickHouse | Analytics: one row per item result per visit, "most missed items" across visits | `server/store.py` |
| Aikido | Security scanning of the repository; every code finding fixed, last scan 0 open findings | see Security |

## Accuracy and tests

| Test | Result |
|---|---|
| 5 test visits (4 generated answers-first, English and German, two checklists) + Reonic's transcript-1 | 112/112 keyed answers |
| Reonic's 29-minute transcript-1 | 36/36 keyed answers |
| The same visit on a second, differently built checklist | same flags (6 = 6) |
| 6 new photos never used for tuning | 5/6 in the right slot, 6/6 quality judged right |
| Unseen set: 8 new visits (4 English, 4 German), 24 new photos, 4 Gradium voice notes, through the real API | 138/140 keyed answers; photos 24/24 slot, 23/24 quality; voice-note facts 12/12; expected flags 18/22; homeowner SMS drafts 6/6 exact |

"Keyed answers" are the answers in each visit's answer key; generated visits state their answers clearly, so
these numbers measure grounding and rules on realistic data, not every possible field. Speed: a fresh visit
with a 29-minute conversation and 9 photos takes about 95 s; repeat runs come from the cache.

## Security

Aikido scans the repository; every code finding was fixed and the last scan shows 0 open findings. Three
non-code findings are ignored with a stated reason (a GitHub Enterprise-only setting, a made-up test string in
an old commit, signatures being captured in Reonic's own app).

- Installer sign-in with an HttpOnly, SameSite=Strict session cookie; scripts use a separate bearer token.
- Rate limits on every route, one voice note at a time, SMS caps per hour, per visit and per day.
- SMS sends need a server-issued, single-use approval of the exact text.
- Uploads: size and count limits, file type checked by content, photos served back only with `nosniff` and a
  sandbox CSP.
- Signed caches with full-input keys; file paths confined to `data/`; no keys in git (`.env` only).

## Installation

Requirements: Python 3.12 with [uv](https://docs.astral.sh/uv/), Node.js 20+, ffmpeg (for voice notes),
Docker (optional, for ClickHouse).

```bash
git clone https://github.com/tayyab5800/site-visit-copilot-bbh2026.git
cd site-visit-copilot-bbh2026
cp .env.example .env
```

Fill in `.env`: `GEMINI_API_KEY` (required), `GRADIUM_API_KEY` (voice notes), `VONAGE_API_KEY`,
`VONAGE_API_SECRET`, `VONAGE_TO_NUMBER`, `VONAGE_FROM` (SMS), `TAVILY_API_KEY` (sources), and optionally
`APP_LOGIN_PASSWORD` (12+ characters). Leave `APP_LOGIN_PASSWORD` empty to have the server generate one.

Optional analytics database (without it, analytics fall back to memory):

```bash
docker run -d --name clickhouse -p 127.0.0.1:8123:8123 -e CLICKHOUSE_PASSWORD=choose-a-password clickhouse/clickhouse-server
```

Then set `CLICKHOUSE_URL=http://127.0.0.1:8123`, `CLICKHOUSE_USER=default` and the same
`CLICKHOUSE_PASSWORD` in `.env`.

Start the API first, then the web app:

```bash
uv run --project server uvicorn server.main:app --port 8000
```

```bash
npm --prefix web install
npm --prefix web run dev
```

Open http://localhost:5173 in Chrome. The first screen asks for a password only (there is no username): use
`APP_LOGIN_PASSWORD`, or, if you left it empty, the password the API created on its first start. A sign-in
lasts 12 hours or until the API restarts. To see the generated password:

```bash
cat data/.secrets/login_password
```

### Run with Docker (one command)

Requirements: Docker with Compose. After `cp .env.example .env` and filling in the keys, set a
`CLICKHOUSE_PASSWORD` of your choice in `.env` (Compose starts its own ClickHouse with it), then:

```bash
docker compose up --build
```

Open http://localhost:8080 in Chrome and sign in as above. Compose starts three containers: `api` (FastAPI,
non-root, with ffmpeg for voice notes), `web` (the built app on nginx, which forwards `/api` to the API) and
`clickhouse`. Your `data/` folder is mounted into the API at run time, so Reonic's data pack, the caches and the
generated password are shared with a local run and never built into an image. Stop with `docker compose down`.
Run either Docker or the local API at one time, not both: each clears old upload folders in `data/` when it
starts.

**Data.** Reonic's data pack (example checklist, transcripts, photos, demo visit) is not part of this
repository. Put it in `data/reonic/` to get the sample visit. Without it, start a new visit and upload your
own photos, a transcript JSON and a checklist JSON (under "Advanced").

## Tests and evaluation

```bash
uv run --project server pytest -c server/pyproject.toml
uv run --project server python -m server.eval
uv run --project server python -m server.eval.e2e
```

Tests that need Reonic's data skip when `data/reonic/` is missing. The eval and the end-to-end run read the
test sets in `data/reonic/testcases/`, which stay local; the generators that built them are in `server/eval/`.

## Project structure

```
server/            FastAPI app (main.py), security, SMS, ClickHouse store
server/pipeline/   photo triage, transcript facts, concept map, resolve + rules, handoff, voice
server/eval/       test-set generators, eval and end-to-end runner
server/tests/      pytest suite
web/               React + Vite workspace in Reonic's layout
data/              local only: Reonic's data pack, caches, generated secrets (git-ignored)
```

## Known limits

- Local demo for one installer account; no user management.
- "Sync to Reonic" is a preview: it shows what would be written back but sends nothing (no Reonic API access).
- A fresh visit takes about 95 s because photos and transcript are analysed one after the other.
- Signatures stay in Reonic's app; the copilot marks them as waiting for a person.
- Evaluated on Reonic's sample and our generated visits; more real visits would sharpen the numbers.
- The session cookie is `Secure`: use `http://localhost` in Chrome, or serve the app over HTTPS.
