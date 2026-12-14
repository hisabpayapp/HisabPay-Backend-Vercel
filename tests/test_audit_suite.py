import io
import zipfile
from datetime import datetime, timezone
from fastapi.testclient import TestClient
from main import app

client = TestClient(app)


def _auth_headers(email: str, name: str = "Audit User", phone: str = "+919876543210"):
    res = client.post(
        "/api/auth/register",
        json={"name": name, "email": email, "phone": phone, "password": "secret123"},
    )
    assert res.status_code in (200, 400)
    if res.status_code == 400:
        res = client.post("/api/auth/login", json={"email": email, "password": "secret123"})
        assert res.status_code == 200
    token = res.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def test_health_and_unauthenticated_access():
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] in ("healthy", "unhealthy")

    unauth = client.get("/api/contacts")
    assert unauth.status_code == 401


def test_register_profile_and_cross_user_isolation():
    h1 = _auth_headers("audit_user_a@example.com", "User A")
    h2 = _auth_headers("audit_user_b@example.com", "User B")

    # Edit profile
    prof = client.put("/api/auth/profile", json={"name": "User A Updated", "phone": "+919999988888"}, headers=h1)
    assert prof.status_code == 200
    assert prof.json()["name"] == "User A Updated"

    # User A creates a contact
    c_res = client.post("/api/contacts", json={"name": "Rohan", "phone": "9876500001"}, headers=h1)
    assert c_res.status_code == 201
    cid = c_res.json()["id"]

    # User B must not see or access User A's contact
    assert client.get(f"/api/contacts/{cid}", headers=h2).status_code == 404


def test_ledger_calculations_and_repayment():
    h = _auth_headers("audit_ledger@example.com", "Ledger Tester")
    cid = client.post("/api/contacts", json={"name": "Amit"}, headers=h).json()["id"]
    now = datetime.now(timezone.utc).isoformat()

    # Loan 1000 outgoing -> receivable 1000
    r1 = client.post(
        "/api/transactions",
        json={
            "contact_id": cid,
            "amount": 1000,
            "direction": "outgoing",
            "classification": "loan",
            "payment_method": "Google Pay",
            "transaction_date": now,
        },
        headers=h,
    )
    assert r1.status_code == 201

    # Partial repayment 400 incoming -> receivable 600
    r2 = client.post(
        "/api/transactions",
        json={
            "contact_id": cid,
            "amount": 400,
            "direction": "incoming",
            "classification": "repayment",
            "payment_method": "PhonePe",
            "transaction_date": now,
        },
        headers=h,
    )
    assert r2.status_code == 201

    # Gift 500 outgoing -> must NOT change debt balance
    r3 = client.post(
        "/api/transactions",
        json={
            "contact_id": cid,
            "amount": 500,
            "direction": "outgoing",
            "classification": "gift",
            "payment_method": "Cash",
            "transaction_date": now,
        },
        headers=h,
    )
    assert r3.status_code == 201

    ledger = client.get(f"/api/contacts/{cid}", headers=h).json()
    assert ledger["outstanding_receivable"] == 600.0
    assert ledger["net_balance"] == 600.0


def test_group_expense_cumulative_settlements():
    h = _auth_headers("audit_groups@example.com", "Group Tester")
    c1 = client.post("/api/contacts", json={"name": "Alice"}, headers=h).json()["id"]
    c2 = client.post("/api/contacts", json={"name": "Bob"}, headers=h).json()["id"]

    grp = client.post("/api/groups", json={"name": "Goa Trip", "member_ids": [c1, c2]}, headers=h).json()
    gid = grp["id"]

    # Expense 1: Alice pays 1000
    e1 = client.post(
        f"/api/groups/{gid}/expenses",
        json={"title": "Dinner", "amount": 1000, "paid_by_contact_id": c1, "split_type": "equal"},
        headers=h,
    )
    assert e1.status_code == 200
    assert e1.json()["settlements"][0]["amount"] == 500.0

    # Expense 2: Bob pays 400 -> net should be Bob owes Alice 300 (500 - 200)
    e2 = client.post(
        f"/api/groups/{gid}/expenses",
        json={"title": "Cab", "amount": 400, "paid_by_contact_id": c2, "split_type": "equal"},
        headers=h,
    )
    assert e2.status_code == 200
    assert e2.json()["settlements"][0]["amount"] == 300.0


def test_budgets_subscriptions_emis_ai_and_backup():
    h = _auth_headers("audit_phase123@example.com", "Feature Tester")

    # Budget
    b = client.post("/api/budgets", json={"category": "Food & Dining", "monthly_limit": 5000}, headers=h)
    assert b.status_code == 200
    assert b.json()["monthly_limit"] == 5000.0

    # Subscription
    s = client.post("/api/subscriptions", json={"name": "Netflix", "amount": 649, "billing_cycle": "monthly"}, headers=h)
    assert s.status_code == 200

    # EMI
    e = client.post(
        "/api/emis",
        json={
            "title": "Laptop EMI",
            "lender_or_person": "HDFC",
            "principal_amount": 60000,
            "emi_amount": 5000,
            "total_installments": 12,
        },
        headers=h,
    )
    assert e.status_code == 200

    # AI Predictions
    pred = client.get("/api/ai/predictions", headers=h)
    assert pred.status_code == 200
    assert pred.json()["recurring_commitments_total"] >= 5649.0

    # Backup & Restore
    backup = client.get("/api/auth/backup", headers=h)
    assert backup.status_code == 200
    restore = client.post("/api/auth/restore", json=backup.json(), headers=h)
    assert restore.status_code == 200


def _build_minimal_xlsx_bytes() -> bytes:
    buf = io.BytesIO()
    shared_strings = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="4" uniqueCount="4">
  <si><t>Date</t></si>
  <si><t>Narration</t></si>
  <si><t>Debit</t></si>
  <si><t>UPI Netflix</t></si>
</sst>"""
    sheet1 = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <sheetData>
    <row r="1">
      <c r="A1" t="s"><v>0</v></c>
      <c r="B1" t="s"><v>1</v></c>
      <c r="C1" t="s"><v>2</v></c>
    </row>
    <row r="2">
      <c r="A2" t="inlineStr"><is><t>2026-12-01</t></is></c>
      <c r="B2" t="s"><v>3</v></c>
      <c r="C2"><v>649</v></c>
    </row>
  </sheetData>
</worksheet>"""
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/sharedStrings.xml", shared_strings)
        zf.writestr("xl/worksheets/sheet1.xml", sheet1)
    return buf.getvalue()


def test_unified_modules_reconcile_health_timeline_sources_ai_xlsx():
    h = _auth_headers("audit_unified12@example.com", "Unified Tester")
    cid = client.post("/api/contacts", json={"name": "Netflix"}, headers=h).json()["id"]
    now = datetime.now(timezone.utc).isoformat()

    # 1. Create matching cross-source transactions -> Reconciliation
    t1 = client.post(
        "/api/transactions",
        json={
            "contact_id": cid,
            "amount": 649,
            "direction": "outgoing",
            "classification": "transfer",
            "payment_method": "Google Pay",
            "reference_id": "UTR123456789012",
            "transaction_date": now,
            "description": "Netflix Plan",
            "source": "manual",
            "status": "confirmed",
        },
        headers=h,
    ).json()
    t2 = client.post(
        "/api/transactions",
        json={
            "contact_id": cid,
            "amount": 649,
            "direction": "outgoing",
            "classification": "transfer",
            "payment_method": "Google Pay",
            "reference_id": "UTR123456789012",
            "transaction_date": now,
            "description": "Netflix Plan UPI",
            "source": "notification",
            "status": "pending_review",
        },
        headers=h,
    ).json()

    cands = client.get("/api/transactions/reconcile/candidates", headers=h)
    assert cands.status_code == 200
    assert any(c["confidence"] >= 0.9 for c in cands.json())

    merge = client.post(
        "/api/transactions/reconcile/merge",
        json={
            "primary_transaction_id": t1["id"],
            "duplicate_transaction_id": t2["id"],
            "action": "mark_duplicate",
        },
        headers=h,
    )
    assert merge.status_code == 200
    assert merge.json()["status"] == "reconciled"

    # 2. Multi-bank & UPI summary
    src = client.get("/api/sources/summary", headers=h)
    assert src.status_code == 200
    assert src.json()["total_tracked_outflow"] >= 649.0

    # 3. Financial health score
    health = client.get("/api/ledger/health", headers=h)
    assert health.status_code == 200
    assert 0 <= health.json()["overall_score"] <= 100
    assert len(health.json()["components"]) == 5

    # 4. Unified timeline
    timeline = client.get("/api/ledger/timeline", headers=h)
    assert timeline.status_code == 200
    assert len(timeline.json()) >= 1

    # 5. Smart subscription auto-detection
    detected = client.get("/api/subscriptions/detect", headers=h)
    assert detected.status_code == 200
    assert any("netflix" in d["merchant"].lower() for d in detected.json())

    # 6. AI assistant actionable draft
    ai_res = client.post("/api/ai/query", json={"query": "Create food budget 5000"}, headers=h)
    assert ai_res.status_code == 200
    assert ai_res.json()["proposed_action"]["action_type"] == "create_budget"

    # 7. XLSX Excel statement import preview
    xlsx_bytes = _build_minimal_xlsx_bytes()
    imp = client.post(
        "/api/import/preview",
        files={
            "file": (
                "statement.xlsx",
                xlsx_bytes,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
        headers=h,
    )
    assert imp.status_code == 200
    assert imp.json()["valid_transactions"] >= 1
