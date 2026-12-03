# RestaurantSupply AI

**Verified restaurant procurement. The AI proposes; the backend decides.**

Restaurant managers write orders in plain language. One model extracts a structured order, an independent model from a
different provider checks it, and deterministic rules decide whether a purchase order is written. Every step is
audited, and every token and rupee is visible in an operations dashboard.

![AI Operations dashboard: cost and budget](docs/screenshots/dashboard-cost.png)

<sub>Screenshots use the offline mock models, so prices and latencies are simulated.</sub>

## Contents

[Features](#features) · [How it works](#how-it-works) · [Quick start](#quick-start) · [Live models](#live-models) ·
[Dashboard](#ai-operations-dashboard) · [Evaluation](#evaluation) · [Deployment](#deployment) ·
[Configuration](#configuration) · [Project layout](#project-layout) · [Limitations](#limitations)

## Features

| Area | What it does |
|---|---|
| **LLM gateway** | Gemini, Groq, Mistral and a local Ollama model behind one interface, with retries, rate-limit handling, fallback chain, circuit breaker and cache |
| **Model routing** | Chooses by complexity, context fit, cost and remaining budget, and records the reason |
| **Structured output** | Schema validation with at most two repair attempts, then a safe failure and a review ticket |
| **Multi-product orders** | One message, several products: decomposed into lines, read in parallel, committed all-or-nothing |
| **Live ticket** | Every pipeline stage appears in the browser as it happens, streamed from the audit log |
| **Verification** | Independent second provider, field-level comparison, third-provider arbiter breaks ties, human approval for discounts / high value / injection |
| **Business rules** | Stock, units, minimums, discount caps, price floor, dates and authorization, all in code |
| **Clarification** | Asks for missing or conflicting details and completes the order from the reply; doubts about earlier messages carry over |
| **Cost control** | Project and per-user daily budgets; each call reserves its worst-case cost before it runs |
| **Long context** | Token-aware chunking, parallel summaries and a verbatim tail |
| **Security** | Injection scanning, untrusted-content delimiters, leak filter, grounding checks, RBAC, rate limits, security headers |
| **Model choice** | Users pick a model or Auto; a missing or rejected API key is reported by name, before any cost |
| **Live AI cost** | Each reply shows its cost; the conversation and daily totals grow with every prompt |
| **Order export** | Confirmed orders download as JSON (`GET /api/orders/{id}/export`); staff copies include the AI evidence |
| **Save to project** | **Save** buttons write JSON files into the project: `saved/orders/order-<id>.json` (`POST /api/orders/{id}/save`) and `saved/conversations/conversation-<id>.json` (`POST /api/conversations/{id}/save`); `SAVE_DIR` changes the folder |
| **Observability** | Full request trace, audit log, cost ledger and a separate dashboard |

## How it works

```mermaid
flowchart LR
  A[User message<br/>and document] --> B[Preprocess<br/>injection and conflict scan]
  B --> C[Context management<br/>budget check]
  C --> D[Model selection<br/>prompt build]
  D --> E[Extractor model]
  D --> F[Verifier model<br/>different provider]
  E --> G[Schema validation]
  F --> G
  G --> H{Fields agree?}
  H -- no --> I[Arbiter model<br/>picks a reading] --> J
  H -- yes --> J[Business rules<br/>and authorization]
  J -- rejected --> M[Audit and confirmation]
  J -- needs review --> N
  J -- approved --> K[(Order transaction)]
  N --> K
  K --> M
```

A model never sets a price, changes stock, grants a permission or confirms an order. Those happen only in
[rules.py](app/pipeline/rules.py) and [orders.py](app/pipeline/orders.py).

## Quick start

Requires Python 3.12 or newer. No API keys are needed: the default is a set of offline mock models.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env
uvicorn app.api:app --reload
```

Open <http://127.0.0.1:8000>, or run the Streamlit interface with `pip install -r requirements-streamlit.txt` then `streamlit run streamlit_app.py`.

| Demo account | Role | Can |
|---|---|---|
| `asha@dealdesk.demo`, `ravi@dealdesk.demo` | Restaurant manager | Order and ask questions |
| `rep@dealdesk.demo` | Supplier agent | Also approve, audit, and view the dashboard |
| `admin@dealdesk.demo` | Administrator | Also edit policy and catalog, run evaluations, inject faults |

The development password is `demo123`. Production refuses to start with it.

To fill a separate database with varied demo traffic:

```bash
DB_PATH=demo.db PROVIDER_MODE=mock python -m scripts.demo_traffic
DB_PATH=demo.db PROVIDER_MODE=mock uvicorn app.api:app
```

## Live models

Add keys to `.env` (copy `.env.example`). The project uses **three providers**, so extraction, verification and
arbitration always come from different vendors:

| Key | Provider | Default model | Role in routing |
|---|---|---|---|
| `GEMINI_API_KEY` | Google Gemini | `gemini-3.5-flash-lite` | Fast tier: everyday orders, verification |
| `GROQ_API_KEY` | Groq (OpenAI-compatible) | `openai/gpt-oss-20b`, `openai/gpt-oss-120b` | Open tier and strong tier: documents, conflicts, injections, long input |
| `MISTRAL_API_KEY` | Mistral (OpenAI-compatible) | `mistral-small-latest` | Fast tier, independent verifier / arbiter |
| `OLLAMA_BASE_URL`, `OLLAMA_MODELS` | Local Ollama | `qwen2.5:1.5b` (any; each family counts as a vendor) | Open-weight, self-hosted: cheapest tier, verification |

Ollama runs only on your machine, so a deployed server needs Ollama on the same host or cloud keys.

- With one provider, verification cannot be independent, so **every order goes to human approval**.
- With two, verification is independent but there is no third-provider arbiter.
- `/api/health` reports which of these applies.

Model names and prices are configurable. Defaults were collected on 30 November 2026 from secondary sources; check them
against each vendor before relying on cost figures.

## AI Operations dashboard

A separate page at `/dashboard` for supplier agents and administrators, also available in Streamlit under
**Workspace → AI Operations**. Filter by 24 hours, 7 days or 30 days.

| View | Shows |
|---|---|
| **Cost & budget** | Budget meter, projection, spend by model, stage and user, cache savings, blocked calls |
| **Tokens & context** | Input and output tokens, context window use, long-input condensing |
| **Models & routing** | Success rate, p50 and p95 latency, cost, routing reasons, labelled model comparison |
| **Reliability & security** | Failures, retries, fallbacks, breakers, schema validation, verification, injection attempts |
| **Workflow & outcomes** | Requests per stage, outcomes, rules triggered, per-request trace, evaluation status |

<details>
<summary>More screenshots</summary>

![Tokens and context](docs/screenshots/dashboard-tokens.png)
![Models and routing](docs/screenshots/dashboard-models.png)
![Reliability and security](docs/screenshots/dashboard-reliability.png)
![Workflow and outcomes](docs/screenshots/dashboard-workflow.png)

</details>

## Evaluation

```bash
pytest -q
```

The **Evaluation** tab runs ten end-to-end tasks, each in an isolated database, and exports the evidence as JSON:

1. Incomplete input
2. Contradictory information
3. Hallucination prevention
4. Invalid structured output
5. Prompt injection
6. Multi-model disagreement
7. Provider failure and fallback
8. Long context
9. Cost and budget limits
10. Business rules and transactions

All ten pass on the offline mock models. **They must be re-run on live models and on the deployed URL**, where real
models may word answers differently. The **Run comparison** button on the dashboard scores every configured model on the same labelled tasks.

## Deployment

**Vercel**

The repository is ready for Vercel: `api/index.py` exposes the FastAPI app, `vercel.json` sends every URL to it,
and `.vercelignore` keeps tests, docs and local databases out of the bundle.

1. On vercel.com, choose **Add New → Project** and import this GitHub repository. Leave Framework Preset as
   **Other**; no build or output settings are needed.
2. Under **Settings → Environment Variables**, add `GEMINI_API_KEY`, `GROQ_API_KEY` and `MISTRAL_API_KEY`.
   Optional: `APP_ENV=production` together with `DEMO_PASSWORD` (10+ characters, which then replaces `demo123`),
   and `ALLOW_FAULT_INJECTION=1` for the evaluation demo.
3. Do **not** set `OLLAMA_BASE_URL` (Vercel cannot reach a laptop) or `DB_PATH`.
4. Deploy, then open `/api/health` and check `"mode": "live"`.

Limits to know: Vercel only allows writes to `/tmp`, so the SQLite database lives at `/tmp/restaurantsupply.db`.
It is re-seeded with the demo accounts on a cold start, is lost when the instance is recycled, and is not shared
between instances. That is fine for a demo, but orders placed on Vercel are not permanent. For permanent data, use
a host with a persistent disk (below). Each request may run for up to 60 seconds (`maxDuration` in `vercel.json`).

**ByteXL Nimbus or any Python host**

| Setting | Value |
|---|---|
| Build | `pip install -r requirements.txt` |
| Start | `uvicorn app.api:app --host 0.0.0.0 --port $PORT --workers 1 --proxy-headers` |
| Health check | `/api/health` |
| Required secrets | `APP_ENV=production`, `DEMO_PASSWORD` (10+ characters), provider keys |
| Storage | `DB_PATH` on a persistent volume |

**Docker**

```bash
docker build -t restaurantsupply .
docker run -p 8000:8000 -v supply-data:/data --env-file .env -e APP_ENV=production \
  -e DB_PATH=/data/restaurantsupply.db -e DEMO_PASSWORD='choose-a-long-one' restaurantsupply
```

**Streamlit Community Cloud**: use `streamlit_app.py` as the main file, install `requirements-streamlit.txt` (Streamlit was moved out of `requirements.txt` to keep the Vercel bundle small), and put the same variables in Secrets. Its
storage is not durable across redeploys.

After deploying:

1. Check that `/api/health` shows `"mode": "live"`.
2. Place an order.
3. Run the evaluation with `ALLOW_FAULT_INJECTION=1` set for the demonstration only.

## Configuration

All variables are documented in [.env.example](.env.example). The main ones:

| Variable | Default | Purpose |
|---|---|---|
| `APP_ENV` | `development` | `production` enforces a strong password, hides `/docs`, turns fault injection off |
| `PROVIDER_MODE` | `auto` | `auto`, `live` or `mock` |
| `DB_PATH` | `restaurantsupply.db` | SQLite file |
| `ALLOW_FAULT_INJECTION` | `1` (`0` in production) | Admin-only evaluation switches |
| `CHAT_PER_MINUTE` | `30` | Per-user request limit |
| `USD_INR` | `93` | Price conversion |

Budgets, approval limits and the input-token limit are edited by an administrator in the **Policy** tab, and every change is audited.

## Project layout

```text
app/
  api.py               HTTP API, authentication, security headers, rate limits
  analytics.py         Dashboard aggregates, computed from the ledger tables
  ai/                  Gateway, providers, router, prompts, schemas, validator, fault injection
  pipeline/            Orchestrator, guards, structured calls, answers, drafts, long context, rules, orders, audit
  evals/               Ten evaluation tasks and the model comparison
static/                Procurement app (index.html, app.js, app.css) and dashboard (dashboard.html)
streamlit_app.py       Streamlit interface over the same pipeline
scripts/               Demo traffic generator
tests/                 Unit, API, evaluation and production tests
docs/                  Requirement map, AI walkthrough, screenshots
```

Further reading: [**pipeline walkthrough**](docs/PIPELINE.md) · [viva guide](docs/VIVA_GUIDE.md) · [proposal](docs/PROPOSAL.md) · [requirement map](docs/REPORT_MAP.md) · [AI walkthrough](docs/AI_WALKTHROUGH.md)

## Limitations

- Up to five products per message, in whole units. Quantities written as words depend on the model.
- A new product cannot be added to a half-finished order; it starts a new one.
- Relative dates such as "Friday" are kept as text for the supplier to confirm.
- Token counts are estimated before a call and replaced by the provider's figures afterwards. A call that times out may still be billed by the vendor.
- SQLite, the circuit breaker, budget reservations and rate limits are per process: run one worker. Scaling out needs PostgreSQL and a shared store such as Redis.
- Accounts are seeded; there is no self-service registration or password reset.
- Uploaded documents must be text. PDF and image extraction is not included.
