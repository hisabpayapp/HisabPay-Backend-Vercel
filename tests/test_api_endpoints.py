import pytest
from fastapi.testclient import TestClient
from main import app

@pytest.fixture
def client():
    return TestClient(app)

def test_root_and_health(client):
    res = client.get("/")
    assert res.status_code == 200
    assert res.json()["app"] == "HisabPay Backend API"

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "healthy"

def test_full_user_and_ledger_workflow(client):
    # 1. Register
    reg_payload = {
        "name": "Arjun Kumar",
        "email": "arjun@example.com",
        "phone": "+919876500000",
        "password": "securepassword123"
    }
    reg_res = client.post("/api/auth/register", json=reg_payload)
    assert reg_res.status_code == 200
    token = reg_res.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    # 2. Verify /me
    me_res = client.get("/api/auth/me", headers=headers)
    assert me_res.status_code == 200
    assert me_res.json()["name"] == "Arjun Kumar"

    # 3. Create a Friend
    c_res = client.post("/api/contacts", json={
        "name": "Vikas Gupta",
        "phone": "+919876543211",
        "upi_id": "vikas@okhdfcbank"
    }, headers=headers)
    assert c_res.status_code == 201
    contact_id = c_res.json()["id"]

    # 4. Create a Loan Transaction (User lends Vikas 3,000)
    t1_res = client.post("/api/transactions", json={
        "contact_id": contact_id,
        "amount": 3000.0,
        "direction": "outgoing",
        "classification": "loan",
        "payment_method": "Google Pay",
        "transaction_date": "2024-05-01T10:00:00Z",
        "description": "Lent for rent deposit"
    }, headers=headers)
    assert t1_res.status_code == 201

    # 5. Check Ledger Summary
    summary_res = client.get("/api/ledger/summary", headers=headers)
    assert summary_res.status_code == 200
    s_data = summary_res.json()
    assert s_data["total_sent"] == 3000.0
    assert s_data["total_receivable"] == 3000.0
    assert s_data["total_payable"] == 0.0

    # 6. Vikas pays back 1,000 (Repayment)
    t2_res = client.post("/api/transactions", json={
        "contact_id": contact_id,
        "amount": 1000.0,
        "direction": "incoming",
        "classification": "repayment",
        "payment_method": "PhonePe",
        "transaction_date": "2024-05-05T10:00:00Z",
        "description": "Part payment"
    }, headers=headers)
    assert t2_res.status_code == 201

    # 7. Check individual contact ledger
    c_ledger = client.get(f"/api/contacts/{contact_id}", headers=headers)
    assert c_ledger.status_code == 200
    cl_data = c_ledger.json()
    assert cl_data["outstanding_receivable"] == 2000.0
    assert cl_data["net_balance"] == 2000.0
    assert cl_data["contact"]["status"] == "pending"

    # 8. Query HisabPay AI Assistant
    ai_res = client.post("/api/ai/query", json={"query": "Who owes me the most?"}, headers=headers)
    assert ai_res.status_code == 200
    assert "Vikas Gupta" in ai_res.json()["answer"]
    assert "2,000" in ai_res.json()["answer"]

    # 9. Create a Reminder
    rem_res = client.post("/api/reminders", json={
        "contact_id": contact_id,
        "amount": 2000.0,
        "notes": "Rent remainder"
    }, headers=headers)
    assert rem_res.status_code == 201
    assert "wa.me" in rem_res.json()["whatsapp_url"]

    # 10. Check Reports
    rep_res = client.get("/api/reports/friends", headers=headers)
    assert rep_res.status_code == 200
    assert len(rep_res.json()) >= 1
    assert rep_res.json()[0]["net_balance"] == 2000.0

    # 11. Update Contact Details
    update_res = client.put(f"/api/contacts/{contact_id}", json={
        "name": "Vikas G.",
        "notes": "College friend and roommate",
        "aliases": ["Viku", "Vikas Gupta"]
    }, headers=headers)
    assert update_res.status_code == 200
    assert update_res.json()["name"] == "Vikas G."
    assert "Viku" in update_res.json()["aliases"]

    # 12. Delete Contact (Remove Friend from Khata)
    del_res = client.delete(f"/api/contacts/{contact_id}", headers=headers)
    assert del_res.status_code == 204

    # Verify contact is gone
    get_del = client.get(f"/api/contacts/{contact_id}", headers=headers)
    assert get_del.status_code == 404
