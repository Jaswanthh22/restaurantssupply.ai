"""Structured model calls and field-level comparison (Phases 6 and 8)."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from difflib import SequenceMatcher

from app.ai import prompts
from app.ai.validator import validate
from app.context import AppContext
from app.pipeline.audit import audit
from app.textutil import canonical_unit

# Fields compared between the extractor and the verifier. A difference is shown to staff
# instead of silently choosing one model's interpretation.
KEY_FIELDS = ("intent", "product_sku", "quantity", "unit", "requested_discount_pct",
              "delivery_address", "delivery_date")


def parse_json(text: str):
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    s, e = t.find("{"), t.rfind("}")
    if s == -1 or e <= s:
        return None, "malformed JSON: no complete object found"
    try:
        return json.loads(t[s:e + 1]), None
    except ValueError as ex:
        return None, f"malformed JSON: {ex}"


@dataclass
class Structured:
    data: dict | None
    outcome: object
    attempts: int
    errors: list


async def structured_call(ctx: AppContext, rid: str, stage: str, chain, system: str, user: str, schema: dict,
                          faults, max_tokens: int = 450, line: str | None = None) -> Structured:
    """Call -> parse -> validate -> bounded re-ask. Never returns unvalidated data (evaluation task 4).

    Attempt 1 uses the normal prompt. If the reply is invalid, the exact validator errors are sent back and the
    model gets schema_retries (2) more chances. After that .data is None and the caller must fail safely."""
    version, prompt, errors, last = prompts.VERSIONS[stage], user, [], None
    total = ctx.settings.schema_retries + 1
    for attempt in range(1, total + 1):
        out = await ctx.gateway.call(rid=rid, stage=stage, chain=chain, system=system, user=prompt,
                                     version=version, max_tokens=max_tokens, faults=faults, schema=schema)
        last = out
        data, err = parse_json(out.text)
        errs = [err] if err else validate(data, schema)
        audit(ctx.db, rid, f"{stage}.validate", "ok" if not errs else "invalid", provider=out.spec.key,
              model=out.spec.model,
              validation={"attempt": attempt, "errors": errs, **({"line": line} if line else {})})
        if not errs:
            ctx.gateway.store_cache(out)
            return Structured(data, out, attempt, errors)
        errors.append(errs)
        prompt = prompts.build_repair(user, out.text, errs)
    return Structured(None, last, total, errors)


def _norm(f: str, v):
    if f == "requested_discount_pct":
        return round(float(v or 0), 2)
    if f == "unit":
        return canonical_unit(v) if v else None
    if isinstance(v, (int, float)):
        return round(float(v), 2)
    return re.sub(r"[^a-z0-9]+", " ", v.lower()).strip() if isinstance(v, str) else v


def compare(a: dict, b: dict) -> list[dict]:
    """Field by field, never as raw text: "20 kg" and "20 KG." are the same order, 20 and 21 are not."""
    diffs = []
    for f in KEY_FIELDS:
        va, vb = a.get(f), b.get(f)
        if f == "delivery_address" and isinstance(va, str) and isinstance(vb, str):
            same = SequenceMatcher(None, _norm(f, va), _norm(f, vb)).ratio() >= 0.9
        else:
            same = _norm(f, va) == _norm(f, vb)
        if not same:
            diffs.append({"field": f, "extractor": va, "verifier": vb})
    return diffs
