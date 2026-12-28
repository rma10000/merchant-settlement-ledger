# Merchant Settlement Ledger

[![Run Ledger](https://github.com/rma10000/merchant-settlement-ledger/actions/workflows/run_ledger.yml/badge.svg)](https://github.com/rma10000/merchant-settlement-ledger/actions/workflows/run_ledger.yml)

UK merchant payout and double-entry ledger API built with Python, FastAPI, PostgreSQL/SQLite, and Alembic to handle merchant sign-in, IP rate limits, atomic GBP transfers, schema migrations, backups, and mobile-accessible web checks 

## Why I Built This

* Moving money between merchant accounts breaks quickly if basic backend rules are missing: unauthenticated endpoints expose balances, missing rate limits invite automated floods, and single column updates risk losing funds during crashes
* Hard Python and SQL rules come first: transfers run inside one database transaction with row locking (FOR UPDATE), writing paired DEBIT and CREDIT rows (NUMERIC(12, 2)) and verifying Idempotency Key hashes (HTTP 409 on altered retries)
* Security and operational guardrails: enforces bcrypt and JWT login (HTTP 401), admin role checks (HTTP 403), slowapi rate limits (HTTP 429), browser security headers, and automated pip audit and bandit CI scans
* Migrations, backups, and accessible UI: uses Alembic for versioned table changes, includes hot backup and rollback runbooks, and serves a single port web console tested on 375x812 mobile viewports with axe core

## Before and After

How database transactions, idempotency keys, and frozen-account checks prevent double charges and bad transfers

### Before 

* A network retry sends the same payout twice, a transfer lands in a frozen account, or a database table change breaks the server with no backup or rollback path

### After 
* (Clean GBP Transfer): Sending £150.00 from merch_london_01 (£10,000.00) debits the sender, credits the receiver, writes two ledger rows, and queues a payment.settled event in outbox_events in one atomic step
* (Frozen Account Rollback): Sending £250.00 to frozen account merch_london_02 fails (HTTP 400) and rolls back immediately, leaving merch_london_01 untouched at £10,000.00
* (Duplicate & Tamper Checks): Re-sending the same Idempotency-Key returns the cached receipt (HTTP 201), while changing the GBP amount with the same key triggers HTTP 409 Conflict

## System Design
![System Design](docs/settlementledgersystemdesign.svg)

## How It Works

Incoming requests move through a four-step Python, FastAPI, and SQL pipeline before any GBP balance updates

1. Login & Rate Limits (src/program.py): Users sign in at POST /api/v1/auth/login for a JWT token; slowapi caps requests per IP (429), and structlog writes JSON request logs with request IDs and latency.
2. Versioned Routes (/api/v1 & /api/v2): Live endpoints sit under /api/v1 alongside a /api/v2/accounts preview route; CI exports openapi.snapshot.json and runs alembic check to catch unmigrated table edits.
3. Transfers & Outbox (src/ledger.py): Transfers lock both account rows, check balances and freeze flags, insert paired DEBIT/CREDIT entries, and save a PENDING webhook event in outbox_events.
4. Backups & Tests (runbooks/, tests/): backup_restore.sh creates and verifies database snapshots, while pytest, Playwright, pip-audit, bandit, and Locust/k6 run automated checks.


## First Time Setup and Launch

Both the offline pytest suite and the local FastAPI server execute completely locally with zero external API keys required (£0 runtime cost).

### Mac and Linux 

``` bash 
git clone https://github.com/rma10000/merchant-settlement-ledger && cd merchant-settlement-ledger
python3 -m venv .venv && source .venv/bin/activate
python -m pip install --upgrade pip && pip install --upgrade -r requirements.txt && playwright install chromium
alembic upgrade head && pytest tests/program_test.py -v && pip-audit && bandit -r src/
uvicorn src.program:app --port 8000
```


### Windows Powershell 5.1

``` powershell
git clone https://github.com/rma10000/merchant-settlement-ledger; cd merchant-settlement-ledger
python -m venv .venv; .\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip; pip install --upgrade -r requirements.txt; playwright install chromium
alembic upgrade head; pytest tests/program_test.py -v; pip-audit; bandit -r src/
uvicorn src.program:app --port 8000
```


### Docker Option 
```
docker compose -f merchantdocker.yml up --build 
```
(open http://localhost:8000, health check at /health, API docs at /docs)

## Rerunning later
You only need to install packages, Chromium, and the initial migration once—next time, turn on your virtual environment and start the server


###  Mac and Linux:
```bash
 source .venv/bin/activate && uvicorn src.program:app --port 8000
```

### Windows PowerShell (5.1 & 7+):
```powershell
 .\.venv\Scripts\Activate.ps1; uvicorn src.program:app --port 8000
```

### Running Load Tests Later (Locust Default & k6 Backup):
```
locust -f tests/load_test.py --headless -u 20 -r 5 -t 10s --host http://localhost:8000
k6 run tests/load_test.js
```

## Engineering Trade-Offs

Key choices made to keep local setup free and simple while staying ready for multi-worker PostgreSQL deployment

* SQLite first, PostgreSQL when needed: Runs on a local SQLite file out of the box so anyone cloning the repo can test it at £0 cost with zero setup, while merchantdocker.yml switches to PostgreSQL 16 for real row locking under heavy traffic.
* In-memory rate limits over Redis: Stores request counts in Python memory so you don't need a Redis container just to run the app locally, though multiple live servers would need Redis to share those counts.
* Local JWT login over external auth: Uses bcrypt passwords and HS256 tokens so sign-in works offline with no third-party accounts, trading off central key rotation for a simple local setup.
* Single-port hosting (src/program.py): FastAPI serves the web page and the /api/v1 + /api/v2 routes on :8000, skipping Node build steps and CORS rules.


## Room for Improvements

The next steps to scale this ledger across multiple workers and tighten API version checks

* Safer API changes (/api/v1 to /api/v2): Add Deprecation and Sunset headers to /api/v1 when moving callers to /api/v2, and run oasdiff in CI against openapi.snapshot.json to block breaking changes before merge.
* Multi-server setup: Move rate-limit counters to Redis so limits work across multiple workers, and switch JWT signing to RS256 keys.
* Off-site UK backups: Run runbooks/backup_restore.sh every night and send encrypted pg_dump copies to UK (eu-west-2 London) storage.
* Separate webhook sender: Settled transfers save payment.settled rows into outbox_events inside the same database transaction so nothing gets lost on a crash, while HTTP retries and LEFT JOIN checks live in payment-webhook-reconciler.


## Project Structure

```text

merchant-settlement-ledger/
├── .github/
│   ├── PULL_REQUEST_TEMPLATE.md       # PR Code review & rollback checklist
│   └── workflows/
│      └──    run_ledger.yml           # Runs Alembic check, OpenAPI export, pip-audit, bandit & pytest
├── docs 
 ├── settlementledgersystemdesign.svg  # System Diagram
 ├── settlementtestresults.png         # Test run Screenshot
├── alembic/                           # Schema migrations (upgrade head / downgrade -1)
      ├──   env.py                     # Alembic migration runner
	  ├──   versions/
         ── schema_ledger.py          # Initial schema (accounts, ledger_entries, idempotency, outbox)
├── src/
│   ├── program.py                     # FastAPI /api/v1 & /api/v2 routers, JWT auth, rate limit & Web UI
│   └── ledger.py                      # SQLAlchemy models, UK merchant seed data, double-entry & outbox logic
├── runbooks/
│   ├── backup_restore.sh              # PostgreSQL / SQLite hot backup & integrity verification
│   └── rollback.sh                    # Reverts the last Alembic migration
├── tests/
│   ├── program_test.py                # Auth, RBAC, transaction rollback, idempotency, mobile & accessibility tests
│   ├── load_test.py                   # Locust load test (default)
│   └── load_test.js                   # k6 performance test (backup)
├── merchantdock.dockefile             # FastAPI Container Build File
├── alembic.ini                        # Alembic settings
├── merchantdocker.yml                 # PostgreSQL 16 + FastAPI local stack
├── requirements.txt                   # Python Dependencies
└── README.md                          # Project Overview
```

## Expected Outcome 

Running `alembic upgrade head && pytest tests/program_test.py -v` sets up the ledger database, loads the two sample UK merchant accounts (`merch_london_01` and `merch_london_02`), and passes all 6 checks.


## Test Results 

![Test Results](docs/settlementtestresults.png)
