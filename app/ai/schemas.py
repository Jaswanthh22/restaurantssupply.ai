"""JSON schemas for every critical AI output: the contract between the models and the backend (Phase 6).

The same schema is used three times:
  1. written into the prompt, so the model knows what to produce
  2. sent to providers that can constrain decoding to a schema (wire_schema, Phase 3)
  3. enforced by app/ai/validator.py on every reply, because (1) and (2) can both fail
"""
from __future__ import annotations

# "status" and "cancel" are recognised so that they can be answered from the database; a model never performs them.
INTENTS = ["order", "query", "negotiate", "status", "cancel", "other"]

EXTRACTION_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["intent", "product_sku", "quantity", "unit", "requested_discount_pct", "delivery_address",
                 "delivery_date", "questions", "conflicts", "confidence"],
    "properties": {
        "intent": {"type": "string", "enum": INTENTS},
        "product_sku": {"type": ["string", "null"], "maxLength": 40, "pattern": r"[A-Za-z]{2,10}-[A-Za-z0-9]+"},
        "quantity": {"type": ["integer", "null"], "minimum": 1, "maximum": 100000},
        "unit": {"type": ["string", "null"], "maxLength": 20},
        "requested_discount_pct": {"type": ["number", "null"], "minimum": 0, "maximum": 100},
        "delivery_address": {"type": ["string", "null"], "maxLength": 300},
        "delivery_date": {"type": ["string", "null"], "maxLength": 40},
        "questions": {"type": "array", "maxItems": 5, "items": {"type": "string", "maxLength": 200}},
        "conflicts": {"type": "array", "maxItems": 5, "items": {
            "type": "object", "additionalProperties": False, "required": ["field", "values"],
            "properties": {"field": {"type": "string"},
                           "values": {"type": "array", "items": {"type": "string"}}}}},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
    },
}

ANSWER_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["answer", "fact_refs", "unavailable"],
    "properties": {
        "answer": {"type": "string", "maxLength": 600},
        "fact_refs": {"type": "array", "maxItems": 12, "items": {"type": "string", "maxLength": 80}},
        "unavailable": {"type": "array", "maxItems": 8, "items": {"type": "string", "maxLength": 120}},
    },
}


def wire_schema(schema):
    """The schema in the subset every constrained decoder accepts. Patterns, lengths and ranges are dropped here
    because vendors support them unevenly; the validator still enforces them on the reply."""
    if isinstance(schema, dict):
        return {k: wire_schema(v) for k, v in schema.items()
                if k not in ("pattern", "maxLength", "minLength", "minimum", "maximum", "maxItems")}
    return [wire_schema(v) for v in schema] if isinstance(schema, list) else schema
