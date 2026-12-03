"""Backend-controlled LLM gateway: the ONLY place in the project that calls a model (Phases 3, 4, 10, 11).

What happens on every call, for each model in the fallback chain:

  1. circuit breaker   skip a provider that failed 3 times in the last 30 seconds
  2. cache             an identical earlier request is answered for free
  3. budget            reserve the WORST-CASE cost; if it does not fit, do not call
  4. call + retry      timeout, rate limit and outage are retried; bad credentials are not (retrying cannot help)
  5. fallback          after the retries, try the next model
  6. log               every attempt, including failures, becomes one row in ai_calls

If nothing works the gateway raises BudgetExceeded or AllProvidersFailed. It never invents an answer.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass, field

from app.ai.faults import POST, PRE, FaultInjector, apply_post, raise_pre
from app.ai.providers import LLMRequest, Provider
from app.config import ModelRegistry, ModelSpec, Settings
from app.db import Database, get_policy
from app.errors import (AllProvidersFailed, BudgetExceeded, ProviderAuthError, ProviderBadRequest,
                        ProviderError, ProviderOutage, ProviderTimeout, RateLimited)
from app.pipeline.audit import emit
from app.tokens import est_tokens

log = logging.getLogger("dealdesk.gateway")
current_user_id: ContextVar[int | None] = ContextVar("current_user_id", default=None)  # set per request

_STATUS = {ProviderTimeout: "timeout", RateLimited: "rate_limited", ProviderAuthError: "auth_error",
           ProviderOutage: "outage", ProviderBadRequest: "bad_request"}


@dataclass
class CallOutcome:
    text: str
    spec: ModelSpec
    tokens_in: int
    tokens_out: int
    cost_inr: float
    cache_hit: bool
    fallback_used: bool
    cache_key: str
    attempts: list[dict] = field(default_factory=list)
    faulted: bool = False


class LLMGateway:
    def __init__(self, db: Database, settings: Settings, registry: ModelRegistry,
                 providers: dict[str, Provider]):
        self.db, self.s, self.registry, self.providers = db, settings, registry, providers
        self._breaker: dict[str, tuple[int, float]] = {}
        self._reserved: dict[int | None, float] = {}  # estimated cost of calls in flight, per user
        self._lock = threading.Lock()

    # ---- budget
    def spent_today(self, user_id: int | None = None) -> float:
        now = time.time()
        sql, p = "SELECT COALESCE(SUM(cost_inr),0) AS c FROM ai_calls WHERE ts>=? AND cache_hit=0", [now - now % 86400]
        if user_id is not None:
            sql, p = sql + " AND user_id=?", p + [user_id]
        return float(self.db.one(sql, tuple(p))["c"])

    def remaining_budget(self) -> float:
        return get_policy(self.db)["daily_budget_inr"] - self.spent_today()

    @staticmethod
    def estimate_cost(spec: ModelSpec, text: str, max_tokens: int) -> float:
        """Worst case: the full output allowance, so a call admitted by the guard cannot overshoot on output."""
        return (est_tokens(text) * spec.in_per_m + (max_tokens + spec.reasoning_tokens) * spec.out_per_m) / 1e6

    def _reserve(self, est: float) -> str | None:
        """Atomically admit a call against the project and user budgets. Parallel calls (extract + verify)
        each hold a reservation, so together they cannot pass a check that only one of them should."""
        uid, pol = current_user_id.get(), get_policy(self.db)
        with self._lock:
            left = pol["daily_budget_inr"] - self.spent_today() - sum(self._reserved.values())
            if est > left:
                return f"estimated {est:.4f} INR > remaining project budget {max(0, left):.4f} INR"
            if uid is not None:
                left = pol["user_daily_budget_inr"] - self.spent_today(uid) - self._reserved.get(uid, 0.0)
                if est > left:
                    return f"estimated {est:.4f} INR > remaining user budget {max(0, left):.4f} INR"
            self._reserved[uid] = self._reserved.get(uid, 0.0) + est
        return None

    def _release(self, est: float) -> None:
        uid = current_user_id.get()
        with self._lock:
            left = self._reserved.get(uid, 0.0) - est
            if left > 1e-12:
                self._reserved[uid] = left
            else:
                self._reserved.pop(uid, None)

    # ---- circuit breaker: stop hammering a provider that is clearly down, try it again after 30 seconds
    def _is_open(self, provider: str) -> bool:
        n, until = self._breaker.get(provider, (0, 0.0))
        return n >= 3 and time.time() < until

    def breaker_state(self) -> dict[str, dict]:
        return {p: {"open": self._is_open(p), "failures": self._breaker.get(p, (0, 0.0))[0]}
                for p in sorted(self.registry.providers)}

    def _fail(self, provider: str) -> None:
        n, _ = self._breaker.get(provider, (0, 0.0))
        self._breaker[provider] = (n + 1, time.time() + 30)

    def _ok(self, provider: str) -> None:
        self._breaker.pop(provider, None)

    # ---- logging / cache
    def _log(self, rid, stage, spec, version, status, tin=0, tout=0, cost=0.0, latency=0, cache=False,
             error=None, attempt=1, chain_index=0, est_cost=0.0, saved=0.0) -> None:
        self.db.execute(
            "INSERT INTO ai_calls(request_id,ts,stage,provider,model,prompt_version,tokens_in,tokens_out,"
            "cost_inr,latency_ms,status,cache_hit,error,attempt,chain_index,est_cost_inr,saved_inr,user_id)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (rid, time.time(), stage, spec.key, spec.model, version, tin, tout, cost, latency, status,
             int(cache), error, attempt, chain_index, est_cost, saved, current_user_id.get()))
        emit({"type": "model", "stage": stage, "model": spec.key, "status": status, "tokens_in": tin,
              "tokens_out": tout, "cost_inr": round(cost, 6), "latency_ms": latency, "attempt": attempt,
              "fallback": chain_index > 0})  # live view in the browser

    def store_cache(self, o: CallOutcome) -> None:
        if o.faulted or o.cache_hit:
            return
        self.db.execute("INSERT OR REPLACE INTO cache(key,response,tokens_in,tokens_out,created_at) VALUES(?,?,?,?,?)",
                        (o.cache_key, o.text, o.tokens_in, o.tokens_out, time.time()))

    # ---- main entry
    async def call(self, *, rid: str, stage: str, chain: list[ModelSpec], system: str, user: str,
                   version: str, max_tokens: int = 450, temperature: float = 0.0, top_p: float = 1.0,
                   json_mode: bool = True, schema: dict | None = None, faults: FaultInjector | None = None,
                   use_cache: bool = True) -> CallOutcome:
        cands = [m for m in chain if not self._is_open(m.provider)] or list(chain)
        attempts: list[dict] = []
        budget_skips = tried = 0
        cache_ok = use_cache and not (faults and faults.pending())
        for spec in cands:
            ci = chain.index(spec)
            key = hashlib.sha256(json.dumps([spec.model, version, temperature, top_p, system, user]).encode()).hexdigest()
            if cache_ok:
                hit = self.db.one("SELECT response,tokens_in,tokens_out FROM cache WHERE key=? AND created_at>=?",
                                  (key, time.time() - self.s.cache_ttl_hours * 3600))
                if hit:
                    saved = ((hit["tokens_in"] or 0) * spec.in_per_m + (hit["tokens_out"] or 0) * spec.out_per_m) / 1e6
                    self._log(rid, stage, spec, version, "cache_hit", cache=True, chain_index=ci, saved=saved)
                    return CallOutcome(hit["response"], spec, 0, 0, 0.0, True, ci > 0, key, attempts)
            est = self.estimate_cost(spec, system + user, max_tokens)
            err = self._reserve(est)
            if err:
                budget_skips += 1
                self._log(rid, stage, spec, version, "budget_skip", error=err, chain_index=ci, est_cost=est)
                attempts.append({"model": spec.key, "status": "budget_skip", "error": err})
                continue
            tried += 1
            try:
                out = await self._attempt_model(rid, stage, spec, version, ci, key, est, attempts, faults, LLMRequest(
                    system, user, spec.model, stage, max_tokens + spec.reasoning_tokens, temperature, top_p, json_mode,
                    schema if spec.schema_decoding else None))
            finally:
                self._release(est)
            if out:
                return out
        if tried == 0 and budget_skips > 0:
            raise BudgetExceeded("AI budget exhausted")
        raise AllProvidersFailed(attempts)

    async def _attempt_model(self, rid, stage, spec, version, ci, key, est, attempts, faults,
                             req: LLMRequest) -> CallOutcome | None:
        """One model with bounded retries. None means: move on to the next model in the chain."""
        for attempt in range(1, self.s.provider_retries + 2):
            t0 = time.perf_counter()
            try:
                pre = faults.take(PRE, stage, ci, spec.key) if faults else None
                if pre:
                    raise_pre(pre)
                resp = await asyncio.wait_for(self.providers[spec.provider].complete(req),
                                              spec.timeout_s or self.s.timeout_s)
                text = resp.text
                post = faults.take(POST, stage, ci, spec.key) if faults else None
                if post:
                    text = apply_post(post, text, stage)
                cost = (resp.tokens_in * spec.in_per_m + resp.tokens_out * spec.out_per_m) / 1e6
                self._log(rid, stage, spec, version, "ok", resp.tokens_in, resp.tokens_out, cost,
                          int((time.perf_counter() - t0) * 1000), attempt=attempt, chain_index=ci, est_cost=est)
                self._ok(spec.provider)
                return CallOutcome(text, spec, resp.tokens_in, resp.tokens_out, cost, False, ci > 0, key, attempts,
                                   faulted=bool(post))
            except asyncio.TimeoutError:
                e: ProviderError = ProviderTimeout("provider call timed out")
            except ProviderError as pe:
                e = pe
            except Exception as ex:  # an adapter bug or surprising payload must still reach the fallback chain
                log.exception("unexpected provider failure model=%s", spec.key)
                e = ProviderOutage(f"unexpected provider failure: {type(ex).__name__}")
            status = next((v for k, v in _STATUS.items() if isinstance(e, k)), "error")
            self._log(rid, stage, spec, version, status, latency=int((time.perf_counter() - t0) * 1000),
                      error=str(e)[:300], attempt=attempt, chain_index=ci, est_cost=est)
            attempts.append({"model": spec.key, "status": status, "attempt": attempt, "error": str(e)[:300]})
            log.warning("llm call failed rid=%s stage=%s model=%s status=%s attempt=%d", rid, stage, spec.key,
                        status, attempt)
            self._fail(spec.provider)
            if not e.retryable or attempt > self.s.provider_retries:
                return None
            delay = getattr(e, "retry_after", None) or self.s.backoff_s * attempt * random.uniform(1, 1.5)
            await asyncio.sleep(min(delay, 2.0) if self.s.backoff_s > 0 else 0)
        return None
