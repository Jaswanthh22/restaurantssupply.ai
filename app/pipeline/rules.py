"""Deterministic business rules: the part of the system that actually decides (Phase 9, evaluation task 10).

The AI only RECOMMENDS. Nothing here trusts a model for prices, stock, limits or permissions: every one of
those is read from the database. Each rule has a severity:

    block   -> the request is rejected, and no human or model can override it at this step
    review  -> the order is saved as 'pending_approval' and a supplier agent must decide
    warn    -> recorded and shown to staff, but the order still goes through (e.g. the two models disagreed)

Every rule is evaluated and recorded, including the ones that pass, so the audit log shows the full reasoning.
"""
from __future__ import annotations

import hashlib
import re
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from app.db import Database
from app.security import User
from app.textutil import canonical_unit  # re-exported: one definition of a unit for the whole project


def norm_addr(a: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (a or "").lower()).strip()


def idem_key(customer_id: int, sku: str, qty: int, discount: float, address: str) -> str:
    """<fingerprint>:<random suffix>. Repeat orders are allowed, so every order gets its own key; the fingerprint
    is kept so identical orders can still be grouped in reports."""
    raw = f"{customer_id}|{sku.upper()}|{qty}|{round(discount, 2)}|{norm_addr(address)}"
    return f"{hashlib.sha256(raw.encode()).hexdigest()[:32]}:{uuid.uuid4().hex}"


def parse_date(value: str | None) -> date | None:
    """Absolute dates only; 'Friday' or '5 Dec' stay free text for the supplier to confirm."""
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y", "%d-%m-%y"):
        try:
            return datetime.strptime((value or "").strip(), fmt).date()
        except ValueError:
            continue
    return None


def hard_blocks(product: dict | None, qty: int, discount: float) -> list[tuple[str, str]]:
    """Limits no human may override (also re-checked at approval time)."""
    if not product or not product["active"]:
        return [("product_exists", "That product is not available.")]
    out = []
    if qty > product["stock"]:
        out.append(("stock", f"Only {product['stock']} {product.get('unit') or 'unit'} of {product['name']} in stock."))
    if discount > product["max_discount_pct"]:
        out.append(("discount_cap", f"The maximum discount for this item is {product['max_discount_pct']:g}%."))
    if round(product["price"] * (1 - discount / 100), 2) < product["min_price"] - 1e-9:
        out.append(("price_floor", "That price is below what we can offer."))
    return out


@dataclass
class Decision:
    outcome: str                    # approve | review | reject
    results: list[dict]
    product: dict | None = None
    unit_price: float = 0.0
    total: float = 0.0
    idem_key: str = ""
    code: str = ""
    customer_message: str = ""


def basket_review(total: float, policy: dict) -> dict:
    """Checked on the whole basket: splitting a large order into several lines must not avoid approval."""
    return {"rule": "basket_value", "passed": total <= policy["high_value_inr"], "severity": "review",
            "detail": f"basket total {total:.2f} vs limit {policy['high_value_inr']:.2f}"}


def evaluate(db: Database, user: User, customer_id: int, prop: dict, policy: dict, flags: dict) -> Decision:
    results: list[dict] = []

    def add(rule, passed, severity, detail, msg=""):
        results.append({"rule": rule, "passed": bool(passed), "severity": severity, "detail": detail, "_msg": msg})

    sku, qty, disc = (prop["sku"] or "").upper(), int(prop["quantity"]), float(prop.get("discount_pct") or 0)
    ok = not (user.role == "customer" and customer_id != user.id)
    add("authorization", ok, "block", "customers may only order for themselves" if not ok
        else f"{user.role} may place this order for customer {customer_id}", "You can only place orders for your own account.")
    product = db.one("SELECT * FROM products WHERE sku=?", (sku,))
    exists = bool(product and product["active"])
    add("product_exists", exists, "block", f"{sku} is in the catalog" if exists else f"unknown or inactive product {sku}",
        "That product is not available.")
    if not exists:
        return _finish(results, None)
    requested_unit = canonical_unit(prop.get("unit"))
    catalog_unit = canonical_unit(product.get("unit"))
    add("unit_match", requested_unit == catalog_unit, "block",
        f"requested {requested_unit}, catalog unit {catalog_unit}",
        f"This product must be ordered in {catalog_unit}.")
    minimum = int(product.get("min_order_qty") or 1)
    add("minimum_order", qty >= minimum, "block",
        f"requested {qty}, minimum order {minimum}",
        f"The minimum order for this product is {minimum} {catalog_unit}.")
    add("quantity_range", 1 <= qty <= policy["max_qty_per_order"], "block",
        f"quantity {qty} (allowed 1-{policy['max_qty_per_order']})", f"Orders are limited to {policy['max_qty_per_order']} units.")
    add("stock", qty <= product["stock"], "block", f"requested {qty}, in stock {product['stock']}",
        f"Only {product['stock']} {product.get('unit') or 'unit'} of {product['name']} in stock.")
    add("discount_cap", disc <= product["max_discount_pct"], "block",
        f"requested {disc:g}% vs hard cap {product['max_discount_pct']:g}%",
        f"The maximum discount for this item is {product['max_discount_pct']:g}%.")
    unit = round(product["price"] * (1 - disc / 100), 2)
    add("price_floor", unit >= product["min_price"] - 1e-9, "block", f"unit price after discount {unit} vs floor {product['min_price']}",
        "That price is below what we can offer.")
    add("discount_auto_limit", disc <= policy["auto_discount_limit_pct"], "review",
        f"{disc:g}% vs auto-approve limit {policy['auto_discount_limit_pct']:g}%", "")
    total = round(unit * qty, 2)
    add("high_value", total <= policy["high_value_inr"], "review", f"total {total} vs limit {policy['high_value_inr']}", "")
    when, today = parse_date(prop.get("delivery_date")), datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
    add("delivery_date", when is None or when >= today, "block",
        f"{prop.get('delivery_date') or 'not stated'}" + ("" if when else " (no absolute date to check)"),
        "That delivery date is in the past.")
    key = idem_key(customer_id, sku, qty, disc, prop["delivery_address"])
    v = flags.get("verification", "unavailable")
    # A disagreement is a warning, not a stop: the arbiter's choice is used and every block rule above re-checks it
    # against the database. No second check at all (unavailable / same vendor) still needs a human.
    add("verification", v == "agree", "warn" if v == "disagree" else "review", f"second-model verification: {v}", "")
    ev = flags.get("evidence") or []  # what the AI extracted must be written in the customer's own words
    add("evidence", not ev, "review", "; ".join(ev) if ev else "extracted values appear in the message", "")
    add("injection", not flags.get("injection"), "review",
        "suspicious instructions found in input" if flags.get("injection") else "no injection indicators", "")
    return _finish(results, product, unit, total, key)


def _finish(results, product, unit=0.0, total=0.0, key="") -> Decision:
    blocks = [r for r in results if not r["passed"] and r["severity"] == "block"]
    reviews = [r for r in results if not r["passed"] and r["severity"] == "review"]
    outcome = "reject" if blocks else "review" if reviews else "approve"
    first = blocks[0] if blocks else None
    msg = first["_msg"] if first else ""
    clean = [{k: v for k, v in r.items() if k != "_msg"} for r in results]
    return Decision(outcome, clean, product, unit, total, key, first["rule"] if first else "", msg)
