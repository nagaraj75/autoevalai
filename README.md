# AutoEvolve AI™ — Autonomous Agent Self-Improvement (MVP)

**Intelligence That Improves Itself**

Implements PRD Phase 1: defect-triggered retrospectives → evidence bundle →
root-cause analysis → process-level improvement proposal → sandbox replay vs
baseline → risk-tiered approval (T0–T4) → versioned promotion/rollback →
persisted, retrievable learning + recurrence detection. Lessons are only
stored after promotion; T4 (guardrail/approval/audit tampering) is blocked.

## Configuration via `.env` (step by step)

1. In Terminal, go to the project folder: `cd /Users/nyakkala/Documents/autoevolveAI`
2. Copy the template (never commit the real file; `.gitignore` already excludes it):
   `cp .env.example .env`
3. Open it: `open -e .env` (TextEdit) — or edit in your editor.
4. Fill only what you use (see comments in the file):
   - `LLM_API_KEY=...` (+ `LLM_MODEL`, `LLM_BASE_URL` if not OpenAI) — leave blank to keep the deterministic analyzer.
   - `AUTOEVOLVE_WEBHOOK_SECRET=...` — shared secret callers send as `X-Webhook-Secret` to `/api/runtime/events`.
   - `GITHUB_WEBHOOK_SECRET=...` — verifies GitHub `X-Hub-Signature-256` on `/api/integrations/git`.
   - `AUTOEVOLVE_ADMIN_TOKEN=...` — when set, settings/promote/decide/share/approve require header `X-Admin-Token: <value>`.
   - `SLACK_WEBHOOK_URL=` / `INTEGRATION_NOTIFY_URL=` — outbound notifications on promote/canary/rollback.
   - `PORT=8000` — optional.
5. Save. No quotes needed around plain values; no spaces around `=`.
6. Start: `python3 app.py` (the loader reads `.env` automatically; real shell env vars override it).
7. Verify without exposing secrets: `curl http://localhost:8000/api/health` → shows `llm_configured: true/false`, never the key.

Production assumption: single node, SQLite file is the database (back it up by copying `autoevolve.db*`),
secrets only in `.env`/shell env, admin token gates human actions. No multi-user auth beyond that token yet.

## Run

```bash
python3 app.py            # http://localhost:8000  (PORT env to override)
```

**Home page (`/`) is the layman interactive demo**: a simulated, auto-playing
8-stage tour (Appendix A story) with pop-up agent output per stage, manual
Next/Prev anytime, metrics, comparison/risk/reference tables, the lifecycle,
artifact-map and animated-workflow images, and a plain-English glossary —
doubling as the understanding/reference document. The working console moved
to `/console`. Auto-play advances ~13s/stage (≈2 min total), pauses on hover
or manual control, and respects `prefers-reduced-motion`.

No dependencies (Python 3.12 stdlib + SQLite). Click **Load Appendix A seed**,
then walk the 8 stages in the retrospective panel; approve with a name in
Governance. State lives in `autoevolve.db` (delete to reset).

## Test

```bash
python3 -m unittest test_app -v
```

Covers: full Appendix-A lifecycle, idempotent intake, sandbox baseline-fail /
candidate-pass, gate blocking without approver, T4 block, secret redaction,
recurrence linking, HTTP smoke.

## API (same actions as UI buttons)

`POST /api/defects` · `POST /api/seed` · `GET /api/stats|defects|learnings|detail/<id>`
`POST /api/retrospectives/<id>/capture|analyze|propose|sandbox|promote|rollback|decide`
`POST /api/settings {kill_switch|auto_promote}`

## Phase 2 (added)

- **Runtime ingestion:** `POST /api/runtime/events` (optional `X-Webhook-Secret`
  when `AUTOEVOLVE_WEBHOOK_SECRET` is set) normalizes agent/evaluator/CI events
  into defects with idempotency + failure clustering (`cluster` field).
- **LLM RCA (optional):** set `LLM_API_KEY`, `LLM_MODEL`, `LLM_BASE_URL`
  (OpenAI-compatible) and RCA uses the model with evidence-ref validation;
  any failure/invalid output falls back to the deterministic analyzer.
- **Replay corpus:** `POST /api/corpus/seed` (4 cases: original/regression/
  heldout/adversarial); sandbox reports baseline vs candidate pass rates.
- **Canary:** promote with `canary_pct<100` → learning stays non-retrievable
  until `POST .../canary` with healthy metrics (≥20 samples) fully promotes it;
  regressed metrics auto-rollback and reopen the retrospective.

## Phase 3 (added)

- **Portfolio insights** `GET /api/insights`: RCA counts/promotions by subsystem,
  top failure clusters, and rule-based recommendations (cluster ≥3 without a
  validated learning → preventive change; queue ≥3 → batch review; ≥2
  low-confidence RCAs → improve evidence capture).
- **Adaptive queue** `GET /api/queue`: explainable priority =
  severity × recurrence pressure (cluster size) + age + stuck attempts;
  dashboard panel lists queue, patterns, recommendations.
- **Adaptive canary:** proposals carry `suggested_canary_pct` by risk tier
  (T1 25 / T2 10 / T3 5), halved when the failure cluster recurs.

## Phase 4 (added) — federated, governed learning + integrations

- **Tenants:** defects carry `tenant` (default `default`); learning search is tenant-scoped.
- **Sharing:** `POST /api/federated/share` (named human approver required) marks a learning `shared`.
- **Export:** `GET /api/federated/export?tenant=<yours>` returns other tenants' shared, redacted learnings (origin anonymized to a hash).
- **Import:** `POST /api/federated/import` lands everything **quarantined** — not retrievable — until a named human approves via `POST /api/federated/approve`. Unapproved federation content can never affect agents.
- **Integrations** (`GET /api/integrations`): Git webhook (`/api/integrations/git`, optional HMAC; failed CI → regression defect, requested-changes review → defect), tool failures (`/api/integrations/tool`), runtime events, Slack/generic notify on promote/canary/rollback, LLM RCA. The UI panel shows each option and its required env var; the agent reacts to these events automatically.
- **Human reviewer is the default choice:** `require_human_all=1` (default) — every tier needs a named approver. Only setting `require_human_all=0` **and** `auto_promote=1` allows unattended T0/T1. T4 is always blocked.

## Testing phases

1. **Unit** — `python3 -m unittest test_app -v` (lifecycle, gates, federation quarantine, git/tool ingestion, LLM mock/fallback, canary, insights).
2. **HTTP smoke** — start `python3 app.py`, click *Load Appendix A seed*, walk stages; send the sample git/runtime events from the UI panels.
3. **Pilot** — point one real runtime/CI webhook at this server with secrets in `.env`; watch `/api/queue` and recurrence before enabling any auto-promote.

Sandbox replay is deterministic and demo-grade, not production evidence.

## Local launch (verified with DeepSeek keys in `.env`)

```bash
cp .env.example .env   # fill LLM_API_KEY / LLM_MODEL / LLM_BASE_URL etc.
python3 app.py         # http://localhost:8000  (demo home), /console = console
curl http://localhost:8000/api/health   # llm_configured: true, key never shown
```

LLM RCA is OpenAI-compatible (`LLM_BASE_URL` + `/chat/completions`), so
DeepSeek/OpenAI/any compatible provider works; failures fall back to the
deterministic analyzer automatically.

## Vercel deployment

The app is Vercel-ready: `api/index.py` is a file-based Python function
exporting both a WSGI `app` (adapter in `app.py` driving the same stdlib
handler) and `handler`, `vercel.json` declares it under `functions` and
rewrites every route to `/api/index.py/<path>`, and an empty (stdlib-only)
`requirements.txt` triggers Vercel's Python builder. One function serves
`/`, `/console`, `/assets/*` and `/api/*`. On Vercel the SQLite DB defaults
to `/tmp/autoevolve.db`.

1. Push this folder to a Git repo (**`.env` is gitignored and `.vercelignore`d — it never deploys**).
2. In Vercel: *Add New → Project* → import the repo (framework preset: *Other*; no build command needed).
3. *Settings → Environment Variables*: add the same keys as `.env`
   (`LLM_API_KEY`, `LLM_MODEL`, `LLM_BASE_URL`, optionally `AUTOEVOLVE_ADMIN_TOKEN`,
   `AUTOEVOLVE_WEBHOOK_SECRET`, `GITHUB_WEBHOOK_SECRET`, `SLACK_WEBHOOK_URL`, `INTEGRATION_NOTIFY_URL`, `PORT`).
4. Deploy. `/` serves the demo home, `/console` the console, `/api/*` the APIs.

**Vercel limitation:** serverless `/tmp` is ephemeral — SQLite data resets on
cold starts/new instances. Fine for demo/pilot evaluation; for durable
production data, point `AUTOEVOLVE_DB` at a persistent volume or swap SQLite
for a hosted Postgres (the data layer is the only change needed).
