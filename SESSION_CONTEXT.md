# Session context: RestaurantSupply AI (CA4 final project)

Paste this file into a new session to continue. Last updated 2 December 2026.

## The project

- **What:** RestaurantSupply AI. Restaurant managers write supply orders in plain language. One AI model extracts a
  structured JSON order, a second model from a different vendor checks it, and deterministic rules in code decide
  whether a purchase order is written to the database. Everything is audited.
- **Why:** semester final project, course CSB312 Generative AI Foundations, CA4, 30 marks (10 implementation,
  10 viva, 10 report). The brief requires 3+ LLM providers, schema validation, multi-model verification, business
  rules, budget control, long-context handling, 10 evaluation tasks, and deployment on ByteXL Nimbus.
- **Folder:** `/Users/jawanthimandi/Downloads/dealdesk` (old working name "DealDesk"; demo accounts still use
  `@dealdesk.demo`).
- **Stack:** Python 3.14, FastAPI + uvicorn, SQLite, vanilla JS frontend (`static/`), optional Streamlit UI
  (`streamlit_app.py`), pytest.

## How to run

```bash
cd /Users/jawanthimandi/Downloads/dealdesk
source .venv/bin/activate
uvicorn app.api:app --reload            # uses restaurantsupply.db
# or: DB_PATH=demo.db uvicorn app.api:app --reload   (the user has been using demo.db)
PROVIDER_MODE=mock pytest -q             # 94 tests, all passing
```

Open http://127.0.0.1:8000. Accounts (password `demo123`): `asha@dealdesk.demo` / `ravi@dealdesk.demo`
(restaurant managers), `rep@dealdesk.demo` (supplier agent), `admin@dealdesk.demo` (administrator).

## AI providers

- The project uses **Gemini + Groq + Mistral + local Ollama** (4 independent vendors). Claude / the Anthropic API
  was removed on 2 December 2026 at the user's request (adapter, config, `anthropic` dependency, tests, docs).
- `.env` now exists with `GEMINI_API_KEY`, `GROQ_API_KEY`, `MISTRAL_API_KEY` and
  `OLLAMA_BASE_URL=http://localhost:11434` with `OLLAMA_MODELS=qwen2.5:1.5b`. Each Ollama model family counts as a
  separate vendor.
- Live models: gemini-fast (fast), groq-open (open), groq-strong `openai/gpt-oss-120b` (strong), mistral-small (fast),
  ollama-qwen2.5-1.5b (open).
- Routing: Groq gpt-oss-120b = strong tier (hard input); Gemini / Mistral = fast tier; Ollama / Groq 20b = cheapest.

## Demo-friendly changes (2 December 2026, at the user's request)

- **Repeat orders allowed:** the `duplicate` rule and the 24 h window are gone; every order gets a unique
  idempotency key. Eval task 10 now expects the same order twice to give two confirmed orders.
- **Model disagreement no longer needs approval:** the arbiter breaks the tie (verifier's reading if it sides with
  the verifier, else the extractor's), the `verification` rule records a `warn`, and the block rules check the
  chosen reading. Discounts above 10%, orders above ₹50,000, injection, and "no independent check" still go to
  human approval. Eval tasks 5 and 10 inject the bad-discount fault into both models so the rule is what stops it.

## Done in this session

1. Reviewed the whole project against the CA4 brief. All code requirements are met, and all 10 evaluation tasks
   pass on the mock models.
2. **Order JSON download:** `GET /api/orders/{id}/export`, confirmed orders only; the restaurant manager sees only
   their own orders. Staff copies include `ai_evidence`. There's a Download JSON button in the chat reply and on the
   Orders page, and in Streamlit.
3. **`docs/PIPELINE.md`:** a full walkthrough of the 13 stages, with each component's file and function, failure
   paths, tables, and where each evaluation task is handled. Linked from the README.
4. **Cancellation any time** (the 120-minute limit and `cancel_window_minutes` were removed). Typing
   "cancel order #N" in chat shows a Cancel button; only the click cancels. Streamlit has a cancel option too.
5. **Model picker:** an "AI model" dropdown (Auto, or any model). A chosen model runs without fallback.
   `GET /api/models/choices` also lists models without keys, marked "(API key missing)".
6. **Key errors:** `api_key_missing` (fails before any call, names the env variable), `api_key_invalid`,
   `provider_rate_limited`, `provider_timeout`. If a fallback hid a rejected key, the reply carries a warning.
7. **Live AI cost:** a cost bar on the order desk shows the conversation total, the last prompt's cost, and today's
   spend against the budget. Each reply shows its own cost. Restaurant managers see cost too. Repeated identical
   prompts cost ₹0 because of the cache (intended).
8. **Claude provider removed** (later, at the user's request). Provider setup is tested in `tests/test_providers_setup.py`.
9. **Database page:** staff-only, read-only. Sidebar → Database shows the file path, every table with its row count,
   and the newest rows (`GET /api/database`, `inspect_database` in `app/db.py`). It hides password and session
   hashes, and its WAL checkpoint makes external SQLite viewers show current data.

## Still to do (the user's actions are required)

- [ ] Create `.env` with Gemini + Anthropic keys and Ollama; run the Evaluation tab (admin) on live models; fix
      anything that fails.
- [ ] Deploy on ByteXL Nimbus (compulsory). Ollama won't be reachable there unless it runs on the same host. Set
      `DB_PATH` to persistent storage, plus `APP_ENV=production` and `DEMO_PASSWORD` (10+ characters).
- [ ] Run the evaluation on the deployed URL; collect a screenshot per task.
- [ ] Write the report (10 marks); source material is in `docs/` (REPORT_MAP, PIPELINE, VIVA_GUIDE,
      AI_WALKTHROUGH, PROPOSAL).
- [ ] Keep evidence of the title approval (`docs/PROPOSAL.md` is ready to submit).

## Known issues and gotchas

- **Git:** the git repository root is the home folder (`/Users/jawanthimandi`), not this project, and the project is
  untracked. Recommended: `git init` inside `dealdesk/`. Nothing has been committed this session.
- **Which database:** the app writes to whatever `DB_PATH` says. The user thought data wasn't saved because they
  were viewing `restaurantsupply.db` / `dealdesk.db` while the server used `demo.db`. `dealdesk.db` is stale and
  unused.
- **Naming:** the title is "RestaurantSupply AI", but the folder and accounts say "dealdesk". Rename, or be ready to
  explain it in the viva.
- **Tests and the cache:** tests that check cost must use unique prompt text, or the cache returns ₹0.

## Key files

| Area | File |
|---|---|
| Pipeline (13 stages) | `app/pipeline/orchestrator.py` |
| Business rules | `app/pipeline/rules.py` |
| Orders, cancel, export | `app/pipeline/orders.py` |
| LLM gateway (retry, fallback, budget, cache) | `app/ai/gateway.py` |
| Providers (Gemini, Groq, Mistral, Ollama, mock) | `app/ai/providers.py` |
| Model list, model catalogue, policy defaults | `app/config.py` |
| Routing | `app/ai/router.py` |
| Prompts and schemas | `app/ai/prompts.py`, `app/ai/schemas.py` |
| Database schema and inspector | `app/db.py` |
| HTTP API | `app/api.py` |
| Frontend | `static/app.js`, `static/app.css`, `static/dashboard.html` |
| Evaluation tasks | `app/evals/runner.py` |
| Docs | `README.md`, `docs/PIPELINE.md`, `docs/REPORT_MAP.md`, `docs/VIVA_GUIDE.md` |
