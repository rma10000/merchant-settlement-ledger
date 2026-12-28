"""initial ledger schema

Revision ID: 001_schema_ledger
Revises:
Create Date: 2026-12-28 00:00:00.000000
"""
from alembic import op
import sqlalchemy as sa

# Alembic revision identifiers used to track and revert schema changes.
revision = "001_schema_ledger"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Merchant bank accounts storing GBP balances with a non-negative check.
    op.create_table(
        "accounts",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("merchant_name", sa.String(120), nullable=False),
        sa.Column("sort_code", sa.String(8), nullable=False),
        sa.Column("account_number", sa.String(8), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("balance", sa.Numeric(12, 2), nullable=False),
        sa.Column("is_frozen", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("balance >= 0", name="ck_non_negative_balance"),
    )

    # 2. Double-entry ledger recording paired DEBIT and CREDIT rows per transfer.
    op.create_table(
        "ledger_entries",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("transfer_id", sa.String(36), nullable=False, index=True),
        sa.Column("account_id", sa.String(36), sa.ForeignKey("accounts.id"), nullable=False, index=True),
        sa.Column("entry_type", sa.String(6), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("metadata_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
    )

    # 3. Stores SHA-256 request hashes and cached receipts for Idempotency-Key retries.
    op.create_table(
        "idempotency_records",
        sa.Column("idempotency_key", sa.String(64), primary_key=True),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("response_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
    )

    # 4. Transactional outbox queuing settlement webhook events inside the transfer transaction.
    op.create_table(
        "outbox_events",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("topic", sa.String(64), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    # Drops tables in reverse dependency order when rolling back with alembic downgrade -1.
    op.drop_table("outbox_events")
    op.drop_table("idempotency_records")
    op.drop_table("ledger_entries")
    op.drop_table("accounts")
