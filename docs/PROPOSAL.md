# Project proposal

**Title:** RestaurantSupply AI: verified natural-language procurement for restaurants

**Course:** CSB312 Generative AI Foundations, CA 4

## Problem statement

Restaurants order ingredients through chat messages that are often incomplete, contradictory or informal. Staff retype
them into an ordering system, which is slow and causes wrong quantities, missed limits and duplicate orders. A language
model can read such messages, but allowing it to place orders directly would expose prices and stock to hallucination
and prompt injection.

## Objective

Convert free-text requests into validated purchase orders, with independent model verification, deterministic business
rules and a complete audit trail.

## Users

| User | Needs |
|---|---|
| Restaurant manager | Order, ask about products, check and cancel orders |
| Supplier agent | Decide on uncertain orders, inspect evidence |
| Administrator | Set budgets and limits, run the evaluation |

## Scope

- **Input:** natural-language messages (one or several products) and optional text documents
- **AI output:** JSON with intent, product, quantity, unit, discount, address, date, questions and conflicts; grounded answers
- **Database entities:** users, sessions, products, conversations, messages, orders, approvals, audit log, AI calls, cache, settings, reports
- **Business actions:** create, approve, reject and cancel orders; reserve stock; edit catalog and policy

## Planned AI workflow

User input → preprocessing and injection scan → decomposition into order lines → model selection → prompt construction →
parallel extraction and independent verification → schema validation with bounded repair → field comparison and
arbitration → business rules → authorization → atomic database transaction → audit log → confirmation

## Models

At least three vendors behind one backend gateway: Gemini, Groq (open-weight), Mistral, and self-hosted models through Ollama.

## Phases

| Phase | Implementation |
|---|---|
| 1 Definition | This proposal |
| 2 Full stack | FastAPI, SQLite, browser interface, role-based sign-in |
| 3 Gateway | One service layer, vendor adapters, retries, rate-limit handling, logging |
| 4 Model selection | Complexity, context, cost and budget rules; fallback; recorded reason; benchmark |
| 5 Prompts | System and user layers, personas, few-shot, versions, untrusted-data delimiters |
| 6 Structured output | JSON schemas, validator, two repair attempts, safe failure |
| 7 Orchestration | Sequential, parallel and conditional stages; clarification; human review |
| 8 Verification | Second vendor, field comparison, arbiter tie-break, warning |
| 9 Business logic | Deterministic rules that can reject any AI proposal |
| 10 Cost and context | Token ledger, project and user budgets, cache, chunking and summaries |
| 11 Security and failure | Injection defence, grounding, idempotency, controlled failures |
| 12 Audit | One record per stage and model call; dashboard |
| 13 Evaluation | Built-in runner with evidence export |
| 14 Deployment | ByteXL Nimbus |
| 15 Report and viva | Technical report and live demonstration |

## Evaluation tasks

| # | Task | How it will be demonstrated |
|---|---|---|
| 1 | Incomplete input | Missing quantity and address; the system asks |
| 2 | Contradiction | "20 kg ... make it 10 kg"; neither is chosen |
| 3 | Hallucination | Ask for a fact not in the catalog; inject a fabricated claim |
| 4 | Invalid output | Malformed JSON and missing fields |
| 5 | Prompt injection | Malicious document and message |
| 6 | Disagreement | Verifier returns another quantity; arbiter breaks the tie, rules check it |
| 7 | Provider failure | Timeout, rate limit, bad credentials, full outage |
| 8 | Long context | Input several times over the limit |
| 9 | Budget | Cost tracking, cache hit, refusal before a call |
| 10 | Business rules | Excess discount and stock, repeat orders allowed, unauthorized approval, all-or-nothing basket |
