"""The request pipeline. One request is one call to process_message(), and it runs the brief's workflow in order:

   1 USER INPUT           process_message   store the raw message, open a request id
   2 PREPROCESSING        _prepare          normalise, injection scan, budget check, long-input condensing
   3 MODEL SELECTION      _select_models    extractor and an independent verifier, with a recorded reason
   4 PROMPT ENGINEERING   _understand       trusted instructions + delimited untrusted data
   5 LLM PROCESSING       _understand       extractor and verifier run in PARALLEL
   6 STRUCTURED OUTPUT    structured.py     the reply must be one JSON object
   7 SCHEMA VALIDATION    structured.py     validate, repair at most twice, then fail safely
   8 MULTI-MODEL CHECK    _understand       compare field by field; a third model arbitrates disagreements
   9 BUSINESS RULES       _decide           deterministic code, reads only the database
  10 AUTHORIZATION        _decide           who may order for whom
  11 DATABASE / ACTION    _commit           one transaction: all lines or none
  12 AUDIT LOG            audit.py          every step above already wrote a row
  13 CONFIRMATION         process_message   leak filter, usage totals, reply

Orchestration style (Phase 7): sequential stages, parallel extract + verify, parallel order lines (decomposition),
conditional arbitration, and clarification or human review whenever the system is not sure.
The AI recommends; code decides.
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass, field

from app.ai import prompts, router
from app.ai.faults import FaultInjector
from app.ai.gateway import current_user_id
from app.ai.schemas import EXTRACTION_SCHEMA
from app.config import model_catalog
from app.context import AppContext
from app.db import get_policy
from app.errors import (AllProvidersFailed, AuthorizationError, BudgetExceeded, DuplicateOrder, NotFound,
                        RuleViolation)
from app.pipeline import guards, orders as order_svc, rules
from app.pipeline.answers import answer_query, cancel_help, money, order_status, result
from app.pipeline.audit import audit
from app.pipeline.drafts import DRAFT_FIELDS, make_draft, merge_line, prior_draft
from app.pipeline.longcontext import condense
from app.pipeline.structured import Structured, compare, structured_call
from app.security import User
from app.textutil import find_products, quantities, quantity_problems
from app.tokens import est_tokens

MAX_LINES = 5  # more products than this in one message would make one request too expensive


@dataclass
class Request:
    """Everything the stages share about one request."""
    ctx: AppContext
    rid: str
    user: User
    conv: dict
    faults: FaultInjector | None
    policy: dict
    model: str | None = None  # the model the user chose; None means automatic routing
    text: str = ""            # what the customer wrote, normalised
    doc: str = ""             # attached document, normalised
    eff_text: str = ""        # what the models see (shortened when the input is too long)
    eff_doc: str = ""
    injection: list = field(default_factory=list)
    flagged: bool = False     # injection in this message or in the message that started this order
    base: dict = field(default_factory=dict)  # evidence returned with every result

    @property
    def db(self):
        return self.ctx.db

    @property
    def actor(self) -> str:
        return f"{self.user.role}:{self.user.id}"

    def log(self, stage: str, status: str, **detail) -> None:
        audit(self.db, self.rid, stage, status, self.actor, **detail)


@dataclass
class Line:
    """One product of the order, as understood by the models."""
    data: dict
    verification: dict
    verified: bool
    verifier_conflicts: list = field(default_factory=list)
    carried: list = field(default_factory=list)


class Stop(Exception):
    """Ends the pipeline early with a finished result (a controlled failure or a question to the customer)."""

    def __init__(self, res: dict):
        self.res = res


# ------------------------------------------------------------------ stage 2: preprocessing
async def _prepare(rq: Request, text: str, attachment: str | None) -> None:
    rq.text, rq.doc = guards.normalize(text), guards.normalize(attachment or "")
    if not rq.text:
        raise Stop(result(rq.rid, "needs_clarification", "empty_message",
                          "Please tell me what restaurant supply you would like to order or ask about."))
    if len(rq.text) > 200_000 or len(rq.doc) > 400_000:
        rq.log("preprocess", "rejected", reason="input too large")
        raise Stop(result(rq.rid, "rejected", "too_large", "That input is too large to process."))
    tokens = est_tokens(rq.text) + est_tokens(rq.doc)
    rq.log("preprocess", "ok", chars=len(rq.text), document_chars=len(rq.doc), est_tokens=tokens)

    rq.injection = guards.injection_scan(rq.text, rq.doc)
    rq.flagged = bool(rq.injection)
    rq.log("injection_scan", "flagged" if rq.injection else "clean", findings=rq.injection)

    remaining = rq.ctx.gateway.remaining_budget()
    rq.log("budget_check", "ok" if remaining > 0 else "exhausted",
           daily_budget=rq.policy["daily_budget_inr"], remaining=round(remaining, 6))

    # Long input: summarise everything except the end, where the actual request usually is.
    limit = rq.policy["max_input_tokens"]
    report = {"original_tokens": tokens, "limit": limit, "condensed": False}
    rq.eff_text, rq.eff_doc = rq.text, rq.doc
    if est_tokens(rq.text) > limit:
        rq.eff_text, rep = await condense(rq.ctx, rq.rid, rq.text, limit, rq.faults)
        report.update({k: v for k, v in rep.items() if k != "original_tokens"}, condensed=True)
    if est_tokens(rq.doc) > limit:
        rq.eff_doc, rep = await condense(rq.ctx, rq.rid, rq.doc, limit, rq.faults)
        report.update(document=rep, condensed=True)
    if report["condensed"]:
        report["final_tokens"] = est_tokens(rq.eff_text) + est_tokens(rq.eff_doc)
        rq.log("context_management", "condensed", **report)
    rq.base.update(injection_findings=rq.injection, context=report)


# ------------------------------------------------------------------ decomposition
def _decompose(rq: Request, catalog: list[dict], draft: dict | None) -> list[str | None]:
    """Which products does this order contain? [None] means: one product, let the model identify it.

    This step is deterministic on purpose. It decides how many model calls are made, so it must not be
    something a customer can influence with clever wording."""
    named = find_products(rq.eff_text, catalog)
    if draft:
        old = [ln["fields"]["product_sku"] for ln in draft["lines"]]
        if len(old) > 1 and set(named) <= set(old):
            return old  # the reply completes a basket we already asked about
    if len(named) > 1 and (quantities(rq.eff_text) or draft):
        if len(named) > MAX_LINES:
            rq.log("decompose", "rejected", products=named)
            raise Stop(result(rq.rid, "needs_clarification", "too_many_products",
                              f"Please order at most {MAX_LINES} products in one message. Nothing was ordered."))
        return named
    return [None]


# ------------------------------------------------------------------ stage 3: model selection
def _check_chosen_model(rq: Request) -> None:
    """A model chosen by the user must be callable. Checked before any AI work, so a missing key costs nothing."""
    if not rq.model or rq.model in {m.key for m in rq.ctx.registry.models}:
        return
    entry = next((m for m in model_catalog(rq.ctx.registry) if m["key"] == rq.model), None)
    if entry and entry["missing_key"]:
        rq.log("model_selection", "key_missing", model=rq.model, missing_key=entry["missing_key"])
        raise Stop(result(rq.rid, "failed", "api_key_missing", f"API key missing: the model {rq.model} cannot be used "
                          f"because {entry['missing_key']} is not set on the server. Nothing was ordered or charged. "
                          "Add the key to .env and restart, or choose another model.",
                          model=rq.model, missing_key=entry["missing_key"]))
    rq.log("model_selection", "unknown_model", model=rq.model)
    raise Stop(result(rq.rid, "rejected", "unknown_model", f"There is no model called {rq.model}. Nothing was ordered."))


def _select_models(rq: Request, conflicts: bool):
    est = est_tokens(rq.eff_text) + est_tokens(rq.eff_doc)
    remaining = rq.ctx.gateway.remaining_budget()
    complexity = router.classify_complexity(est, bool(rq.eff_doc), bool(rq.injection),
                                            conflicts or rq.base["context"]["condensed"])
    if rq.model:  # the user's choice is used alone: if it fails, they see why instead of a silent fallback
        plan = router.RoutePlan([rq.ctx.registry.by_key(rq.model)], f"chosen by the user ({rq.model}); no fallback",
                                complexity)
    else:
        plan = router.plan(rq.ctx.registry, est, complexity, remaining)
    vplan = router.plan_verifier(rq.ctx.registry, plan.chain[0], est, remaining)
    selection = {"complexity": complexity, "extractor": plan.chain[0].key, "extractor_reason": plan.reason,
                 "verifier": vplan.chain[0].key, "verifier_reason": vplan.reason,
                 "verifier_independent": vplan.independent, "fallbacks": [m.key for m in plan.chain[1:]]}
    rq.log("model_selection", "ok", **selection)
    rq.base["model_selection"] = selection
    return plan, vplan, est


# ------------------------------------------------------------------ stages 4-8: understand one order line
async def _understand(rq: Request, plan, vplan, est: int, catalog: list[dict], draft_line: dict | None,
                      focus: dict | None) -> Line:
    """Two models from different vendors read the same raw text at the same time. Neither sees the other's answer."""
    ctx, rid, sku = rq.ctx, rq.rid, focus and focus["sku"]

    async def ask(stage: str, chain) -> Structured:
        return await structured_call(ctx, rid, stage, chain, prompts.SYSTEM[stage], user_prompt, EXTRACTION_SCHEMA,
                                     rq.faults, line=sku)

    user_prompt = prompts.build_extract_user(catalog, rq.eff_text, rq.eff_doc, draft_line and draft_line["fields"], focus)
    rq.log("prompt_build", "ok", versions={k: prompts.VERSIONS[k] for k in ("extract", "verify")}, line=sku,
           untrusted_content_delimited=True, prompt_tokens=est_tokens(user_prompt))
    ex, vf = await asyncio.gather(ask("extract", plan.chain), ask("verify", vplan.chain), return_exceptions=True)

    # Controlled failures: say plainly that nothing happened. A failure is never reported as success.
    if isinstance(ex, BudgetExceeded):
        raise Stop(result(rid, "failed", "budget_exceeded", "The AI service has reached its daily usage limit. "
                          "Nothing was ordered or changed; a team member can help.", **rq.base))
    if isinstance(ex, AllProvidersFailed):
        code, msg = _provider_failure(ex.attempts)
        raise Stop(result(rid, "failed", code, msg, attempts=ex.attempts, **rq.base))
    if isinstance(ex, BaseException):
        raise ex
    if ex.data is None:  # still invalid after the repair attempts: hand over to a person
        tid = order_svc.create_review_ticket(rq.db, rid, "AI output failed schema validation after retries",
                                             {"errors": ex.errors, "message": rq.text[:500]})
        rq.log("failure", "fail_safe", reason="invalid_ai_output", attempts=ex.attempts, review_ticket=tid)
        raise Stop(result(rid, "failed", "invalid_ai_output", "I couldn't process that reliably, so I've passed it to our "
                          "team. Nothing was ordered.", validation_errors=ex.errors, review_ticket=tid, **rq.base))
    warnings = _key_warnings([ex.outcome] + ([vf.outcome] if isinstance(vf, Structured) else []))
    if warnings:
        rq.base["warnings"] = sorted(set(rq.base.get("warnings", []) + warnings))
    data, first = dict(ex.data), ex.outcome.spec
    ok = isinstance(vf, Structured) and vf.data is not None
    if focus:  # the product of this line is already known from the decomposition
        data["product_sku"] = sku
        if ok:
            vf.data["product_sku"] = sku

    # A fallback can put both roles on one vendor, which would make "agreement" meaningless. Verify again elsewhere.
    if ok and vf.outcome.spec.provider == first.provider:
        alt = router.plan(ctx.registry, est, "low", ctx.gateway.remaining_budget(), exclude={first.provider})
        if alt:
            rq.log("independence_check", "reverify", shared_provider=first.provider)
            try:
                vf = await ask("verify", alt.chain)
            except (AllProvidersFailed, BudgetExceeded) as e:
                vf = e
            ok = isinstance(vf, Structured) and vf.data is not None
            if focus and ok:
                vf.data["product_sku"] = sku

    v = {"status": "unavailable", "independent": False, "diffs": [], "arbiter": None,
         "extractor_model": first.key, "verifier_model": None}
    if ok:
        independent = vf.outcome.spec.provider != first.provider
        diffs = [d for d in compare(data, vf.data) if not (draft_line and d["field"] == "intent")]
        v.update(status="disagree" if diffs else "agree" if independent else "not_independent", diffs=diffs,
                 independent=independent, verifier_model=vf.outcome.spec.key)
    rq.log("compare", v["status"], independent=v["independent"], diffs=v["diffs"], line=sku)

    # Disagreement: a third vendor breaks the tie. If it sides with the verifier, the verifier's reading is used;
    # otherwise the extractor's. The business rules then check the chosen reading against the database.
    if v["status"] == "disagree":
        ap = router.plan_arbiter(ctx.registry, {first.provider, vf.outcome.spec.provider}, est,
                                 ctx.gateway.remaining_budget())
        if ap:
            try:
                ar = await ask("arbitrate", ap.chain)
                if ar.data:
                    arb = {**ar.data, "product_sku": sku} if focus else ar.data
                    side = "extractor" if not compare(data, arb) else "verifier" if not compare(vf.data, arb) else "neither"
                    v["arbiter"] = {"model": ar.outcome.spec.key, "agrees_with": side}
                    if side == "verifier":
                        data = dict(vf.data)
            except (AllProvidersFailed, BudgetExceeded):
                v["arbiter"] = {"model": ap.chain[0].key, "agrees_with": "unavailable"}
        v["used"] = "verifier" if (v["arbiter"] or {}).get("agrees_with") == "verifier" else "extractor"
        rq.log("arbitration", "done", arbiter=v["arbiter"], used=v["used"])
    return Line(data, v, v["status"] == "agree", vf.data["conflicts"] if ok else [])


def _provider_failure(attempts: list[dict]) -> tuple[str, str]:
    """Name the actual problem. A bad key needs a different fix from an outage, so they are not reported alike."""
    tried = [a for a in attempts if a["status"] != "budget_skip"]
    statuses, models = {a["status"] for a in tried}, ", ".join(dict.fromkeys(a["model"] for a in tried)) or "the AI model"
    tail = " Nothing was ordered or changed."
    if statuses == {"auth_error"}:
        return "api_key_invalid", (f"API key error: the provider rejected the key for {models} (missing, invalid or "
                                   "expired). Check the key in .env, or choose another model." + tail)
    if statuses == {"rate_limited"}:
        return "provider_rate_limited", f"Rate limit: {models} is receiving too many requests. Please wait and retry." + tail
    if statuses == {"timeout"}:
        return "provider_timeout", f"Timeout: {models} did not answer in time. Please try again." + tail
    return "providers_unavailable", (f"The AI service is temporarily unavailable ({models}). Please try again shortly."
                                     + tail)


def _key_warnings(outcomes) -> list[str]:
    """A request that succeeded through a fallback still reports a rejected key, so it gets fixed."""
    seen = {a["model"] for o in outcomes for a in getattr(o, "attempts", []) if a["status"] == "auth_error"}
    return [f"API key error for {m}: the provider rejected the key, so another model was used." for m in sorted(seen)]


# ------------------------------------------------------------------ multi-turn and shared fields
def _apply_draft(rq: Request, lines: list[Line], draft: dict | None) -> None:
    """Complete each line from the earlier question. Doubts about the earlier message carry over."""
    if not draft:
        return
    if len(lines) != len(draft["lines"]):
        return
    bare = len(lines) > 1 and not find_products(rq.eff_text, rq.db.query("SELECT sku,name FROM products"))
    open_qty = [d for d in draft["lines"] if d["fields"]["quantity"] is None]
    merged_any = False
    for ln, old in zip(lines, draft["lines"]):
        if bare and (old["fields"]["quantity"] is not None or len(open_qty) > 1):
            ln.data["quantity"] = ln.data["unit"] = None  # "20 kg" with no product name: do not guess which line
        merged = merge_line(old["fields"], ln.data)
        if merged is None and len(lines) > 1 and ln.data["intent"] not in ("query", "status", "cancel"):
            merged = {**ln.data, "intent": "order", **old["fields"]}  # the reply was about another line
        if merged:
            ln.carried = [f for f in DRAFT_FIELDS if ln.data[f] is None and merged[f] is not None]
            ln.verified, ln.data, merged_any = ln.verified and old["verified"], merged, True
            rq.log("draft_merge", "ok", carried_fields=ln.carried, earlier_verified=old["verified"],
                   earlier_injection=draft["injection"])
    rq.flagged = rq.flagged or (merged_any and draft["injection"])


def _share_delivery(rq: Request, lines: list[Line]) -> None:
    """One delivery address and date per message: copy them to lines where a model left them out."""
    for f in ("delivery_address", "delivery_date"):
        seen = list(dict.fromkeys(ln.data[f] for ln in lines if ln.data[f]))
        if len(lines) > 1 and len(seen) == 1:
            for ln in lines:
                ln.data[f] = seen[0]


# ------------------------------------------------------------------ clarification (evaluation tasks 1 and 2)
def _clarify(rq: Request, lines: list[Line], catalog: list[dict], multi: bool) -> None:
    """Ask instead of guessing. Raises Stop when anything is contradictory, unusable or missing."""
    names = {p["sku"]: p["name"] for p in catalog}
    conflicts, missing, drops, texts = [], [], [], {"conflict": [], "missing": []}
    for ln in lines:
        sku = ln.data["product_sku"]
        label = f"{names.get(sku, sku)} " if multi else ""
        found = {c["field"]: c for c in (ln.data["conflicts"] + ln.verifier_conflicts
                                         + guards.conflict_scan(rq.eff_text, catalog if multi else None, sku if multi else None))
                 if len(set(c["values"])) > 1}
        conflicts += found.values()
        texts["conflict"] += [f"{label}{c['field'].replace('_', ' ')}: {' vs '.join(c['values'])}" for c in found.values()]
        gaps = [n for n, v in (("product", sku), ("quantity", ln.data["quantity"]), ("unit", ln.data["unit"]),
                               ("delivery address", ln.data["delivery_address"])) if not v]
        missing += [g for g in gaps if g not in missing]
        texts["missing"] += [f"{label}{g}" if g in ("quantity", "unit") else g for g in gaps]
        drops.append({"data": ln.data, "verified": ln.verified, "drop": set(found)})

    bad = quantity_problems(rq.eff_text)
    if bad:
        rq.log("clarification", "invalid_quantity", problems=bad)
        for d in drops:
            d["drop"] |= {"quantity"}
        raise Stop(result(rq.rid, "needs_clarification", "invalid_quantity",
                          f"{'; '.join(bad)}. Please give one exact whole number. Nothing was ordered.",
                          missing=["quantity"], draft=make_draft(drops, rq.flagged), **rq.base))
    if conflicts:
        rq.log("clarification", "conflict", conflicts=conflicts)
        raise Stop(result(rq.rid, "needs_clarification", "conflict",
                          f"I found conflicting details ({'; '.join(dict.fromkeys(texts['conflict']))}). Which one is correct?",
                          conflicts=conflicts, draft=make_draft(drops, rq.flagged), **rq.base))
    if missing:
        rq.log("clarification", "missing_fields", missing=missing)
        raise Stop(result(rq.rid, "needs_clarification", "missing_fields",
                          f"To place this order I still need: {', '.join(dict.fromkeys(texts['missing']))}. "
                          "Please reply with these details.",
                          missing=missing, draft=make_draft(drops, rq.flagged), **rq.base))


# ------------------------------------------------------------------ stages 9-10: rules and authorization
def _decide(rq: Request, lines: list[Line], multi: bool) -> tuple[str, list[tuple[Line, rules.Decision]]]:
    decided, shown = [], []
    for ln in lines:
        d = ln.data
        prop = {"sku": d["product_sku"], "quantity": d["quantity"], "unit": d["unit"],
                "discount_pct": d["requested_discount_pct"] or 0.0,
                "delivery_address": d["delivery_address"], "delivery_date": d["delivery_date"]}
        status = ln.verification["status"]
        fresh = {f: None if f in ln.carried else d[f] for f in DRAFT_FIELDS}  # carried fields were checked last turn
        dec = rules.evaluate(rq.db, rq.user, rq.conv["customer_id"], prop, rq.policy, {
            "verification": "agree" if ln.verified else status if status != "agree" else "earlier message unverified",
            "injection": rq.flagged, "evidence": guards.evidence_check(fresh, rq.text + "\n" + rq.doc)})
        decided.append((ln, dec))
        shown += [{**r, "line": d["product_sku"]} if multi else r for r in dec.results]
    if multi:
        shown.append(rules.basket_review(sum(dec.total for _, dec in decided), rq.policy))
    outcomes = {dec.outcome for _, dec in decided} | ({"review"} if multi and not shown[-1]["passed"] else set())
    outcome = "reject" if "reject" in outcomes else "review" if "review" in outcomes else "approve"
    rq.base["rules"] = shown
    rq.log("business_rules", outcome, results=shown)
    auth = [r for r in shown if r["rule"] == "authorization"]
    rq.log("authorization", "ok" if all(r["passed"] for r in auth) else "denied", detail_text=auth[0]["detail"])
    return outcome, decided


# ------------------------------------------------------------------ stage 11: database action
def _commit(rq: Request, outcome: str, decided: list[tuple[Line, rules.Decision]], multi: bool) -> dict:
    rid, base = rq.rid, rq.base
    if outcome == "reject":
        bad = [(ln, d) for ln, d in decided if d.outcome == "reject"]
        rq.log("db_action", "skipped", reason="rejected by rule " + ", ".join(d.code for _, d in bad))
        why = " ".join(d.customer_message for _, d in bad)
        return result(rid, "rejected", bad[0][1].code or "rule_violation", f"I can't place this order. {why}"
                      + (" None of the items were ordered." if multi else ""), **base)
    reasons = [f"{r['rule']}: {r['detail']}" for r in base["rules"] if not r["passed"]]
    rows = [dict(conv_id=rq.conv["id"], customer_id=rq.conv["customer_id"], product=d.product, qty=ln.data["quantity"],
                 unit=ln.data["unit"], unit_price=d.unit_price, discount=ln.data["requested_discount_pct"] or 0.0,
                 total=d.total, address=ln.data["delivery_address"], date=ln.data["delivery_date"], key=d.idem_key, rid=rid,
                 status="pending_approval" if outcome == "review" else "confirmed", review_reasons=reasons,
                 payload={"extraction": ln.data, "verification": ln.verification}) for ln, d in decided]
    try:
        saved = order_svc.create_basket(rq.db, rows)
    except DuplicateOrder:
        rq.log("db_action", "blocked_duplicate")
        return result(rid, "rejected", "duplicate", "I can't place this order. This looks like a duplicate of an order you already placed.", **base)
    except RuleViolation as e:
        rq.log("db_action", "blocked", reason=str(e))
        return result(rid, "rejected", "rule_violation", f"I can't place this order. {e}", **base)
    total, ids = sum(o["total"] for o in saved), ", ".join(f"#{o['id']}" for o in saved)
    for o, (_, d) in zip(saved, decided):
        o["product"] = d.product["name"]
    extra = {"order": saved[0], "orders": saved, **base}
    if outcome == "review":
        rq.log("db_action", "pending_approval", order_ids=[o["id"] for o in saved], reasons=reasons)
        code = "injection_flagged" if rq.flagged else "needs_approval"
        return result(rid, "pending_approval", code, f"Your restaurant supply request ({ids}, {money(total)}) has been sent "
                      "to our supplier team for approval.", **extra)
    rq.log("db_action", "committed", order_ids=[o["id"] for o in saved], total=total)
    items = " + ".join(f"{o['quantity']} {o['unit']} {o['product']}" for o in saved)
    return result(rid, "completed", "order_confirmed", f"Order placed successfully. {'Orders' if multi else 'Order'} {ids} "
                  f"{'are' if multi else 'is'} confirmed: {items} for {money(total)}.", **extra)


# ------------------------------------------------------------------ the whole pipeline
async def _run(rq: Request, text: str, attachment: str | None) -> dict:
    _check_chosen_model(rq)
    await _prepare(rq, text, attachment)
    catalog = rq.db.query("SELECT sku,name,unit FROM products WHERE active=1 ORDER BY sku")
    draft = prior_draft(rq.db, rq.conv["id"])
    skus = _decompose(rq, catalog, draft)
    multi = len(skus) > 1
    if multi:
        rq.log("decompose", "ok", products=skus, strategy="one extract + verify pair per product, in parallel")
    scans = [c for s in skus for c in guards.conflict_scan(rq.eff_text, catalog if s else None, s)]
    rq.log("conflict_scan", "flagged" if scans else "clean", conflicts=scans)
    plan, vplan, est = _select_models(rq, bool(scans) or multi)

    old = draft["lines"] if draft and len(draft["lines"]) == len(skus) else [None] * len(skus)
    by_sku = {p["sku"]: p for p in catalog}
    lines = await asyncio.gather(*[_understand(rq, plan, vplan, est, catalog, o, by_sku.get(s))
                                   for s, o in zip(skus, old)], return_exceptions=True)
    for ln in lines:  # every line has finished, so nothing is still running in the background when we stop here
        if isinstance(ln, BaseException):
            raise ln
    _apply_draft(rq, lines, draft)
    _share_delivery(rq, lines)

    order = {"agree": 0, "not_independent": 1, "unavailable": 2, "disagree": 3}
    worst = max((ln.verification for ln in lines), key=lambda v: order[v["status"]])
    rq.base.update(
        extraction=lines[0].data if not multi else {"lines": [ln.data for ln in lines]},
        verification=worst if not multi else {**worst, "diffs": [{**d, "line": ln.data["product_sku"]} for ln in lines
                                                                 for d in ln.verification["diffs"]]},
        carried_fields=lines[0].carried, lines=len(lines))

    intent = "order" if multi else lines[0].data["intent"]
    if intent == "query":
        return {**await answer_query(rq.ctx, rq.rid, lines[0].data, rq.eff_text,
                                     find_products(rq.eff_text, catalog), rq.faults), **rq.base}
    if intent == "status":
        return {**order_status(rq.ctx, rq.rid, rq.user, rq.conv, rq.text), **rq.base}
    if intent == "cancel":
        return {**cancel_help(rq.ctx, rq.rid, rq.conv, rq.text), **rq.base}
    if intent == "other":
        return result(rq.rid, "needs_clarification", "unsupported_intent",
                      "I can place supply orders, answer questions about our products, and check your orders. "
                      "What would you like to do?", **rq.base)
    _clarify(rq, lines, catalog, multi)
    outcome, decided = _decide(rq, lines, multi)
    return _commit(rq, outcome, decided, multi)


async def process_message(ctx: AppContext, user: User, conversation_id: int, text: str,
                          attachment: str | None = None, faults: list[dict] | None = None,
                          model: str | None = None) -> dict:
    db = ctx.db
    conv = db.one("SELECT * FROM conversations WHERE id=?", (conversation_id,))
    if not conv:
        raise NotFound("conversation not found")
    if user.role == "customer" and conv["customer_id"] != user.id:
        raise AuthorizationError("not your conversation")
    rid, t0 = uuid.uuid4().hex[:12], time.perf_counter()
    db.execute("INSERT INTO messages(conversation_id,request_id,role,text,payload,created_at) VALUES(?,?,?,?,?,?)",
               (conversation_id, rid, "user", text, json.dumps({"attachment": attachment}), time.time()))
    current_user_id.set(user.id)  # so the gateway can charge this user's budget
    injector = FaultInjector(faults) if faults and ctx.settings.allow_fault_injection else None
    rq = Request(ctx, rid, user, conv, injector, get_policy(db), model=model if model and model != "auto" else None)
    try:
        res = await _run(rq, text, attachment)
    except Stop as s:
        res = s.res
    except Exception as e:  # last resort: a crash is never reported as success
        rq.log("failure", "error", error=repr(e))
        saved = db.one("SELECT COUNT(*) n FROM orders WHERE request_id=?", (rid,))["n"]  # ask the database, do not assume
        res = result(rid, "failed", "internal_error", "Something went wrong on our side. " + (
            "Your order was saved; please check the Orders page." if saved else "Nothing was ordered or changed."))
    if prompts.SYSTEM_CANARY in json.dumps(res, default=str):  # the secret marker proves the system prompt leaked
        rq.log("output_filter", "blocked_leak")
        res = result(rid, "rejected", "output_filtered", "I can't share that.")
    agg = db.one("SELECT COALESCE(SUM(cost_inr),0) c, COALESCE(SUM(tokens_in),0) ti, COALESCE(SUM(tokens_out),0) tout,"
                 " COALESCE(SUM(cache_hit),0) hits, COUNT(*) n FROM ai_calls WHERE request_id=?", (rid,))
    conv_total = db.one("SELECT COALESCE(SUM(cost_inr),0) c, COALESCE(SUM(tokens_in+tokens_out),0) t FROM ai_calls WHERE "
                        "request_id IN (SELECT request_id FROM messages WHERE conversation_id=?)", (conversation_id,))
    res["usage"] = {"cost_inr": round(agg["c"], 6), "tokens_in": agg["ti"], "tokens_out": agg["tout"],
                    "ai_calls": agg["n"], "cache_hits": agg["hits"],
                    # running totals, so every prompt visibly adds to what this conversation and this user have spent
                    "conversation_cost_inr": round(conv_total["c"], 6), "conversation_tokens": conv_total["t"],
                    "user_today_inr": round(ctx.gateway.spent_today(user.id), 6),
                    "user_budget_inr": rq.policy["user_daily_budget_inr"]}
    res["latency_ms"] = int((time.perf_counter() - t0) * 1000)
    db.execute("INSERT INTO messages(conversation_id,request_id,role,text,payload,created_at) VALUES(?,?,?,?,?,?)",
               (conversation_id, rid, "assistant", res["message"], json.dumps(res, default=str), time.time()))
    rq.log("frontend_confirmation", res["status"], code=res["code"])
    return res
