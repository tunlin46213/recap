#!/bin/bash
# Switch @recaptl_bot to a Local Bot API server (Docker) so it can send HD videos up to 2000 MB.
# Needs .tg_api.env with:
#   TELEGRAM_API_ID=1234567
#   TELEGRAM_API_HASH=0123456789abcdef0123456789abcdef
# (from https://my.telegram.org -> API development tools)
set -euo pipefail
cd "$(dirname "$0")"
ENV=.tg_api.env
if [ ! -f "$ENV" ]; then
  echo "Missing $ENV — create it with TELEGRAM_API_ID=... and TELEGRAM_API_HASH=..." >&2
  exit 1
fi
chmod 600 "$ENV"

echo "== starting Local Bot API server (docker: tg-bot-api, 127.0.0.1:8081)"
docker rm -f tg-bot-api >/dev/null 2>&1 || true
docker run -d --name tg-bot-api --restart unless-stopped \
  -p 127.0.0.1:8081:8081 --env-file "$ENV" -e TELEGRAM_LOCAL=1 \
  -v tg-bot-api-data:/var/lib/telegram-bot-api \
  aiogram/telegram-bot-api:latest >/dev/null
for i in $(seq 30); do
  curl -s -o /dev/null http://127.0.0.1:8081/ && break
  sleep 1
done

TOKEN=$(cat .bot_token)
echo "== checking the bot on the local server"
curl -s "http://127.0.0.1:8081/bot$TOKEN/getMe"; echo

echo "== stopping recap-bot, logging the bot out of the cloud Bot API (one-time)"
systemctl --user stop recap-bot
curl -s "https://api.telegram.org/bot$TOKEN/logOut"; echo

echo "http://127.0.0.1:8081" > .bot_api_base
systemctl --user start recap-bot
sleep 6
tail -3 recap_out/tg_bot.log
echo "== done: the bot now sends HD videos (up to 2000 MB)."
echo "   To go back: ./use_cloud_api.sh  (Telegram allows switching back 10 minutes after logOut)"
