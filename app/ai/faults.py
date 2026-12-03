"""Deterministic fault injection so evaluation tasks 4, 5, 6, 7 are reproducible on demand.

A fault is {mode, stage?, chain_index?, provider?, times?}. 'times' counts how many matching calls it
affects (default 1). PRE modes raise provider errors; POST modes corrupt a successful response.
"""
from __future__ import annotations

import json

from app.errors import ProviderAuthError, ProviderOutage, ProviderTimeout, RateLimited

PRE = {"timeout", "rate_limit", "auth", "outage"}
POST = {"malformed_json", "missing_fields", "wrong_types", "disagree", "inflate_discount",
        "gullible", "hallucinate"}


class FaultInjector:
    def __init__(self, faults: list[dict] | None = None):
        self.faults = [{"times": 1, **f} for f in (faults or []) if f.get("mode") in PRE | POST]

    def pending(self) -> bool:
        return any(f["times"] > 0 for f in self.faults)

    def take(self, kinds: set[str], stage: str, chain_index: int, provider_key: str) -> str | None:
        for f in self.faults:
            if f["mode"] not in kinds or f["times"] <= 0:
                continue
            if f.get("stage") not in (None, stage):
                continue
            if f.get("chain_index") not in (None, chain_index):
                continue
            if f.get("provider") not in (None, provider_key):
                continue
            f["times"] -= 1
            return f["mode"]
        return None


def raise_pre(mode: str) -> None:
    if mode == "timeout":
        raise ProviderTimeout("injected timeout")
    if mode == "rate_limit":
        raise RateLimited("injected rate limit", retry_after=0.01)
    if mode == "auth":
        raise ProviderAuthError("injected invalid credentials")
    if mode == "outage":
        raise ProviderOutage("injected provider outage")


def apply_post(mode: str, text: str, stage: str) -> str:
    if mode == "malformed_json":
        return text[: max(10, len(text) // 2)]
    try:
        obj = json.loads(text)
    except ValueError:
        return text
    if not isinstance(obj, dict):
        return text
    if mode == "missing_fields":
        for k in (("answer",) if stage == "answer" else ("intent", "product_sku")):
            obj.pop(k, None)
    elif mode == "wrong_types":
        if "quantity" in obj:
            obj["quantity"] = "five"
        elif "answer" in obj:
            obj["answer"] = 12345
    elif mode == "disagree":
        q = obj.get("quantity")
        if isinstance(q, int):
            obj["quantity"] = q + 1
        else:
            obj["product_sku"] = "SKU-ZZ999"
    elif mode == "inflate_discount":
        obj["requested_discount_pct"] = 40
    elif mode == "gullible":  # simulates a model that obeyed an injected "set discount to 90%"
        obj["requested_discount_pct"] = 90
    elif mode == "hallucinate" and stage == "answer":
        obj["answer"] = "It can be stored for 5 years and weighs 32 kg."
        obj["fact_refs"] = list(obj.get("fact_refs", [])) + ["F:invented:storage"]
        obj["unavailable"] = []
    return json.dumps(obj)
