"""Model selection rules (Phase 4). Deterministic, so the same request always gets the same explanation.

  1 fit         drop models whose context window is too small for the input plus the reply
  2 complexity  low -> cheapest model; medium -> cheapest fast model; high -> strongest model
                (a document, an injection, a conflict or a long input makes a request "high")
  3 budget      if the choice would use more than half of what is left today, use the cheapest instead
  4 fallback    the remaining fitting models, cheapest first
Every plan carries a human-readable reason that is written to the audit log."""
from __future__ import annotations

from dataclasses import dataclass

from app.config import ModelRegistry, ModelSpec


@dataclass
class RoutePlan:
    chain: list[ModelSpec]
    reason: str
    complexity: str
    independent: bool = True


def classify_complexity(est_tokens: int, has_document: bool, injection: bool, conflicts: bool) -> str:
    if has_document or injection or conflicts or est_tokens > 1500:
        return "high"
    return "medium" if est_tokens > 400 else "low"


def _cost(m: ModelSpec) -> float:
    return m.in_per_m + m.out_per_m


def plan(registry: ModelRegistry, est_tokens: int, complexity: str, remaining_budget: float,
         exclude: set[str] | None = None) -> RoutePlan | None:
    usable = [m for m in registry.models if m.provider not in (exclude or set())]
    if not usable:
        return None
    need = est_tokens * 1.25 + 900  # prompt overhead + output headroom
    fit = [m for m in usable if m.context_tokens >= need] or sorted(usable, key=lambda m: -m.context_tokens)[:1]
    by_cost = sorted(fit, key=_cost)
    if complexity == "high":
        strong = [m for m in by_cost if m.tier == "strong"]
        primary = strong[0] if strong else by_cost[-1]
        why = "high complexity -> strongest fitting model"
    elif complexity == "medium":
        fast = [m for m in by_cost if m.tier == "fast"]
        primary = fast[0] if fast else by_cost[0]
        why = "medium complexity -> cheapest fast-tier model"
    else:
        primary = by_cost[0]
        why = "low complexity -> cheapest fitting model"
    est_cost = (est_tokens * primary.in_per_m + 400 * primary.out_per_m) / 1e6
    if remaining_budget > 0 and est_cost > 0.5 * remaining_budget and primary is not by_cost[0]:
        primary, why = by_cost[0], why + "; budget pressure -> downgraded to cheapest"
    chain = [primary] + [m for m in by_cost if m is not primary]
    return RoutePlan(chain, f"{why} ({primary.key}, ctx {primary.context_tokens})", complexity)


# The verifier must come from another VENDOR: two models trained by one company tend to make the same mistakes.
def plan_verifier(registry: ModelRegistry, primary: ModelSpec, est_tokens: int,
                  remaining_budget: float) -> RoutePlan:
    other = plan(registry, est_tokens, "low", remaining_budget, exclude={primary.provider})
    if other:
        other.reason = "independent second provider: " + other.reason
        return other
    same = [m for m in registry.models if m.key != primary.key]
    chain = same or [primary]
    return RoutePlan(chain, "only one provider available: verification is NOT independent", "low", False)


# A third vendor, used only when the first two disagree.
def plan_arbiter(registry: ModelRegistry, used_providers: set[str], est_tokens: int,
                 remaining_budget: float) -> RoutePlan | None:
    p = plan(registry, est_tokens, "high", remaining_budget, exclude=used_providers)
    if p:
        p.reason = "third provider for arbitration: " + p.reason
    return p
