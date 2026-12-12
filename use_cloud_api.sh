#!/bin/bash
# Move @recaptl_bot back from the Local Bot API server to Telegram's cloud Bot API (48 MB videos).
set -euo pipefail
cd "$(dirname "$0")"
TOKEN=$(cat .bot_token)
systemctl --user stop recap-bot
curl -s "http://127.0.0.1:8081/bot$TOKEN/logOut" || true; echo
rm -f .bot_api_base
docker rm -f tg-bot-api >/dev/null 2>&1 || true
systemctl --user start recap-bot
sleep 6
tail -3 recap_out/tg_bot.log
