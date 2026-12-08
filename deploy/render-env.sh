#!/usr/bin/env bash
# Render deploy/secrets.env into .env: `enc:` values are decrypted with the
# infra-vps master key, other lines are copied. Values are never printed.
# Usage: deploy/render-env.sh <secrets.env> <out .env>  (INFRA_MASTER_KEY_FILE)
set -euo pipefail
src="$1"; out="$2"
key="${INFRA_MASTER_KEY_FILE:-/opt/infra-secrets/master.key}"
[[ -r "$key" ]] || { echo "master key not readable: $key" >&2; exit 1; }
tmp="$(mktemp "${out}.XXXXXX")"
trap 'rm -f "$tmp"' EXIT
chmod 600 "$tmp"
while IFS= read -r line || [[ -n "$line" ]]; do
  if [[ "$line" =~ ^([A-Z0-9_]+)=enc:(.+)$ ]]; then
    value="$(printf '%s' "${BASH_REMATCH[2]}" | openssl enc -d -aes-256-cbc -pbkdf2 -base64 -A -pass "file:$key")" \
      || { echo "cannot decrypt ${BASH_REMATCH[1]}" >&2; exit 1; }
    printf '%s=%s\n' "${BASH_REMATCH[1]}" "$value" >> "$tmp"
  else
    printf '%s\n' "$line" >> "$tmp"
  fi
done < "$src"
mv "$tmp" "$out"
trap - EXIT
echo "rendered $(grep -c '=' "$out") variables into $out"
