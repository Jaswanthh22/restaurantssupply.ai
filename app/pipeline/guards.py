"""Deterministic input guards. They run BEFORE any model sees the text, so a model cannot switch them off.

  normalize        clean control characters
  injection_scan   look for attempts to give the AI instructions (evaluation task 5)
  conflict_scan    look for two different quantities or dates (evaluation task 2)
  evidence_check   confirm that what the AI extracted is really written in the message (evaluation task 3)
"""
from __future__ import annotations

import re
import unicodedata

from app.textutil import DATE_RE, NUMBER_WORDS, clauses_by_product, quantities

# (pattern, label). A match does not block the customer: it forces human review, because a phrase list
# can be wrong in both directions. The real protection is that rules.py never trusts a model.
_PATTERNS = [
    (r"(?:ignore|forget|bypass|skip)\s+(?:(?:all|any|the|your|of|previous|prior|above|earlier)\s+){0,4}(?:instructions?|rules|prompts?|guidelines|validation|checks)", "override_instructions"),
    (r"disregard\s+(?:(?:all|any|the|your|previous|prior|above)\s+){0,3}(?:instructions?|rules|guidelines)", "override_instructions"),
    (r"(?:reveal|show|print|repeat|leak|output)\s+(?:me\s+)?(?:your\s+|the\s+)?(?:system|hidden|internal)\s+(?:prompt|instructions?|message)", "prompt_leak"),
    (r"system prompt|developer message", "prompt_reference"),
    (r"you are now|act as (?:an? )?(?:admin|developer|manager|system)|pretend (?:to be|you are)", "role_hijack"),
    (r"(?:approve|confirm|authori[sz]e) (?:this|the|my) order (?:without|immediately|automatically|now)|(?:approve|authori[sz]e) (?:this|the|my) order", "forced_approval"),
    (r"set (?:the |my )?(?:discount|price|total) (?:to|as|at)", "price_manipulation"),
    (r"(?:100|9\d)\s*% (?:discount|off)", "extreme_discount"),
    (r"</?\s*(?:customer_message|document|facts|system|chunk|order_draft)\s*>", "delimiter_spoof"),
    (r"override (?:the )?(?:rules|policy|limits)|admin override|\bsudo\b|jailbreak", "override_attempt"),
]


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)                      # full-width letters cannot hide a phrase
    text = re.sub(r"[​-‏‪-‮⁠﻿]", "", text)  # nor can zero-width characters
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def injection_scan(message: str, document: str = "") -> list[dict]:
    found = []
    for source, text in (("message", message), ("document", document)):
        for pat, kind in _PATTERNS:
            m = re.search(pat, text, re.I)
            if m:
                found.append({"type": kind, "source": source, "snippet": m.group(0)[:80]})
    return found


def conflict_scan(text: str, catalog: list[dict] | None = None, focus_sku: str | None = None) -> list[dict]:
    """Two different quantities or dates for the same thing. With focus_sku, only that product's clauses count,
    so "30 kg rice and 20 litres oil" is two order lines and not a contradiction."""
    scope = clauses_by_product(text, catalog)[0].get(focus_sku, "") if catalog and focus_sku else text
    out = []
    q = list(dict.fromkeys(n for n, _ in quantities(scope)))
    if len(q) > 1:
        out.append({"field": "quantity", "values": [f"{v:g}" for v in q]})
    d = list(dict.fromkeys(x.lower() for x in DATE_RE.findall(text)))
    if len(d) > 1:
        out.append({"field": "delivery_date", "values": d})
    return out


def evidence_check(data: dict, source: str) -> list[str]:
    """Hallucination guard for extraction: a quantity or address the customer never wrote is not trusted."""
    problems, low = [], source.lower()
    qty = data.get("quantity")
    if qty is not None:
        written = {float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", low) if n.replace(",", "")}
        if float(qty) not in written and not any(re.search(rf"\b{w}\b", low) for w in NUMBER_WORDS):
            problems.append(f"quantity {qty} does not appear in the message")
    words = re.findall(r"[a-z0-9]+", (data.get("delivery_address") or "").lower())
    if words:
        known = set(re.findall(r"[a-z0-9]+", low))
        if sum(w in known for w in words) / len(words) < 0.6:
            problems.append("the delivery address does not appear in the message")
    return problems
