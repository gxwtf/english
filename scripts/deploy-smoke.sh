#!/usr/bin/env bash
# gxdeploy uses this hook for both deployment and rollback. Do not restart units here.
set -euo pipefail
cd "$(dirname "$0")/.."
base="${APP_URL:?APP_URL is required}"
opts=()
if [[ "$base" == https://* && -n "${RESOLVE_IP:-}" ]]; then
    host="${base#https://}"
    opts=(--resolve "${host%%/*}:443:$RESOLVE_IP")
fi
for try in {1..12}; do
    code=$(curl -sSL --max-time 6 -o /dev/null -w '%{http_code}' "${opts[@]}" "${base%/}/" || true)
    [[ "$code" == "${SMOKE_EXPECT:-200}" ]] && break
    sleep 1
done
[[ "$code" == "${SMOKE_EXPECT:-200}" ]] || { echo "gxenglish HTTP $code" >&2; exit 1; }
echo "gxenglish HTTP $code"
systemctl is-active --quiet gxenglish.service
# Resolve the same files and precedence as next start. Never source .env in a shell.
node <<'JS'
const req = require('node:module').createRequire(require.resolve('next/package.json'))
req('@next/env').loadEnvConfig(process.cwd(), false)
if (process.env.PHOTO_WORD_OCR_V2 !== '1' || process.env.OCR_SERVICE_URL !== 'http://127.0.0.1:39821')
  throw new Error('Web OCR settings must point to the supervised loopback v2 service')
JS
runtime="$HOME/gxenglish-ocr-runtime/current"
"$runtime/ocr-cuda/venv/bin/python" -I -B scripts/smoke-ocr.py
systemctl is-active --quiet gxenglish-ocr.service
