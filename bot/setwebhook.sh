#!/usr/bin/env bash
# 绑定 Telegram webhook
# 用法: ./setwebhook.sh epic-bot.你的域名.com
set -euo pipefail
cd "$(dirname "$0")"

set -a
# shellcheck disable=SC1091
. ./.env
set +a

HOST="${1:-}"
if [ -z "$HOST" ]; then
  echo "用法: $0 <公网域名，例如 epic-bot.example.com>" >&2
  exit 1
fi

echo "→ setWebhook https://$HOST/tg"
curl -s "https://api.telegram.org/bot${TG_TOKEN}/setWebhook" \
  -d "url=https://${HOST}/tg" \
  -d "secret_token=${TG_SECRET}" \
  -d 'allowed_updates=["message"]' \
  -d "drop_pending_updates=true"
echo
echo "→ getWebhookInfo"
curl -s "https://api.telegram.org/bot${TG_TOKEN}/getWebhookInfo"
echo
