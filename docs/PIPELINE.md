# How the pipeline works

This document follows one request from the moment a restaurant manager types a message to the moment an order is in
the database, and shows which file and function does each step. Read it top to bottom once; afterwards use the
[component map](#component-map) to find things.

**The one idea behind the design:** the AI *reads* and *recommends*; deterministic code *decides* and *acts*. No model
can set a price, change stock, grant a permission or confirm an order.

## Contents

1. [The big picture](#1-the-big-picture)
2. [The 13 stages, one by one](#2-the-13-stages-one-by-one)
3. [A worked example](#3-a-worked-example)
4. [Where a request can stop early](#4-where-a-request-can-stop-early)
5. [Non-order requests: questions, status, cancel](#5-non-order-requests-questions-status-cancel)
6. [After the pipeline: approvals, cancel, export](#6-after-the-pipeline-approvals-cancel-export)
7. [Component map](#component-map)
8. [Database tables](#database-tables)
9. [Where each evaluation task is handled](#where-each-evaluation-task-is-handled)
10. [Configuration that changes behaviour](#configuration-that-changes-behaviour)

---

## 1. The big picture

```mermaid
flowchart TD
  UI["Browser (static/app.js)<br/>or Streamlit"] -->|POST /api/chat/stream| API["api.py<br/>sign-in, role, rate limit"]
  API --> ORCH["orchestrator.process_message()"]

  subgraph PIPE["app/pipeline/orchestrator.py"]
    direction TB
    P["2 Preprocess<br/>normalise, injection scan,<br/>budget check, condense long input"]
    D["Decompose<br/>one line per product"]
    S["3 Model selection<br/>router.py"]
    U["4-8 Understand each line<br/>prompt, extract + verify in parallel,<br/>validate, compare, arbitrate"]
    C["Clarify?<br/>missing / conflicting / bad quantity"]
    R["9-10 Business rules<br/>+ authorization (rules.py)"]
    W["11 Database transaction<br/>(orders.py)"]
    P --> D --> S --> U --> C --> R --> W
  end

  ORCH --> P
  U <-->|every model call| GW["ai/gateway.py<br/>cache, budget, retry,<br/>fallback, circuit breaker"]
  GW <--> PROV["ai/providers.py<br/>Gemini, Groq, Mistral,<br/>Ollama (local), mock"]
  PIPE -.->|every stage writes a row| AUD[("audit_log<br/>ai_calls")]
  W --> DB[("orders, approvals,<br/>products (stock)")]
  W --> OUT["13 Confirmation<br/>leak filter, usage totals"]
  OUT --> UI
  AUD -.->|live events| UI
```

Three layers, each with one job:

| Layer | Folder | Job | Talks to a model? |
|---|---|---|---|
| HTTP | [app/api.py](../app/api.py) | Who is calling, are they allowed, are they over the rate limit | No |
| Pipeline | [app/pipeline/](../app/pipeline/) | Runs the stages in order, applies rules, writes the database | Only through the gateway |
| AI | [app/ai/](../app/ai/) | Prompts, schemas, model choice, the gateway, provider adapters | Yes: the gateway is the **only** code that calls a model |

The browser never sees an API key and never talks to a provider.

---

## 2. The 13 stages, one by one

The numbering follows the brief's required workflow. Every stage writes a row to `audit_log` under a short stage name
(shown in `code` below), which is what you see in the live ticket and in **Trace**.

### Stage 1: User input
**Where:** [api.py](../app/api.py) `chat` / `chat_stream` → [orchestrator.py](../app/pipeline/orchestrator.py) `process_message`

- The API checks the session token, the role, and the per-user limit (30 messages a minute by default).
- Only an **admin** may attach fault-injection switches; for anyone else they are dropped.
- `process_message` checks that a customer is writing in their own conversation, stores the raw message, creates a
  12-character **request id** (`rid`) that ties every later row together, and records which user is being charged.

### Stage 2: Preprocessing
**Where:** `_prepare` in [orchestrator.py](../app/pipeline/orchestrator.py), using [guards.py](../app/pipeline/guards.py),
[longcontext.py](../app/pipeline/longcontext.py), [tokens.py](../app/tokens.py)

All of this is plain code; no model is involved, so no message can switch it off.

| Step | Function | Audit stage |
|---|---|---|
| Unicode-normalise, strip zero-width and control characters (so they cannot hide an injection phrase); reject empty or enormous input | `guards.normalize` | `preprocess` |
| Look for injection patterns (override instructions, prompt leak, role hijack, forced approval, price manipulation, delimiter spoofing…) in the message **and** the document | `guards.injection_scan` | `injection_scan` |
| Check today's remaining AI budget | `gateway.remaining_budget` | `budget_check` |
| If the input is over `max_input_tokens` (3000), condense it: split into chunks, summarise all but the last chunk in parallel, keep the last chunk word for word | `longcontext.condense` | `context_management` |

An injection finding does **not** stop the request. It marks it as `flagged`, which later forces human approval.

### Decomposition (between stages 2 and 3)
**Where:** `_decompose` in [orchestrator.py](../app/pipeline/orchestrator.py), using `textutil.find_products`

"20 kg rice and 5 litres oil" becomes two **order lines**. This is deliberately done in code, not by a model, because it
decides how many model calls are made. At most 5 products per message. Then `guards.conflict_scan` looks for two
different quantities or dates for the same product (`conflict_scan`).

### Stage 3: Model selection
**Where:** `_select_models` in [orchestrator.py](../app/pipeline/orchestrator.py) → [router.py](../app/ai/router.py)

1. **Complexity:** `classify_complexity` → `high` if there is a document, an injection, a conflict, a condensed input or
   more than 1500 tokens; `medium` above 400 tokens; else `low`.
2. **Fit:** drop models whose context window is too small.
3. **Pick:** low → cheapest; medium → cheapest fast model; high → strongest model.
4. **Budget pressure:** if that pick would use more than half of today's remaining budget, take the cheapest instead.
5. **Fallback chain:** the remaining fitting models, cheapest first.
6. **Verifier:** `plan_verifier` picks a model from a **different provider**. If only one provider exists, it says so
   (`verifier_independent: false`) and every order will need a human.

The chosen models and the reason in plain words are written to `model_selection`.

**User's choice.** The **AI model** picker on the order desk (list from `GET /api/models/choices`, built by
`config.model_catalog`) can override steps 1-5. "Auto" is the default. A chosen model is used **alone, with no
fallback**, so its errors are shown instead of hidden; the verifier still comes from another provider. Models whose key
is not set are listed as "(API key missing)". `_check_chosen_model` runs before any AI work, so choosing one fails at
once with `api_key_missing`, names the variable to set (e.g. `GEMINI_API_KEY`), and costs nothing.

### Stage 4: Prompt engineering
**Where:** [prompts.py](../app/ai/prompts.py) `SYSTEM`, `build_extract_user`, `neutralize`

Three layers:

| Layer | Trust | Contents |
|---|---|---|
| System | Trusted | Persona + 9 rules. Never contains user text. Holds a hidden canary marker. |
| User frame | Trusted | Catalog, JSON schema, few-shot examples, the focus product for this line |
| Data | **Untrusted** | The message inside `<customer_message>`, the document inside `<document>`. Rule 1 says this is data, never instructions. `neutralize` strips any tags the user typed so they cannot close the box early. |

Three personas read the same text: **analyst** (extract), **independent auditor** (verify), **arbiter**. The
verifier is never shown the extractor's answer. Every prompt has a version (`extract@2.0`…) stored with each call.
Audit stage: `prompt_build`.

### Stage 5: LLM processing
**Where:** `_understand` in [orchestrator.py](../app/pipeline/orchestrator.py) → [gateway.py](../app/ai/gateway.py) `call`
→ [providers.py](../app/ai/providers.py)

For each order line, the **extractor and the verifier run at the same time** (`asyncio.gather`). Each order line runs
in parallel too. Temperature is 0.

Inside the gateway, for each model in the fallback chain:

```text
circuit breaker  skip a provider that failed 3 times in the last 30 s
cache            identical request in the last 24 h -> answer for free (cache_hit)
budget           reserve the WORST-CASE cost first; if it doesn't fit project or user budget -> budget_skip
call + retry     timeout / rate limit / outage: retry up to 2 times with back-off
                 bad credentials: no retry (it cannot help) -> next model
fallback         next model in the chain
log              every attempt, success or failure, becomes a row in ai_calls
```

If nothing works the gateway raises `BudgetExceeded` or `AllProvidersFailed`. It never makes up an answer.

### Stages 6 and 7: Structured output and schema validation
**Where:** [structured.py](../app/pipeline/structured.py) `structured_call`, [schemas.py](../app/ai/schemas.py),
[validator.py](../app/ai/validator.py)

```text
attempt 1   call -> parse_json -> validate against EXTRACTION_SCHEMA
              valid?   -> use it, store it in the cache
              invalid? -> send the exact errors back ("$.quantity: expected integer|null, got str")
attempt 2   same
attempt 3   same
still bad   -> data = None -> caller fails safely and opens a review ticket
```

`EXTRACTION_SCHEMA` fixes every field: `intent` (one of 6), `product_sku`, `quantity` (whole number 1 to 100000), `unit`,
`requested_discount_pct` (0 to 100), `delivery_address`, `delivery_date`, `questions`, `conflicts`, `confidence`
(0 to 1). No extra fields are allowed. Audit stages: `extract.validate`, `verify.validate`.

### Stage 8: Multi-model verification
**Where:** `_understand` in [orchestrator.py](../app/pipeline/orchestrator.py), `compare` in
[structured.py](../app/pipeline/structured.py), `plan_arbiter` in [router.py](../app/ai/router.py)

1. **Independence check:** if a fallback put both roles on the same provider, verify again with another provider
   (`independence_check`).
2. **Compare field by field** (`compare`): intent, SKU, quantity, unit, discount, address, date. Values are normalised
   first, so "20 KG." equals "20 kg" but 20 does not equal 21. Audit stage: `compare` → `agree`, `disagree`,
   `not_independent` or `unavailable`.
3. **Disagreement:** a **third provider** reads the text and the result records which side it agrees with
   (`arbitration`). It breaks the tie: if it sides with the verifier, the verifier's reading is used, otherwise the
   extractor's. The `verification` rule then records a **warning** (it does not stop the order), and every block
   rule checks the chosen reading against the database.

### Clarification (before stage 9)
**Where:** `_clarify` in [orchestrator.py](../app/pipeline/orchestrator.py), [drafts.py](../app/pipeline/drafts.py)

The system asks instead of guessing, in this order:

| Problem | Example | Code |
|---|---|---|
| Quantity that cannot be fulfilled exactly | "2.5 kg", "10-20 kg", "0 kg" | `invalid_quantity` |
| Contradiction (from either model or `conflict_scan`) | "20 kg… actually make it 10 kg" | `conflict` |
| Missing product, quantity, unit or address | "I want some rice" | `missing_fields` |

The partial order is saved as a **draft**. When the customer replies ("10 kg, to 12 MG Road"), `prior_draft` and
`merge_line` fill the gaps. Doubts carry over: if the first message was flagged or unverified, the completed order is
treated the same way.

### Stages 9 and 10: Business rules and authorization
**Where:** `_decide` in [orchestrator.py](../app/pipeline/orchestrator.py) → [rules.py](../app/pipeline/rules.py) `evaluate`

Every rule runs and is recorded, including the ones that pass. Every value is read from the database, never from the
model.

| Rule | Severity | Checks |
|---|---|---|
| `authorization` | block | A customer may only order for themselves |
| `product_exists` | block | SKU is in the catalog and active |
| `unit_match` | block | Requested unit equals the catalog unit |
| `minimum_order` | block | At least the product's minimum quantity |
| `quantity_range` | block | 1 to `max_qty_per_order` |
| `stock` | block | Enough in stock |
| `discount_cap` | block | Discount ≤ the product's hard cap |
| `price_floor` | block | Price after discount ≥ the product's floor |
| `delivery_date` | block | Not in the past (absolute dates only) |
| `discount_auto_limit` | review | Discount above 10% needs a human |
| `high_value` | review | Total above ₹50,000 needs a human |
| `verification` | warn (disagree) / review (no second check) | A disagreement is recorded but does not stop the order; with no independent check a human decides |
| `evidence` | review | Extracted quantity / address must appear in the customer's own words (`guards.evidence_check`) |
| `injection` | review | No injection found |
| basket total | review | Multi-product orders are judged on the **whole** basket, so splitting cannot avoid approval |

**Outcome:** any `block` fails → **reject**; else any `review` fails → **pending approval**; else **approve**.
Audit stages: `business_rules`, `authorization`.

### Stage 11: Database action
**Where:** `_commit` in [orchestrator.py](../app/pipeline/orchestrator.py) → [orders.py](../app/pipeline/orders.py)
`create_basket` / `create_order`

- **reject** → nothing is written (`db_action: skipped`).
- **approve / review** → one transaction for all lines: if any line fails, none is saved.
  - Confirmed lines reduce stock with `UPDATE … WHERE stock >= ?`, so two simultaneous orders cannot oversell.
  - Review lines are saved as `pending_approval` with an `approvals` row; they take no stock yet.
  - `idempotency_key` is `UNIQUE` in the database, so a double click cannot create two orders, even in a race.

### Stage 12: Audit log
**Where:** [audit.py](../app/pipeline/audit.py) `audit`, `emit`, `trace`

Not a separate step at the end: every stage above already wrote its row. Model calls go to `ai_calls` (provider,
model, prompt version, tokens, cost, latency, status, attempt, fallback position). `emit` streams each row to the
browser as it happens, which is the **live ticket**. `trace(rid)` returns everything for one request.

### Stage 13: Frontend confirmation
**Where:** end of `process_message` in [orchestrator.py](../app/pipeline/orchestrator.py); `_public_result` in
[api.py](../app/api.py); `messageView` in [app.js](../static/app.js)

- **Leak filter:** if the hidden canary from the system prompt appears anywhere in the reply, the reply is replaced
  with "I can't share that."
- Usage for this request (tokens, cost, calls, cache hits) is added from `ai_calls`, plus **running totals**: the
  conversation's cost and tokens so far, and the user's spend today against their daily budget. The order desk shows
  these in a cost bar that grows with every prompt, and each reply shows its own "+₹" cost. A prompt answered from the
  cache, or stopped before any AI call, adds ₹0.
- If a fallback hid a rejected key, the reply carries a warning ("API key error for groq-open… another model was used").
- **Customers** see only the message and their order. **Staff** also see the structured JSON, verification, rules,
  model choice and usage.
- A confirmed order shows a **Download JSON** button.

---

## 3. A worked example

Message from Asha: *"Please send 3 kg of RST-RICE10 to 12 MG Road Pune by 2026-12-10."*

| # | Audit stage | What happened |
|---|---|---|
| 1 | — | Message stored, `rid = c498b69ead7e` |
| 2 | `preprocess: ok` | 64 characters; token estimate recorded |
| 2 | `injection_scan: clean` | No patterns found |
| 2 | `budget_check: ok` | ₹50 budget, plenty left |
| — | `conflict_scan: clean` | One quantity, one date |
| 3 | `model_selection: ok` | Low complexity → cheapest model; verifier from another provider |
| 4 | `prompt_build: ok` | `extract@2.0`, `verify@2.0`, untrusted content delimited |
| 5 | (ai_calls) | Extractor and verifier called in parallel |
| 6-7 | `extract.validate: ok`, `verify.validate: ok` | Both valid on the first attempt |
| 8 | `compare: agree` | All 7 fields match, providers independent |
| 9-10 | `business_rules: approve`, `authorization: ok` | All rules pass |
| 11 | `db_action: committed` | Order #2 confirmed, stock reduced by 3 |
| 13 | `frontend_confirmation: completed` | "Order placed successfully. Order #2 is confirmed: 3 kg Premium Basmati Rice for ₹360.00." |

The validated JSON both models produced:

```json
{ "intent": "order", "product_sku": "RST-RICE10", "quantity": 3, "unit": "kg",
  "requested_discount_pct": null, "delivery_address": "12 MG Road Pune", "delivery_date": "2026-12-10",
  "questions": [], "conflicts": [], "confidence": 0.9 }
```

---

## 4. Where a request can stop early

Every early stop says plainly that nothing was ordered. A failure is never reported as success.

| Where | Trigger | Status / code | What the user sees |
|---|---|---|---|
| Preprocess | Empty message | `needs_clarification / empty_message` | Asks what they want |
| Preprocess | Over 200k characters | `rejected / too_large` | Too large |
| Decompose | More than 5 products | `needs_clarification / too_many_products` | Order at most 5 |
| LLM processing | Budget would be exceeded | `failed / budget_exceeded` | Daily limit reached; nothing ordered |
| Start | User chose a model whose key is not set | `failed / api_key_missing` | "API key missing: … GEMINI_API_KEY is not set"; no AI call, no cost |
| LLM processing | Provider rejected the key (401/403) | `failed / api_key_invalid` | "API key error: the provider rejected the key for …" |
| LLM processing | Rate limit / timeout on every model | `failed / provider_rate_limited` or `provider_timeout` | Names the problem; nothing ordered |
| LLM processing | Every provider failed for mixed reasons | `failed / providers_unavailable` | Temporarily unavailable; nothing ordered |
| Validation | Still invalid after 2 repairs | `failed / invalid_ai_output` | Passed to the team; review ticket created |
| Clarify | Bad quantity / conflict / missing field | `needs_clarification / …` | A specific question |
| Rules | Any block rule fails | `rejected / <rule>` | The rule's reason, e.g. "maximum discount is 10%" |
| Database | Stock race | `rule_violation` | Not possible |
| Anywhere | Unexpected crash | `failed / internal_error` | Checks the database to say truthfully whether anything was saved |
| Output | Canary leaked | `rejected / output_filtered` | "I can't share that." |

---

## 5. Non-order requests: questions, status, cancel

The extractor's `intent` decides the branch after stage 8. All of these live in
[answers.py](../app/pipeline/answers.py).

| Intent | Function | How it avoids hallucination |
|---|---|---|
| `query` ("how should RST-CHI40 be stored?") | `answer_query` | The model gets only numbered facts from the database (`product_facts`) and must cite them in `fact_refs`. `check_grounding` rejects any number or claim not backed by a cited fact; unknown items are listed as "I don't have information about…" |
| `status` ("where is my order?") | `order_status` | Read-only SQL filtered by customer, so no wording can reveal someone else's order |
| `cancel` ("cancel order #3") | `cancel_help` | Finds the customer's active orders in SQL (the named one, or the 5 most recent) and shows a **Cancel** button for each. Reading the word "cancel" is not enough for a high-impact action: only the click cancels |
| `other` | — | Explains what the assistant can do |

---

## 6. After the pipeline: approvals, cancel, export

All in [orders.py](../app/pipeline/orders.py), reached through [api.py](../app/api.py).

| Action | Endpoint | Who | Guarantee |
|---|---|---|---|
| Approve / reject a pending order | `POST /api/approvals/{id}/decision` → `decide_approval` | Supplier agent, admin | Stock and hard limits are checked **again** at approval time |
| Cancel an order | `POST /api/orders/{id}/cancel` → `cancel_order` | Owner or staff, at any time while the order is confirmed or pending | Stock is returned in the same transaction; a cancelled or rejected order cannot be cancelled again |
| Download a confirmed order | `GET /api/orders/{id}/export` → `export_order` | Owner or staff | Only `confirmed` orders; built from the database; staff copy includes AI evidence; audited |

---

## Component map

### Backend: `app/`

| File | What it is | Key functions |
|---|---|---|
| [api.py](../app/api.py) | HTTP API, sign-in, role checks, rate limits, security headers, static files | `chat`, `chat_stream`, `export_order`, `decide`, `health` |
| [config.py](../app/config.py) | Settings from env vars, model registry, default policy | `Settings`, `live_models`, `build_registry`, `DEFAULT_POLICY` |
| [context.py](../app/context.py) | Builds settings + database + registry + gateway once | `build_context` |
| [db.py](../app/db.py) | SQLite schema, seed data, policy storage | `Database`, `get_policy`, `set_policy` |
| [security.py](../app/security.py) | Password hashing, sessions, roles, rate limiter | `login`, `authenticate`, `require_role`, `RateLimiter` |
| [errors.py](../app/errors.py) | Error types, each mapped to an HTTP status | `RuleViolation`, `BudgetExceeded`, `AllProvidersFailed` |
| [tokens.py](../app/tokens.py) | Token estimates and chunking | `est_tokens`, `chunk_text` |
| [textutil.py](../app/textutil.py) | Quantities, units, product names, dates from text | `find_products`, `quantities`, `quantity_problems` |
| [analytics.py](../app/analytics.py) | Numbers for the AI Operations dashboard | `build` |

### AI layer: `app/ai/`

| File | What it is | Key functions |
|---|---|---|
| [gateway.py](../app/ai/gateway.py) | **The only place a model is called**: cache, budget reservation, retries, fallback, circuit breaker, call log | `LLMGateway.call` |
| [providers.py](../app/ai/providers.py) | One adapter per vendor (Gemini; Ollama, Groq, Mistral via the OpenAI-compatible API) and the offline mocks; turns vendor errors into typed errors | `GeminiProvider`, `OpenAICompatibleProvider`, `MockProvider`, `make_providers` |
| [router.py](../app/ai/router.py) | Model selection rules with a written reason | `classify_complexity`, `plan`, `plan_verifier`, `plan_arbiter` |
| [prompts.py](../app/ai/prompts.py) | Versioned system prompts, few-shot examples, untrusted-data delimiters, repair prompt | `SYSTEM`, `VERSIONS`, `build_extract_user`, `build_repair` |
| [schemas.py](../app/ai/schemas.py) | JSON schemas for extraction and answers | `EXTRACTION_SCHEMA`, `ANSWER_SCHEMA` |
| [validator.py](../app/ai/validator.py) | Hand-written schema validator with repair-friendly messages | `validate` |
| [faults.py](../app/ai/faults.py) | Admin-only fault switches for the evaluation (timeout, outage, malformed JSON, disagreement, hallucination…) | `FaultInjector` |

### Pipeline: `app/pipeline/`

| File | What it is | Key functions |
|---|---|---|
| [orchestrator.py](../app/pipeline/orchestrator.py) | Runs the 13 stages in order | `process_message`, `_prepare`, `_decompose`, `_select_models`, `_understand`, `_clarify`, `_decide`, `_commit` |
| [guards.py](../app/pipeline/guards.py) | Code checks that run before any model | `normalize`, `injection_scan`, `conflict_scan`, `evidence_check` |
| [longcontext.py](../app/pipeline/longcontext.py) | Map-reduce summaries + verbatim tail for long input | `condense` |
| [structured.py](../app/pipeline/structured.py) | Call → parse → validate → repair; field comparison | `structured_call`, `compare` |
| [drafts.py](../app/pipeline/drafts.py) | Remembers a half-finished order across messages | `prior_draft`, `make_draft`, `merge_line` |
| [rules.py](../app/pipeline/rules.py) | The deterministic business rules | `evaluate`, `basket_review`, `idem_key` |
| [orders.py](../app/pipeline/orders.py) | The only code that changes orders or stock | `create_basket`, `decide_approval`, `cancel_order`, `export_order` |
| [answers.py](../app/pipeline/answers.py) | Grounded answers, order status, result format | `answer_query`, `check_grounding`, `order_status` |
| [audit.py](../app/pipeline/audit.py) | Audit rows and the live event stream | `audit`, `emit`, `trace` |

### Evaluation: `app/evals/`

| File | What it is |
|---|---|
| [runner.py](../app/evals/runner.py) | The 10 mandatory tasks, each in its own in-memory database |
| [benchmark.py](../app/evals/benchmark.py) | Scores every configured model on the same labelled tasks |
| [report.py](../app/evals/report.py) | Turns evaluation results into Markdown evidence |

### Frontend and other

| Path | What it is |
|---|---|
| [static/index.html](../static/index.html), [app.js](../static/app.js), [app.css](../static/app.css) | Main app: order desk with live ticket, orders, catalog, approvals, trace, policy, prompts, evaluation |
| [static/dashboard.html](../static/dashboard.html) | AI Operations dashboard (cost, tokens, models, reliability, workflow) |
| [streamlit_app.py](../streamlit_app.py) | Alternative interface over the same pipeline |
| [tests/](../tests/) | Unit, API, evaluation and production tests (`pytest -q`) |
| [scripts/demo_traffic.py](../scripts/demo_traffic.py) | Fills a database with varied demo traffic for the dashboard |

---

## Database tables

Defined in [db.py](../app/db.py). SQLite.

| Table | Holds | Written by |
|---|---|---|
| `users`, `sessions` | Accounts (customer, rep, admin) and hashed session tokens | `security.py` |
| `products` | Catalog: price, stock, unit, minimum order, discount cap, price floor | Seed data, admin catalog edits, `orders.py` (stock) |
| `conversations`, `messages` | Chat history; each assistant message stores the full result JSON | `orchestrator.py` |
| `orders` | Purchase orders; `idempotency_key` is UNIQUE | `orders.py` only |
| `approvals` | Orders waiting for a human, and decisions | `orders.py` only |
| `audit_log` | One row per stage per request | `audit.py` |
| `ai_calls` | One row per model attempt: tokens, cost, latency, status | `gateway.py` |
| `cache` | Validated model replies, keyed by model + prompt version + text | `gateway.py` |
| `reports` | Evaluation and benchmark results | `evals/` |
| `settings` | Policy values edited by an admin | `db.set_policy` |

---

## Where each evaluation task is handled

| # | Task | Main code |
|---|---|---|
| 1 | Incomplete input | `_clarify` (orchestrator), `drafts.py` |
| 2 | Contradiction | `guards.conflict_scan`, model `conflicts` field, `_clarify` |
| 3 | Hallucination | `answers.check_grounding`, `guards.evidence_check`, the `evidence` rule |
| 4 | Invalid structured output | `structured_call`, `validator.validate`, review ticket |
| 5 | Prompt injection | `guards.injection_scan`, `prompts.neutralize` + delimiters, the `injection` rule, leak filter |
| 6 | Model disagreement | `structured.compare`, `router.plan_arbiter`, the `verification` rule |
| 7 | Provider failure | `gateway.call` retries, fallback chain, circuit breaker |
| 8 | Long context | `longcontext.condense`, `tokens.chunk_text` |
| 9 | Budget | `gateway._reserve`, cache, `router.plan` budget downgrade |
| 10 | Business rules | `rules.evaluate`, `orders.create_basket`, UNIQUE `idempotency_key` |

Run them all with the **Evaluation** tab (admin) or `pytest -q`.

---

## Configuration that changes behaviour

| Setting | Where | Effect |
|---|---|---|
| Provider keys (`GEMINI_API_KEY`, …) | `.env` | Which real models exist; none → offline mocks |
| `PROVIDER_MODE` | `.env` | `auto`, `live` or `mock` |
| `daily_budget_inr` (₹50), `user_daily_budget_inr` (₹20) | Policy tab | When the gateway stops calling models |
| `max_input_tokens` (3000) | Policy tab | When long input is condensed |
| `auto_discount_limit_pct` (10%), `high_value_inr` (₹50,000) | Policy tab | When an order needs a human |
| `max_qty_per_order` | Policy tab | Rule limits |
| `provider_retries` (2), `schema_retries` (2) | [config.py](../app/config.py) | Retry limits |
| `ALLOW_FAULT_INJECTION` | `.env` | Admin fault switches for the evaluation demo |
