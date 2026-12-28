#!/usr/bin/env bash
set -euo pipefail

echo "Rolling back last Alembic database migration..."
alembic downgrade -1
echo "[OK] Database reverted 1 revision. To revert application code, run: git revert HEAD"
