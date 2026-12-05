#!/usr/bin/env bash

cd "$HOME/amazon-photos-sync" || exit 1

UV=$(command -v uv) || exit 1

while true; do

    echo "=== $(date -Iseconds) ==="

    "$UV" run python -u src/browser_headless_test.py
    rc=$?

    if [ "$rc" -ne 0 ]; then
        echo "Erreur navigateur : arret du monitoring"
        break
    fi

    sleep 1800

done
