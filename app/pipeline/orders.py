"""Order, approval and cancellation transactions: the only code that changes orders or stock.

Three guarantees:
  atomic       stock and order status change together in one transaction, or not at all
  no oversell  stock is reduced with "... WHERE stock >= ?", so two simultaneous orders cannot both succeed
  repeats      allowed: every order gets its own idempotency_key, so the same order can be placed again
"""
from __future__ import annotations

import json
import sqlite3
import time

from app.db import Database
from app.errors import AuthorizationError, DuplicateOrder, NotFound, RuleViolation
from app.pipeline import rules
from app.pipeline.audit import audit
from app.security import User, require_role


def create_conversation(db: Database, customer_id: int) -> int:
    return db.execute("INSERT INTO conversations(customer_id,created_at) VALUES(?,?)",
                      (customer_id, time.time())).lastrowid


def create_order(db: Database, *, conv_id: int, customer_id: int, product: dict, qty: int, unit: str,
                 unit_price: float, discount: float, total: float, address: str, date: str | None, status: str, key: str,
                 rid: str, review_reasons: list[str] | None = None, payload: dict | None = None) -> dict:
    now = time.time()
    try:
        with db.tx():
            if status == "confirmed":
                cur = db.execute("UPDATE products SET stock=stock-? WHERE id=? AND stock>=?",
                                 (qty, product["id"], qty))
                if cur.rowcount != 1:
                    raise RuleViolation("insufficient stock")
            oid = db.execute(
                "INSERT INTO orders(conversation_id,customer_id,product_id,quantity,unit,unit_price,discount_pct,total,"
                "delivery_address,delivery_date,status,idempotency_key,request_id,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (conv_id, customer_id, product["id"], qty, unit, unit_price, discount, total, address, date, status,
                 key, rid, now, now)).lastrowid
            if status == "pending_approval":
                db.execute("INSERT INTO approvals(kind,order_id,request_id,reason,payload,created_at) VALUES(?,?,?,?,?,?)",
                           ("order_review", oid, rid, "; ".join(review_reasons or ["review required"]),
                            json.dumps(payload or {}, default=str), now))
    except sqlite3.IntegrityError as e:
        if "idempotency_key" in str(e):
            raise DuplicateOrder("duplicate order") from e
        raise
    return db.one("SELECT * FROM orders WHERE id=?", (oid,))


EXPORT_FORMAT = "restaurantsupply.order/v1"


def export_order(db: Database, user: User, order_id: int) -> dict:
    """A confirmed purchase order as a self-contained JSON document, built only from database rows.

    Customers may export only their own orders and get the business fields. Staff also get the AI evidence that
    led to the order (validated extraction, verification, model selection, approval decision), so the file shows
    the whole path from free text to purchase order. Orders that are not confirmed cannot be exported: a pending,
    rejected or cancelled order is not a purchase order and must not be presented as one."""
    o = db.one("SELECT o.*, p.sku, p.name AS product_name, p.category, u.name AS customer_name, u.email AS customer_email"
               " FROM orders o JOIN products p ON p.id=o.product_id JOIN users u ON u.id=o.customer_id WHERE o.id=?",
               (order_id,))
    if not o:
        raise NotFound("order not found")
    if user.role == "customer" and o["customer_id"] != user.id:
        raise AuthorizationError("not your order")
    if o["status"] != "confirmed":
        raise RuleViolation(f"only confirmed orders can be downloaded; order #{order_id} is {o['status']}")
    iso = lambda ts: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)) if ts else None  # noqa: E731
    gross = round(o["quantity"] * o["unit_price"], 2)
    doc = {
        "format": EXPORT_FORMAT,
        "exported_at": iso(time.time()),
        "order": {"id": o["id"], "status": o["status"], "created_at": iso(o["created_at"]),
                  "confirmed_at": iso(o["updated_at"]), "request_id": o["request_id"]},
        "customer": {"id": o["customer_id"], "name": o["customer_name"], "email": o["customer_email"]},
        "item": {"sku": o["sku"], "name": o["product_name"], "category": o["category"],
                 "quantity": o["quantity"], "unit": o["unit"]},
        "pricing": {"currency": "INR", "unit_price": o["unit_price"], "gross": gross,
                    "discount_pct": o["discount_pct"], "discount_amount": round(gross - o["total"], 2),
                    "total": o["total"]},
        "delivery": {"address": o["delivery_address"], "date": o["delivery_date"]},
    }
    ap = db.one("SELECT status, decided_by, decision_note, decided_at, reason FROM approvals"
                " WHERE order_id=? ORDER BY id DESC LIMIT 1", (order_id,))
    doc["approval"] = ({"required": True, "reason": ap["reason"], "decision": ap["status"],
                        "decided_by": ap["decided_by"], "note": ap["decision_note"], "decided_at": iso(ap["decided_at"])}
                       if ap else {"required": False})
    if user.role != "customer":
        msg = db.one("SELECT payload FROM messages WHERE request_id=? AND role='assistant' ORDER BY id DESC LIMIT 1",
                     (o["request_id"],))
        res = json.loads(msg["payload"]) if msg else {}
        doc["ai_evidence"] = {k: res.get(k) for k in ("extraction", "verification", "model_selection", "rules", "usage")}
    return doc


def create_basket(db: Database, lines: list[dict]) -> list[dict]:
    """All lines or none: if the last line fails (e.g. stock), the earlier ones are rolled back too."""
    with db.tx():
        return [create_order(db, **line) for line in lines]


def cancel_order(db: Database, user: User, order_id: int) -> dict:
    """Cancel on explicit request, at any time while the order is still active (confirmed or pending approval).
    Customers: their own orders. Staff: any order. Confirmed orders give their stock back in the same transaction."""
    actor = f"{user.role}:{user.id}"
    try:
        with db.tx():
            order = db.one("SELECT * FROM orders WHERE id=?", (order_id,))
            if not order or (user.role == "customer" and order["customer_id"] != user.id):
                raise NotFound("order not found")  # same answer for someone else's order: do not reveal it exists
            if order["status"] not in ("confirmed", "pending_approval"):
                raise RuleViolation(f"this order is already {order['status']}")
            if order["status"] == "confirmed":  # pending orders never took stock, so there is nothing to give back
                db.execute("UPDATE products SET stock=stock+? WHERE id=?", (order["quantity"], order["product_id"]))
            db.execute("UPDATE approvals SET status='rejected', decided_by=?, decision_note='order cancelled', decided_at=?"
                       " WHERE order_id=? AND status='pending'", (user.id, time.time(), order_id))
            # the suffix frees the idempotency key, so the same order can be placed again later
            db.execute("UPDATE orders SET status='cancelled', idempotency_key=idempotency_key||'#cancelled#'||id,"
                       " updated_at=? WHERE id=?", (time.time(), order_id))
    except (NotFound, RuleViolation) as e:
        audit(db, None, "cancel_order", "denied", actor, order_id=order_id, reason=str(e))
        raise
    audit(db, order["request_id"], "cancel_order", "cancelled", actor, order_id=order_id)
    return db.one("SELECT * FROM orders WHERE id=?", (order_id,))


def create_review_ticket(db: Database, rid: str, reason: str, payload: dict) -> int:
    return db.execute("INSERT INTO approvals(kind,request_id,reason,payload,created_at) VALUES(?,?,?,?,?)",
                      ("ai_failure", rid, reason, json.dumps(payload, default=str), time.time())).lastrowid


def decide_approval(db: Database, user: User, approval_id: int, approve: bool, note: str = "") -> dict:
    actor, decision = f"{user.role}:{user.id}", "approved" if approve else "rejected"
    try:
        require_role(user, "rep", "admin")
        row = _decide(db, user, approval_id, approve, note)
    except (AuthorizationError, NotFound, RuleViolation) as e:  # refused decisions are evidence too
        ap = db.one("SELECT request_id FROM approvals WHERE id=?", (approval_id,))
        audit(db, ap["request_id"] if ap else None, "human_decision", "denied", actor, approval_id=approval_id,
              attempted=decision, reason=str(e))
        raise
    audit(db, row["request_id"], "human_decision", decision, actor, approval_id=approval_id, note=note)
    return row


def _decide(db: Database, user: User, approval_id: int, approve: bool, note: str) -> dict:
    with db.tx():
        ap = db.one("SELECT * FROM approvals WHERE id=?", (approval_id,))
        if not ap:
            raise NotFound("approval not found")
        if ap["status"] != "pending":
            raise RuleViolation("this item was already decided")
        if ap["kind"] == "order_review":
            order = db.one("SELECT * FROM orders WHERE id=?", (ap["order_id"],))
            if approve:
                product = db.one("SELECT * FROM products WHERE id=?", (order["product_id"],))
                blocks = rules.hard_blocks(product, order["quantity"], order["discount_pct"])
                if rules.canonical_unit(order.get("unit")) != rules.canonical_unit(product.get("unit")):
                    blocks.append(("unit_match", "the order unit no longer matches the catalog"))
                if order["quantity"] < int(product.get("min_order_qty") or 1):
                    blocks.append(("minimum_order", "the order is below the current minimum quantity"))
                if blocks:
                    raise RuleViolation("cannot approve: " + "; ".join(b[1] for b in blocks))
                cur = db.execute("UPDATE products SET stock=stock-? WHERE id=? AND stock>=?",
                                 (order["quantity"], order["product_id"], order["quantity"]))
                if cur.rowcount != 1:
                    raise RuleViolation("cannot approve: insufficient stock")
                db.execute("UPDATE orders SET status='confirmed', updated_at=? WHERE id=?", (time.time(), order["id"]))
            else:
                db.execute("UPDATE orders SET status='rejected', idempotency_key=idempotency_key||'#rejected#'||id,"
                           " updated_at=? WHERE id=?", (time.time(), order["id"]))
        db.execute("UPDATE approvals SET status=?, decided_by=?, decision_note=?, decided_at=? WHERE id=?",
                   ("approved" if approve else "rejected", user.id, note, time.time(), approval_id))
    return db.one("SELECT * FROM approvals WHERE id=?", (approval_id,))
