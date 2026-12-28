from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import time
import uuid
import bcrypt
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
import jwt
from pydantic import BaseModel, Field
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from sqlalchemy import select, text
from sqlalchemy.orm import Session
import structlog

from src.ledger import (
    Account, Base, OutboxEvent, SessionLocal, engine,
    execute_atomic_transfer, seed_uk_data, settings
)

log = structlog.get_logger()
limiter = Limiter(key_func=get_remote_address)
security = HTTPBearer(auto_error=False)

# Local demo accounts with salted bcrypt password hashes.
DEMO_USERS = {
    "merchant@thamesretail.co.uk": {
        "hash": bcrypt.hashpw(b"PassSauce1123!", bcrypt.gensalt()),
        "role": "MERCHANT",
    },
    "ops@gateway.co.uk": {
        "hash": bcrypt.hashpw(b"AdminShow123!", bcrypt.gensalt()),
        "role": "OPS_ADMIN",
    },
}


@asynccontextmanager
async def lifespan(_: FastAPI):
    # Creates tables if Alembic has not run yet and seeds the two sample UK merchants.
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        seed_uk_data(db)
    log.info("server_started", health_endpoint="http://localhost:8000/health")
    yield


app = FastAPI(title="UK Merchant Settlement Ledger", version="1.0.0", lifespan=lifespan)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@app.middleware("http")
async def security_and_logging_middleware(request: Request, call_next):
    # Attaches a request ID, adds browser security headers, and logs latency in JSON.
    req_id = str(uuid.uuid4())
    start = time.perf_counter()
    response: Response = await call_next(request)
    duration_ms = round((time.perf_counter() - start) * 1000, 2)

    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Request-ID"] = req_id

    log.info(
        "http_request",
        request_id=req_id,
        method=request.method,
        path=request.url.path,
        status=response.status_code,
        duration_ms=duration_ms,
    )
    return response


def require_user(creds: HTTPAuthorizationCredentials = Depends(security)) -> dict:
    # Verifies the Bearer JWT token on protected routes.
    if not creds:
        raise HTTPException(status_code=401, detail="Missing Bearer token")
    try:
        return jwt.decode(creds.credentials, settings.jwt_secret, algorithms=["HS256"])
    except jwt.PyJWTError:
        raise HTTPException(status_code=401, detail="Invalid or expired token")


def require_admin(user: dict = Depends(require_user)) -> dict:
    # Restricts admin endpoints to OPS_ADMIN users.
    if user.get("role") != "OPS_ADMIN":
        raise HTTPException(status_code=403, detail="OPS_ADMIN role required")
    return user


@app.get("/health")
def health_check(db: Session = Depends(get_db)):
    # Readiness check verifying live database connectivity.
    db.execute(text("SELECT 1"))
    return {"status": "healthy", "database": "connected", "timestamp": datetime.now(timezone.utc).isoformat()}


# Version 1 API routes
v1 = APIRouter(prefix="/api/v1", tags=["v1"])


class LoginRequest(BaseModel):
    email: str
    password: str


class TransferRequest(BaseModel):
    from_account_id: str = Field(..., min_length=3, max_length=36)
    to_account_id: str = Field(..., min_length=3, max_length=36)
    amount: Decimal = Field(..., gt=Decimal("0.00"), max_digits=12, decimal_places=2)
    reference: str = Field(..., min_length=2, max_length=64)


@v1.post("/auth/login")
@limiter.limit(f"{settings.rate_limit_per_min}/minute")
def login(request: Request, body: LoginRequest):
    # Checks credentials and returns a 1-hour signed JWT.
    record = DEMO_USERS.get(body.email)
    if not record or not bcrypt.checkpw(body.password.encode(), record["hash"]):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    token = jwt.encode(
        {
            "sub": body.email,
            "role": record["role"],
            "exp": datetime.now(timezone.utc) + timedelta(hours=1),
        },
        settings.jwt_secret,
        algorithm="HS256",
    )
    return {"access_token": token, "token_type": "bearer", "role": record["role"]}


@v1.get("/accounts")
@limiter.limit(f"{settings.rate_limit_per_min}/minute")
def list_accounts(request: Request, user: dict = Depends(require_user), db: Session = Depends(get_db)):
    # Masks account numbers so full bank details are not returned in JSON responses.
    rows = db.scalars(select(Account)).all()
    return [
        {
            "id": a.id,
            "merchant_name": a.merchant_name,
            "sort_code": a.sort_code,
            "account_number_masked": f"****{a.account_number[-4:]}",
            "currency": a.currency,
            "balance": f"{a.balance:.2f}",
            "is_frozen": a.is_frozen,
        }
        for a in rows
    ]


@v1.post("/transfers", status_code=201)
@limiter.limit(f"{settings.rate_limit_per_min}/minute")
def create_transfer(
    request: Request,
    body: TransferRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=8, max_length=64),
    user: dict = Depends(require_user),
    db: Session = Depends(get_db),
):
    # Executes an atomic GBP transfer and maps business errors to HTTP status codes.
    try:
        return execute_atomic_transfer(
            db=db,
            idempotency_key=idempotency_key,
            from_account_id=body.from_account_id,
            to_account_id=body.to_account_id,
            amount=body.amount,
            reference=body.reference,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@v1.post("/admin/accounts/{account_id}/unfreeze")
def unfreeze_account(account_id: str, admin: dict = Depends(require_admin), db: Session = Depends(get_db)):
    # Admin-only route to unfreeze a merchant account.
    with db.begin():
        acct = db.get(Account, account_id)
        if not acct:
            raise HTTPException(status_code=404, detail="Account not found")
        acct.is_frozen = False
    return {"account_id": account_id, "is_frozen": False}


@v1.get("/admin/outbox")
def view_outbox(admin: dict = Depends(require_admin), db: Session = Depends(get_db)):
    # Admin-only route to inspect queued settlement webhook events.
    events = db.scalars(select(OutboxEvent)).all()
    return [{"id": e.id, "topic": e.topic, "status": e.status, "payload": e.payload_json} for e in events]


# Version 2 preview route showing how newer response formats can be added without breaking v1.
v2 = APIRouter(prefix="/api/v2", tags=["v2"])


@v2.get("/accounts")
def list_accounts_v2(response: Response, user: dict = Depends(require_user), db: Session = Depends(get_db)):
    response.headers["X-API-Version"] = "2.0"
    rows = db.scalars(select(Account)).all()
    return {
        "api_version": "2.0",
        "data": [{"account_id": a.id, "amount": {"value": f"{a.balance:.2f}", "currency": a.currency}} for a in rows],
    }


app.include_router(v1)
app.include_router(v2)


@app.get("/", response_class=HTMLResponse)
def portal_ui():
    # Single-page web console with responsive CSS grid and labelled form controls.
    return """<!DOCTYPE html>
<html lang="en-GB">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>UK Merchant Settlement Ledger</title>
  <style>
    :root { --bg: #0f172a; --card: #1e293b; --text: #f8fafc; --accent: #38bdf8; --border: #334155; }
    * { box-sizing: border-box; }
    body { margin: 0; font-family: system-ui, sans-serif; background: var(--bg); color: var(--text); padding: 1rem; }
    main { max-width: 900px; margin: 0 auto; display: grid; grid-template-columns: 1fr 1fr; gap: 1rem; }
    @media (max-width: 768px) { main { grid-template-columns: 1fr; } }
    section { background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 1.25rem; }
    label { display: block; margin-top: 0.75rem; font-weight: 600; }
    input, button { width: 100%; min-height: 44px; margin-top: 0.35rem; padding: 0.6rem; border-radius: 6px; font-size: 1rem; }
    input { background: #0f172a; color: var(--text); border: 1px solid var(--border); }
    button { background: var(--accent); color: #0f172a; font-weight: 700; border: none; cursor: pointer; margin-top: 1rem; }
    button:focus, input:focus { outline: 3px solid #facc15; outline-offset: 2px; }
    #status-banner { grid-column: 1 / -1; padding: 0.75rem; border-radius: 6px; background: #1e293b; border: 1px solid var(--accent); }
  </style>
</head>
<body>
  <header style="max-width:900px;margin:0 auto 1rem auto;">
    <h1>UK Merchant Settlement Ledger</h1>
  </header>
  <main>
    <div id="status-banner" role="status" aria-live="polite">Ready. Sign in with demo merchant credentials.</div>
    <section aria-labelledby="login-heading">
      <h2 id="login-heading">1. Merchant Sign-In</h2>
      <label for="email">Work Email</label>
      <input id="email" type="email" value="merchant@thamesretail.co.uk" />
      <label for="password">Password</label>
      <input id="password" type="password" value="PassSauce1123!" />
      <button type="button" onclick="signIn()">Sign In</button>
    </section>
    <section aria-labelledby="transfer-heading">
      <h2 id="transfer-heading">2. GBP Transfer</h2>
      <label for="from-acct">Source Account ID</label>
      <input id="from-acct" type="text" value="merch_london_01" />
      <label for="to-acct">Destination Account ID</label>
      <input id="to-acct" type="text" value="merch_london_02" />
      <label for="amount">Amount (GBP)</label>
      <input id="amount" type="number" step="0.01" value="100.00" />
      <button type="button" onclick="sendTransfer()">Submit Transfer</button>
    </section>
  </main>
  <script>
    let token = "";
    const banner = document.getElementById("status-banner");
    async function signIn() {
      const res = await fetch("/api/v1/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          email: document.getElementById("email").value,
          password: document.getElementById("password").value
        })
      });
      const data = await res.json();
      if (res.ok) {
        token = data.access_token;
        banner.textContent = "Signed in as " + data.role;
      } else {
        banner.textContent = "Error: " + data.detail;
      }
    }
    async function sendTransfer() {
      const res = await fetch("/api/v1/transfers", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "Authorization": "Bearer " + token,
          "Idempotency-Key": "ui-" + Date.now()
        },
        body: JSON.stringify({
          from_account_id: document.getElementById("from-acct").value,
          to_account_id: document.getElementById("to-acct").value,
          amount: document.getElementById("amount").value,
          reference: "INV-UI-TEST"
        })
      });
      const data = await res.json();
      banner.textContent = res.ok
        ? "Settled Transfer: " + data.transfer_id
        : "Blocked (" + res.status + "): " + data.detail;
    }
  </script>
</body>
</html>"""

