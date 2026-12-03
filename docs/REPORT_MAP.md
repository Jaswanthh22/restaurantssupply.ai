# CA4 requirement map

Status: **Done** = implemented and covered by automated tests on the offline mock models.
**Action** = needs the student, a live key, or the Nimbus platform.

## Phases

| Phase | Status | Where |
|---|---|---|
| 1 Project definition and title approval | **Action** | Approval evidence is not in this repository |
| 2 Full-stack foundation | Done | `api.py`, `db.py`, `security.py`, `static/`, `streamlit_app.py` |
| 3 LLM gateway, three or more providers, open-weight | Done in code; **Action**: supply keys | `gateway.py`, `providers.py`, `config.py` (Gemini, Groq open-weight, Mistral, Ollama) |
| 4 Model selection, fallback, recorded reason, comparison | Done | `router.py`, `evals/benchmark.py`, dashboard: Models & routing |
| 5 Prompt engineering | Done | `prompts.py`: layers, personas, few-shot, versions, delimiters |
| 6 Structured output and validation | Done | `schemas.py`, `validator.py`, `structured.py` (1 + 2 retries) |
| 7 Multi-stage orchestration | Done | Decomposition into order lines, parallel extract and verify, conditional arbiter, multi-turn clarification |
| 8 Multi-model verification | Done | Provider independence is checked on the models that actually answered; re-verified or sent to a human otherwise |
| 9 Deterministic business logic | Done | `rules.py`, `orders.py`; limits re-checked at approval |
| 10 Cost, token and context management | Done | Reservations, project and user budgets, cache, `tokens.py`, `longcontext.py`; dashboard: Cost & budget, Tokens & context |
| 11 Security and failure handling | Done | `guards.py`, leak filter, grounding, idempotency, rate limits, security headers |
| 12 Database, audit, observability | Done | `audit_log`, `ai_calls`, `reports`; dashboard: Reliability & security, Workflow & outcomes |
| 13 Evaluation | Done on mocks; **Action**: live run | `evals/runner.py`; results stored and downloadable |
| 14 Deployment on ByteXL Nimbus | **Action** | `Dockerfile` and README settings provided; deploy, then test the deployed URL |
| 15 Report and viva | **Action** | Use this map, `AI_WALKTHROUGH.md`, the evidence JSON and the dashboard |

## Evaluation tasks

| # | Task | Mechanism |
|---|---|---|
| 1 | Incomplete input | `missing_fields`, then the reply completes the draft (`merge_draft`) |
| 2 | Contradiction | `guards.conflict_scan` (per product) plus conflicts reported by the models |
| 3 | Hallucination | Facts-only answers and `check_grounding`; `evidence_check` on extracted values |
| 4 | Invalid output | Validator, bounded repair, review ticket |
| 5 | Prompt injection | Scan, delimiters, human review; rules reject even if a model obeys |
| 6 | Disagreement | `compare`, arbiter tie-break, warning |
| 7 | Provider failure | Retry, fallback, circuit breaker, controlled failure |
| 8 | Long context | Chunk, summarise, verbatim tail |
| 9 | Budget | Pre-call reservation, project and user limits, cache |
| 10 | Business rules | Caps, stock, dates, authorization, all-or-nothing baskets |

## Report evidence still to collect

- Title approval
- Nimbus frontend URL and deployment screenshots
- Evaluation JSON and model comparison from live models on the deployed URL
- A frontend screenshot per evaluation task
