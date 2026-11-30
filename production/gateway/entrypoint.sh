#!/bin/sh
set -eu
TOKEN_DIR=/run/gateway-token
mkdir -p "$TOKEN_DIR"
if [ ! -s "$TOKEN_DIR/token" ]; then
  umask 077
  openssl rand -hex 32 > "$TOKEN_DIR/token"
fi
chmod 0444 "$TOKEN_DIR/token"
exec uvicorn agent:app --app-dir /opt/qoe-gateway --host 0.0.0.0 --port 8090 --workers 1

