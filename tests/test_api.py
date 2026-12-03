"""HTTP-level tests. Needs fastapi and httpx (installed by `pip install -r requirements.txt`)."""
import os
import tempfile

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
os.environ.setdefault("PROVIDER_MODE", "mock")
os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "t.db"))

from fastapi.testclient import TestClient  # noqa: E402

from app.api import app  # noqa: E402

client = TestClient(app)


def token(email):
    r = client.post("/api/auth/login", json={"email": email, "password": "demo123"})
    assert r.status_code == 200
    return {"Authorization": "Bearer " + r.json()["token"]}


def test_health_and_auth_required():
    assert client.get("/api/health").json()["status"] == "ok"
    assert client.get("/api/orders").status_code == 401
    assert client.post("/api/auth/login", json={"email": "x@y.z", "password": "bad"}).status_code == 401


def test_customer_flow_and_hidden_internals():
    h = token("asha@dealdesk.demo")
    r = client.post("/api/chat", headers=h, json={"text": "Please send 3 kg of RST-RICE10 to 21 Lake Road Mumbai."})
    res = r.json()["result"]
    assert res["status"] == "completed" and "rules" not in res and "extraction" not in res
    assert res["usage"]["cost_inr"] >= 0 and "conversation_cost_inr" in res["usage"]  # cost is shown to the customer
    assert client.get("/api/audit", headers=h).status_code == 403
    assert client.put("/api/policy", headers=h, json={"values": {"daily_budget_inr": 1e9}}).status_code == 403
    cid = r.json()["conversation_id"]
    assert len(client.get(f"/api/conversations/{cid}/export", headers=h).json()["messages"]) == 2


def test_customer_cannot_inject_faults_but_admin_can():
    msg = "Please send 4 kg of RST-RICE10 to 3 Elm Road Pune."
    c = client.post("/api/chat", headers=token("ravi@dealdesk.demo"), json={"text": msg, "faults": [{"mode": "outage", "times": 99}]})
    assert c.json()["result"]["status"] == "completed"
    a = client.post("/api/chat", headers=token("admin@dealdesk.demo"),
                    json={"text": "Please send 5 kg of RST-RICE10 to 4 Elm Road Pune.", "faults": [{"mode": "outage", "times": 99}]})
    assert a.json()["result"]["code"] == "providers_unavailable"


def test_staff_sees_trace_and_admin_runs_evals():
    h = token("admin@dealdesk.demo")
    res = client.post("/api/chat", headers=h, json={"text": "What is the price of RST-CHI40?"}).json()["result"]
    assert res["status"] == "completed" and "model_selection" in res
    assert client.get(f"/api/trace/{res['request_id']}", headers=h).json()["audit"]
    ev = client.post("/api/evals/run", headers=h, json={"tasks": [1, 2]}).json()
    assert ev["summary"]["passed"] == 2


def test_dashboard_access_and_evaluation_is_persisted():
    page = client.get("/dashboard")
    assert page.status_code == 200 and "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert client.get("/api/analytics").status_code == 401
    assert client.get("/api/analytics", headers=token("asha@dealdesk.demo")).status_code == 403
    assert client.get("/api/analytics", headers=token("rep@dealdesk.demo")).json()["hours"] == 24
    h = token("admin@dealdesk.demo")
    client.post("/api/evals/run", headers=h, json={"tasks": [1]})
    last = client.get("/api/evals/last", headers=h).json()
    assert last["summary"]["passed"] == last["summary"]["total"] >= 1 and len(last["catalog"]) == 10
    assert client.get("/api/analytics", headers=h).json()["evaluation"]["summary"] == last["summary"]
    assert "Incomplete Input" in client.get("/api/evals/report.md", headers=h).text
    assert client.post("/api/benchmark/run", headers=token("rep@dealdesk.demo")).status_code == 403
    assert len(client.post("/api/benchmark/run", headers=h).json()["models"]) == 3


def test_policy_changes_are_validated_and_audited():
    h = token("admin@dealdesk.demo")
    assert client.put("/api/policy", headers=h, json={"values": {"daily_budget_inr": -1}}).status_code == 409
    assert client.put("/api/policy", headers=h, json={"values": {"max_qty_per_order": 900}}).status_code == 200
    ev = next(r for r in client.get("/api/audit", headers=h).json() if r["stage"] == "policy_update")
    assert ev["detail"]["changes"] == {"max_qty_per_order": [1000, 900]}


def test_login_throttling_and_logout():
    for _ in range(8):
        assert client.post("/api/auth/login", json={"email": "ghost@x.y", "password": "bad"}).status_code == 401
    assert client.post("/api/auth/login", json={"email": "ghost@x.y", "password": "bad"}).status_code == 429
    h = token("ravi@dealdesk.demo")
    client.post("/api/auth/logout", headers=h)
    assert client.get("/api/me", headers=h).status_code == 401


def test_confirmed_order_downloads_as_json():
    h = token("asha@dealdesk.demo")
    order = client.post("/api/chat", headers=h, json={"text": "Please send 2 kg of RST-RICE10 to 8 Export Lane Pune."}
                        ).json()["result"]["order"]
    assert order["status"] == "confirmed"
    r = client.get(f"/api/orders/{order['id']}/export", headers=h)
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/json")
    assert f'filename="order-{order["id"]}.json"' in r.headers["content-disposition"]
    doc = r.json()
    assert doc["format"] == "restaurantsupply.order/v1" and doc["order"]["status"] == "confirmed"
    assert doc["item"] == {**doc["item"], "sku": "RST-RICE10", "quantity": 2, "unit": "kg"}
    assert doc["pricing"]["total"] == order["total"] and doc["delivery"]["address"] == "8 Export Lane Pune"
    assert "ai_evidence" not in doc  # customers get the business document, not the internals
    staff = client.get(f"/api/orders/{order['id']}/export", headers=token("rep@dealdesk.demo")).json()
    assert staff["ai_evidence"]["extraction"]["quantity"] == 2
    assert staff["ai_evidence"]["verification"]["status"] == "agree"
    # another restaurant cannot download it
    assert client.get(f"/api/orders/{order['id']}/export", headers=token("ravi@dealdesk.demo")).status_code == 403
    assert client.get("/api/orders/999999/export", headers=h).status_code == 404


def test_unconfirmed_order_cannot_be_downloaded():
    h = token("asha@dealdesk.demo")
    order = client.post("/api/chat", headers=h, json={"text": "Please send 2 kg of RST-RICE10 to 9 Export Lane Pune."}
                        ).json()["result"]["order"]
    assert client.post(f"/api/orders/{order['id']}/cancel", headers=h).status_code == 200
    r = client.get(f"/api/orders/{order['id']}/export", headers=h)
    assert r.status_code == 409 and "only confirmed orders" in r.text


def test_user_can_choose_a_model_and_sees_missing_key_errors():
    h = token("ravi@dealdesk.demo")
    choices = client.get("/api/models/choices", headers=h).json()
    usable = [c["key"] for c in choices if c["available"]]
    missing = [c for c in choices if not c["available"]]
    assert usable and missing and all(c["missing_key"].endswith(("_API_KEY", "_BASE_URL")) for c in missing)
    assert not any("sk-" in str(c) for c in choices)  # never a key value, only the variable name
    # a configured model: used as chosen, with no fallback
    r = client.post("/api/chat", headers=h, json={"text": "Please send 3 kg of RST-RICE10 to 61 Pick Road Pune.",
                                                  "model": usable[0]}).json()["result"]
    assert r["status"] == "completed"
    # a model without its key: clear error, nothing ordered, nothing charged
    r = client.post("/api/chat", headers=h, json={"text": "Please send 3 kg of RST-RICE10 to 62 Pick Road Pune.",
                                                  "model": missing[0]["key"]}).json()["result"]
    assert r["code"] == "api_key_missing" and missing[0]["missing_key"] in r["message"]
    assert r["missing_key"] == missing[0]["missing_key"] and r["usage"]["ai_calls"] == 0


def test_cost_grows_with_each_prompt_in_a_conversation():
    import uuid
    h, tag = token("asha@dealdesk.demo"), uuid.uuid4().hex[:6]  # unique text, so neither prompt is a free cache hit
    a = client.post("/api/chat", headers=h, json={"text": f"Do you have basmati rice? (ref {tag})"}).json()
    b = client.post("/api/chat", headers=h, json={"text": f"What is the price of RST-CHI40? (ref {tag})",
                                                  "conversation_id": a["conversation_id"]}).json()
    ua, ub = a["result"]["usage"], b["result"]["usage"]
    assert ua["cost_inr"] > 0 and ub["cost_inr"] > 0
    assert ub["conversation_cost_inr"] > ua["conversation_cost_inr"]
    assert abs(ub["conversation_cost_inr"] - ua["conversation_cost_inr"] - ub["cost_inr"]) < 1e-6
    assert ub["user_today_inr"] >= ub["conversation_cost_inr"] and ub["user_budget_inr"] > 0


def test_database_page_shows_where_data_lives_without_secrets():
    h = token("asha@dealdesk.demo")
    client.post("/api/chat", headers=h, json={"text": "Please send 2 kg of RST-RICE10 to 70 Ledger Road Pune."})
    assert client.get("/api/database", headers=h).status_code == 403  # staff only
    d = client.get("/api/database", headers=token("admin@dealdesk.demo")).json()
    assert d["engine"].startswith("SQLite") and d["path"].endswith(".db")
    t = {x["name"]: x for x in d["tables"]}
    assert {"orders", "ai_calls", "audit_log", "messages", "products"} <= set(t)
    assert t["orders"]["rows"] >= 1 and t["orders"]["latest"][0]["delivery_address"]
    assert "password_hash" not in t["users"]["columns"] and t["users"]["hidden_columns"] == ["password_hash"]
    assert t["sessions"]["latest"] == [] and t["sessions"]["hidden_columns"] == ["token_hash"]  # names only, no values


def test_save_writes_json_files_into_the_project(monkeypatch, tmp_path):
    import json as _json
    from app import api as api_mod
    monkeypatch.setattr(api_mod, "SAVE_DIR", tmp_path / "saved")
    h = token("asha@dealdesk.demo")
    r = client.post("/api/chat", headers=h, json={"text": "Please send 2 kg of RST-RICE10 to 10 Save Lane Pune."}).json()
    oid, cid = r["result"]["order"]["id"], r["conversation_id"]
    s = client.post(f"/api/orders/{oid}/save", headers=h)
    assert s.status_code == 200 and s.json()["path"] == f"saved/orders/order-{oid}.json"
    doc = _json.loads((tmp_path / "saved" / "orders" / f"order-{oid}.json").read_text())
    assert doc["item"]["sku"] == "RST-RICE10" and doc["delivery"]["address"] == "10 Save Lane Pune"
    c = client.post(f"/api/conversations/{cid}/save", headers=h)
    assert c.status_code == 200 and len(_json.loads((tmp_path / "saved" / "conversations" / f"conversation-{cid}.json").read_text())["messages"]) == 2
    # the same permission checks as download: another restaurant cannot save it
    assert client.post(f"/api/orders/{oid}/save", headers=token("ravi@dealdesk.demo")).status_code == 403
    assert client.post(f"/api/conversations/{cid}/save", headers=token("ravi@dealdesk.demo")).status_code == 403
