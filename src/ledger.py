from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import uuid
from sqlalchemy import (
    Boolean, CheckConstraint, Column, DateTime, ForeignKey,
    Numeric, String, Text, create_engine, func, select
)
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Defaults to local SQLite; override DATABASE_URL in .env for PostgreSQL.
    database_url: str = "sqlite:///./merchant.db"
    jwt_secret: str = "dev-secret-key-change-in-production-32b"
    rate_limit_per_min: int = 30

    class Config:
        env_file = ".env"


settings = Settings()
connect_args = {"check_same_thread": False} if settings.database_url.startswith("sqlite") else {}
engine = create_engine(settings.database_url, connect_args=connect_args, future=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class Account(Base):
    # Merchant bank account storing GBP balances in exact Numeric(12, 2).
    __tablename__ = "accounts"
    id = Column(String(36), primary_key=True)
    merchant_name = Column(String(120), nullable=False)
    sort_code = Column(String(8), nullable=False)
    account_number = Column(String(8), nullable=False)
    currency = Column(String(3), nullable=False, default="GBP")
    balance = Column(Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    is_frozen = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

    # Blocks any query from pushing an account balance below zero.
    __table_args__ = (
        CheckConstraint("balance >= 0", name="ck_non_negative_balance"),
    )


class LedgerEntry(Base):
    # Append-only double-entry journal: every transfer writes paired DEBIT and CREDIT rows.
    __tablename__ = "ledger_entries"
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    transfer_id = Column(String(36), nullable=False, index=True)
    account_id = Column(String(36), ForeignKey("accounts.id"), nullable=False, index=True)
    entry_type = Column(String(6), nullable=False)
    amount = Column(Numeric(12, 2), nullable=False)
    metadata_json = Column(Text, nullable=False, default="{}")
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class IdempotencyRecord(Base):
    # Saves request SHA-256 hashes and receipts so duplicate retries return the cached result.
    __tablename__ = "idempotency_records"
    idempotency_key = Column(String(64), primary_key=True)
    request_hash = Column(String(64), nullable=False)
    response_json = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class OutboxEvent(Base):
    # Stores outbound webhook events in the same DB transaction as the transfer.
    __tablename__ = "outbox_events"
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    topic = Column(String(64), nullable=False)
    payload_json = Column(Text, nullable=False)
    status = Column(String(16), nullable=False, default="PENDING")
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


def seed_uk_data(db: Session) -> None:
    # Inserts two sample UK merchant accounts on first boot if the table is empty.
    with db.begin():
        existing = db.scalar(select(func.count()).select_from(Account))
        if existing and existing > 0:
            return
        db.add_all([
            Account(
                id="merch_london_01",
                merchant_name="Thames Valley Retail Ltd",
                sort_code="20-00-00",
                account_number="12345678",
                currency="GBP",
                balance=Decimal("10000.00"),
                is_frozen=False,
            ),
            Account(
                id="merch_london_02",
                merchant_name="Camden Artisan Coffee Ltd",
                sort_code="20-00-00",
                account_number="87654321",
                currency="GBP",
                balance=Decimal("2500.00"),
                is_frozen=True,  # Frozen by default to test transaction rollbacks
            ),
        ])


def execute_atomic_transfer(
    db: Session,
    idempotency_key: str,
    from_account_id: str,
    to_account_id: str,
    amount: Decimal,
    reference: str,
) -> dict:
    # Prevent transferring funds to the same account.
    if from_account_id == to_account_id:
        raise ValueError("SAME_ACCOUNT_TRANSFER_NOT_ALLOWED")

    # Hash the payload so we can reject retries that reuse a key with changed fields.
    payload_dict = {
        "from": from_account_id,
        "to": to_account_id,
        "amount": f"{amount:.2f}",
        "reference": reference,
    }
    req_hash = hashlib.sha256(json.dumps(payload_dict, sort_keys=True).encode()).hexdigest()

    # Run all balance updates, ledger inserts, and outbox writes in one transaction.
    with db.begin():
        # 1. Return cached response on exact replay, or raise 409 if payload changed.
        cached = db.get(IdempotencyRecord, idempotency_key)
        if cached:
            if cached.request_hash != req_hash:
                raise PermissionError("IDEMPOTENCY_PAYLOAD_CONFLICT")
            return json.loads(cached.response_json)

        # 2. Lock both account rows to prevent concurrent overdrafts.
        src = db.scalar(select(Account).where(Account.id == from_account_id).with_for_update())
        dst = db.scalar(select(Account).where(Account.id == to_account_id).with_for_update())

        if not src or not dst:
            raise ValueError("ACCOUNT_NOT_FOUND")
        if src.is_frozen or dst.is_frozen:
            raise ValueError("ACCOUNT_FROZEN_ROLLBACK")
        if Decimal(str(src.balance)) < amount:
            raise ValueError("INSUFFICIENT_FUNDS")

        # 3. Update balances and append paired DEBIT / CREDIT rows.
        transfer_id = str(uuid.uuid4())
        src.balance = (Decimal(str(src.balance)) - amount).quantize(Decimal("0.01"))
        dst.balance = (Decimal(str(dst.balance)) + amount).quantize(Decimal("0.01"))

        meta = json.dumps({"rail": "UK_FASTER_PAYMENTS", "reference": reference})
        db.add_all([
            LedgerEntry(transfer_id=transfer_id, account_id=src.id, entry_type="DEBIT", amount=amount, metadata_json=meta),
            LedgerEntry(transfer_id=transfer_id, account_id=dst.id, entry_type="CREDIT", amount=amount, metadata_json=meta),
        ])

        # 4. Record the webhook event and idempotency receipt before committing.
        response_payload = {
            "transfer_id": transfer_id,
            "status": "SETTLED",
            "currency": "GBP",
            "amount": f"{amount:.2f}",
            "from_account": src.id,
            "to_account": dst.id,
            "outbox_status": "PENDING_DELIVERY",
        }
        db.add(OutboxEvent(topic="payment.settled", payload_json=json.dumps(response_payload)))
        db.add(IdempotencyRecord(
            idempotency_key=idempotency_key,
            request_hash=req_hash,
            response_json=json.dumps(response_payload),
        ))

    return response_payload
