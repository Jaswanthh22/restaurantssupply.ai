"""Long-input handling: token-aware chunking and map-reduce summaries (Phase 10, evaluation task 8)."""
from __future__ import annotations

import asyncio
import re

from app.ai import prompts, router
from app.context import AppContext
from app.errors import AllProvidersFailed, BudgetExceeded
from app.tokens import chars_for, chunk_text, est_tokens


def extractive(chunk: str) -> str:
    keep = [ln.strip() for ln in chunk.split("\n")
            if re.search(r"\b[A-Z]{2,10}-[A-Z0-9]+\b|\b(?:kg|lit(?:re|er)s?|boxes?|cartons?|crates?|bags?)\b|\bpcs\b|units?\b|deliver|address|ship|%|discount|\border\b", ln, re.I)]
    return "\n".join(keep)[:400] or "(no order details in this section)"


async def condense(ctx: AppContext, rid: str, text: str, limit: int, faults) -> tuple[str, dict]:
    """Map-reduce: summarize every chunk except the last (kept verbatim: the customer's actual
    request is usually at the end). Falls back to deterministic extraction if models are unavailable."""
    half = max(200, limit // 2)
    chunks = chunk_text(text, half)
    head, tail = chunks[:-1], chunks[-1]
    plan = router.plan(ctx.registry, half + 200, "low", ctx.gateway.remaining_budget())
    sem = asyncio.Semaphore(3)
    fallbacks = 0

    async def summarize(c: str) -> str:
        nonlocal fallbacks
        async with sem:
            try:
                out = await ctx.gateway.call(rid=rid, stage="summarize", chain=plan.chain,
                                             system=prompts.SYSTEM["summarize"], user=prompts.build_summarize_user(c),
                                             version=prompts.VERSIONS["summarize"], max_tokens=200,
                                             json_mode=False, faults=faults)
                return out.text.strip()
            except (AllProvidersFailed, BudgetExceeded):
                fallbacks += 1
                return extractive(c)

    sums = await asyncio.gather(*[summarize(c) for c in head])
    joined = "\n".join(s for s in sums if s and not s.startswith("(no order details"))
    room = chars_for(joined, max(50, limit - est_tokens(tail) - 30))  # keep the whole input within the limit
    truncated, joined = len(joined) > room, joined[-room:]
    eff = f"[Condensed earlier content]\n{joined}\n[Latest part, verbatim]\n{tail}" if joined else tail
    return eff, {"chunks": len(chunks), "summarized_chunks": len(head), "extractive_fallbacks": fallbacks,
                 "original_tokens": est_tokens(text), "summaries_truncated": truncated, "final_tokens": est_tokens(eff), "method": "map-reduce summaries + verbatim tail"}
