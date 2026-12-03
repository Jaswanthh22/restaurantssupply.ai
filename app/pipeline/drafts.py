"""Multi-turn clarification: remember the partial order and complete it from the customer's reply.

A draft is stored with the assistant's question. It also remembers whether the earlier message was verified and
whether it contained an injection attempt, so splitting a suspicious order over two messages does not clean it.
"""
from __future__ import annotations

import json

DRAFT_FIELDS = ("product_sku", "quantity", "unit", "requested_discount_pct", "delivery_address", "delivery_date")


def prior_draft(db, conversation_id: int) -> dict | None:
    """The validated partial order the assistant last asked about, if this message follows it directly."""
    row = db.one("SELECT payload FROM messages WHERE conversation_id=? AND role='assistant' ORDER BY id DESC LIMIT 1",
                 (conversation_id,))
    payload = json.loads(row["payload"]) if row else {}
    draft = payload.get("draft") if payload.get("status") == "needs_clarification" else None
    return draft if draft and draft.get("lines") else None


def make_draft(lines: list[dict], injection: bool) -> dict | None:
    """lines: [{data, verified, drop}]. Fields in 'drop' were contradictory, so they are asked for again."""
    if any(not ln["drop"] <= set(DRAFT_FIELDS) for ln in lines):
        return None  # a conflict we cannot map to a field: the customer must restate the order
    return {"injection": injection, "lines": [
        {"fields": {f: None if f in ln["drop"] else ln["data"][f] for f in DRAFT_FIELDS}, "verified": ln["verified"]}
        for ln in lines]}


def merge_line(old: dict, data: dict) -> dict | None:
    """Fill gaps in the new extraction from the draft. None when this message starts something else."""
    if data["intent"] in ("status", "cancel") or (data["intent"] == "query" and data["questions"]):
        return None
    if not any(data[f] for f in DRAFT_FIELDS) and not data["conflicts"]:
        return None
    if data["product_sku"] and old["product_sku"] and data["product_sku"].upper() != old["product_sku"].upper():
        return None
    return {**data, "intent": "order", **{f: old[f] if data[f] is None else data[f] for f in DRAFT_FIELDS}}
