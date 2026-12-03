"""Streamlit deployment entry point for RestaurantSupply AI.

Run locally with:
    streamlit run streamlit_app.py

The Streamlit app calls the same guarded pipeline as the FastAPI application;
it does not duplicate pricing, stock, approval, or order-placement rules.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import streamlit as st
import streamlit.components.v1 as components

from app import analytics
from app.ai.gateway import current_user_id
from app.config import DEFAULT_POLICY, model_catalog
from app.context import AppContext, build_context
from app.db import get_policy, last_report, save_report, set_policy
from app.evals.benchmark import run_benchmark
from app.evals.runner import record_run, run_all
from app.errors import AuthenticationError, DealDeskError
from app.pipeline import orders as order_svc
from app.pipeline.orchestrator import process_message
from app.pipeline.audit import audit, trace
from app.security import RateLimiter, User, login


SAMPLES = [
    ("Place a rice order", "Please place an order for 30 kg of RST-RICE10 and deliver it to 21 Lake Road, Mumbai."),
    ("Order cooking oil", "I need 20 litres of RST-OIL20 delivered to 12 MG Road, Pune."),
    ("Ask about chicken", "How should RST-CHI40 be stored, and is it currently available?"),
    ("Request a discount", "Please send 40 kg of RST-CHI40 to 9 Hill Road, Pune with a 5% discount."),
    ("See clarification", "I need some rice delivered tomorrow, but I forgot the quantity."),
]


def load_streamlit_secrets() -> None:
    """Make Streamlit Cloud secrets available to the existing env-based config."""
    for key in ("PROVIDER_MODE", "DB_PATH", "DEMO_PASSWORD", "ALLOW_FAULT_INJECTION",
                "APP_ENV", "GEMINI_API_KEY", "GEMINI_MODEL", "GROQ_API_KEY", "GROQ_MODEL", "GROQ_STRONG_MODEL",
                "MISTRAL_API_KEY", "MISTRAL_MODEL", "OLLAMA_BASE_URL", "OLLAMA_MODEL", "OLLAMA_MODELS", "OLLAMA_TIMEOUT_S", "USD_INR", "CACHE_TTL_HOURS",
                "CHAT_PER_MINUTE", "LLM_TIMEOUT_S"):
        if os.getenv(key):
            continue
        try:
            if key in st.secrets:
                os.environ[key] = str(st.secrets[key])
        except (FileNotFoundError, KeyError):
            # Local runs without .streamlit/secrets.toml are expected.
            pass


load_streamlit_secrets()
st.set_page_config(page_title="RestaurantSupply AI", page_icon="🍽️", layout="wide")


@st.cache_resource(show_spinner="Starting RestaurantSupply AI…")
def get_context() -> AppContext:
    return build_context()


@st.cache_resource
def get_limiter() -> RateLimiter:
    return RateLimiter()


def current_user() -> User | None:
    data = st.session_state.get("user")
    return User(**data) if data else None


def money(value: Any) -> str:
    return f"₹{float(value):,.2f}"


def run_pipeline(ctx: AppContext, user: User, text: str, attachment: str | None = None,
                 model: str | None = None) -> dict:
    if not st.session_state.get("conversation_id"):
        st.session_state.conversation_id = order_svc.create_conversation(ctx.db, user.id)
    return asyncio.run(process_message(ctx, user, st.session_state.conversation_id, text, attachment, model=model))


def show_result(result: dict, staff: bool = False) -> None:
    code = result.get("code")
    if code == "order_confirmed":
        st.success("✅ Order placed successfully")
    elif result.get("status") == "pending_approval":
        st.warning("🕒 Order request submitted for approval")
    elif result.get("status") in {"rejected", "failed"}:
        st.error(result.get("message", "The request could not be completed."))

    st.write(result.get("message", ""))
    for warning in result.get("warnings") or []:
        st.warning(warning)
    usage = result.get("usage")
    if usage:
        st.caption(f"AI cost +₹{usage['cost_inr']:.4f} · {usage['tokens_in'] + usage['tokens_out']:,} tokens · "
                   f"{usage['ai_calls']} AI calls · conversation total ₹{usage.get('conversation_cost_inr', 0):.4f}")
    for order in result.get("orders") or ([result["order"]] if result.get("order") else []):
        st.info(f"Purchase order #{order['id']} · {order['quantity']} {order.get('unit', 'unit')} · "
                f"{money(order['total'])} · {order['status']}")
    if result.get("missing"):
        st.warning("Still needed: " + ", ".join(result["missing"]))
    if result.get("conflicts"):
        st.warning("Please resolve: " + "; ".join(
            f"{c['field']}: {', '.join(c['values'])}" for c in result["conflicts"]))

    if staff:
        with st.expander("Workflow evidence"):
            for key in ("extraction", "verification", "rules", "model_selection", "usage"):
                if result.get(key) is not None:
                    st.json(result[key])


def login_view(ctx: AppContext) -> None:
    demo = not ctx.settings.is_production
    st.title("🍽️ RestaurantSupply AI")
    st.caption("Verified restaurant procurement: AI proposes, the backend decides.")
    with st.form("login"):
        email = st.text_input("Email", value="asha@dealdesk.demo" if demo else "")
        password = st.text_input("Password", value="demo123" if demo else "", type="password")
        submitted = st.form_submit_button("Sign in", type="primary")
    if submitted:
        key, limit = "login:" + email.strip().lower(), ctx.settings.login_failures_per_5min
        if get_limiter().count(key, 300) >= limit:
            st.error("Too many failed sign-ins; try again in a few minutes.")
            return
        try:
            _, user = login(ctx.db, email, password, ctx.settings.session_hours)
            audit(ctx.db, None, "login", "ok", f"{user.role}:{user.id}")
            st.session_state.user = user.__dict__
            st.session_state.messages = []
            st.session_state.conversation_id = None
            st.rerun()
        except AuthenticationError as exc:
            get_limiter().hit(key, limit, 300)
            audit(ctx.db, None, "login", "denied", detail_email=email.strip().lower())
            st.error(str(exc))
    if demo:
        st.caption("Demo accounts: asha@, ravi@, rep@, or admin@ + @dealdesk.demo · password: demo123")


def chat_tab(ctx: AppContext, user: User) -> None:
    st.subheader("Chat with procurement assistant")
    if not st.session_state.get("messages"):
        st.caption("Choose an example or describe the supply, quantity, delivery address, and optional discount.")

    cols = st.columns(2)
    for i, (label, text) in enumerate(SAMPLES):
        if cols[i % 2].button(label, key=f"sample_{i}", use_container_width=True):
            st.session_state.draft = text
            st.rerun()

    choices = model_catalog(ctx.registry)
    labels = {"auto": "Auto (recommended): chosen by complexity and cost, with fallback"}
    labels.update({c["key"]: f"{c['key']} · {c['model']}" + ("" if c["available"] else " (API key missing)") for c in choices})
    model = st.selectbox("AI model", list(labels), format_func=labels.get, key="model_choice")
    missing = next((c["missing_key"] for c in choices if c["key"] == model and not c["available"]), None)
    if missing:
        st.warning(f"API key missing: {model} needs {missing} on the server. Sending will fail with this error.")

    last = next((m["result"].get("usage") for m in reversed(st.session_state.get("messages", []))
                 if m["role"] == "assistant" and m["result"].get("usage")), None) or {}
    c1, c2, c3 = st.columns(3)
    c1.metric("AI cost, this conversation", f"₹{last.get('conversation_cost_inr', 0):.4f}",
              delta=f"+₹{last['cost_inr']:.4f} last prompt" if last else None, delta_color="off")
    c2.metric("Tokens, this conversation", f"{last.get('conversation_tokens', 0):,}")
    c3.metric("Your AI spend today", f"₹{last.get('user_today_inr', 0):.4f}",
              help=f"Daily budget ₹{last['user_budget_inr']:.2f}" if last else None)

    for message in st.session_state.get("messages", []):
        with st.chat_message(message["role"]):
            if message["role"] == "user":
                st.write(message["text"])
            else:
                show_result(message["result"], user.role in {"rep", "admin"})

    with st.form("request", clear_on_submit=True):
        text = st.text_area("Restaurant request", value=st.session_state.get("draft", ""),
                            placeholder="Example: Please send 30 kg of RST-RICE10 to 21 Lake Road, Mumbai.")
        attachment = st.text_area("Optional supplier document text", placeholder="Paste untrusted supplier text here…")
        upload = st.file_uploader("Or upload a text document (treated as untrusted data)", type=["txt", "md", "csv", "json"])
        submitted = st.form_submit_button("Send request", type="primary")
    if submitted and text.strip():
        if not get_limiter().hit(f"chat:{user.id}", ctx.settings.chat_per_minute, 60):
            st.error("Too many requests; please wait a minute.")
            return
        if upload is not None:
            attachment = upload.getvalue()[:400_000].decode("utf-8", errors="replace")
        st.session_state.draft = ""
        st.session_state.messages.append({"role": "user", "text": text.strip()})
        with st.spinner("Checking product, stock, policy, and verification…"):
            result = run_pipeline(ctx, user, text.strip(), attachment.strip() or None, None if model == "auto" else model)
        st.session_state.messages.append({"role": "assistant", "result": result})
        st.rerun()


def orders_tab(ctx: AppContext, user: User) -> None:
    st.subheader("Purchase orders")
    if user.role == "customer":
        rows = ctx.db.query("SELECT o.id, p.sku, p.name AS product, o.quantity, o.unit, o.total, "
                            "o.delivery_address, o.delivery_date, o.status FROM orders o JOIN products p ON p.id=o.product_id "
                            "WHERE o.customer_id=? ORDER BY o.id DESC", (user.id,))
    else:
        rows = ctx.db.query("SELECT o.id, p.sku, p.name AS product, o.quantity, o.unit, o.total, "
                            "o.delivery_address, o.delivery_date, o.status FROM orders o JOIN products p ON p.id=o.product_id "
                            "ORDER BY o.id DESC")
    st.dataframe(rows, use_container_width=True, hide_index=True)
    active = [r["id"] for r in rows if r["status"] in ("confirmed", "pending_approval")]
    if active:
        cid = st.selectbox("Cancel an active order (returns the stock)", active, format_func=lambda i: f"Order #{i}")
        if st.button(f"Cancel order #{cid}", type="primary"):
            try:
                order_svc.cancel_order(ctx.db, user, cid)
                st.toast(f"Order #{cid} cancelled.")  # a toast survives the rerun that refreshes the table
                st.rerun()
            except DealDeskError as e:
                st.error(str(e))
    confirmed = [r["id"] for r in rows if r["status"] == "confirmed"]
    if confirmed:
        oid = st.selectbox("Download a confirmed order as JSON", confirmed, format_func=lambda i: f"Order #{i}")
        doc = order_svc.export_order(ctx.db, user, oid)
        st.download_button("Download JSON", json.dumps(doc, indent=2, default=str), file_name=f"order-{oid}.json",
                           mime="application/json")


def catalog_tab(ctx: AppContext) -> None:
    st.subheader("Supply catalog")
    rows = ctx.db.query("SELECT sku, name, description, price, stock, unit, category, storage_requirements, min_order_qty "
                        "FROM products WHERE active=1 ORDER BY sku")
    st.dataframe(rows, use_container_width=True, hide_index=True)


def approvals_tab(ctx: AppContext, user: User) -> None:
    st.subheader("Human approval inbox")
    rows = ctx.db.query("SELECT a.*, o.quantity, o.unit, o.total, p.sku, p.name AS product "
                        "FROM approvals a LEFT JOIN orders o ON o.id=a.order_id "
                        "LEFT JOIN products p ON p.id=o.product_id ORDER BY (a.status='pending') DESC, a.id DESC")
    if not rows:
        st.info("No approval requests yet.")
    for row in rows:
        title = f"#{row['id']} · {row['product'] or row['kind']} · {row['status']}"
        with st.expander(title):
            st.write(row["reason"])
            if row["order_id"]:
                st.write(f"Order #{row['order_id']} · {row['quantity']} {row['unit']} · {money(row['total'])}")
            if row["status"] == "pending":
                note = st.text_input("Audit note", key=f"note_{row['id']}")
                left, right = st.columns(2)
                approve = left.button("Approve", key=f"approve_{row['id']}", type="primary")
                if approve or right.button("Reject", key=f"reject_{row['id']}"):
                    try:
                        order_svc.decide_approval(ctx.db, user, row["id"], approve, note)
                        st.rerun()
                    except DealDeskError as exc:
                        st.error(str(exc))


def operations_view(ctx: AppContext, user: User) -> None:
    """The same dashboard page FastAPI serves, fed from this process instead of over HTTP."""
    left, mid, right = st.columns([2, 1, 1], vertical_alignment="bottom")
    label = left.selectbox("Time range", ["Last 24 hours", "Last 7 days", "Last 30 days"])
    mid.button("Refresh", use_container_width=True)
    if user.role == "admin" and right.button("Run model comparison", use_container_width=True):
        async def bench() -> dict:
            current_user_id.set(user.id)
            return await run_benchmark(ctx)
        with st.spinner("Running labelled tasks on every model…"):
            save_report(ctx.db, "benchmark", f"{user.role}:{user.id}", asyncio.run(bench()))
    data = analytics.build(ctx, {"Last 24 hours": 24, "Last 7 days": 168, "Last 30 days": 720}[label])
    if data["mode"] == "simulated":
        st.info("Simulated data: offline mock models and prices.")
    payload = json.dumps(data, default=str).replace("<", "\\u003c")  # cannot close the script tag
    page = (Path(__file__).parent / "static" / "dashboard.html").read_text(encoding="utf-8")
    components.html(page.replace("<script>", f"<script>window.__DATA__={payload};</script><script>", 1),
                    height=1500, scrolling=True)


def audit_view(ctx: AppContext) -> None:
    st.subheader("Audit trail")
    rid = st.text_input("Request id (blank shows the latest events)").strip()
    if rid:
        t = trace(ctx.db, rid)
        st.dataframe(t["audit"], use_container_width=True, hide_index=True)
        st.dataframe(t["ai_calls"], use_container_width=True, hide_index=True)
    else:
        st.dataframe(ctx.db.query("SELECT request_id,datetime(ts,'unixepoch') AS utc,stage,status,actor,provider,detail "
                                  "FROM audit_log ORDER BY id DESC LIMIT 200"), use_container_width=True, hide_index=True)


def policy_view(ctx: AppContext, user: User) -> None:
    st.subheader("Business and AI budget policy")
    before = get_policy(ctx.db)
    with st.form("policy"):
        new = {k: st.number_input(k, min_value=0 if isinstance(d, int) else 0.0, value=before[k], disabled=user.role != "admin")
               for k, d in DEFAULT_POLICY.items()}
        saved = st.form_submit_button("Save policy", disabled=user.role != "admin")
    if saved and user.role == "admin":
        for k, v in new.items():
            set_policy(ctx.db, k, v)
        audit(ctx.db, None, "policy_update", "ok", f"{user.role}:{user.id}",
              changes={k: [before[k], v] for k, v in new.items() if before[k] != v})
        st.success("Saved")


def admin_tab(ctx: AppContext, user: User) -> None:
    st.subheader("Evaluation")
    st.caption("Runs the 10 mandatory pipeline checks in an isolated in-memory database.")
    if st.button("Run all evaluations", type="primary"):
        with st.spinner("Running evaluations…"):
            result = asyncio.run(run_all())
        record_run(ctx, user, result)
    result = last_report(ctx.db, "evaluation")
    if result:
        st.success(f"{result['summary']['passed']} / {result['summary']['total']} passed")
        st.download_button("Download evidence JSON", json.dumps(result, indent=2, default=str),
                           file_name="evaluation-evidence.json", mime="application/json")
        for task in result["tasks"]:
            st.write(("✅" if task["passed"] else "❌") + f" Task {task['id']}: {task['name']}")


def main() -> None:
    ctx = get_context()
    user = current_user()
    if not user:
        login_view(ctx)
        return

    with st.sidebar:
        st.title("RestaurantSupply AI")
        st.write(f"{user.name} · {user.role}")
        if st.button("Sign out", use_container_width=True):
            for key in ("user", "messages", "conversation_id", "draft"):
                st.session_state.pop(key, None)
            st.rerun()
        st.caption(f"Providers: {', '.join(sorted(ctx.registry.providers))}")

    staff = user.role in {"rep", "admin"}
    workspace = "Procurement"
    if staff:
        workspace = st.sidebar.radio("Workspace", ["Procurement", "AI Operations"])
    if workspace == "AI Operations":
        tabs = ["Dashboard", "Audit trail", "Policy"] + (["Evaluation"] if user.role == "admin" else [])
    else:
        tabs = ["Chat", "Orders", "Catalog"] + (["Approvals"] if staff else [])
    selected = st.radio("Navigate", tabs, horizontal=True, label_visibility="collapsed")
    if selected == "Chat":
        chat_tab(ctx, user)
    elif selected == "Orders":
        orders_tab(ctx, user)
    elif selected == "Catalog":
        catalog_tab(ctx)
    elif selected == "Approvals":
        approvals_tab(ctx, user)
    elif selected == "Evaluation":
        admin_tab(ctx, user)
    elif selected == "Dashboard":
        operations_view(ctx, user)
    elif selected == "Audit trail":
        audit_view(ctx)
    elif selected == "Policy":
        policy_view(ctx, user)


if __name__ == "__main__":
    main()
