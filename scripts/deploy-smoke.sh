#!/usr/bin/env bash
# gxdeploy uses this hook for both deployment and rollback. Do not restart units here.
set -euo pipefail
cd "$(dirname "$0")/.."
base="${APP_URL:?APP_URL is required}"
build=$(<.next/BUILD_ID)
[[ -n "$build" && -s .next/ocr.pyz ]] || { echo "Missing Web or OCR release" >&2; exit 1; }
opts=()
if [[ "$base" == https://* && -n "${RESOLVE_IP:-}" ]]; then
    host="${base#https://}"
    opts=(--resolve "${host%%/*}:443:$RESOLVE_IP")
fi
for try in {1..12}; do
    home=$(curl -sSL --max-time 6 -w $'\n%{http_code}' "${opts[@]}" "${base%/}/" || true)
    code=${home##*$'\n'}
    [[ "$code" == "${SMOKE_EXPECT:-200}" && "$home" == *"$build"* ]] && break
    sleep 1
done
[[ "$code" == "${SMOKE_EXPECT:-200}" && "$home" == *"$build"* ]] ||
    { echo "gxenglish HTTP $code, expected Web build $build" >&2; exit 1; }
[[ "$home" =~ (/_next/static/chunks/[a-zA-Z0-9._-]+\.js) ]] ||
    { echo "Missing Next.js script on homepage" >&2; exit 1; }
chunk="${BASH_REMATCH[1]}"
curl -fsSL --max-time 12 --compressed "${opts[@]}" "${base%/}$chunk" |
    cmp -s - ".next/${chunk#/_next/}" ||
    { echo "Web JavaScript chunk does not match the release" >&2; exit 1; }
echo "gxenglish HTTP $code build=$build JS OK"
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
