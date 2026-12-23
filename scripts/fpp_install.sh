#!/bin/bash
set -e
# Nothing to build: the checker is plain Python 3 (standard library only).
BASEDIR=$(cd "$(dirname "$0")/.." && pwd)
chmod +x "$BASEDIR/scripts/fseqcheck.py"

MEDIA=${MEDIADIR:-/home/fpp/media}
mkdir -p "$MEDIA/plugindata/fpp-plugin-fseqcheck"
chown -R fpp:fpp "$MEDIA/plugindata/fpp-plugin-fseqcheck" 2>/dev/null || true
