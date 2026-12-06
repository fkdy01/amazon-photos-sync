#!/bin/bash

set -Eeuo pipefail

cd "$HOME/amazon-photos-sync"

trap 'echo "ECHEC ligne $LINENO - $(date -Is)"' ERR

echo "=== DEBUT $(date -Is) ==="

echo "=== VERIFICATION ENVIRONNEMENT ==="

mountpoint -q /run/media/m3117/Seagate3to

test -f data/local.db
test -f data/amazon.db
test -f src/verify_remote_candidates.py

echo "=== LOT 4.7 : RECUPERATION LOCALE ==="

uv run python -u src/verify_remote_candidates.py \
    | tee logs/verify-remote-candidates.log

echo "=== VERIFICATION CACHE MD5 ==="

uv run python -u src/build_local_inventory.py \
    --full \
    | tee logs/local-inventory-recheck.log

echo "=== RECONCILIATION ==="

uv run python -u src/reconcile_preview.py \
    | tee logs/reconcile-preview.log

echo "=== TESTS AUTOMATISES ==="

uv run pytest tests/ \
    --cov=amazon_sync \
    --cov-report=term-missing \
    -v | tee logs/pytest-batch.log

echo "=== MONITORING AMAZON ==="

grep -E '^===|SESSION_HEADLESS' \
    logs/browser_monitor.log || true

echo "=== FIN SUCCESS $(date -Is) ==="

