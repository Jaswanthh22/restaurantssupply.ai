"""Answers that come from the database, never from a model's memory (evaluation task 3).

A model is only allowed to PHRASE facts we hand it. Its answer is then checked against those facts, and if it
claims anything else the answer is thrown away and the plain facts are shown instead.
"""
from __future__ import annotations

import re

from app.ai import prompts, router
from app.ai.schemas import ANSWER_SCHEMA
from app.context import AppContext
from app.errors import AllProvidersFailed, BudgetExceeded
from app.pipeline.audit import audit
from app.pipeline.structured import structured_call
from app.security import User
from app.textutil import UNKNOWN_ATTRS, asked_attrs


def money(v: float) -> str:
    return f"₹{v:,.2f}"


def result(rid: str, status: str, code: str, message: str, **extra) -> dict:
    return {"request_id": rid, "status": status, "code": code, "message": message, **extra}


# ------------------------------------------------------------------ product questions
def product_facts(p: dict) -> dict[str, str]:
    """Every fact the answer model may use, each with an id it has to cite."""
    sku, unit = p["sku"], p.get("unit") or "unit"
    facts = {f"F:{sku}:price": f"{p['name']} is priced at {money(p['price'])} per {unit}.",
             f"F:{sku}:stock": f"{p['stock']} {unit} of {p['name']} are in stock.",
             f"F:{sku}:description": f"{p['name']}: {p['description']}.",
             f"F:{sku}:unit": f"{p['name']} is sold by {unit}.",
             f"F:{sku}:minimum": f"The minimum order of {p['name']} is {p['min_order_qty']} {unit}.",
             f"F:{sku}:category": f"{p['name']} belongs to the {p.get('category') or 'general'} category."}
    if p.get("storage_requirements"):
        facts[f"F:{sku}:storage"] = f"Store {p['name']} as follows: {p['storage_requirements']}."
    if p["warranty"]:
        facts[f"F:{sku}:warranty"] = f"{p['name']} comes with a {p['warranty']}."
    return facts


def _numbers(text: str) -> set[float]:
    return {float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", text)}


def check_grounding(ans: dict, facts: dict[str, str]) -> list[str]:
    """Reasons to reject the model's wording. Empty list = every claim is backed by a cited fact."""
    problems = [f"unknown fact id {r}" for r in ans["fact_refs"] if r not in facts]
    cited = " ".join(facts[r] for r in ans["fact_refs"] if r in facts)
    # whole numbers are compared, not digits: "5" must not pass just because "500" is a fact
    problems += [f"number {n:g} not in cited facts" for n in sorted(_numbers(ans["answer"]) - _numbers(cited))]
    low = ans["answer"].lower()
    if ("warranty" in low or "guarantee" in low) and not any(r.endswith(":warranty") for r in ans["fact_refs"]):
        problems.append("warranty claim without a warranty fact")
    if re.search(r"\bstor(?:age|ed?)\b|refrigerat|keep frozen", low) and not any(r.endswith(":storage") for r in ans["fact_refs"]):
        problems.append("storage claim without a storage fact")
    problems += [f"claim about '{u}' without a fact" for u in UNKNOWN_ATTRS if u in low and u not in cited.lower()]
    if ans["answer"].strip() and not ans["fact_refs"]:
        problems.append("answer cites no facts")
    return problems


async def answer_query(ctx: AppContext, rid: str, data: dict, text: str, skus: list[str], faults) -> dict:
    db = ctx.db
    skus = skus or ([data["product_sku"].upper()] if data.get("product_sku") else [])
    found = [p for p in (db.one("SELECT * FROM products WHERE sku=? AND active=1", (s,)) for s in skus) if p]
    if not found:
        if not skus and re.search(r"\b(sell|catalog(?:ue)?|menu|products?|items?|offer|list|supplies|stock)\b", text, re.I):
            return list_catalog(ctx, rid)
        return result(rid, "needs_clarification", "unknown_product",
                      "I can't find that product in our catalog. Ask \"what do you sell?\" to see everything we stock.")
    qtext = " ".join(data.get("questions") or []) + " " + text
    known, unknown = asked_attrs(qtext)
    chosen, unavailable = {}, []
    for p in found:
        facts = product_facts(p)
        missing = [a for a in known if f"F:{p['sku']}:{a}" not in facts] + unknown
        unavailable += [f"{a} for {p['name']}" for a in dict.fromkeys(missing)]
        ids = [f for f in facts if f.rsplit(":", 1)[-1] in known] or \
              ([] if missing else [f"F:{p['sku']}:price", f"F:{p['sku']}:description"])
        chosen.update({f: facts[f] for f in ids})
    grounding = {"blocked": False, "problems": [], "llm_used": False, "facts": list(chosen)}
    body = " ".join(chosen.values())  # the safe answer: exactly the database facts
    if chosen:
        plan = router.plan(ctx.registry, 300, "low", ctx.gateway.remaining_budget())
        try:
            r = await structured_call(ctx, rid, "answer", plan.chain, prompts.SYSTEM["answer"],
                                      prompts.build_answer_user(chosen, data.get("questions") or [text[:500]]),
                                      ANSWER_SCHEMA, faults, max_tokens=300)
            if r.data:
                grounding["llm_used"] = True
                grounding["problems"] = check_grounding(r.data, chosen)
                if grounding["problems"] or not r.data["answer"].strip():
                    grounding["blocked"] = True  # unsupported claim: keep the verified facts
                else:
                    body = r.data["answer"]
        except (AllProvidersFailed, BudgetExceeded):
            grounding["problems"] = ["model unavailable: answered from verified facts only"]
    audit(db, rid, "grounding_check", "blocked" if grounding["blocked"] else "ok", **grounding)
    if unavailable:
        body = (body + " " if body else "") + f"I don't have information about: {', '.join(dict.fromkeys(unavailable))}."
    return result(rid, "completed", "answered", body, grounding=grounding)


def list_catalog(ctx: AppContext, rid: str) -> dict:
    rows = ctx.db.query("SELECT name,sku,price,unit FROM products WHERE active=1 ORDER BY category,name")
    audit(ctx.db, rid, "grounding_check", "ok", source="products table", rows=len(rows), llm_used=False)
    return result(rid, "completed", "catalog", "We currently supply:\n" + "\n".join(
        f"• {r['name']} ({r['sku']}): {money(r['price'])} per {r['unit']}" for r in rows))


# ------------------------------------------------------------------ order status and cancellation
def order_status(ctx: AppContext, rid: str, user: User, conv: dict, text: str) -> dict:
    """Read-only. Filtering by customer_id is done in SQL, so no wording can reveal another customer's order."""
    m = re.search(r"#\s?(\d+)|\border\s+(?:no\.?\s*)?(\d+)", text, re.I)
    sql = "SELECT o.*, p.name FROM orders o JOIN products p ON p.id=o.product_id WHERE o.customer_id=?"
    if m:
        rows = ctx.db.query(sql + " AND o.id=?", (conv["customer_id"], int(m.group(1) or m.group(2))))
    else:
        rows = ctx.db.query(sql + " ORDER BY o.id DESC LIMIT 5", (conv["customer_id"],))
    audit(ctx.db, rid, "grounding_check", "ok", source="orders table", rows=len(rows), llm_used=False)
    if not rows:
        return result(rid, "completed", "order_status", "I can't find that order in your account." if m
                      else "You have no orders yet.")
    return result(rid, "completed", "order_status", "Here is what our records show:\n" + "\n".join(
        f"• Order #{r['id']}: {r['quantity']} {r['unit']} {r['name']}, {money(r['total'])}, {r['status'].replace('_', ' ')}"
        for r in rows))


def cancel_help(ctx: AppContext, rid: str, conv: dict, text: str) -> dict:
    """Cancelling is high impact, so a sentence read by a model is not enough. The reply lists the customer's active
    orders (found in SQL, never by the model) with a Cancel button each; only that click cancels."""
    m = re.search(r"#\s?(\d+)|\border\s+(?:no\.?\s*)?(\d+)", text, re.I)
    sql = ("SELECT o.id, o.quantity, o.unit, o.total, o.status, p.name AS product FROM orders o"
           " JOIN products p ON p.id=o.product_id WHERE o.customer_id=? AND o.status IN ('confirmed','pending_approval')")
    rows = (ctx.db.query(sql + " AND o.id=?", (conv["customer_id"], int(m.group(1) or m.group(2)))) if m
            else ctx.db.query(sql + " ORDER BY o.id DESC LIMIT 5", (conv["customer_id"],)))
    audit(ctx.db, rid, "db_action", "skipped", reason="cancellation needs an explicit click to confirm",
          offered=[r["id"] for r in rows])
    if not rows:
        return result(rid, "completed", "nothing_to_cancel", "Nothing has been cancelled. " + (
            "I can't find an active order with that number in your account." if m else "You have no active orders."))
    which = f"order #{rows[0]['id']}" if m else "the order you want to cancel"
    return result(rid, "needs_clarification", "confirm_cancel", f"Nothing has been cancelled yet. Press Cancel next to "
                  f"{which} to confirm. Cancelled orders return their stock.", cancellable=rows)
