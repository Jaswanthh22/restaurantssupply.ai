"""FastAPI layer: authentication, role checks, and thin wrappers around the pipeline (Phase 2).

No business decision is made here. Each endpoint checks WHO is calling, then hands over to app/pipeline.
The browser never talks to an AI provider and never receives an API key.

Run:  uvicorn app.api:app --host 0.0.0.0 --port 8000"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
import uuid
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path

from fastapi import Depends, FastAPI, Header, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app import analytics
from app.ai import prompts
from app.ai.gateway import current_user_id
from app.ai.schemas import ANSWER_SCHEMA, EXTRACTION_SCHEMA
from app.context import AppContext, build_context
from app.config import Settings, model_catalog
from app.db import DEFAULT_POLICY, get_policy, inspect_database, last_report, save_report, set_policy
from app.errors import (AuthenticationError, AuthorizationError, BudgetExceeded, DealDeskError, NotFound, RuleViolation,
                        TooManyRequests)
from app.evals.benchmark import run_benchmark
from app.evals.report import to_markdown
from app.evals.runner import TASKS, record_run, run_all
from app.pipeline import orders as order_svc
from app.pipeline.audit import audit, sink, trace
from app.pipeline.orchestrator import process_message
from app.security import RateLimiter, User, authenticate, login, logout, require_role

STATIC = Path(__file__).resolve().parent.parent / "static"
# "Save" writes JSON files into the project folder (saved/orders, saved/conversations). SAVE_DIR overrides the location.
# On Vercel only /tmp is writable, so saves go to /tmp/saved there.
SAVE_DIR = Path(os.getenv("SAVE_DIR") or ("/tmp/saved" if os.getenv("VERCEL") else Path(__file__).resolve().parent.parent / "saved"))


def _save_json(kind: str, name: str, doc: dict) -> dict:
    folder = SAVE_DIR / kind
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    tmp.replace(path)  # atomic: a half-written file is never left behind
    try:
        shown = str(path.relative_to(SAVE_DIR.parent))
    except ValueError:
        shown = str(path)
    return {"saved": True, "path": shown}
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("dealdesk.api")
limiter = RateLimiter()
_running: set[asyncio.Task] = set()  # keeps streamed requests alive if the browser disconnects half-way
_docs = None if Settings().is_production else "/docs"


@asynccontextmanager
async def lifespan(_: FastAPI):
    c = get_ctx()  # fail at start-up, not on the first request, when configuration is wrong
    if len(c.registry.providers) < 3:
        log.warning("only %d provider(s) configured; verification or arbitration will be limited", len(c.registry.providers))
    yield
    c.db.close()
    get_ctx.cache_clear()


app = FastAPI(title="RestaurantSupply AI", version="2.0", docs_url=_docs, redoc_url=None,
              openapi_url="/openapi.json" if _docs else None, lifespan=lifespan)


app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.middleware("http")
async def harden(request: Request, call_next):
    rid, t0 = uuid.uuid4().hex[:12], time.perf_counter()
    try:
        resp = await call_next(request)
    except Exception:
        log.exception("unhandled error http_id=%s path=%s", rid, request.url.path)
        resp = JSONResponse({"error": "internal error", "http_id": rid}, status_code=500)
    resp.headers["X-Request-ID"] = rid
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    if request.url.path not in ("/docs", "/openapi.json"):
        resp.headers["Content-Security-Policy"] = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' "
                                                   "'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'")
    # API data is never stored; pages and scripts are re-checked, so a new deployment is visible immediately.
    resp.headers["Cache-Control"] = "no-store" if request.url.path.startswith("/api/") else "no-cache"
    log.info("http_id=%s %s %s -> %s %dms", rid, request.method, request.url.path, resp.status_code,
             (time.perf_counter() - t0) * 1000)
    return resp


@lru_cache(maxsize=1)
def get_ctx() -> AppContext:
    return build_context()


def _bearer(authorization: str | None) -> str | None:
    return authorization.split(" ", 1)[1] if authorization and authorization.lower().startswith("bearer ") else None


def user_dep(authorization: str | None = Header(None)) -> User:
    return authenticate(get_ctx().db, _bearer(authorization))


@app.exception_handler(DealDeskError)
async def _errors(_: Request, e: DealDeskError):
    code = (401 if isinstance(e, AuthenticationError) else 403 if isinstance(e, AuthorizationError)
            else 404 if isinstance(e, NotFound) else 409 if isinstance(e, RuleViolation) else 429 if isinstance(e, (TooManyRequests, BudgetExceeded)) else 400)
    return JSONResponse({"error": str(e)}, status_code=code)


class LoginIn(BaseModel):
    email: str = Field(max_length=200)
    password: str = Field(max_length=200)


class ChatIn(BaseModel):
    conversation_id: int | None = None
    text: str = Field(max_length=200_000)
    attachment: str | None = Field(None, max_length=400_000)
    faults: list[dict] | None = None
    model: str | None = Field(None, max_length=80)  # None or "auto": automatic routing


class DecisionIn(BaseModel):
    approve: bool
    note: str = Field("", max_length=500)


class ProductIn(BaseModel):
    sku: str = Field(pattern=r"^[A-Za-z]{2,10}-[A-Za-z0-9]+$", max_length=40)
    name: str = Field(min_length=1, max_length=120)
    description: str = ""
    price: float = Field(ge=0, allow_inf_nan=False)
    min_price: float = Field(ge=0, allow_inf_nan=False)
    max_discount_pct: float = 10
    stock: int = 0
    unit: str = "unit"
    category: str = "general"
    storage_requirements: str = ""
    perishable: bool = False
    min_order_qty: int = 1
    warranty: str | None = None
    active: bool = True


class PolicyIn(BaseModel):
    values: dict[str, float]


class EvalIn(BaseModel):
    tasks: list[int] | None = None


STAFF = ("rep", "admin")


@app.get("/api/health")
def health():
    c = get_ctx()
    n = len(c.registry.providers)
    body = {"status": "ok", "db": bool(c.db.one("SELECT 1 AS x")), "providers": sorted(c.registry.providers),
            "models": [m.key for m in c.registry.models],
            "mode": "simulated" if all(p.startswith("mock-") for p in c.registry.providers) else "live",
            "independent_verification": n >= 2, "arbitration": n >= 3, "demo": not c.settings.is_production}
    return body


@app.post("/api/auth/login")
def do_login(body: LoginIn):
    c = get_ctx()
    key = "login:" + body.email.strip().lower()
    if limiter.count(key, 300) >= c.settings.login_failures_per_5min:
        audit(c.db, None, "login", "throttled", detail_email=body.email.strip().lower())
        raise TooManyRequests("too many failed sign-ins; try again in a few minutes")
    try:
        token, u = login(c.db, body.email, body.password, c.settings.session_hours)
    except AuthenticationError:
        limiter.hit(key, c.settings.login_failures_per_5min, 300)
        audit(c.db, None, "login", "denied", detail_email=body.email.strip().lower())
        raise
    audit(c.db, None, "login", "ok", f"{u.role}:{u.id}")
    return {"token": token, "user": u.__dict__}


@app.post("/api/auth/logout")
def do_logout(authorization: str | None = Header(None)):
    logout(get_ctx().db, _bearer(authorization))
    return {"ok": True}


@app.get("/api/me")
def me(u: User = Depends(user_dep)):
    return u.__dict__


def _public_result(res: dict, role: str) -> dict:
    if role in STAFF:
        return res
    order = res.get("order")
    cols = ("id", "product", "quantity", "unit", "total", "status")
    return {"request_id": res["request_id"], "status": res["status"], "code": res["code"], "message": res["message"],
            "missing": res.get("missing"), "conflicts": res.get("conflicts"), "cancellable": res.get("cancellable"),
            "usage": res.get("usage"), "warnings": res.get("warnings"), "missing_key": res.get("missing_key"),
            "order": {k: order.get(k) for k in cols} if order else None,
            "orders": [{k: o.get(k) for k in cols} for o in res.get("orders", [])]}


@app.post("/api/conversations")
def new_conversation(u: User = Depends(user_dep)):
    return {"conversation_id": order_svc.create_conversation(get_ctx().db, u.id)}


@app.get("/api/conversations")
def list_conversations(u: User = Depends(user_dep)):
    db = get_ctx().db
    if u.role == "customer":
        return db.query("SELECT * FROM conversations WHERE customer_id=? ORDER BY id DESC", (u.id,))
    return db.query("SELECT * FROM conversations ORDER BY id DESC LIMIT 100")


@app.post("/api/chat")
async def chat(body: ChatIn, u: User = Depends(user_dep)):
    c = get_ctx()
    if not limiter.hit(f"chat:{u.id}", c.settings.chat_per_minute, 60):
        raise TooManyRequests("too many requests; please wait a minute")
    cid = body.conversation_id or order_svc.create_conversation(c.db, u.id)
    faults = body.faults if u.role == "admin" else None  # only admins may inject faults
    res = await process_message(c, u, cid, body.text, body.attachment, faults, body.model)
    return {"conversation_id": cid, "result": _public_result(res, u.role)}


def _public_event(ev: dict, role: str) -> dict | None:
    """What one live event may show. Customers see progress only; models, rules and findings are for staff."""
    if role in STAFF:
        return ev
    return {"type": "stage", "stage": ev["stage"], "status": ev["status"]} if ev["type"] == "stage" else None


@app.post("/api/chat/stream")
async def chat_stream(body: ChatIn, u: User = Depends(user_dep)):
    """Same pipeline as /api/chat, but every audit row is sent to the browser the moment it is written.
    Format: one JSON object per line (NDJSON). The last line is {"type": "result"} or {"type": "error"}."""
    c = get_ctx()
    if not limiter.hit(f"chat:{u.id}", c.settings.chat_per_minute, 60):
        raise TooManyRequests("too many requests; please wait a minute")
    cid = body.conversation_id or order_svc.create_conversation(c.db, u.id)
    faults = body.faults if u.role == "admin" else None
    queue: asyncio.Queue = asyncio.Queue()

    async def work() -> None:
        sink.set(queue.put_nowait)  # visible only inside this task and the tasks it starts
        try:
            res = await process_message(c, u, cid, body.text, body.attachment, faults, body.model)
            queue.put_nowait({"type": "result", "conversation_id": cid, "result": _public_result(res, u.role)})
        except DealDeskError as e:
            queue.put_nowait({"type": "error", "error": str(e)})
        except Exception:
            log.exception("streamed request failed")
            queue.put_nowait({"type": "error", "error": "internal error"})

    # A separate task: if the browser disconnects, the request still finishes instead of stopping half-way.
    task = asyncio.create_task(work())
    _running.add(task)
    task.add_done_callback(_running.discard)

    async def lines():
        while True:
            ev = await queue.get()
            last = ev["type"] in ("result", "error")
            out = ev if last else _public_event(ev, u.role)
            if out:
                yield json.dumps(out, default=str) + "\n"
            if last:
                return

    return StreamingResponse(lines(), media_type="application/x-ndjson", headers={"X-Accel-Buffering": "no"})


@app.get("/api/conversations/{cid}/export")
def export_conversation(cid: int, u: User = Depends(user_dep)):
    return _conversation_doc(cid, u)


@app.post("/api/conversations/{cid}/save")
def save_conversation(cid: int, u: User = Depends(user_dep)):
    out = _save_json("conversations", f"conversation-{cid}.json", _conversation_doc(cid, u))
    audit(get_ctx().db, None, "conversation_save", "ok", f"{u.role}:{u.id}", conversation_id=cid, path=out["path"])
    return out


def _conversation_doc(cid: int, u: User) -> dict:
    db = get_ctx().db
    conv = db.one("SELECT * FROM conversations WHERE id=?", (cid,))
    if not conv:
        raise NotFound("conversation not found")
    if u.role == "customer" and conv["customer_id"] != u.id:
        raise AuthorizationError("not your conversation")
    msgs = db.query("SELECT * FROM messages WHERE conversation_id=? ORDER BY id", (cid,))
    for m in msgs:
        m["payload"] = json.loads(m["payload"])
        if u.role == "customer":
            m["payload"] = _public_result(m["payload"], "customer") if m["role"] == "assistant" else {}
    return {"conversation": conv, "messages": msgs,
            "orders": db.query("SELECT * FROM orders WHERE conversation_id=?", (cid,))}


@app.get("/api/orders")
def orders(u: User = Depends(user_dep)):
    sql = ("SELECT o.*, p.sku, p.name AS product FROM orders o JOIN products p ON p.id=o.product_id"
           " {w} ORDER BY o.id DESC LIMIT 200")
    db = get_ctx().db
    return db.query(sql.format(w="WHERE o.customer_id=?"), (u.id,)) if u.role == "customer" else db.query(sql.format(w=""))


@app.get("/api/orders/{oid}/export")
def export_order(oid: int, u: User = Depends(user_dep)):
    db = get_ctx().db
    doc = order_svc.export_order(db, u, oid)
    audit(db, doc["order"]["request_id"], "order_export", "ok", f"{u.role}:{u.id}", order_id=oid)
    return JSONResponse(doc, headers={"Content-Disposition": f'attachment; filename="order-{oid}.json"'})


@app.post("/api/orders/{oid}/save")
def save_order(oid: int, u: User = Depends(user_dep)):
    db = get_ctx().db
    doc = order_svc.export_order(db, u, oid)
    out = _save_json("orders", f"order-{oid}.json", doc)
    audit(db, doc["order"]["request_id"], "order_save", "ok", f"{u.role}:{u.id}", order_id=oid, path=out["path"])
    return out


@app.post("/api/orders/{oid}/cancel")
def cancel(oid: int, u: User = Depends(user_dep)):
    c = get_ctx()
    return order_svc.cancel_order(c.db, u, oid)


@app.get("/api/approvals")
def approvals(u: User = Depends(user_dep)):
    require_role(u, *STAFF)
    rows = get_ctx().db.query("SELECT * FROM approvals ORDER BY (status='pending') DESC, id DESC LIMIT 100")
    for r in rows:
        r["payload"] = json.loads(r["payload"])
    return rows


@app.post("/api/approvals/{aid}/decision")
def decide(aid: int, body: DecisionIn, u: User = Depends(user_dep)):
    return order_svc.decide_approval(get_ctx().db, u, aid, body.approve, body.note)


@app.get("/api/products")
def products(u: User = Depends(user_dep)):
    rows = get_ctx().db.query("SELECT * FROM products ORDER BY sku")
    if u.role == "admin":
        return rows
    return [{k: r[k] for k in ("sku", "name", "description", "price", "stock", "unit", "category",
                                "storage_requirements", "min_order_qty")} for r in rows if r["active"]]


@app.put("/api/products")
def upsert_product(body: ProductIn, u: User = Depends(user_dep)):
    require_role(u, "admin")
    if (body.min_price > body.price or not 0 <= body.max_discount_pct <= 100 or body.stock < 0
            or body.min_order_qty < 1 or not body.unit.strip()):
        raise RuleViolation("invalid product limits")
    db = get_ctx().db
    db.execute("INSERT INTO products(sku,name,description,price,min_price,max_discount_pct,stock,unit,category,"
               "storage_requirements,perishable,min_order_qty,warranty,active)"
               " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(sku) DO UPDATE SET name=excluded.name,"
               " description=excluded.description, price=excluded.price, min_price=excluded.min_price,"
               " max_discount_pct=excluded.max_discount_pct, stock=excluded.stock, unit=excluded.unit,"
               " category=excluded.category, storage_requirements=excluded.storage_requirements,"
               " perishable=excluded.perishable, min_order_qty=excluded.min_order_qty,"
               " warranty=excluded.warranty, active=excluded.active", (body.sku.upper(), body.name, body.description,
               body.price, body.min_price, body.max_discount_pct, body.stock, body.unit.strip().lower(), body.category,
               body.storage_requirements, int(body.perishable), body.min_order_qty, body.warranty, int(body.active)))
    audit(db, None, "product_update", "ok", f"{u.role}:{u.id}", product=body.model_dump())
    return db.one("SELECT * FROM products WHERE sku=?", (body.sku.upper(),))


@app.get("/api/trace/{rid}")
def get_trace(rid: str, u: User = Depends(user_dep)):
    require_role(u, *STAFF)
    t = trace(get_ctx().db, rid)
    for r in t["audit"]:
        r["detail"] = json.loads(r["detail"])
        r["validation"] = json.loads(r["validation"]) if r["validation"] else None
    return t


@app.get("/api/audit")
def audit_list(limit: int = 100, u: User = Depends(user_dep)):
    require_role(u, *STAFF)
    rows = get_ctx().db.query("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (max(1, min(limit, 500)),))
    for r in rows:
        r["detail"] = json.loads(r["detail"])
    return rows


@app.get("/api/usage")
def usage(u: User = Depends(user_dep)):
    require_role(u, *STAFF)
    c = get_ctx()
    now = time.time()
    by_model = c.db.query("SELECT provider, model, COUNT(*) calls, SUM(tokens_in) tokens_in, SUM(tokens_out) tokens_out,"
                          " ROUND(SUM(cost_inr),6) cost_inr, SUM(cache_hit) cache_hits,"
                          " SUM(status NOT IN ('ok','cache_hit')) failures FROM ai_calls WHERE ts>=? GROUP BY provider, model",
                          (now - now % 86400,))
    pol = get_policy(c.db)
    spent = c.gateway.spent_today()
    return {"daily_budget_inr": pol["daily_budget_inr"], "spent_today_inr": round(spent, 6),
            "remaining_inr": round(pol["daily_budget_inr"] - spent, 6), "by_model": by_model}


@app.get("/api/policy")
def policy(u: User = Depends(user_dep)):
    require_role(u, *STAFF)
    return get_policy(get_ctx().db)


@app.put("/api/policy")
def update_policy(body: PolicyIn, u: User = Depends(user_dep)):
    require_role(u, "admin")
    db = get_ctx().db
    for k, v in body.values.items():
        if k not in DEFAULT_POLICY or not math.isfinite(v) or v < 0:
            raise RuleViolation(f"invalid policy value for {k}")
    before = get_policy(db)
    for k, v in body.values.items():
        set_policy(db, k, v)
    after = get_policy(db)
    audit(db, None, "policy_update", "ok", f"{u.role}:{u.id}",
          changes={k: [before[k], after[k]] for k in after if before[k] != after[k]})
    return get_policy(db)


@app.get("/api/database")
def database(u: User = Depends(user_dep)):
    """Where the data is stored and what is in it (read-only, staff only; password and session hashes are never sent)."""
    require_role(u, *STAFF)
    return inspect_database(get_ctx().db)


@app.get("/api/models/choices")
def model_choices(u: User = Depends(user_dep)):
    """What the model picker shows. Lists unconfigured models too, marked with the key they need; never a key value."""
    return model_catalog(get_ctx().registry)


@app.get("/api/models")
def models(u: User = Depends(user_dep)):
    require_role(u, *STAFF)
    return [m.__dict__ for m in get_ctx().registry.models]


@app.get("/api/prompts")
def prompt_registry(u: User = Depends(user_dep)):
    require_role(u, *STAFF)
    return {"versions": prompts.VERSIONS, "few_shot": [{"message": m["m"], "output": o} for m, o in prompts.FEWSHOT],
            "schemas": {"extraction": EXTRACTION_SCHEMA, "answer": ANSWER_SCHEMA},
            "system": {k: v.replace(prompts.SYSTEM_CANARY, "<canary>") for k, v in prompts.SYSTEM.items()}}


@app.post("/api/evals/run")
async def run_evals(body: EvalIn, u: User = Depends(user_dep)):
    require_role(u, "admin")
    c = get_ctx()
    if c.gateway.remaining_budget() <= 0:
        raise BudgetExceeded("the daily AI budget is exhausted")
    report = await run_all(body.tasks)
    record_run(c, u, report)
    return report


@app.get("/api/evals/last")
def last_eval(u: User = Depends(user_dep)):
    require_role(u, "admin")
    rep = last_report(get_ctx().db, "evaluation") or {"tasks": [], "summary": {"passed": 0, "total": 10}}
    return {**rep, "catalog": [{"id": n, "name": name} for n, name, _ in TASKS]}


@app.get("/api/evals/report.md")
def eval_report(u: User = Depends(user_dep)):
    """The evidence table for the final report (Section 6 of the brief), built from the stored run."""
    require_role(u, "admin")
    return PlainTextResponse(to_markdown(last_report(get_ctx().db, "evaluation")), media_type="text/markdown")


@app.post("/api/benchmark/run")
async def benchmark(u: User = Depends(user_dep)):
    require_role(u, "admin")
    c = get_ctx()
    current_user_id.set(u.id)
    report = await run_benchmark(c)
    save_report(c.db, "benchmark", f"{u.role}:{u.id}", report)
    return report


@app.get("/api/analytics")
def analytics_view(hours: int = 24, u: User = Depends(user_dep)):
    require_role(u, *STAFF)
    return analytics.build(get_ctx(), hours)


@app.get("/dashboard")
def dashboard():
    return FileResponse(STATIC / "dashboard.html")  # static shell; every number needs a staff session


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")
