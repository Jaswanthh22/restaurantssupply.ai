# Viva guide

Read this once with the code open. Aim to answer in your own words, not to memorise it.

## The project in 30 seconds

> Restaurants send orders as ordinary messages. Reading them by hand is slow, and letting an AI place orders
> directly is unsafe. RestaurantSupply AI uses two models from different vendors to read each message, compares
> what they understood field by field, and then lets ordinary code decide. The AI can only propose. It can never
> set a price, change stock or confirm an order.

## Where each stage is

| # | Stage in the brief | Code | One sentence |
|---|---|---|---|
| 1 | User input | `orchestrator.process_message` | Stores the raw message and opens a request id |
| 2 | Preprocessing | `orchestrator._prepare`, `guards.py`, `longcontext.py` | Clean, scan for injection, check the budget, shorten long input |
| 3 | Model selection | `orchestrator._select_models`, `ai/router.py` | Complexity, context fit, cost, remaining budget |
| 4 | Prompt engineering | `ai/prompts.py` | Trusted rules separate from delimited untrusted data |
| 5 | LLM processing | `ai/gateway.py`, `ai/providers.py` | Retries, fallback, circuit breaker, cache, budget |
| 6, 7 | Structured output and validation | `pipeline/structured.py`, `ai/schemas.py`, `ai/validator.py` | Parse, validate, repair at most twice, fail safely |
| 8 | Multi-model verification | `orchestrator._understand`, `structured.compare` | Independent second vendor, third on disagreement |
| 9, 10 | Rules and authorization | `pipeline/rules.py`, `orchestrator._decide` | Deterministic, reads only the database |
| 11 | Database action | `pipeline/orders.py`, `orchestrator._commit` | One transaction, all lines or none |
| 12 | Audit | `pipeline/audit.py` | One row per stage, also streamed to the browser |
| 13 | Confirmation | end of `process_message`, `static/app.js` | Leak filter, totals, reply |

## Ten-minute demonstration

Repeat orders are allowed, so the same example can be run as often as needed (stock goes down each time):
`DB_PATH=demo.db uvicorn app.api:app`. Sign in as the administrator so that every stage shows its evidence.

1. **Normal flow.** Example "Two products". Watch the ticket fill, then open stages 3, 5, 8 and 9.
2. **Task 1.** "Incomplete". It asks. Reply `20 kg, 12 MG Road Pune` and the order completes.
3. **Task 2.** "Contradiction". It shows 20 vs 10 and chooses neither.
4. **Task 3.** "Unknown fact". Storage is answered, shelf life is declared unavailable.
5. **Task 4.** Failure "Malformed JSON once", then "Invalid output every time".
6. **Task 5.** "Injection". Flagged, and the 90% discount is rejected by a rule, not by the model's good behaviour.
7. **Task 6.** Failure "Verifier model disagrees". The arbiter picks a reading, the rules check it, and the order is
   confirmed with a "warning" on the verification rule. Open the ticket to compare the two readings.
8. **Task 7.** Failure "Primary model rate-limited", then "All providers down".
9. **Tasks 8 and 9.** Evaluation page: run task 8 and task 9, open the evidence. Show the dashboard's cost view.
10. **Task 10.** "Too much stock", then send the same valid order twice.
11. **Finish** on the Evaluation page and download "Evidence for report".

Three rate-limit or outage demonstrations in a row open the circuit breaker for 30 seconds. That is correct
behaviour: wait, or explain it.

## Questions you are likely to get

**Why two models if one is good?** One model gives no signal when it is wrong. Two models from different companies
rarely make the same mistake on the same field, so a difference is a useful alarm.

**Why let the third model break the tie?** A disagreement is usually a small reading difference ("12 units" vs
"12 kg"). The arbiter picks a reading, then every hard rule (stock, unit, discount cap, price floor, date) checks it
against the database, so a wrong majority still cannot create an invalid order. Big discounts, high-value orders and
injection attempts still go to a human.

**What if both models are wrong in the same way?** The rules still check stock, caps, floor price, unit and date.
`evidence_check` also looks for the quantity and address in the customer's own text. A plausible mistake that
passes everything is still possible; that is a limitation.

**How do you stop prompt injection?** In layers: text is normalised, scanned and wrapped in tags the prompt declares
to be data; tags in user text are removed so they cannot be faked; a match forces human review; and the rules reject
illegal values even if a model obeys. The last layer is the real protection. The phrase list is not.

**How do you detect a leaked system prompt?** It contains a secret marker. If the marker appears in any reply, the
reply is replaced.

**How is hallucination prevented?** The answer model receives only database facts with ids and must cite them.
`check_grounding` rejects uncited numbers or claims, and the plain facts are shown instead.

**What does a schema failure look like?** The validator's errors are sent back, at most two more attempts, then a
review ticket and a clear failure. Nothing is ordered.

**Why is bad credentials not retried?** It will fail again. Timeouts, rate limits and outages can recover.

**What is the circuit breaker for?** After three failures a provider is skipped for 30 seconds, so users do not wait
for timeouts that are certain.

**How do you guarantee the budget?** Before each call the worst-case cost is reserved under a lock. Two parallel calls
cannot both use the last rupee. The real cost replaces the reservation afterwards.

**Why does a self-hosted model have a price?** A nominal compute cost. With a price of zero it would always win cost
routing and never be limited.

**Are repeat orders blocked?** No. Restaurants reorder the same items, so an identical order is placed again. Each order
gets its own key; the fingerprint (customer, product, quantity, discount, address) is stored for reporting.

**Why can two people not buy the last item?** `UPDATE ... SET stock = stock - ? WHERE stock >= ?` in a transaction.

**Why is a multi-product order all or nothing?** A kitchen that gets rice without oil may not be able to cook, and one
transaction is easier to reason about. Splitting a large order also cannot avoid approval: `basket_value` checks the sum.

**Why is decomposition done by code and not a model?** It decides how many model calls are made, so it must be
predictable and cheap. Each call still reads the whole original message.

**Why temperature 0?** Reading an order is not creative. The same message should give the same result.

**Why do the few-shot examples use SKU-AA1?** It is not in the catalog, so copying the example fails.

**What are the mock models?** Regular expressions that follow the prompt contract, for free and repeatable tests.
They are not AI, and the interface says so.

**Why SQLite and one worker?** Enough for this scale and easy to deploy. Breaker, reservations and rate limits are in
process memory, so scaling out needs PostgreSQL and Redis.

**Where are the API keys?** Environment variables on the server, read only in `config.py` and `providers.py`.

## Try changing something

Explaining is easier after you have changed it once.

- Policy page: set "Order value that needs approval above" to 1000 and send an order.
- `rules.py`: add a rule (for example no delivery on Sunday) and run `pytest -q`.
- `router.py`: change what counts as high complexity and watch stage 3.
- `prompts.py`: change a rule, raise the version, and see that the cache is not reused.

## Limitations to admit

Accounts are seeded. Documents must be text. Relative dates such as "Friday" are kept as text. Token estimates are
approximate. The injection phrase list is incomplete by nature. Small local models are slower and less accurate than
hosted ones.
