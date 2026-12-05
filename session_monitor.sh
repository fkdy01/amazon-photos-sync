#!/usr/bin/env bash

cd "$HOME/amazon-photos-sync" || exit 1

UV=$(command -v uv) || exit 1

while true; do
    "$UV" run python src/session_probe.py
    rc=$?

    if [ "$rc" -eq 2 ]; then
        echo "Session refusee : arret du monitoring"
        break
    fi

    sleep 1800
done
