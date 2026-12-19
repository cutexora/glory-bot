#!/bin/sh
set -e

mkdir -p /data/app

for src in /opt/payload/*; do
    [ -f "$src" ] || continue
    name=$(basename "$src")
    if [ ! -e "/data/app/$name" ]; then
        cp -a "$src" "/data/app/$name"
    fi
done

exec python /app/bot.py
