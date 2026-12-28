#!/usr/bin/env bash
set -euo pipefail

mkdir -p backups
STAMP=$(date -u +"%Y%m%d_%H%M%S")

if [[ "${DATABASE_URL:-sqlite:///./merchant.db}" == sqlite* ]]; then
  BACKUP_FILE="backups/merchant_${STAMP}.db"
  python3 -c "import sqlite3; src=sqlite3.connect('merchant.db'); dst=sqlite3.connect('${BACKUP_FILE}'); src.backup(dst); dst.close(); src.close()"
  python3 -c "import sqlite3; c=sqlite3.connect('${BACKUP_FILE}'); assert c.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'"
  echo "[OK] Verified SQLite hot backup: ${BACKUP_FILE}"
else
  BACKUP_FILE="backups/merchant_${STAMP}.dump"
  pg_dump "${DATABASE_URL#postgresql+psycopg://}" -Fc -f "${BACKUP_FILE}"
  pg_restore --list "${BACKUP_FILE}" > /dev/null
  echo "[OK] Verified PostgreSQL backup: ${BACKUP_FILE}"
fi
