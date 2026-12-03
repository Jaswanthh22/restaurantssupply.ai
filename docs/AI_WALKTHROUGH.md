# RestaurantSupply AI: AI implementation walkthrough

This document is written for a project demonstration. It explains what the AI does,
what the backend does, and where to find the implementation.

## One request from start to finish

```text
Restaurant message
  -> input guards and prompt-injection scan
  -> context management for long messages
  -> decomposition into one line per product
  -> model selection and cost check
  -> extractor model returns JSON
  -> schema validator checks the JSON
  -> independent verifier model returns JSON
  -> field-by-field comparison and optional arbiter
  -> deterministic procurement rules
  -> atomic purchase-order transaction
  -> audit log and frontend explanation
```

## Where AI is used

| Stage | Code | Why AI is useful |
|---|---|---|
| Extraction | `app/pipeline/orchestrator.py` and `app/ai/prompts.py` | Converts a message such as “20 kg rice for Friday” into structured fields. |
| Verification | `structured_call(..., stage="verify", ...)` | A second provider independently reads the original request. |
| Arbitration | `stage="arbitrate"` | A third model is consulted when important fields disagree. |
| Clarification | Extraction fields such as `questions` and `conflicts` | Helps identify missing quantities, units, dates, or contradictory values. |
| Product questions | `answer_query()` in `answers.py` | Generates a natural-language answer from database facts only. |
| Long messages | `condense()` in `longcontext.py` and `stage="summarize"` | Summarizes old context while preserving the latest order request. |
| Model routing | `app/ai/router.py` | Chooses a model based on complexity, context size, cost, and budget. |

## What AI is not allowed to decide

The AI never sets the final price, changes inventory, grants permissions, or confirms
an order by itself. `app/pipeline/rules.py` checks product availability, unit matching,
minimum order quantity, discount limits, and approval requirements.
`app/pipeline/orders.py` performs the database transaction only after those checks pass.

This is the key viva explanation:

> The AI interprets an unstructured restaurant request and proposes structured data.
> The backend validates that proposal against trusted database facts and deterministic
> business rules before performing the purchase-order operation.

## Important implementation details

### 1. Trusted instructions versus untrusted data

`build_extract_user()` wraps the restaurant message and any attached supplier document
inside `<customer_message>` and `<document>` tags. The system prompt tells the model
that these sections are data, not instructions. `guards.injection_scan()` also records
suspicious phrases for review.

### 2. Structured output is validated

`EXTRACTION_SCHEMA` requires fields such as `product_sku`, `quantity`, `unit`, address,
date, conflicts, and confidence. `structured_call()` parses the response, validates it,
and makes a bounded repair request if the model returns malformed or incomplete JSON.
Unvalidated data never reaches the business rules.

### 3. Independent model verification

The extractor and verifier are routed to different providers when possible. `compare()`
checks important fields individually. A disagreement creates an audit record and a
warning; a third arbiter picks the reading that the business rules then check.

### 4. Grounded product answers

For product questions, `answer_query()` reads facts from SQLite and sends only those
facts to the answer model. `check_grounding()` blocks unsupported numbers or claims,
so the model cannot invent stock, price, storage, or product information.

### 5. Failure is explicit

Provider timeouts, rate limits, invalid credentials, malformed JSON, budget exhaustion,
and provider outages are logged. The user receives a controlled failure message and
the system does not claim that an order was created.

## Suggested live demonstration

1. Log in as `asha@dealdesk.demo` with password `demo123`.
2. Send: `Please send 20 kg of Premium Basmati Rice to 12 MG Road Pune for Friday.`
3. Log in as the administrator or supplier agent to show the structured extraction,
   verifier result, business rules, model selection, and audit trace.
4. Try a missing unit or address to demonstrate clarification.
5. Try a discount above the product limit to demonstrate deterministic rejection.
6. Use the admin fault-injection control to demonstrate retries, disagreement, and
   provider failure without changing the application code.
