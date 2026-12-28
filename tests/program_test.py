from decimal import Decimal
import subprocess
import time
import pytest
import sys
import urllib.request
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright
from axe_playwright_python.sync_playwright import Axe
from src.ledger import Account, IdempotencyRecord, LedgerEntry, OutboxEvent, SessionLocal
from src.program import app

@pytest.fixture(scope="module")
def client():
    # Resets demo accounts and clears old test rows so repeated pytest runs pass cleanly.
    with TestClient(app) as c:
        with SessionLocal() as db:
            with db.begin():
                db.query(LedgerEntry).delete()
                db.query(IdempotencyRecord).delete()
                db.query(OutboxEvent).delete()
                a1 = db.get(Account, "merch_london_01")
                a2 = db.get(Account, "merch_london_02")
                if a1:
                    a1.balance = Decimal("10000.00")
                    a1.is_frozen = False
                if a2:
                    a2.balance = Decimal("2500.00")
                    a2.is_frozen = True
        yield c


def get_token(client: TestClient, email: str, password: str) -> str:
    res = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert res.status_code == 200
    return res.json()["access_token"]


def test_unauthenticated_blocked_401(client: TestClient):
    # Requests without a Bearer token must be rejected with 401.
    res = client.get("/api/v1/accounts")
    assert res.status_code == 401


def test_jwt_login_and_rbac_403(client: TestClient):
    # Regular merchant tokens must get 403 Forbidden on admin routes.
    merchant_token = get_token(client, "merchant@thamesretail.co.uk", "PassSauce1123!")
    res = client.post(
        "/api/v1/admin/accounts/merch_london_02/unfreeze",
        headers={"Authorization": f"Bearer {merchant_token}"},
    )
    assert res.status_code == 403


def test_transaction_rollback_on_frozen_acct(client: TestClient):
    # Transfers into frozen account merch_london_02 must fail and leave sender balance unchanged.
    merchant_token = get_token(client, "merchant@thamesretail.co.uk", "PassSauce1123!")
    res = client.post(
        "/api/v1/transfers",
        headers={"Authorization": f"Bearer {merchant_token}", "Idempotency-Key": "idem-frozen-001"},
        json={
            "from_account_id": "merch_london_01",
            "to_account_id": "merch_london_02",
            "amount": "250.00",
            "reference": "INV-ROLLBACK",
        },
    )
    assert res.status_code == 400
    assert "ACCOUNT_FROZEN_ROLLBACK" in res.json()["detail"]

    accts = client.get("/api/v1/accounts", headers={"Authorization": f"Bearer {merchant_token}"}).json()
    src = next(a for a in accts if a["id"] == "merch_london_01")
    assert src["balance"] == "10000.00"


def test_idempotency_and_outbox_event_created(client: TestClient):
    admin_token = get_token(client, "ops@gateway.co.uk", "AdminShow123!")
    merchant_token = get_token(client, "merchant@thamesretail.co.uk", "PassSauce1123!")

    # Admin unfreezes destination account before testing a valid transfer.
    client.post("/api/v1/admin/accounts/merch_london_02/unfreeze", headers={"Authorization": f"Bearer {admin_token}"})

    payload = {
        "from_account_id": "merch_london_01",
        "to_account_id": "merch_london_02",
        "amount": "150.00",
        "reference": "INV-SETTLE-01",
    }
    r1 = client.post("/api/v1/transfers", headers={"Authorization": f"Bearer {merchant_token}", "Idempotency-Key": "idem-ok-001"}, json=payload)
    r2 = client.post("/api/v1/transfers", headers={"Authorization": f"Bearer {merchant_token}", "Idempotency-Key": "idem-ok-001"}, json=payload)
    assert r1.status_code == 201
    assert r1.json() == r2.json()

    # Reusing the same Idempotency-Key with a modified amount must return 409 Conflict.
    tampered = {**payload, "amount": "999.00"}
    r3 = client.post("/api/v1/transfers", headers={"Authorization": f"Bearer {merchant_token}", "Idempotency-Key": "idem-ok-001"}, json=tampered)
    assert r3.status_code == 409

    # Confirm the settlement webhook event was recorded in outbox_events.
    outbox = client.get("/api/v1/admin/outbox", headers={"Authorization": f"Bearer {admin_token}"}).json()
    assert len(outbox) >= 1
    assert outbox[0]["topic"] == "payment.settled"


def test_rate_limiting_triggers_429(client: TestClient):
    # Exceeding 30 requests/minute from one IP must trigger HTTP 429.
    statuses = [
        client.post("/api/v1/auth/login", json={"email": "probe@test.co.uk", "password": "wrong"}).status_code
        for _ in range(32)
    ]
    assert 429 in statuses


def test_accessibility_and_mobile_375px():
    # Boots the server on port 8009 and polls /health until ready before opening Playwright.
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "src.program:app", "--host", "127.0.0.1", "--port", "8009"]
    )
    try:
        ready = False
        for _ in range(40):
            try:
                urllib.request.urlopen("http://localhost:8009/health", timeout=0.5)
                ready = True
                break
            except Exception:
                time.sleep(0.25)
        assert ready, "Server on port 8009 did not start within 10 seconds"

        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 375, "height": 812})
            page.goto("http://localhost:8009/")
            overflow = page.evaluate("document.documentElement.scrollWidth > window.innerWidth")
            assert overflow is False
            results = Axe().run(page)
            assert len(results.response["violations"]) == 0, results.response["violations"]
            browser.close()
    finally:
        proc.terminate()
        proc.wait(timeout=5)
