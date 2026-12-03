"""Read-only aggregates behind the AI Operations dashboard. Every number comes from the ledger tables
(ai_calls, audit_log, messages, orders); nothing is estimated here except the labelled projection."""
from __future__ import annotations

import json
import math
import time
from collections import Counter, defaultdict

from app.context import AppContext
from app.db import get_policy, last_report

RANGES = (24, 168, 720)
STAGES = [  # (label in the brief, audit_log stages that prove it ran)
    ("User input", ("preprocess",)), ("Preprocessing", ("injection_scan",)), ("Model selection", ("model_selection",)),
    ("Prompt engineering", ("prompt_build",)), ("LLM + structured output", ("extract.validate",)),
    ("Multi-model verification", ("compare",)), ("Business rules", ("business_rules",)),
    ("Authorization", ("authorization",)), ("Database action", ("db_action",)),
    ("Frontend confirmation", ("frontend_confirmation",)),
]


def _pct(values: list[float], q: float) -> float:
    v = sorted(values)
    return v[min(len(v) - 1, max(0, math.ceil(q * len(v)) - 1))] if v else 0


def _ratio(a: float, b: float) -> float | None:
    return round(a / b, 4) if b else None


def build(ctx: AppContext, hours: int = 24) -> dict:
    db, now = ctx.db, time.time()
    hours = hours if hours in RANGES else 24
    since, step = now - hours * 3600, 3600 if hours == 24 else 86400
    first, last = int(since // step) + 1, int(now // step)
    since = first * step  # align to whole buckets so charts and totals cover exactly the same calls
    buckets = [b * step for b in range(first, last + 1)]
    pol = get_policy(db)
    calls = db.query("SELECT * FROM ai_calls WHERE ts>=? ORDER BY id", (since,))
    audit = db.query("SELECT request_id,ts,stage,status,actor,validation,detail FROM audit_log WHERE ts>=? ORDER BY id", (since,))
    for a in audit:
        a["detail"] = json.loads(a["detail"])
    by_stage: dict[str, list[dict]] = defaultdict(list)
    for a in audit:
        by_stage[a["stage"]].append(a)
    ok = [c for c in calls if c["status"] == "ok"]
    # Evaluation and benchmark runs cost real money, so they count as spend, but they are not user traffic:
    # evaluation rows are per-model totals, and neither belongs in per-request, latency or context figures.
    traffic = [c for c in ok if c["stage"] not in ("evaluation", "benchmark")]
    failed = [c for c in calls if c["status"] not in ("ok", "cache_hit", "budget_skip")]
    models = [m.key for m in ctx.registry.models]
    models += sorted({c["provider"] for c in ok} - set(models))  # models used earlier, since unconfigured
    confirms = by_stage["frontend_confirmation"]
    n_req = len(confirms)

    def series(pick) -> dict:
        out = {m: [0.0] * len(buckets) for m in models}
        for c in ok:
            out[c["provider"]][int(c["ts"] // step) - first] += pick(c)
        return out

    # ---- cost
    spent = ctx.gateway.spent_today()
    elapsed = max(0.04, (now % 86400) / 86400)
    users = db.query("SELECT u.name,u.role,COUNT(*) calls,SUM(c.tokens_in+c.tokens_out) tokens,SUM(c.cost_inr) cost_inr,"
                     " SUM(CASE WHEN c.ts>=? THEN c.cost_inr ELSE 0 END) today_inr FROM ai_calls c JOIN users u ON u.id=c.user_id"
                     " WHERE c.ts>=? GROUP BY u.id ORDER BY cost_inr DESC", (now - now % 86400, since))
    stage_cost: dict[str, dict] = {}
    for c in ok:
        s = stage_cost.setdefault(c["stage"], {"stage": c["stage"], "calls": 0, "tokens_in": 0, "tokens_out": 0, "cost_inr": 0.0})
        s["calls"] += 1
        s["tokens_in"] += c["tokens_in"]
        s["tokens_out"] += c["tokens_out"]
        s["cost_inr"] += c["cost_inr"]
    stages = sorted(stage_cost.values(), key=lambda s: -s["cost_inr"])
    total_cost = sum(c["cost_inr"] for c in ok)
    hits = [c for c in calls if c["status"] == "cache_hit"]
    est = [c for c in ok if c["est_cost_inr"] > 0]
    cost = {"budget_inr": pol["daily_budget_inr"], "user_budget_inr": pol["user_daily_budget_inr"], "spent_today_inr": spent,
            "remaining_inr": max(0.0, pol["daily_budget_inr"] - spent), "projected_today_inr": spent / elapsed,
            "range_inr": total_cost, "per_request_inr": sum(c["cost_inr"] for c in traffic) / n_req if n_req else None,
            "saved_inr": sum(c["saved_inr"] for c in hits), "cache_hits": len(hits),
            "cache_hit_rate": _ratio(len(hits), len(hits) + len(ok)),
            "budget_blocks": sum(c["status"] == "budget_skip" for c in calls),
            "requests_blocked": sum(a["detail"].get("code") == "budget_exceeded" for a in confirms),
            "estimate_inr": sum(c["est_cost_inr"] for c in est), "estimated_actual_inr": sum(c["cost_inr"] for c in est),
            "series": series(lambda c: c["cost_inr"]), "by_stage": stages, "by_user": users}

    # ---- tokens and context
    tin, tout = [0] * len(buckets), [0] * len(buckets)
    for c in ok:
        i = int(c["ts"] // step) - first
        tin[i] += c["tokens_in"]
        tout[i] += c["tokens_out"]
    condensed = [{"request_id": a["request_id"], "ts": a["ts"], **{k: a["detail"].get(k) for k in (
        "original_tokens", "final_tokens", "limit", "chunks", "summarized_chunks", "extractive_fallbacks", "method")},
        "document": a["detail"].get("document")} for a in by_stage["context_management"]]
    window = []
    for m in ctx.registry.models:
        peak = max((c["tokens_in"] for c in traffic if c["provider"] == m.key), default=0)
        window.append({"model": m.key, "peak_prompt_tokens": peak, "context_tokens": m.context_tokens,
                       "utilization": round(peak / m.context_tokens, 6)})
    tokens = {"in": sum(tin), "out": sum(tout), "series_in": tin, "series_out": tout,
              "per_request": sum(c["tokens_in"] + c["tokens_out"] for c in traffic) / n_req if n_req else None,
              "input_limit": pol["max_input_tokens"], "condensed": list(reversed(condensed))[:12], "condensed_count": len(condensed),
              "tokens_avoided": sum((c["original_tokens"] or 0) - (c["final_tokens"] or 0) for c in condensed),
              "window": window}

    # ---- models and routing
    sel = by_stage["model_selection"]
    table = []
    for key in models:
        mine = [c for c in calls if c["provider"] == key and c["stage"] not in ("evaluation", "benchmark")]
        good = [c for c in mine if c["status"] == "ok"]
        bad = [c for c in mine if c["status"] not in ("ok", "cache_hit", "budget_skip")]
        spec = next((m for m in ctx.registry.models if m.key == key), None)
        lat = [c["latency_ms"] for c in good]
        table.append({"model": key, "vendor_model": spec.model if spec else (mine[0]["model"] if mine else ""),
                      "provider": spec.provider if spec else "", "tier": spec.tier if spec else "not configured",
                      "open_weight": bool(spec and spec.open_weight), "context_tokens": spec.context_tokens if spec else None,
                      "in_per_m": spec.in_per_m if spec else None, "out_per_m": spec.out_per_m if spec else None,
                      "calls": len(good), "failures": len(bad), "cache_hits": sum(c["status"] == "cache_hit" for c in mine),
                      "success_rate": _ratio(len(good), len(good) + len(bad)), "p50_ms": _pct(lat, .5), "p95_ms": _pct(lat, .95),
                      "tokens": sum(c["tokens_in"] + c["tokens_out"] for c in good), "cost_inr": sum(c["cost_inr"] for c in good)})
    reasons = Counter((a["detail"].get("extractor_reason") or "").split(" (")[0] for a in sel)
    routing = {"table": table, "complexity": dict(Counter(a["detail"].get("complexity") for a in sel)),
               "extractor": dict(Counter(a["detail"].get("extractor") for a in sel)),
               "verifier": dict(Counter(a["detail"].get("verifier") for a in sel)),
               "reasons": [{"reason": r, "count": n} for r, n in reasons.most_common(8)],
               "benchmark": last_report(db, "benchmark"),
               "independent_possible": len(ctx.registry.providers) >= 2, "arbiter_possible": len(ctx.registry.providers) >= 3}

    # ---- reliability and security
    valid: dict[str, dict] = {}
    for s, rows in by_stage.items():
        if s.endswith(".validate"):
            c = Counter(r["status"] for r in rows)
            valid[s[:-9]] = {"ok": c["ok"], "invalid": c["invalid"]}
    inj = [f for a in by_stage["injection_scan"] for f in a["detail"].get("findings", [])]
    reliability = {
        "calls": len(ok) + len(failed), "failed": len(failed), "success_rate": _ratio(len(ok), len(ok) + len(failed)),
        "failures_by_status": dict(Counter(c["status"] for c in failed)), "retries": sum(c["attempt"] > 1 for c in calls),
        "fallbacks": sum(c["status"] == "ok" and c["chain_index"] > 0 for c in calls),
        "breaker": ctx.gateway.breaker_state(), "validation": valid,
        "verification": dict(Counter(a["status"] for a in by_stage["compare"])),
        "reverified": len(by_stage["independence_check"]), "arbitrations": len(by_stage["arbitration"]),
        "injection_requests": sum(a["status"] == "flagged" for a in by_stage["injection_scan"]),
        "injection_types": dict(Counter(f["type"] for f in inj)),
        "conflicts": sum(a["status"] == "flagged" for a in by_stage["conflict_scan"]),
        "grounding_blocked": sum(a["status"] == "blocked" for a in by_stage["grounding_check"]),
        "leaks_blocked": len(by_stage["output_filter"])}

    # ---- workflow and outcomes
    seen = defaultdict(set)
    for a in audit:
        seen[a["stage"]].add(a["request_id"])
    rules_hit = Counter()
    for a in by_stage["business_rules"]:
        rules_hit.update((r["rule"], r["severity"]) for r in a["detail"].get("results", []) if not r["passed"])
    cost_by_req, tok_by_req = Counter(), Counter()
    for c in calls:
        cost_by_req[c["request_id"]] += c["cost_inr"]
        tok_by_req[c["request_id"]] += c["tokens_in"] + c["tokens_out"]
    recent = [{"request_id": a["request_id"], "ts": a["ts"], "status": a["status"], "code": a["detail"].get("code"),
               "actor": a["actor"], "cost_inr": cost_by_req[a["request_id"]], "tokens": tok_by_req[a["request_id"]]}
              for a in reversed(confirms[-25:])]
    orders = {r["status"]: r for r in db.query("SELECT status,COUNT(*) n,SUM(total) total FROM orders WHERE created_at>=? GROUP BY status", (since,))}
    workflow = {"requests": n_req, "outcomes": dict(Counter(a["status"] for a in confirms)),
                "codes": [{"code": c, "count": n} for c, n in Counter(a["detail"].get("code") for a in confirms).most_common(12)],
                "stages": [{"label": lb, "requests": len(set().union(*[seen[s] for s in ss]))} for lb, ss in STAGES],
                "rules": [{"rule": r, "severity": s, "count": n} for (r, s), n in rules_hit.most_common(12)],
                "orders": orders, "pending_approvals": db.one("SELECT COUNT(*) n FROM approvals WHERE status='pending'")["n"],
                "human_decisions": dict(Counter(a["status"] for a in by_stage["human_decision"])), "recent": recent}

    ev = last_report(db, "evaluation")
    return {"generated_at": now, "hours": hours, "bucket_seconds": step, "buckets": buckets, "models": models,
            "mode": "simulated" if all(p.startswith("mock-") for p in ctx.registry.providers) else "live",
            "providers": sorted(ctx.registry.providers),
            "cost": cost, "tokens": tokens, "routing": routing, "reliability": reliability, "workflow": workflow,
            "evaluation": {"summary": ev["summary"], "saved_at": ev["saved_at"], "providers": ev.get("providers"),
                           "tasks": [{"id": t["id"], "name": t["name"], "passed": t["passed"]} for t in ev["tasks"]]} if ev else None}
